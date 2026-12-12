"""工具 schema 出站清洗（platforms/toolschema.py）的回归。

上游会把一条坏 ``pattern`` 判成整包 tools 拒收（11133/11129），这里钉住：
正常 pattern 不动、可修复的按 Go 侧同口径修复、修不动的只删 pattern 不伤兄弟字段。
"""
from __future__ import annotations

import unittest

from server.platforms import toolschema
from server.platforms.codearts import client as codearts_client
from server.platforms.raccoon import client as raccoon_client


def _tool(pattern: object, *, name: str = 'f') -> dict:
    return {
        'type': 'function',
        'function': {
            'name': name,
            'parameters': {
                'type': 'object',
                'properties': {
                    'id': {'type': 'string', 'pattern': pattern},
                },
            },
        },
    }


def _pattern(tool: dict) -> object:
    return tool['function']['parameters']['properties']['id'].get('pattern')


class CleanPatternTest(unittest.TestCase):
    def test_strips_js_escape_and_translates_unicode(self) -> None:
        self.assertEqual(toolschema.clean_pattern(r'^agent\_run\_$'),
                         '^agent_run_$')
        self.assertEqual(toolschema.clean_pattern(r'^[^\uD800-\uDFFF]*$'),
                         r'^[^\x{D800}-\x{DFFF}]*$')
        self.assertEqual(toolschema.clean_pattern(r'a\u{1F600}b'),
                         r'a\x{1F600}b')

    def test_keeps_valid_re2_patterns(self) -> None:
        for pattern in (
            r'^[a-z]+$', r'a{1000}', r'\p{L}+', r'\Qa+b\E', r'\z',
            r'\12', r'\123', r'\x{10FFFF}', r'(?<name>x)',
            r'[[:alpha:]]+', r'(?U)x', r'a\++',
            # 只读标志 / 全局负标志 / 未闭合的 \Q 都是合法 RE2。
            r'(?im-sU)a', r'(?-i)a', r'(?U-i:a)', r'\Qabc', r'a{,5}',
            # Go 允许重复命名组与纯数字组名，Python 不允许；视图里改名后仍放行。
            r'(?P<a>x)(?P<a>y)', r'(?P<1>x)', r'(?<1>x)',
            # 不成「重复」的花括号是字面量（Go / Python 同口径）。
            r'a{', r'{', r'}', r'a{1,2,3}', r'[\]]',
        ):
            with self.subTest(pattern=pattern):
                self.assertEqual(toolschema.clean_pattern(pattern), pattern)

    def test_drops_nul_references(self) -> None:
        for pattern in (r'\x00', r'\x{0}', r'\u0000', r'\u{0000}',
                        r'\0', '\x00'):
            with self.subTest(pattern=pattern):
                self.assertIsNone(toolschema.clean_pattern(pattern))

    def test_drops_structurally_unusable_patterns(self) -> None:
        for pattern in (
            r'a{1001}', r'a{2,1001}',      # 超大重复次数（Go 上限 1000）
            r'a(',                          # 括号不配对
            r'(?=x)', r'(?!x)',             # lookahead
            r'(?<=x)', r'(?<!x)',           # lookbehind
            r'(?>x)', r'a*+', r'a?+',       # 原子组 / 占有量词
            r'(?(1)a|b)', r'(?|a)',         # 条件 / 分支重置
            r'(?#c)', r'(*FAIL)',           # 注释组 / 回溯动词
            r'\1', r'\8', r'\K', r'\R',     # 反向引用 / 不支持的转义
            r'\X', r'\C', r'\G', r'\Z',     # 不支持的转义
            r'\N{LATIN SMALL LETTER A}',    # Unicode 名
            r'\x{110000}',                  # 码位越界
            r'(?x)a', r'(?a)a', r'(?u)a', r'(?L)a',  # RE2 不认的标志
            r'{3}', r'a{2}{3}', r'a**',     # 缺前项 / 嵌套重复
            r'a{2,1}',                      # 下限大于上限
            r'[^]', r'[a-\d]', r'\E', '\\',  # 字符类 / 孤立转义
            r'\p{}',                        # 空 Unicode 类名
            r'a\uD800(',                    # 译后结构仍编不过
        ):
            with self.subTest(pattern=pattern):
                self.assertIsNone(toolschema.clean_pattern(pattern))

    def test_cleaning_is_idempotent(self) -> None:
        once = toolschema.clean_pattern(r'^agent\_run\_$')
        self.assertEqual(toolschema.clean_pattern(once), once)


class SanitizeToolsTest(unittest.TestCase):
    def test_drops_bad_pattern_but_keeps_siblings(self) -> None:
        tool = _tool(r'a{1001}')
        toolschema.sanitize_tools({'tools': [tool]})
        props = tool['function']['parameters']['properties']['id']
        self.assertNotIn('pattern', props)
        self.assertEqual(props['type'], 'string')

    def test_drops_non_string_pattern(self) -> None:
        # 上游按字符串反序列化 pattern：null / 数字也会整包 11129。
        for value in (None, 123, True, {'x': 1}, ['a']):
            with self.subTest(value=value):
                tool = _tool(value)
                toolschema.sanitize_tools({'tools': [tool]})
                props = tool['function']['parameters']['properties']['id']
                self.assertNotIn('pattern', props)
                self.assertEqual(props['type'], 'string')

    def test_openai_nested_and_legacy_forms(self) -> None:
        body = {
            'tools': [
                _tool(r'x\_y'),
                {
                    'type': 'function',
                    'function': {
                        'name': 'nested',
                        'parameters': {
                            'anyOf': [
                                {'properties': {'code': {'pattern': r'p\_q'}}},
                                {'type': 'string'},
                            ],
                            'items': {'properties': {
                                'id': {'pattern': r'a\u0000b'}}},
                        },
                    },
                },
                {
                    'name': 'bare',
                    'parameters': {'properties': {
                        'id': {'pattern': r'p\_q'}}},
                },
            ],
            'functions': [{
                'name': 'legacy',
                'parameters': {'properties': {
                    'id': {'pattern': r'l\_m'}}},
            }],
        }
        toolschema.sanitize_tools(body)
        self.assertEqual(_pattern(body['tools'][0]), 'x_y')
        nested = body['tools'][1]['function']['parameters']
        self.assertEqual(
            nested['anyOf'][0]['properties']['code']['pattern'], 'p_q')
        self.assertNotIn(
            'pattern', nested['items']['properties']['id'])
        self.assertEqual(
            body['tools'][2]['parameters']['properties']['id']['pattern'], 'p_q')
        self.assertEqual(
            body['functions'][0]['parameters']['properties']['id']['pattern'],
            'l_m')

    def test_does_not_rewrite_data_or_property_names(self) -> None:
        params = {
            'type': 'object',
            'properties': {
                # 属性名就叫 pattern，它的 schema 不能被当成关键字。
                'pattern': {'type': 'string'},
                'mode': {
                    'type': 'object',
                    'default': {'pattern': r'\x00', 'type': 'str'},
                },
            },
            'const': {'pattern': r'\x00'},
            'enum': [{'pattern': r'\x00'}],
            'examples': [{'pattern': r'\x00'}],
        }
        tool = {'type': 'function', 'function': {
            'name': 'f', 'parameters': params}}
        toolschema.sanitize_tools({'tools': [tool]})
        self.assertEqual(params['properties']['pattern'], {'type': 'string'})
        self.assertEqual(params['properties']['mode']['default'],
                         {'pattern': r'\x00', 'type': 'str'})
        self.assertEqual(params['const'], {'pattern': r'\x00'})
        self.assertEqual(params['enum'], [{'pattern': r'\x00'}])
        self.assertEqual(params['examples'], [{'pattern': r'\x00'}])

    def test_pattern_properties_keys_are_fixed_or_dropped(self) -> None:
        params = {
            'type': 'object',
            'patternProperties': {
                r'^a\_b$': {'type': 'string'},
                r'^n\x00$': {'type': 'number'},
                r'^(?=x)$': {'type': 'boolean'},
            },
        }
        toolschema.sanitize_tools({'tools': [{
            'type': 'function', 'function': {
                'name': 'f', 'parameters': params}}]})
        self.assertEqual(list(params['patternProperties']), ['^a_b$'])

    def test_no_tools_is_a_noop(self) -> None:
        body = {'model': 'm', 'messages': []}
        self.assertIs(toolschema.sanitize_tools(body), body)
        self.assertEqual(body, {'model': 'm', 'messages': []})


class AdapterIntegrationTest(unittest.TestCase):
    def test_codearts_build_chat_body_sanitizes_tools(self) -> None:
        tool = _tool(r'a{1001}')
        body = codearts_client.build_chat_body(
            [{'role': 'user', 'content': 'hi'}], 'GLM-5.2', 'a' * 32,
            options={'tools': [tool]})
        self.assertNotIn(
            'pattern', body['tools'][0]['function']['parameters']
            ['properties']['id'])

    def test_raccoon_chat_body_sanitizes_tools(self) -> None:
        tool = _tool(r'a{1001}')
        body = raccoon_client.chat_body({'model': 'sn-glm-5-3',
                                         'messages': [], 'tools': [tool]})
        self.assertNotIn(
            'pattern', body['tools'][0]['function']['parameters']
            ['properties']['id'])


if __name__ == '__main__':
    unittest.main()
