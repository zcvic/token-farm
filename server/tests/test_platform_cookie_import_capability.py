"""网页 Cookie 类平台的「粘贴即导入」能力位。

## 钉住的问题

面板以前按平台名硬编码「哪些平台允许把整段 Cookie 直接粘进来」。豆包接入
后，已经打包出去的旧静态前端仍然只认 dumate / lingxi：用户粘贴整段 Cookie
会被前端判成「不是合法 JSON」，请求根本到不了后端（账号目录里一条都没有）。

现在改由适配器声明 `supports_cookie_import`，`GET /api/platforms` 下发给
前端；接新的 Cookie 类平台只改后端，不再依赖前端同步发版。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server import config  # noqa: E402
from server.platforms import PlatformAdapter  # noqa: E402
from server.routers import platforms as platforms_router  # noqa: E402


class CookieImportCapabilityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # 只读能力清单；临时 DATA_DIR 避免把开发机上的真实账号带进测试。
        cls._tmp = tempfile.TemporaryDirectory()
        cls._patch = mock.patch.object(config, 'DATA_DIR',
                                       Path(cls._tmp.name))
        cls._patch.start()
        cls.items = {item['name']: item
                     for item in platforms_router.list_platforms({})['platforms']}

    @classmethod
    def tearDownClass(cls) -> None:
        cls._patch.stop()
        cls._tmp.cleanup()

    def test_cookie_platforms_advertise_cookie_import(self) -> None:
        for name in ('doubao', 'dumate', 'lingxi'):
            with self.subTest(platform=name):
                self.assertTrue(self.items[name].get('supports_cookie_import'),
                                name)

    def test_other_platforms_do_not_advertise_cookie_import(self) -> None:
        for name in ('qoder', 'loomy', 'minimax', 'discovery',
                     'kilo', 'cline', 'ccode'):
            with self.subTest(platform=name):
                self.assertFalse(self.items[name].get('supports_cookie_import'),
                                 name)
        # Trae 国内版也接受共享的 Coze / TRAE 网页 Cookie（Cookie 模式），
        # 整段 Cookie 直接粘贴即按 `{cookie: ...}` 提交。
        self.assertTrue(self.items['trae'].get('supports_cookie_import'))

    def test_dual_credential_platforms_advertise_cookie_import(self) -> None:
        # 白鹿 / 墨宝 / Tabbit / AStudio / Meoo 的网页 Cookie 是可选第二凭据，
        # 面板要能把整段 Cookie 直接粘进来；魔搭的网页 Cookie 可自动换出 / 新建
        # `ms-` 访问令牌，也允许只贴 Cookie。
        for name in ('bailu', 'mobook', 'tabbit', 'astudio', 'meoo',
                     'modelscope', 'dtmaas'):
            with self.subTest(platform=name):
                self.assertTrue(self.items[name].get('supports_cookie_import'),
                                name)

    def test_dual_credential_platforms_advertise_import_fields(self) -> None:
        # 面板据此把「一段凭据一个输入框」。值都是 import_account 认的别名；
        # Tabbit 的 token 与 Cookie 是同一个值，不能拆成两个框。
        for name in ('bailu', 'mobook', 'astudio', 'discovery', 'modelscope'):
            with self.subTest(platform=name):
                self.assertEqual(self.items[name].get('import_fields'),
                                 ['key', 'cookie'], name)
        self.assertEqual(self.items['dtmaas'].get('import_fields'),
                         ['key', 'cookie', 'tenantId'])
        self.assertEqual(self.items['meoo'].get('import_fields'),
                         ['key', 'project_ak', 'cookie'])
        self.assertEqual(self.items['tabbit'].get('import_fields'), [])
        self.assertEqual(PlatformAdapter.import_fields, ())

    def test_platforms_advertise_homepage(self) -> None:
        # 导入弹窗的「打开官网」按钮靠它：漏声明的平台只是少一个按钮，
        # 但**写成错域名**会把用户带到钓鱼站，所以逐条钉住。
        expected = {
            'trae': ('https://www.trae.cn', 'https://www.trae.ai'),
            'qoder': ('https://qoder.com.cn', 'https://qoder.com'),
            'minimax': ('https://www.minimaxi.com', 'https://www.minimax.io'),
            'autoclaw': ('https://autoclaw.zhipuai.cn', 'https://autoclaw.z.ai'),
            'accio': ('https://www.accio-ai.com', 'https://www.accio.com'),
            'loomy': ('https://loomy.xunfei.cn', ''),
            'dumate': ('https://www.dumate.cn', ''),
            'doubao': ('https://www.doubao.com', ''),
            'lingxi': ('https://lingxi.wps.cn', ''),
            'discovery': ('https://discovery.intern-ai.org.cn', ''),
            'kilo': ('https://kilo.ai', ''),
            'cline': ('https://cline.bot', ''),
            'raccoon': ('https://xiaohuanxiong.com', ''),
            'codearts': ('https://codearts.huaweicloud.com', ''),
            'runable': ('https://runable.com', ''),
            'bailu': ('https://bailucode.com', ''),
            'mobook': ('https://mobook.me/login', ''),
            'tabbit': ('https://web.tabbit.com', ''),
            'astudio': ('https://agent.xfyun.cn/xingchen-studio/', ''),
            'meoo': ('https://meoo.com', ''),
            'modelscope': ('https://modelscope.cn', 'https://www.modelscope.ai'),
            'dtmaas': ('https://maas.antdigital.com', ''),
            'ccode': ('https://ccode.si', ''),
        }
        for name, (home, home_intl) in expected.items():
            with self.subTest(platform=name):
                self.assertEqual(self.items[name].get('homepage'), home, name)
                self.assertEqual(self.items[name].get('homepage_intl'),
                                 home_intl, name)
        self.assertEqual(PlatformAdapter.homepage, '')

    def test_key_import_is_opt_in(self) -> None:
        # 单段裸凭据的平台按 `{key}` 提交；能力位默认关闭，避免普通平台把
        # 一段无关文本当成 token。
        self.assertIs(PlatformAdapter.supports_key_import, False)
        for name in ('bailu', 'mobook', 'tabbit', 'astudio', 'meoo', 'runable',
                     'modelscope', 'dtmaas', 'ccode'):
            with self.subTest(platform=name):
                self.assertTrue(self.items[name].get('supports_key_import'),
                                name)
        for name in ('trae', 'qoder', 'loomy'):
            with self.subTest(platform=name):
                self.assertFalse(self.items[name].get('supports_key_import'),
                                 name)

    def test_virtual_platforms_do_not_advertise_cookie_import(self) -> None:
        for name in ('combo', 'workbuddy'):
            if name in self.items:
                self.assertFalse(self.items[name].get('supports_cookie_import'),
                                 name)

    def test_base_defaults_to_false(self) -> None:
        # 能力位是「选择加入」：漏声明的平台不会被前端当成 Cookie 平台，
        # 否则一段普通 API Key 也会被包成 `{cookie: ...}`。
        self.assertIs(PlatformAdapter.supports_cookie_import, False)


if __name__ == '__main__':  # pragma: no cover
    unittest.main()
