"""Codex 原生模型目录 `GET /codex/models`（coding2api / issue #406）。"""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.routers import gateway  # noqa: E402
from server.routers.codex_models import codex_catalog  # noqa: E402


class CodexCatalogTest(unittest.TestCase):
    def _entries(self) -> list[dict]:
        return [
            {
                'id': 'cn:glm-5.2', 'name': 'GLM-5.2',
                'description': 'GLM 5.2 对话模型',
                'context_length': 200000, 'supports_images': True,
                'reasoning_supported_efforts': ['low', 'high', 'max'],
                'reasoning_default_effort': 'high',
            },
            {'id': 'cn:hunyuan-image-alpha', 'image_generation': True},
            {'id': 'cn:minimax-video-h3', 'video_generation': True},
            {'id': 'cn:text-embedding-3', 'type': 'embedding'},
            {
                'id': 'global:deepseek-v4.1-flash',
                'reasoning_supported_efforts': ['off', 'high'],
            },
            {'id': 'cn:glm-5.1'},
        ]

    def test_catalog_projects_required_fields(self) -> None:
        old = codex_catalog(self._entries(), '0.137.0')
        self.assertEqual(len(old), 3)
        first = old[0]
        self.assertEqual(first['slug'], 'cn:glm-5.2')
        self.assertEqual(first['display_name'], 'GLM-5.2')
        self.assertEqual(first['shell_type'], 'shell_command')
        self.assertEqual(first['visibility'], 'list')
        self.assertIs(first['supported_in_api'], True)
        self.assertIs(first['support_verbosity'], False)
        self.assertTrue(first['base_instructions'])
        self.assertIn('supports_reasoning_summaries', first)
        self.assertIn('supports_parallel_tool_calls', first)
        self.assertEqual(first['context_window'], 200000)
        self.assertEqual(first['input_modalities'], ['text', 'image'])
        self.assertEqual(first['priority'], 0)
        self.assertEqual(old[1]['priority'], 1)
        self.assertEqual(first['description'], 'GLM 5.2 对话模型')
        self.assertEqual(first['truncation_policy'],
                         {'mode': 'tokens', 'limit': 10000})
        self.assertEqual(first['experimental_supported_tools'], [])

    def test_reasoning_levels_filter_by_client_version(self) -> None:
        old = codex_catalog(self._entries(), '0.137.0')
        first = old[0]
        efforts = [x['effort'] for x in first['supported_reasoning_levels']]
        self.assertEqual(efforts, ['low', 'high'])
        for level in first['supported_reasoning_levels']:
            self.assertTrue(level['description'])
        self.assertEqual(first['default_reasoning_level'], 'high')
        current = codex_catalog(self._entries(), '0.162.1')
        efforts = [x['effort'] for x in current[0]['supported_reasoning_levels']]
        self.assertEqual(efforts, ['low', 'high', 'max'])
        # off → none；默认档只取实际列出的档。
        second = old[1]
        self.assertEqual(
            [x['effort'] for x in second['supported_reasoning_levels']],
            ['none', 'high'])
        self.assertEqual(second['default_reasoning_level'], 'none')
        # 没有 level 的条目：不写 context_window / default，档位为空数组。
        bare = old[2]
        self.assertNotIn('context_window', bare)
        self.assertNotIn('default_reasoning_level', bare)
        self.assertEqual(bare['supported_reasoning_levels'], [])
        self.assertEqual(bare['input_modalities'], ['text'])
        # 缺省 / 脏版本按最老版过滤。
        for version in ('', 'bogus', '0.x.0'):
            got = codex_catalog(self._entries(), version)[0]
            self.assertEqual(
                [x['effort'] for x in got['supported_reasoning_levels']],
                ['low', 'high'], version)
        # 预发布后缀按主体版本比较。
        got = codex_catalog(self._entries(), '0.138.0-beta.1')[0]
        self.assertEqual(
            [x['effort'] for x in got['supported_reasoning_levels']],
            ['low', 'high', 'max'])

    def test_client_version_parsing(self) -> None:
        """v 前缀 / 四段版本 / 缺失段补 0 都按数值比较（issue #334）。"""
        from server.routers.codex_models import _version_at_least

        def at_least(version: str) -> bool:
            return _version_at_least(version, 0, 138, 0)

        for version in ('0.138.0', '0.139', '1.0.0', '1.0.9',
                        'v0.140.0', ' v0.138.0 ', 'V0.138.0',
                        '0.138.0.1', 'v0.138.0.1', '1', 'v1'):
            self.assertTrue(at_least(version), version)
        for version in ('', 'bogus', '0.x.0', '0.137.0', '0.137.99',
                        '0.137.9.99', 'v0.137.9', 'vv0.138.0',
                        '0.138.0.garbage', 'v.138.0'):
            self.assertFalse(at_least(version), version)

    def test_reasoning_accepts_platform_level_shape(self) -> None:
        rows = codex_catalog([
            {'id': 'trae/glm', 'name': 'GLM', 'type': 'chat',
             'supported_reasoning_levels': [
                 {'effort': 'none'}, {'effort': 'high'}, {'effort': 'max'}],
             'reasoning_default_effort': 'high',
             'modalities': ['text', 'image']},
        ], '0.162.1')
        item = rows[0]
        self.assertEqual(
            [x['effort'] for x in item['supported_reasoning_levels']],
            ['none', 'high', 'max'])
        self.assertEqual(item['default_reasoning_level'], 'high')
        # 图片能力只看 supports_images；不靠平台自定义 modalities 猜。
        self.assertEqual(item['input_modalities'], ['text'])


class CodexModelsRouteTest(unittest.TestCase):
    def test_route_projects_models_payload(self) -> None:
        entries = [
            {'id': 'cn:glm-5.2', 'name': 'GLM-5.2', 'context_length': 200000,
             'supports_images': True,
             'reasoning_supported_efforts': ['low', 'high'],
             'reasoning_default_effort': 'high'},
            {'id': 'cn:hy3'},
        ]

        async def fake_payload(request, key, ip):
            return {'object': 'list', 'data': entries}, 200, None

        with mock.patch.object(gateway, '_authorize',
                               return_value=({'realm': ''}, '1.2.3.4', None)), \
                mock.patch.object(gateway, '_models_payload', fake_payload):
            body = asyncio.run(gateway.list_codex_models(object(), '0.162.1'))
        self.assertEqual([m['slug'] for m in body['models']],
                         ['cn:glm-5.2', 'cn:hy3'])
        self.assertEqual(body['models'][0]['context_window'], 200000)
        self.assertEqual(body['models'][0]['default_reasoning_level'], 'high')

    def test_route_requires_key(self) -> None:
        auth_error = gateway._oai_error('缺少 API Key', 401,
                                        'authentication_error', 'missing_api_key')
        with mock.patch.object(gateway, '_authorize',
                               return_value=(None, '1.2.3.4', auth_error)):
            resp = asyncio.run(gateway.list_codex_models(object(), ''))
        self.assertEqual(resp.status_code, 401)


if __name__ == '__main__':
    unittest.main()
