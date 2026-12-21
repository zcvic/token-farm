"""面板 `/v1/models` 的能力字段兜底（issue #211）。

#156 只在上游侧补了 `modalities` / `supported_reasoning_levels`；面板是独立进程，
随包上游可能比面板旧，于是下游客户端经面板拿到的清单仍缺字段，整条模型被跳过。

这里锁三条：
  1. 多模态模型的 `modalities.input` 含 image；纯文本模型也有 `modalities`（只含 text）
     —— 缺整个字段才是 #211 的现场；
  2. `supported_reasoning_levels` 由 `reasoning_supported_efforts` 派生，
     没有档位就不编造；
  3. **只增不改**：上游已经给了的字段、其它顶层键、认不出的条目一律原样保留。

G-P1-9 追加的 models.dev 词表（`modalities.output` / `limit` / `tool_call` /
`reasoning` / `reasoning_options`）同样遵守这三条，另加两条本地口径：
上游缺能力旗标 = 不支持（只在 true 时输出），平台条目缺旗标 = 未知（不补 false）。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from server.routers.gateway import _listing_compat_models  # noqa: E402


class ListingCompatTest(unittest.TestCase):
    def test_multimodal_and_reasoning(self) -> None:
        payload = {'object': 'list', 'data': [{
            'id': 'global:deepseek-v4.1-flash',
            'supports_images': True,
            'reasoning_supported_efforts': ['low', 'high', 'max'],
        }]}
        out = _listing_compat_models(payload)
        entry = out['data'][0]
        self.assertEqual(entry['modalities'],
                         {'input': ['text', 'image'], 'output': ['text']})
        self.assertEqual(entry['supported_reasoning_levels'],
                         [{'effort': 'low'}, {'effort': 'high'}, {'effort': 'max'}])
        self.assertTrue(entry['supports_reasoning'])
        # 原有字段与顶层结构不变
        self.assertTrue(entry['supports_images'])
        self.assertEqual(entry['reasoning_supported_efforts'], ['low', 'high', 'max'])
        self.assertEqual(out['object'], 'list')

    def test_text_only_model_still_gets_modalities(self) -> None:
        """纯文本模型也要有 modalities.input —— 缺字段会让客户端整条跳过。"""
        out = _listing_compat_models({'data': [{'id': 'cn:glm-5.2'}]})
        self.assertEqual(out['data'][0]['modalities'],
                         {'input': ['text'], 'output': ['text']})
        self.assertNotIn('supported_reasoning_levels', out['data'][0])
        self.assertNotIn('supports_reasoning', out['data'][0])

    def test_upstream_fields_are_not_overwritten(self) -> None:
        """上游已经给了的字段原样保留（新上游自己会补，别把它的口径改掉）。"""
        entry = {
            'id': 'x', 'supports_images': True,
            'modalities': {'input': ['text']},
            'supported_reasoning_levels': [{'effort': 'medium'}],
            'supports_reasoning': False,
            'reasoning_supported_efforts': ['high'],
        }
        out = _listing_compat_models({'data': [entry]})
        got = out['data'][0]
        self.assertEqual(got['modalities'], {'input': ['text']})
        self.assertEqual(got['supported_reasoning_levels'], [{'effort': 'medium'}])
        self.assertFalse(got['supports_reasoning'])

    def test_unknown_shapes_pass_through(self) -> None:
        self.assertEqual(_listing_compat_models('not a dict'), 'not a dict')
        self.assertEqual(_listing_compat_models({'error': 'x'}), {'error': 'x'})
        # 缺 id 的条目（认不出是什么）原样保留，不臆造能力字段
        mixed = {'data': [{'no_id': True}, {'id': 'm'}]}
        out = _listing_compat_models(mixed)
        self.assertEqual(out['data'][0], {'no_id': True})
        self.assertIn('modalities', out['data'][1])


class ModelsDevShapeTest(unittest.TestCase):
    """G-P1-9：`/v1/models` 追加 models.dev 词表（纯追加、同源派生、不编造）。"""

    def test_limit_from_upstream_fields(self) -> None:
        entry = {'id': 'cn:glm-5.2', 'context_length': 200000,
                 'max_output_tokens': 128000}
        got = _listing_compat_models({'data': [entry]})['data'][0]
        self.assertEqual(got['limit'], {'context': 200000, 'output': 128000})

    def test_limit_from_platform_fields(self) -> None:
        """平台适配器用 context_window / max_tokens，搬运同一份口径。"""
        entry = {'id': 'trae/x', 'platform': 'trae',
                 'context_window': 128000, 'max_tokens': 8192}
        got = _listing_compat_models({'data': [entry]})['data'][0]
        self.assertEqual(got['limit'], {'context': 128000, 'output': 8192})

    def test_limit_omits_unknown_parts(self) -> None:
        """0 / 缺失不是真实上限：只写知道的那一半，都不知道就整段省略。"""
        got = _listing_compat_models({'data': [
            {'id': 'a', 'context_length': 200000, 'max_output_tokens': 0},
            {'id': 'b', 'context_window': 0, 'max_tokens': 0},
        ]})['data']
        self.assertEqual(got[0]['limit'], {'context': 200000})
        self.assertNotIn('limit', got[1])

    def test_image_and_video_output_omit_limit(self) -> None:
        got = _listing_compat_models({'data': [
            {'id': 'cn:hunyuan-image-alpha', 'image_generation': True,
             'context_length': 1000, 'max_output_tokens': 1000},
            {'id': 'cn:minimax-video-h3', 'video_generation': True},
        ]})['data']
        self.assertEqual(got[0]['modalities'],
                         {'input': ['text'], 'output': ['image']})
        self.assertNotIn('limit', got[0])
        self.assertEqual(got[1]['modalities'],
                         {'input': ['text'], 'output': ['video']})
        self.assertNotIn('limit', got[1])

    def test_tool_call_and_reasoning_flags(self) -> None:
        got = _listing_compat_models({'data': [
            {'id': 'a', 'supports_tool_call': True, 'supports_reasoning': True},
            {'id': 'b'},
        ]})['data']
        self.assertIs(got[0]['tool_call'], True)
        self.assertIs(got[0]['reasoning'], True)
        # 上游只在 true 时输出旗标：缺失即不支持。
        self.assertIs(got[1]['tool_call'], False)
        self.assertIs(got[1]['reasoning'], False)

    def test_platform_entries_do_not_invent_false(self) -> None:
        """平台条目没给能力旗标 = 未知，不能补 false（会误导客户端隐藏工具）。"""
        entry = {'id': 'trae/x', 'platform': 'trae'}
        got = _listing_compat_models(
            {'data': [entry]}, upstream_entries=False)['data'][0]
        self.assertNotIn('tool_call', got)
        self.assertNotIn('reasoning', got)

    def test_reasoning_options_fold_off_into_toggle(self) -> None:
        got = _listing_compat_models({'data': [
            {'id': 'a', 'reasoning_supported_efforts': ['off', 'low', 'high']},
            {'id': 'b', 'reasoning_supported_efforts': ['off']},
            {'id': 'c'},
        ]})['data']
        self.assertEqual(got[0]['reasoning_options'], [
            {'type': 'effort', 'values': ['low', 'high']},
            {'type': 'toggle'},
        ])
        self.assertEqual(got[1]['reasoning_options'], [{'type': 'toggle'}])
        self.assertNotIn('reasoning_options', got[2])

    def test_reasoning_options_from_levels(self) -> None:
        got = _listing_compat_models({'data': [
            {'id': 'a', 'supported_reasoning_levels': [
                {'effort': 'none'}, {'effort': 'max'}]},
        ]})['data'][0]
        self.assertEqual(got['reasoning_options'], [
            {'type': 'effort', 'values': ['max']},
            {'type': 'toggle'},
        ])

    def test_modelsdev_fields_are_not_overwritten(self) -> None:
        entry = {
            'id': 'x',
            'limit': {'context': 1, 'output': 2},
            'tool_call': False, 'reasoning': True,
            'reasoning_options': [{'type': 'effort', 'values': ['minimal']}],
            'modalities': {'input': ['text'], 'output': ['audio']},
        }
        got = _listing_compat_models({'data': [entry]})['data'][0]
        self.assertEqual(got, entry)


class ThinkingDeclarationTest(unittest.TestCase):
    """G-P1-17：`/v1/models` 的思考声明要与网关实际行为一致。

    锁四条性质：
      1. `can_disable_thinking` 只在有声明时写 `true`，显式 `false` 优先；
      2. 能关且 `reasoning_supported_efforts` 非空时追加 `off`，幂等、大小写不敏感；
      3. `supported_reasoning_levels` 独立构造：关闭态是 `none` 而不是 `off`；
      4. `reasoning_default_effort` 一个字节都不动（默认档改写等 M-B-15）。
    """

    def test_can_disable_appends_off_and_builds_levels(self) -> None:
        got = _listing_compat_models({'data': [{
            'id': 'a',
            'reasoning_supported_efforts': ['low', 'HIGH'],
            'can_disable_thinking': True,
        }]})['data'][0]
        self.assertIs(got['can_disable_thinking'], True)
        self.assertEqual(got['reasoning_supported_efforts'],
                         ['low', 'HIGH', 'off'])
        # 关闭态属于 levels 的 `none`，不是 `off`（后者客户端不认）。
        self.assertEqual(got['supported_reasoning_levels'],
                         [{'effort': 'none'}, {'effort': 'low'},
                          {'effort': 'HIGH'}])
        self.assertEqual(got['reasoning_options'], [
            {'type': 'effort', 'values': ['low', 'HIGH']},
            {'type': 'toggle'},
        ])

    def test_off_append_is_idempotent_and_case_insensitive(self) -> None:
        first = _listing_compat_models({'data': [{
            'id': 'a',
            'reasoning_supported_efforts': ['OFF', 'low'],
            'can_disable_thinking': True,
        }]})['data'][0]
        self.assertEqual(first['reasoning_supported_efforts'], ['OFF', 'low'])
        again = _listing_compat_models({'data': [first]})['data'][0]
        self.assertEqual(again['reasoning_supported_efforts'], ['OFF', 'low'])

    def test_no_signal_does_not_invent_thinking_fields(self) -> None:
        got = _listing_compat_models({'data': [{'id': 'a'}]})['data'][0]
        for field in ('can_disable_thinking', 'reasoning_supported_efforts',
                      'supported_reasoning_levels', 'reasoning_options',
                      'supports_reasoning'):
            self.assertNotIn(field, got)

    def test_can_disable_without_efforts_does_not_create_efforts_field(self) -> None:
        got = _listing_compat_models({'data': [{
            'id': 'a', 'can_disable_thinking': True,
        }]})['data'][0]
        self.assertIs(got['can_disable_thinking'], True)
        # 空档位表整段不动：不造 `reasoning_supported_efforts`。
        self.assertNotIn('reasoning_supported_efforts', got)
        self.assertEqual(got['supported_reasoning_levels'],
                         [{'effort': 'none'}])
        self.assertEqual(got['reasoning_options'], [{'type': 'toggle'}])

    def test_explicit_false_wins_over_off_in_efforts(self) -> None:
        got = _listing_compat_models({'data': [{
            'id': 'a',
            'can_disable_thinking': False,
            'reasoning_supported_efforts': ['off', 'low'],
        }]})['data'][0]
        self.assertIs(got['can_disable_thinking'], False)
        self.assertEqual(got['supported_reasoning_levels'], [{'effort': 'low'}])
        self.assertNotIn({'effort': 'none'}, got['supported_reasoning_levels'])

    def test_thinking_mode_and_options_are_signals(self) -> None:
        got = _listing_compat_models({'data': [
            {'id': 'switchable', 'thinking_mode': 'switchable', 'efforts': []},
            {'id': 'lobster',
             'thinking': {'options': [
                 {'level': 'off', 'openclawLevel': 'off'},
                 {'level': 'high', 'openclawLevel': 'max'},
             ]}},
            {'id': 'forced', 'thinking_mode': 'forced_on', 'efforts': ['low']},
        ]})['data']
        self.assertIs(got[0]['can_disable_thinking'], True)
        self.assertEqual(got[0]['supported_reasoning_levels'],
                         [{'effort': 'none'}])
        self.assertIs(got[1]['can_disable_thinking'], True)
        self.assertEqual(got[1]['supported_reasoning_levels'],
                         [{'effort': 'none'}, {'effort': 'high'}])
        self.assertNotIn('can_disable_thinking', got[2])
        self.assertEqual(got[2]['supported_reasoning_levels'],
                         [{'effort': 'low'}])

    def test_platform_efforts_feed_levels_without_inventing_fields(self) -> None:
        entry = {'id': 'trae/x', 'platform': 'trae', 'efforts': ['low', 'high']}
        got = _listing_compat_models(
            {'data': [entry]}, upstream_entries=False)['data'][0]
        self.assertNotIn('can_disable_thinking', got)
        self.assertNotIn('reasoning_supported_efforts', got)
        self.assertEqual(got['supported_reasoning_levels'],
                         [{'effort': 'low'}, {'effort': 'high'}])
        self.assertEqual(got['reasoning_options'],
                         [{'type': 'effort', 'values': ['low', 'high']}])

    def test_default_effort_is_never_rewritten(self) -> None:
        got = _listing_compat_models({'data': [
            {'id': 'a', 'can_disable_thinking': True,
             'reasoning_supported_efforts': ['low'],
             'reasoning_default_effort': 'high'},
            {'id': 'b', 'can_disable_thinking': True,
             'reasoning_default_effort': 'off'},
        ]})['data']
        self.assertEqual(got[0]['reasoning_default_effort'], 'high')
        self.assertEqual(got[1]['reasoning_default_effort'], 'off')


if __name__ == '__main__':
    unittest.main()
