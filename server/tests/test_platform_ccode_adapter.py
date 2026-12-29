"""CCode（ccode.si）平台：协议层、账号存储、目录、额度 / 用量与适配器策略。

全部离线：上游请求都替换成假实现，**不发出任何真实网络请求**。

钉住的关键事实（协议来自两个 MIT 社区实现，见 docs/reference/ccode-ref.txt）：

  · API base `https://api.ccode.si/v1`，只有 API key（Bearer）一种凭据；
  · chat 三道门槛：`User-Agent: Bun/1.4.2` +
    `x-ccode-client: ccode/1.12.9` + `messages[0]` system 开头句；
  · 只读端点 `/models` `/limits` `/key` `/usage` 带插件 UA
    `magpie-ccode/1.0.0` + `x-ccode-client`；
  · 403 只把 JSON 体 `error.code == "plan_required"` 改写成双语提示；
    其他 403（含非 JSON WAF 页）与 401 原样透传；
  · 目录空 / 失败退回内置 14 条快照（保留 `-free` 孪生并标 `free: true`）；
  · 额度按美元（5 小时 / 周 / 月三池 + 付费 plan 的 `/key` 余额），
    `used` 是已用百分比、`amount` 是已用金额（`keyToMagpie` 语义）；
  · 没有签到、网页登录或 Cookie 流程。
"""
from __future__ import annotations

import asyncio
import copy
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import httpx

from server import config, db
from server.platforms import registry
from server.platforms.base import PlatformError
from server.platforms.ccode import adapter as ccode_singleton
from server.platforms.ccode import catalog, client, constants as C, store
from server.platforms.ccode.adapter import CcodeAdapter

_KEY = 'sk-ccode-abcdefghijklmnop'
_KEY_2 = 'sk-ccode-good-token-123456'

# ── 2026-11-28 free key 真机响应实录（aqiu817 单测 fixture）──────────────
DOC_MODEL_ENTRY = {
    'id': 'glm-5.3',
    'object': 'model',
    'created': 1792271321,
    'owned_by': 'gateway',
    'display_name': 'GLM 5.3',
    'description': None,
    'context_window': 1048576,
    'max_output_tokens': 943718,
    'pricing': {
        'unit': 'credits per 1M tokens',
        'input': 1.4,
        'output': 4.4,
        'reasoning': 4.4,
        'cache_read': 0.26,
        'cache_write': None,
        'long_context': None,
    },
    'capabilities': {
        'reasoning': {
            'modes': ['none', 'effort'],
            'efforts': ['low', 'max'],
            'default': None,
        },
    },
}

DOC_FLASH_ENTRY = {
    'id': 'glm-5.3-flash',
    'object': 'model',
    'display_name': 'GLM 5.3 Flash',
    'context_window': 1048576,
    'max_output_tokens': 943717,
    'pricing': {'input': 0.15, 'output': 0.5, 'cache_read': 0.03},
    'capabilities': {'reasoning': None},
}

DOC_FREE_TWIN = {
    'id': 'glm-5.3-flash-free',
    'object': 'model',
    'display_name': 'GLM 5.3 Flash Free',
    'context_window': 1048576,
    'max_output_tokens': 943717,
    'pricing': {'input': 0.15, 'output': 0.5, 'cache_read': 0.03},
    'capabilities': {'reasoning': None},
}

DOC_LIMITS = {
    'plan': 'free',
    'windows': {
        'five_hour': {
            'used': 0.000615, 'limit': 2, 'remaining': 1.999385,
            'percent': 0, 'resets_at': '2026-11-28T17:09:08.800Z',
        },
        'weekly': {
            'used': 0.000615, 'limit': 5, 'remaining': 4.999385,
            'percent': 0, 'resets_at': '2026-12-05T12:09:08.800Z',
        },
        'monthly': {
            'used': 0.000615, 'limit': 10, 'remaining': 9.999385,
            'percent': 0, 'resets_at': '2026-12-28T12:09:08.800Z',
        },
    },
    'tiers': {'free': {}, 'paid': None, 'topup': {}},
}

DOC_KEY_FREE = {
    'id': 'fde1b542-14e5-44b4-bfbb-8ae75e942281',
    'prefix': 'sk-lg-E03J0n',
    'plan': 'free',
    'credits': {'limit': 0, 'used': 0, 'remaining': 0},
    'topup_credits': {'remaining': 0},
    'rate_limits': {
        'requests_per_minute': 30,
        'tokens_per_minute': None,
        'concurrent_requests': 4,
    },
    'expires_at': None,
}

DOC_KEY_PAID = {
    **DOC_KEY_FREE,
    'plan': 'starter',
    'credits': {'limit': 5, 'used': 1.25, 'remaining': 3.75},
}

DOC_USAGE = {
    'from': '2026-11-28',
    'to': '2026-12-28',
    'totals': {
        'requests': 12, 'input_tokens': 1000, 'output_tokens': 200,
        'cost': 0.42,
    },
    'data': [
        {
            'date': '2026-12-27', 'model': 'glm-5.3', 'requests': 3,
            'input_tokens': 300, 'output_tokens': 50,
            'reasoning_tokens': 10, 'cache_read_tokens': 20, 'cost': 0.12,
        },
    ],
}


def _response_error(status: int, *, body: object = None,
                    text: str = '') -> PlatformError:
    if body is not None:
        resp = httpx.Response(status, json=body)
    else:
        resp = httpx.Response(status, text=text)
    return client.gw.response_error(resp, resp.text,
                                    client.gw.json_or_none(resp))


class CcodeStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_derive_uid_stable_and_prefixed(self) -> None:
        first = store.derive_uid(_KEY)
        self.assertTrue(first.startswith('cc_'))
        self.assertEqual(first, store.derive_uid(f'Authorization: Bearer {_KEY}'))
        self.assertEqual(first, store.derive_uid(f'Bearer "{_KEY}"'))

    def test_normalize_key_strips_prefix_quotes(self) -> None:
        self.assertEqual(store.normalize_key('authorization: ' + _KEY), _KEY)
        self.assertEqual(store.normalize_key('Bearer ' + _KEY), _KEY)
        self.assertEqual(store.normalize_key('"' + _KEY + '"'), _KEY)
        self.assertEqual(store.normalize_key("'" + _KEY + "'"), _KEY)

    def test_public_account_hides_api_key(self) -> None:
        saved = store.save_account({'uid': 'cc_1', 'apiKey': _KEY})
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(_KEY, dumped)
        self.assertTrue(public['has_api_key'])
        self.assertTrue(public['has_token'])
        self.assertEqual(public['realm'], 'cn')
        self.assertEqual(public['platform'], 'ccode')

    def test_safe_id_rejects_traversal(self) -> None:
        for bad in ('../x', 'a/b', '', 'x' * 200):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    store.safe_id(bad)


class CcodeCatalogTest(unittest.TestCase):
    def test_seed_models_include_free_twins(self) -> None:
        rows = catalog.default_models()
        self.assertEqual(len(rows), 14)
        by_id = {m['id']: m for m in rows}
        self.assertIn('glm-5.4', by_id)
        self.assertIn('glm-5.4-free', by_id)
        self.assertIn('glm-5.3', by_id)
        self.assertIn('glm-5.3-free', by_id)
        self.assertIn('deepseek-v4.1-flash-free', by_id)
        self.assertFalse(by_id['glm-5.4']['free'])
        self.assertTrue(by_id['glm-5.4-free']['free'])
        self.assertEqual(by_id['glm-5.4']['name'], 'GLM 5.4')
        self.assertEqual(by_id['glm-5.4-free']['name'], 'GLM 5.4 Free')
        # 规格 / 价格取 aqiu817 FALLBACK_MODELS，不取 default 131072/16384。
        self.assertEqual(by_id['glm-5.3']['context_length'], 1048576)
        self.assertEqual(by_id['glm-5.3']['max_tokens'], 943718)
        self.assertTrue(by_id['glm-5.3']['reasoning'])
        self.assertEqual(by_id['glm-5.3']['thinking'],
                         {'levels': ['none', 'low', 'max']})
        self.assertEqual(by_id['glm-5.3']['cost']['input'], 1.4)
        self.assertEqual(by_id['glm-5.3']['cost']['output'], 4.4)
        self.assertEqual(by_id['glm-5.3']['cost']['cache_read'], 0.26)
        self.assertTrue(by_id['qwen-4-max']['reasoning'])
        self.assertFalse(by_id['qwen-3.8-max']['reasoning'])

    def test_doc_entry_normalizes_pricing_limits_reasoning(self) -> None:
        row = catalog.normalize([DOC_MODEL_ENTRY, DOC_FLASH_ENTRY,
                                 DOC_FREE_TWIN])
        by_id = {m['id']: m for m in row}
        self.assertEqual(set(by_id), {'glm-5.3', 'glm-5.3-flash',
                                     'glm-5.3-flash-free'})
        m = by_id['glm-5.3']
        self.assertEqual(m['name'], 'GLM 5.3')
        self.assertEqual(m['context_length'], 1048576)
        self.assertEqual(m['max_tokens'], 943718)
        self.assertTrue(m['reasoning'])
        self.assertTrue(m['tool_call'])
        self.assertEqual(m['thinking'], {'levels': ['none', 'low', 'max']})
        self.assertEqual(m['cost'], {
            'input': 1.4, 'output': 4.4, 'reasoning': 4.4,
            'cache_read': 0.26, 'cache_write': 0.0,
        })
        self.assertEqual(m['modalities'], ['text'])
        self.assertEqual(m['family'], 'openai')
        self.assertFalse(m['free'])
        self.assertTrue(by_id['glm-5.3-flash-free']['free'])
        self.assertFalse(by_id['glm-5.3-flash']['reasoning'])
        self.assertNotIn('thinking', by_id['glm-5.3-flash'])
        self.assertEqual(by_id['glm-5.3-flash']['cost']['reasoning'], 0.0)

    def test_normalize_is_idempotent_for_cached_entries(self) -> None:
        rows = catalog.default_models()
        for row in rows:
            self.assertEqual(catalog.normalize([copy.deepcopy(row)])[0], row,
                             row['id'])

    def test_aliases_modalities_and_family(self) -> None:
        rows = catalog.normalize([
            {
                'model': 'claude-sonnet-4',
                'displayName': 'Claude Sonnet 4',
                'contextWindow': 200000,
                'maxTokens': 32000,
                'pricing': {'prompt': 3, 'completion': 15},
                'capabilities': {
                    'reasoning': True,
                    'input': ['text', 'image'],
                },
            },
            {
                'id': 'limited',
                'limit': {'context': 64000, 'output': 8192},
                'capabilities': {'input': {'text': True, 'image': True}},
                'vision': True,
            },
            {
                'id': 'vision-flag',
                'vision': True,
                'reasoning': {'supported': True,
                              'efforts': ['low', 'high']},
            },
            {
                'id': 'def-bool',
                'capabilities': {'reasoning': False},
                'pricing': {'input_per_million': 2,
                            'output_per_million': 4},
            },
            {'id': 'GLM-5.3'},
            {'id': 'glm-5.3'},
            {'id': ''},
            'not-a-dict',
        ])
        by_id = {m['id']: m for m in rows}
        self.assertEqual(len(rows), 5)
        claude = by_id['claude-sonnet-4']
        self.assertEqual(claude['name'], 'Claude Sonnet 4')
        self.assertEqual(claude['family'], 'anthropic')
        self.assertEqual(claude['context_length'], 200000)
        self.assertEqual(claude['max_tokens'], 32000)
        self.assertEqual(claude['modalities'], ['text', 'image'])
        self.assertEqual(claude['cost']['input'], 3.0)
        self.assertEqual(claude['cost']['output'], 15.0)
        self.assertTrue(claude['reasoning'])
        # bool reasoning 没给 modes / efforts → 不生成不可用的档位列表。
        self.assertNotIn('thinking', claude)
        limited = by_id['limited']
        self.assertEqual(limited['context_length'], 64000)
        self.assertEqual(limited['max_tokens'], 8192)
        self.assertEqual(limited['modalities'], ['text', 'image'])
        self.assertEqual(by_id['vision-flag']['modalities'],
                         ['text', 'image'])
        self.assertEqual(by_id['vision-flag']['thinking'],
                         {'levels': ['low', 'high']})
        self.assertFalse(by_id['def-bool']['reasoning'])
        self.assertEqual(by_id['def-bool']['cost']['input'], 2.0)
        self.assertEqual(by_id['def-bool']['cost']['output'], 4.0)
        self.assertEqual(by_id['GLM-5.3']['context_length'],
                         C.FALLBACK_CONTEXT_TOKENS)
        self.assertNotIn('glm-5.3', by_id)

    def test_normalize_non_list_is_empty(self) -> None:
        self.assertEqual(catalog.normalize(None), [])
        self.assertEqual(catalog.normalize({'data': []}), [])


class CcodeClientTest(unittest.TestCase):
    def test_fmt_usd_matches_reference(self) -> None:
        self.assertEqual(client.fmt_usd(0.000615), '0.00062')
        self.assertEqual(client.fmt_usd(2), '2')
        self.assertEqual(client.fmt_usd(1.25), '1.25')
        self.assertEqual(client.fmt_usd(123.4), '123')
        self.assertEqual(client.fmt_usd(100.5), '101')   # Math.round
        self.assertEqual(client.fmt_usd(None), '0')
        self.assertEqual(client.fmt_usd(float('nan')), '0')

    def test_limits_to_magpie_maps_three_usd_windows(self) -> None:
        out = client.limits_to_magpie(DOC_LIMITS)
        self.assertEqual(out['plan'], 'CCode free')
        self.assertEqual(out['windows'], [
            {
                'name': C.WINDOW_NAMES['five_hour'],
                'used': 0.0, 'span': 5 * 3600,
                'display': '$0.00062 / $2',
                'amount': 0.000615, 'limit': 2.0, 'unit': 'usd',
                'resetsAt': 1795885748800,
            },
            {
                'name': C.WINDOW_NAMES['weekly'],
                'used': 0.0, 'span': 7 * 86400,
                'display': '$0.00062 / $5',
                'amount': 0.000615, 'limit': 5.0, 'unit': 'usd',
                'resetsAt': 1796472548800,
            },
            {
                'name': C.WINDOW_NAMES['monthly'],
                'used': 0.0, 'span': 30 * 86400,
                'display': '$0.00062 / $10',
                'amount': 0.000615, 'limit': 10.0, 'unit': 'usd',
                'resetsAt': 1798459748800,
            },
        ])
        self.assertIn('5 小时池', out['windows'][0]['name'])
        self.assertIn('周池', out['windows'][1]['name'])
        self.assertIn('月池', out['windows'][2]['name'])

    def test_limits_to_magpie_skips_zero_and_handles_empty(self) -> None:
        partial = {
            'plan': 'free',
            'windows': {
                'five_hour': {'used': 1, 'limit': 2},
                'weekly': {'used': 0, 'limit': 0},
                'monthly': None,
            },
        }
        out = client.limits_to_magpie(partial)
        self.assertEqual(len(out['windows']), 1)
        self.assertEqual(out['windows'][0]['limit'], 2.0)
        self.assertEqual(out['windows'][0]['used'], 50.0)
        self.assertNotIn('resetsAt', out['windows'][0])
        for empty in (None, {}, {'windows': {}}, {'plan': 'free'}):
            out = client.limits_to_magpie(empty)
            self.assertEqual(out['windows'], [])
            self.assertEqual(out['error'], C.EMPTY_LIMITS_ERROR)
            self.assertIn('额度响应为空', out['error'])

    def test_key_to_magpie_only_paid_balances(self) -> None:
        self.assertIsNone(client.key_to_magpie(DOC_KEY_FREE))
        self.assertIsNone(client.key_to_magpie(None))
        bal = client.key_to_magpie(DOC_KEY_PAID)
        self.assertEqual(bal, {
            'name': 'Balance / 余额',
            'used': 25.0,
            'span': 30 * 86400,
            'display': '$3.75 left of $5',
            'amount': 1.25,
            'limit': 5.0,
            'unit': 'usd',
        })
        self.assertIn('余额', bal['name'])
        fresh = client.key_to_magpie(
            {'credits': {'limit': 70, 'used': 5, 'remaining': 65}})
        self.assertEqual(fresh['used'], 7.1)
        self.assertEqual(fresh['amount'], 5.0)
        self.assertEqual(fresh['display'], '$65 left of $70')
        fallback = client.key_to_magpie({'credits': {'limit': 5, 'used': 7}})
        self.assertEqual(fallback['display'], '$0 left of $5')

    def test_parse_epoch_keeps_milliseconds(self) -> None:
        self.assertEqual(client.parse_epoch_ms('2026-11-28T17:09:08.800Z'),
                         1795885748800)
        self.assertEqual(client.parse_epoch('2026-11-28T17:09:08.800Z'),
                         1795885748)
        self.assertIsNone(client.parse_epoch(None))
        self.assertIsNone(client.parse_epoch('not-a-date'))

    def test_with_system_opening_rules(self) -> None:
        # 已有 system：开头句补前面，原内容保留；幂等。
        original = [
            {'role': 'system', 'content': 'Be concise.'},
            {'role': 'user', 'content': 'hi'},
        ]
        snapshot = copy.deepcopy(original)
        out1 = client.with_system_opening(original)
        self.assertEqual(original, snapshot)   # 未改调用方对象
        self.assertTrue(out1[0]['content'].startswith(C.SYSTEM_OPENING))
        self.assertTrue(out1[0]['content'].endswith('\n\nBe concise.'))
        self.assertEqual(out1[1], {'role': 'user', 'content': 'hi'})
        out2 = client.with_system_opening(out1)
        self.assertEqual(out2[0]['content'], out1[0]['content'])

        # 首条不是 system：unshift 到首位，原顺序保留。
        late = [
            {'role': 'user', 'content': 'a'},
            {'role': 'system', 'content': 'Be concise.'},
        ]
        out3 = client.with_system_opening(late)
        self.assertEqual(out3[0], {'role': 'system',
                                   'content': C.SYSTEM_OPENING})
        self.assertEqual(out3[1]['content'], 'a')
        self.assertEqual(out3[2]['content'], 'Be concise.')
        self.assertEqual(len(late), 2)         # 原列表未变

        # 空 / 非数组安全。
        self.assertEqual(client.with_system_opening([])[0]['content'],
                         C.SYSTEM_OPENING)
        self.assertEqual(client.with_system_opening(None)[0]['content'],
                         C.SYSTEM_OPENING)
        self.assertEqual(client.with_system_opening('nope')[0]['content'],
                         C.SYSTEM_OPENING)

        # 首条 system 的 content 不是字符串：原样返回列表副本，不改写。
        blocks = [{'role': 'system',
                   'content': [{'type': 'text', 'text': 'x'}]},
                  {'role': 'user', 'content': 'hi'}]
        out4 = client.with_system_opening(blocks)
        self.assertIsNot(out4, blocks)
        self.assertEqual(out4, blocks)
        self.assertEqual(out4[0]['content'], [{'type': 'text', 'text': 'x'}])

    def test_inject_opening_does_not_mutate_payload(self) -> None:
        payload = {
            'model': 'glm-5.3-flash',
            'messages': [{'role': 'user', 'content': 'hi'}],
            'temperature': 0.2,
        }
        snapshot = copy.deepcopy(payload)
        out = client.inject_opening(payload)
        self.assertEqual(payload, snapshot)
        self.assertIsNot(out, payload)
        self.assertEqual(out['model'], 'glm-5.3-flash')
        self.assertEqual(out['temperature'], 0.2)
        self.assertEqual(out['messages'][0], {
            'role': 'system', 'content': C.SYSTEM_OPENING})
        self.assertEqual(out['messages'][1]['content'], 'hi')
        # 非对象原样返回
        self.assertEqual(client.inject_opening('x'), 'x')

    def test_chat_sends_gate_headers_and_injects_opening(self) -> None:
        seen: dict = {}

        async def fake_chat_json(url, *, headers, body, proxy, timeout, lane,
                                 label):
            seen.update(url=url, headers=headers, body=body, proxy=proxy,
                        timeout=timeout, lane=lane, label=label)
            return {'choices': [{'message': {'content': 'ok'}}]}

        payload = {'model': 'glm-5.3-flash',
                   'messages': [{'role': 'user', 'content': 'hi'}]}
        snapshot = copy.deepcopy(payload)
        with mock.patch.object(client.gw, 'chat_json', new=fake_chat_json):
            out = asyncio.run(client.chat({'key': _KEY}, payload,
                                          proxy='http://p', timeout=42))
        self.assertEqual(out['choices'][0]['message']['content'], 'ok')
        self.assertEqual(payload, snapshot)
        self.assertEqual(seen['url'], C.BASE_URL + C.CHAT_PATH)
        self.assertEqual(seen['headers']['Authorization'], f'Bearer {_KEY}')
        self.assertEqual(seen['headers']['User-Agent'], 'Bun/1.4.2')
        self.assertEqual(seen['headers']['x-ccode-client'], 'ccode/1.12.9')
        self.assertEqual(seen['proxy'], 'http://p')
        self.assertEqual(seen['timeout'], 42)
        sent = seen['body']
        self.assertEqual(sent['messages'][0]['role'], 'system')
        self.assertTrue(sent['messages'][0]['content'].startswith(
            C.SYSTEM_OPENING))
        self.assertEqual(sent['messages'][1]['content'], 'hi')

    def test_chat_requires_key(self) -> None:
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(client.chat({}, {'messages': []}))
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(caught.exception.code, 'login_expired')

    def test_open_chat_sends_gate_headers_and_injects_opening(self) -> None:
        seen: dict = {}
        sentinel = object()

        async def fake_open_stream(url, *, headers, body, proxy, idle_timeout,
                                   lane, label):
            seen.update(url=url, headers=headers, body=body, proxy=proxy,
                        idle_timeout=idle_timeout)
            return sentinel

        payload = {'model': 'glm-5.3-flash', 'stream': True,
                   'messages': [{'role': 'user', 'content': 'hi'}]}
        with mock.patch.object(client.gw, 'open_stream', new=fake_open_stream):
            out = asyncio.run(client.open_chat({'key': _KEY}, payload,
                                               idle_timeout=9))
        self.assertIs(out, sentinel)
        self.assertEqual(seen['headers']['User-Agent'], 'Bun/1.4.2')
        self.assertEqual(seen['headers']['x-ccode-client'], 'ccode/1.12.9')
        self.assertEqual(seen['headers']['Accept'], 'text/event-stream')
        self.assertEqual(seen['idle_timeout'], 9)
        self.assertEqual(seen['body']['messages'][0]['role'], 'system')
        self.assertEqual(len(payload['messages']), 1)   # 调用方未被污染

    def test_plan_required_403_is_rewritten(self) -> None:
        upstream = _response_error(403, body={
            'error': {
                'message': 'Free usage works in the CCode app only…',
                'type': 'permission_error',
                'code': 'plan_required',
            },
        })
        # response_error 把 403 映成 status=401；改写只看 payload.error.code。
        self.assertEqual(upstream.status, 401)
        self.assertEqual(upstream.code, 'login_expired')

        async def fake_chat_json(*args, **kwargs):
            raise upstream

        with mock.patch.object(client.gw, 'chat_json', new=fake_chat_json):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(client.chat({'key': _KEY}, {
                    'messages': [{'role': 'user', 'content': 'hi'}]}))
        exc = caught.exception
        self.assertEqual(exc.status, 403)
        self.assertEqual(exc.code, 'plan_required')
        self.assertEqual(exc.message, C.PLAN_REQUIRED_TEXT)
        self.assertIn('Starter 或 Pro', exc.message)
        self.assertIn('free plan', exc.message)
        self.assertEqual(exc.payload['error']['code'], 'plan_required')

    def test_plan_required_403_is_rewritten_for_streams_too(self) -> None:
        upstream = _response_error(403, body={
            'error': {'message': 'no', 'code': 'plan_required'},
        })

        async def fake_open_stream(*args, **kwargs):
            raise upstream

        with mock.patch.object(client.gw, 'open_stream',
                               new=fake_open_stream):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(client.open_chat({'key': _KEY}, {
                    'stream': True, 'messages': []}))
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(caught.exception.code, 'plan_required')
        self.assertEqual(caught.exception.message, C.PLAN_REQUIRED_TEXT)

    def test_other_403_and_401_and_non_json_pass_through(self) -> None:
        def run_with(error: PlatformError) -> PlatformError:
            async def inner() -> PlatformError:
                async def fake_chat_json(*args, **kwargs):
                    raise error

                with mock.patch.object(client.gw, 'chat_json',
                                       new=fake_chat_json):
                    try:
                        await client.chat({'key': _KEY}, {
                            'messages': [{'role': 'user', 'content': 'hi'}]})
                    except PlatformError as caught:
                        return caught
                raise AssertionError('expected PlatformError')

            return asyncio.run(inner())

        # 非 plan_required 的 403（如 model_not_allowed）原样透传。
        other = _response_error(403, body={
            'error': {'message': 'Your plan does not include this model',
                      'type': 'permission_error',
                      'code': 'model_not_allowed'},
        })
        exc = run_with(other)
        self.assertIs(exc, other)
        self.assertEqual(exc.status, 401)
        self.assertEqual(exc.code, 'login_expired')
        self.assertEqual(exc.payload['error']['code'], 'model_not_allowed')
        self.assertNotEqual(exc.message, C.PLAN_REQUIRED_TEXT)

        # 非 JSON 的 403（WAF / Cloudflare 页）不改写成升级提示。
        html = _response_error(
            403, text='<html>gateway exploded</html>')
        self.assertIsNone(html.payload)
        exc = run_with(html)
        self.assertIs(exc, html)
        self.assertNotEqual(exc.code, 'plan_required')
        self.assertIn('gateway exploded', exc.message)

        # 401 原样透传（网关靠它标账号失效）。
        unauthorized = _response_error(401, text='unauthorized')
        exc = run_with(unauthorized)
        self.assertIs(exc, unauthorized)
        self.assertEqual(exc.status, 401)
        self.assertEqual(exc.code, 'login_expired')

        # 手工构造 payload 不是 dict 的 403 也不改写。
        bare = PlatformError('forbidden', status=401, code='login_expired',
                             payload='plan_required')
        exc = run_with(bare)
        self.assertIs(exc, bare)

    def test_parse_models_and_fetch_endpoints(self) -> None:
        self.assertEqual(
            [m['id'] for m in client.parse_models(
                {'data': [{'id': 'a'}, 'b']})], ['a', 'b'])
        self.assertEqual(
            [m['id'] for m in client.parse_models({'models': ['x']})], ['x'])
        self.assertEqual(client.parse_models(
            {'data': [DOC_MODEL_ENTRY, {'id': 'glm-5.3'}]}),
            [DOC_MODEL_ENTRY])
        self.assertEqual(client.parse_models({'data': []}), [])
        self.assertEqual(client.parse_models({'bad': 1}), [])
        self.assertEqual(client.parse_models(None), [])

        calls: list[dict] = []

        async def fake_get_json(url, *, headers, proxy, timeout, lane, label):
            calls.append({'url': url, 'headers': headers, 'proxy': proxy,
                          'timeout': timeout, 'lane': lane, 'label': label})
            if url.endswith('/models'):
                return {'data': [DOC_MODEL_ENTRY]}
            if url.endswith('/limits'):
                return DOC_LIMITS
            if url.endswith('/key'):
                return DOC_KEY_FREE
            return DOC_USAGE

        with mock.patch.object(client.gw, 'get_json', new=fake_get_json):
            models = asyncio.run(client.fetch_models({'key': _KEY}))
            limits = asyncio.run(client.fetch_limits({'key': _KEY}))
            key = asyncio.run(client.fetch_key({'key': _KEY}))
            usage = asyncio.run(client.fetch_usage({'key': _KEY}, days=7))
            fallback_days = asyncio.run(
                client.fetch_usage({'key': _KEY}, days=0))

        self.assertEqual(models, [DOC_MODEL_ENTRY])
        self.assertEqual(limits, DOC_LIMITS)
        self.assertEqual(key, DOC_KEY_FREE)
        self.assertEqual(usage, DOC_USAGE)
        self.assertEqual(fallback_days, DOC_USAGE)
        urls = [c['url'] for c in calls]
        self.assertEqual(urls, [
            C.BASE_URL + '/models',
            C.BASE_URL + '/limits',
            C.BASE_URL + '/key',
            C.BASE_URL + '/usage?days=7',
            C.BASE_URL + '/usage?days=30',
        ])
        for call in calls:
            self.assertEqual(call['headers']['Authorization'],
                             f'Bearer {_KEY}')
            self.assertEqual(call['headers']['User-Agent'], 'magpie-ccode/1.0.0')
            self.assertEqual(call['headers']['x-ccode-client'], 'ccode/1.12.9')
            self.assertEqual(call['lane'], 'ccode')

    def test_fetch_endpoints_require_key(self) -> None:
        for fn in (client.fetch_models, client.fetch_limits,
                   client.fetch_key, client.fetch_usage):
            with self.subTest(fn=fn.__name__):
                with self.assertRaises(PlatformError) as caught:
                    asyncio.run(fn({}))
                self.assertEqual(caught.exception.status, 401)
                self.assertEqual(caught.exception.code, 'login_expired')

    def test_usage_to_snapshot(self) -> None:
        snap = client.usage_to_snapshot(DOC_USAGE)
        self.assertEqual(snap['from'], '2026-11-28')
        self.assertEqual(snap['to'], '2026-12-28')
        self.assertEqual(snap['totals'], {
            'requests': 12, 'input_tokens': 1000, 'output_tokens': 200,
            'cost': 0.42,
        })
        self.assertEqual(snap['days'], [{
            'date': '2026-12-27', 'model': 'glm-5.3', 'requests': 3,
            'input_tokens': 300, 'output_tokens': 50,
            'reasoning_tokens': 10, 'cache_read_tokens': 20, 'cost': 0.12,
        }])
        self.assertEqual(client.usage_to_snapshot(None), {})


class CcodeAdapterTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._orig_db = config.DB_PATH
        config.DB_PATH = Path(self.tmp.name) / 'a.db'
        db._conn = None
        db.connect()
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)
        self.adapter = CcodeAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        uid = str(overrides.pop('uid', 'cc_1'))
        data = {'uid': uid,
                'apiKey': overrides.pop('apiKey', _KEY)}
        data.update(overrides)
        store.save_account(data)
        return data

    # ── 导入 ──────────────────────────────────────────────
    def test_import_strips_bearer_and_hides_key(self) -> None:
        public = self.adapter.import_account({'key': f'Bearer {_KEY}'})
        self.assertTrue(public['uid'].startswith('cc_'))
        self.assertTrue(public['has_api_key'])
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(_KEY, dumped)
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['apiKey'], _KEY)
        self.assertEqual(raw['loginState'], '正常')
        self.assertEqual(raw['source'], 'manual')

    def test_import_accepts_nested_and_alternate_keys(self) -> None:
        nested = self.adapter.import_account({
            'account': {'api_key': _KEY, 'nickname': '小C',
                        'email': 'a@b.c', 'proxy': 'http://p'},
        })
        uid = nested['uid']
        raw = store.read_account(uid)
        self.assertEqual(raw['apiKey'], _KEY)
        self.assertEqual(raw['nickname'], '小C')
        self.assertEqual(raw['email'], 'a@b.c')
        self.assertEqual(raw['proxy'], 'http://p')
        header = self.adapter.import_account({
            'Authorization': f'authorization: Bearer {_KEY}'})
        self.assertEqual(header['uid'], uid)
        self.assertEqual(len(self.adapter.list_accounts()), 1)

    def test_import_same_key_overwrites_and_clears_cache(self) -> None:
        self._seed(uid='cc_1')
        self.adapter._credits['cc_1'] = (time.time() + 60, {'cached': True})
        first = self.adapter.import_account({'apiKey': _KEY})
        second = self.adapter.import_account({'apiKey': _KEY, 'name': 'n'})
        self.assertEqual(first['uid'], second['uid'])
        self.assertEqual(len(self.adapter.list_accounts()), 1)
        self.assertEqual(second['name'], 'n')
        self.assertNotIn('cc_1', self.adapter._credits)

    def test_import_rejects_missing_key_bad_uid_non_dict(self) -> None:
        for payload in ({'nickname': 'x'}, {'uid': '../evil', 'key': _KEY},
                        'not-json'):
            with self.subTest(payload=payload):
                with self.assertRaises(PlatformError) as caught:
                    self.adapter.import_account(payload)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.status, 400)
                self.assertEqual(caught.exception.code, 'invalid_account')

    # ── 签到 / 能力 ───────────────────────────────────────
    def test_checkin_is_unsupported(self) -> None:
        self._seed(uid='cc_1')
        with self.assertRaises(PlatformError) as caught:
            asyncio.run(self.adapter.checkin('cc_1'))
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual(caught.exception.code, 'checkin_unsupported')
        self.assertIn('没有签到', caught.exception.message)

    def test_capabilities_and_registration(self) -> None:
        self.assertEqual(self.adapter.name, 'ccode')
        self.assertEqual(self.adapter.label, 'CCode')
        self.assertFalse(self.adapter.supports_checkin)
        self.assertFalse(self.adapter.supports_web_login)
        self.assertFalse(self.adapter.supports_cookie_import)
        self.assertTrue(self.adapter.supports_key_import)
        self.assertEqual(self.adapter.import_fields, ('key',))
        self.assertFalse(self.adapter.realm_aware)
        self.assertEqual(self.adapter.unit, 'usd')
        self.assertEqual(self.adapter.homepage, 'https://ccode.si')
        self.assertIs(registry.get('ccode'), ccode_singleton)
        self.assertEqual(registry.route_model('ccode/glm-5.4'),
                         ('ccode', 'glm-5.4', None))

    # ── 刷新 / 探活 ───────────────────────────────────────
    def test_refresh_account_updates_key_metadata(self) -> None:
        self._seed(uid='cc_1')

        async def fake_key(auth, **kwargs):
            return DOC_KEY_FREE

        with mock.patch.object(client, 'fetch_key', new=fake_key):
            public = asyncio.run(self.adapter.refresh_account('cc_1'))
        raw = store.read_account('cc_1')
        self.assertEqual(raw['loginState'], '正常')
        self.assertEqual(raw['lastRefreshError'], '')
        self.assertEqual(raw['keyId'], DOC_KEY_FREE['id'])
        self.assertEqual(raw['keyPrefix'], DOC_KEY_FREE['prefix'])
        self.assertEqual(raw['keyPlan'], 'free')
        self.assertEqual(raw['rateLimits'], DOC_KEY_FREE['rate_limits'])
        self.assertTrue(raw.get('refreshedAt'))
        self.assertEqual(public['uid'], 'cc_1')
        blob = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(_KEY, blob)

    def test_refresh_account_401_marks_expired(self) -> None:
        self._seed(uid='cc_1')

        async def fake_key(auth, **kwargs):
            raise PlatformError('API key invalid', status=401,
                                code='login_expired')

        with mock.patch.object(client, 'fetch_key', new=fake_key):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.refresh_account('cc_1'))
        self.assertEqual(caught.exception.status, 401)
        self.assertEqual(caught.exception.code, 'login_expired')
        raw = store.read_account('cc_1')
        self.assertEqual(raw['loginState'], '登录已失效')
        self.assertIn('API key invalid', raw['lastRefreshError'])
        self.assertFalse(store.is_disabled(raw))

    def test_refresh_account_clears_credits_cache(self) -> None:
        self._seed(uid='cc_1')
        self.adapter._credits['cc_1'] = (time.time() + 60, {'cached': True})

        async def fake_key(auth, **kwargs):
            return DOC_KEY_FREE

        with mock.patch.object(client, 'fetch_key', new=fake_key):
            asyncio.run(self.adapter.refresh_account('cc_1'))
        self.assertNotIn('cc_1', self.adapter._credits)

    # ── 额度 / 余额 ───────────────────────────────────────
    def test_credits_free_key_uses_monthly_pool(self) -> None:
        self._seed(uid='cc_1')
        calls = {'limits': 0, 'key': 0}

        async def fake_limits(auth, **kwargs):
            calls['limits'] += 1
            return DOC_LIMITS

        async def fake_key(auth, **kwargs):
            calls['key'] += 1
            return DOC_KEY_FREE

        with mock.patch.object(client, 'fetch_limits', new=fake_limits), \
                mock.patch.object(client, 'fetch_key', new=fake_key):
            out = asyncio.run(self.adapter.credits('cc_1'))
            again = asyncio.run(self.adapter.credits('cc_1'))
        self.assertEqual(calls, {'limits': 1, 'key': 1})
        self.assertEqual(out, again)
        self.assertEqual(out['uid'], 'cc_1')
        self.assertEqual(out['realm'], 'cn')
        self.assertEqual(out['unit'], 'usd')
        self.assertEqual(out['credits'], 10)          # int(round(9.999385))
        self.assertAlmostEqual(out['remain'], 9.999385)
        self.assertEqual(out['limit'], 10.0)
        self.assertAlmostEqual(out['used'], 0.000615)
        self.assertEqual(out['source'], 'ccode/limits+key')
        self.assertEqual(out['plan_name'], 'CCode free')
        self.assertIsNone(out['checkin_credits'])
        self.assertFalse(out['checked_in'])
        self.assertFalse(out['checkin_included'])
        self.assertEqual(len(out['windows']), 3)      # free key 无余额窗口
        self.assertEqual([w['limit'] for w in out['windows']], [2.0, 5.0, 10.0])
        self.assertEqual(out['expires'], [
            {'amount': 1.999385, 'expire_at': 1795885748,
             'label': C.WINDOW_NAMES['five_hour']},
            {'amount': 4.999385, 'expire_at': 1796472548,
             'label': C.WINDOW_NAMES['weekly']},
            {'amount': 9.999385, 'expire_at': 1798459748,
             'label': C.WINDOW_NAMES['monthly']},
        ])
        self.assertEqual(out['next_expire_at'], 1795885748)

    def test_credits_paid_key_adds_balance_window_and_primary(self) -> None:
        self._seed(uid='cc_1')
        limits = copy.deepcopy(DOC_LIMITS)
        limits['plan'] = 'starter'

        async def fake_limits(auth, **kwargs):
            return limits

        async def fake_key(auth, **kwargs):
            return DOC_KEY_PAID

        with mock.patch.object(client, 'fetch_limits', new=fake_limits), \
                mock.patch.object(client, 'fetch_key', new=fake_key):
            out = asyncio.run(self.adapter.credits('cc_1'))
        self.assertEqual(out['plan_name'], 'CCode starter')
        self.assertEqual(out['limit'], 5.0)
        self.assertEqual(out['used'], 1.25)
        self.assertEqual(out['remain'], 3.75)
        self.assertEqual(out['credits'], 4)          # int(round(3.75))
        self.assertEqual(len(out['windows']), 4)
        bal = out['windows'][3]
        self.assertEqual(bal['name'], 'Balance / 余额')
        self.assertEqual(bal['display'], '$3.75 left of $5')
        self.assertEqual(bal['used'], 25.0)
        self.assertEqual(bal['amount'], 1.25)
        self.assertEqual(bal['limit'], 5.0)
        self.assertEqual(bal['unit'], 'usd')

    def test_credits_skips_windows_without_remaining_or_reset(self) -> None:
        self._seed(uid='cc_1')
        limits = {
            'plan': 'free',
            'windows': {
                'five_hour': {'used': 2, 'limit': 2,
                              'resets_at': '2026-11-28T17:09:08.800Z'},
                'weekly': {'used': 0, 'limit': 5, 'remaining': 5},
                'monthly': {'used': 0, 'limit': 0},
            },
        }

        async def fake_limits(auth, **kwargs):
            return limits

        async def fake_key(auth, **kwargs):
            return DOC_KEY_FREE

        with mock.patch.object(client, 'fetch_limits', new=fake_limits), \
                mock.patch.object(client, 'fetch_key', new=fake_key):
            out = asyncio.run(self.adapter.credits('cc_1'))
        self.assertEqual(out['expires'], [])         # 两池不进 expires
        self.assertIsNone(out['next_expire_at'])
        self.assertEqual(out['remain'], 0.0)         # monthly limit=0 → 0
        self.assertIsNone(out['limit'])

    def test_credits_survives_one_endpoint_failure(self) -> None:
        self._seed(uid='cc_1')

        async def fake_limits(auth, **kwargs):
            return DOC_LIMITS

        async def fake_key(auth, **kwargs):
            raise PlatformError('key down', status=502,
                                code='upstream_error')

        with mock.patch.object(client, 'fetch_limits', new=fake_limits), \
                mock.patch.object(client, 'fetch_key', new=fake_key):
            out = asyncio.run(self.adapter.credits('cc_1'))
        self.assertAlmostEqual(out['remain'], 9.999385)
        self.assertEqual(len(out['windows']), 3)

    def test_credits_401_raises(self) -> None:
        self._seed(uid='cc_1')

        async def fake_limits(auth, **kwargs):
            raise PlatformError('unauthorized', status=401,
                                code='login_expired')

        async def no_key(*args, **kwargs):
            raise AssertionError('401 后不该再查 /key')

        with mock.patch.object(client, 'fetch_limits', new=fake_limits), \
                mock.patch.object(client, 'fetch_key', new=no_key):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.credits('cc_1'))
        self.assertEqual(caught.exception.status, 401)

    # ── 用量 ──────────────────────────────────────────────
    def test_usage_success_includes_credit_and_api_usage(self) -> None:
        self._seed(uid='cc_1')
        seen: dict = {}

        async def fake_limits(auth, **kwargs):
            return DOC_LIMITS

        async def fake_key(auth, **kwargs):
            return DOC_KEY_FREE

        async def fake_usage(auth, *, days=30, **kwargs):
            seen['auth'] = auth
            seen['days'] = days
            return DOC_USAGE

        with mock.patch.object(client, 'fetch_limits', new=fake_limits), \
                mock.patch.object(client, 'fetch_key', new=fake_key), \
                mock.patch.object(client, 'fetch_usage', new=fake_usage):
            out = asyncio.run(self.adapter.usage('cc_1'))
        self.assertEqual(out['uid'], 'cc_1')
        self.assertEqual(out['session_usage']['available'], 9.999385)
        self.assertTrue(out['entitlement']['quota_known'])
        self.assertEqual(out['entitlement']['remaining'], 9.999385)
        self.assertEqual(out['entitlement']['limit'], 10.0)
        self.assertAlmostEqual(out['entitlement']['used'], 0.000615)
        self.assertEqual(out['api_usage']['totals']['requests'], 12)
        self.assertEqual(out['api_usage']['days'][0]['model'], 'glm-5.3')
        self.assertEqual(out['errors'], [])
        self.assertEqual(seen['auth'], {'key': _KEY})
        self.assertEqual(seen['days'], 30)

    def test_usage_without_key_reports_error(self) -> None:
        self._seed(uid='cc_1', apiKey='')
        out = asyncio.run(self.adapter.usage('cc_1'))
        self.assertIsNone(out['session_usage'])
        self.assertIsNone(out['entitlement'])
        self.assertEqual(out['errors'][0]['endpoint'], 'key')
        self.assertEqual(out['errors'][0]['code'], 'login_expired')

    def test_usage_credits_failure_falls_back_and_records_errors(self) -> None:
        self._seed(uid='cc_1')

        async def fail_limits(auth, **kwargs):
            raise PlatformError('limits down', status=502,
                                code='upstream_error')

        async def fail_key(auth, **kwargs):
            raise PlatformError('key down', status=502,
                                code='upstream_error')

        async def fake_usage(auth, **kwargs):
            return DOC_USAGE

        with mock.patch.object(client, 'fetch_limits', new=fail_limits), \
                mock.patch.object(client, 'fetch_key', new=fail_key), \
                mock.patch.object(client, 'fetch_usage', new=fake_usage):
            out = asyncio.run(self.adapter.usage('cc_1'))
        self.assertIsNone(out['session_usage'])
        self.assertFalse(out['entitlement']['quota_known'])
        self.assertTrue(out['entitlement']['api_key'])
        self.assertNotEqual(out['entitlement']['api_key'], _KEY)
        self.assertEqual(out['errors'][0]['endpoint'], 'limits+key')
        self.assertEqual(out['errors'][0]['message'], 'limits down')
        self.assertEqual(out['api_usage']['totals']['requests'], 12)

    def test_usage_usage_endpoint_failure_does_not_fail_credits(self) -> None:
        self._seed(uid='cc_1')

        async def fake_limits(auth, **kwargs):
            return DOC_LIMITS

        async def fake_key(auth, **kwargs):
            return DOC_KEY_FREE

        async def fail_usage(auth, **kwargs):
            raise PlatformError('usage down', status=502,
                                code='upstream_error')

        with mock.patch.object(client, 'fetch_limits', new=fake_limits), \
                mock.patch.object(client, 'fetch_key', new=fake_key), \
                mock.patch.object(client, 'fetch_usage', new=fail_usage):
            out = asyncio.run(self.adapter.usage('cc_1'))
        self.assertTrue(out['entitlement']['quota_known'])
        self.assertEqual(out['session_usage']['available'], 9.999385)
        self.assertEqual([e['endpoint'] for e in out['errors']], ['usage'])
        self.assertNotIn('api_usage', out)
        blob = json.dumps(out, ensure_ascii=False)
        self.assertNotIn(_KEY, blob)

    # ── 对话（网关骨架，mock 客户端）──────────────────────
    def test_chat_uses_api_key_and_preserves_body(self) -> None:
        self._seed(uid='cc_1')
        seen: dict = {}

        async def fake_chat(auth, payload, **kwargs):
            seen['auth'] = auth
            seen['payload'] = payload
            return {'choices': [{'message': {'content': 'hi'}}],
                    'usage': {'total_tokens': 3}}

        body = {'messages': [{'role': 'user', 'content': 'hello'}]}
        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat('glm-5.4', body))
        self.assertEqual(seen['auth'], {'key': _KEY})
        self.assertEqual(seen['payload']['model'], 'glm-5.4')
        self.assertEqual(body, {
            'messages': [{'role': 'user', 'content': 'hello'}]})
        self.assertEqual(result.payload['choices'][0]['message']['content'],
                         'hi')
        self.assertEqual(result.model, 'ccode/glm-5.4')
        self.assertEqual(result.account_hint, 'cc_1')
        self.assertEqual(result.usage['total_tokens'], 3)

    def test_plan_required_403_tries_next_account_without_expiring(self) -> None:
        self._seed(uid='cc_1', apiKey=_KEY, weight=100)
        self._seed(uid='cc_2', apiKey=_KEY_2, weight=1)

        async def fake_chat(auth, payload, **kwargs):
            if auth['key'] == _KEY:
                raise PlatformError(C.PLAN_REQUIRED_TEXT, status=403,
                                    code='plan_required')
            return {'choices': [{'message': {'content': 'from cc_2'}}],
                    'usage': {'total_tokens': 1}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'glm-5.4', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(result.account_hint, 'cc_2')
        raw = store.read_account('cc_1')
        self.assertEqual(raw.get('loginState', ''), '')
        self.assertNotEqual(raw.get('loginState'), '登录已失效')
        self.assertFalse(store.is_cooling(raw))

    def test_plan_required_on_single_account_raises_403(self) -> None:
        self._seed(uid='cc_1')

        async def fake_chat(auth, payload, **kwargs):
            raise PlatformError(C.PLAN_REQUIRED_TEXT, status=403,
                                code='plan_required')

        with mock.patch.object(client, 'chat', new=fake_chat):
            with self.assertRaises(PlatformError) as caught:
                asyncio.run(self.adapter.chat(
                    'glm-5.4', {'messages': []}))
        self.assertEqual(caught.exception.status, 403)
        self.assertEqual(caught.exception.code, 'plan_required')
        raw = store.read_account('cc_1')
        self.assertNotEqual(raw.get('loginState'), '登录已失效')
        self.assertFalse(store.is_cooling(raw))

    def test_chat_401_marks_account_expired_and_skips(self) -> None:
        self._seed(uid='cc_1', apiKey=_KEY, weight=100)
        self._seed(uid='cc_2', apiKey=_KEY_2, weight=1)

        async def fake_chat(auth, payload, **kwargs):
            if auth['key'] == _KEY:
                raise PlatformError('unauthorized', status=401,
                                    code='login_expired')
            return {'choices': [{'message': {'content': 'from cc_2'}}],
                    'usage': {'total_tokens': 1}}

        with mock.patch.object(client, 'chat', new=fake_chat):
            result = asyncio.run(self.adapter.chat(
                'glm-5.4', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(result.account_hint, 'cc_2')
        raw = store.read_account('cc_1')
        self.assertEqual(raw['loginState'], '登录已失效')
        self.assertFalse(store.is_disabled(raw))

    def test_chat_stream_passthrough_and_usage_scan(self) -> None:
        self._seed(uid='cc_1')

        class _StreamResp:
            def __init__(self) -> None:
                self.closed = False

            async def aiter_bytes(self):
                yield b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                yield (b'data: {"choices":[],"usage":{"total_tokens":7}}\n\n'
                       b'data: [DONE]\n\n')

            async def aclose(self) -> None:
                self.closed = True

        resp = _StreamResp()

        async def fake_open(auth, payload, **kwargs):
            return resp

        async def consume():
            result = await self.adapter.chat(
                'glm-5.4',
                {'stream': True,
                 'messages': [{'role': 'user', 'content': 'hello'}]})
            chunks = [chunk async for chunk in result.raw_stream]
            await result.aclose()
            return result, b''.join(chunks)

        with mock.patch.object(client, 'open_chat', new=fake_open):
            result, data = asyncio.run(consume())
        self.assertEqual(result.model, 'ccode/glm-5.4')
        self.assertEqual(result.usage['total_tokens'], 7)
        self.assertIsNotNone(result.first_token_ms)
        self.assertIn(b'"content":"hi"', data)
        self.assertTrue(resp.closed)

    # ── 模型目录 ──────────────────────────────────────────
    def test_list_models_live_normalizes_and_prefixes(self) -> None:
        self._seed(uid='cc_1')

        async def fake_models(auth, **kwargs):
            return [DOC_MODEL_ENTRY, DOC_FLASH_ENTRY, DOC_FREE_TWIN]

        with mock.patch.object(client, 'fetch_models', new=fake_models):
            models = asyncio.run(self.adapter.list_models())
        ids = [m['id'] for m in models]
        self.assertEqual(ids, [
            'ccode/glm-5.3', 'ccode/glm-5.3-flash',
            'ccode/glm-5.3-flash-free',
        ])
        m = models[0]
        self.assertEqual(m['model_name'], 'glm-5.3')
        self.assertEqual(m['name'], 'GLM 5.3')
        self.assertEqual(m['platform'], 'ccode')
        self.assertEqual(m['realm'], 'cn')
        self.assertEqual(m['context_window'], 1048576)
        self.assertEqual(m['max_tokens'], 943718)
        self.assertTrue(m['supports_reasoning'])
        self.assertTrue(m['tool_call'])
        self.assertEqual(m['modalities'], {'input': ['text']})
        self.assertFalse(m['attachment'])
        self.assertEqual(m['thinking'], {'levels': ['none', 'low', 'max']})

    def test_list_models_empty_catalog_falls_back_to_seed(self) -> None:
        self._seed(uid='cc_1')

        async def fake_models(auth, **kwargs):
            return []

        with mock.patch.object(client, 'fetch_models', new=fake_models):
            models = asyncio.run(self.adapter.list_models())
        ids = [m['id'] for m in models]
        self.assertEqual(len(ids), len(C.SEED_MODELS))
        self.assertIn('ccode/glm-5.4', ids)
        self.assertIn('ccode/glm-5.4-free', ids)
        self.assertIn('ccode/glm-5.3', ids)
        self.assertIn('ccode/kimi-k3.1-pro-free', ids)

    def test_list_models_upstream_failure_falls_back_to_seed(self) -> None:
        self._seed(uid='cc_1')

        async def fake_models(auth, **kwargs):
            raise PlatformError('upstream down', status=502,
                                code='upstream_error')

        with mock.patch.object(client, 'fetch_models', new=fake_models):
            models = asyncio.run(self.adapter.list_models())
        self.assertIn('ccode/glm-5.4', [m['id'] for m in models])
        self.assertEqual(len(models), len(C.SEED_MODELS))

    def test_list_models_without_accounts_falls_back_to_seed(self) -> None:
        models = asyncio.run(self.adapter.list_models())
        self.assertIn('ccode/glm-5.4', [m['id'] for m in models])
        self.assertEqual(len(models), len(C.SEED_MODELS))

    def test_cached_models_are_re_normalized_idempotently(self) -> None:
        self._seed(uid='cc_1')

        async def fake_models(auth, **kwargs):
            return [DOC_MODEL_ENTRY]

        with mock.patch.object(client, 'fetch_models', new=fake_models):
            first = asyncio.run(self.adapter.list_models(refresh=True))
            second = asyncio.run(self.adapter.list_models())
        self.assertEqual(first, second)
        self.assertEqual(first[0]['id'], 'ccode/glm-5.3')
        self.assertTrue(first[0]['supports_reasoning'])


if __name__ == '__main__':  # pragma: no cover
    unittest.main()
