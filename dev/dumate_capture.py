"""DuMate 出网流量抓包 / 对比工具。

两个来源、同一份 NDJSON 形状，便于逐字段对照「官方桌面客户端」与
「token-farm 转发」到底差在哪：

  1. **实时抓包**（mitmproxy addon）——抓官方 DuMate 客户端打网关 / 控制台的
     请求头与请求体；
  2. **日志转换**（`--from-log`）——官方客户端的 `Main.log` 里已经打印了
     `dumate gateway request: ...` 与 `[OPENCODE PROXY] url=..., headers: ...`，
     不开代理也能拿到一部分对照样本。

用法
----

实时抓包（需要先装 mitmproxy，用 uv 免安装全局依赖）::

    # 1) 起代理（默认 8080 端口，输出到 dev/dumate-capture/）
    uv run --with mitmproxy mitmdump -s dev/dumate_capture.py --set dumate_out=dev/dumate-capture

    # 2) 让 DuMate 走这个代理：
    #    · 系统代理里填 127.0.0.1:8080；或
    #    · 启动前设 HTTPS_PROXY=http://127.0.0.1:8080
    #    Electron 客户端若校验证书，需把 mitmproxy CA（~/.mitmproxy/mitmproxy-ca-cert.cer）
    #    导入系统「受信任的根证书颁发机构」，或给客户端加 --ignore-certificate-errors。

    # 3) 正常用 DuMate 聊一句，抓到的文件在 dev/dumate-capture/requests.ndjson

把官方日志转成同形状::

    uv run python dev/dumate_capture.py --from-log \
        "%APPDATA%/qianfan-desktop-app/log/desktop-main/Main.log" \
        --out dev/dumate-capture/official.ndjson

对比两侧::

    uv run python dev/dumate_capture.py --diff \
        dev/dumate-capture/official.ndjson dev/dumate-capture/requests.ndjson

同时抓 token-farm 侧时，设置 `WB_DUMATE_DUMP_DIR=<目录>`（见
`server/platforms/dumate/client.py`），它会按 `request-*.json` / `response-*.json`
落盘请求头（凭据已脱敏）、请求体与响应。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

# 只关心这几条域：模型网关 + 控制台 + 登录。
HOST_ALLOW = (
    'dumate-svc.baidu.com',
    'www.dumate.cn',
    'dumate.cn',
    'dumate.baidu.com',
    'console.bce.baidu.com',
    'passport.baidu.com',
    'login.bce.baidu.com',
)
SECRET_HEADERS = frozenset({
    'authorization', 'cookie', 'set-cookie', 'csrftoken',
    'x-dumate-inapp-key', 'x-appbuilder-authorization', 'acs-token',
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
    return any(host == h or host.endswith('.' + h) for h in HOST_ALLOW)


# ── 实时抓包：mitmproxy addon ───────────────────────────────
class DumateAddon:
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
_PROXY_RE = re.compile(
    r'\[OPENCODE PROXY\] url=(?P<url>[^,]+), headers: map\[(?P<headers>[^\]]*)\]')
_GATEWAY_RE = re.compile(
    r'dumate gateway request: (?P<method>[A-Z]+) (?P<url>\S+)')
_ACCESS_RE = re.compile(
    r'request in: method=(?P<method>[A-Z]+) path=(?P<path>\S+) '
    r'.*?header=map\[(?P<headers>.*?)\] body=')
_HEADER_PAIR_RE = re.compile(r'([A-Za-z0-9-]+):\[([^\]]*)\]')


def _parse_map_headers(text: str) -> dict[str, str]:
    return {k: v for k, v in _HEADER_PAIR_RE.findall(text)}


def convert_log(path: Path) -> list[dict]:
    """官方 Main.log → NDJSON 记录（只保留能认出 URL 的行）。"""
    rows: list[dict] = []
    try:
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError as exc:
        print(f'读不到日志：{exc}', file=sys.stderr)
        return rows
    for line in lines:
        match = _GATEWAY_RE.search(line)
        if match:
            rows.append({
                'source': 'official-log',
                'ts': line[:19],
                'method': match.group('method'),
                'url': match.group('url'),
                'host': re.sub(r'^https?://([^/]+).*', r'\1',
                               match.group('url')),
                'path': re.sub(r'^https?://[^/]+', '', match.group('url')),
                'headers': {},
                'body': '',
            })
            continue
        match = _PROXY_RE.search(line)
        if match:
            url = match.group('url').strip()
            rows.append({
                'source': 'official-log',
                'ts': line[:19],
                'method': '',
                'url': url,
                'host': re.sub(r'^https?://([^/]+).*', r'\1', url),
                'path': re.sub(r'^https?://[^/]+', '', url).split('?', 1)[0],
                'headers': _parse_map_headers(match.group('headers')),
                'body': '',
            })
            continue
        match = _ACCESS_RE.search(line)
        if match:
            path_text = match.group('path')
            rows.append({
                'source': 'official-log',
                'ts': line[:19],
                'method': match.group('method'),
                'url': path_text,
                'host': 'localhost',
                'path': path_text.split('?', 1)[0],
                'headers': _parse_map_headers(match.group('headers')),
                'body': '',
            })
    return rows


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


def _chat_rows(rows: list[dict]) -> list[dict]:
    return [r for r in rows
            if '/chat/completions' in str(r.get('path') or r.get('url') or '')
            and (r.get('headers') or {})]


def diff(a_path: Path, b_path: Path) -> int:
    """逐头对比两份 NDJSON 里**对话请求**的头集合。"""
    left = _chat_rows(_read_ndjson(a_path))
    right = _chat_rows(_read_ndjson(b_path))
    if not left or not right:
        print(f'对话请求样本不足：{a_path}={len(left)} '
              f'{b_path}={len(right)}', file=sys.stderr)
        return 2
    a = {k.lower() for k in (left[-1].get('headers') or {})}
    b = {k.lower() for k in (right[-1].get('headers') or {})}
    print(f'A = {a_path}（{len(left)} 条对话请求）')
    print(f'B = {b_path}（{len(right)} 条对话请求）')
    print('\n只在 A（官方）里出现：')
    for name in sorted(a - b):
        print(f'  + {name}')
    print('\n只在 B（token-farm）里出现：')
    for name in sorted(b - a):
        print(f'  - {name}')
    print('\n两边都有：')
    for name in sorted(a & b):
        print(f'  = {name}')
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='DuMate 出网抓包 / 日志转换 / 请求头对比')
    parser.add_argument('--from-log', metavar='MAIN_LOG',
                        help='把官方 Main.log 转成 NDJSON')
    parser.add_argument('--out', metavar='FILE',
                        help='--from-log 的输出文件（默认 stdout）')
    parser.add_argument('--diff', nargs=2, metavar=('A', 'B'),
                        help='对比两份 NDJSON 的对话请求头')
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
addons = [DumateAddon(Path(os.environ.get('DUMATE_CAPTURE_OUT')
                           or 'dev/dumate-capture') / 'requests.ndjson')]


if __name__ == '__main__':
    raise SystemExit(main())
