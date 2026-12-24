"""果办 OfficeAce（OfficeClaw / AgentArts · MaaS）出网抓包 / 对比工具。

用途：用官方桌面端（`D:\\Users\\1222\\AppData\\Local\\Programs\\OfficeAce`）真实
跑通一次模型调用，抓下**请求头 / 请求体 / 响应**，再和 token-farm 的
`server/platforms/officeace` 转发逐字段对照——定位「路径 / 鉴权 / 计费头 /
请求体形状」到底差在哪。

两个来源、同一份 NDJSON 形状：

  1. **实时抓包**（mitmproxy addon）——抓官方客户端（Electron 渲染器、Node
     API、Python sidecar）打华为云 AgentArts / MaaS 的请求与响应；
  2. **token-farm 落盘**（`WB_OFFICEACE_DUMP_DIR=<目录>`，见
     `server/platforms/officeace/client.py`）——`request-*.json` /
     `response-*.json`，`--diff` 可以直接读这个目录。

用法
----

实时抓包（需要 mitmproxy，用 uv 免安装全局依赖）::

    # 1) 起代理（默认 8080 端口，输出到 dev/officeace-capture/）
    uv run --with mitmproxy mitmdump -s dev/officeace_capture.py \
        --set officeace_out=dev/officeace-capture

    # 2) 让官方客户端走这个代理 —— 推荐在 OfficeAce 设置里把代理改成
    #    「自定义 127.0.0.1:8080」（只影响该应用）。不要把 Windows 系统代理
    #    改成 8080：浏览器、IDE 等所有程序都会走抓包代理，未信任 mitmproxy CA
    #    时会表现为「网页打不开」。
    #
    #    如果确实用环境变量启动，先确认 OfficeAce 没有保存 mode=none 的代理
    #    配置（%APPDATA%\\proxy-config-nodejs\\Config\\config.json），否则
    #    API 会强制直连、忽略 HTTPS_PROXY：
    #      $env:HTTPS_PROXY = 'http://127.0.0.1:8080'
    #      $env:HTTP_PROXY  = 'http://127.0.0.1:8080'
    #      $env:NO_PROXY    = 'localhost,127.0.0.1,.local'
    #      $env:SSL_CERT_FILE = "$env:USERPROFILE\\.mitmproxy\\mitmproxy-ca-cert.pem"
    #      $env:NODE_EXTRA_CA_CERTS = "$env:USERPROFILE\\.mitmproxy\\mitmproxy-ca-cert.pem"
    #      & "...\\OfficeAce.exe"
    #
    #    Electron 主进程只认 %APPDATA%\\proxy-config-nodejs\\Config\\
    #    launcher-proxy-hint.conf（或系统代理）；sidecar 的模型调用读应用代理配置
    #    或 HTTPS_PROXY。

    # 3) 在客户端正常聊一句，抓到的文件在 dev/officeace-capture/requests.ndjson

摘要 / 对比::

    uv run python dev/officeace_capture.py --summary dev/officeace-capture/requests.ndjson
    uv run python dev/officeace_capture.py --diff \
        dev/officeace-capture/requests.ndjson dev/officeace-capture/farm

注意：抓包文件包含对话正文（凭据头已脱敏），用完删掉，不要提交进仓库。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

# 只关心果办 / 华为云 AgentArts / MaaS / 登录链路；本地 127.0.0.1 噪音不抓。
HOST_ALLOW = (
    'huaweicloud-agentarts.com',
    'modelarts-maas.com',
    'huaweiapaas.com',
    'myhuaweicloud.com',
    'huaweicloud.com',
)
SECRET_HEADERS = frozenset({
    'authorization', 'proxy-authorization', 'cookie', 'set-cookie',
    'x-security-token', 'x-auth-token', 'x-csrf-token', 'dpop',
})
MAX_BODY = 512 * 1024


def _redact(headers: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in headers.items():
        text = str(value)
        lower = key.lower()
        if lower in SECRET_HEADERS:
            # 保留 Basic/Bearer 前缀便于确认鉴权方式，凭据本体不落盘。
            prefix = text.split(' ', 1)[0] if ' ' in text else ''
            out[key] = (f'{prefix} <redacted len={len(text)}>'
                        if prefix else f'<redacted len={len(text)}>')
        else:
            out[key] = text
    return out


def _interesting(host: str) -> bool:
    host = host.lower().rstrip('.')
    return any(host == h or host.endswith('.' + h) for h in HOST_ALLOW)


def _is_chat_path(path: str) -> bool:
    return '/chat/completions' in path or path.endswith('/models')


# ── 实时抓包：mitmproxy addon ───────────────────────────────
class OfficeAceAddon:
    """mitmproxy addon：请求 / 响应各写一行 NDJSON，靠 `id` 关联。"""

    def __init__(self, out: Path) -> None:
        self.out = out
        self.out.parent.mkdir(parents=True, exist_ok=True)
        self._fh = None

    def _file(self):
        if self._fh is None:
            self._fh = open(self.out, 'a', encoding='utf-8', newline='\n')
        return self._fh

    def _write(self, record: dict) -> None:
        self._file().write(json.dumps(record, ensure_ascii=False) + '\n')
        self._file().flush()

    def request(self, flow) -> None:  # noqa: ANN001 —— mitmproxy 类型
        host = flow.request.pretty_host
        if not _interesting(host):
            return
        path = flow.request.path.split('?', 1)[0]
        body = flow.request.get_text(strict=False) or ''
        self._write({
            'kind': 'request',
            'source': 'official',
            'id': id(flow),
            'ts': time.strftime('%Y-%m-%dT%H:%M:%S'),
            'method': flow.request.method,
            'url': flow.request.pretty_url,
            'host': host,
            'path': path,
            'headers': _redact(dict(flow.request.headers)),
            'body': body[:MAX_BODY],
        })

    def response(self, flow) -> None:  # noqa: ANN001
        host = flow.request.pretty_host
        if not _interesting(host) or flow.response is None:
            return
        path = flow.request.path.split('?', 1)[0]
        body = flow.response.get_text(strict=False) or ''
        self._write({
            'kind': 'response',
            'source': 'official',
            'id': id(flow),
            'ts': time.strftime('%Y-%m-%dT%H:%M:%S'),
            'method': flow.request.method,
            'url': flow.request.pretty_url,
            'host': host,
            'path': path,
            'status': flow.response.status_code,
            'headers': _redact(dict(flow.response.headers)),
            'body': body[:MAX_BODY],
        })

    def done(self) -> None:
        if self._fh is not None:
            self._fh.close()


# ── NDJSON / dump 目录读取 ──────────────────────────────────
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
    """把 `WB_OFFICEACE_DUMP_DIR` 落盘的 request/response 读成 NDJSON 形状。"""
    rows: list[dict] = []
    if not directory.is_dir():
        return rows
    requests: dict[str, dict] = {}
    for path in sorted(directory.glob('request-*.json')):
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        row_id = path.stem[len('request-'):]
        rows.append({
            'kind': 'request',
            'source': 'farm',
            'id': row_id,
            'ts': str(payload.get('ts') or path.stem),
            'method': str(payload.get('method') or ''),
            'url': str(payload.get('url') or ''),
            'host': re.sub(r'^https?://([^/]+).*', r'\1',
                           str(payload.get('url') or '')),
            'path': re.sub(r'^https?://[^/]+', '',
                           str(payload.get('url') or '')).split('?', 1)[0],
            'headers': payload.get('headers') or {},
            'body': payload.get('body'),
        })
        requests[row_id] = rows[-1]
    for path in sorted(directory.glob('response-*.json')):
        try:
            payload = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        row_id = path.stem[len('response-'):]
        rows.append({
            'kind': 'response',
            'source': 'farm',
            'id': row_id,
            'ts': str(payload.get('ts') or path.stem),
            'path': str((requests.get(row_id) or {}).get('path') or ''),
            'status': payload.get('status'),
            'headers': payload.get('headers') or {},
            'body': payload.get('body'),
        })
    return rows


def _rows_of(path: Path) -> list[dict]:
    if path.is_dir():
        return load_farm_dir(path)
    return _read_ndjson(path)


def _pair(rows: list[dict]) -> list[dict]:
    """把 request / response 按 id 合成一组，方便打印与对比。"""
    pairs: dict[str, dict] = {}
    for row in rows:
        key = str(row.get('id') or '')
        item = pairs.setdefault(key, {})
        kind = row.get('kind')
        if kind == 'response':
            item['response'] = row
        else:
            item.update(row)
    return list(pairs.values())


def _chat_rows(pairs: list[dict]) -> list[dict]:
    return [p for p in pairs
            if '/chat/completions' in str(p.get('path') or '')
            and (p.get('headers') or {})]


def _header_names(pair: dict) -> set[str]:
    return {str(k).lower() for k in (pair.get('headers') or {})}


def _header_values(pair: dict) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in (pair.get('headers') or {}).items()}


# ── 摘要 ────────────────────────────────────────────────────
def _body_keys(body: object) -> str:
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return ''
    if not isinstance(body, dict):
        return ''
    return ','.join(sorted(str(k) for k in body))


def summary(path: Path) -> int:
    pairs = _pair(_rows_of(path))
    if not pairs:
        print(f'没有抓到请求：{path}', file=sys.stderr)
        return 2
    for pair in pairs:
        resp = pair.get('response') or {}
        path_text = str(pair.get('path') or '')
        if not (pair.get('headers') or resp):
            continue
        status = resp.get('status')
        print(f"{pair.get('method', ''):4} {status if status is not None else '---':>4} "
              f"{pair.get('url') or path_text}")
        if _is_chat_path(path_text):
            print(f"     headers: {', '.join(sorted(_header_names(pair)))}")
            keys = _body_keys(pair.get('body'))
            if keys:
                print(f'     request body keys: {keys}')
            resp_keys = _body_keys(resp.get('body'))
            if resp_keys:
                print(f'     response body keys: {resp_keys}')
    return 0


# ── 对比 ────────────────────────────────────────────────────
def diff(a_path: Path, b_path: Path) -> int:
    """逐头对比两份样本里**对话请求**的头集合与关键值。"""
    left = _chat_rows(_pair(_rows_of(a_path)))
    right = _chat_rows(_pair(_rows_of(b_path)))
    if not left or not right:
        print(f'对话请求样本不足：{a_path}={len(left)} '
              f'{b_path}={len(right)}', file=sys.stderr)
        return 2
    a_pair, b_pair = left[-1], right[-1]
    a = _header_names(a_pair)
    b = _header_names(b_pair)
    print(f'A = {a_path}（{len(left)} 条对话请求）')
    print(f'B = {b_path}（{len(right)} 条对话请求）')
    print(f"A url: {a_pair.get('url')}")
    print(f"B url: {b_pair.get('url')}")
    print('\n只在 A（通常官方）里出现：')
    for name in sorted(a - b):
        print(f'  + {name}')
    print('\n只在 B（通常 token-farm）里出现：')
    for name in sorted(b - a):
        print(f'  - {name}')
    print('\n两边都有：')
    for name in sorted(a & b):
        print(f'  = {name}')

    print('\n关键头取值对比（末条样本）：')
    interesting = (
        'user-agent', 'accept', 'content-type', 'authorization',
        'x-officeace-client', 'x-officeace-message-meta', 'x-span-id',
    )
    ah = _header_values(a_pair)
    bh = _header_values(b_pair)
    for name in interesting:
        av, bv = ah.get(name), bh.get(name)
        if av is None and bv is None:
            continue
        mark = '=' if av == bv else '!'
        print(f'  {mark} {name}: A={av!r} B={bv!r}')

    print('\n请求体对比（末条样本）：')
    abody, bbody = a_pair.get('body'), b_pair.get('body')
    if isinstance(abody, str):
        try:
            abody = json.loads(abody)
        except ValueError:
            pass
    if isinstance(bbody, str):
        try:
            bbody = json.loads(bbody)
        except ValueError:
            pass
    if isinstance(abody, dict) and isinstance(bbody, dict):
        for key in sorted(set(abody) | set(bbody)):
            if key == 'messages':
                print(f"  {'=' if len(abody.get(key) or []) == len(bbody.get(key) or []) else '!'} "
                      f"messages: A={len(abody.get(key) or [])} "
                      f"B={len(bbody.get(key) or [])}")
                continue
            av, bv = abody.get(key), bbody.get(key)
            mark = '=' if av == bv else '!'
            print(f'  {mark} {key}: A={av!r} B={bv!r}')
    else:
        print(f'  A={abody!r} B={bbody!r}')
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description='OfficeAce 出网抓包 / 摘要 / 对话请求对比')
    parser.add_argument('--summary', metavar='NDJSON_OR_DIR',
                        help='打印抓到的请求摘要（状态码 / 头名 / 体字段）')
    parser.add_argument('--diff', nargs=2, metavar=('A', 'B'),
                        help='对比两份 NDJSON 或 WB_OFFICEACE_DUMP_DIR 目录')
    args = parser.parse_args(argv)

    if args.diff:
        return diff(Path(args.diff[0]), Path(args.diff[1]))
    if args.summary:
        return summary(Path(args.summary))
    parser.print_help()
    return 0


# mitmproxy 通过模块级 `addons` 装载；只有被 `-s` 直接加载时才构造。
addons = [OfficeAceAddon(Path(os.environ.get('OFFICEACE_CAPTURE_OUT')
                              or 'dev/officeace-capture') / 'requests.ndjson')]


if __name__ == '__main__':
    raise SystemExit(main())
