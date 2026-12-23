"""HTML 文档按条件请求回 304（省流量又不丢更新）。

## 现象

`FileResponse` 会算 ETag / Last-Modified，但**不评估**条件请求：浏览器每次导航
都带着 `If-None-Match` 回来，服务端照样整页重发。面板页大多静态、体积不小，
移动端每次切页都重下一遍。

## 修法

HTML 出口统一走 `StaticFiles.file_response`：内容未变时返回 304（空 body），
变了的页面照旧返回新 HTML。只动 `.html`，`.txt`（RSC flight 数据）与其它静态
资源的既有行为不变。
"""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from fastapi.testclient import TestClient  # noqa: E402

from server import config  # noqa: E402
from server import main as app_main  # noqa: E402

FLIGHT = '1:"$Sreact.fragment"\n2:I[30679,["210","static/chunks/210.js"]]\n'


def _spa_mounted() -> bool:
    return any(getattr(r, 'path', '') == '/{full_path:path}' for r in app_main.app.routes)


@unittest.skipUnless(_spa_mounted(), '静态前端未挂载（本地没跑过前端构建）')
class HtmlConditionalCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.static = Path(self._tmp.name)
        (self.static / 'index.html').write_text('<html>home</html>', encoding='utf-8')
        (self.static / '404.html').write_text('<html>missing</html>', encoding='utf-8')
        for page in ('login', 'accounts'):
            d = self.static / page
            d.mkdir()
            (d / 'index.html').write_text(f'<html>{page}</html>', encoding='utf-8')
            (d / 'index.txt').write_text(FLIGHT, encoding='utf-8', newline='\n')
        patch = mock.patch.object(config, 'STATIC_DIR', self.static)
        patch.start()
        self.addCleanup(patch.stop)
        self.client = TestClient(app_main.app)
        self.addCleanup(self.client.close)

    def test_html_paths_revalidate_without_body(self) -> None:
        for path in ('/', '/index.html', '/login', '/login/', '/login/index.html', '/accounts'):
            with self.subTest(path=path):
                first = self.client.get(path)
                self.assertEqual(first.status_code, 200)
                self.assertTrue(first.content)
                second = self.client.get(path, headers={'If-None-Match': first.headers['etag']})
                self.assertEqual(second.status_code, 304)
                self.assertEqual(second.content, b'')
                self.assertEqual(second.headers['etag'], first.headers['etag'])
                self.assertEqual(second.headers['cache-control'], 'no-cache')
                self.assertNotIn('content-length', second.headers)

    def test_weak_list_and_wildcard_etags(self) -> None:
        etag = self.client.get('/login').headers['etag']
        for value in ('W/' + etag, '"different", W/' + etag, '*'):
            with self.subTest(value=value):
                response = self.client.get('/login', headers={'If-None-Match': value})
                self.assertEqual(response.status_code, 304)
                self.assertEqual(response.content, b'')

    def test_html_has_content_etag_and_no_last_modified(self) -> None:
        response = self.client.get('/accounts')
        expected = '"' + hashlib.md5(
            (self.static / 'accounts' / 'index.html').read_bytes(), usedforsecurity=False).hexdigest() + '"'
        self.assertEqual(response.headers['etag'], expected)
        # 发布包把 mtime 归一化成 1970，Last-Modified 不能当校验器用，故不下发。
        self.assertNotIn('last-modified', response.headers)

    def test_if_modified_since_alone_never_returns_304(self) -> None:
        for value in ('invalid-date', 'Thu, 01 Jan 1970 00:00:00 GMT', 'Mon, 21 Dec 2026 00:00:00 GMT'):
            with self.subTest(value=value):
                response = self.client.get('/login', headers={'If-Modified-Since': value})
                self.assertEqual(response.status_code, 200)
                self.assertIn('<html>login</html>', response.text)

    def test_mismatched_etag_returns_full_html(self) -> None:
        first = self.client.get('/login')
        response = self.client.get('/login', headers={
            'If-None-Match': '"old-version"',
            'If-Modified-Since': 'Thu, 01 Jan 1970 00:00:00 GMT',
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, first.content)

    def test_updated_page_returns_new_html(self) -> None:
        first = self.client.get('/login')
        page = self.static / 'login' / 'index.html'
        old = page.stat()
        page.write_text('<html>updated login version</html>', encoding='utf-8')
        os.utime(page, (old.st_atime, old.st_mtime + 5))
        response = self.client.get('/login', headers={'If-None-Match': first.headers['etag']})
        self.assertEqual(response.status_code, 200)
        self.assertIn('updated login version', response.text)
        self.assertNotEqual(response.headers['etag'], first.headers['etag'])

    def test_same_size_same_mtime_update_is_not_304(self) -> None:
        """复现发布包升级场景：mtime 都是 1970，HTML 只换了等长的 chunk 哈希。"""
        page = self.static / 'accounts' / 'index.html'
        page.write_text('<html>chunk-aaaa.js</html>', encoding='utf-8')
        os.utime(page, (0, 0))
        first = self.client.get('/accounts')
        self.assertEqual(first.status_code, 200)
        # 新版本覆盖文件：内容变了，但字节数相同、mtime 仍是 1970。
        page.write_text('<html>chunk-bbbb.js</html>', encoding='utf-8')
        os.utime(page, (0, 0))
        self.assertEqual(page.stat().st_size, len('<html>chunk-aaaa.js</html>'))
        response = self.client.get('/accounts', headers={
            'If-None-Match': first.headers['etag'],
            'If-Modified-Since': 'Thu, 01 Jan 1970 00:00:00 GMT',
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('chunk-bbbb.js', response.text)
        self.assertNotEqual(response.headers['etag'], first.headers['etag'])
        # 内容没变时仍然返回 304（保留 PR #520 的优化）。
        again = self.client.get('/accounts', headers={'If-None-Match': response.headers['etag']})
        self.assertEqual(again.status_code, 304)
        self.assertEqual(again.content, b'')

    def test_304_retains_security_headers(self) -> None:
        first = self.client.get('/login')
        response = self.client.get('/login', headers={'If-None-Match': first.headers['etag']})
        self.assertEqual(response.status_code, 304)
        for name in ('x-content-type-options', 'x-frame-options', 'referrer-policy',
                     'permissions-policy', 'content-security-policy'):
            self.assertEqual(response.headers[name], first.headers[name])

    def test_missing_page_never_becomes_304(self) -> None:
        response = self.client.get('/missing-page', headers={'If-None-Match': '*'})
        self.assertEqual(response.status_code, 404)
        self.assertIn('missing', response.text)

    def test_rsc_payload_keeps_existing_behavior(self) -> None:
        first = self.client.get('/login/index.txt', headers={'RSC': '1'})
        response = self.client.get('/login/index.txt', headers={
            'RSC': '1', 'If-None-Match': first.headers['etag'],
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.text, FLIGHT)


if __name__ == '__main__':
    unittest.main()
