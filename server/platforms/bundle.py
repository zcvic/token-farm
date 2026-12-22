"""登录器上传的本机凭据文件（`[{name, data}]`）的公共解析。

登录器装在**用户自己的电脑**上，服务端读不到那些文件。manifest 的
`local_import` 给出路径，客户端只负责按路径读成 base64；名字含义、配对
（`auth.json` × `.cookie-key`）与解密都在服务端适配器里完成。

同一个文件名允许多份（CLI 与插件各存一份、一台机器上多个用户各有一份），
所以这里按名字分组、值是列表；究竟哪一份能解由平台自己挨个试。

集中在这一层是为了**只写一次**三条限制：文件数、单文件大小、总大小。
manifest 是服务端下发的，但上传方仍然是不受信输入——不能假设它只发我们
列出的那几个文件。
"""
from __future__ import annotations

import base64
import binascii

#: 一次导入允许的文件数。正常清单最多二十来个（DevEco 的 KEK、Trae 的双区、
#: Qoder 的多 profile），留足余量但不允许无限。
MAX_FILES = 48
#: 单个文件上限。凭据文件（`auth.json` / `storage.json` / 账号文件）都远小于
#: 这个；但豆包的 `Cookies` 是 Chromium 的 SQLite 库，可能到几百 KB，
#: 所以放到 4 MB，避免把正常账号误判成「文件过大」。
MAX_FILE = 4 * 1024 * 1024
#: 总大小上限（base64 前的字节数）。Cookie 库 + Local State 一起上传，
#: 留到 8 MB。
MAX_TOTAL = 8 * 1024 * 1024


def read(files: object, *, limit: int = MAX_FILES,
         max_file: int = MAX_FILE, max_total: int = MAX_TOTAL,
         ) -> dict[str, list[bytes]]:
    """把 `[{name, data}]` 还原成 `{文件名: [内容, …]}`。

    `name` 只取**最后一段**（客户端本来就只发文件名，这里再兜一次，避免
    上游把带路径的名字塞进来）。非对象条目、空名字、空内容一律跳过——它们
    不可能来自登录器，也不值得为一条噪音让整次导入失败。

    形状不对（不是非空列表、超过文件数 / 大小限制、base64 非法）抛
    `ValueError`，由路由翻译成 400。
    """
    if not isinstance(files, (list, tuple)) or not files:
        raise ValueError('缺少本机凭据文件')
    if len(files) > limit:
        raise ValueError('本机凭据文件过多')

    blobs: dict[str, list[bytes]] = {}
    total = 0
    for item in files:
        if not isinstance(item, dict):
            continue
        raw_name = str(item.get('name') or '').strip().replace('\\', '/')
        name = raw_name.rsplit('/', 1)[-1]
        if not name:
            continue
        text = str(item.get('data') or '').strip()
        if not text:
            continue
        try:
            data = base64.b64decode(text, validate=True)
        except (ValueError, TypeError, binascii.Error) as exc:
            raise ValueError(f'{name} 不是合法的 base64') from exc
        if len(data) > max_file:
            raise ValueError('本机凭据文件过大')
        total += len(data)
        if total > max_total:
            raise ValueError('本机凭据文件过大')
        blobs.setdefault(name, []).append(data)

    if not blobs:
        raise ValueError('缺少本机凭据文件')
    return blobs


__all__ = ['MAX_FILES', 'MAX_FILE', 'MAX_TOTAL', 'read']