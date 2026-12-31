"""账单回执的认证判定（#440 / #623）。

外层 401 的账单可能只是限流/排队（业务码 429/6020），直接当成登录失效
会让健康账号被标「需重登」；反过来，缓存页、超时/跳转和重复字段的旧账单
也不能作为「余额恢复」或「登录失败」的证据。
"""
from __future__ import annotations

import unittest

import httpx

from server.services import tencent


class CreditEnvelopeHardeningTest(unittest.TestCase):
    def test_outer_401_with_rate_codes_is_not_an_auth_failure(self) -> None:
        for code in (429, 6020, '429', '6020'):
            with self.subTest(code=code):
                resp = httpx.Response(401, json={'code': code, 'msg': 'busy'})
                self.assertEqual(tencent._credit_envelope(resp), (int(code), None))

    def test_outer_401_with_nested_rate_code(self) -> None:
        resp = httpx.Response(401, json={'error': {'code': 429, 'message': 'busy'}})
        self.assertEqual(tencent._credit_envelope(resp), (429, None))

    def test_real_rejections_stay_auth_failures(self) -> None:
        cases = [
            {'code': 12153, 'msg': 'offline user session not found'},
            {'error': 'invalid_token'},
            {'code': 'auth_rejected'},
        ]
        for body in cases:
            with self.subTest(body=body):
                resp = httpx.Response(401, json=body)
                self.assertEqual(tencent._credit_envelope(resp)[0], 401)

    def test_www_authenticate_keeps_the_rejection(self) -> None:
        resp = httpx.Response(401, json={'code': 429}, headers={'WWW-Authenticate': 'Bearer'})
        self.assertEqual(tencent._credit_envelope(resp), (401, None))

    def test_redirects_cache_and_oversized_bodies_are_untrusted(self) -> None:
        self.assertEqual(tencent._credit_envelope(
            httpx.Response(302, headers={'Location': '/login'})), (302, None))
        self.assertEqual(tencent._credit_envelope(
            httpx.Response(200, json={'code': 0, 'data': {}}, headers={'Age': '60'})),
            (None, None))
        self.assertEqual(tencent._credit_envelope(
            httpx.Response(200, content=b'x' * ((1 << 20) + 1))), (None, None))

    def test_duplicate_keys_are_untrusted(self) -> None:
        resp = httpx.Response(401, content=b'{"code":429,"code":12153}')
        self.assertEqual(tencent._credit_envelope(resp), (None, None))

    def test_normal_success_and_business_error_pass_through(self) -> None:
        self.assertEqual(tencent._credit_envelope(
            httpx.Response(200, json={'code': 0, 'data': {'x': 1}})), (0, {'x': 1}))
        self.assertEqual(tencent._credit_envelope(
            httpx.Response(403, json={'code': 10001, 'msg': 'no'})), (10001, None))