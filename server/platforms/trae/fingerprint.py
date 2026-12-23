"""Trae 设备指纹：数据面设备头全部由 uid 单向派生。

为什么不用随机值：官方客户端在同一个账号上长期复用同一组设备头，跨账号绝不
共享。随机设备号会让账号的历史设备画像每次调用都断裂，是最容易被风控标记的
特征之一。这里所有派生都是纯函数——同一 uid 恒等，不同 uid 互异。

唯一例外是签到端点（api.trae.cn /ug/checkin_credits/*）：`X-Device-Id` 只是
该校验参数，上游按 uid 记账、换号不影响发放，且**复用**（含按 uid 派生的
稳定号）是 9074 的可疑诱因，因此每次生成新号（见 `checkin_device_id`）。

参考实现：`trae2api-hub/trae_fingerprint.py`（MIT）。这里只保留数据面真正
需要的 5 个字段（X-Device-*），不包含其看板的虚拟机检测逻辑。
"""
from __future__ import annotations

import functools
import hashlib
import os
import re
import secrets
import urllib.parse
import uuid

# Trae CN 自 2026-12-10 起校验聊天端点（llm_utils_chat）的 X-Device-Id：
# 必须为纯十进制且 0 < int <= 2^52-2，否则稳定返回 4011。
TRAE_DEVICE_ID_MAX = (1 << 52) - 2
#: 签到号与登录设备号的合法区间下限：16 位十进制（官方客户端同形）。
CHECKIN_DEVICE_ID_MIN = 10 ** 15


def machine_id(uid: str) -> str:
    """64 位十六进制的 machineId（与官方客户端同形）。"""
    seed = 'trae-machine:%s' % (str(uid or '').strip() or 'anonymous')
    return hashlib.sha256(seed.encode('utf-8')).hexdigest()


def device_id(uid: str) -> str:
    """数值型 X-Device-Id。

    官方客户端直接复用账号 userId（19 位数字串）。导入的第三方账号 uid 未必
    是纯数字，此时从 sha256 稳定取 19 位数字，**不要**退化成随机设备号。
    """
    raw = str(uid or '').strip()
    # 只认 ASCII 数字：`isdigit()` 对全角 / 阿拉伯-印度数字也返回 True，
    # 但那种 uid 塞进 HTTP 头会抛 UnicodeEncodeError。
    if raw.isascii() and raw.isdigit():
        return raw
    digest = int(hashlib.sha256(('trae-device:%s' % (raw or 'anonymous'))
                               .encode('utf-8')).hexdigest()[:16], 16)
    return str(10 ** 18 + digest % (9 * 10 ** 18))


def cn_chat_device(uid: str, device_id: str = '',
                   machine_id: str = '') -> tuple[str, str]:
    """Trae CN 数据面设备头形状：15 位十进制设备号 + 64 位小写十六进制机器号。

    新版 CN 客户端（issue #37）对聊天设备头有严格形状要求；旧账号里的
    19 位设备号 / 非 64 hex 机器号会被原样哈希成稳定合法值。同一账号
    恒等，不同输入互异。返回 `(device_id, machine_id)`。
    """
    uid_s = str(uid or '').strip()
    raw_dev = str(device_id or '').strip()
    if not re.fullmatch(r'\d{15}', raw_dev):
        digest = hashlib.sha256(
            ('trae-cn-device\0%s\0%s' % (raw_dev, uid_s)).encode('utf-8')
        ).hexdigest()
        raw_dev = str(100000000000000 + int(digest[:30], 16) % 900000000000000)
    raw_mid = str(machine_id or '').strip()
    if not re.fullmatch(r'[0-9a-fA-F]{64}', raw_mid):
        raw_mid = hashlib.sha256(
            ('trae-cn-machine\0%s\0%s' % (raw_mid, uid_s)).encode('utf-8')
        ).hexdigest()
    else:
        raw_mid = raw_mid.lower()
    return raw_dev, raw_mid


def _is_legal_device_id(raw: str) -> bool:
    """设备号合法性单一真源：纯 **ASCII** 十进制、int() 可解析且 <= 2^52-2。

    `str.isdigit()` 对全角 / 阿拉伯-印度数字（如 `'١٢٣'`）也返回 True，但
    HTTP 头只能放 ASCII——透传出去会抛 UnicodeEncodeError；超长数字串
    （≥ 4300 位）则会让 int() 抛 ValueError。聊天与签到共用这个口径，
    避免两处漂移。事实来源：raccoon/coding2api `ca753dff67`（COD-258）。
    """
    if not raw or not raw.isascii() or not raw.isdigit():
        return False
    try:
        value = int(raw)
    except ValueError:
        return False
    return 0 < value <= TRAE_DEVICE_ID_MAX


def normalize_device_id(raw: str, *, uid: str = '', token: str = '') -> str:
    """把 X-Device-Id 归一为合法十进制（Trae CN chat 端点的硬要求）。

    合法值（纯十进制、0 < int <= TRAE_DEVICE_ID_MAX）原样保留；旧凭证 /
    非数字 uid 派生的越界值按 uid → raw → token 前缀的稳定种子派生，保证
    同一账号设备号不变。全空返回空串（调用方不发送该头）。
    事实来源：raccoon/coding2api `cdd3543568`；ASCII 口径收紧见 `ca753dff67`。
    """
    value = str(raw or '').strip()
    if _is_legal_device_id(value):
        return value
    seed = (str(uid or '').strip() or value
            or str(token or '').strip()[:32])
    if not seed:
        return ''
    digest = hashlib.sha256(f'trae-device:{seed}'.encode('utf-8')).hexdigest()
    return str(int(digest[:13], 16) % TRAE_DEVICE_ID_MAX + 1)


def _random_device_id() -> str:
    """在 `[CHECKIN_DEVICE_ID_MIN, TRAE_DEVICE_ID_MAX]` 内生成十进制设备号。

    越界按构造不可达（`randbelow` 的上界正是区间长度），但保留显式兜底而不是
    `assert`：`python -O` / `PYTHONOPTIMIZE` 会把断言剥掉，生成逻辑真的出错时
    就会把越界号发给上游（`4011` / `9004` 且难归因）。
    """
    value = (secrets.randbelow(TRAE_DEVICE_ID_MAX - CHECKIN_DEVICE_ID_MIN + 1)
             + CHECKIN_DEVICE_ID_MIN)
    if not 0 < value <= TRAE_DEVICE_ID_MAX:
        raise RuntimeError(
            f'设备号生成越界（按构造不可达，生成逻辑出错）：{value}')
    return str(value)


def checkin_device_id() -> str:
    """签到端点（api.trae.cn /ug/checkin_credits/*）的 X-Device-Id。

    与数据面不同，签到号**不是**持久设备身份：它是签到 API 的隐藏必填项
    （不带会直接回 9004 参数错误），上游按 uid 记账、换号不影响发放，所以
    每次调用生成一个全新的 `[10^15, 2^52-2]` 十进制串。**不要**复用数据面
    的稳定号或登录凭证里的 deviceId（登录 URL 那个是 hex32，拿它调 claim
    会得 9074）——复用正是 9074 的可疑诱因，换成没用过的号当次即成功。
    上限与聊天侧统一（TRAE_DEVICE_ID_MAX）：签到端未见不校验上限的反证，
    宁可也让签到号落在安全区间。事实来源：raccoon/coding2api `e76fb4d08d1b`
    （COD-244）。
    """
    return _random_device_id()


@functools.lru_cache(maxsize=1)
def _hardware_brand() -> str:
    """Windows 厂商 + 机型（官方样例 'TX Gaming FX608JMR_FX608JMR'）。"""
    if os.name != 'nt':
        return 'Default string'
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r'HARDWARE\DESCRIPTION\System\BIOS') as key:
            maker = str(winreg.QueryValueEx(key, 'SystemManufacturer')[0] or '').strip()
            model = str(winreg.QueryValueEx(key, 'SystemProductName')[0] or '').strip()
        return ' '.join(x for x in (maker, model) if x).strip() or 'Default string'
    except Exception:  # noqa: BLE001 —— 读不到注册表只是少了点"像真机"的信息
        return 'Default string'


def _win_registry_value(path: str, name: str) -> str:
    """读取 Windows 注册表字符串值；读不到 / 非 Windows 返回空串。"""
    if os.name != 'nt':
        return ''
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
            return str(winreg.QueryValueEx(key, name)[0] or '').strip()
    except Exception:  # noqa: BLE001 —— 读不到只是少了点设备信息
        return ''


@functools.lru_cache(maxsize=1)
def device_model() -> str:
    """机型（登录页 `x_device_brand` / DeviceModel 用，来自系统 BIOS 型号）。"""
    value = _win_registry_value(r'HARDWARE\DESCRIPTION\System\BIOS',
                                'SystemProductName')
    return value or _hardware_brand()


@functools.lru_cache(maxsize=1)
def device_manufacturer() -> str:
    """厂商名（DeviceBrand 用，来自系统 BIOS 厂商）。"""
    value = _win_registry_value(r'HARDWARE\DESCRIPTION\System\BIOS',
                                'SystemManufacturer')
    return value or _hardware_brand()


@functools.lru_cache(maxsize=1)
def cpu_brand() -> str:
    """CPU 品牌串（DeviceCPU 用；去掉 `@ 2.40GHz` 频率后缀）。"""
    raw = _win_registry_value(
        r'HARDWARE\DESCRIPTION\System\CentralProcessor\0',
        'ProcessorNameString')
    if not raw:
        import platform
        raw = platform.processor() or 'Intel'
    raw = raw.strip()
    if '@' in raw:
        raw = raw.split('@', 1)[0].strip()
    return raw or 'Intel'


@functools.lru_cache(maxsize=1)
def os_name() -> str:
    """系统短名（登录页 `x_device_type` / OSInfo 用；与客户端一致：windows）。"""
    if os.name == 'nt':
        return 'windows'
    import platform
    value = (platform.system() or 'linux').strip().lower()
    return value or 'linux'


@functools.lru_cache(maxsize=1)
def os_version_number() -> str:
    """Windows 数字系统版本（如 `10.0.22631`，与客户端 osVersion 一致）。"""
    if os.name != 'nt':
        import platform
        return platform.release() or 'Linux'
    path = r'SOFTWARE\Microsoft\Windows NT\CurrentVersion'
    major = _win_registry_value(path, 'CurrentMajorVersionNumber') or '10'
    minor = _win_registry_value(path, 'CurrentMinorVersionNumber') or '0'
    build = _win_registry_value(path, 'CurrentBuild') or '0'
    ubr = _win_registry_value(path, 'UBR')
    version = f'{major}.{minor}.{build}'
    if ubr:
        version += f'.{ubr}'
    return version


@functools.lru_cache(maxsize=1)
def _os_version() -> str:
    """Windows 营销名（与 Node `os.version()` 一致，如 `Windows 10 Pro`）。

    客户端的 `osVersion` 直接取 `os.version()`：Windows 上它返回注册表
    `ProductName`（本身已带 Pro / Home 等版本名），**不要**再追加
    `EditionID`（`Windows 10 Pro Professional` 对不上客户端画像）。
    """
    if os.name != 'nt':
        return 'Linux'
    product = 'Windows'
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                            r'SOFTWARE\Microsoft\Windows NT\CurrentVersion') as key:
            product = str(winreg.QueryValueEx(key, 'ProductName')[0] or 'Windows').strip()
            try:
                build = int(str(winreg.QueryValueEx(key, 'CurrentBuild')[0]))
            except (OSError, ValueError):
                build = 0
        # Windows 11 的 ProductName 至今仍写着 "Windows 10"（微软的历史包袱），
        # build ≥ 22000 才是 11。不修正的话设备画像会与真实系统对不上。
        if build >= 22000 and product.startswith('Windows 10'):
            product = product.replace('Windows 10', 'Windows 11', 1)
    except Exception:  # noqa: BLE001
        pass
    return product or 'Windows'


def device_headers(uid: str) -> dict[str, str]:
    """IDE 数据面的设备头（品牌与系统名按官方形态 URL 编码）。"""
    return {
        'X-Device-Cpu': 'Intel',
        'X-Device-Id': device_id(uid),
        'X-Machine-Id': machine_id(uid),
        'X-Device-Brand': urllib.parse.quote(_hardware_brand(), safe=''),
        'X-Device-Type': 'windows',
        'X-Os-Version': urllib.parse.quote(_os_version(), safe=''),
    }


def request_id() -> str:
    """X-Request-Id：每次请求唯一，与账号设备指纹解耦。"""
    return str(uuid.uuid4())


def hardware_brand() -> str:
    """机器厂商 + 机型（登录页 `x_device_brand` 用）。"""
    return _hardware_brand()


def os_version() -> str:
    """系统营销名（登录页 `x_os_version` 用）。"""
    return _os_version()


def host_fingerprint() -> tuple[str, str]:
    """登录页的机器指纹 `(machine_id, device_id)`：同一台机器稳定。

    与 `machine_id(uid)` / `device_id(uid)` 的区别：那两个是**账号**维度，
    用于把多账号的设备画像隔开；登录时还不知道 uid，只能先用机器维度，
    形状与官方客户端一致（machine_id 64 位十六进制、device_id 16 位数字）。
    """
    import platform
    import socket

    seed = '%s|%s' % (socket.gethostname(), platform.node())
    machine = hashlib.sha256(('trae-machine:%s' % seed).encode('utf-8')).hexdigest()
    digest = int(hashlib.sha256(('trae-device:%s' % seed).encode('utf-8'))
                 .hexdigest()[:14], 16)
    device = str(10 ** 15 + digest % (9 * 10 ** 15))
    return machine, device


def summary(uid: str) -> dict:
    """诊断用摘要（不含 token）。"""
    return {
        'userId': str(uid or ''),
        'machineId': machine_id(uid),
        'deviceId': device_id(uid),
        'deviceBrand': _hardware_brand(),
        'osVersion': _os_version(),
        'deviceType': 'windows',
        'cpu': 'Intel',
    }
