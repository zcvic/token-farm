r"""工具参数 schema 的 Python 侧出站清洗。

上游把 ``tools[].function.parameters`` 当强类型 schema 校验：只要其中一条
``pattern`` 引用了 NUL 码位、用了 RE2 不认的语法、带超大重复次数或深到编不过，
上游会把**整个 tools 数组**判成 11133/11129 —— 整请求失败，且换任何账号都是
同一个拒绝（请求级错误，不是账号故障）。Go 侧同口径实现在
``upstream/internal/upstream/schema_normalize.go``。

这里只做「让请求通过」的纠偏，不改变正常 pattern 的语义：

* ``\\_`` → ``_``（JS 正则里非法的转义，Go RE2 也按 ``_`` 处理）；
* JS 的 ``\\uXXXX`` / ``\\u{XXXX}`` → RE2 的 ``\\x{...}``；
* 引用了 NUL 码位、超大重复次数（> 1000）、过深嵌套、RE2 不支持语法或
  结构上编不过的 ``pattern`` **直接删掉**（``patternProperties`` 的键也是正则，
  编不过就删该项）——丢一条本地入参正则只是放宽约束，留着会让整颗工具被上游作废；
* 非字符串的 ``pattern``（null / 数字 / 对象）同样删掉：上游按字符串反序列化。

容器/数据键的口径与 Go 侧一致：``properties`` / ``$defs`` / ``definitions``
等容器下的键是属性名/定义名（用户数据），不能当 schema 关键字改写；
``default`` / ``const`` / ``enum`` / ``example(s)`` 下的对象是取值本身，不递归。

原地修改传入的 body，返回同一个对象。
"""
from __future__ import annotations

import re
import warnings
from typing import Any

__all__ = ['sanitize_tools']

# 键是用户数据 / 取值数据，不能当 schema 关键字递归。
_DATA_KEYS = frozenset({'default', 'const', 'enum', 'example', 'examples'})
# 键是属性名 / 定义名，里面才是子 schema。
_SCHEMA_MAP_KEYS = frozenset({
    'properties', 'patternProperties', '$defs', 'definitions',
    'dependentSchemas',
})
# 值是属性名数组（数据），不是子 schema。
_NAME_LIST_KEYS = frozenset({'dependentRequired'})
# dependencies（draft-7）值可能是属性名数组或子 schema。
_DEPENDENCIES_KEY = 'dependencies'

_JS_UNICODE = re.compile(r'\\u\{([0-9a-fA-F]{1,6})\}|\\u([0-9a-fA-F]{4})')
_CODEPOINT = re.compile(r'\\x\{([0-9a-fA-F]+)\}')
_NUL_REF = re.compile(r'\\x\{0+\}|\\x00|\\0{2,}|\\0(?![0-7])')
_REPEAT = re.compile(r'(?<!\\)\{(\d{1,9})(?:,(\d{0,9}))?\}')
_QUOTED = re.compile(r'\\Q(.*?)\\E', re.S)
_QUOTED_OPEN = re.compile(r'\\Q.*', re.S)
# 只遮括号闭合的 \p{...}；空名 \p{} 交给 re 报错丢弃（Go 也拒）。脚本名本身
# 不核对：Go 的脚本表随版本增删，错名极少见，Go 侧网关同样不校验。
_PROPERTY = re.compile(r'\\[pP]\{[^}]+\}')
# 内联标志组：`(?i)` / `(?im-sU)` / `(?U-i:a)`。RE2 只认 i/m/s/U 四个标志，
# `(?x)` / `(?a)` / `(?u)` 这些 Python 接受、RE2 直接拒；校验时只认前四个。
_FLAG_GROUP = re.compile(r'\(\?([A-Za-z]*)(?:-([A-Za-z]*))?([:)])')
_RE2_FLAGS = frozenset('imsU')
# 命名的捕获组（`(?P<name>` / `(?<name>`）；Go 允许重复名与纯数字名，Python 不允许。
_NAMED_GROUP = re.compile(r'\(\?(?:P)?<([^>=!][^>]*)>')
# Go RE2 明确不支持的语法（2026-12 用 go1.22 regexp.Compile 逐条核对）。
_RE2_REJECT = (
    re.compile(r'\(\?[=!]'),          # lookahead
    re.compile(r'\(\?<[=!]'),         # lookbehind
    re.compile(r'\(\?>'),             # atomic group
    re.compile(r'\(\?\('),            # conditional
    re.compile(r'\(\?\|'),            # branch reset
    re.compile(r'\(\?#'),             # comment group
    re.compile(r'\(\?(?:P>|&|R)'),    # subroutine
    re.compile(r'\(\?P='),            # named backreference
    re.compile(r'\(\*'),              # backtracking verb
    re.compile(r'(?<!\\)(?:[*+?]|\{\d+(?:,\d*)?\})\+'),  # possessive quantifier
    re.compile(r'\\[KRXCGgk]'),       # unsupported escapes
    re.compile(r'\\[89]'),            # invalid single-digit escape
    re.compile(r'\\[1-7](?![0-7])'),  # backreference（\12 / \123 是合法八进制）
    re.compile(r'\\N\{'),             # Unicode name
    re.compile(r'\\[Uu]'),            # unsupported \u / \U（合法形态已翻译）
    re.compile(r'\\Z'),               # Go 用 \z，不认 \Z
)
_MAX_REPEAT = 1000
_MAX_DEPTH = 200
_MAX_SCHEMA_DEPTH = 64


def _translate_js_unicode(pattern: str) -> str | None:
    r"""把 JS 的 ``\uXXXX`` / ``\u{XXXX}`` 译成 RE2 的 ``\x{...}``。

    码位超出 Unicode 范围时返回 None（由调用方整条丢弃）。
    """
    bad = False

    def repl(match: re.Match[str]) -> str:
        nonlocal bad
        digits = match.group(1) or match.group(2) or ''
        try:
            code = int(digits, 16)
        except ValueError:
            bad = True
            return match.group(0)
        if code > 0x10FFFF:
            bad = True
            return match.group(0)
        return '\\x{' + digits + '}'

    out = _JS_UNICODE.sub(repl, pattern)
    return None if bad else out


def _strip_flags(view: str) -> str:
    """把内联标志组抹成「无标志」，只用于交给 Python ``re`` 做结构校验。

    RE2 与 Python 认的标志集合不同（``U`` 只有 RE2 认，``x/a/u/L`` 只有 Python
    认），全局负标志（``(?-i)``）Python 也不接受；标志本身不影响语法结构，抹掉
    不影响「编不编得过」的判断。出站的 pattern 仍是原文。
    """

    def repl(match: re.Match[str]) -> str:
        return '' if match.group(3) == ')' else '(?:'

    return _FLAG_GROUP.sub(repl, view)


def _bad_flags(pattern: str) -> bool:
    """内联标志里出现了 RE2 不认的字母（``(?x)`` / ``(?a)`` / ``(?u)`` 等）。"""
    for match in _FLAG_GROUP.finditer(pattern):
        letters = set(match.group(1) or '') | set(match.group(2) or '')
        if letters - _RE2_FLAGS:
            return True
    return False


def _mask_quoted(pattern: str) -> str:
    """把 ``\\Q...\\E``（含未闭合到结尾的 ``\\Q``）里的字面段遮成普通字符。

    RE2 的 ``\\Q`` 段内一切字符都按字面量处理，``\\K`` / ``(?=`` 之类不该当成语法
    去查；未闭合的 ``\\Q`` 在 RE2 里同样合法（引到结尾）。
    """
    return _QUOTED_OPEN.sub('a', _QUOTED.sub('a', pattern))


def _rename_groups(view: str) -> str:
    """把命名组统一改名为 ``g1``/``g2``…，只用于 Python ``re`` 结构校验。

    Go 允许重复的命名组和纯数字组名，Python 两者都拒；逐个改名避免把合法 RE2
    误判成编不过。出站 pattern 仍是原文。
    """
    counter = 0

    def repl(match: re.Match[str]) -> str:
        nonlocal counter
        counter += 1
        return f'(?P<g{counter}>'

    return _NAMED_GROUP.sub(repl, view)


def _validation_view(pattern: str) -> str:
    r"""构造一个可交给 Python ``re`` 做结构校验的视图。

    只用于判断「结构是否编得过」：``\x{...}`` / ``\p{...}`` / ``\Q...\E``
    换成普通字符，``\z`` 换成 Python 的 ``\Z``，命名组统一改名，内联标志组抹掉。
    """
    view = _mask_quoted(pattern)
    view = _CODEPOINT.sub('a', view)
    view = _PROPERTY.sub('a', view)
    view = view.replace('\\z', '\\Z')
    view = _rename_groups(view)
    view = _strip_flags(view)
    # Go 把 \12 / \123 当八进制；Python 会把 \12 当反向引用。校验视图里换成普通
    # 字符，形态本身已由 reject 规则确认不是 \1 / \8 / \9 这类非法单数字转义。
    view = re.sub(r'\\[1-7][0-7]{1,2}', 'a', view)
    return view


def _too_deep(pattern: str, limit: int = _MAX_DEPTH) -> bool:
    """粗略统计括号嵌套深度；超过上限按「编不过」处理。"""
    depth = 0
    bracket = 0
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == '\\':
            index += 2
            continue
        if char == '[':
            bracket += 1
        elif char == ']':
            if bracket:
                bracket -= 1
        elif char == '(' and bracket == 0:
            depth += 1
            if depth > limit:
                return True
        elif char == ')' and bracket == 0 and depth:
            depth -= 1
        index += 1
    return False


def _compiles_like_re2(pattern: str) -> bool:
    """用 Python ``re`` 校验结构；RE2 兼容语法已在 reject/掩码里处理。"""
    try:
        with warnings.catch_warnings():
            # ``[[:alpha:]]`` 这类 POSIX 类是合法 RE2，Python 只会告警。
            warnings.simplefilter('ignore', FutureWarning)
            re.compile(_validation_view(pattern))
    except (re.error, RecursionError, OverflowError, ValueError):
        return False
    return True


def clean_pattern(raw: str) -> str | None:
    """返回可出站的 pattern；无法安全修复时返回 None（调用方删键）。"""
    if '\x00' in raw:
        return None
    translated = _translate_js_unicode(raw.replace('\\_', '_'))
    if translated is None:
        return None
    pattern = translated
    if _NUL_REF.search(pattern):
        return None
    for match in _CODEPOINT.finditer(pattern):
        try:
            if int(match.group(1), 16) > 0x10FFFF:
                return None
        except ValueError:
            return None
    view = _validation_view(pattern)
    for match in _REPEAT.finditer(view):
        low = int(match.group(1))
        high = int(match.group(2)) if match.group(2) else low
        if max(low, high) > _MAX_REPEAT:
            return None
    if _too_deep(view):
        return None
    # 反查不支持语法时不能拿 view：view 已把 \z 译成 \Z（合法），会把合法 \z
    # 当成非法 \Z 丢掉；只把 \Q...\E 的字面段遮掉，避免其中的 \K 等误伤。
    reject_view = _mask_quoted(pattern)
    if _bad_flags(reject_view):
        return None
    if any(rx.search(reject_view) for rx in _RE2_REJECT):
        return None
    if not _compiles_like_re2(pattern):
        return None
    return pattern


def _clean_schema(node: Any, depth: int) -> None:
    if depth > _MAX_SCHEMA_DEPTH:
        return
    if isinstance(node, dict):
        if 'pattern' in node:
            value = node['pattern']
            # 上游按字符串反序列化 `pattern`：非字符串（null / 数字 / 对象）同样
            # 整包 11129，直接删键（Go 侧 coerceSchemaKeywords 同口径）。
            if not isinstance(value, str):
                node.pop('pattern', None)
            else:
                fixed = clean_pattern(value)
                if fixed is None:
                    node.pop('pattern', None)
                elif fixed != value:
                    node['pattern'] = fixed

        pattern_props = node.get('patternProperties')
        if isinstance(pattern_props, dict):
            for key in list(pattern_props):
                if not isinstance(key, str):
                    continue
                # `patternProperties` 的键本身也是正则，上游同样会编译；编不过就
                # 丢这一项（等同于放弃这条「按名匹配」的子 schema），保住整包工具。
                fixed_key = clean_pattern(key)
                if fixed_key is None:
                    pattern_props.pop(key, None)
                elif fixed_key != key and fixed_key not in pattern_props:
                    pattern_props[fixed_key] = pattern_props.pop(key)

        for key, value in list(node.items()):
            if key == 'pattern' or key in _DATA_KEYS:
                continue
            if key in _SCHEMA_MAP_KEYS:
                if isinstance(value, dict):
                    for child in value.values():
                        _clean_schema(child, depth + 1)
                continue
            if key in _NAME_LIST_KEYS:
                continue
            if key == _DEPENDENCIES_KEY:
                if isinstance(value, dict):
                    for child in value.values():
                        if isinstance(child, dict):
                            _clean_schema(child, depth + 1)
                continue
            _clean_schema(value, depth + 1)
    elif isinstance(node, list):
        for child in node:
            _clean_schema(child, depth + 1)


def _clean_tool(tool: Any) -> None:
    if not isinstance(tool, dict):
        return
    parameters = tool.get('parameters')
    if isinstance(parameters, dict):
        _clean_schema(parameters, 0)
    # Anthropic 形态的工具定义（部分入口会在平台层之前转换成这种形状）。
    input_schema = tool.get('input_schema')
    if isinstance(input_schema, dict):
        _clean_schema(input_schema, 0)
    function = tool.get('function')
    if isinstance(function, dict):
        params = function.get('parameters')
        if isinstance(params, dict):
            _clean_schema(params, 0)


def sanitize_tools(body: Any) -> Any:
    """清洗 ``tools`` / ``functions`` 里的 pattern；其余字段原样保留。"""
    if not isinstance(body, dict):
        return body
    for key in ('tools', 'functions'):
        items = body.get(key)
        if isinstance(items, list):
            for item in items:
                _clean_tool(item)
    return body
