"""模型可见性策略：全局隐藏名单 + 全局允许白名单。

## 它解决什么问题

上游的模型目录里有些条目**能调但不该让下游看到**：内测模型、价格异常高的
模型、给内部任务专用的模型。逐个密钥写白名单很笨重（新密钥都要记得配），
而且白名单是「只允许这些」，与「藏掉这一个」是相反的表达。

这里维护两份**全局**策略：

  * `hidden`：藏掉指定模型（列表不返回，点名调用 404）；
  * `allowed`：只开放指定模型（空列表 = 不限制，兼容旧行为）。

## 三者如何叠加（优先级写死在这段）

  1. `allowed` 是**实例级上限**：不在其中的模型对任何密钥都不可见、不可调用；
  2. `hidden` 在 `allowed` 之后生效：同时命中时以「隐藏」为准（404）；
  3. 每把密钥的 `models` 白名单再与之取**交集**：allowed 放行但密钥不允许
     → 沿用密钥白名单的既有错误（400），反向则按 allowed 的 404。

`allowed` 与 per-key 白名单刻意不耦合：前者是「整个实例开放哪几个」，后者是
「这把密钥能用哪几个」，混成一份配置时排查根本说不清是哪条在起作用。

## 写法

  * `glm-5.2`：两个版本都隐藏 / 允许（裸名 = 国内版，同时也是「不分版本」的写法）；
  * `cn:glm-5.2`：只对国内版生效；
  * `global:glm-5.2`：只对国际版生效。

匹配时忽略大小写与模型名前的 `cn:` / `global:` 前缀差异：面板展示的是裸名，
用户照着界面填，不该因为版本前缀写法不同就匹配不上。

## 为什么不用密钥白名单

白名单是**每把密钥**的授权，藏模型是**全局展示策略**。混用会让「某把密钥
能不能调某模型」与「控制台里看不看得见」耦合成同一份配置，排查时很难说清
到底是哪一条在起作用。
"""
from __future__ import annotations

import json
import logging

from .. import config, db
from .filelock import file_lock

logger = logging.getLogger(__name__)

SETTING_KEY = 'model_policy'
MAX_HIDDEN = 500
MAX_ALLOWED = 500
_MAX_LEN = 128

_REALMS = ('cn', 'global')


def _split(model: object) -> tuple[str, str]:
    """把模型名拆成 (realm, 裸名)。无前缀按 cn（与 db.realm_of_model 一致）。"""
    text = str(model or '').strip().lower()
    if ':' in text:
        realm, _, rest = text.partition(':')
        if realm in _REALMS and rest:
            return realm, rest
    return 'cn', text


def load() -> dict:
    raw = db.get_setting(SETTING_KEY, {}) or {}
    if not isinstance(raw, dict):
        raw = {}
    return {'hidden': _clean_entries(raw.get('hidden'), MAX_HIDDEN),
            'allowed': _clean_entries(raw.get('allowed'), MAX_ALLOWED)}


def _clean_entries(raw: object, limit: int) -> list[str]:
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        text = item.strip()
        if not text or len(text) > _MAX_LEN:
            continue
        key = text.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out[:limit]


def save(raw: object) -> dict:
    """保存可见性策略；**只更新 payload 里出现的键**，未出现的保持原值。

    只传 `hidden` 的旧调用（以及测试）不该顺手把 `allowed` 清空——那会让一次
    「移除隐藏」变成「放开全部模型」。要清空 allowed 就显式传 `allowed: []`。
    """
    if not isinstance(raw, dict):
        raise ValueError('配置必须是对象')
    current = load()
    hidden = (_clean_entries(raw.get('hidden'), MAX_HIDDEN)
              if 'hidden' in raw else current['hidden'])
    allowed = (_clean_entries(raw.get('allowed'), MAX_ALLOWED)
               if 'allowed' in raw else current['allowed'])
    # 重复项与空串在这里被静默归一化：它们不是用户错误，没必要挡住保存。
    db.set_setting(SETTING_KEY, {'hidden': hidden, 'allowed': allowed})
    # 镜像到上游 config.json（Go 侧 models.hidden / models.allowed）。失败只告警，
    # 不回滚 DB：面板自己的行为（列表 + 点名拒绝）已经由上面那行生效，镜像只是
    # 让「直连上游端口」这条路径也一致。为一个旁路同步失败把用户刚保存的名单
    # 丢掉更糟。
    mirror_to_upstream(hidden, allowed)
    return {'hidden': hidden, 'allowed': allowed}


def mirror_to_upstream(hidden: list[str], allowed: list[str] | None = None) -> bool:
    """把名单写进上游 config.json 的 `models.hidden` / `models.allowed`。

    为什么要镜像：对外流量通常走本面板，但上游端口是**发布到宿主机**的
    （docker-compose 的 ports 段），直连 Go 完全可行。只存在数据库里，Go 就
    完全看不到这份名单——「面板上藏了、直连端口还看得见」是最难排查的一类问题。

    `allowed=None` 表示「这次不碰 allowed」（启动时的存量 hidden 镜像与旧调用
    走这条），避免把用户在文件里手写的 allowed 悄悄删掉。

    三条必须守住的性质（与 proxyroutes 的 `proxies` 段同一套约定）：

      1. **只动 `models.hidden` / `models.allowed`**：config.json 里还有 api_key /
         schedule / prompt / proxies 等，其余键一个都不能碰；
      2. **原子替换**：Go 侧每 10 秒重读一次，`write_text` 的「先截断」窗口会被
         读到空文件——复用 tencent 的 `_atomic_write_json`（临时文件 + os.replace）；
      3. **失败不致命**：返回 False 并记 WARN，由调用方决定要不要提示。写不进去
         的常见原因是面板侧把上游目录挂成了只读、或文件属主不允许面板写，属于
         部署问题，不该让面板功能不可用。

    返回是否真的写成功（文件不存在时视为失败但不抛：说明这套部署没有上游配置文件，
    纯面板模式下这条镜像本来就不适用）。
    """
    path = config.UPSTREAM_CONFIG
    try:
        with file_lock(path):
            try:
                raw = json.loads(path.read_text(encoding='utf-8'))
            except FileNotFoundError:
                logger.debug('上游配置文件不存在，跳过模型名单镜像：%s', path)
                return False
            except (OSError, ValueError) as exc:
                logger.warning('读取上游配置文件失败，模型名单未镜像：%s（%s）', path, exc)
                return False
            if not isinstance(raw, dict):
                logger.warning('上游配置文件顶层不是对象，模型名单未镜像：%s', path)
                return False
            models = raw.get('models')
            if not isinstance(models, dict):
                models = {}
            if hidden:
                models['hidden'] = list(hidden)
            else:
                # 空名单就把键删掉，保持文件干净（读侧两种都认，与 proxies 同约定）。
                models.pop('hidden', None)
            if allowed is not None:
                if allowed:
                    models['allowed'] = list(allowed)
                else:
                    models.pop('allowed', None)
            if models:
                raw['models'] = models
            else:
                raw.pop('models', None)
            # 延迟导入：tencent 模块很重（httpx 客户端、realm 解析），而这份镜像
            # 只在管理员点保存时才跑一次，不该让每次 `import modelpolicy` 都带上它。
            from .tencent import _atomic_write_json
            _atomic_write_json(path, raw)
            return True
    except Exception as exc:  # noqa: BLE001 —— 旁路同步：任何失败都只告警，绝不影响保存
        logger.warning('写入上游配置文件失败，模型名单未镜像：%s（%s）'
                       '；面板内行为不受影响，直连上游端口看不到本次变更', path, exc)
        return False


def is_hidden(model: object) -> bool:
    """该模型是否被隐藏。空模型（/v1/models 等）恒为 False。"""
    if not model:
        return False
    return _matches(model, load().get('hidden') or [])


def is_allowed(model: object) -> bool:
    """该模型是否在全局允许名单内。名单为空 = 不限制（恒为 True）。"""
    entries = load().get('allowed') or []
    if not entries:
        return True
    if not model:
        return False
    return _matches(model, entries)


def _entry_has_realm(entry: str) -> bool:
    return ':' in entry and entry.split(':', 1)[0].strip().lower() in _REALMS


def _matches(model: object, entries: list[str]) -> bool:
    realm, bare = _split(model)
    exact = str(model).strip().lower()
    for entry in entries:
        e_realm, e_bare = _split(entry)
        if e_bare != bare and e_bare != exact:
            continue
        # 裸名（无版本前缀）= 两个版本都生效；带前缀则只对对应版本生效。
        if not _entry_has_realm(entry) or e_realm == realm:
            return True
    return False


def filter_payload(payload: object) -> object:
    """从 `{data:[{id:...}]}` 里剔除隐藏模型与不在允许名单里的模型。

    认不出的结构原样返回；缺 id 的条目也原样保留（不知道它是什么，不替上游
    做决定）。两份名单都为空时直接返回原载荷。
    """
    if not isinstance(payload, dict):
        return payload
    items = payload.get('data')
    if not isinstance(items, list):
        return payload
    policy = load()
    hidden = policy.get('hidden') or []
    allowed = policy.get('allowed') or []
    if not hidden and not allowed:
        return payload

    def _keep(item: object) -> bool:
        if not isinstance(item, dict) or not item.get('id'):
            return True
        if hidden and _matches(item['id'], hidden):
            return False
        if allowed and not _matches(item['id'], allowed):
            return False
        return True

    kept = [m for m in items if _keep(m)]
    if len(kept) == len(items):
        return payload
    return {**payload, 'data': kept}

