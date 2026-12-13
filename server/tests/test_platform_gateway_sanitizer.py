"""上游错误体的公共清洗（`openai_gateway.mask_secrets` 等）。

错误正文会被原样拼进账号卡片 / 日志，可能带上请求自己的凭据或整段 HTML。
这里钉住三件事：HTML 去标签、凭据遮罩、长度封顶。参考 plugins#2342 / #2423。
"""
from __future__ import annotations

import unittest

import httpx

from server.platforms import openai_gateway as gw


class MaskSecretsTest(unittest.TestCase):
    def test_explicit_cookie_values_are_masked(self) -> None:
        cookie = 'sid=abcdefgh12345678; token=zyxw9876lkjh5432'
        out = gw.mask_secrets('cookie was sid=abcdefgh12345678', cookie)
        self.assertNotIn('abcdefgh12345678', out)
        self.assertIn('***', out)

    def test_short_values_are_left_alone(self) -> None:
        # 「sid=abc」这种太短，替换掉只会误伤正常文字。
        self.assertEqual(gw.mask_secrets('sid=abc', 'sid=abc'), 'sid=abc')

    def test_token_shapes_are_masked(self) -> None:
        jwt = 'eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2ln'
        out = gw.mask_secrets(f'token {jwt} rejected')
        self.assertNotIn(jwt, out)
        self.assertIn('***', out)

    def test_bearer_and_sk_are_masked(self) -> None:
        text = 'Bearer abcdefghijklmnop and sk-abcdefgh1234'
        out = gw.mask_secrets(text)
        self.assertNotIn('abcdefghijklmnop', out)
        self.assertNotIn('sk-abcdefgh1234', out)

    def test_token_assignment_is_masked(self) -> None:
        out = gw.mask_secrets('uaa-token=abcdefgh12345678')
        self.assertNotIn('abcdefgh12345678', out)


class BodySaidTest(unittest.TestCase):
    def test_empty_body_stays_empty(self) -> None:
        self.assertEqual(gw.body_said(''), '')
        self.assertEqual(gw.body_said(None), '')

    def test_html_is_stripped(self) -> None:
        said = gw.body_said(
            '<html><head><title>502 Bad Gateway</title>'
            '<style>body{}</style></head>'
            '<body><h1>502 Bad Gateway</h1><p>nginx</p></body></html>')
        self.assertIn('502 Bad Gateway', said)
        self.assertIn('nginx', said)
        self.assertNotIn('<', said)
        self.assertNotIn('body{}', said)

    def test_json_envelope_message_wins(self) -> None:
        said = gw.body_said('{"error":{"message":"rate limited, retry"}}')
        self.assertEqual(said, 'rate limited, retry')

    def test_whitespace_is_collapsed(self) -> None:
        self.assertEqual(gw.body_said('a\n\n   b\tc'), 'a b c')

    def test_length_is_capped(self) -> None:
        said = gw.body_said('x' * 500)
        self.assertLessEqual(len(said), 201)
        self.assertTrue(said.endswith('…'))

    def test_secrets_are_masked(self) -> None:
        said = gw.body_said('bad cookie sid=abcdefgh12345678',
                            secrets=('sid=abcdefgh12345678',))
        self.assertNotIn('abcdefgh12345678', said)


class FieldSaidTest(unittest.TestCase):
    def test_non_string_is_empty(self) -> None:
        self.assertEqual(gw.field_said(None), '')
        self.assertEqual(gw.field_said({'a': 1}), '')
        self.assertEqual(gw.field_said(42), '')

    def test_collapses_and_masks(self) -> None:
        out = gw.field_said('  bad\n token=abcdefgh12345678 ',
                            secrets=('abcdefgh12345678',))
        self.assertEqual(out, 'bad token=***')


class ResponseErrorTest(unittest.TestCase):
    def test_html_response_is_sanitized(self) -> None:
        response = httpx.Response(502, text='<html>nginx 502</html>')
        exc = gw.response_error(response, response.text, None)
        self.assertEqual(exc.status, 502)
        self.assertIn('nginx 502', exc.message)
        self.assertNotIn('<', exc.message)

    def test_echoed_secret_is_masked(self) -> None:
        secret = 'abcdefgh12345678'
        response = httpx.Response(500, json={'message': f'session {secret}'})
        exc = gw.response_error(response, response.text, response.json(),
                                secrets=(secret,))
        self.assertNotIn(secret, exc.message)
        self.assertIn('***', exc.message)

    def test_empty_body_falls_back_to_status(self) -> None:
        response = httpx.Response(500, text='')
        exc = gw.response_error(response, '', None)
        self.assertIn('500', exc.message)


if __name__ == '__main__':
    unittest.main()
