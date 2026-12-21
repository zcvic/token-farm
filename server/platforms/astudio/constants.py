"""AStudio（讯飞星辰）协议常量。

协议事实来自社区插件 `magpie-community/plugins` 的 `packages/astudio`
（MIT，2026-12 核对）的 `index.mjs` 与 `README.md`。这里只放地址、默认值与
稳定常量；协议细节在 `client.py`。

已确认的事实：

  · 模型调用走 OpenAI **Responses**：`POST .../model-gateway/v1/responses`，
    `Authorization: Bearer <modelBearerToken>`（JWT，实测 3 年有效）。
    桌面端 3.7.3 的内置模型连接**每个 /responses 请求**都带 `clientType` /
    `studioVersion` 两个头，并在请求体里放 `user: <uid>`（uid 取凭据 JWT，
    盖过调用方自带的；参考仓 astudio 0.2.11，plugins#2535）。
  · 账号没有该模型的有效订单 / 额度时，网关**仍回 HTTP 200**，在流里发一个
    `error`（或 `response.failed`）事件，消息含 `no valid authorization: the
    account lacks an active order…`。桌面端把它归为 `insufficient_quota`
    （429）：「当前模型配额已用尽」。通常是这个账号对**该模型**没有订单 /
    额度；但 plugins#2535 的报告人连限免的 Spark-X2.6-Lite 都这样报，
    换成桌面端登录态重新添加同一个账号就通了（astudio 0.2.13）——所以
    所有模型都这样报时，更可能是这份凭据的问题，不是模型没额度。
  · 模型目录 `GET .../api/v1/model-manager/models`（同一 Bearer）。
  · 账号面（积分 / 签到）走 `https://agent.xfyun.cn/xingchen-studio/`，Cookie
    会话鉴权：`ssoSessionId` + `account_id`（`token` 可选）。必须带桌面端身份头
    `clientType: 21`（Windows）/`22`（macOS）与 `studioVersion`，否则 code 11001001。
  · 每日登录积分：`points/details` 里的「每日登录赠送」GRANT 流水是唯一判据；
    `client-popups/pending` 的 `DAILY_REWARD_DIALOG` 是待领取的弹窗，complete 后
    再以流水认定结果。
  · 只有模型凭据（无网页会话）的账号不能签到。
"""
from __future__ import annotations

# ── 模型网关（Responses）────────────────────────────────────
MODEL_GATEWAY_BASE = 'https://astronstudio-api-volces-prod.xf-yun.com/model-gateway/v1'
RESPONSES_PATH = '/responses'
MODEL_MANAGER_URL = 'https://astronstudio-api-volces-prod.xf-yun.com/api/v1/model-manager/models'

# 新计费迁移（AStudio 桌面端 3.6.0 起在每次换发 / 刷新模型凭据后调一次）。
#
# 没迁过的账号，积分页显示有余额，模型网关却对每个通用积分模型回 429
# 「Astron points exhausted」（免费模型照常）。请求形如
#   POST .../billing-migration/api/migration/start
#   Authorization: Bearer <modelBearerToken>
#   Idempotency-Key: <uuid>
#   {"user_id": "<uid>"}
# 上游是尽力而为：5 秒内最多 5 次，只重试 408/425/429/5xx。
BILLING_MIGRATION_URL = (
    'https://astronstudio-api-volces-prod.xf-yun.com/billing-migration/api/migration/start')
MIGRATION_TIMEOUT = 5.0
MIGRATION_ATTEMPTS = 5
MIGRATION_RETRY_STATUS = (408, 425, 429)

# ── 账号面（积分 / 签到）────────────────────────────────────
STUDIO_API_BASE = 'https://agent.xfyun.cn/xingchen-studio/'
CLIENT_TYPE = '21'          # 桌面端身份：21 = Windows，22 = macOS
STUDIO_VERSION = '3.5.5'    # 桌面端身份头取值（与官方插件同步，2026-12 核对）

# 网关对「账号没有该模型有效订单 / 额度」的拒绝文案（HTTP 200 的流里发
# `error` / `response.failed` 事件）。桌面端把它当 insufficient_quota，回 429。
NO_ORDER_RE = r'no valid authorization'
# 我们给客户端的同义提示（口径对齐桌面端「当前模型配额已用尽，请切换其他模型
# 继续使用」）。astudio 0.2.13 补了凭据那条路：报告人所有模型（含限免）都报
# 这句话，重新用桌面端登录态添加同一账号即通（plugins#2535），所以提示里要
# 把「所有模型都这样 = 凭据问题、重新导入」说出来，不能让用户以为凭据一定没坏。
NO_ORDER_HINT = ('AStudio：这个账号没有该模型的有效订单或额度（桌面端同样报'
                 '「当前模型配额已用尽，请切换其他模型继续使用」）；可在 '
                 'AStudio 积分页查看订单与积分。如果限免的 Spark-X2.6-Lite 也这样报，'
                 '多半是这份凭据的问题：用桌面端登录态（Cookie 导入）重新添加这个账号')

# ── 账号面路径 ──────────────────────────────────────────────
# 换发模型凭据：桌面端启动时用网页会话 Cookie 调一次，返回 modelBearerToken
# （JWT，实测 3 年有效；换发后旧 token 仍可用）。只拿到 Cookie 时靠它补出
# 对话凭据，不必让用户自己去抓 JWT。
BEARER_TOKEN_PATH = 'auth/bearer-token'
POINTS_BALANCE_PATH = 'points/balance'
MEMBERSHIP_ME_PATH = 'membership/me'
PLAN_CONFIG_PATH = 'membership/plan-config'
POINTS_DETAILS_PATH = 'points/details'
POPUPS_PENDING_PATH = 'client-popups/pending'
POPUPS_COMPLETE_PATH = 'client-popups/complete'

# 签到判据 / 领取的固定文案。
DAILY_GRANT_REASON = '每日登录赠送'
DAILY_REWARD_DIALOG = 'DAILY_REWARD_DIALOG'

# ── 请求头 ──────────────────────────────────────────────────
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36')

# ── 超时（秒）──────────────────────────────────────────────
REQUEST_TIMEOUT = 30.0
MODELS_TIMEOUT = 20.0
STREAM_TIMEOUT = 300.0

# ── 模型默认 ────────────────────────────────────────────────
DEFAULT_MODEL = 'astronclaw-auto'
DEFAULT_CONTEXT = 262144
DEFAULT_OUTPUT = 32768

# 目录拉不到时的兜底（取自参考实现的 BOOTSTRAP，2026-11-01 快照）。
SEED_MODELS: list[dict] = [
    {'slug': 'astronclaw-auto', 'display_name': 'Auto',
     'context_window': 262144, 'max_output_tokens': 32768},
    {'slug': 'spark-x2.6', 'display_name': 'Spark-X2.6',
     'context_window': 262144, 'max_output_tokens': 32768},
    {'slug': 'spark-x2.6-4b', 'display_name': 'Spark-X2.6-Lite',
     'context_window': 1048576, 'max_output_tokens': 110000},
    {'slug': 'spark-x2.5', 'display_name': 'Spark-X2.5',
     'context_window': 262144, 'max_output_tokens': 32768},
    {'slug': 'xopglm52', 'display_name': 'GLM-5.2',
     'context_window': 1048576, 'max_output_tokens': 32768},
    {'slug': 'xopdeepseekv4pro0813', 'display_name': 'DeepSeek-V4-Pro',
     'context_window': 1048576, 'max_output_tokens': 32768},
    {'slug': 'xopdsv4flash0731in', 'display_name': 'DeepSeek-V4-Flash',
     'context_window': 1048576, 'max_output_tokens': 32768},
    {'slug': 'xdeepseek-flash-in', 'display_name': 'DeepSeek-V4.1-Flash',
     'context_window': 1048576, 'max_output_tokens': 100000},
    # 窗口与输出上限是暂定值（同族模型的数，plugins#2734），上游目录给出真值后改。
    {'slug': 'zhipu/glm-5.4', 'display_name': 'GLM-5.4',
     'context_window': 1048576, 'max_output_tokens': 100000},
    {'slug': 'zhipu/glm-5.3', 'display_name': 'GLM-5.3',
     'context_window': 1048576, 'max_output_tokens': 100000},
    {'slug': 'zhipu/glm-5.3-flash', 'display_name': 'GLM-5.3-Flash',
     'context_window': 1048576, 'max_output_tokens': 100000},
    {'slug': 'moonshot/kimi-k2.8-preview', 'display_name': 'Kimi-K2.8-Preview',
     'context_window': 1048576, 'max_output_tokens': 100000},
]

# 目录滞后于网关时补位的模型（参考实现 EXTRA_CATALOG）。
# 2026-12-19（plugins#2734）：目录只给 6 个，桌面端列 11 个；智谱、月之暗面经
# AStudio 网关转发的 4 个第三方 id 直调网关都返 200，reasoning.effort 的
# none/high/max 都收。它们的窗口与输出上限是暂定值（同族模型的数），不是上游给的。
_THIRD_PARTY_LEVELS = [
    {'effort': 'none', 'description': '关闭思考'},
    {'effort': 'high', 'description': '高强度思考'},
    {'effort': 'max', 'description': '最大强度思考'},
]


def _third_party_catalog(slug: str, display_name: str) -> dict:
    return {
        'slug': slug, 'display_name': display_name,
        'context_window': 1048576, 'max_output_tokens': 100000,
        'input_modalities': ['text'], 'supported_in_api': True,
        'visibility': 'list',
        'supported_reasoning_levels': [dict(x) for x in _THIRD_PARTY_LEVELS],
    }


EXTRA_CATALOG: list[dict] = [
    {'slug': 'xdeepseek-flash-in', 'display_name': 'DeepSeek-V4.1-Flash',
     'context_window': 1048576, 'max_output_tokens': 100000,
     'input_modalities': ['text'], 'supported_in_api': True,
     'visibility': 'list'},
    _third_party_catalog('zhipu/glm-5.4', 'GLM-5.4'),
    _third_party_catalog('zhipu/glm-5.3', 'GLM-5.3'),
    _third_party_catalog('zhipu/glm-5.3-flash', 'GLM-5.3-Flash'),
    _third_party_catalog('moonshot/kimi-k2.8-preview', 'Kimi-K2.8-Preview'),
]
