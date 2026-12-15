"""DevEco Code（华为 DevEco Studio 内置 AI 编码后端）协议常量。

协议事实来自社区实现 `misakano7545/deveco2api-panel`（Go，2026-10 核对）的
`internal/upstream`、`internal/auth` 与 `internal/session`，并用
`CC11001100/DevEcoCodeGenie2Api`、`XxxXTeam/deveco2api` 的文档交叉核对。
登录 / 令牌部分另外按**本机安装的官方 CLI**（`@deveco/deveco-cli`，
`dist/cli.js` 里的 `APP_ID` / 端点表）对齐，见 `deveco-ref.txt` 末节。
这里只放地址、默认值与稳定常量；协议细节在 `client.py`。

已确认的事实：

  · 上游 `https://cn.devecostudio.huawei.com`，单区域（`realm_aware=False`）。
  · 对话是 OpenAI Chat Completions 形状，流式 / 非流式是两个不同路径：
      `POST /sse/codeGenie/maas/v2/chat/completions`
      `POST /sse/codeGenie/maas/v2/no-stream/chat/completions`
  · 模型目录 `GET /codeGenie/modelConfig?localVersion=0&pluginVersion=CLI.0.2.0`，
    响应 `{success, body:{inner_models:[{group_name, model_configs:[{model_id}]}]}}`。
  · 凭证是华为账号的 `accessToken`（Bearer）。它由约 30 天有效的 `jwtToken`
    通过 `GET /authrouter/auth/api/jwToken/check`（`refresh: true`）换发。
  · 上游把 GLM-5.3 的思维链混在 `content` 里，以 `</think>` 为界；适配器把它
    拆到 `reasoning_content`（见 `client.py`）。
  · 上游只接受白名单请求字段；`tool_choice` 只认字符串枚举，对象形式要归一。
  · 新建上游会话约 5 次/分就会 429 `UserSessionLimitExceeded`，复用同一会话
    才能接近官方 50 次/分的请求配额。
"""
from __future__ import annotations

# ── 上游 ────────────────────────────────────────────────────
BASE_URL = 'https://cn.devecostudio.huawei.com'
CHAT_PATH = '/sse/codeGenie/maas/v2/chat/completions'
NO_STREAM_PATH = '/sse/codeGenie/maas/v2/no-stream/chat/completions'
MODEL_CONFIG_PATH = '/codeGenie/modelConfig'
MODEL_CONFIG_QUERY = 'localVersion=0&pluginVersion=CLI.0.2.0'

# ── 登录 / 令牌 ─────────────────────────────────────────────
AUTH_APPLY_PATH = '/console/DevEcoIDE/apply'
TEMP_TOKEN_PATH = '/authrouter/auth/api/temptoken/check'
JWT_CHECK_PATH = '/authrouter/auth/api/jwToken/check'
# CLI 的登出端点（GET ?jwtToken=…）。面板删账号只删本地文件、不吊销上游，
# 所以这里暂时只登记协议事实，没有接进适配器。
LOGOUT_PATH = '/authrouter/auth/api/logout'
# 授权页的 appid：官方 CLI（deveco-cli）用 1009，IDE 内置插件用 1008。
# 两者登的是同一个华为账号、同一张授权页，差别只在成功页路径；本平台按 CLI
# 对齐（`auth login` 就是我们要复刻的入口）。
APP_ID = '1009'
APP_ID_IDE = '1008'
LOGIN_SUCCESS_PATH = '/console/DevEcoCLI/loginSuccess'
LOGIN_FAILED_PATH = '/console/DevEcoCLI/loginFailed'
SITE = 'CN'
AUTH_VERSION = '1.0.0'
# 本机回调端口。首项 0 = 让内核分配空闲端口（官方 CLI 的 `listen(0)`），
# 这样多次登录、同机其它程序都不会抢占；固定端口仅作兜底保留。
CALLBACK_PORTS = (0, 10101, 34567, 34568, 34569, 34570)

# ── 官方 CLI 的本机凭据（用于「从本机导入」）─────────────────
# 布局（Linux / macOS / Windows 相同，都是相对家目录）：
#   <config>/token.enc   AES-256-GCM 加密的 jwtToken（JSON 信封）
#   <config>/token.dek   被 KEK 包裹的 32 字节 DEK（同样带 kekId）
#   <keys>/<kekId>.bin   32 字节 KEK，kekId ∈ CLI_KEK_VERSIONS
# `<config>` 默认 `~/.config/deveco-cli`（`DEVECO_CLI_DATA_DIR` 可覆盖）；
# `<keys>` 固定 `~/.local/share/deveco-cli/keys`（不随 config 目录走）。
CLI_CONFIG_DIR = '.config'
CLI_APP_NAME = 'deveco-cli'
CLI_TOKEN_FILE = 'token.enc'
CLI_KEY_FILE = 'token.dek'
CLI_KEK_DIR = ('.local', 'share', 'deveco-cli', 'keys')
CLI_KEK_VERSIONS = ('kek-v1', 'kek-v2', 'kek-v3')

# ── 客户端身份 ──────────────────────────────────────────────
CLIENT = 'cli'
PROJECT = 'global'
UA = 'deveco/0.2.0'
BROWSER_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
              '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
LANG = 'en'

# ── 模型默认 ────────────────────────────────────────────────
DEFAULT_MODEL = 'GLM-5.1'
DEFAULT_MAX_TOKENS = 32000
DEFAULT_CONTEXT = 170000
DEFAULT_OUTPUT = 32000

# 思维链混在 content 里的模型（参考实现 thinking_models）。
THINKING_MODELS = frozenset({'GLM-5.3'})
# 收图的模型：只有 Qwen3-VL 能吃 image_url；GLM-5.1/5.3 带图会 403。
VISION_MODELS = frozenset({'Qwen3_VL_235B_A22B_Instruct'})

# ── 超时（秒）──────────────────────────────────────────────
REQUEST_TIMEOUT = 60.0
STREAM_TIMEOUT = 300.0
MODELS_TIMEOUT = 20.0
LOGIN_TIMEOUT = 30.0

# ── 目录拉不到时的兜底 ──────────────────────────────────────
# 只放参考实现里明确出现过的名字；目录一旦拉通就以在线结果为准。
SEED_MODELS: list[dict] = [
    {'id': 'GLM-5.1', 'name': 'GLM-5.1',
     'context_length': DEFAULT_CONTEXT, 'max_tokens': DEFAULT_OUTPUT,
     'modalities': ['text'], 'reasoning': False, 'tool_call': True},
    {'id': 'GLM-5.3', 'name': 'GLM-5.3',
     'context_length': DEFAULT_CONTEXT, 'max_tokens': DEFAULT_OUTPUT,
     'modalities': ['text'], 'reasoning': True, 'tool_call': True},
    {'id': 'deepseek-v4-flash', 'name': 'DeepSeek-V4-Flash',
     'context_length': DEFAULT_CONTEXT, 'max_tokens': DEFAULT_OUTPUT,
     'modalities': ['text'], 'reasoning': False, 'tool_call': True},
    {'id': 'Qwen3_VL_235B_A22B_Instruct', 'name': 'Qwen3-VL-235B',
     'context_length': DEFAULT_CONTEXT, 'max_tokens': DEFAULT_OUTPUT,
     'modalities': ['text', 'image'], 'reasoning': False, 'tool_call': True},
]
