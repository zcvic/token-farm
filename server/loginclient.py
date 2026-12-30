"""本地登录器的服务端契约：配对、设备令牌与 manifest。

为什么需要这一层：远程部署时，平台登录的回调落在**用户自己的** `127.0.0.1` 上
（Trae / Accio / CodeArts / AutoClaw 国际站 / DevEco），服务端既收不到也转发
不了。登录器只补这一小段——在本机占住回调端口、把原始回调交给服务端、必要时
从内嵌浏览器里取 Cookie——**平台协议仍然只有一份**，长在 `server/platforms/*`。

三条边界（改动前先读）：

  1. 设备令牌 `wbc_` 与 `wbt_`（管理面 API Token）、`wbk_`（网关密钥）刻意
     分开，且分表存放：它只授权「发起登录 / 提交回调 / 导入账号」三类动作，
     读不到日志、密钥、设置与安全策略。登录器被拿走不等于管理面失守；
  2. 明文只在配对时返回一次，库里只存 SHA-256；可吊销、可过期、全程审计；
  3. **manifest 是客户端唯一的协议知识来源**（端口、回调形状、能力标记）：
     平台改动只发服务端，不需要发客户端。这也是「登录器不进平台协议」的
     落地方式。

配对有两条路：

  · 配对码（推荐）——面板里生成一个 8 位一次性码，10 分钟有效；
  · 用户名 + 密码——给「面板还没做配对码入口」的部署用；成功一次就换成设备
    令牌，密码不留在本机。两条路都要求账号具备「添加账号」权限。
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import threading
import time
from typing import Any

from . import db, security
from .platforms import registry

logger = logging.getLogger(__name__)

MANIFEST_VERSION = 1
# 客户端能力的最低版本：manifest 新增字段时上调，旧客户端会收到明确提示，
# 而不是在某个字段上悄悄读到 None。
CLIENT_MIN_VERSION = '1.0.0'
TOKEN_PREFIX = 'wbc_'

PAIR_TTL = 600                 # 配对码有效期（秒）
MAX_PENDING_CODES = 8          # 同时挂起的配对码上限
LAST_USED_THROTTLE = 60        # last_used 写库节流（秒），与 tokensvc 同口径
PAIR_FAIL_WINDOW = 600         # 配对失败限速窗口（秒）
PAIR_FAIL_LIMIT = 10           # 窗口内允许的失败次数

# 去掉了 0/O/1/I 的字母表：配对码要念给用户听，也要手抄。
_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'

# ── 登录形态 ────────────────────────────────────────────────
# client_loopback：回调落在用户本机，客户端占端口并回传原始回调
# server_relay  ：服务端已能把授权页 / 回调中继到面板同源（DevEco）
# web_paste     ：打开登录页，用户把整段 Cookie / 会话 JSON 粘回来
# device_code   ：设备码轮询，客户端只需打开授权页
# qr / sms      ：二维码 / 短信验证码，客户端负责展示与收码
# cookie / key  ：整段网页 Cookie 或裸凭据，手工粘贴导入
CLIENT_LOOPBACK = 'client_loopback'
SERVER_RELAY = 'server_relay'
WEB_PASTE = 'web_paste'
DEVICE_CODE = 'device_code'
QR = 'qr'
SMS = 'sms'
COOKIE = 'cookie'
KEY = 'key'
UNSUPPORTED = 'unsupported'

# 只登记**已核对过**的形态。未登记的按适配器能力兜底（见 `_flows`），
# 兜底结果偏保守：宁可让用户回面板操作，也不要让客户端猜错回调。
_FLOWS: dict[str, str] = {
    'trae': CLIENT_LOOPBACK,
    'accio': CLIENT_LOOPBACK,
    'codearts': CLIENT_LOOPBACK,
    'lobsterai': CLIENT_LOOPBACK,
    # DevEco 的回调是**表单 POST**（地址栏里没有参数），「粘贴回调」走不通。
    # 它的 `callback.mode` 是 `client_chooses`：新客户端先在本机占端口、把端口
    # 交给服务端写进授权页，浏览器直接 POST 到用户电脑；占不到端口、或是旧
    # 客户端（不认 `callback.mode`）时，服务端照旧给中继入口，只打开链接 +
    # 轮询即可。所以这里声明 `server_relay` 是**兜底形态**，实际路径由
    # `callback.mode` 决定——旧客户端因此不会看到一个它接不住的回调端口。
    'deveco': SERVER_RELAY,
    'qoder': DEVICE_CODE,
    'kilo': DEVICE_CODE,
    'cline': DEVICE_CODE,
    'minimax': DEVICE_CODE,
    # WorkBuddy 是腾讯 CodeBuddy 的扫码登录：`tencent.start_login` 返回一个
    # 授权页（页面自己带二维码 / 手机号登录），客户端打开它并轮询 `state`。
    # 没有本机回调端口，也不需要客户端渲染二维码图片，所以归到 `qr`。
    'workbuddy': QR,
    'loomy': QR,
    # DuMate 的 `start` 返回空 `url`，二维码由后台线程取到后经 `poll` 下发；
    # 标成 `qr` 而不是让它落到兜底的 `server_relay`——两者客户端行为相同，
    # 但界面提示不同（「扫码」而不是「浏览器授权」）。
    'dumate': QR,
    # Tabbit / Discovery / 豆包 的 `login_submit_callback` 收的是**整段 Cookie**
    # （不是回调地址）：远端部署时服务端读不到用户电脑上的浏览器 Cookie，
    # 必须由客户端打开登录页、让用户把 Cookie 粘回来。
    'tabbit': WEB_PASTE,
    'discovery': WEB_PASTE,
    # 豆包只有这一种网页登录（字节 Passport 的扫码 / 短信要三层签名）；客户端
    # 走 `web_paste` 时还会用 `browser` 清单起独立浏览器窗口自动读 Cookie。
    'doubao': WEB_PASTE,
    # 墨宝（MoBook）没有服务端网页登录（`supports_web_login=False`），入口只有
    # 「导入凭据」：手工粘 API Key / 整段 Cookie、用 `browser` 清单从本机浏览器
    # 读 `_tk`（含 `_uid`），或「从本机导入」读桌面客户端 / DSH 的登录态。显式
    # 登记成 `cookie`，免得以后新增能力位时被兜底成错误形态。
    'mobook': COOKIE,
}

# 按区域的差异（AutoClaw：国内是短信，国际是 OAuth 回环）
_FLOWS_BY_REALM: dict[str, dict[str, str]] = {
    'autoclaw': {'cn': SMS, 'global': CLIENT_LOOPBACK},
}

# 分版本平台的值必须与各平台 `store.normalize_realm` 认可的值一致：
# 传错会被适配器**静默**归到默认区域，用户看到的是「选了国际版还是国内账号」。
_REALMS: dict[str, tuple[tuple[str, str], ...]] = {
    'trae': (('cn', '国内版'), ('intl', '国际版')),
    'qoder': (('cn', '国内版'), ('intl', '国际版')),
    'minimax': (('cn', '国内版'), ('intl', '国际版')),
    'accio': (('cn', '国内版'), ('global', '国际版')),
    'autoclaw': (('cn', '国内版'), ('global', '国际版')),
    'modelscope': (('cn', '国内版'), ('global', '国际版')),
    # WorkBuddy 分国内版（codebuddy.cn）/ 国际版（workbuddy.ai），两套端点、
    # Origin/UA 与账号体系都不同，登录时按这个值选端点。它的适配器
    # `realm_aware=False`（不进模型名前缀路由），所以这里显式登记，登录器照样
    # 能给出区域选择——`_realms` 对「已登记」的平台不看 `realm_aware`。
    'workbuddy': (('cn', '国内版'), ('global', '国际版')),
}

# 回环回调的端口来源：
#   · `server_assigns` —— 服务端在 `login/start` 里给出完整 `callback_url`
#     （随机端口），客户端照那个端口监听；
#   · `fixed_ports`   —— 端口是平台注册过的白名单，客户端逐个占；
#   · `client_chooses` —— 客户端自己占一个空闲端口、把端口号交给服务端，
#     服务端再把它写进授权页。DevEco 走这条：授权页可以直连，不必经中继。
#
# `mode` 是**增量字段**：老客户端只读 `ports` / `callback_url`，看到
# `client_chooses` 会继续按 `server_relay` 打开中继页——那是同一个平台的中继
# 兜底，不会坏。所以这里不需要上调 `client.min_version`。
_CALLBACKS: dict[str, dict[str, Any]] = {
    'trae': {'mode': 'server_assigns', 'dynamic': True,
             'hosts': ['127.0.0.1'], 'path': '/authorize'},
    'accio': {'mode': 'server_assigns', 'dynamic': True,
              'hosts': ['127.0.0.1'], 'path': '/auth/callback'},
    'codearts': {'mode': 'server_assigns', 'dynamic': True,
                 'hosts': ['127.0.0.1'], 'path': '/oauth/callback'},
    # LobsterAI 的回调是普通 GET（query 带 code / state），与 Accio 同形：
    # 客户端照服务端给的端口监听，把原始回调交回面板即可。
    'lobsterai': {'mode': 'server_assigns', 'dynamic': True,
                  'hosts': ['127.0.0.1'], 'path': '/auth/callback'},
    'autoclaw': {
        'mode': 'fixed_ports',
        'dynamic': False,
        # 官方 client 的注册白名单，不能随便换（见 platforms/autoclaw/constants.py）
        'ports': [18432, 19654, 19723, 53699],
        'hosts': ['localhost'],
        'path_prefix': '/auth/callback-',
    },
    'deveco': {
        'mode': 'client_chooses',
        'dynamic': False,
        'hosts': ['127.0.0.1'],
        'path': '/callback',
        # 华为 appid 1009 的回调是**表单 POST**：地址栏里没有参数，客户端
        # 必须把请求体一起交回来（见 server/routers/login_client.py）。
        'method': 'POST',
        'min_port': 1024,
    },
}

# 「打开登录页 → 由登录器读浏览器 Cookie」的清单。
#
# 为什么要客户端来读：这些平台的登录态只存在**用户那台电脑**的浏览器里。
# 服务端在远端时读不到；让用户自己开 DevTools 复制 Cookie 又太难（HttpOnly
# 的那些在 document.cookie 里根本看不到）。客户端因此调起本机 Chrome / Edge
# 的**独立临时配置**，用 CDP 的 `Storage.getCookies` 把明文 Cookie 读出来。
#
# 客户端**不做加解密**：浏览器自己把明文交出来，临时配置用完即删。这比读
# 浏览器 Cookie 库（`v10` + DPAPI + AES-GCM，新版还有 app-bound `v20`）稳，
# 也不必让登录器理解任何平台的 Cookie 语义。
#
#   · `url`     —— 要打开的登录页（平台自己的入口，不是伪造一个）；
#   · `domains` —— Cookie 域后缀（含子域）。客户端只回传这些域下的 Cookie，
#                  其它站点的 Cookie 一个都不外发；
#   · `names`   —— 真正的登录态 Cookie。出现任意一个就自动收尾；其余同名
#                  Cookie（csrf / 埋点 / 设备指纹）照常一并发回，服务端自己挑。
#
# 值与各平台的 `constants.py` 一致（那里是唯一事实源，这里只是登录器契约）。
_BROWSER: dict[str, dict[str, Any]] = {
    'discovery': {
        'url': 'https://discovery.intern-ai.org.cn/token-plan/home',
        'domains': ['intern-ai.org.cn'],
        'names': ['uaa-token'],
    },
    'tabbit': {
        'url': 'https://web.tabbit.com/login',
        'domains': ['tabbit.com', 'tabbit.ai'],
        'names': ['token', '_token', 'next-auth.session-token'],
    },
    # DuMate 是百度 Passport 扫码：浏览器里登录一次，BDUSS 落在 baidu.com，
    # 控制台会话（`bce-long-term-sessionid`）落在 console.bce.baidu.com 域下。
    # 两者都要，所以这里按域抓整段。
    'dumate': {
        'url': 'https://dumate.baidu.com/app',
        'domains': ['baidu.com', 'dumate.cn'],
        'names': ['BDUSS'],
    },
    'mobook': {
        'url': 'https://mobook.me/login',
        'domains': ['mobook.me'],
        'names': ['_tk'],
        # 墨宝按**整段 Cookie** 签名（`_tk` 是会话令牌，`_uid` 是签名里的
        # `_userId`）：只等到 `_tk` 就收尾会把半截 Cookie 交给服务端，导入时报
        # 「只给 _tk 不够」。所以要求两个都出现才自动收尾。
        'required': ['_tk', '_uid'],
    },
    'lingxi': {
        'url': 'https://lingxi.wps.cn/',
        'domains': ['wps.cn'],
        'names': ['wps_sid'],
    },
    # 1.1.55 起桌面端主站迁到 lite.trae.cn（TRAE 轻量版）：登录态 Cookie 落在
    # `.trae.cn`（旧的 www.coze.cn 仍写 `.coze.cn`）。两个域都要读，适配器
    # 再按「有会话的 .trae.cn 优先、否则 .coze.cn」二选一回放。
    'coze': {
        'url': 'https://lite.trae.cn/',
        'domains': ['trae.cn', 'coze.cn'],
        'names': ['sessionid', 'sessionid_ss', 'sid_tt'],
    },
    'doubao': {
        'url': 'https://www.doubao.com/chat/',
        'domains': ['doubao.com'],
        'names': ['sessionid', 'sid_tt'],
    },
}

_lock = threading.Lock()
_codes: dict[str, dict[str, Any]] = {}
_fails: dict[str, list[float]] = {}

class PairError(ValueError):
    """配对失败。`status` 直接当 HTTP 状态码，`message` 直接给用户看。

    为什么不用裸 `ValueError`：路由需要区分「凭据不对」（401）、「被限速」
    （429）与「权限不足」（403）。混成一个状态码会让客户端无法判断「该重试、
    该找管理员、还是该重新生成配对码」——而这三件事的处理方式完全不同。
    形状刻意与 `platforms.PlatformError` 一致（`status` + `message`）。

    仍继承 `ValueError`：调用方（含测试）习惯按「入参不对」捕获它，多一个
    状态码不该改变这层语义。
    """

    def __init__(self, message: str, status: int = 401) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def _now() -> float:
    return time.time()


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _norm_code(value: object) -> str:
    raw = str(value or '').strip().upper()
    return ''.join(ch for ch in raw if ch in _ALPHABET)


def _prune_codes(now: float) -> None:
    """清掉过期 / 已用很久的配对码（调用方持锁）。"""
    for code in [c for c, item in _codes.items()
                 if now - float(item.get('created') or 0) > PAIR_TTL + 60]:
        _codes.pop(code, None)


def _prune_fails(now: float) -> None:
    for ip in list(_fails):
        kept = [t for t in _fails[ip] if now - t < PAIR_FAIL_WINDOW]
        if kept:
            _fails[ip] = kept
        else:
            _fails.pop(ip, None)


def pair_limited(ip: str) -> bool:
    now = _now()
    with _lock:
        _prune_fails(now)
        return len(_fails.get(str(ip or ''), [])) >= PAIR_FAIL_LIMIT


def record_pair_failure(ip: str) -> None:
    now = _now()
    with _lock:
        _prune_fails(now)
        _fails.setdefault(str(ip or ''), []).append(now)


def _mint(name: str, created_by: str, ip: str,
          expires_at: int | None = None) -> dict[str, Any]:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    client_id = db.execute(
        'INSERT INTO login_clients(name, token_hash, prefix, enabled, expires_at, '
        'created_at, created_by) VALUES(?, ?, ?, 1, ?, ?, ?)',
        (str(name or '')[:64] or '登录器', _hash(token), token[:12],
         int(expires_at) if expires_at else None, int(_now()),
         str(created_by or '')[:64]))
    return {
        'id': client_id,
        'name': str(name or '')[:64] or '登录器',
        # 明文只在这里出现一次。
        'token': token,
        'expires_at': int(expires_at) if expires_at else None,
    }


def issue_code(user: dict | None) -> dict[str, Any]:
    """生成一次性配对码。要求账号具备「添加账号」权限（调用方已校验）。"""
    now = _now()
    with _lock:
        _prune_codes(now)
        if len(_codes) >= MAX_PENDING_CODES:
            raise PairError('挂起的配对码过多，请先完成或等待现有配对码过期', 429)
        code = ''.join(secrets.choice(_ALPHABET) for _ in range(8))
        _codes[code] = {
            'created': now,
            'by': str((user or {}).get('username') or ''),
            'used': False,
        }
    return {'code': f'{code[:4]}-{code[4:]}', 'expires_in': PAIR_TTL}


def pair_with_code(code: object, name: str = '', ip: str = '') -> dict[str, Any]:
    norm = _norm_code(code)
    if len(norm) != 8:
        record_pair_failure(ip)
        raise PairError('配对码格式不对（8 位字母或数字）', 400)
    now = _now()
    error = ''
    status = 403
    # 失败分支不能持锁调用 `record_pair_failure`（它自己也取 `_lock`，非可重入
    # 锁会死锁）：校验只在锁里做，记账与抛错放到锁外。
    with _lock:
        _prune_codes(now)
        item = _codes.get(norm)
        if item is None or item.get('used'):
            error = '配对码无效或已使用'
        elif now - float(item.get('created') or 0) > PAIR_TTL:
            _codes.pop(norm, None)
            error = '配对码已过期，请在面板里重新生成'
        else:
            item['used'] = True
    if error:
        record_pair_failure(ip)
        raise PairError(error, status)
    out = _mint(name, f'pair:{item.get("by") or ""}', ip)
    security.audit({'username': str(item.get('by') or 'anonymous')},
                   'login_client_pair', str(out['id']), 'code', ip=ip)
    return out


def pair_with_password(username: str, password: str, name: str = '',
                       ip: str = '') -> dict[str, Any]:
    """用户名 + 密码换设备令牌（面板还没做配对码入口时的兜底）。

    与 `/api/login` 共用同一套失败限速：这里多一条爆破入口，就不该多一套口径。
    """
    if pair_limited(ip):
        raise PairError('配对失败次数过多，请 10 分钟后再试', 429)
    if security.login_blocked(ip, username):
        raise PairError('失败次数过多，请 10 分钟后再试', 429)
    cfg = security.load_users()
    user = next((u for u in cfg.get('users', [])
                 if u.get('username') == username), None)
    ok = (security.verify_pwd(password, user.get('pwd_hash', ''))
          if user else False)
    if not user:
        # 用户不存在时也跑一遍 PBKDF2：否则响应快慢会暴露用户名是否存在
        # （与 /api/login 的处理一致）。
        security.dummy_verify(password)
    if not ok:
        record_pair_failure(ip)
        security.record_fail(ip, username)
        security.audit({'username': username or 'anonymous'},
                       'login_client_pair_fail', '', 'password', ip=ip)
        raise PairError('用户名或密码不对', 401)
    if not security.can_add_accounts(user):
        # 文案刻意与短语表里已有的整串一致（`没有添加账号的权限`）：403 会被
        # 面板界面直接显示，非中文界面靠整串精确匹配翻译，多一个字就退回中文。
        raise PairError('没有添加账号的权限', 403)
    security.clear_fail(ip, username)
    out = _mint(name, username, ip)
    security.audit(user, 'login_client_pair', str(out['id']), 'password', ip=ip)
    return out


def authenticate(token: str, ip: str = '') -> dict[str, Any] | None:
    """校验设备令牌。失败不区分「不存在 / 停用 / 过期」，不给探测信号。"""
    token = str(token or '').strip()
    if not token.startswith(TOKEN_PREFIX) or len(token) < 20:
        return None
    row = db.query_one(
        'SELECT * FROM login_clients WHERE prefix = ? ORDER BY id DESC',
        (token[:12],))
    if row is None:
        return None
    if not secrets.compare_digest(row['token_hash'], _hash(token)):
        return None
    if not row['enabled']:
        return None
    expires_at = row['expires_at']
    if expires_at and int(expires_at) <= int(_now()):
        return None
    now = int(_now())
    if not row['last_used_at'] or now - int(row['last_used_at']) >= LAST_USED_THROTTLE:
        try:
            db.execute('UPDATE login_clients SET last_used_at = ?, last_used_ip = ? '
                       'WHERE id = ?', (now, str(ip or '')[:64], row['id']))
        except Exception:  # noqa: BLE001 —— 写失败不该让请求失败
            logger.debug('login client last_used write failed', exc_info=True)
    return {
        'client_id': row['id'],
        'name': row['name'],
        'username': f'login-client:{row["name"]}',
        # 刻意不是一个 USER_ROLES 里的角色：就算哪天有人把这个 dict 传进
        # `security.is_admin` / `require_admin`，也只会得到 False，而不是
        # 因为「登录器」被当成管理员。
        'role': 'login_client',
        'via_login_client': True,
    }


def list_clients() -> list[dict[str, Any]]:
    rows = db.query('SELECT * FROM login_clients ORDER BY id DESC')
    return [{
        'id': row['id'],
        'name': row['name'],
        'prefix': row['prefix'],
        'enabled': bool(row['enabled']),
        'expires_at': row['expires_at'],
        'created_at': row['created_at'],
        'created_by': row['created_by'],
        'last_used_at': row['last_used_at'],
        'last_used_ip': row['last_used_ip'],
    } for row in rows]


def set_enabled(client_id: int, enabled: bool) -> bool:
    row = db.query_one('SELECT id FROM login_clients WHERE id = ?', (int(client_id),))
    if row is None:
        return False
    db.execute('UPDATE login_clients SET enabled = ? WHERE id = ?',
               (1 if enabled else 0, int(client_id)))
    return True


def delete(client_id: int) -> bool:
    row = db.query_one('SELECT id FROM login_clients WHERE id = ?', (int(client_id),))
    if row is None:
        return False
    db.execute('DELETE FROM login_clients WHERE id = ?', (int(client_id),))
    return True


# ── manifest ───────────────────────────────────────────────
def _flows(adapter: Any) -> dict[str, str]:
    name = str(getattr(adapter, 'name', '') or '')
    if name in _FLOWS_BY_REALM:
        return dict(_FLOWS_BY_REALM[name])
    if name in _FLOWS:
        return {'default': _FLOWS[name]}
    # 兜底：能网页登录但形状没登记 → 交给服务端已支持的那条路（打开授权页
    # + 面板轮询）。这比猜一个客户端占端口的方案安全：猜错只会让用户白等。
    if getattr(adapter, 'supports_web_login', False):
        return {'default': SERVER_RELAY}
    if getattr(adapter, 'supports_cookie_import', False):
        return {'default': COOKIE}
    if getattr(adapter, 'supports_key_import', False):
        return {'default': KEY}
    return {'default': UNSUPPORTED}


def _realms(adapter: Any) -> list[dict[str, str]]:
    name = str(getattr(adapter, 'name', '') or '')
    # 是否给区域选择有两票：适配器声明 `realm_aware`（分版本平台），或这里
    # 显式登记过（WorkBuddy：分版本但要登录器选端点，却不参与模型前缀路由）。
    if not getattr(adapter, 'realm_aware', False) and name not in _REALMS:
        return []
    return [{'value': value, 'label': label}
            for value, label in _REALMS.get(name, ())]


def _local_import(adapter: Any) -> dict[str, Any] | None:
    """「从用户本机读文件导入」的清单（DevEco / Trae / Raccoon / Loomy / DuMate /
    Qoder / 豆包）。

    客户端装在**用户自己的电脑**上，服务端读不到那些文件；manifest 把路径
    写出来，客户端只负责把文件原样读成 base64 发上来。加密信封与字段提取
    全部由服务端解（`adapter.import_local_bundle`）——客户端不理解 AES-GCM /
    iCube，信封换版本时只发服务端。

    路径用 `~` 开头的模板：客户端展开成用户主目录即可；`%VAR%` 与通配符
    `*` / `?` 由客户端展开（只允许用户机器自己的目录）。平台没实现这个钩子
    就是 `null`。

    `local_import_spec()` 既可以返回文件列表（绝大多数平台），也可以返回
    `{'files': [...], 'dpapi': [...]}`：豆包的 Chromium Cookie 库是 DPAPI +
    AES-256-GCM，DPAPI 只能在用户那台机器上解，所以清单额外声明「把哪个文件
    里的 DPAPI 主密钥解出来、以什么名字发上来」（`dpapi` 段）。AES-GCM 与
    Cookie 语义仍在服务端。多出来的键原样并进 manifest。
    """
    spec = getattr(adapter, 'local_import_spec', None)
    if not callable(spec):
        return None
    try:
        raw = spec() or ()
    except Exception:  # noqa: BLE001 —— 清单失败不该让整个 manifest 500
        logger.debug('local_import spec failed for %s', adapter, exc_info=True)
        return None
    extra: dict[str, Any] = {}
    if isinstance(raw, dict):
        files = list(raw.get('files') or ())
        extra = {key: value for key, value in raw.items() if key != 'files'}
    else:
        files = list(raw)
    if not files:
        return None
    out: dict[str, Any] = {
        'files': files,
        'endpoint': '/api/login-client/accounts/import-local',
    }
    out.update(extra)
    return out


def _browser(adapter: Any) -> dict[str, Any] | None:
    """「打开登录页 → 由登录器读浏览器 Cookie」的清单（见 `_BROWSER`）。

    只在**已经核对过**登录页与登录态 Cookie 名的平台上出现；没登记的平台
    字段是 `null`，客户端据此不显示「从浏览器登录」按钮。客户端拿到的只有
    域名与 Cookie 名——为什么读、怎么读（CDP）、读到的算不算成功，都不需要
    平台协议知识。
    """
    name = str(getattr(adapter, 'name', '') or '')
    spec = _BROWSER.get(name)
    if spec is None:
        return None
    return {'url': spec['url'],
            'domains': list(spec['domains']),
            'names': list(spec['names']),
            # 可选：「必须全部出现」的登录态 Cookie。缺省时客户端按 `names`
            # 的「任意一个」收尾；有 `required` 时改为要求全部出现。
            'required': list(spec.get('required') or [])}


def _dual_login(adapter: Any) -> dict[str, Any] | None:
    """「一次验证码登录两个平台」入口清单（仅 OfficeAce / 码道）。

    入口决定 OAuth 先后顺序：果办入口先果办后码道，码道入口先码道后果办。
    客户端只依据这份清单显示按钮并调用双登录接口，不需要知道平台协议。
    """
    name = str(getattr(adapter, 'name', '') or '')
    if name not in ('officeace', 'codearts'):
        return None
    order = ['officeace', 'codearts'] if name == 'officeace' \
        else ['codearts', 'officeace']
    return {
        'label': '一次验证码登录两个平台',
        'order': order,
        'endpoint': '/api/login-client/dual-login',
    }


def manifest() -> dict[str, Any]:
    platforms: list[dict[str, Any]] = []
    for adapter in registry.all_adapters():
        if not (getattr(adapter, 'ui_visible', True)
                or getattr(adapter, 'login_client_visible', False)):
            continue
        flows = _flows(adapter)
        name = str(adapter.name)
        callback = _CALLBACKS.get(name)
        platforms.append({
            'name': name,
            'label': adapter.label,
            'flows': flows,
            'realms': _realms(adapter),
            'homepage': str(getattr(adapter, 'homepage', '') or ''),
            'callback': dict(callback) if callback else None,
            'supports_code': hasattr(adapter, 'login_submit_code'),
            'supports_send_code': hasattr(adapter, 'login_send_code'),
            'cookie_import': bool(getattr(adapter, 'supports_cookie_import', False)),
            'key_import': bool(getattr(adapter, 'supports_key_import', False)),
            'import_fields': list(getattr(adapter, 'import_fields', ()) or ()),
            'local_import': _local_import(adapter),
            'browser': _browser(adapter),
            'dual_login': _dual_login(adapter),
        })
    return {
        'manifest_version': MANIFEST_VERSION,
        'client': {'min_version': CLIENT_MIN_VERSION},
        'server_time': int(_now()),
        'platforms': platforms,
    }