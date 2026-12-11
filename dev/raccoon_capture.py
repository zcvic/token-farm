"""小浣熊（Raccoon / xiaohuanxiong.com）出网抓包 / 请求头对比工具。

用途：定位 200108 / 200109 账号级风控时，逐字段对照「官方桌面客户端」
与「token-farm 转发」的**对话请求头**到底差在哪。两个来源、同一份 NDJSON
形状：

  1. **实时抓包**（mitmproxy addon）——抓官方客户端（渲染器 + 本地
     `box-agent-acp.exe` 运行时）打 xiaohuanxiong.com 的请求头；
  2. **日志转换**（`--from-log`）——官方 `~/.office-raccoon/logs/raccoon.log`
     里会打印 ACP `host_client_info` 与 `clientInfo`，不开代理也能拿到
     运行时声明的客户端元信息。

用法
----

实时抓包（需要先装 mitmproxy，用 uv 免安装全局依赖）::

    # 1) 起代理（默认 8080 端口，输出到 dev/raccoon-capture/）
    uv run --with mitmproxy mitmdump -s dev/raccoon_capture.py --set raccoon_out=dev/raccoon-capture

    # 2) 让官方客户端走这个代理：
    #    · 系统代理里填 127.0.0.1:8080；或
    #    · 启动前设 HTTPS_PROXY/http_proxy=http://127.0.0.1:8080
    #    Electron 客户端若校验证书，需把 mitmproxy CA 导入系统「受信任的
    #    根证书颁发机构」，或给客户端加 --ignore-certificate-errors。

    # 3) 正常用官方客户端聊一句，抓到的文件在 dev/raccoon-capture/requests.ndjson

    # 让 box-agent 的 Python 运行时也走代理（默认只走 Electron）：
    #   设 HTTPS_PROXY / HTTP_PROXY 后重启客户端（box-agent 子进程继承环境变量）。

把官方日志转成同形状::

    uv run python dev/raccoon_capture.py --from-log \
        "%USERPROFILE%/.office-raccoon/logs/raccoon.log" \
        --out dev/raccoon-capture/official.ndjson

对比两侧::

    uv run python dev/raccoon_capture.py --diff \
        dev/raccoon-capture/official.ndjson dev/raccoon-capture/farm.ndjson

抓 token-farm 侧时，设置 `WB_RACCOON_DUMP_DIR=<目录>`（见
`server/platforms/raccoon/client.py`），它会按 `headers-*.json` 落盘脱敏后的
请求头、按 `request-*.json` 落盘请求体。`--diff` 也能直接读这些目录（见
`load_farm_dir`）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

# 只关心小浣熊主域（含子域）；模型网关、渲染器接口都在这里。
HOST_ALLOW = ('xiaohuanxiong.com',)
SECRET_HEADERS = frozenset({
    'authorization', 'cookie', 'set-cookie',
})
MAX_BODY = 512 * 1024


def _redact(headers: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in headers.items():
        text = str(value)
        out[key] = (f'<redacted len={len(text)}>'
                    if key.lower() in SECRET_HEADERS else text)
    return out


def _interesting(host: str) -> bool:
    host = host.lower().rstrip('.')
    return any(host == h or host.endswith('.' + h) for h in HOST_ALLOW)


# ── 实时抓包：mitmproxy addon ──────────────────────────────
class RaccoonAddon:
    """mitmproxy addon：把命中域名的请求写成 NDJSON 一行一条。"""

    def __init__(self, out: Path) -> None:
        self.out = out
        self.out.parent.mkdir(parents=True, exist_ok=True)
        self._fh = None

    def _file(self):
        if self._fh is None:
            self._fh = open(self.out, 'a', encoding='utf-8', newline='\n')
        return self._fh

    def request(self, flow) -> None:  # noqa: ANN001 —— mitmproxy 类型
        host = flow.request.pretty_host
        if not _interesting(host):
            return
        body = flow.request.get_text(strict=False) or ''
        record = {
            'source': 'official',
            'ts': time.strftime('%Y-%m-%dT%H:%M:%S'),
            'method': flow.request.method,
            'url': flow.request.pretty_url,
            'host': host,
            'path': flow.request.path.split('?', 1)[0],
            'headers': _redact(dict(flow.request.headers)),
            'body': body[:MAX_BODY],
        }
        self._file().write(json.dumps(record, ensure_ascii=False) + '\n')
        self._file().flush()

    def done(self) -> None:
        if self._fh is not None:
            self._fh.close()


# ── 日志转换 ────────────────────────────────────────────────
# raccoon.log 里 ACP initialize 会打印：
#   host_client_info: { name: '@raccoon/office-desktop',
#     platform: 'desktop-windows-x64', version: 'v1.2.6',
#     os_version: '10.0.19045', channel: 'official' }
# 这是 `buildBoxAgentClientInfo()` 的输入，正是 headers_for_url 的来源。
_HOST_CLIENT_RE = re.compile(
    r'host_client_info:\s*\{(?P<body>[^}]*)\}', re.S)
_CLIENT_INFO_RE = re.compile(
    r'clientInfo:\s*\{\s*name:\s*\'(?P<name>[^\']+)\'\s*,'
    r'\s*version:\s*\'(?P<version>[^\']+)\'')
_KV_RE = re.compile(r'(\w+):\s*\'([^\']*)\'')


def convert_log(path: Path) -> list[dict]:
    """官方 raccoon.log → NDJSON 记录（只保留能认出客户端元信息的行）。

    `host_client_info` 在日志里是**多行**块（每行一个字段），必须全文匹配，
    不能按行 split 后再找。
    """
    rows: list[dict] = []
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except OSError as exc:
        print(f'读不到日志：{exc}', file=sys.stderr)
        return rows
    for match in _HOST_CLIENT_RE.finditer(text):
        info = dict(_KV_RE.findall(match.group('body')))
        if not info:
            continue
        rows.append({
            'source': 'official-log',
            'ts': _ts_before(text, match.start()),
            'method': '',
            'url': '',
            'host': 'xiaohuanxiong.com',
            'path': '/api/web/llm/v2/chat/completions',
            # 映射成真实请求头形状，便于和抓包 / farm dump 直接 diff。
            'headers': {
                'x-client-name': info.get('name', ''),
                'x-client-platform': info.get('platform', ''),
                'x-client-version': info.get('version', ''),
                'x-client-os-version': info.get('os_version', ''),
                'x-client-channel': info.get('channel', ''),
            },
            'body': '',
        })
    for line in text.splitlines():
        match = _CLIENT_INFO_RE.search(line)
        if match:
            # ACP 层的 clientInfo（Agent 自己），不是 host 客户端；也记下来
            # 供人工核对，但由于不直接变成对话头，标 source 区分。
            rows.append({
                'source': 'official-log-agent',
                'ts': line[:19],
                'method': '',
                'url': '',
                'host': 'acp',
                'path': '/initialize',
                'headers': {
                    'x-client-name': match.group('name'),
                    'x-client-version': match.group('version'),
                },
                'body': '',
            })
    return rows


def _ts_before(text: str, position: int) -> str:
    """取匹配位置之前最近一行的时间戳前缀（日志行首 `YYYY-MM-DD ...`）。"""
    head = text[:position]
    matches = re.findall(r'(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})', head)
    return matches[-1] if matches else ''


# ── 对比 ────────────────────────────────────────────────────
def _read_ndjson(path: Path) -> list[dict]:
    rows: list[dict] = []
    try:
        text = path.read_text(encoding='utf-8', errors='replace')
    except OSError as exc:
        print(f'读不到 {path}：{exc}', file=sys.stderr)
        return rows
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def load_farm_dir(directory: Path) -> list[dict]:
    """把 `WB_RACCOON_DUMP_DIR` 落盘的 `headers-*.json` 读成 NDJSON 形状。"""
    rows: list[dict] = []
    if not directory.is_dir():
        return rows
    for path in sorted(directory.glob('headers-*.json')):
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        rows.append({
            'source': 'farm',
            'ts': path.stem,
            'method': str(payload.get('method') or ''),
            'url': str(payload.get('url') or ''),
            'host': 'xiaohuanxiong.com',
            'path': re.sub(r'^https?://[^/]+', '',
                           str(payload.get('url') or '')).split('?', 1)[0],
            'headers': payload.get('headers') or {},
            'body': '',
        })
    return rows


def _chat_rows(rows: list[dict]) -> list[dict]:
    return [r for r in rows
            if '/chat/completions' in str(r.get('path') or r.get('url') or '')
            and (r.get('headers') or {})]


def _header_set(row: dict) -> set[str]:
    return {str(k).lower() for k in (row.get('headers') or {})}


def diff(a_path: Path, b_path: Path) -> int:
    """逐头对比两份 NDJSON 里**对话请求**的头集合与关键值。"""
    def rows_of(path: Path) -> list[dict]:
        if path.is_dir():
            return load_farm_dir(path)
        return _chat_rows(_read_ndjson(path))

    left = rows_of(a_path)
    right = rows_of(b_path)
    if not left or not right:
        print(f'对话请求样本不足：{a_path}={len(left)} '
              f'{b_path}={len(right)}', file=sys.stderr)
        return 2
    a = _header_set(left[-1])
    b = _header_set(right[-1])
    print(f'A = {a_path}（{len(left)} 条样本）')
    print(f'B = {b_path}（{len(right)} 条样本）')
    print('\n只在 A（通常官方）里出现：')
    for name in sorted(a - b):
        print(f'  + {name}')
    print('\n只在 B（通常 token-farm）里出现：')
    for name in sorted(b - a):
        print(f'  - {name}')
    print('\n两边都有：')
    for name in sorted(a & b):
        print(f'  = {name}')

    # 关键客户端指纹头：名字一样但值不一样同样会被判「非官方客户端」。
    print('\n关键头取值对比（末条样本）：')
    interesting = (
        'x-client-name', 'x-client-platform', 'x-client-version',
        'x-client-os-version', 'x-client-channel', 'x-client-device-id',
        'user-agent', 'x-raccoon-language', 'accept', 'accept-language',
    )
    ah = {k.lower(): v for k, v in (left[-1].get('headers') or {}).items()}
    bh = {k.lower(): v for k, v in (right[-1].get('headers') or {}).items()}
    for name in interesting:
        av, bv = ah.get(name), bh.get(name)
        if av is None and bv is None:
            continue
        mark = '=' if av == bv else '!'
        print(f'  {mark} {name}: A={av!r} B={bv!r}')
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='小浣熊出网抓包 / 日志转换 / 对话请求头对比')
    parser.add_argument('--from-log', metavar='RACCOON_LOG',
                        help='把官方 raccoon.log 转成 NDJSON')
    parser.add_argument('--out', metavar='FILE',
                        help='--from-log 的输出文件（默认 stdout）')
    parser.add_argument('--diff', nargs=2, metavar=('A', 'B'),
                        help='对比两份 NDJSON（或 WB_RACCOON_DUMP_DIR 目录）')
    args = parser.parse_args(argv)

    if args.diff:
        return diff(Path(args.diff[0]), Path(args.diff[1]))

    if args.from_log:
        rows = convert_log(Path(args.from_log))
        text = '\n'.join(json.dumps(r, ensure_ascii=False) for r in rows)
        if args.out:
            Path(args.out).parent.mkdir(parents=True, exist_ok=True)
            Path(args.out).write_text(text + '\n', encoding='utf-8')
            print(f'写入 {len(rows)} 条 → {args.out}')
        else:
            print(text)
        return 0

    parser.print_help()
    return 0


# mitmproxy 通过模块级 `addons` 装载；只有被 `-s` 直接加载时才构造。
addons = [RaccoonAddon(Path(os.environ.get('RACCOON_CAPTURE_OUT')
                            or 'dev/raccoon-capture') / 'requests.ndjson')]


if __name__ == '__main__':
    raise SystemExit(main())
