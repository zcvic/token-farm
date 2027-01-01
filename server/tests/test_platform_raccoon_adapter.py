"""商汤小浣熊（raccoon）：账号存储、目录、token 轮换、签到与对话策略。

全部离线：刷新 / 对话 / 积分接口都替换成假客户端。这里钉住几件最容易接错的
协议事实：

  · refresh token 是**一次性**的：刷新结果必须**先落盘再使用**；
  · 未知模型上游会静默回落默认模型并 200，必须本地按目录拒绝；
  · v2 流式失败要退回 v1 非流式，再由 `synthesize_stream` 合成 SSE；
  · 签到：1.2.x 靠桌面端 `setting_info` 触发后核对账单；1.3.0 另有
    `points/v2/daily-claim` 显式领取（需要前端阿里云滑块验证码）；
  · 积分只按「北京时间当天、points > 0」的条目汇总（01:30 前今天/前一天都算）；
  · 1.3.6 新增 IAM 登录态（200901 自动 `iam/confirm` 后重试）与桌面端
    `sessionPoints` / `runtime/hb`；IAM access **不可 refresh**，到期只能重登。
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import time
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import httpx

from server import config, db
from server.platforms.base import PlatformChat, PlatformError
from server.platforms.raccoon import catalog, client, constants as C, store
from server.platforms.raccoon.adapter import (
    CREDITS_COOLDOWN_SECONDS, RaccoonAdapter)
from server.platforms import settings as runtime_settings

_BEIJING = timezone(timedelta(hours=8))


def _jwt(**payload) -> str:
    header = {'alg': 'none', 'typ': 'JWT'}
    body = {'exp': int(time.time()) + 3600, 'user_id': 'user-1'}
    body.update(payload)

    def encode(value: dict) -> str:
        raw = json.dumps(value, separators=(',', ':')).encode('utf-8')
        return base64.urlsafe_b64encode(raw).rstrip(b'=').decode('ascii')

    return f'{encode(header)}.{encode(body)}.signature'


def _bill_time(day) -> str:
    return f'{day} 09:00:00'


class RaccoonStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patch = mock.patch.object(config, 'DATA_DIR', Path(self.tmp.name))
        patch.start()
        self.addCleanup(patch.stop)

    def test_normalize_token_handles_bearer_and_cookie(self) -> None:
        self.assertEqual(store.normalize_token('Bearer abc.def'), 'abc.def')
        self.assertEqual(
            store.normalize_token('foo=1; xhx_token=xyz.123; bar=2'), 'xyz.123')
        self.assertEqual(
            store.normalize_token('authorization: Bearer "tok"'), 'tok')

    def test_derive_uid_is_stable_across_refresh_rotation(self) -> None:
        access = _jwt(user_id='u-42')
        first = store.derive_uid(access, _jwt(user_id='u-42', jti='a'))
        second = store.derive_uid(access, _jwt(user_id='u-42', jti='b'))
        self.assertTrue(first.startswith('rc_'))
        self.assertEqual(first, second, 'refresh 轮换不该变成两条账号')

    def test_public_account_hides_tokens(self) -> None:
        access = _jwt()
        refresh = _jwt(user_id='u-42')
        saved = store.save_account({
            'uid': 'rc_1', 'token': access, 'refreshToken': refresh,
            'email': 'a@b.c'})
        public = store.public_account(saved)
        dumped = json.dumps(public, ensure_ascii=False)
        self.assertNotIn(access, dumped)
        self.assertNotIn(refresh, dumped)
        self.assertTrue(public['has_token'])
        self.assertTrue(public['has_refresh_token'])
        self.assertTrue(public['token_auto_refresh'])
        self.assertEqual(public['realm'], 'cn')

    def test_iam_token_detection_and_validity(self) -> None:
        """1.3.6 `iamTokenIsValid`：issuer 精确、sub 非空、exp 未过期且日期有效。"""
        iam = _jwt(iss=C.IAM_ISSUER, sub='iam-user', user_id='u-1')
        self.assertTrue(store.is_iam_token(iam))
        self.assertFalse(store.is_iam_token(_jwt()))
        self.assertFalse(store.is_iam_token(_jwt(iss=123)))
        self.assertFalse(store.is_iam_token(''))
        self.assertTrue(store.iam_token_is_valid(iam))
        for bad in (
                _jwt(iss=C.IAM_ISSUER + '/other', sub='x'),
                _jwt(iss='https://xiaohuanxiong.com/iam2', sub='x'),
                _jwt(iss=C.IAM_ISSUER, sub='   '),
                _jwt(iss=C.IAM_ISSUER, sub=123),
                _jwt(iss=C.IAM_ISSUER, sub='x', exp=int(time.time()) - 1),
                _jwt(iss=C.IAM_ISSUER, sub='x', exp='1800000000'),
                _jwt(iss=C.IAM_ISSUER, sub='x', exp=True),
                # JS `new Date(exp * 1000)` 超出 ±8.64e15ms 是 Invalid Date。
                _jwt(iss=C.IAM_ISSUER, sub='x', exp=10 ** 20),
                _jwt(iss=C.IAM_ISSUER, sub='x', exp=0),
                'not-a-jwt'):
            with self.subTest(token=bad):
                self.assertFalse(store.iam_token_is_valid(bad))

    def test_iam_token_status_matches_1_3_8_contract(self) -> None:
        """1.3.8 `iamTokenStatus` 把有效 / 过期 / 非法分开返回。"""
        now = time.time()
        valid = _jwt(iss=C.IAM_ISSUER, sub='iam-user', exp=int(now) + 60)
        expired = _jwt(iss=C.IAM_ISSUER, sub='iam-user', exp=int(now) - 1)
        self.assertEqual(store.iam_token_status(valid, now=now), 'valid')
        self.assertEqual(store.iam_token_status(expired, now=now), 'expired')
        for bad in (
                _jwt(iss='evil.example/iam', sub='x'),
                _jwt(iss=C.IAM_ISSUER, sub='  '),
                _jwt(iss=C.IAM_ISSUER, sub='x', exp=0),
                _jwt(iss=C.IAM_ISSUER, sub='x', exp='1800000000'),
                _jwt(iss=C.IAM_ISSUER, sub='x', exp=10 ** 20),
                'not-a-jwt', ''):
            with self.subTest(token=bad):
                self.assertEqual(
                    store.iam_token_status(bad, now=now), 'invalid')

    def test_iam_issuer_accepts_both_authoritative_and_url_forms(self) -> None:
        """issuer 两种写法都认：上游权威是 `host/iam`（无协议），带协议也等价。

        生产事故回归：常量曾写成 `https://xiaohuanxiong.com/iam`，而生产 token
        的 `iss` 是 `xiaohuanxiong.com/iam`，严格相等让**每一条** IAM 账号签到都
        报「IAM access token 已过期或无效，无法刷新」。
        """
        # 权威写法：只有 host（上游 `${new URL(ORIGIN).host}/iam`）。
        self.assertEqual(C.IAM_ISSUER, 'xiaohuanxiong.com/iam')
        self.assertFalse(C.IAM_ISSUER.startswith('http'))
        host_form = _jwt(iss='xiaohuanxiong.com/iam', sub='iam-user')
        url_form = _jwt(iss='https://xiaohuanxiong.com/iam', sub='iam-user')
        for token in (host_form, url_form):
            with self.subTest(iss=store.jwt_iss(token)):
                self.assertTrue(store.is_iam_token(token))
                self.assertTrue(store.iam_token_is_valid(token))
                # 用另一种写法当 issuer 参数也必须成立。
                self.assertTrue(store.iam_token_is_valid(
                    token, issuer=C.IAM_ISSUER_URL))
                self.assertTrue(store.iam_token_is_valid(
                    token, issuer=C.IAM_ISSUER))
        self.assertEqual(store.normalize_issuer('https://xiaohuanxiong.com/iam/'),
                         store.normalize_issuer('xiaohuanxiong.com/iam'))
        # 归一化不能把别的签发方也放过。
        self.assertFalse(store.iam_token_is_valid(
            _jwt(iss='https://evil.example/iam', sub='x')))
        self.assertFalse(store.iam_token_is_valid(
            _jwt(iss='xiaohuanxiong.com/iam/other', sub='x')))

    def test_public_account_marks_iam_and_hides_refresh(self) -> None:
        """IAM access 不可刷新：对外必须报 `has_refresh_token=false`。"""
        iam = _jwt(iss=C.IAM_ISSUER, sub='iam-user', user_id='u-42')
        saved = store.save_account({
            'uid': 'rc_iam', 'token': iam,
            'refreshToken': _jwt(user_id='u-42')})
        public = store.public_account(saved)
        self.assertTrue(public['is_iam'])
        self.assertFalse(public['has_refresh_token'])
        self.assertFalse(public['token_auto_refresh'])
        # 原始账号文件不动：这里只影响对外视图。
        self.assertTrue(store.read_account('rc_iam')['refreshToken'])

    def test_safe_id_rejects_traversal(self) -> None:
        for bad in ('../x', 'a/b', 'a\\b', '', 'x' * 200):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    store.safe_id(bad)

    def test_model_cooling_is_per_model_and_cleared_with_account_cooling(
            self) -> None:
        access = _jwt()
        store.save_account({'uid': 'rc_1', 'token': access})
        until = time.time() + 120
        public = store.set_model_cooling(
            'rc_1', ' SN-GLM-5-3 ', until, 'chat model_rate_limited')
        raw = store.read_account('rc_1')
        self.assertTrue(store.is_model_cooling(raw, 'sn-glm-5-3'))
        self.assertFalse(store.is_model_cooling(raw, 'sn-qwen4-max'))
        self.assertFalse(public['cooling'])
        self.assertFalse(raw.get('coolingUntil'))
        self.assertEqual([row['model'] for row in public['rate_limited_models']],
                         ['sn-glm-5-3'])
        self.assertTrue(public['rate_limited_models'][0]['until'])
        # 过期条目读取时忽略；下一次写入顺手清理。
        store.set_model_cooling('rc_1', 'sn-qwen4-max', time.time() + 60, 'x')
        raw = store.read_account('rc_1')
        self.assertTrue(store.is_model_cooling(raw, 'sn-qwen4-max', now=0))
        self.assertFalse(store.is_model_cooling(raw, 'sn-qwen4-max',
                                                now=time.time() + 120))
        cleared = store.clear_model_cooling('rc_1', 'sn-glm-5-3')
        self.assertEqual([r['model'] for r in cleared['rate_limited_models']],
                         ['sn-qwen4-max'])
        # 清除账号冷却同时清掉模型限流，避免界面已解冻但模型仍被跳过。
        store.set_cooling('rc_1', time.time() + 60, 'chat 500')
        cleared = store.clear_cooling('rc_1')
        self.assertEqual(cleared['rate_limited_models'], [])
        with self.assertRaises(ValueError):
            store.set_model_cooling('rc_1', 'sn-glm-5-3', time.time() - 1)
        with self.assertRaises(ValueError):
            store.set_model_cooling('rc_1', '', time.time() + 10)

    def test_derived_device_id_is_stable_uuid_v4(self) -> None:
        """兜底设备号必须是 UUID v4 形状（官方 clientDeviceId 的形状）。

        历史 `rc-<hex>` 既非 UUID 也不像官方客户端，是 200109 的强指纹差。
        """
        first = store.device_id_for({'uid': 'rc_1'})
        second = store.device_id_for({'uid': 'rc_1'})
        self.assertEqual(first, second, '同一账号设备号必须稳定')
        parsed = uuid.UUID(first)
        self.assertEqual(parsed.version, 4)
        self.assertEqual(str(parsed), first)
        # 不同账号不同号。
        self.assertNotEqual(first, store.device_id_for({'uid': 'rc_2'}))
        # 从客户端导入的真实设备号优先，原样返回。
        real = 'df126613-8837-475a-a11e-a66125970f03'
        self.assertEqual(store.device_id_for({'deviceId': real}), real)


class RaccoonCatalogTest(unittest.TestCase):
    def test_parse_catalog_reads_first_chat_category_with_official_fields(self) -> None:
        payload = {'code': 0, 'data': {'categories': [
            {'type': 'agent', 'models': [
                {'name': 'sn-glm-5-3', 'description': 'GLM-5.3'},
            ]},
            {'type': 'chat', 'models': [
                {'model_name': 'sn-glm-5-3', 'description': ' GLM-5.3 ',
                 'display_description': ' 适合复杂办公任务、代码开发和调试等任务 ',
                 'context_window': 999999, 'max_tokens': 99999,
                 'ability_level': 3,
                 'tags': ['Reasoning', 'image-understanding', 'vision',
                          'VISION', 'bad\u0000tag', ''],
                 'billing_multiplier': 0.5, 'billing_effective_multiplier': 0,
                 'billing_status': 'limited_free',
                 'billing_status_note': ' 限免中 ',
                 'points_multiplier': 1.5,
                 'billing_discounts': [
                     {'name': ' 活动 ', 'multiplier': 2, 'active': True,
                      'daily_start': '09:00', 'daily_end': '18:00',
                      'start_at': '2026-12-01', 'end_at': '2026-12-31'},
                     {'name': '', 'multiplier': 1},
                     {'name': 'bad', 'multiplier': -1},
                 ],
                 'visible': False,
                 'params': {
                     'context_window': 200000, 'max_tokens': 8000,
                     'raccoon_thinking': {
                         'supported': True, 'can_disable': False,
                         'display_levels': [{'value': 'level_1'}],
                         'default_level': 'level_1'}}},
                {'name': 'raccoon-work'},
                {'model_name': 'sn-glm-5-3', 'description': 'duplicate'},
                {'name': ' sn-kimi-k3-1-pro ',
                 'context_window': 1234, 'max_tokens': 5678},
            ]},
            {'type': 'chat', 'models': [{'name': 'second-chat-ignored'}]},
            {'type': 'not-chat', 'models': [
                {'name': 'sn-kimi-k3', 'params': {'context_window': 1000}},
            ]},
        ]}}
        models = client.parse_catalog(payload)
        self.assertEqual([m['id'] for m in models],
                         ['sn-glm-5-3', 'sn-kimi-k3-1-pro'])
        first = models[0]
        self.assertEqual(first['name'], 'GLM-5.3', '展示名取短名 description')
        self.assertEqual(first['description'],
                         '适合复杂办公任务、代码开发和调试等任务')
        self.assertEqual(first['context_length'], 200000, 'params 优先于顶层')
        self.assertEqual(first['max_tokens'], 8000, 'max_tokens 只取 params 一层')
        self.assertEqual(first['ability_level'], 3)
        self.assertEqual(first['tags'], ['reasoning', 'vision'],
                         '标签 trim+小写、image-* 归一成 vision、去重/去控制符')
        self.assertTrue(first['reasoning'])
        self.assertTrue(first['free'], 'effective multiplier 0 = 限免')
        self.assertEqual(first['billing_status'], 'limited_free')
        self.assertEqual(first['billing_status_note'], '限免中')
        self.assertEqual(first['points_multiplier'], 1.5)
        self.assertEqual(first['billing_discounts'], [{
            'name': '活动', 'multiplier': 2.0, 'active': True,
            'daily_start': '09:00', 'daily_end': '18:00',
            'start_at': '2026-12-01', 'end_at': '2026-12-31'}])
        self.assertFalse(first['visible'], 'visible=false 保留可用，只隐藏展示')
        self.assertEqual(first['thinking']['levels'], ['level_1'])
        second = models[1]
        self.assertEqual(second['context_length'], 1234)
        self.assertEqual(second['max_tokens'], 0, '顶层 max_tokens 不再读取')
        self.assertEqual(second['ability_level'], 1)
        self.assertTrue(second['visible'])

    def test_parse_catalog_requires_code_zero_and_chat_category(self) -> None:
        hidden = {'name': 'raccoon-090dd3', 'visible': False}
        self.assertEqual(client.parse_catalog({'code': 1, 'data': {
            'categories': [{'type': 'chat', 'models': [hidden]}]}}), [])
        self.assertEqual(client.parse_catalog({'data': {
            'categories': [{'type': 'chat', 'models': [hidden]}]}}), [])
        self.assertEqual(client.parse_catalog({'code': 0, 'data': {
            'categories': [{'type': 'agent', 'models': [hidden]}]}}), [])
        self.assertEqual(client.parse_catalog({'code': 0, 'data': {
            'categories': [{'type': 'chat', 'models': []}]}}), [])
        # 1.3.2 快照里 3 条 visible=false 的 raccoon-* 就在 chat 分类内：
        # chat-only 解析不能丢掉它们（仍可直接调用）。
        models = client.parse_catalog({'code': 0, 'data': {
            'categories': [{'type': 'chat', 'models': [hidden]}]}})
        self.assertEqual([m['id'] for m in models], ['raccoon-090dd3'])
        self.assertFalse(models[0]['visible'])

    def test_parse_catalog_accepts_only_positive_safe_integers(self) -> None:
        models = client.parse_catalog({'code': 0, 'data': {
            'categories': [{'type': 'chat', 'models': [
                {'name': 'a', 'ability_level': 2.0, 'context_window': 100,
                 'params': {'context_window': 0, 'max_tokens': '8000'}},
                {'name': 'b', 'ability_level': 0, 'context_window': '200000',
                 'max_tokens': 100},
            ]}]}})
        by_id = {m['id']: m for m in models}
        self.assertEqual(by_id['a']['context_length'], 0,
                         'params.context_window=0 不回落到顶层')
        self.assertEqual(by_id['a']['max_tokens'], 0, '字符串 max_tokens 不认')
        self.assertEqual(by_id['a']['ability_level'], 2)
        self.assertEqual(by_id['b']['context_length'], 0,
                         '字符串 context_window 不认')
        self.assertEqual(by_id['b']['max_tokens'], 0)
        self.assertEqual(by_id['b']['ability_level'], 1)

    def test_parse_catalog_preserves_1_3_7_tier_pricing(self) -> None:
        payload = {'code': 0, 'data': {'categories': [
            {'type': 'chat', 'models': [{
                'name': 'sn-x', 'description': 'X',
                'upgrade_pricing': {
                    'membership_tier': 'pro',
                    'billing_multiplier': 1.2,
                    'billing_effective_multiplier': 0.9,
                    'billing_status': 'discount',
                    'billing_status_note': ' pro discount ',
                },
                'free_pricing': {
                    'membership_tier': 'free',
                    'billing_multiplier': 2,
                    'billing_status': 'normal',
                },
            }, {
                'name': 'sn-y',
                'upgrade_pricing': {'membership_tier': 'free'},
                'free_pricing': {'membership_tier': 'pro'},
            }]},
        ]}}
        models = {m['id']: m for m in client.parse_catalog(payload)}
        self.assertEqual(models['sn-x']['upgrade_pricing'], {
            'membership_tier': 'pro',
            'billing_multiplier': 1.2,
            'billing_effective_multiplier': 0.9,
            'billing_status': 'discount',
            'billing_status_note': 'pro discount',
        })
        self.assertEqual(models['sn-x']['free_pricing'], {
            'membership_tier': 'free',
            'billing_multiplier': 2.0,
            'billing_effective_multiplier': None,
            'billing_status': 'normal',
            'billing_status_note': '',
        })
        self.assertIsNone(models['sn-y']['upgrade_pricing'])
        self.assertIsNone(models['sn-y']['free_pricing'])

        rows = catalog.normalize([{
            'id': 'sn-x',
            'upgrade_pricing': models['sn-x']['upgrade_pricing'],
            'free_pricing': models['sn-x']['free_pricing'],
        }])
        self.assertEqual(rows[0]['upgrade_pricing']['billing_status'], 'discount')
        self.assertEqual(rows[0]['free_pricing']['membership_tier'], 'free')

    def test_parse_catalog_preserves_1_3_8_reasoning_efforts_and_brand_key(
            self) -> None:
        payload = {'code': 0, 'data': {'categories': [
            {'type': 'chat', 'models': [
                {'name': 'sn-a',
                 'reasoning_efforts': ['xhigh', 'low', 'fast', 'high'],
                 'brand_key': '  glm  '},
                {'name': 'sn-b', 'reasoning_efforts': ['bogus']},
                {'name': 'sn-c', 'reasoning_efforts': 'fast'},
                {'name': 'sn-d'},
            ]}]}}
        models = {m['id']: m for m in client.parse_catalog(payload)}
        # 按托管词表顺序（fast/medium/high/xhigh/max，不含 low）过滤去重。
        self.assertEqual(models['sn-a']['reasoning_efforts'],
                         ['fast', 'high', 'xhigh'])
        self.assertEqual(models['sn-a']['brand_key'], 'glm')
        # 显式声明但不可用：回落 ['fast']，不放开全部档位。
        self.assertEqual(models['sn-b']['reasoning_efforts'], ['fast'])
        # 非数组 / 字段缺失：不输出该能力。
        self.assertIsNone(models['sn-c']['reasoning_efforts'])
        self.assertIsNone(models['sn-d']['reasoning_efforts'])
        rows = catalog.normalize([models['sn-a'], models['sn-d']])
        self.assertEqual(rows[0]['reasoning_efforts'],
                         ['fast', 'high', 'xhigh'])
        self.assertEqual(rows[0]['brand_key'], 'glm')
        self.assertIsNone(rows[1]['reasoning_efforts'])

    def test_catalog_normalize_preserves_presentation_fields(self) -> None:
        rows = catalog.normalize([{
            'id': 'sn-x', 'name': 'X', 'ability_level': 4,
            'billing_multiplier': 1, 'billing_effective_multiplier': 0.8,
            'billing_status': 'discount', 'billing_status_note': '八折',
            'billing_discounts': [{'name': '活动', 'multiplier': 0.8,
                                   'active': True}],
            'points_multiplier': 2,
        }])
        row = rows[0]
        self.assertEqual(row['ability_level'], 4)
        self.assertEqual(row['billing_status'], 'discount')
        self.assertEqual(row['billing_status_note'], '八折')
        self.assertEqual(row['billing_discounts'][0]['name'], '活动')
        self.assertEqual(row['points_multiplier'], 2)

    def test_default_models_are_usable(self) -> None:
        models = catalog.default_models()
        self.assertTrue(models)
        self.assertTrue(all(m['id'] for m in models))
        self.assertTrue(any(m['free'] for m in models))
        # 安装版客户端 `config.yaml` 的默认模型必须能离线调用。
        self.assertIn('raccoon-090dd3', {m['id'] for m in models})

    def test_default_models_match_the_2026_12_14_client_catalog(self) -> None:
        """兜底目录是 2026-12-14 安装版 1.3.2 的 11 条快照。

        钉住三件最容易过时、又直接影响可用性的事：
          · 已下线的旧 id 不能留在兜底里（会被当成「小浣熊有模型」放行，
            上游静默回落默认模型后首帧才报错）；
          · 新 id 必须在（否则冷启动按真机模型名调用会被本地判死）；
          · 上下文 / 输出上限照抄真机（`sn-sensenova-6-8-flash-lite` 是
            262144 / 65536，旧值 256000 / 63999 会让按上限切分的请求失败）。
        """
        models = {m['id']: m for m in catalog.default_models()}
        self.assertEqual(len(models), 11)
        self.assertEqual(set(models), {
            'raccoon-090dd3', 'raccoon-19b265', 'raccoon-405a1c',
            'sn-sensenova-6-9-flash', 'sn-sensenova-6-8-flash-lite',
            'sn-qwen4-max', 'sn-minimax-m4', 'sn-glm-5-3',
            'sn-kimi-k3-1-pro', 'sn-glm-5-3-flash',
            'sn-deepseek-v4-1-flash-1017',
        })
        self.assertNotIn('sn-deepseek-v4-pro', models, '旧 id 已下线')
        self.assertNotIn('sn-deepseek-v4-1-flash', models, '旧 id 已改名')
        self.assertEqual(
            (models['sn-sensenova-6-8-flash-lite']['context_length'],
             models['sn-sensenova-6-8-flash-lite']['max_tokens']),
            (262144, 65536))
        self.assertEqual(models['sn-minimax-m4']['max_tokens'], 262144)
        # `visible=false` 的三条是客户端内建 agent 路由位，仍可调用。
        self.assertEqual({m['id'] for m in models.values()
                          if not m['visible']},
                         {'raccoon-090dd3', 'raccoon-19b265',
                          'raccoon-405a1c'})
        # 思考档位来自 `params.raccoon_thinking`，界面按它渲染下拉。
        self.assertEqual(models['sn-glm-5-3']['thinking']['levels'],
                         ['level_1', 'level_3', 'level_5'])
        self.assertEqual(
            models['sn-sensenova-6-8-flash-lite']['thinking']['levels'],
            ['level_1', 'level_2', 'level_4', 'level_5'])
        self.assertEqual(models['sn-qwen4-max']['thinking']['default_level'],
                         'off')

    def test_measured_vision_overrides_unreliable_tag(self) -> None:
        models = client.parse_catalog({'code': 0, 'data': {'categories': [
            {'type': 'chat', 'models': [
                {'name': 'sn-glm-5-3', 'tags': ['vision']},
                {'name': 'sn-glm-5-3-flash'},
            ]}]}})
        by_id = {m['id']: m for m in models}
        self.assertNotIn('image', by_id['sn-glm-5-3']['modalities'])
        self.assertIn('image', by_id['sn-glm-5-3-flash']['modalities'])

    def test_measured_vision_covers_renamed_ids(self) -> None:
        """`sn-kimi-k3` / `sn-deepseek-v4-1-flash` 改名后结论要跟着走。

        旧 id 的实测结论不能随改名丢掉：新 id 若不在表里，就会回退到目录标签，
        而这张表存在的理由正是标签不可靠。
        """
        models = client.parse_catalog({'code': 0, 'data': {'categories': [
            {'type': 'chat', 'models': [
                {'name': 'sn-kimi-k3-1-pro'},
                {'name': 'sn-deepseek-v4-1-flash-1017'},
            ]}]}})
        for model in models:
            self.assertIn('image', model['modalities'], model['id'])

    def test_fetch_catalog_retries_once_after_timeout(self) -> None:
        calls: list[str] = []

        async def fake_request(method, url, **kwargs):
            calls.append(url)
            if len(calls) == 1:
                raise httpx.ReadTimeout('slow')
            return httpx.Response(200, json={'code': 0, 'data': {'categories': [
                {'type': 'chat', 'models': [{'name': 'sn-x'}]}]}})

        with mock.patch.object(client, '_request', new=fake_request), \
                mock.patch.object(client.asyncio, 'sleep',
                                  new=mock.AsyncMock()) as sleep:
            models = asyncio.run(client.fetch_catalog('tok'))
        self.assertEqual([m['id'] for m in models], ['sn-x'])
        self.assertEqual(len(calls), 2)
        self.assertEqual(
            calls[0], C.LLM_V2 + C.CATALOG_PATH + C.CATALOG_QUERY)
        self.assertEqual(C.CATALOG_QUERY,
                         '?include_upgrade_model_previews=true')
        sleep.assert_awaited_once_with(C.CATALOG_RETRY_DELAY)

    def test_fetch_catalog_does_not_retry_other_network_errors(self) -> None:
        calls: list[str] = []

        async def fake_request(method, url, **kwargs):
            calls.append(url)
            raise httpx.ConnectError('down')

        with mock.patch.object(client, '_request', new=fake_request), \
                mock.patch.object(client.asyncio, 'sleep',
                                  new=mock.AsyncMock()) as sleep:
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.fetch_catalog('tok'))
        self.assertEqual(ctx.exception.code, 'network_error')
        self.assertEqual(len(calls), 1)
        sleep.assert_not_awaited()


class RaccoonThinkingTest(unittest.TestCase):
    """1.3.6 `normalizeRaccoonThinking` 的严格校验（保留 1.3.2 缺 label 兜底）。"""

    @staticmethod
    def _thinking(**overrides) -> dict:
        config = {
            'managed': True, 'supported': True, 'can_disable': False,
            'display_levels': [{'value': 'level_1', 'label': '轻'}],
            'default_level': 'level_1',
        }
        config.update(overrides)
        if config.get('managed') is False \
                and 'default_level' not in overrides:
            config.pop('default_level', None)
        return {'params': {'raccoon_thinking': config}}

    def test_labels_and_strictly_increasing_levels_are_preserved(self) -> None:
        out = client._thinking_of(self._thinking(
            can_disable=True, default_level='off',
            display_levels=[{'value': 'level_1', 'label': ' 轻 '},
                            {'value': 'level_3', 'label': '中'},
                            {'value': 'level_5', 'label': '重'}]))
        self.assertEqual(out['display_levels'], [
            {'value': 'level_1', 'label': '轻'},
            {'value': 'level_3', 'label': '中'},
            {'value': 'level_5', 'label': '重'}])
        self.assertEqual(out['levels'], ['level_1', 'level_3', 'level_5'])
        self.assertEqual(out['default_level'], 'off')
        # 单档 level_1 合法（多档才要求末档 level_5）。
        single = client._thinking_of(self._thinking())
        self.assertEqual(single['levels'], ['level_1'])
        self.assertEqual(single['display_levels'],
                         [{'value': 'level_1', 'label': '轻'}])

    def test_managed_false_must_be_completely_empty(self) -> None:
        out = client._thinking_of(self._thinking(
            managed=False, supported=False, can_disable=False,
            display_levels=[]))
        self.assertEqual(out, {
            'managed': False, 'supported': False, 'can_disable': False,
            'display_levels': [], 'levels': []})
        for overrides in (
                {'managed': False, 'supported': True, 'can_disable': False,
                 'display_levels': []},
                {'managed': False, 'supported': False, 'can_disable': True,
                 'display_levels': []},
                {'managed': False, 'supported': False, 'can_disable': False,
                 'display_levels': [{'value': 'level_1', 'label': '轻'}]},
                {'managed': False, 'supported': False, 'can_disable': False,
                 'display_levels': [], 'default_level': 'level_1'}):
            with self.subTest(overrides=overrides):
                self.assertEqual(client._thinking_of(
                    self._thinking(**overrides)), {})

    def test_managed_without_support_must_be_disable_only(self) -> None:
        out = client._thinking_of(self._thinking(
            supported=False, can_disable=True, display_levels=[],
            default_level='off'))
        self.assertEqual(out, {
            'managed': True, 'supported': False, 'can_disable': True,
            'display_levels': [], 'levels': [], 'default_level': 'off'})
        for overrides in (
                {'supported': False, 'can_disable': False,
                 'display_levels': [], 'default_level': 'off'},
                {'supported': False, 'can_disable': True,
                 'display_levels': [{'value': 'level_1', 'label': '轻'}],
                 'default_level': 'off'},
                {'supported': False, 'can_disable': True,
                 'display_levels': [], 'default_level': 'level_1'}):
            with self.subTest(overrides=overrides):
                self.assertEqual(client._thinking_of(
                    self._thinking(**overrides)), {})

    def test_malformed_types_and_levels_are_dropped(self) -> None:
        for overrides in (
                {'managed': 'yes'},
                {'managed': 1},
                {'supported': 'true'},
                {'can_disable': 0},
                {'display_levels': None},
                {'display_levels': 'level_1'},
                {'default_level': None},
                {'default_level': 'level_2'},
                {'can_disable': True, 'default_level': 'level_1'},
                {'display_levels': [{'value': 'off', 'label': '关'}]},
                {'display_levels': [{'value': 'level_9', 'label': 'x'}]},
                {'display_levels': [{'value': 'level_2', 'label': 'x'}]},
                {'display_levels': [{'value': 'level_1', 'label': ''}]},
                {'display_levels': [{'value': 'level_1', 'label': '   '}]},
                {'display_levels': [{'value': 'level_1', 'label': 1}]},
                {'display_levels': [{'value': 'level_1', 'label': '轻'},
                                    {'value': 'level_3', 'label': '中'},
                                    {'value': 'level_4', 'label': '重'}]},
                {'display_levels': [{'value': 'level_1', 'label': '轻'},
                                    {'value': 'level_1', 'label': '中'}]},
                {'display_levels': [{'value': 'level_3', 'label': '中'},
                                    {'value': 'level_5', 'label': '重'}]},
                {'display_levels': [{'value': 'level_1', 'label': '轻'},
                                    {'value': 'off', 'label': '关'}]}):
            with self.subTest(overrides=overrides):
                self.assertEqual(client._thinking_of(
                    self._thinking(**overrides)), {})

    def test_1_3_2_cache_without_labels_is_accepted(self) -> None:
        out = client._thinking_of({
            'params': {'raccoon_thinking': {
                'supported': True, 'can_disable': False,
                'display_levels': [{'value': 'level_1'}],
                'default_level': 'level_1'}}})
        self.assertEqual(out['display_levels'],
                         [{'value': 'level_1', 'label': 'level_1'}])
        # 更老的缓存里数组项可能直接是字符串。
        out = client._thinking_of({
            'raccoon_thinking': {
                'managed': True, 'supported': True, 'can_disable': False,
                'display_levels': ['level_1'],
                'default_level': 'level_1'}})
        self.assertEqual(out['levels'], ['level_1'])
        # 非 dict / 缺档位：整段丢弃（不产生空 thinking 对象）。
        self.assertEqual(client._thinking_of({'params': {'raccoon_thinking': {
            'supported': True, 'can_disable': False, 'display_levels': [],
            'default_level': 'level_1'}}}), {})
        self.assertEqual(client._thinking_of({}), {})


class RaccoonProtocolTest(unittest.TestCase):
    def test_chat_body_strips_reasoning_effort_and_fills_defaults(self) -> None:
        body = client.chat_body({'model': 'sn-glm-5-3',
                                 'reasoning_effort': 'high',
                                 'messages': []})
        self.assertNotIn('reasoning_effort', body)
        self.assertEqual(body['max_tokens'], C.DEFAULT_MAX_TOKENS)
        self.assertTrue(body['verbose'])
        self.assertFalse(body['stream'])
        # OpenAI 新字段名：客户端只发 max_completion_tokens 时不能把预算丢掉。
        newer = client.chat_body({'model': 'sn-glm-5-3',
                                  'max_completion_tokens': 1024,
                                  'messages': []})
        self.assertEqual(newer['max_tokens'], 1024)

    def test_kimi_k3_sampling_constraints_rewrite_explicit_values(self) -> None:
        for model in ('sn-kimi-k3-1-pro', 'Kimi_K3', 'kimi-K3-preview'):
            body = client.chat_body({
                'model': model, 'messages': [],
                'top_p': 0.7, 'presence_penalty': 0.5,
                'frequency_penalty': -1, 'temperature': 0.2,
            })
            self.assertEqual(body['top_p'], 0.95)
            self.assertEqual(body['presence_penalty'], 0)
            self.assertEqual(body['frequency_penalty'], 0)
            self.assertEqual(body['temperature'], 0.2)

    def test_kimi_k3_sampling_constraints_only_touch_explicit_numeric(self) -> None:
        untouched = client.chat_body({'model': 'sn-kimi-k3-1-pro',
                                      'messages': []})
        for key in ('top_p', 'presence_penalty', 'frequency_penalty'):
            self.assertNotIn(key, untouched)
        # 已是目标值 / bool / 非数值：原样保留。
        body = client.chat_body({
            'model': 'sn-kimi-k3-1-pro', 'messages': [],
            'top_p': 0.95, 'presence_penalty': True,
            'frequency_penalty': '0.3',
        })
        self.assertEqual(body['top_p'], 0.95)
        self.assertIs(body['presence_penalty'], True)
        self.assertEqual(body['frequency_penalty'], '0.3')
        # 其他模型不动（仅含子串、非独立分段的模型名也不能误伤，COD-313）。
        for model in ('sn-glm-5-3', 'kimi-k30', 'not-kimi-k3', 'kimi-k3x',
                      'my-kimi-k3-old', 'kimi-k2.7'):
            with self.subTest(model=model):
                other = client.chat_body({'model': model, 'messages': [],
                                          'top_p': 0.7,
                                          'presence_penalty': 0.5,
                                          'frequency_penalty': 0.3})
                self.assertEqual(other['top_p'], 0.7)
                self.assertEqual(other['presence_penalty'], 0.5)
                self.assertEqual(other['frequency_penalty'], 0.3)
        # 规范化分段匹配：大小写 / 下划线 / 点 / 渠道与厂商前缀。
        for model in ('kimi-k3', 'Kimi_K3', 'kimi-k3-preview',
                      'provider:kimi-k3', 'moonshotai/kimi-k3',
                      'Kimi-K3.1-Pro', 'sn-kimi_k3', 'KIMI_K3_TEST'):
            with self.subTest(model=model):
                hit = client.chat_body({
                    'model': model, 'messages': [],
                    'top_p': 0.7, 'presence_penalty': 0.5,
                    'frequency_penalty': 0.3,
                })
                self.assertEqual(hit['top_p'], 0.95)
                self.assertEqual(hit['presence_penalty'], 0)
                self.assertEqual(hit['frequency_penalty'], 0)

    def test_classify_session_dead_code_and_markers_are_login_expired(self) -> None:
        for payload in (
                {'code': 200009, 'message': 'session invalid'},
                {'error': {'code': 200009, 'message': '请重新登录'}},
                {'error': {'code': 'invalid_token',
                           'message': 'identity could not be verified'}}):
            with self.subTest(payload=payload):
                error = client.classify(200, payload)
                assert error is not None
                self.assertEqual(error.status, 401)
                self.assertEqual(error.code, 'login_expired')
        # 401/403 鉴权上下文 + 中文文案才算 DEAD。
        auth = client.classify(403, {'message': '凭证已失效'})
        assert auth is not None
        self.assertEqual(auth.status, 401)
        self.assertEqual(auth.code, 'login_expired')
        # 只在 401/403 才据身份文案判失效；429 带同样文案仍走限流。
        rate = client.classify(429, {'message': 'unauthorized too many'})
        assert rate is not None
        self.assertEqual(rate.status, 429)
        self.assertNotEqual(rate.code, 'login_expired')

    def test_classify_chinese_identity_phrases_need_auth_context(self) -> None:
        """中文身份失效文案过宽：仅 401/403 鉴权上下文才算 DEAD（COD-312）。

        普通业务错误 / 用户回显命中同一句话不能硬禁用健康凭证。
        """
        for phrase in ('登录态已失效', '凭证已失效', '请重新登录'):
            with self.subTest(phrase=phrase):
                # 流内信封（HTTP 200 / 非鉴权上下文）不判 DEAD。
                envelope = client.classify(200, {'error': {'message': phrase}})
                assert envelope is not None
                self.assertNotEqual(envelope.code, 'login_expired')
                # 非 401/403 的 HTTP 状态一律不判 DEAD。
                for status in (400, 429):
                    other = client.classify(status, {'message': phrase})
                    assert other is not None
                    self.assertNotEqual(other.code, 'login_expired')
        self.assertNotEqual(
            client.classify(400, {'message': '参数错误：请重新登录后再试'}).code,
            'login_expired')
        # 英文强语义标记在信封里仍判 DEAD。
        wrong = client.classify(200, {'error': {'message': 'Invalid token'}})
        assert wrong is not None
        self.assertEqual(wrong.status, 401)
        self.assertEqual(wrong.code, 'login_expired')

    def test_classify_credit_code_1000007_is_insufficient_credits(self) -> None:
        error = client.classify(
            200, {'error': {'code': 1000007, 'message': '积分不足'}})
        assert error is not None
        self.assertEqual(error.status, 402)
        self.assertEqual(error.code, 'insufficient_credits')
        # 只在 JSON 业务码里认 1000007，不搜正文裸数字。
        self.assertIsNone(client.classify(200, {
            'choices': [{'message': {'content': '余额 1000007'}}],
        }))

    def test_classify_risk_control_is_429_with_long_cooldown(self) -> None:
        error = client.classify(200, {'code': 200108,
                                      'message': 'abnormal traffic'})
        self.assertIsNotNone(error)
        assert error is not None
        self.assertEqual(error.status, 429)
        self.assertEqual(error.retry_after, C.RISK_CONTROL_COOLDOWN)
        self.assertTrue(client.is_risk_control(error))

    def test_classify_risk_control_reads_nested_error_code(self) -> None:
        """真实响应把业务码嵌在 error 里，顶层 code 是字符串 soft_rate。"""
        payload = {'error': {'code': 200108,
                             'message': '系统检测到当前账号存在异常调用'},
                   'code': 'soft_rate', 'type': 'soft_rate'}
        error = client.classify(429, payload)
        self.assertIsNotNone(error)
        assert error is not None
        self.assertEqual(error.status, 429)
        self.assertEqual(error.retry_after, C.RISK_CONTROL_COOLDOWN)
        self.assertTrue(client.is_risk_control(error))

    def test_classify_200109_uses_unofficial_client_cooldown(self) -> None:
        error = client.classify(429, {
            'error': {'code': 200109, 'message': '非官方客户端访问'},
            'code': 'soft_rate'})
        self.assertIsNotNone(error)
        assert error is not None
        self.assertEqual(error.status, 429)
        self.assertEqual(error.retry_after,
                         C.RISK_CONTROL_COOLDOWN_UNOFFICIAL)
        self.assertTrue(client.is_risk_control(error))

    def test_plain_429_is_not_risk_control(self) -> None:
        error = client.classify(429, {'error': {'code': 200429,
                                                'message': 'too many'}})
        self.assertIsNotNone(error)
        assert error is not None
        self.assertIsNone(error.retry_after)
        self.assertFalse(client.is_risk_control(error))

    def test_classify_200114_is_model_access_denied(self) -> None:
        """1.3.9 真机：403 + `error.code=200114`「当前请求无权访问模型服务」。

        这是**账号没有模型服务权限**：同 token 读余额 / 用户信息仍是 200，
        上游也没给 `Retry-After`、文案不涉异常调用。所以既不是登录失效
        （标 401 会把账号误摘出号池），也不是 200108/200109 账号风控
        （标 429 会去冷却一个换号就能解决的账号）。
        """
        payload = {'error': {'code': 200114,
                             'message': '当前请求无权访问模型服务',
                             'type': 'invalid_request_error'}}
        error = client.classify(403, payload)
        self.assertIsNotNone(error)
        assert error is not None
        self.assertEqual(error.status, 403)
        self.assertEqual(error.code, 'model_access_denied')
        self.assertIn('当前请求无权访问模型服务', error.message)
        # 不当成登录失效，也不当成风控 / 限流。
        self.assertNotEqual(error.status, 401)
        self.assertFalse(client.is_risk_control(error))
        self.assertFalse(client.is_model_rate_limited(error))
        self.assertIsNone(error.retry_after)
        # 额度类冷却口径也不认它（不是积分耗尽）。
        from server.platforms import creditcooling  # noqa: PLC0415
        self.assertFalse(creditcooling.is_quota_failure(error))

    def test_classify_200114_is_not_confused_with_plain_403(self) -> None:
        """没有 200114 的普通 403 仍按 `forbidden` 归一。"""
        error = client.classify(403, {'error': {'message': 'forbidden'}})
        self.assertIsNotNone(error)
        assert error is not None
        self.assertEqual(error.status, 403)
        self.assertEqual(error.code, 'forbidden')

    def test_model_rate_limit_cools_for_the_measured_window(self) -> None:
        """模型级限流不是普通 429：按 25 分钟窗口冷却，且不算账号风控。

        按几十秒冻会解冻即再撞同一个窗口，表现就是账号「频繁进入冷却」。
        """
        for payload in (
                {'error': {'code': 'user_model_rate_limited',
                           'message': 'rate limited'}},
                {'code': 429, 'type': 'user_model_rate_limited'},
                {'message': 'model user_model_rate_limited, retry later'},
        ):
            with self.subTest(payload=payload):
                error = client.classify(429, payload)
                assert error is not None
                self.assertEqual(error.status, 429)
                self.assertEqual(error.code, 'model_rate_limited')
                self.assertEqual(error.retry_after,
                                 C.MODEL_RATE_LIMIT_COOLDOWN)
                self.assertTrue(client.is_model_rate_limited(error))
                # 模型限流 ≠ 账号风控：不能触发 12h/3h 封禁语义。
                self.assertFalse(client.is_risk_control(error))

    def test_model_rate_limit_requires_http_429(self) -> None:
        """只有 429 才是限流；200 里出现同样的字样不能把正常响应判死。"""
        self.assertIsNone(client.classify(200, {
            'choices': [{'message': {'content': 'user_model_rate_limited'}}],
        }))

    def test_retry_after_header_overrides_the_default_cooldown(self) -> None:
        response = httpx.Response(
            429, headers={'retry-after': '300'},
            json={'error': {'code': 'user_model_rate_limited'}})
        error = client.classify(429, response.json())
        assert error is not None
        client._apply_retry_after(error, response)
        self.assertEqual(error.retry_after, 300)

    def test_retry_after_header_cannot_shorten_risk_control(self) -> None:
        """风控的 12h 是实测下界，不能被一个 60 秒的头缩短。"""
        response = httpx.Response(429, headers={'retry-after': '60'})
        error = client.classify(429, {'code': 200108, 'message': 'abnormal'})
        assert error is not None
        client._apply_retry_after(error, response)
        self.assertEqual(error.retry_after, C.RISK_CONTROL_COOLDOWN)

    def test_classify_200_error_envelope_is_upstream_error(self) -> None:
        """HTTP 200 也可能是错误信封（没有顶层 code，只有 error）。"""
        error = client.classify(200, {'error': {'message': 'content blocked'}})
        self.assertIsNotNone(error)
        assert error is not None
        self.assertEqual(error.status, 502)
        self.assertEqual(error.code, 'upstream_error')
        self.assertIn('content blocked', error.message)
        # 正常响应里的 error:null 不能被误判
        self.assertIsNone(client.classify(200, {'error': None, 'choices': [{}]}))

    def test_classify_iam_business_codes_are_service_errors(self) -> None:
        """1.3.6 的 200901~200905 是 IAM 业务错误，**不是**登录失效。"""
        for code in sorted(C.IAM_BUSINESS_CODES):
            with self.subTest(code=code):
                error = client.classify(200, {'code': code,
                                              'message': 'iam error'})
                assert error is not None
                self.assertEqual(error.status, 502)
                self.assertEqual(error.code, 'service_error')
                self.assertFalse(client.is_risk_control(error))
        # 渲染器 200901 需要 confirm；标成 401 会把账号误摘出号池。
        error = client.classify(200, {'code': C.IAM_CONFIRM_REQUIRED_CODE,
                                      'message': 'confirm required'})
        assert error is not None
        self.assertNotEqual(error.status, 401)
        self.assertEqual(error.payload['code'], C.IAM_CONFIRM_REQUIRED_CODE)

    def test_completion_of_unwraps_data_envelope(self) -> None:
        inner = {'choices': [{'index': 0, 'finish_reason': 'stop',
                              'message': {'role': 'assistant',
                                          'content': 'ok'}}],
                 'usage': {'prompt_tokens': 1, 'completion_tokens': 1}}
        root = client.completion_of({'code': 0, 'model': 'sn-glm-5-3',
                                     'data': inner})
        self.assertIsNotNone(root)
        assert root is not None
        self.assertEqual(root['choices'][0]['message']['content'], 'ok')
        self.assertEqual(root['model'], 'sn-glm-5-3', '外层 model 应补回')
        # data 被序列化成字符串也认
        wrapped = client.completion_of({'data': json.dumps(inner)})
        self.assertIsNotNone(wrapped)
        assert wrapped is not None
        self.assertEqual(wrapped['choices'][0]['message']['content'], 'ok')
        # 业务信封、空 choices 都不能当成完成响应
        self.assertIsNone(client.completion_of({'code': 0, 'data': {'foo': 1}}))
        self.assertIsNone(client.completion_of({'choices': []}))
        self.assertIsNone(client.completion_of('not json'))

    def test_chat_missing_choices_includes_upstream_detail(self) -> None:
        """找不到 choices 时错误里要带上游摘要，而不是一句无从查起的话。"""
        class FakeResponse:
            status_code = 200
            text = '{"code":0,"message":"model unavailable","data":null}'

        async def fake_request(*args, **kwargs):
            return FakeResponse()

        with mock.patch.object(client, '_request', new=fake_request):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.chat({}, 'token',
                                        {'model': 'x', 'messages': []}))
        message = ctx.exception.message
        self.assertIn('缺少 choices', message)
        self.assertIn('model unavailable', message)

    def test_daily_reward_only_counts_positive_today(self) -> None:
        now = datetime(2026, 9, 1, 12, 0, tzinfo=_BEIJING).timestamp()
        items = [
            {'points': 300, 'created_at': _bill_time('2026-09-01')},
            {'points': 50, 'created_at': '2026-09-01T08:00:00+08:00'},
            {'points': -1, 'created_at': _bill_time('2026-09-01')},
            {'points': 300, 'created_at': _bill_time('2026-08-31')},
            {'points': 0, 'created_at': _bill_time('2026-09-01')},
        ]
        self.assertEqual(client.daily_reward(items, now), 350)

    def test_expire_packs_consumes_oldest_first(self) -> None:
        now = datetime(2026, 9, 1, 12, 0, tzinfo=_BEIJING).timestamp()

        def at(days: int) -> str:
            return datetime.fromtimestamp(
                now + days * 86400, tz=_BEIJING).isoformat()

        items = [
            {'points': 300, 'biz_type': 'daily_grant',
             'event_name': '每日积分发放', 'expire_at': at(1)},
            {'points': 300, 'biz_type': 'daily_grant',
             'event_name': '每日积分发放', 'expire_at': at(2)},
            {'points': 300, 'biz_type': 'daily_grant',
             'event_name': '每日积分发放', 'expire_at': at(3)},
            # 奖励分没有 expire_at，不过期，不进明细。
            {'points': 3000, 'biz_type': 'reward_grant',
             'event_name': '桌面端登录奖励'},
            # 消耗记录是负数；已到期的包也要丢掉。
            {'points': -2, 'biz_type': 'desktop'},
            {'points': 100, 'expire_at': at(-1)},
        ]
        packs = client.expire_packs(items, remaining=898, now=now)
        self.assertEqual([pack['amount'] for pack in packs], [298, 300, 300])
        self.assertEqual(packs[0]['expire_at'], int(now + 86400))
        self.assertEqual(packs[0]['label'], '每日积分发放')

        # 拿不到余额时不做 FIFO 扣减，原样返回未到期的发放。
        raw = client.expire_packs(items, now=now)
        self.assertEqual([pack['amount'] for pack in raw], [300, 300, 300])
        # 余额为 0（已用完）时没有可展示的到期包。
        self.assertEqual(client.expire_packs(items, remaining=0, now=now), [])

    def test_claim_daily_grant_uses_installed_desktop_endpoint(self) -> None:
        seen: dict = {}

        async def fake_request(method, url, **kwargs):
            seen.update(method=method, url=url,
                        headers=kwargs.get('headers') or {})
            return httpx.Response(200, json={
                'code': 0,
                'data': {'granted': True,
                         'popup': {'points': 300, 'toast': '到账 300'}},
            })

        with mock.patch.object(client, '_request', new=fake_request):
            out = asyncio.run(client.claim_daily_grant(
                {'uid': 'rc_1', 'deviceId': 'dev-1'}, 'tok'))
        self.assertTrue(out['granted'])
        self.assertEqual(out['popups'],
                         [{'points': 300, 'toast': '到账 300'}])
        self.assertEqual(out['source'], 'desktop/grant')
        self.assertEqual(seen['method'], 'POST')
        self.assertTrue(seen['url'].endswith(
            '/api/web/desktop/v1/login/points/grant'))
        self.assertEqual(seen['headers']['X-Client-Device-ID'], 'dev-1')
        self.assertEqual(seen['headers']['X-Client-Version'],
                         C.CLIENT_VERSION)

    def test_claim_daily_grant_still_reads_setting_info_when_granted_false(
            self) -> None:
        """个人版 grant 恒回 `granted=false`，真正的懒发放在 setting_info。

        真机（2026-12-07）：单独调 grant 拿不到分，紧接着读 setting_info 立刻
        入账 300 分并回 `point_grant_popups`。旧实现只在 grant 报错时才读
        setting_info，正常路径永远碰不到发放入口，签到长期报「尚未发放」。
        """
        urls: list[str] = []

        async def fake_request(method, url, **kwargs):
            urls.append(url)
            if url.endswith('/login/points/grant'):
                return httpx.Response(200, json={
                    'code': 0, 'data': {'granted': False, 'popup': None}})
            return httpx.Response(200, json={
                'code': 0,
                'data': {'point_grant_popups': [
                    {'source': 'daily', 'points': 300,
                     'expire_at': '2026-12-13T23:59:59+08:00'}]},
            })

        with mock.patch.object(client, '_request', new=fake_request):
            out = asyncio.run(client.claim_daily_grant(
                {'uid': 'rc_1', 'deviceId': 'dev-1'}, 'tok'))
        self.assertTrue(out['granted'])
        self.assertEqual(out['source'], 'office/setting_info')
        self.assertEqual(out['popups'][0]['points'], 300)
        self.assertTrue(any(url.endswith('/office/v3/setting_info')
                            for url in urls))

    def test_setting_info_popup_ignores_non_daily_sources(self) -> None:
        """月会员 / 新人礼包弹窗不是每日签到，不能算成今天已领。"""

        async def fake_request(method, url, **kwargs):
            if url.endswith('/login/points/grant'):
                return httpx.Response(200, json={
                    'code': 0, 'data': {'granted': False, 'popup': None}})
            return httpx.Response(200, json={
                'code': 0,
                'data': {'point_grant_popups': [
                    {'source': 'monthly', 'points': 10000},
                    {'source': 'newUser', 'points': 3000}]},
            })

        with mock.patch.object(client, '_request', new=fake_request):
            out = asyncio.run(client.claim_daily_grant({}, 'tok'))
        self.assertFalse(out['granted'])
        self.assertEqual(out['popups'], [])

    def test_claim_daily_grant_keeps_desktop_when_both_empty(self) -> None:
        """两边都没发分时保留 grant 的结论，不要谎报本次发放。"""

        async def fake_request(method, url, **kwargs):
            if url.endswith('/login/points/grant'):
                return httpx.Response(200, json={
                    'code': 0, 'data': {'granted': False, 'popup': None}})
            return httpx.Response(200, json={
                'code': 0, 'data': {'point_grant_popups': []}})

        with mock.patch.object(client, '_request', new=fake_request):
            out = asyncio.run(client.claim_daily_grant({}, 'tok'))
        self.assertFalse(out['granted'])
        self.assertEqual(out['source'], 'desktop/grant')

    def test_setting_info_parses_daily_point_claim_state(self) -> None:
        """1.3.0 的 `daily_point_claim` 要原样归一出来（真机 2026-12-10）。"""

        async def fake_request(method, url, **kwargs):
            return httpx.Response(200, json={
                'code': 0,
                'data': {
                    'daily_point_claim': {
                        'enabled': True, 'status': 'claimed', 'points': 300,
                        'business_date_timestamp': 1796832000000},
                    'point_grant_popups': [],
                    'available_points': 1200,
                },
            })

        with mock.patch.object(client, '_request', new=fake_request):
            out = asyncio.run(client.setting_info({}, 'tok'))
        self.assertFalse(out['granted'])
        self.assertEqual(out['popups'], [])
        self.assertEqual(out['available_points'], 1200)
        self.assertEqual(out['daily_claim'], {
            'enabled': True,
            'status': 'claimed',
            'points': 300,
            'business_date': '2026-12-10',
            'raw': {'enabled': True, 'status': 'claimed', 'points': 300,
                    'business_date_timestamp': 1796832000000},
        })

    def test_setting_info_without_daily_claim_is_neutral(self) -> None:
        """老账号没有 `daily_point_claim`：不能凭空造出「今天没领」。"""

        async def fake_request(method, url, **kwargs):
            return httpx.Response(200, json={
                'code': 0, 'data': {'point_grant_popups': [
                    {'source': 'daily', 'points': 300}]}})

        with mock.patch.object(client, '_request', new=fake_request):
            out = asyncio.run(client.setting_info({}, 'tok'))
        self.assertTrue(out['granted'])
        self.assertFalse(out['daily_claim']['enabled'])
        self.assertEqual(out['daily_claim']['status'], '')

    def test_balance_reads_1_3_9_new_point_fields(self) -> None:
        """1.3.9 真机（2026-12-31）余额新增可计费总额 / 企业充值分 / 归属字段。"""

        async def fake_request(method, url, **kwargs):
            return httpx.Response(200, json={
                'biz_code': 'OK', 'code': 0, 'message': 'success',
                'data': {
                    'available_points': 7452, 'daily_points': 1452,
                    'monthly_points': 0, 'reward_points': 6000,
                    'topup_points': 0, 'enterprise_topup_points': 0,
                    'total_chargeable_points': 7452,
                    'enterprise_reserved': False, 'topup_frozen': False,
                    'owner_type': 'users', 'owner_id': 8178311,
                }})

        with mock.patch.object(client, '_request', new=fake_request):
            out = asyncio.run(client.balance('tok'))
        self.assertEqual(out['available_points'], 7452)
        self.assertEqual(out['daily_points'], 1452)
        self.assertEqual(out['total_chargeable_points'], 7452)
        self.assertEqual(out['enterprise_topup_points'], 0)
        self.assertFalse(out['topup_frozen'])
        self.assertFalse(out['enterprise_reserved'])
        self.assertEqual(out['owner_type'], 'users')
        self.assertEqual(out['owner_id'], 8178311)
        # 原始字段仍然保留，调用方要自己看别的字段时不用再改上游。
        self.assertEqual(out['raw']['owner_type'], 'users')

    def test_balance_keeps_available_points_when_new_fields_are_absent(
            self) -> None:
        """老账号没有新字段时不能把主余额弄丢。"""

        async def fake_request(method, url, **kwargs):
            return httpx.Response(200, json={
                'code': 0, 'data': {
                    'available_points': 1200, 'daily_points': 300,
                    'monthly_points': 0, 'reward_points': 0,
                    'topup_points': 0}})

        with mock.patch.object(client, '_request', new=fake_request):
            out = asyncio.run(client.balance('tok'))
        self.assertEqual(out['available_points'], 1200)
        self.assertEqual(out['total_chargeable_points'], 0)
        self.assertEqual(out['owner_type'], '')

    def test_daily_claim_sends_token_and_captcha(self) -> None:
        seen: dict = {}

        async def fake_request(method, url, **kwargs):
            seen.update(method=method, url=url, body=kwargs.get('body'))
            return httpx.Response(200, json={
                'code': 0,
                'data': {'status': 'claimed', 'granted_points': 300,
                         'available_points': 1500,
                         'expire_at': '2026-12-16 23:59:59'},
            })

        with mock.patch.object(client, '_request', new=fake_request):
            out = asyncio.run(client.daily_claim(
                {}, 'tok', 'claim-1', 'captcha-1'))
        self.assertEqual(seen['method'], 'POST')
        self.assertTrue(seen['url'].endswith('/points/v2/daily-claim'))
        self.assertEqual(seen['body'],
                         {'claim_token': 'claim-1',
                          'captcha_param': 'captcha-1'})
        self.assertEqual(out['granted_points'], 300)
        self.assertEqual(out['available_points'], 1500)

    def test_daily_claim_prepare_requires_claim_token_and_finite_points(self) -> None:
        async def ok(method, url, **kwargs):
            return httpx.Response(200, json={'code': 0, 'data': {
                'claim_token': 'claim-1', 'points': 300,
                'business_date': '2026-12-17',
                'registered_at': '2026-12-17T09:00:00+08:00'}})

        with mock.patch.object(client, '_request', new=ok):
            out = asyncio.run(client.daily_claim_prepare(
                {'uid': 'rc_1', 'deviceId': 'dev-1'}, 'tok'))
        self.assertEqual(out['claim_token'], 'claim-1')
        self.assertEqual(out['points'], 300)

        for bad in ({'claim_token': 'c'}, {'points': 300},
                    {'claim_token': 'c', 'points': '300'},
                    {'claim_token': 'c', 'points': True}):
            async def fake(method, url, _bad=bad, **kwargs):
                return httpx.Response(200, json={'code': 0, 'data': _bad})

            with mock.patch.object(client, '_request', new=fake):
                with self.assertRaises(PlatformError) as ctx:
                    asyncio.run(client.daily_claim_prepare({}, 'tok'))
            self.assertEqual(ctx.exception.status, 502)
            self.assertEqual(ctx.exception.code, 'bad_upstream')

    def test_daily_claim_requires_finite_granted_and_available_points(self) -> None:
        cases = [
            {'status': 'claimed', 'granted_points': 300},
            {'status': 'claimed', 'available_points': 1500},
            {'status': 'claimed', 'granted_points': '300',
             'available_points': 1500},
            {'status': 'claimed', 'granted_points': 300,
             'available_points': None},
            {'status': 'processing', 'granted_points': 300,
             'available_points': 1500},
        ]
        for data in cases:
            async def fake(method, url, _data=data, **kwargs):
                return httpx.Response(200, json={'code': 0, 'data': _data})

            with mock.patch.object(client, '_request', new=fake):
                with self.assertRaises(PlatformError) as ctx:
                    asyncio.run(client.daily_claim({}, 'tok', 'c1', 'cap1'))
            self.assertEqual(ctx.exception.status, 502)
            self.assertEqual(ctx.exception.code, 'bad_upstream')

    def test_daily_claim_maps_business_codes(self) -> None:
        """验证码错 / 今天已领 / 系统繁忙必须分开，不能都当 400。"""
        cases = {
            1000201: ('daily_claim_captcha_invalid', 400),
            1000204: ('daily_claim_already_claimed', 409),
            1000205: ('daily_claim_claim_processing', 503),
            1000206: ('daily_claim_claim_failed', 400),
            1000208: ('daily_claim_claim_busy', 503),
        }
        for code, (expected, status) in cases.items():
            async def fake_request(method, url, _code=code, **kwargs):
                return httpx.Response(400, json={
                    'code': _code, 'message': 'boom'})

            with mock.patch.object(client, '_request', new=fake_request):
                with self.assertRaises(PlatformError) as ctx:
                    asyncio.run(client.daily_claim(
                        {}, 'tok', 'claim-1', 'captcha-1'))
            self.assertEqual(ctx.exception.code, expected)
            self.assertEqual(ctx.exception.status, status)

    def test_daily_claim_rejects_missing_captcha_locally(self) -> None:
        """没有验证码就不要打上游（上游会按 claim_busy 503 限流）。"""
        calls: list[str] = []

        async def fake_request(method, url, **kwargs):
            calls.append(url)
            return httpx.Response(200, json={'code': 0, 'data': {}})

        with mock.patch.object(client, '_request', new=fake_request):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.daily_claim({}, 'tok', 'claim-1', ''))
        self.assertEqual(ctx.exception.code, 'daily_claim_captcha_required')
        self.assertEqual(calls, [])

    def test_chat_uses_official_box_agent_headers(self) -> None:
        """对话头必须对齐官方 box-agent 运行时，≠ 渲染器签到接口头族。

        官方 `box-agent-acp.exe` 用 OpenAI SDK 发对话，头由 ClientInfo 生成：
        `x-client-*` 是 desktop-windows-x64 / official / OS 版本，且**不带**
        device-id、X-Raccoon-Language、Accept-Language。把这些签到头混进对话
        正是 200109「非官方客户端」的指纹差。
        """
        seen: list[dict] = []

        async def fake_request(method, url, **kwargs):
            seen.append(kwargs.get('headers') or {})
            return httpx.Response(200, json={
                'choices': [{'message': {'role': 'assistant',
                                         'content': 'ok'}}],
            })

        with mock.patch.object(client, '_request', new=fake_request):
            asyncio.run(client.chat(
                {'uid': 'rc_1', 'deviceId': 'dev-chat'}, 'tok',
                {'messages': []}, base=C.LLM_V2))
        headers = seen[0]
        self.assertEqual(headers['x-client-name'], C.CLIENT_NAME)
        self.assertEqual(headers['x-client-platform'],
                         C.CLIENT_RUNTIME_PLATFORM)
        self.assertEqual(headers['x-client-version'], C.CLIENT_VERSION)
        self.assertEqual(headers['x-client-channel'], C.CLIENT_CHANNEL)
        self.assertIn('x-client-os-version', headers)
        self.assertEqual(headers['User-Agent'],
                         f'AsyncOpenAI/Python {C.OPENAI_SDK_VERSION}')
        self.assertEqual(headers['X-Stainless-Lang'], 'python')
        self.assertEqual(headers['X-Stainless-OS'], client._stainless_os())
        self.assertEqual(headers['Authorization'], 'Bearer tok')
        # 这些是渲染器签到接口的头，绝不能出现在对话里。
        self.assertNotIn('X-Client-Device-ID', headers)
        self.assertNotIn('x-client-device-id', headers)
        self.assertNotIn('X-Raccoon-Language', headers)
        self.assertNotIn('Accept-Language', headers)

    def test_org_code_header_only_for_real_orgs(self) -> None:
        """`X-Org-Code` 只在组织码非空且非 `personal` 时发送。"""
        for raw in ('personal', '', None, '   '):
            with self.subTest(raw=raw):
                headers = client._headers({'orgCode': raw}, 'tok', desktop=True)
                self.assertNotIn('X-Org-Code', headers)
        headers = client._headers({'orgCode': ' acme '}, 'tok', desktop=True)
        self.assertEqual(headers['X-Org-Code'], 'acme')
        self.assertEqual(headers['X-Client-Version'], C.CLIENT_VERSION)
        # 对话头是另一套（无设备头），但组织码规则相同。
        chat = client._chat_headers({'orgCode': 'acme'}, 'tok', False)
        self.assertEqual(chat['X-Org-Code'], 'acme')
        self.assertNotIn('X-Client-Device-ID', chat)
        self.assertNotIn('X-Org-Code', client._chat_headers(
            {'orgCode': 'personal'}, 'tok', False))

    def test_claim_daily_grant_falls_back_to_setting_info(self) -> None:
        urls: list[str] = []

        async def fake_request(method, url, **kwargs):
            urls.append(url)
            if url.endswith('/login/points/grant'):
                return httpx.Response(404, json={'code': 404,
                                                 'message': 'not found'})
            return httpx.Response(200, json={
                'code': 0,
                'data': {'point_grant_popups': [{'points': 300}],
                         'point_grant_toast': '到账'},
            })

        with mock.patch.object(client, '_request', new=fake_request):
            out = asyncio.run(client.claim_daily_grant({}, 'tok'))
        self.assertTrue(out['granted'])
        self.assertEqual(out['source'], 'office/setting_info')
        self.assertTrue(any(url.endswith('/office/v3/setting_info')
                            for url in urls))

    def test_bills_passes_income_filter(self) -> None:
        seen: dict = {}

        async def fake_request(method, url, **kwargs):
            seen['url'] = url
            return httpx.Response(200, json={
                'code': 0, 'data': {'items': [{'points': 300}]}})

        with mock.patch.object(client, '_request', new=fake_request):
            items = asyncio.run(client.bills('tok', limit=100,
                                             kind='income'))
        self.assertEqual(items, [{'points': 300}])
        self.assertIn('type=income', seen['url'])
        self.assertIn('paging.limit=100', seen['url'])

    def test_bills_uses_official_v2_cursor_endpoint(self) -> None:
        """官方 1.3.2 的 `getBills` 走 v2 + cursor，不再是 v1 + offset。"""
        seen: dict = {}

        async def fake_request(method, url, **kwargs):
            seen['url'] = url
            return httpx.Response(200, json={
                'code': 0, 'data': {'items': [{'points': 300}],
                                    'next_cursor': 'n2', 'has_more': True}})

        with mock.patch.object(client, '_request', new=fake_request):
            items = asyncio.run(client.bills('tok', limit=50, kind='income',
                                             cursor='c1'))
        self.assertEqual(items, [{'points': 300}])
        self.assertIn('/api/web/points/v2/bills', seen['url'])
        self.assertIn('cursor=c1', seen['url'])
        self.assertIn('paging.limit=50', seen['url'])

    def test_bills_falls_back_to_v1_only_when_v2_is_absent(self) -> None:
        """v2 不存在（404）时退回 v1；字段相同，签到核对不中断。"""
        urls: list[str] = []

        async def fake_request(method, url, **kwargs):
            urls.append(url)
            if '/points/v2/bills' in url:
                return httpx.Response(404, json={'code': 404})
            return httpx.Response(200, json={
                'code': 0, 'data': {'items': [{'points': 300}]}})

        with mock.patch.object(client, '_request', new=fake_request):
            items = asyncio.run(client.bills('tok', limit=50, kind='income'))
        self.assertEqual(items, [{'points': 300}])
        self.assertIn('/points/v1/bills', urls[-1])

    def test_bills_page_exposes_official_cursor_and_has_more(self) -> None:
        async def fake_request(method, url, **kwargs):
            return httpx.Response(200, json={'code': 0, 'data': {
                'items': [{'points': 300}],
                'paging': {'next_cursor': 'n2', 'has_more': True}}})

        with mock.patch.object(client, '_request', new=fake_request):
            page = asyncio.run(client.bills_page('tok', limit=50,
                                                 kind='income'))
        self.assertEqual(page['items'], [{'points': 300}])
        self.assertEqual(page['cursor'], 'n2')
        self.assertTrue(page['has_more'])

    def test_parse_bills_matches_1_3_3_cursor_and_has_more_rules(self) -> None:
        page = client.parse_bills({'code': 0, 'data': {
            'items': [{'points': 300}, 'bad'],
            'paging': {'next_cursor': 'p2', 'has_more': True}}})
        self.assertEqual(page['items'], [{'points': 300}])
        self.assertEqual(page['cursor'], 'p2')
        self.assertTrue(page['has_more'])
        # data.cursor 回落，且优先于 paging.next_cursor。
        self.assertEqual(client.parse_bills({'data': {
            'items': [], 'cursor': 'c2', 'has_more': True}})['cursor'], 'c2')
        self.assertEqual(client.parse_bills({'data': {
            'cursor': 'c3', 'paging': {'next_cursor': 'p3'}}})['cursor'], 'c3')
        self.assertTrue(client.parse_bills({'data': {
            'items': [], 'cursor': 'c2'}})['has_more'])
        # `??` 只在字段缺失时回落：空串 next_cursor 不会去取 cursor。
        page = client.parse_bills({'data': {
            'next_cursor': '', 'cursor': 'c4'}})
        self.assertEqual(page['cursor'], '')
        self.assertFalse(page['has_more'])
        # 没游标时 has_more=true 也不能翻页。
        page = client.parse_bills({'data': {'items': [], 'has_more': True}})
        self.assertEqual(page['cursor'], '')
        self.assertFalse(page['has_more'])
        page = client.parse_bills({'data': {
            'paging': {'cursor': 'p5', 'has_more': True}}})
        self.assertEqual((page['cursor'], page['has_more']), ('p5', True))

    def test_bills_does_not_fall_back_when_auth_failed(self) -> None:
        """鉴权失败必须如实上报，退回 v1 只会拿空账单把签到判成「今天没发」。"""
        urls: list[str] = []

        async def fake_request(method, url, **kwargs):
            urls.append(url)
            return httpx.Response(401, json={'code': 401, 'message': 'expired'})

        with mock.patch.object(client, '_request', new=fake_request):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.bills('tok', limit=50, kind='income'))
        self.assertEqual(ctx.exception.code, 'auth_expired')
        self.assertEqual(len(urls), 1)

    def test_bill_grace_before_0130_accepts_today_and_previous_day(self) -> None:
        now = datetime(2026, 9, 2, 1, 0, tzinfo=_BEIJING).timestamp()
        prev = {'points': 300, 'created_at': _bill_time('2026-09-01')}
        today = {'points': 300, 'created_at': _bill_time('2026-09-02')}
        # 凌晨宽限：前一天与今天都算「今天」，不能像旧实现那样把今天漏掉。
        self.assertTrue(client.bill_is_today(prev, now))
        self.assertTrue(client.bill_is_today(today, now))
        later = datetime(2026, 9, 2, 2, 0, tzinfo=_BEIJING).timestamp()
        self.assertFalse(client.bill_is_today(prev, later))

    def test_daily_reward_prefers_today_over_grace(self) -> None:
        # 凌晨：今天 00:00 已发 300，前一天还有一条 300 —— 只算今天的 300，
        # 不能把跨日两笔叠加成 600。
        now = datetime(2026, 9, 2, 1, 0, tzinfo=_BEIJING).timestamp()
        items = [
            {'points': 300, 'created_at': _bill_time('2026-09-02')},
            {'points': 300, 'created_at': _bill_time('2026-09-01')},
        ]
        self.assertEqual(client.daily_reward(items, now), 300)
        # 今天还没到账时退回前一天。
        only_prev = [{'points': 300,
                      'created_at': _bill_time('2026-09-01')}]
        self.assertEqual(client.daily_reward(only_prev, now), 300)

    def test_daily_reward_only_counts_daily_grant(self) -> None:
        """登录奖励 / 补签不是每日签到，不能算进今天到账。"""
        now = datetime(2026, 9, 1, 12, 0, tzinfo=_BEIJING).timestamp()
        items = [
            {'points': 300, 'biz_type': 'daily_grant',
             'grant_at': '2026-09-01T00:00:00+08:00'},
            {'points': 3000, 'biz_type': 'reward_grant',
             'grant_at': '2026-09-01T09:00:00+08:00'},
            {'points': 300,
             'biz_type': 'daily_makeup:u:20260831:free:300:grant',
             'grant_at': '2026-09-01T09:00:00+08:00'},
        ]
        self.assertEqual(client.daily_reward(items, now), 300)

    def test_streak_days_counts_consecutive_daily_grants(self) -> None:
        now = datetime(2026, 9, 3, 12, 0, tzinfo=_BEIJING).timestamp()

        def grant(day: str) -> dict:
            return {'points': 300, 'biz_type': 'daily_grant',
                    'grant_at': _bill_time(day)}

        items = [
            grant('2026-09-03'), grant('2026-09-02'), grant('2026-09-01'),
            {'points': 3000, 'biz_type': 'reward_grant',
             'grant_at': _bill_time('2026-08-31')},
        ]
        self.assertEqual(client.streak_days(items, now), 3)
        # 断一天就从今天往回数到断点，不能跨过空缺继续累计。
        broken = [items[0], items[2], items[3]]
        self.assertEqual(client.streak_days(broken, now), 1)

    def test_reward_day_marks_actual_grant_day(self) -> None:
        now = datetime(2026, 9, 2, 1, 0, tzinfo=_BEIJING).timestamp()

        def grant(day: str) -> dict:
            return {'points': 300, 'biz_type': 'daily_grant',
                    'grant_at': _bill_time(day)}

        # 宽限窗口里只有前一天的发放：统计到的是 09-01，不能标成今天，
        # 否则当天后续的签到会被「今日已签」误跳过。
        self.assertEqual(
            client.reward_day([grant('2026-09-01')], now).isoformat(),
            '2026-09-01')
        self.assertEqual(
            client.reward_day([grant('2026-09-02')], now).isoformat(),
            '2026-09-02')
        self.assertIsNone(client.reward_day([], now))

    def test_session_needs_relogin_only_when_session_untrusted(self) -> None:
        # 读不到会话状态时不要猜：保持中性，让签到按「上游还没发」处理。
        self.assertEqual(client.session_needs_relogin({}), '')
        self.assertEqual(client.session_needs_relogin({
            'trusted_device': {'device_bind_state': 'bound',
                               'trusted': True}}), '')
        # 只差一次绑定（unbound）不是重登场景。
        self.assertEqual(client.session_needs_relogin({
            'trusted_device': {'device_bind_state': 'unbound',
                               'needs_bind': True}}), '')
        # 会话被绑到另一台设备：必须重登，提示里要带可操作的说法。
        untrusted = client.session_needs_relogin({
            'trusted_device': {'device_bind_state': 'suspicious',
                               'trusted': False, 'needs_relogin': True,
                               'reason': 'device_session_mismatch'}})
        self.assertIn('重新登录', untrusted)
        self.assertIn('device_session_mismatch', untrusted)
        # 没有具体状态、但明确 trusted=false：同样按不可信处理。
        self.assertIn('重新登录', client.session_needs_relogin({
            'trusted_device': {'trusted': False}}))

    def test_refresh_sends_current_access_and_rejects_iam(self) -> None:
        seen: dict = {}

        async def fake_request(method, url, **kwargs):
            seen.update(method=method, url=url,
                        headers=kwargs.get('headers') or {},
                        body=kwargs.get('body'))
            return httpx.Response(200, json={'code': 0, 'data': {
                'access_token': _jwt(jti='new'),
                'refresh_token': _jwt(jti='new-refresh')}})

        with mock.patch.object(client, '_request', new=fake_request):
            out = asyncio.run(client.refresh('old-refresh',
                                             access_token='cur-access'))
        self.assertEqual(seen['method'], 'POST')
        self.assertTrue(seen['url'].endswith('/api/web/auth/v1/refresh'))
        self.assertEqual(seen['body'], {'refresh_token': 'old-refresh'})
        self.assertEqual(seen['headers']['Authorization'], 'Bearer cur-access')
        self.assertTrue(out['access_token'])
        # 没有当前 access（`scheduleAuth` 的定时刷新）时不带 Authorization。
        seen.clear()
        with mock.patch.object(client, '_request', new=fake_request):
            asyncio.run(client.refresh('old-refresh'))
        self.assertNotIn('Authorization', seen['headers'])
        # IAM access 不可刷新：本地直接按登录失效，不打上游。
        calls: list = []

        async def fake_boom(*args, **kwargs):
            calls.append(args)
            return httpx.Response(500)

        with mock.patch.object(client, '_request', new=fake_boom):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.refresh(
                    'old-refresh',
                    access_token=_jwt(iss=C.IAM_ISSUER, sub='iam-user')))
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')
        self.assertEqual(calls, [])

    def test_session_info_confirms_iam_once_then_retries(self) -> None:
        iam = _jwt(iss=C.IAM_ISSUER, sub='iam-user', user_id='u-iam')
        calls: list[dict] = []

        async def fake_request(method, url, **kwargs):
            calls.append({'method': method, 'url': url,
                          'headers': kwargs.get('headers') or {},
                          'body': kwargs.get('body')})
            if url.endswith('/user_info'):
                if sum(1 for c in calls
                       if c['url'].endswith('/user_info')) == 1:
                    return httpx.Response(200, json={
                        'code': C.IAM_CONFIRM_REQUIRED_CODE,
                        'message': 'need confirm'})
                return httpx.Response(200, json={'code': 0, 'data': {
                    'trusted_device': {'device_bind_state': 'bound'}}})
            return httpx.Response(200, json={'code': 0, 'data': {}})

        with mock.patch.object(client, '_request', new=fake_request):
            info = asyncio.run(client.session_info(
                iam, account={'uid': 'rc_1', 'deviceId': 'dev-1'}))
        self.assertEqual(info['trusted_device']['device_bind_state'], 'bound')
        self.assertEqual(calls[0]['method'], 'GET')
        # user_info 走主进程最小账户头：没有 UA / X-Org-Code / 版本头。
        self.assertEqual(calls[0]['headers'], {
            'Content-Type': 'application/json',
            'Authorization': f'Bearer {iam}'})
        confirm = [c for c in calls if c['url'].endswith('/iam/confirm')]
        self.assertEqual(len(confirm), 1)
        self.assertEqual(confirm[0]['method'], 'POST')
        self.assertEqual(confirm[0]['body'], {})
        headers = confirm[0]['headers']
        self.assertEqual(headers['Content-Type'], 'application/json')
        self.assertEqual(headers['X-Client-Device-ID'], 'dev-1')
        self.assertEqual(headers['X-Client-Version'], C.CLIENT_VERSION)
        self.assertEqual(headers['X-Client-Platform'], C.CLIENT_PLATFORM)
        self.assertNotIn('User-Agent', headers)

    def test_session_info_skips_confirm_for_non_iam_and_expired_iam(self) -> None:
        urls: list[str] = []

        async def fake_request(method, url, **kwargs):
            urls.append(url)
            return httpx.Response(200, json={
                'code': C.IAM_CONFIRM_REQUIRED_CODE})

        # 非 IAM token 的 200901 只按 IAM 业务错误上报（不 confirm）。
        with mock.patch.object(client, '_request', new=fake_request):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.session_info(_jwt()))
        self.assertEqual(ctx.exception.status, 502)
        self.assertEqual(ctx.exception.code, 'service_error')
        self.assertEqual(len(urls), 1)
        # IAM token 已过期：按登录失效，不 confirm。
        urls.clear()
        expired = _jwt(iss=C.IAM_ISSUER, sub='iam-user',
                       exp=int(time.time()) - 1)
        with mock.patch.object(client, '_request', new=fake_request):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.session_info(expired))
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')
        self.assertEqual(len(urls), 1)

    def test_session_info_surfaces_1_3_8_session_reason_header(self) -> None:
        for reason, word in (('replaced', '其它设备'), ('expired', '过期')):
            async def fake_request(method, url, _reason=reason, **kwargs):
                return httpx.Response(
                    401,
                    headers={'X-Raccoon-Session-Reason': _reason},
                    json={'code': 200003, 'message': 'unauthorized'})

            with self.subTest(reason=reason), \
                    mock.patch.object(client, '_request', new=fake_request):
                with self.assertRaises(PlatformError) as ctx:
                    asyncio.run(client.session_info(_jwt()))
            self.assertEqual(ctx.exception.status, 401)
            self.assertEqual(ctx.exception.code, 'login_expired')
            self.assertIn(word, ctx.exception.message)
            self.assertIn(reason, ctx.exception.message)

    def test_iam_confirm_requires_code_zero_and_optional_client_headers(
            self) -> None:
        seen: list[dict] = []
        payloads = [{'code': 1}, {'data': {}}, {'code': 0, 'data': {'ok': True}}]

        async def fake_request(method, url, **kwargs):
            seen.append({'method': method, 'url': url,
                         'headers': kwargs.get('headers') or {},
                         'body': kwargs.get('body')})
            return httpx.Response(200, json=payloads.pop(0))

        with mock.patch.object(client, '_request', new=fake_request):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.iam_confirm('tok'))
            self.assertEqual(ctx.exception.code, 'bad_request')
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(client.iam_confirm('tok'))
            self.assertEqual(ctx.exception.code, 'iam_confirm_failed')
            out = asyncio.run(client.iam_confirm(
                'tok', {'attribution': 'x'},
                account={'uid': 'rc_1', 'deviceId': 'dev-1'}))
        self.assertEqual(out, {'ok': True})
        first = seen[0]
        self.assertEqual(first['method'], 'POST')
        self.assertTrue(first['url'].endswith('/api/web/auth/v1/iam/confirm'))
        self.assertEqual(first['body'], {})
        self.assertEqual(first['headers'], {
            'Content-Type': 'application/json',
            'Authorization': 'Bearer tok'})
        headers = seen[-1]['headers']
        self.assertEqual(seen[-1]['body'], {'attribution': 'x'})
        self.assertEqual(headers['X-Client-Device-ID'], 'dev-1')
        self.assertEqual(headers['X-Client-Version'], C.CLIENT_VERSION)
        self.assertEqual(headers['X-Client-Platform'], C.CLIENT_PLATFORM)

    def test_session_points_is_skipped_for_enterprise_local(self) -> None:
        calls: list = []

        async def fake_request(*args, **kwargs):
            calls.append(args)
            return httpx.Response(200, json={'code': 0})

        with mock.patch.object(client, '_request', new=fake_request):
            self.assertIsNone(asyncio.run(client.session_points(
                's-1', 'tok', enterprise_local=True)))
        self.assertEqual(calls, [])

    def test_session_points_cloud_query_and_minimal_headers(self) -> None:
        seen: dict = {}

        async def fake_request(method, url, **kwargs):
            seen.update(url=url, headers=kwargs.get('headers') or {})
            return httpx.Response(200, json={
                'code': 0, 'data': {'total_points_consumed': 12}})

        with mock.patch.object(client, '_request', new=fake_request):
            total = asyncio.run(client.session_points(
                'a/b c', 'tok', runtime_environment='cloud'))
        self.assertEqual(total, 12)
        self.assertIn('/sessions/a%2Fb%20c/points-consumed', seen['url'])
        self.assertTrue(seen['url'].endswith('?runtime_environment=cloud'))
        # 官方 `hostedModels.request()` 只带 Authorization（+条件 X-Org-Code）。
        self.assertEqual(seen['headers'], {'Authorization': 'Bearer tok'})
        seen.clear()
        with mock.patch.object(client, '_request', new=fake_request):
            asyncio.run(client.session_points(
                's-1', 'tok', runtime_environment='local',
                account={'orgCode': 'personal'}))
        self.assertNotIn('?', seen['url'])
        self.assertNotIn('X-Org-Code', seen['headers'])
        with mock.patch.object(client, '_request', new=fake_request):
            asyncio.run(client.session_points('s-1', 'tok', org_code='acme'))
        self.assertEqual(seen['headers']['X-Org-Code'], 'acme')

    def test_session_points_rejects_bad_responses_and_numbers(self) -> None:
        async def bad_status(method, url, **kwargs):
            return httpx.Response(500, json={'code': 0})

        async def bad_code(method, url, **kwargs):
            return httpx.Response(200, json={'code': 200901})

        async def network(method, url, **kwargs):
            raise httpx.ConnectError('down')

        for fake, expected in ((bad_status, 'session_points_unavailable'),
                               (bad_code, 'session_points_unavailable'),
                               (network, 'network_error')):
            with self.subTest(fake=fake.__name__):
                with mock.patch.object(client, '_request', new=fake):
                    with self.assertRaises(PlatformError) as ctx:
                        asyncio.run(client.session_points('s', 'tok'))
                self.assertEqual(ctx.exception.code, expected)

        def fake_value(total):
            async def fake_request(method, url, **kwargs):
                # 用 text 而不是 json=：httpx 的 json 编码会拒绝 NaN / Inf。
                return httpx.Response(200, text=json.dumps({
                    'code': 0, 'data': {'total_points_consumed': total}}))
            return fake_request

        for raw, expected in ((7, 7), (0, 0), (1.5, 1.5), (-1, None),
                              ('3', None), (True, None),
                              (float('nan'), None), (float('inf'), None)):
            with self.subTest(raw=raw):
                with mock.patch.object(client, '_request',
                                       new=fake_value(raw)):
                    got = asyncio.run(client.session_points('s', 'tok'))
                self.assertEqual(got, expected)
        # 没有 data / 字段不是对象：不是错误，只是拿不到数值。
        async def no_data(method, url, **kwargs):
            return httpx.Response(200, json={'code': 0, 'data': 'x'})
        with mock.patch.object(client, '_request', new=no_data):
            self.assertIsNone(asyncio.run(client.session_points('s', 'tok')))

    def test_runtime_id_matches_the_official_hmac_shape(self) -> None:
        value = '12345678-1234-4123-8123-123456789abc'
        self.assertEqual(client.runtime_id(value, now_ms=1_700_000_000_000),
                         '11b6749b-68aa-8b9e-8846-1bdb56ab1114')
        # key 统一小写；同一 5 分钟窗口内稳定，跨窗口变化。
        self.assertEqual(
            client.runtime_id(value.upper(), now_ms=1_700_000_000_000),
            client.runtime_id(value, now_ms=1_700_000_000_000))
        self.assertEqual(client.runtime_id(value, now_ms=0),
                         client.runtime_id(value, now_ms=299_999))
        self.assertNotEqual(client.runtime_id(value, now_ms=0),
                            client.runtime_id(value, now_ms=300_000))
        parsed = uuid.UUID(client.runtime_id(value))
        self.assertEqual(parsed.version, 8, '第 6 字节高位固定 0x80')
        self.assertEqual(parsed.variant, uuid.RFC_4122)

    def test_runtime_heartbeat_headers_and_204(self) -> None:
        seen: list[dict] = []

        async def fake_request(method, url, **kwargs):
            seen.append({'method': method, 'url': url,
                         'headers': kwargs.get('headers') or {}})
            return httpx.Response(204)

        with mock.patch.object(client, '_request', new=fake_request), \
                mock.patch.object(client, 'runtime_id', return_value='rid-x'):
            ok = asyncio.run(client.runtime_heartbeat(
                {'uid': 'rc_1', 'orgCode': 'acme'}, 'tok',
                uuid_value='uuid-1', device_id='dev-1',
                os_version='10.0.19045'))
        self.assertTrue(ok)
        first = seen[0]
        self.assertEqual(first['method'], 'GET')
        self.assertEqual(first['url'], C.DESKTOP_BASE + '/runtime/hb')
        headers = first['headers']
        self.assertEqual(headers['X-Client-Name'], C.CLIENT_DIAGNOSTIC_NAME)
        self.assertEqual(headers['X-Client-Version'], C.CLIENT_VERSION_RAW)
        self.assertEqual(headers['X-Client-Version'], '1.3.9')
        self.assertEqual(headers['X-Client-Platform'], C.CLIENT_PLATFORM)
        self.assertEqual(headers['X-Client-Channel'], 'official')
        self.assertEqual(headers['X-Org-Code'], 'acme')
        self.assertEqual(headers['X-Client-Device-Id'], 'dev-1')
        self.assertEqual(headers['X-Client-OS-Version'], '10.0.19045')
        self.assertEqual(headers['X-Raccoon-Runtime-Id'], 'rid-x')
        self.assertNotIn('Content-Type', headers)
        # personal / 空组织码不发 X-Org-Code；无设备 / runtime 不带对应头。
        seen.clear()
        with mock.patch.object(client, '_request', new=fake_request):
            asyncio.run(client.runtime_heartbeat(
                {'orgCode': 'personal'}, 'tok'))
        headers = seen[0]['headers']
        for key in ('X-Org-Code', 'X-Client-Device-Id',
                    'X-Client-OS-Version', 'X-Raccoon-Runtime-Id'):
            self.assertNotIn(key, headers)
        # 设备存在但 OS 版本为空：只带设备头。
        seen.clear()
        with mock.patch.object(client, '_request', new=fake_request):
            asyncio.run(client.runtime_heartbeat({}, 'tok', device_id='dev-1'))
        self.assertEqual(seen[0]['headers']['X-Client-Device-Id'], 'dev-1')
        self.assertNotIn('X-Client-OS-Version', seen[0]['headers'])
        # best-effort：空 token 不发请求；非 204 只算失败；网络错误不抛。
        self.assertFalse(asyncio.run(client.runtime_heartbeat({}, '')))

        async def not_modified(method, url, **kwargs):
            return httpx.Response(200)

        async def down(method, url, **kwargs):
            raise httpx.ConnectError('down')

        for fake in (not_modified, down):
            with mock.patch.object(client, '_request', new=fake):
                self.assertFalse(
                    asyncio.run(client.runtime_heartbeat({}, 'tok')))

    def test_dump_tool_writes_bodies_without_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {'WB_RACCOON_DUMP_DIR': tmp}):
            client._dump_request('POST', 'https://x/api/web/points/v1/bills',
                                 {'paging': {'limit': 50}})
            client._dump_response(200, '{"code": 0, "data": {"items": []}}')
            names = os.listdir(tmp)
            self.assertTrue(any(n.startswith('request-') for n in names))
            self.assertTrue(any(n.startswith('response-') for n in names))
            blob = ''
            for name in names:
                with open(os.path.join(tmp, name), encoding='utf-8') as fh:
                    blob += fh.read()
            self.assertIn('/api/web/points/v1/bills', blob)
            self.assertNotIn('Authorization', blob)
            self.assertNotIn('Bearer', blob)

    def test_dump_tool_is_off_by_default(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('WB_RACCOON_DUMP_DIR', None)
            self.assertFalse(client._dump_dir())
            self.assertEqual(client._dump_path('request', 'json'), '')


class RaccoonAdapterTest(unittest.TestCase):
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
        self.adapter = RaccoonAdapter()

    def tearDown(self) -> None:
        if db._conn is not None:
            db._conn.close()
        db._conn = None
        config.DB_PATH = self._orig_db

    def _seed(self, **overrides) -> dict:
        uid = str(overrides.pop('uid', 'rc_1'))
        access = overrides.pop('token', _jwt(user_id='u-1'))
        data = {'uid': uid, 'token': access,
                'refreshToken': overrides.pop('refreshToken', _jwt(user_id='u-1')),
                'expiredAt': store.iso_from_epoch(time.time() + 3600)}
        data.update(overrides)
        store.save_account(data)
        return data

    @staticmethod
    async def _fake_token(_account, **_kwargs) -> str:
        return 'access-token'

    # ── 导入 ──────────────────────────────────────────────
    def test_import_account_derives_uid_from_jwt(self) -> None:
        access = _jwt(user_id='u-77')
        public = self.adapter.import_account({
            'access_token': access,
            'refresh_token': _jwt(user_id='u-77', jti='a')})
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['token'], access)
        self.assertTrue(raw['refreshToken'])
        self.assertTrue(raw['expiredAt'])
        self.assertEqual(raw['loginState'], '正常')
        # 同一用户换一对 token 重新导入，仍是同一条账号。
        again = self.adapter.import_account({
            'access_token': access,
            'refresh_token': _jwt(user_id='u-77', jti='b')})
        self.assertEqual(public['uid'], again['uid'])

    def test_import_accepts_cookie_fragment(self) -> None:
        public = self.adapter.import_account({
            'cookie': f'foo=1; xhx_token={_jwt(user_id="u-9")}; bar=2',
            'refresh_token': _jwt(user_id='u-9')})
        raw = store.read_account(public['uid'])
        self.assertTrue(raw['token'].count('.') == 2)

    def test_import_requires_credentials(self) -> None:
        with self.assertRaises(PlatformError):
            self.adapter.import_account({'name': 'nothing'})

    def test_import_iam_access_discards_refresh(self) -> None:
        """1.3.6：IAM access 不可刷新，导入时丢弃 refresh（boxAgentAuthFile 同口径）。"""
        iam = _jwt(iss=C.IAM_ISSUER, sub='iam-user', user_id='u-iam')
        public = self.adapter.import_account({
            'access_token': iam,
            'refresh_token': _jwt(user_id='u-iam', jti='r')})
        raw = store.read_account(public['uid'])
        self.assertEqual(raw['token'], iam)
        self.assertEqual(raw['refreshToken'], '')
        self.assertTrue(public['is_iam'])
        self.assertFalse(public['has_refresh_token'])
        self.assertFalse(public['token_auto_refresh'])

    def test_import_from_desktop_reads_auth_json(self) -> None:
        config_dir = Path(self.tmp.name) / 'box-agent' / 'config'
        config_dir.mkdir(parents=True)
        access = _jwt(user_id='u-desk')
        (config_dir / 'auth.json').write_text(json.dumps({
            # 部分版本把凭据包在 `auth` 里，真实文件也是这个形状。
            'auth': {'access_token': access,
                     'refresh_token': _jwt(user_id='u-desk', jti='r'),
                     'office_org_name': '测试组织'}}), encoding='utf-8')
        with mock.patch.dict(os.environ,
                             {'BOX_AGENT_CONFIG_DIR': str(config_dir)}):
            out = self.adapter.import_from_desktop()
        self.assertEqual(out['platform'], 'raccoon')
        self.assertEqual(len(out['imported']), 1)
        self.assertTrue(out['sources'][0].endswith('auth.json'))
        uid = out['imported'][0]['uid']
        raw = store.read_account(uid)
        self.assertEqual(raw['token'], access)
        self.assertEqual(raw['source'], 'desktop')
        self.assertEqual(raw['office_org_name'], '测试组织')
        # 只读客户端，不回写它的文件。
        self.assertTrue((config_dir / 'auth.json').is_file())

    def test_import_from_desktop_reads_installed_office_raccoon(self) -> None:
        """安装版 1.2.x：`.office-raccoon/agent/config` + 独立设备号，且无 refresh。"""
        root = Path(self.tmp.name)
        config_dir = root / '.office-raccoon' / 'agent' / 'config'
        config_dir.mkdir(parents=True)
        access = _jwt(user_id='u-installed')
        (config_dir / 'auth.json').write_text(json.dumps({
            'access_token': access,
            'office_identity': 'personal',
        }), encoding='utf-8')
        roaming = root / 'roaming'
        identity_dir = roaming / 'office-raccoon'
        identity_dir.mkdir(parents=True)
        (identity_dir / 'desktop-device-identity.json').write_text(json.dumps({
            'clientDeviceId': 'df126613-8837-475a-a11e-a66125970f03',
        }), encoding='utf-8')

        with mock.patch.dict(os.environ, {
                'RACCOON_DESKTOP_CONFIG_DIR': str(config_dir),
                'BOX_AGENT_CONFIG_DIR': '',
                'APPDATA': str(roaming)}):
            out = self.adapter.import_from_desktop()

        self.assertEqual(len(out['imported']), 1)
        self.assertTrue(out['sources'][0].endswith('auth.json'))
        raw = store.read_account(out['imported'][0]['uid'])
        self.assertEqual(raw['token'], access)
        self.assertEqual(raw['refreshToken'], '')
        self.assertEqual(raw['deviceId'],
                         'df126613-8837-475a-a11e-a66125970f03')
        # 桌面端接口的 X-Client-Device-ID 用客户端自己的号，而不是派生值。
        self.assertEqual(store.device_id_for(raw),
                         'df126613-8837-475a-a11e-a66125970f03')

    def test_import_from_desktop_skips_bad_entries(self) -> None:
        from server.platforms.raccoon import desktop  # noqa: PLC0415

        entries = [
            {'access_token': _jwt(user_id='u-ok'),
             'refresh_token': _jwt(user_id='u-ok', jti='r')},
            {'nickname': '没有凭据'},
        ]
        with mock.patch.object(desktop, 'read_accounts',
                               return_value=entries), \
                mock.patch.object(desktop, 'storage_paths', return_value=[
                    {'path': Path('C:/Users/Public/.box-agent/config/auth.json'),
                     'user': 'x'}]):
            out = self.adapter.import_from_desktop()
        self.assertEqual(len(out['imported']), 1)
        self.assertEqual(len(out['failed']), 1)
        self.assertIn('auth.json', out['sources'][0])

    def test_import_local_bundle_reads_uploaded_auth_and_device(self) -> None:
        """登录器只发文件名 + base64：解析与设备号合并都在服务端完成。"""
        access = _jwt(user_id='u-upload')
        files = [
            {'name': 'auth.json', 'data': base64.b64encode(json.dumps({
                # 上传的也是「凭据包在 auth 里」这种真实客户端形状
                'auth': {'access_token': access,
                         'refresh_token': _jwt(user_id='u-upload', jti='r'),
                         'office_org_name': '上传组织'}}).encode()).decode()},
            {'name': 'desktop-device-identity.json',
             'data': base64.b64encode(json.dumps({
                 'clientDeviceId': 'dev-upload'}).encode()).decode()},
        ]
        out = self.adapter.import_local_bundle(files)
        self.assertEqual(out['platform'], 'raccoon')
        self.assertEqual(len(out['imported']), 1)
        raw = store.read_account(out['imported'][0]['uid'])
        self.assertEqual(raw['token'], access)
        self.assertEqual(raw['deviceId'], 'dev-upload')
        self.assertEqual(raw['office_org_name'], '上传组织')
        self.assertEqual(raw['source'], 'desktop')
        # 用户电脑上的路径不回到服务端：这里的账号不该带 desktopPath
        self.assertNotIn('desktopPath', raw)

    def test_import_local_bundle_rejects_files_without_credentials(self) -> None:
        files = [{'name': 'auth.json',
                  'data': base64.b64encode(b'{"nickname": "x"}').decode()}]
        with self.assertRaises(ValueError):
            self.adapter.import_local_bundle(files)

    def test_local_import_spec_covers_installed_and_legacy_dirs(self) -> None:
        entries = RaccoonAdapter.local_import_spec()
        paths = {item['path'] for item in entries if item['path']}
        self.assertIn('~/.office-raccoon/agent/config/auth.json', paths)
        self.assertIn('~/.box-agent/config/auth.json', paths)
        # 1.3.6 企业版独立 agent home / profile 与设备身份目录。
        self.assertIn('~/.box-agent-*/config/auth.json', paths)
        self.assertIn('~/raccoon-enterprise-*/desktop-device-identity.json', paths)
        self.assertIn('~/AppData/Roaming/raccoon-enterprise-*/'
                      'desktop-device-identity.json', paths)
        envs = {item.get('env') for item in entries if item.get('env')}
        self.assertIn('RACCOON_DESKTOP_CONFIG_DIR', envs)
        self.assertIn('BOX_AGENT_CONFIG_DIR', envs)
        self.assertIn('BOX_AGENT_HOME', envs)
        agent_home = [item for item in entries
                      if item.get('env') == 'BOX_AGENT_HOME']
        self.assertEqual(agent_home[0].get('subdir'), 'config')
        names = {item['name'] for item in entries}
        self.assertIn('desktop-device-identity.json', names)

    # ── token 轮换 ────────────────────────────────────────
    def test_refresh_rotates_and_persists_both_tokens(self) -> None:
        self._seed(token='', expiredAt='',
                   refreshToken=_jwt(user_id='u-1', jti='old'))
        new_access = _jwt(user_id='u-1', jti='new-access')

        async def fake_refresh(refresh, **kwargs):
            self.assertIn('old', store.jwt_payload(refresh).get('jti', ''))
            return {'access_token': new_access,
                    'refresh_token': _jwt(user_id='u-1', jti='new-refresh'),
                    'expires_at': time.time() + 3600,
                    'refresh_expires_at': time.time() + 86400}

        with mock.patch.object(client, 'refresh', new=fake_refresh):
            token = asyncio.run(self.adapter._token_for(
                store.read_account('rc_1'), proxy=None))
        self.assertEqual(token, new_access)
        raw = store.read_account('rc_1')
        self.assertEqual(raw['token'], new_access)
        self.assertIn('new-refresh', store.jwt_payload(
            raw['refreshToken']).get('jti', ''))
        self.assertTrue(raw['refreshExpiredAt'])

    def test_refresh_conflict_marks_login_expired(self) -> None:
        self._seed(token='', expiredAt='')

        async def fake_refresh(refresh, **kwargs):
            raise PlatformError('refresh_conflict', status=401,
                                code='login_expired')

        with mock.patch.object(client, 'refresh', new=fake_refresh):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter._token_for(
                    store.read_account('rc_1'), proxy=None))
        self.assertEqual(store.read_account('rc_1')['loginState'], '登录已失效')

    def test_access_only_account_is_used_then_expires(self) -> None:
        self._seed(refreshToken='')
        token = asyncio.run(self.adapter._token_for(
            store.read_account('rc_1'), proxy=None))
        self.assertTrue(token)
        self.assertEqual(self.adapter._tokens['rc_1'][1], token)

    def test_iam_access_is_used_without_refresh(self) -> None:
        """IAM token 不 refresh、也不用普通账号的 300s 提前窗口。"""
        access = _jwt(iss=C.IAM_ISSUER, sub='iam-user', user_id='u-iam',
                      exp=int(time.time()) + 60)
        self._seed(token=access,
                   refreshToken=_jwt(user_id='u-iam', jti='old'),
                   expiredAt=store.iso_from_epoch(time.time() + 60))

        async def boom(*args, **kwargs):
            raise AssertionError('IAM access 不该 refresh')

        with mock.patch.object(client, 'refresh', new=boom):
            token = asyncio.run(self.adapter._token_for(
                store.read_account('rc_1'), proxy=None))
        self.assertEqual(token, access)
        # 且再次取用时命中缓存（同样不 refresh）。
        with mock.patch.object(client, 'refresh', new=boom):
            self.assertEqual(
                asyncio.run(self.adapter._token_for(
                    store.read_account('rc_1'), proxy=None)), access)

    def test_expired_iam_access_is_login_expired(self) -> None:
        access = _jwt(iss=C.IAM_ISSUER, sub='iam-user', user_id='u-iam',
                      exp=int(time.time()) - 10)
        self._seed(token=access,
                   refreshToken=_jwt(user_id='u-iam', jti='old'),
                   expiredAt=store.iso_from_epoch(time.time() - 10))

        async def boom(*args, **kwargs):
            raise AssertionError('IAM access 不该 refresh')

        with mock.patch.object(client, 'refresh', new=boom):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter._token_for(
                    store.read_account('rc_1'), proxy=None))
        self.assertEqual(ctx.exception.status, 401)
        self.assertEqual(ctx.exception.code, 'login_expired')
        self.assertEqual(store.read_account('rc_1')['loginState'], '登录已失效')

    def test_refresh_account_probes_iam_instead_of_refreshing(self) -> None:
        access = _jwt(iss=C.IAM_ISSUER, sub='iam-user', user_id='u-iam')
        self._seed(token=access, refreshToken=_jwt(user_id='u-iam', jti='old'))
        seen: list[str] = []

        async def fake_probe(token, **kwargs):
            seen.append(token)
            return {'state': 'ok', 'models': 3, 'message': ''}

        async def boom(*args, **kwargs):
            raise AssertionError('IAM access 不该 refresh')

        with mock.patch.object(client, 'probe', new=fake_probe), \
                mock.patch.object(self.adapter, '_token_for', new=boom):
            public = asyncio.run(self.adapter.refresh_account('rc_1'))
        self.assertEqual(seen, [access])
        self.assertEqual(store.read_account('rc_1')['loginState'], '正常')
        self.assertTrue(public['has_token'])

    # ── 模型目录 ──────────────────────────────────────────
    def test_default_alias_maps_to_builtin_default_model(self) -> None:
        self.assertEqual(self.adapter.upstream_model('default'), C.DEFAULT_MODEL)
        self.assertEqual(self.adapter.upstream_model(''), C.DEFAULT_MODEL)
        self.assertEqual(self.adapter.upstream_model('sn-glm-5-3'), 'sn-glm-5-3')
        # `default` 是别名，不该被本地未知模型校验拦下。
        self.adapter._assert_known_model('default')

    def test_public_model_backfills_display_levels_for_legacy_cache(self) -> None:
        model = self.adapter._public_model({
            'id': 'sn-glm-5-3',
            'thinking': {'managed': True, 'supported': True,
                         'can_disable': False,
                         'levels': ['level_1', 'level_3', 'level_5'],
                         'default_level': 'level_1'}})
        self.assertEqual(model['reasoning_efforts'],
                         ['level_1', 'level_3', 'level_5'])
        self.assertEqual(model['thinking']['display_levels'], [
            {'value': 'level_1', 'label': 'level_1'},
            {'value': 'level_3', 'label': 'level_3'},
            {'value': 'level_5', 'label': 'level_5'}])
        # 新缓存带 display_levels 时原样保留 label，并从 value 补齐 levels。
        model = self.adapter._public_model({
            'id': 'sn-glm-5-3',
            'thinking': {'managed': True, 'supported': True,
                         'can_disable': False,
                         'display_levels': [
                             {'value': 'level_1', 'label': '轻'},
                             {'value': 'level_3', 'label': '中'}],
                         'default_level': 'level_1'}})
        self.assertEqual(model['reasoning_efforts'], ['level_1', 'level_3'])
        self.assertEqual(model['thinking']['display_levels'][0],
                         {'value': 'level_1', 'label': '轻'})

    def test_public_model_prefers_1_3_8_catalog_reasoning_efforts(self) -> None:
        model = self.adapter._public_model({
            'id': 'sn-glm-5-3',
            'reasoning_efforts': ['fast', 'high', 'xhigh'],
            'thinking': {'managed': True, 'supported': True,
                         'can_disable': False,
                         'levels': ['level_1', 'level_3'],
                         'default_level': 'level_1'}})
        self.assertEqual(model['reasoning_efforts'],
                         ['fast', 'high', 'xhigh'])
        self.assertEqual(model['thinking']['levels'], ['level_1', 'level_3'])

    def test_unknown_model_is_rejected_locally(self) -> None:
        self._seed()
        db.set_setting('platforms.raccoon.models', {
            'fetched_at': int(time.time()),
            'models': [{'id': 'sn-glm-5-3', 'name': 'GLM'}]})
        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(self.adapter.chat(
                'not-a-model', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.code, 'model_not_found')

    def test_list_models_falls_back_to_default_snapshot(self) -> None:
        async def offline(**kwargs):
            return []

        with mock.patch.object(self.adapter, '_live_models', new=offline):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        ids = {m['id'] for m in models}
        self.assertIn('raccoon/sn-glm-5-3', ids)
        self.assertTrue(all(m['realm'] == 'cn' for m in models))
        self.assertIn('raccoon/sn-glm-5-3', self.adapter.cached_model_ids())
        by_id = {m['id']: m for m in models}
        # 展示名是客户端里的短名，长句放 description。
        self.assertEqual(by_id['raccoon/sn-glm-5-3']['name'], 'GLM-5.3')
        self.assertEqual(by_id['raccoon/sn-glm-5-3']['description'],
                         '适合复杂办公任务、代码开发和调试等任务')
        # `visible=false` 的三条仍要出现在列表里（可直接调用）。
        self.assertFalse(by_id['raccoon/raccoon-090dd3']['visible'])
        self.assertTrue(by_id['raccoon/sn-glm-5-3']['visible'])

    def test_list_models_saves_live_catalog(self) -> None:
        async def live(**kwargs):
            return [{'id': 'sn-x', 'name': 'X', 'context_length': 1000,
                     'max_tokens': 100, 'tags': ['vision'],
                     'modalities': ['text', 'image'], 'reasoning': True}]

        with mock.patch.object(self.adapter, '_live_models', new=live):
            models = asyncio.run(self.adapter.list_models(refresh=True))
        self.assertEqual(models[0]['id'], 'raccoon/sn-x')
        self.assertTrue(models[0]['attachment'])
        self.assertTrue(self.adapter._cached_models())

    def test_live_models_refreshes_once_on_401(self) -> None:
        self._seed()
        calls: list[str] = []
        forced: list[bool] = []

        async def fake_fetch(token, **kwargs):
            calls.append(token)
            if len(calls) == 1:
                raise PlatformError('expired', status=401, code='auth_expired')
            return [{'id': 'sn-x', 'name': 'X'}]

        async def fake_token_for(account, *, proxy, force=False):
            forced.append(force)
            return 'new-token' if force else 'old-token'

        with mock.patch.object(self.adapter, '_token_for', new=fake_token_for), \
                mock.patch.object(client, 'fetch_catalog', new=fake_fetch):
            models = asyncio.run(self.adapter._live_models(timeout=5))
        self.assertEqual([m['id'] for m in models], ['sn-x'])
        self.assertEqual(calls, ['old-token', 'new-token'])
        self.assertEqual(forced, [False, True])

    def test_live_models_skips_401_retry_without_refresh_token(self) -> None:
        self._seed(refreshToken='')
        calls: list[str] = []

        async def fake_fetch(token, **kwargs):
            calls.append(token)
            raise PlatformError('expired', status=401, code='auth_expired')

        async def fake_token_for(account, *, proxy, force=False):
            return 'access-only'

        with mock.patch.object(self.adapter, '_token_for', new=fake_token_for), \
                mock.patch.object(client, 'fetch_catalog', new=fake_fetch):
            models = asyncio.run(self.adapter._live_models(timeout=5))
        self.assertEqual(models, [])
        self.assertEqual(calls, ['access-only'])

    def test_cold_catalog_refreshes_before_rejecting(self) -> None:
        """冷启动缓存为空时，真实模型不能被内置兜底判死。"""
        self._seed()

        async def live(**kwargs):
            return [{'id': 'sn-qwen4-max', 'name': 'Qwen4-Max'}]

        with mock.patch.object(self.adapter, '_live_models', new=live):
            asyncio.run(self.adapter._ensure_known_model('sn-qwen4-max'))
        self.assertIn('raccoon/sn-qwen4-max',
                      self.adapter.cached_model_ids())

    def test_unknown_model_still_rejected_after_empty_refresh(self) -> None:
        self._seed()

        async def empty(**kwargs):
            return []

        with mock.patch.object(self.adapter, '_live_models', new=empty):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter._ensure_known_model('no-such-model'))

    # ── 对话 ──────────────────────────────────────────────
    def test_stream_relay_forwards_chunks_and_usage(self) -> None:
        self._seed()

        class FakeResponse:
            def __init__(self) -> None:
                self.closed = False

            async def aclose(self) -> None:
                self.closed = True

        response = FakeResponse()

        async def fake_open(*args, **kwargs):
            return response

        async def fake_chunks(_response):
            yield {'model': 'sn-glm-5-3',
                   'choices': [{'delta': {'role': 'assistant'}}]}
            yield {'model': 'sn-glm-5-3',
                   'choices': [{'delta': {'content': 'he'}}]}
            yield {'model': 'sn-glm-5-3',
                   'choices': [{'delta': {'content': 'llo'},
                                'finish_reason': 'stop'}],
                   'usage': {'prompt_tokens': 3, 'completion_tokens': 2}}

        async def collect() -> list[dict]:
            with mock.patch.object(self.adapter, '_token_for',
                                   new=self._fake_token), \
                    mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(client, 'iter_chunks', new=fake_chunks):
                chat = await self.adapter._chat_once(
                    store.read_account('rc_1'), 'sn-glm-5-3',
                    {'messages': [{'role': 'user', 'content': 'hi'}],
                     'stream': True},
                    'raccoon/sn-glm-5-3', proxy=None,
                    runtime=runtime_settings.load('raccoon'))
                out = [chunk async for chunk in chat.stream]
                return out, chat

        chunks, chat = asyncio.run(collect())
        text = ''.join((chunk['choices'][0]['delta'].get('content') or '')
                       for chunk in chunks)
        self.assertEqual(text, 'hello')
        self.assertEqual(chat.usage['completion_tokens'], 2)
        self.assertTrue(response.closed)

    def test_stream_rejects_silent_model_fallback(self) -> None:
        self._seed()

        class FakeResponse:
            async def aclose(self) -> None:
                return None

        async def fake_open(*args, **kwargs):
            return FakeResponse()

        async def fake_chunks(_response):
            yield {'model': 'sn-default',
                   'choices': [{'delta': {'content': 'wrong'}}]}

        async def run() -> None:
            with mock.patch.object(self.adapter, '_token_for',
                                   new=self._fake_token), \
                    mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(client, 'iter_chunks', new=fake_chunks):
                chat = await self.adapter._chat_once(
                    store.read_account('rc_1'), 'sn-glm-5-3',
                    {'messages': [], 'stream': True},
                    'raccoon/sn-glm-5-3', proxy=None,
                    runtime=runtime_settings.load('raccoon'))
                _ = [chunk async for chunk in chat.stream]

        with self.assertRaises(PlatformError) as ctx:
            asyncio.run(run())
        self.assertEqual(ctx.exception.code, 'model_fallback')

    def test_stream_falls_back_to_v1_non_stream(self) -> None:
        self._seed()
        calls: list[str] = []

        async def fake_open(*args, **kwargs):
            raise PlatformError('invalid upstream stream response', status=502,
                                code='not_sse')

        async def fake_chat(account, access, body, *, base, **kwargs):
            calls.append(base)
            return {'id': 'chatcmpl-1', 'created': 1,
                    'model': 'sn-glm-5-3',
                    'choices': [{'index': 0, 'finish_reason': 'stop',
                                 'message': {'role': 'assistant',
                                             'content': 'fallback'}}],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2}}

        async def run() -> list[dict]:
            with mock.patch.object(self.adapter, '_token_for',
                                   new=self._fake_token), \
                    mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(client, 'chat', new=fake_chat):
                chat = await self.adapter._chat_once(
                    store.read_account('rc_1'), 'sn-glm-5-3',
                    {'messages': [], 'stream': True},
                    'raccoon/sn-glm-5-3', proxy=None,
                    runtime=runtime_settings.load('raccoon'))
                return [chunk async for chunk in chat.stream]

        chunks = asyncio.run(run())
        self.assertEqual(calls, [C.LLM_V1])
        text = ''.join((chunk['choices'][0]['delta'].get('content') or '')
                       for chunk in chunks)
        self.assertEqual(text, 'fallback')

    def test_non_stream_falls_back_to_v1(self) -> None:
        self._seed()
        calls: list[str] = []

        async def fake_chat(account, access, body, *, base, **kwargs):
            calls.append(base)
            if base == C.LLM_V2:
                raise PlatformError('upstream boom', status=502,
                                    code='upstream_error')
            return {'id': 'chatcmpl-1', 'created': 1,
                    'model': 'sn-glm-5-3',
                    'choices': [{'index': 0, 'finish_reason': 'stop',
                                 'message': {'role': 'assistant',
                                             'content': 'ok'}}],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 1}}

        async def run():
            with mock.patch.object(self.adapter, '_token_for',
                                   new=self._fake_token), \
                    mock.patch.object(client, 'chat', new=fake_chat):
                return await self.adapter._chat_once(
                    store.read_account('rc_1'), 'sn-glm-5-3',
                    {'messages': []}, 'raccoon/sn-glm-5-3', proxy=None,
                    runtime=runtime_settings.load('raccoon'))

        chat = asyncio.run(run())
        self.assertEqual(calls, [C.LLM_V2, C.LLM_V1])
        self.assertEqual(chat.payload['choices'][0]['message']['content'], 'ok')

    # ── 签到 / 积分 ───────────────────────────────────────
    @staticmethod
    def _today_or_grace_day() -> str:
        now = client.beijing_now()
        day = now.date()
        if now.hour * 60 + now.minute < 90:
            day = day - timedelta(days=1)
        return day.isoformat()

    def test_checkin_counts_today_positive_bills(self) -> None:
        self._seed()
        day = self._today_or_grace_day()

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'popups': [{'points': 300}], 'toast': '到账 300'}

        async def fake_bills(access, **kwargs):
            return [
                {'points': 300, 'created_at': f'{day} 00:05:00'},
                {'points': -1, 'created_at': f'{day} 09:00:00'},
                {'points': 30, 'created_at': '2000-01-01 09:00:00'},
            ]

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertTrue(out['ok'])
        self.assertFalse(out['already'])
        self.assertEqual(out['reward'], 300)
        self.assertIn('300', out['message'])
        self.assertEqual(store.read_account('rc_1')['checkin']['reward'], 300)

    def test_checkin_without_grant_popup_records_today_income_once(self) -> None:
        """桌面端当天已发过分（上游说本次没发）时，这 300 分仍要记一次收入。

        每日签到默认 09:00 跑，那时上游早就发过分了（`granted=false`）。旧口径
        把这种情况一律记 0，于是小浣熊的每日积分在收支里从来不出现——看起来
        就是「签到没完成」。正确口径：按**发放日**记一次，同一天再点不再记。
        """
        self._seed()
        day = self._today_or_grace_day()

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': False, 'popups': [], 'toast': None}

        async def fake_bills(access, **kwargs):
            return [{'points': 300, 'biz_type': 'daily_grant',
                     'grant_at': f'{day} 00:00:00',
                     'created_at': f'{day} 00:05:00'}]

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills):
            first = asyncio.run(self.adapter.checkin('rc_1'))
            second = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertTrue(first['ok'])
        self.assertTrue(first['already'], '本次没触发发放，应算「今日已签到」')
        self.assertEqual(first['reward'], 300)
        self.assertEqual(first['earned_credit'], 300, '今天这 300 分要记一次')
        # 同一天再点：还是「已签到」，但不再重复记收入。
        self.assertTrue(second['already'])
        self.assertEqual(second['earned_credit'], 0)
        self.assertEqual(store.read_account('rc_1')['checkin']['last_result'],
                         'already')

    def test_checkin_ignores_reward_grant_and_makeup(self) -> None:
        """账单里的登录奖励 / 补签不是每日签到，不能算「今天已签」。"""
        self._seed()
        day = self._today_or_grace_day()

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': False, 'popups': [], 'toast': None}

        async def fake_bills(access, **kwargs):
            return [
                {'points': 3000, 'biz_type': 'reward_grant',
                 'grant_at': f'{day} 09:00:00'},
                {'points': 300,
                 'biz_type': 'daily_makeup:u:20261201:free:300:grant',
                 'grant_at': f'{day} 09:00:00'},
            ]

        async def fake_session(access, **kwargs):
            return {}

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills), \
                mock.patch.object(client, 'session_info',
                                  new=fake_session), \
                mock.patch('server.platforms.raccoon.adapter.asyncio.sleep',
                           new=mock.AsyncMock()):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertFalse(out['ok'])
        self.assertEqual(out['reward'], 0)
        self.assertEqual(out['earned_credit'], 0)

    def test_checkin_failure_names_relogin_when_session_untrusted(self) -> None:
        """会话不被上游信任时，失败提示要告诉用户去网页重新登录。"""
        self._seed()
        day = self._today_or_grace_day()

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': False, 'popups': [], 'toast': None}

        async def fake_bills(access, **kwargs):
            return [{'points': 3000, 'biz_type': 'reward_grant',
                     'grant_at': f'{day} 09:00:00'}]

        async def fake_session(access, **kwargs):
            return {'trusted_device': {
                'device_bind_state': 'suspicious', 'trusted': False,
                'needs_relogin': True, 'reason': 'device_session_mismatch'}}

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills), \
                mock.patch.object(client, 'session_info',
                                  new=fake_session), \
                mock.patch('server.platforms.raccoon.adapter.asyncio.sleep',
                           new=mock.AsyncMock()):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertFalse(out['ok'])
        self.assertIn('重新登录', out['message'])

    def test_relogin_hint_uses_1_3_8_session_reason_401(self) -> None:
        """user_info 401 带会话结束原因时，把它变成可操作的重登提示。"""
        async def fake_session(*args, **kwargs):
            raise PlatformError(
                '会话已在其它设备登录，请在网页端重新登录后重新导入凭据（replaced）',
                status=401, code='login_expired')

        with mock.patch.object(client, 'session_info', new=fake_session):
            hint = asyncio.run(self.adapter._relogin_hint(
                {'uid': 'rc_1'}, 'tok', proxy=None, timeout=5))
        self.assertIn('其它设备', hint)
        self.assertIn('重新登录', hint)

    def test_checkin_failure_stays_neutral_when_session_is_fine(self) -> None:
        """会话没问题时不要提「重新登录」——那会把用户引向错误的操作。"""
        self._seed()
        day = self._today_or_grace_day()

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': False, 'popups': [], 'toast': None}

        async def fake_bills(access, **kwargs):
            return []

        async def fake_session(access, **kwargs):
            return {'trusted_device': {'device_bind_state': 'bound',
                                       'trusted': True}}

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills), \
                mock.patch.object(client, 'session_info',
                                  new=fake_session), \
                mock.patch('server.platforms.raccoon.adapter.asyncio.sleep',
                           new=mock.AsyncMock()):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertFalse(out['ok'])
        self.assertNotIn('重新登录', out['message'])

    def test_checkin_skips_upstream_when_today_already_succeeded(self) -> None:
        self._seed()
        store.patch_account('rc_1', {'checkin': {
            'last_at': int(time.time()),
            'last_result': 'ok',
            'continuous_days': 4,
            'reward': 300,
            'checked_day': client.beijing_date(),
            'bills_scanned': 3,
        }})

        async def boom(*args, **kwargs):
            raise AssertionError('今天已签到，不应再打上游')

        with mock.patch.object(client, 'claim_daily_grant', new=boom), \
                mock.patch.object(client, 'bills', new=boom):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])
        self.assertEqual(out['earned_credit'], 0)
        self.assertEqual(out['reward'], 300)
        self.assertEqual(out['continuous_days'], 4)

    def test_checkin_retries_once_on_401(self) -> None:
        self._seed()
        day = self._today_or_grace_day()
        tokens: list[bool] = []

        async def fake_token(_account, *, force=False, **_kwargs):
            tokens.append(bool(force))
            return 'access-new' if force else 'access-old'

        calls: list[str] = []

        async def fake_grant(account, access, **kwargs):
            calls.append(access)
            if access == 'access-old':
                raise PlatformError('expired', status=401,
                                    code='auth_expired')
            return {'ok': True, 'granted': True, 'popups': [], 'toast': ''}

        async def fake_bills(access, **kwargs):
            return [{'points': 300, 'biz_type': 'daily_grant',
                     'grant_at': f'{day} 00:00:00'}]

        with mock.patch.object(self.adapter, '_token_for', new=fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertTrue(out['ok'])
        self.assertFalse(out['already'])
        self.assertEqual(out['earned_credit'], 300)
        self.assertEqual(calls, ['access-old', 'access-new'])
        self.assertEqual(tokens, [False, True])

    def test_concurrent_checkin_only_grants_once(self) -> None:
        self._seed()
        day = client.beijing_date()
        claims = 0

        async def fake_grant(account, access, **kwargs):
            nonlocal claims
            claims += 1
            await asyncio.sleep(0.05)
            return {'ok': True, 'granted': True, 'popups': [], 'toast': ''}

        async def fake_bills(access, **kwargs):
            return [{'points': 300, 'biz_type': 'daily_grant',
                     'grant_at': f'{day} 00:00:00'}]

        async def run():
            with mock.patch.object(self.adapter, '_token_for',
                                   new=self._fake_token), \
                    mock.patch.object(client, 'claim_daily_grant',
                                      new=fake_grant), \
                    mock.patch.object(client, 'bills', new=fake_bills):
                return await asyncio.gather(
                    self.adapter.checkin('rc_1'),
                    self.adapter.checkin('rc_1'))

        first, second = asyncio.run(run())
        self.assertEqual(claims, 1, '并发签到只应领取一次')
        self.assertEqual(sorted([first['earned_credit'],
                                 second['earned_credit']]), [0, 300])

    def test_checkin_reports_client_claim_when_daily_claim_is_claimable(
            self) -> None:
        """1.3.0：`enabled + claimable` 表示今天还没领，且只能客户端过验证码。

        旧实现会报「今日每日积分尚未发放（需当天登录小浣熊客户端）」，但真机
        上登录发放已经改成显式领取——再让用户去登录是无效操作。
        """
        self._seed()

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': False, 'popups': [], 'toast': None,
                    'daily_claim': {'enabled': True, 'status': 'claimable',
                                    'points': 300, 'business_date': ''}}

        async def fake_bills(access, **kwargs):
            return []

        async def boom_session(*args, **kwargs):
            raise AssertionError('显式领取未完成时不该再去查会话状态')

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills), \
                mock.patch.object(client, 'session_info', new=boom_session):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertFalse(out['ok'])
        self.assertEqual(out['reward'], 0)
        self.assertEqual(out['earned_credit'], 0)
        self.assertEqual(out['claim_status'], 'claimable')
        self.assertIn('领取', out['message'])
        self.assertIn('300', out['message'])
        state = store.read_account('rc_1')['checkin']
        self.assertEqual(state['claim_status'], 'claimable')
        self.assertEqual(state['last_result'], 'error')

    def test_checkin_accepts_claimed_daily_points_from_bills(self) -> None:
        """`status=claimed` + 账单有今天的 daily_grant = 今天已签（不重复记账）。"""
        self._seed()
        day = client.beijing_date()

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': False, 'popups': [], 'toast': None,
                    'daily_claim': {'enabled': True, 'status': 'claimed',
                                    'points': 300, 'business_date': day}}

        async def fake_bills(access, **kwargs):
            # 必须是「今天早些时候」的过去时刻：写死 12:39 在上午跑测试时会
            # 落到未来，被 fresh_grant 当成「刚刚发放」而误判成非 already。
            return [{'points': 300, 'biz_type': 'daily_grant',
                     'grant_at': f'{day} 00:00:00',
                     'created_at': f'{day} 00:05:00'}]

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertTrue(out['ok'])
        self.assertTrue(out['already'])
        self.assertEqual(out['reward'], 300)
        self.assertEqual(out['earned_credit'], 300)
        self.assertEqual(out['claim_status'], 'claimed')

    def test_checkin_reports_claimed_but_missing_bill(self) -> None:
        """`claimed` 但账单还没落：说清是「已领待入账」，不要叫用户重登。"""
        self._seed()

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': False, 'popups': [], 'toast': None,
                    'daily_claim': {'enabled': True, 'status': 'claimed',
                                    'points': 300, 'business_date': ''}}

        async def fake_bills(access, **kwargs):
            return []

        async def boom_session(*args, **kwargs):
            raise AssertionError('已领待入账时不该再去查会话状态')

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills), \
                mock.patch.object(client, 'session_info', new=boom_session), \
                mock.patch('server.platforms.raccoon.adapter.asyncio.sleep',
                           new=mock.AsyncMock()):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertFalse(out['ok'])
        self.assertIn('账单尚未入账', out['message'])
        self.assertEqual(out['claim_status'], 'claimed')

    def test_checkin_normalizes_claimable_when_points_already_landed(
            self) -> None:
        """上游还标着 claimable、但今天的分已到账：按已签记，别显示「待领取」。"""
        self._seed()
        day = client.beijing_date()

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': True, 'popups': [], 'toast': None,
                    'daily_claim': {'enabled': True, 'status': 'claimable',
                                    'points': 300, 'business_date': day}}

        async def fake_bills(access, **kwargs):
            return [{'points': 300, 'biz_type': 'daily_grant',
                     'grant_at': f'{day} 00:00:00'}]

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertTrue(out['ok'])
        self.assertEqual(out['claim_status'], 'claimed')

    def test_checkin_claims_when_captcha_param_is_available(self) -> None:
        """账号上带了 `captchaParam` 时走完整的 prepare → claim 链路。"""
        self._seed(captchaParam='captcha-1')

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': False, 'popups': [], 'toast': None,
                    'daily_claim': {'enabled': True, 'status': 'claimable',
                                    'points': 300, 'business_date': ''}}

        async def fake_bills(access, **kwargs):
            return []

        async def fake_prepare(account, access, **kwargs):
            return {'claim_token': 'claim-1', 'points': 300}

        async def fake_claim(account, access, claim_token, captcha, **kwargs):
            self.assertEqual((claim_token, captcha), ('claim-1', 'captcha-1'))
            return {'ok': True, 'status': 'claimed', 'granted_points': 300,
                    'available_points': 1500}

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills), \
                mock.patch.object(client, 'daily_claim_prepare',
                                  new=fake_prepare), \
                mock.patch.object(client, 'daily_claim', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertTrue(out['ok'])
        self.assertFalse(out['already'], '本次真的领取了')
        self.assertEqual(out['reward'], 300)
        self.assertEqual(out['earned_credit'], 300)
        self.assertEqual(out['claim_status'], 'claimed')

    def test_checkin_reports_captcha_error_without_marking_success(self) -> None:
        """验证码错是「需要重新验证」，不是「今天没发」，更不能记成已签。"""
        self._seed(captchaParam='expired')

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': False, 'popups': [], 'toast': None,
                    'daily_claim': {'enabled': True, 'status': 'claimable',
                                    'points': 300, 'business_date': ''}}

        async def fake_bills(access, **kwargs):
            return []

        async def fake_prepare(account, access, **kwargs):
            return {'claim_token': 'claim-1', 'points': 300}

        async def fake_claim(*args, **kwargs):
            raise PlatformError('验证失败', status=400,
                                code='daily_claim_captcha_invalid')

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills), \
                mock.patch.object(client, 'daily_claim_prepare',
                                  new=fake_prepare), \
                mock.patch.object(client, 'daily_claim', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertFalse(out['ok'])
        self.assertEqual(out['earned_credit'], 0)
        self.assertIn('验证码', out['message'])
        self.assertEqual(store.read_account('rc_1')['checkin']['last_result'],
                         'error')
        # 验证码是一次性的：失败后必须清掉预存值，否则之后每次都拿废码撞 1000201。
        self.assertEqual(store.read_account('rc_1').get('captchaParam'), '')

    def test_checkin_treats_already_claimed_as_today_claimed(self) -> None:
        """`already_claimed`（1000204）= 今天已领：按账单核对成 `already`，不报错。"""
        self._seed(captchaParam='captcha-1')
        day = client.beijing_date()

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': False, 'popups': [], 'toast': None,
                    'daily_claim': {'enabled': True, 'status': 'claimable',
                                    'points': 300, 'business_date': day}}

        async def fake_bills(access, **kwargs):
            # 「今天早些时候已领」要用过去的时刻：写死 12:39 在上午跑测试时
            # 会落到未来，被 fresh_grant 当成刚发放，already 判定就反了。
            return [{'points': 300, 'biz_type': 'daily_grant',
                     'grant_at': f'{day} 00:00:00',
                     'created_at': f'{day} 00:05:00'}]

        async def fake_prepare(account, access, **kwargs):
            return {'claim_token': 'claim-1', 'points': 300}

        async def fake_claim(*args, **kwargs):
            raise PlatformError('今天已领取', status=409,
                                code='daily_claim_already_claimed')

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills), \
                mock.patch.object(client, 'daily_claim_prepare',
                                  new=fake_prepare), \
                mock.patch.object(client, 'daily_claim', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertTrue(out['ok'], '今天已领不是失败')
        self.assertTrue(out['already'])
        self.assertEqual(out['reward'], 300)
        self.assertEqual(out['earned_credit'], 300)
        self.assertEqual(out['claim_status'], 'claimed')

    def test_checkin_keeps_legacy_flow_when_daily_claim_is_disabled(
            self) -> None:
        """`enabled=false` 只是没有显式领取入口，不能当成「今天没发」。"""
        self._seed()

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': False, 'popups': [], 'toast': None,
                    'daily_claim': {'enabled': False, 'status': '',
                                    'points': 0, 'business_date': ''}}

        async def fake_bills(access, **kwargs):
            return []

        async def fake_session(access, **kwargs):
            return {'trusted_device': {'device_bind_state': 'bound',
                                       'trusted': True}}

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills), \
                mock.patch.object(client, 'session_info',
                                  new=fake_session), \
                mock.patch('server.platforms.raccoon.adapter.asyncio.sleep',
                           new=mock.AsyncMock()):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertFalse(out['ok'])
        self.assertNotIn('领取', out['message'])
        self.assertIn('尚未发放', out['message'])
        self.assertEqual(out['claim_status'], '')

    def test_checkin_ignores_stale_daily_claim_business_date(self) -> None:
        """宽限窗口里上游可能还挂着**昨天**的 `claimable`，不能当今天待领取。"""
        self._seed(captchaParam='captcha-1')
        yesterday = (client.beijing_now().date()
                     - timedelta(days=1)).isoformat()

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': False, 'popups': [], 'toast': None,
                    'daily_claim': {'enabled': True, 'status': 'claimable',
                                    'points': 300, 'business_date': yesterday}}

        async def fake_bills(access, **kwargs):
            return []

        async def fake_claim(*args, **kwargs):
            raise AssertionError('昨天的领取状态不该触发今天的领取请求')

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills), \
                mock.patch.object(client, 'daily_claim', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertFalse(out['ok'])
        self.assertEqual(out['claim_status'], '')
        self.assertIn('尚未刷新', out['message'])
        # 昨天的状态不是今天要领：预存的验证码不该被用掉。
        self.assertEqual(store.read_account('rc_1').get('captchaParam'),
                         'captcha-1')

    def test_checkin_marks_business_failure_after_captcha_passed(self) -> None:
        """1000206 是验证码已过、业务侧失败：不能提示「重新验证」。"""
        self._seed(captchaParam='captcha-1')
        day = client.beijing_date()

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': False, 'popups': [], 'toast': None,
                    'daily_claim': {'enabled': True, 'status': 'claimable',
                                    'points': 300, 'business_date': day}}

        async def fake_bills(access, **kwargs):
            return []

        async def fake_prepare(account, access, **kwargs):
            return {'claim_token': 'claim-1', 'points': 300}

        async def fake_claim(*args, **kwargs):
            raise PlatformError('领取失败', status=400,
                                code='daily_claim_claim_failed')

        async def fake_session(access, **kwargs):
            return {'trusted_device': {'device_bind_state': 'bound',
                                       'trusted': True}}

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills), \
                mock.patch.object(client, 'daily_claim_prepare',
                                  new=fake_prepare), \
                mock.patch.object(client, 'daily_claim', new=fake_claim), \
                mock.patch.object(client, 'session_info', new=fake_session), \
                mock.patch('server.platforms.raccoon.adapter.asyncio.sleep',
                           new=mock.AsyncMock()):
            out = asyncio.run(self.adapter.checkin('rc_1'))
        self.assertFalse(out['ok'])
        self.assertEqual(out['earned_credit'], 0)
        self.assertEqual(out['claim_status'], 'failed')
        self.assertIn('业务侧失败', out['message'])
        self.assertNotIn('重新验证', out['message'])

    def test_checkin_explicit_captcha_bypasses_today_cache(self) -> None:
        """用户刚过完滑块再点签到：必须真的打领取，不能被「今日已签」缓存吞掉。"""
        day = client.beijing_date()
        self._seed(checkin={'last_at': int(time.time()), 'last_result': 'ok',
                            'checked_day': day, 'reward': 300,
                            'continuous_days': 2, 'claim_status': 'claimed'})
        seen: dict = {}

        async def fake_grant(account, access, **kwargs):
            return {'ok': True, 'granted': False, 'popups': [], 'toast': None,
                    'daily_claim': {'enabled': True, 'status': 'claimable',
                                    'points': 300, 'business_date': day}}

        async def fake_bills(access, **kwargs):
            return []

        async def fake_prepare(account, access, **kwargs):
            return {'claim_token': 'claim-1', 'points': 300}

        async def fake_claim(account, access, claim_token, captcha, **kwargs):
            seen['captcha'] = captcha
            return {'ok': True, 'status': 'claimed', 'granted_points': 300,
                    'available_points': 1800}

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'claim_daily_grant',
                                  new=fake_grant), \
                mock.patch.object(client, 'bills', new=fake_bills), \
                mock.patch.object(client, 'daily_claim_prepare',
                                  new=fake_prepare), \
                mock.patch.object(client, 'daily_claim', new=fake_claim):
            out = asyncio.run(self.adapter.checkin('rc_1',
                                                   captcha_param='fresh'))
        self.assertEqual(seen.get('captcha'), 'fresh')
        self.assertTrue(out['ok'])
        self.assertFalse(out['already'])
        self.assertEqual(out['reward'], 300)
        self.assertEqual(out['claim_status'], 'claimed')

    def test_credits_reads_balance_and_caches(self) -> None:
        self._seed()
        calls: list[str] = []

        async def fake_balance(access, **kwargs):
            calls.append(access)
            return {'available_points': 1200, 'daily_points': 300,
                    'monthly_points': 900, 'reward_points': 0,
                    'topup_points': 0, 'raw': {}}

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'balance', new=fake_balance):
            first = asyncio.run(self.adapter.credits('rc_1'))
            second = asyncio.run(self.adapter.credits('rc_1'))
        self.assertEqual(first['credits'], 1200)
        self.assertEqual(first['unit'], 'points')
        self.assertEqual(second['credits'], 1200)
        self.assertEqual(len(calls), 1, '60 秒缓存内不该重复打上游')
        self.assertEqual(store.read_account('rc_1')['balance']['remaining'],
                         1200)

    def test_credits_builds_expiry_packs_from_income_bills(self) -> None:
        self._seed()
        now = time.time()
        day = 86400

        def stamp(seconds: float) -> str:
            return datetime.fromtimestamp(
                now + seconds, tz=_BEIJING).isoformat()

        async def fake_balance(access, **kwargs):
            return {'available_points': 898, 'daily_points': 898,
                    'monthly_points': 0, 'reward_points': 6000,
                    'topup_points': 0, 'raw': {}}

        calls: list[dict] = []

        async def fake_bills(access, **kwargs):
            calls.append(kwargs)
            return [
                # 每日发放：300 分 7 天有效。三笔共 900，已花 2 分。
                {'points': 300, 'biz_type': 'daily_grant',
                 'event_name': '每日积分发放', 'expire_at': stamp(1 * day)},
                {'points': 300, 'biz_type': 'daily_grant',
                 'event_name': '每日积分发放', 'expire_at': stamp(2 * day)},
                {'points': 300, 'biz_type': 'daily_grant',
                 'event_name': '每日积分发放', 'expire_at': stamp(3 * day)},
                # 奖励分不过期：没有 expire_at，不进到期明细。
                {'points': 3000, 'biz_type': 'reward_grant',
                 'event_name': '桌面端登录奖励'},
            ]

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'balance', new=fake_balance), \
                mock.patch.object(client, 'bills', new=fake_bills):
            out = asyncio.run(self.adapter.credits('rc_1'))

        self.assertEqual(out['credits'], 898)
        self.assertEqual([pack['amount'] for pack in out['expires']],
                         [298, 300, 300])
        self.assertEqual(out['next_expire_at'],
                         int(now + 1 * day))
        self.assertEqual(out['source'], 'points/v1/balance+bills')
        self.assertEqual(calls[0].get('kind'), 'income')

    def test_credits_reports_today_checkin_credits(self) -> None:
        """余额后标注「今日签到 N」：只认 `daily_grant`，不含登录奖励。"""
        self._seed()
        day = client.beijing_date()
        # 到期时间不能写死：`daily_grants` 会把 `expire_at` 已过的条目当过期
        # 丢掉，写死某天就会在第二天起把它当成「今天没签到」而失败（时间炸弹）。
        # 这里按「明天 23:59:59」现算，保证在当天任何时刻都还没过期。
        expire = client.beijing_date(time.time() + 86400) + 'T23:59:59+08:00'

        async def fake_balance(access, **kwargs):
            return {'available_points': 898, 'daily_points': 898,
                    'monthly_points': 0, 'reward_points': 6000,
                    'topup_points': 0, 'raw': {}}

        async def fake_bills(access, **kwargs):
            return [
                {'points': 300, 'biz_type': 'daily_grant',
                 'grant_at': f'{day} 00:00:00',
                 'expire_at': expire},
                {'points': 3000, 'biz_type': 'reward_grant',
                 'grant_at': f'{day} 09:00:00'},
            ]

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'balance', new=fake_balance), \
                mock.patch.object(client, 'bills', new=fake_bills):
            out = asyncio.run(self.adapter.credits('rc_1'))
        self.assertEqual(out['checkin_credits'], 300)
        self.assertTrue(out['checked_in'])
        self.assertTrue(out['checkin_included'])

    # ── 冷却 ──────────────────────────────────────────────
    def test_risk_control_cools_for_long_cooldown_and_drops_from_selection(
            self) -> None:
        self._seed()
        exc = client.classify(429, {'code': 200108, 'message': 'abnormal'})
        self.assertEqual(exc.status, 429)
        self.assertTrue(self.adapter._cool_down('rc_1', exc))
        remaining = store.read_account('rc_1')['coolingUntil'] - time.time()
        self.assertGreater(remaining, C.RISK_CONTROL_COOLDOWN - 10)
        # 风控号立刻从选号池里消失，不会下一个请求又撞上去。
        self.assertEqual(self.adapter._candidates(), [])

    def test_risk_control_does_not_retry_v1_on_same_account(self) -> None:
        """账号级风控换模型/换接口都没用，不能在同账号上再撞一次。"""
        bases: list[str] = []

        async def fake_chat(account, access, body, *, base, proxy, timeout):
            bases.append(base)
            raise client.classify(429, {
                'error': {'code': 200109, 'message': '非官方客户端访问'},
                'code': 'soft_rate'})

        with mock.patch.object(client, 'chat', new=fake_chat):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter._complete(
                    {}, 'tok', {'model': 'sn-glm-5-3'},
                    proxy=None, timeout=10))
        self.assertEqual(bases, [C.LLM_V2])

    def test_credits_exhausted_cools_for_ten_minutes(self) -> None:
        self._seed()
        exc = PlatformError('积分不足', status=402, code='insufficient_credits')
        self.assertTrue(self.adapter._cool_down('rc_1', exc))
        remaining = store.read_account('rc_1')['coolingUntil'] - time.time()
        self.assertGreater(remaining, CREDITS_COOLDOWN_SECONDS - 10)

    def test_model_rate_limit_cools_only_that_model(self) -> None:
        """模型限流是账号×模型窗口：只摘掉这个模型，不冻结整个账号。

        早先按账号级冷却写 `coolingUntil`，同账号的其它模型也被一起摘掉，
        表现就是「调一次某个模型，整池账号全部冷却」。
        """
        self._seed()
        exc = client.classify(429, {
            'error': {'code': 'user_model_rate_limited'}})
        self.assertTrue(self.adapter._cool_down('rc_1', exc, 'sn-glm-5-3'))
        raw = store.read_account('rc_1')
        remaining = store.model_cooling_until(
            raw, 'sn-glm-5-3') - time.time()
        self.assertGreater(remaining, C.MODEL_RATE_LIMIT_COOLDOWN - 10)
        self.assertIn('model_rate_limited',
                      raw['modelCooling']['sn-glm-5-3'].get('reason') or '')
        # 账号本身仍在线（没有账号级冷却），其他模型照常可用。
        self.assertFalse(raw.get('coolingUntil'))
        self.assertEqual(self.adapter._candidates(model='sn-glm-5-3'), [])
        self.assertEqual(len(self.adapter._candidates(model='sn-qwen4-max')), 1)
        # 对外按 rate_limited_models 暴露当前模型级限流清单。
        public = store.public_account(raw)
        self.assertFalse(public['cooling'])
        self.assertEqual([row['model'] for row in public['rate_limited_models']],
                         ['sn-glm-5-3'])

    def test_model_rate_limit_cooldown_honours_the_setting(self) -> None:
        self._seed()
        runtime_settings.save('raccoon', {'cooldown_model_rate': 90})
        exc = client.classify(429, {'error': {'code': 'user_model_rate_limited'}})
        self.assertTrue(self.adapter._cool_down('rc_1', exc, 'sn-glm-5-3'))
        remaining = store.model_cooling_until(
            store.read_account('rc_1'), 'sn-glm-5-3') - time.time()
        self.assertGreater(remaining, 80)
        self.assertLess(remaining, 100)

    def test_model_rate_limit_retry_after_header_wins(self) -> None:
        self._seed()
        exc = client.classify(429, {'error': {'code': 'user_model_rate_limited'}})
        client._apply_retry_after(
            exc, httpx.Response(429, headers={'retry-after': '120'}))
        self.assertTrue(self.adapter._cool_down('rc_1', exc, 'sn-glm-5-3'))
        remaining = store.model_cooling_until(
            store.read_account('rc_1'), 'sn-glm-5-3') - time.time()
        self.assertGreater(remaining, 110)
        self.assertLess(remaining, 130)

    def test_all_accounts_model_limited_reports_429_not_no_account(self) -> None:
        """账号都在该模型限流期时，返回 429 + Retry-After，而不是 503 没账号。"""
        self._seed()
        runtime_settings.save('raccoon', {'request_interval': 0})
        calls: list[str] = []

        async def fake_chat(account, access, body, *, base, proxy, timeout):
            model = str(body.get('model') or '')
            calls.append(model)
            if model == 'sn-glm-5-3':
                raise client.classify(429, {
                    'error': {'code': 'user_model_rate_limited'}})
            return {'id': 'cmpl-1', 'model': model,
                    'choices': [{'message': {'role': 'assistant',
                                              'content': 'ok'},
                                 'finish_reason': 'stop'}],
                    'usage': {}}

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            # 第一次：上游 429，只记录 (账号, 模型) 限流。
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.chat(
                    'sn-glm-5-3', {'messages': [{'role': 'user',
                                                 'content': 'hi'}]}))
            self.assertEqual(ctx.exception.status, 429)
            self.assertEqual(ctx.exception.code, 'model_rate_limited')
            self.assertEqual(calls, ['sn-glm-5-3'])
            # 第二次同模型：本地直接 429（带 Retry-After），不再打上游。
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.chat(
                    'sn-glm-5-3', {'messages': [{'role': 'user',
                                                 'content': 'hi'}]}))
            self.assertEqual(ctx.exception.status, 429)
            self.assertEqual(ctx.exception.code, 'model_rate_limited')
            self.assertGreaterEqual(ctx.exception.retry_after or 0, 1)
            self.assertEqual(calls, ['sn-glm-5-3'])
            # 同账号换一个模型：不受影响，照常成功。
            out = asyncio.run(self.adapter.chat(
                'sn-qwen4-max', {'messages': [{'role': 'user',
                                               'content': 'hi'}]}))
            self.assertEqual(out.payload['model'], 'sn-qwen4-max')
            self.assertEqual(calls, ['sn-glm-5-3', 'sn-qwen4-max'])

    def test_model_rate_limit_does_not_retry_v1_on_same_account(self) -> None:
        """模型限流命中的是同一频率窗口，同账号补打 v1 只会让窗口更深。"""
        bases: list[str] = []

        async def fake_chat(account, access, body, *, base, proxy, timeout):
            bases.append(base)
            raise client.classify(429, {
                'error': {'code': 'user_model_rate_limited'}})

        with mock.patch.object(client, 'chat', new=fake_chat):
            with self.assertRaises(PlatformError):
                asyncio.run(self.adapter._complete(
                    {}, 'tok', {'model': 'sn-glm-5-3'},
                    proxy=None, timeout=10))
        self.assertEqual(bases, [C.LLM_V2])

    def test_stream_model_rate_limit_does_not_fall_back_to_v1(self) -> None:
        calls: list[str] = []

        async def fake_open(*args, **kwargs):
            raise client.classify(429, {
                'error': {'code': 'user_model_rate_limited'}})

        async def fake_chat(*args, **kwargs):
            calls.append('v1')
            raise AssertionError('should not call v1')

        async def run() -> None:
            with mock.patch.object(self.adapter, '_token_for',
                                   new=self._fake_token), \
                    mock.patch.object(client, 'open_chat', new=fake_open), \
                    mock.patch.object(client, 'chat', new=fake_chat):
                await self.adapter._chat_once(
                    {'uid': 'rc_1'}, 'sn-glm-5-3',
                    {'messages': [], 'stream': True},
                    'raccoon/sn-glm-5-3', proxy=None,
                    runtime=runtime_settings.load('raccoon'))

        with self.assertRaises(PlatformError):
            asyncio.run(run())
        self.assertEqual(calls, [])

    def test_request_pacer_spaces_requests_on_the_same_account(self) -> None:
        """同一账号相邻请求至少相隔设定间隔；不同账号互不影响。"""

        async def run() -> list[float]:
            stamps: list[float] = []

            async def fake_chat_once(account, model, body, wrapper_model,
                                     **_kwargs):
                stamps.append(time.monotonic())
                return PlatformChat(payload={'choices': []}, model='m',
                                    account_hint=account.get('uid'))

            with mock.patch.object(self.adapter, '_chat_once',
                                   new=fake_chat_once), \
                    mock.patch.object(self.adapter, '_ensure_known_model',
                                      new=mock.AsyncMock()), \
                    mock.patch.object(self.adapter, '_candidates',
                                      new=lambda *a, **k: [
                                          {'uid': 'rc_1', 'token': 't'},
                                          {'uid': 'rc_1', 'token': 't'}]):
                runtime_settings.save('raccoon', {'request_interval': 120})
                for _ in range(2):
                    await self.adapter.chat('sn-glm-5-3', {'messages': []})
            return stamps

        stamps = asyncio.run(run())
        self.assertEqual(len(stamps), 2)
        self.assertGreaterEqual(stamps[1] - stamps[0], 0.1)

    def test_request_interval_zero_disables_pacing(self) -> None:
        """0 = 不间隔（旧行为），不能给每个请求都强加等待。"""
        self.assertEqual(runtime_settings.load('raccoon')['request_interval'],
                         500)
        runtime_settings.save('raccoon', {'request_interval': 0})
        self.assertEqual(runtime_settings.request_interval('raccoon'), 0)

    def test_auth_failure_does_not_cool_the_account(self) -> None:
        self._seed()
        exc = PlatformError('expired', status=401, code='auth_expired')
        self.assertFalse(self.adapter._cool_down('rc_1', exc))
        self.assertFalse(store.read_account('rc_1').get('coolingUntil'))

    def test_model_access_denied_switches_account_without_cooling(self) -> None:
        """200114（账号无模型服务权限）：换号，不冷却，也不摘出号池。

        账号本身是好的（余额 / 用户信息照常读），只是这个账号没开通模型服务。
        冻结它没用——过一会儿还是同样的 403；标 401 更糟，会把账号误摘出号池。
        """
        self._seed()
        self._seed(uid='rc_2')
        runtime_settings.save('raccoon', {'request_interval': 0})
        tried: list[str] = []

        async def fake_chat(account, access, body, *, base, proxy, timeout):
            tried.append(str(account.get('uid') or ''))
            if len(tried) == 1:
                raise client.classify(403, {
                    'error': {'code': 200114,
                              'message': '当前请求无权访问模型服务'}})
            return {'id': 'cmpl-1', 'model': body.get('model'),
                    'choices': [{'message': {'role': 'assistant',
                                              'content': 'ok'},
                                 'finish_reason': 'stop'}],
                    'usage': {}}

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            out = asyncio.run(self.adapter.chat(
                'sn-glm-5-3', {'messages': [{'role': 'user', 'content': 'hi'}]}))
        self.assertEqual(len(tried), 2, '第一个账号 403 后应换下一个账号')
        self.assertEqual(out.payload['choices'][0]['message']['content'], 'ok')
        # 没有冷却、账号也没被标失效。
        for uid in ('rc_1', 'rc_2'):
            raw = store.read_account(uid)
            self.assertFalse(raw.get('coolingUntil'))
            self.assertFalse(raw.get('disabled'))

    def test_model_access_denied_on_all_accounts_surfaces_reason(self) -> None:
        """所有账号都没权限时，把上游那句原样抛出去（而不是 503 没账号）。"""
        self._seed()
        runtime_settings.save('raccoon', {'request_interval': 0})

        async def fake_chat(account, access, body, *, base, proxy, timeout):
            raise client.classify(403, {
                'error': {'code': 200114,
                          'message': '当前请求无权访问模型服务'}})

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'chat', new=fake_chat):
            with self.assertRaises(PlatformError) as ctx:
                asyncio.run(self.adapter.chat(
                    'sn-glm-5-3', {'messages': [{'role': 'user',
                                                 'content': 'hi'}]}))
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.code, 'model_access_denied')
        self.assertIn('当前请求无权访问模型服务', ctx.exception.message)

    def test_catalog_403_200114_is_not_reported_as_unknown_model(self) -> None:
        """目录拉不下来是因为账号没权限，不能说成「小浣熊没有这个模型」。"""
        self._seed()

        async def fake_fetch(token, **kwargs):
            raise client.classify(403, {
                'error': {'code': 200114,
                          'message': '当前请求无权访问模型服务'}})

        with mock.patch.object(self.adapter, '_token_for',
                               new=self._fake_token), \
                mock.patch.object(client, 'fetch_catalog', new=fake_fetch):
            asyncio.run(self.adapter._live_models(timeout=5))
            with self.assertRaises(PlatformError) as ctx:
                self.adapter._assert_known_model('sn-brand-new-model')
        self.assertEqual(ctx.exception.code, 'model_access_denied')
        self.assertEqual(ctx.exception.status, 403)


class RaccoonDesktopImportTest(unittest.TestCase):
    """本机客户端 auth.json / 设备身份的 1.3.6 读取口径（只读、不联网）。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patch = mock.patch.object(config, 'DATA_DIR', self.root)
        patch.start()
        self.addCleanup(patch.stop)

    def _write(self, path: Path, payload: dict) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False),
                        encoding='utf-8')
        return path

    @staticmethod
    def _clean_env(**overrides) -> dict:
        env = {'RACCOON_DESKTOP_CONFIG_DIR': '', 'BOX_AGENT_CONFIG_DIR': '',
               'BOX_AGENT_HOME': '', 'RACCOON_ENTERPRISE_ID': '',
               'RACCOON_OFFICE_ENTERPRISE_ID': '', 'APPDATA': ''}
        env.update(overrides)
        return env

    def test_read_accounts_reads_the_five_box_agent_fields(self) -> None:
        from server.platforms.raccoon import desktop  # noqa: PLC0415

        config_dir = self.root / 'box-agent' / 'config'
        access = _jwt(user_id='u-desk')
        self._write(config_dir / 'auth.json', {
            'access_token': f'  {access}  ',
            'refresh_token': '  refresh-1  ',
            'office_identity': ' enterprise ',
            'office_org_name': ' 测试组织 ',
            'office_org_role': ' admin ',
            'org_code': ' acme ',
            'nickname': ' 小明 ',
            'extra': '客户端其它字段',
        })
        home = self.root / 'home'
        home.mkdir()
        with mock.patch.dict(os.environ, self._clean_env(
                BOX_AGENT_CONFIG_DIR=str(config_dir))), \
                mock.patch.object(Path, 'home', return_value=home):
            accounts = desktop.read_accounts()
        self.assertEqual(len(accounts), 1)
        account = accounts[0]
        self.assertEqual(account['access_token'], access)
        self.assertEqual(account['refresh_token'], 'refresh-1')
        self.assertEqual(account['office_identity'], 'enterprise')
        self.assertEqual(account['office_org_name'], '测试组织')
        self.assertEqual(account['office_org_role'], 'admin')
        self.assertEqual(account['orgCode'], 'acme')
        self.assertEqual(account['nickname'], '小明')
        self.assertEqual(account['source'], 'desktop')
        self.assertEqual(account['deviceId'], '')

    def test_read_accounts_drops_refresh_for_iam_access(self) -> None:
        from server.platforms.raccoon import desktop  # noqa: PLC0415

        iam = _jwt(iss=C.IAM_ISSUER, sub='iam-user', user_id='u-iam')
        config_dir = self.root / 'box-agent' / 'config'
        self._write(config_dir / 'auth.json', {
            'access_token': iam,
            'refresh_token': _jwt(user_id='u-iam', jti='r')})
        home = self.root / 'home'
        home.mkdir()
        with mock.patch.dict(os.environ, self._clean_env(
                BOX_AGENT_CONFIG_DIR=str(config_dir))), \
                mock.patch.object(Path, 'home', return_value=home):
            accounts = desktop.read_accounts()
        self.assertEqual(accounts[0]['access_token'], iam)
        self.assertEqual(accounts[0]['refresh_token'], '')

    def test_device_identity_requires_schema_version_one(self) -> None:
        from server.platforms.raccoon import desktop  # noqa: PLC0415

        roaming = self.root / 'roaming'
        identity = roaming / 'office-raccoon' / 'desktop-device-identity.json'
        home = self.root / 'home'
        home.mkdir()
        with mock.patch.dict(os.environ, self._clean_env(
                APPDATA=str(roaming))), \
                mock.patch.object(Path, 'home', return_value=home):
            self._write(identity, {'schemaVersion': 1,
                                   'clientDeviceId': ' dev-1 '})
            self.assertEqual(desktop.read_device_id(), 'dev-1')
            self._write(identity, {'schemaVersion': 2,
                                   'clientDeviceId': 'dev-2'})
            self.assertEqual(desktop.read_device_id(), '')
            self._write(identity, {'schemaVersion': True,
                                   'clientDeviceId': 'dev-3'})
            self.assertEqual(desktop.read_device_id(), '')
            # 旧版没有 schemaVersion 也接受（安装版 1.2.x）。
            self._write(identity, {'clientDeviceId': 'dev-4'})
            self.assertEqual(desktop.read_device_id(), 'dev-4')

    def test_device_identity_reads_enterprise_appdata_profile(self) -> None:
        from server.platforms.raccoon import desktop  # noqa: PLC0415

        roaming = self.root / 'roaming'
        self._write(roaming / 'raccoon-enterprise-acme'
                    / 'desktop-device-identity.json',
                    {'schemaVersion': 1, 'clientDeviceId': 'ent-dev'})
        home = self.root / 'home'
        home.mkdir()
        with mock.patch.dict(os.environ, self._clean_env(
                APPDATA=str(roaming))), \
                mock.patch.object(Path, 'home', return_value=home):
            self.assertEqual(desktop.read_device_id(), 'ent-dev')

    def test_enterprise_box_agent_home_is_scanned(self) -> None:
        from server.platforms.raccoon import desktop  # noqa: PLC0415

        home = self.root / 'home'
        access = _jwt(user_id='u-ent')
        self._write(home / '.box-agent-acme' / 'config' / 'auth.json',
                    {'access_token': access})
        with mock.patch.dict(os.environ, self._clean_env()), \
                mock.patch.object(Path, 'home', return_value=home):
            roots = desktop.client_roots()
            self.assertIn(home / '.box-agent-acme' / 'config', roots)
            accounts = desktop.read_accounts()
        self.assertEqual([a['access_token'] for a in accounts], [access])

    def test_box_agent_home_requires_a_dedicated_absolute_dir(self) -> None:
        from server.platforms.raccoon import desktop  # noqa: PLC0415

        with mock.patch.dict(os.environ, self._clean_env(
                BOX_AGENT_HOME='relative/home')):
            self.assertEqual(desktop.client_roots(), [])
        real_home = Path.home()
        for raw in (str(real_home), str(real_home.parent), real_home.anchor):
            with self.subTest(raw=raw), mock.patch.dict(os.environ,
                                                        self._clean_env(
                                                            BOX_AGENT_HOME=raw)):
                self.assertEqual(desktop.client_roots(), [])
        agent_home = self.root / 'agent-home'
        with mock.patch.dict(os.environ, self._clean_env(
                BOX_AGENT_HOME=str(agent_home))):
            self.assertEqual(desktop.client_roots(), [agent_home / 'config'])


class RaccoonOpenAISchemaTest(unittest.TestCase):
    """合成出口的 choice 显式带 `logprobs: null`，对齐 OpenAI schema（COD-223）。

    严格按 schema 反序列化的客户端缺少该字段会直接报错，即使上游不回 logprobs。
    """

    def test_synthesized_stream_chunks_carry_null_logprobs(self) -> None:
        payload = {'id': 'chatcmpl-1', 'created': 1, 'model': 'sn-glm-5-3',
                   'choices': [{'index': 0, 'finish_reason': 'stop',
                                'message': {'role': 'assistant',
                                            'content': 'hi'}}]}

        async def collect() -> list[dict]:
            return [chunk async for chunk in
                    client.synthesize_stream(payload, 'raccoon/sn-glm-5-3')]

        for frame in asyncio.run(collect()):
            self.assertEqual(frame['choices'][0]['logprobs'], None)
            self.assertIn('logprobs', frame['choices'][0])

    def test_aggregated_completion_carries_null_logprobs(self) -> None:
        out = client.sse_to_completion(
            [{'id': 'c1', 'choices': [{'delta': {'content': 'x'},
                                       'finish_reason': 'stop'}]}],
            'raccoon/sn-glm-5-3')
        self.assertEqual(out['choices'][0]['logprobs'], None)
        self.assertIn('logprobs', out['choices'][0])


if __name__ == '__main__':
    unittest.main()
