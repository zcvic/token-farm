"""参考源同步状态的离线守卫。

`docs/reference/refs.json` 现在是唯一的状态源：每个来源一个 `anchor`
（最后一次真正取到内容的提交）和一个 `checked`（最后一次核对过的 HEAD）。
这篇测试只做离线检查，不联网：

- 状态文件能解析、字段齐全、路径存在；
- git 来源的锚点是 7–40 位十六进制；如果对象在本地，anchor 必须是 checked 的祖先
  （上游重写历史后这两个会分叉，属于必须人工重设基线的故障）；
- 参考笔记里不再写散文锚点（「锚点提交：」「上一次基线：」），避免两份状态打架；
- 分类函数本身有分辨力：watch 内的提交要人看，watch 外和 docs 类自动跳过。

真正的拉取 / 对照用 `python dev/refs_status.py status`，不在测试里跑网络。
"""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

_ROOT = Path(__file__).resolve().parents[2]
_REFS = _ROOT / 'docs' / 'reference' / 'refs.json'
_HEX = re.compile(r'^[0-9a-f]{7,40}$')
_PROSE_ANCHOR = re.compile(r'^(?:#\s*)?(?:锚点提交|上一次基线)\s*[：:]', re.M)


def _load_status_module():
    path = _ROOT / 'dev' / 'refs_status.py'
    spec = importlib.util.spec_from_file_location('refs_status', path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _resolve(rev: str) -> str | None:
    try:
        if subprocess.run(['git', 'cat-file', '-e', f'{rev}^{{commit}}'],
                          cwd=_ROOT, capture_output=True).returncode != 0:
            return None
        out = subprocess.run(['git', 'rev-parse', '--verify', f'{rev}^{{commit}}'],
                             cwd=_ROOT, capture_output=True, text=True, encoding='utf-8')
        return out.stdout.strip() or None
    except OSError:
        return None


def _is_ancestor(a: str, b: str) -> bool:
    return subprocess.run(['git', 'merge-base', '--is-ancestor', a, b],
                          cwd=_ROOT, capture_output=True).returncode == 0


class ReferenceStateTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.raw = _REFS.read_text(encoding='utf-8')
        cls.data = json.loads(cls.raw)
        cls.sources = cls.data['sources']

    def test_state_file_is_not_empty(self) -> None:
        self.assertGreaterEqual(len(self.sources), 15, 'refs.json 的来源数量不对')

    @staticmethod
    def _required_fields(src: dict) -> tuple[str, ...]:
        # `kind=local`（本机安装的官方客户端）没有远端仓库与提交号。
        if src.get('kind') == 'local':
            return ('ref', 'checked')
        return ('ref', 'repo', 'anchor', 'checked')

    def test_required_fields(self) -> None:
        for name, src in self.sources.items():
            for field in self._required_fields(src):
                self.assertTrue(src.get(field), f'{name} 缺 {field}')

    def test_git_anchors_are_hex(self) -> None:
        for name, src in self.sources.items():
            if src.get('kind', 'git') != 'git':
                continue
            for field in ('anchor', 'checked'):
                self.assertRegex(src[field], _HEX, f'{name}.{field}={src[field]}')

    def test_paths_exist(self) -> None:
        for name, src in self.sources.items():
            self.assertTrue((_ROOT / src['ref']).is_file(), f'{name}.ref 不存在')
            if src.get('adapter'):
                self.assertTrue((_ROOT / src['adapter']).is_dir(), f'{name}.adapter 不存在')
            for test in src.get('tests', []):
                self.assertTrue((_ROOT / test).is_file(), f'{name}.tests 缺 {test}')

    def test_ancestor_when_objects_are_local(self) -> None:
        """对象不在本地（浅克隆 / 没 fetch）时跳过，不把离线状态判成故障。"""
        for name, src in self.sources.items():
            if src.get('kind', 'git') != 'git':
                continue
            a, c = _resolve(src['anchor']), _resolve(src['checked'])
            if a and c:
                self.assertTrue(_is_ancestor(a, c),
                                f'{name}: anchor 不是 checked 的祖先（上游可能重写了历史）')

    def test_archived_sources_explain_themselves(self) -> None:
        for name, src in self.sources.items():
            if src.get('fetch') is False:
                self.assertTrue(src.get('note'), f'{name}: fetch=false 但没写原因')

    def test_no_prose_anchors_in_reference_notes(self) -> None:
        """锚点只许出现在 refs.json；笔记里再写一份一定会和它打架。"""
        offenders = []
        for path in sorted((_ROOT / 'docs' / 'reference').glob('*-ref.txt')):
            text = path.read_text(encoding='utf-8')
            # 历史归档文件允许保留旧格式（只读，不再维护）
            if path.name.endswith('-history.txt'):
                continue
            if _PROSE_ANCHOR.search(text):
                offenders.append(path.name)
        self.assertEqual(offenders, [], f'这些笔记还在写散文锚点：{offenders}')

    def test_classify_is_discriminating(self) -> None:
        mod = _load_status_module()
        src = {'watch': ['packages/kilo-gateway/**']}
        self.assertEqual(mod.classify(['packages/kilo-gateway/api/x.ts'], src), 'review')
        self.assertEqual(mod.classify(['packages/other/x.ts'], src), 'out-of-scope')
        self.assertEqual(mod.classify(['CHANGELOG.md'], src), 'ignore')
        self.assertEqual(mod.classify(['README.md', 'docs/a.md'], src), 'ignore')
        # 混合改动里只要有一个文件在 watch 内，就必须人看
        self.assertEqual(mod.classify(['README.md', 'packages/kilo-gateway/x.ts'], src), 'review')

    def test_monorepo_sources_are_not_duplicates(self) -> None:
        """同一个 monorepo 里的多个包各登记一个来源是正常的。

        inkstone / bailu / mobook / tabbit / astudio / meoo 都指向
        magpie-community/plugins，只靠 watch 区分；把「同仓库」判成重复会让
        `refs_status check` 永远失败，真实问题反而被淹没。
        """
        repo = 'https://github.com/magpie-community/plugins'
        mod = _load_status_module()
        a = {'repo': repo, 'branch': 'main', 'watch': ['packages/a/**']}
        b = {'repo': repo, 'branch': 'main', 'watch': ['packages/b/**']}
        self.assertNotEqual(mod.dedupe_key(a), mod.dedupe_key(b))
        self.assertEqual(mod.dedupe_key(a), mod.dedupe_key(dict(a)))


if __name__ == '__main__':
    unittest.main()