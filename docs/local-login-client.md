# 本地登录器（Windows）

> 状态：**服务端契约、Windows 客户端与面板入口都已落地**。`GET /api/login-client/manifest`、
> 配对、设备令牌、登录转发与账号导入都在 `server/loginclient.py` 与
> `server/routers/login_client.py`；客户端源码在 `client/`；面板入口在
> 「设置 → 访问令牌」页的下半部分（生成配对码 + 设备列表）。
> 网页登录的 Cookie 自动抓取（调起本机浏览器 + CDP 读明文）已落地；WebView2
> 仍只作为后续可选项。

## 为什么需要它

本项目可以装在一台公网服务器上，但**平台登录的回调落在用户自己的电脑上**：

| 平台 | 回调地址 | 远程部署时的表现 |
|---|---|---|
| Trae | `http://127.0.0.1:<随机端口>/authorize` | 浏览器跳回用户本机，服务器上的监听收不到 |
| Accio | `http://127.0.0.1:<随机端口>/auth/callback` | 同上 |
| CodeArts | `http://127.0.0.1:<随机端口>/oauth/callback` | 同上 |
| AutoClaw（国际） | `http://localhost:<白名单端口>/auth/callback-<vendor>` | 同上 |
| DevEco | `http://localhost:<端口>/callback`（**POST 表单**） | 登录器自己占端口（推荐）；占不到时走服务端中继 |

现在的兜底是「把地址栏整条链接粘回面板」。它有三个问题：长链接容易粘坏；
DevEco 那种表单 POST 根本粘不了；每换一个平台就要教用户一次。

本地登录器的定位很小：**在用户本机占住回调端口，把原始回调原样交回面板**。
它不是一个「把服务端复制一份」的客户端——平台协议、token 兑换、落盘全部仍在
`server/platforms/*`，只有一份。

## 三条边界（改代码前先读）

1. **不实现平台协议。** 客户端唯一的协议知识来自 `GET /api/login-client/manifest`
   （端口、回调形状、能力标记）。平台改了只发服务端，客户端不用跟版。
2. **拿不到管理面。** 登录器用的是 `wbc_` 设备令牌：只授权「发起登录 / 提交
   回调 / 导入账号」。它读不到日志、密钥、设置，也不是管理员会话。
3. **不落密码。** 配对时密码只用一次（换成设备令牌），不写磁盘；平台返回的
   refresh token 不经过客户端——它由服务端直接落库。

## 配对

两条路，都用**一次性**凭据换设备令牌（明文令牌只在响应里出现一次，库里只存
SHA-256）：

```http
POST /api/login-client/pairing        # 面板内、需要会话（admin / operator）
Authorization: Cookie wb_session=…
→ {"code": "AB12-CD34", "expires_in": 600}

POST /api/login-client/pair           # 客户端，无需鉴权
{"code": "AB12-CD34", "name": "我的笔记本"}
→ {"id": 3, "name": "我的笔记本", "token": "wbc_…", "expires_at": null}
```

没有面板入口时（或懒得抄码）用第二条路（用户名 + 密码），成功后密码不留在本机：

```http
POST /api/login-client/pair
{"username": "admin", "password": "…", "name": "我的笔记本"}
```

配对失败按 IP 限速（10 次 / 10 分钟），并与 `/api/login` 共用失败计数。
失败的状态码刻意分开，因为界面要给的下一条指令完全不同：

| 状态码 | 含义 | 用户该做什么 |
|---|---|---|
| 400 | 配对码格式不对（不是 8 位） | 重新抄一遍 |
| 401 | 用户名或密码不对 | 别反复重试，确认账号能登录面板 |
| 403 | 配对码无效 / 已使用 / 已过期，或账号没有「添加账号」权限 | 回面板重新生成，或换 admin / operator 账号 |
| 429 | 失败次数过多 | 等 10 分钟窗口过去 |

设备令牌的吊销入口只有会话管理员（与 `docs/api-tokens.md` 同一原则）。界面上
就是「设置 → 访问令牌」页下半部分的「本地登录器」。

两半的权限不一样：**生成配对码**要「添加账号」权限（admin / operator），**列出 /
停用 / 删除设备**只给管理员。理由是「配对」等于发一枚新凭据，「吊销」等于改别人
已有的凭据——后者更敏感。

```http
GET    /api/login-client/devices              # 列出（不含明文与哈希）
PATCH  /api/login-client/devices/{id}         # {"enabled": false} 停用
DELETE /api/login-client/devices/{id}         # 删除
```

这三条**不接受** API Token，也不接受设备令牌：签发与吊销设备令牌都等于
「扩大 / 缩小权限面」，只对真人开放。

## manifest

```jsonc
{
  "manifest_version": 1,
  "client": {"min_version": "1.0.0"},
  "platforms": [
    {
      "name": "trae",
      "label": "Trae",
      "flows": {"default": "client_loopback"},
      "realms": [{"value": "cn", "label": "国内版"},
                 {"value": "intl", "label": "国际版"}],
      "callback": {"dynamic": true, "hosts": ["127.0.0.1"], "path": "/authorize"},
      "supports_code": false,
      "cookie_import": false,
      "key_import": false
    },
    {
      "name": "autoclaw",
      "flows": {"cn": "sms", "global": "client_loopback"},
      "callback": {"dynamic": false, "ports": [18432, 19654, 19723, 53699],
                   "hosts": ["localhost"], "path_prefix": "/auth/callback-"}
    },
    {
      "name": "tabbit",
      "flows": {"default": "web_paste"},
      "realms": [],
      "callback": null
    }
  ]
}
```

`client.min_version` 是**客户端版本闸门**：manifest 里出现客户端还看不懂的字段时
上调它，旧客户端会收到明确的「请下载最新版」而不是静默按旧理解解析。客户端
读不出自己版本号时**不拦**（宁可某个平台的按钮不对，也不要把用户锁死）。

其余字段（上面例子只列了常用的几个）：

| 字段 | 用途 |
|---|---|
| `homepage` | 平台主页（给客户端做「打开官网」这类入口用；当前客户端不读它） |
| `supports_code` / `supports_send_code` | 是否支持「提交验证码」/「发验证码」（扫码后绑手机号走这条） |
| `import_fields` | 手工导入时适配器认识的字段名（`key` / `cookie` / `jwt_token` …）。**多于一个时客户端分项填写**（面板那边也是分开几个框）：只给一个框的话，用户粘 API Key 会被当成 Cookie 送上去，服务端只回一句「需要提供 X 的 API Key 或网页 Cookie」，用户看不出是自己填错了地方 |

`flows` 的取值：

| 值 | 客户端行为 |
|---|---|
| `client_loopback` | 打开授权页；按 `callback_url`（随机端口）或 manifest 的固定端口在本机监听；把原始回调交回面板 |
| `server_relay` | 只打开授权页；服务端已经能把回调中继回来（没装登录器时的兜底） |
| `web_paste` | 打开登录页；用户登录后把**整段 Cookie / 会话 JSON** 粘回来（Tabbit / Discovery / 豆包） |
| `device_code` | 打开授权页；若轮询结果里带 `user_code` 就显示出来，等用户授权（Qoder / Kilo / Cline / MiniMax） |
| `qr` / `sms` | 展示二维码 / 收短信验证码，再轮询（WorkBuddy 的二维码在**授权页里**，`start` 给的是空 `qr` + 非空 `url`，客户端只打开浏览器） |
| `cookie` / `key` | 粘贴整段 Cookie 或裸凭据，走 `POST /accounts/import` |
| `unsupported` | 界面上禁用，提示回面板操作 |

`flows` 是**按区域**给的表（`{"default": …}` 或 `{"cn": …, "global": …}`）：同一
个平台在不同区域可能是完全不同的登录方式（AutoClaw 国内是短信、国际是 OAuth
回环）。客户端先按选中的区域取，取不到再退到 `default`。

### `callback.mode`：端口由谁决定

`flows` 说「怎么登录」，`callback.mode` 说「回调端口谁说了算」。两者正交：

| `mode` | 客户端行为 | 平台 |
|---|---|---|
| `server_assigns` | 读 `login/start` 返回的 `callback_url`，照那个端口在本机监听 | Trae / Accio / CodeArts |
| `fixed_ports` | 逐个占 `callback.ports` 里的白名单端口（只有一个会收到回调） | AutoClaw 国际 |
| `client_chooses` | 先在本机占一个空闲端口，把端口号作为 `callback_port` 传给 `login/start` | DevEco |

`client_chooses` 是 DevEco 的关键：它的授权页把 `port` 写死在 URL 里
（`apply?port=<端口>&appid=1009&code=<secret>`），回调是**表单 POST**，
地址栏里没有任何可粘贴的参数。客户端自己占端口之后，浏览器登录完成就直接
POST 到用户电脑上，不必经面板中继改写华为页面——这条链路对上游页面零依赖，
上游换模板也打不坏它。

没传 `callback_port` 时服务端照旧绑端口 / 给中继入口（`flows` 声明为
`server_relay`）：**旧客户端不认这个字段，行为完全不变**。所以加这个能力
不需要上调 `client.min_version`。

`callback` 的其余字段：`hosts`（回调主机白名单）、`path`（精确路径，如
`/authorize`）、`path_prefix`（前缀，AutoClaw 的 `/auth/callback-`）、
`method`（`POST` 表示回调带表单体，客户端要把请求体一起交回来）、
`min_port`（客户端可用的端口下限，低于它需要管理员权限）。

登录器按 `path` / `path_prefix` 过滤杂音：浏览器会自动请求 `favicon`，
端口扫描器也会乱连，而「收一个就停」的一次性设计经不起杂音——路径不对的
请求按 404 回掉，不算命中。只接受 GET / POST；DevEco 的回调若被上游写到
`/`，也只在**带非空表单体的 POST** 时放行，普通 GET `/` 不会吃掉一次性回调。

### `local_import`：从用户电脑读文件

有些凭据**只存在于用户电脑上**，而且不一定是可粘贴的明文：DevEco 官方 CLI
（`devecocli auth login`）把 jwtToken 存成 AES-256-GCM 信封
（`token.enc` + `token.dek` + `keys/kek-vN.bin`）；Trae 的 `storage.json` 是
iCube 信封；DuMate 的 Cookie 是 AES-256-GCM（配 `.cookie-key`）；Raccoon /
Loomy 的 `auth.json` / `auth-session.json` 与 Qoder CLI 的账号文件各有自己的
形状；**豆包桌面端（DoubaoWork）的 Cookie 库是 Chromium 的 DPAPI + AES-256-GCM**。
manifest 的 `local_import` 给出清单，客户端只负责按路径读成 base64：

```jsonc
"local_import": {
  "endpoint": "/api/login-client/accounts/import-local",
  "files": [
    {"name": "token.enc", "path": "~/.config/deveco-cli/token.enc",
     "env": "DEVECO_CLI_DATA_DIR"},
    {"name": "token.dek", "path": "~/.config/deveco-cli/token.dek",
     "env": "DEVECO_CLI_DATA_DIR"},
    {"name": "kek-v1.bin", "path": "~/.local/share/deveco-cli/keys/kek-v1.bin"},
    {"name": "kek-v1.bin", "path": "", "env": "DEVECO_CODE_AUTH_DIR",
     "subdir": "keys"},
    {"name": "auth-session.json",
     "path": "C:/Users/Public/Loomy/*/userData/auth-session.json"}
  ]
}
```

契约与客户端行为：

1. **客户端不理解加密。** 它只读文件、转 base64；解密、字段提取、换发
   accessToken 全在适配器里。信封换版本只发服务端，不必重发 exe。
   `local_import.endpoint` 由 manifest 下发（老服务端缺这个字段时客户端
   回退到 `/api/login-client/accounts/import-local`），客户端不写死导入路由。
2. **同一个 `name` 可以有多份候选**（CLI 与 IDE 插件各存一份，`kek-v1..v3`
   里只有一份是真的；双区 / 多用户也可能各有一份）。客户端把找到的都发
   上来，服务端按名字分组、挨个试。`name` 是**服务端约定的键**，不一定
   等于磁盘上的文件名——区域可以编进名字（如 `trae-jwt-token-cn`、
   `cn.user`），客户端只原样回传 `name`。
3. **`env` 是路径覆盖**：用户机器上设了那个环境变量时改读
   `<env 值>[/<subdir>]/<name>`。`~` 由客户端展开成用户主目录，`%VAR%` 按
   本机环境变量展开。
4. **路径可以带通配符 `*` / `?`**：Loomy 的公共目录里有一段随用户 / 安装
   变化的 `<hash>`，Qoder 的 `user*` 要覆盖多个 profile 与 VPC 实例目录。
   客户端逐段展开通配符，把匹配到的每一份都读上来；单次最多 48 个文件、
   单文件 4 MB（超过上限的文件跳过，不让通配符误扫大文件拖垮上传；豆包的
   Chromium `Cookies` 是 SQLite 库，可能到几百 KB，所以上限放到 4 MB）。
5. **一次可能导入多个账号**（Trae 双区、Loomy 多用户、DuMate 历史 profile、
   同一机器多处安装）。服务端把全部有效凭据入库，路由返回第一个脱敏账号
   与计数字段。
6. **`dpapi` 段：机器绑定的主密钥由客户端解**（豆包桌面端）。Chromium 的
   Cookie 库是两层：`Local State` 里的主密钥用 **DPAPI** 保护（只能在同一台
   机器、同一个用户下解），Cookie 本身用这个主密钥做 AES-256-GCM。服务端
   在远端时解不开 DPAPI，所以 manifest 额外声明：

   ```jsonc
   "local_import": {
     "files": [
       {"name": "Cookies", "path": "%LOCALAPPDATA%/DoubaoWork/User Data/Default/Network/Cookies", ...},
       {"name": "Local State", "path": "%LOCALAPPDATA%/DoubaoWork/User Data/Local State",
        "send": false}   // 只用来解主密钥，文件本身不上传
     ],
     "dpapi": [{"file": "Local State",
                "key_path": "os_crypt.encrypted_key", "out": "master-key"}]
   }
   ```

   客户端从 `Local State` 取出 `os_crypt.encrypted_key`（base64），剥掉
   `DPAPI` 前缀，用 `ProtectedData.Unprotect` 解出 32 字节主密钥，以
   `master-key` 的名字和 `Cookies` 一起上传；AES-256-GCM 解密与「哪些
   Cookie 算登录态」仍在服务端。这是客户端唯一做的加密动作，且只在
   manifest 声明了 `dpapi` 时触发——与浏览器走 CDP 读明文 Cookie 是同一类
   取舍（机器绑定的那一步只能在用户机器上做）。豆包客户端运行时**独占**
   `Cookies` 库，导入前必须完全退出（含托盘图标）。
7. **`exe_key` 段：字段密钥由本机官方客户端提供**（WorkBuddy 桌面端）。
   桌面端把 `accessToken` / `refreshToken` / `nickname` 存成 `$wbEncrypted`
   字段信封，字段密钥不落盘，只能通过运行已安装的客户端二进制（Electron
   的 node 模式）向它的原生绑定要：

   ```jsonc
   "local_import": {
     "files": [
       {"name": "workbuddy-desktop.info",
        "path": "%LOCALAPPDATA%/CodeBuddyExtension/Data/Public/auth/workbuddy-desktop.info"},
       {"name": "workbuddy-desktop-ai.info",
        "path": "%LOCALAPPDATA%/CodeBuddyExtension/Data/Public/auth/workbuddy-desktop-ai.info"}
     ],
     "exe_key": [{
       "name": "workbuddy-atrest-key.json",
       "binding": "electron_browser_workbuddy_storage",
       "env": "WORKBUDDY_APP_EXE",
       "paths": ["C:/Program Files/WorkBuddy/versions/*/WorkBuddy-app.exe", …]
     }]
   }
   ```

   客户端按 `paths`（`~` / `%VAR%` / `*` 照常展开；环境变量 `env` 可覆盖）
   找到本机客户端，以 `ELECTRON_RUN_AS_NODE=1` 运行并调用
   `process._linkedBinding(binding).loggerGet()`，把 stdout 的 JSON 密钥载荷
   以 `name` 发上去。装了多个版本时每个候选都发一份，服务端按信封里的
   `keyId` 挑出匹配的那把；**客户端不解析、不解密**，AES-256-GCM 与 AAD
   校验仍在服务端。本机没装客户端 / 没登录时导入会明确报错，不会退回明文。
   WorkBuddy 同时支持国内版与国际版文件（`workbuddy-desktop.info` /
   `workbuddy-desktop-ai.info`），同一 uid 在两处都有文件时服务端取最新的一份。

请求体只有文件名与内容，**不带路径**——路径是用户电脑上的私事，服务端既
读不到也不该信：

```http
POST /api/login-client/accounts/import-local
{"platform": "deveco",
 "files": [{"name": "token.enc", "data": "<base64>"}, …]}
→ {"platform": "deveco",
   "imported": {…第一个脱敏账号…},
   "imported_count": 1,
   "failed_count": 0}
```

`imported` 永远是一个脱敏账号（客户端只拿它显示名字），`imported_count` /
`failed_count` 告诉客户端这次一共导入了几个。单个候选解析失败只计入
`failed_count`（例如同一机器上的企业版账号），不影响其它账号导入；一个
都没导进来时回 400 与第一条失败原因。

`web_paste` 与 `client_loopback` 的区别只在收尾：前者等不到回调，用户的凭据在
浏览器 Cookie 里；后者是浏览器会跳到 `127.0.0.1` 的某个端口。两者都要求
**登录发生在用户自己的电脑上**——这也正是登录器存在的理由。

### `browser`：调起浏览器读 Cookie

`local_import` 管「文件在用户电脑上」，还有一类凭据在**用户浏览器的 Cookie 里**：
Tabbit / Discovery / 豆包 / 灵犀 / Coze 等网页登录平台。让用户手工复制整段
Cookie 又长又容易漏，所以 manifest 的 `browser` 声明「可以从浏览器自动读」：

```jsonc
"browser": {
  "url":     "https://web.tabbit.com/login",
  "domains": ["tabbit.com", "tabbit.ai"],
  "names":   ["token", "_token", "next-auth.session-token"]
}
```

字段含义与客户端行为：

1. **`url`** —— 登录页。`login/start` 返回的 `url`（带会话参数）优先，为空时
   用这里的值。
2. **`domains`** —— 只读这些域（含子域）的 Cookie，其它一律丢弃。域名与登录页
   属于**登录器契约**，集中在 `server/loginclient.py` 的 `_BROWSER` 表，值对应
   各平台 `constants.py`。
3. **`names`** —— 登录态 Cookie 名。客户端只拿它判断「登录完成没有」，不解析
   内容——怎么把 Cookie 换成账号是服务端的事。

客户端做法是**调起用户本机浏览器**（Chrome / Edge / Brave，独立临时配置 +
`--remote-debugging-port`），用 CDP 的 `Storage.getCookies` 拿明文 Cookie：
浏览器自己解密，客户端不碰 DPAPI / AES-GCM / app-bound（`v20`），也就没有
「客户端解密」这条协议知识。取到后拼成 `Cookie:` 头（同名留更具体的、登录态
优先、按服务端 16KB 粘贴上限截断）提交：

- 正在 `web_paste` 会话里 → `SubmitCallback`（服务端按回调校验入库，报错更具体）；
- 其它形态 → `Import`，与手工粘贴同一条路。

设计约束：

- **`browser` 只在能收整段 Cookie 的平台登记**（`cookie_import` 或
  `import_fields` 含 `cookie`），否则客户端读到了也提交不上去；未登记的字段是
  `null`，客户端据此不显示「从浏览器登录」按钮。
- 客户端**不读浏览器 Cookie 库**（那条路要自带加密知识），也不理解域名列表之外
  的任何东西——清单只筛、不解释。
- Cookie 从头到尾不离开用户这台机器：调起的是本机浏览器，读的是本机 Cookie，
  提交是走 HTTPS 的账号导入接口。

「从浏览器登录」按钮在任何形态下都可用（不要求先点「开始登录」）：扫码 / 设备码
平台的用户也可以选这条路。`web_paste` 平台点「开始登录」后自动弹这个窗口。

设备码平台的 `user_code` **通常不在 `login/start` 的返回里**：Kilo / Cline / MiniMax
要等服务端后台线程拿到上游的设备信息才填得出真正的码（`start` 返回的是空串），
Qoder 甚至没有这个字段（它的授权页就是设备页本身）。客户端因此从**轮询结果**里
取它——只看 `start` 的话这个码永远显示不出来，用户会以为登录卡住了。

`flows` 未登记的适配器按能力兜底（能网页登录 → `server_relay`，能贴 Cookie →
`cookie`）。兜底刻意保守：猜错端口只会让用户白等，不如回面板。反过来说，凡是
「收整段 Cookie」的平台都必须显式登记成 `web_paste`：兜底成 `server_relay`
会让客户端去等服务端读用户电脑上的 Cookie，而那是永远等不到的。

### `login_client_visible`：面板看不见、登录器要能用

manifest 的可见性**不再等于**面板平台列表的可见性。两个能力位：

| 位 | 作用 |
|---|---|
| `ui_visible` | 出现在 `GET /api/platforms` 与面板账号页（默认 `True`） |
| `login_client_visible` | 出现在登录器 manifest 与 `/login/*`、`/accounts/import` 转发（默认 `False`） |

任一为真即「登录器可见」。唯一的例子是 **WorkBuddy**：它的账号活在上游
`workbuddy2api` 的池里，面板里没有账号页（`ui_visible = False`，也不参与
`workbuddy/<model>` 前缀路由），但用户仍然需要「加号」——登录器因此替它实现了
最小闭环：

1. **扫码登录**（`flows = qr`，分区 `cn` / `global`）。`login/start` 调
   `services/tencent.start_login(realm)` 拿授权页 `authUrl`，`qr` 留空——授权页
   自己带二维码 / 手机号登录，客户端见到空 `qr` + 非空 `url` 就打开默认浏览器，
   然后轮询 `login/poll`。轮询打通 `waiting`（等授权）、`ready`（拿到 token）、
   `expired` / `invalid`（会话过期）、`realm_mismatch`（发码与轮询的版本不一致）。
2. **落盘 + 热加载**。`ready` 后写 `auths/workbuddy-<uid>.json`（嵌套结构，复用
   `tencent.write_auth_file`：原子写、毫秒归一秒、保留旧 `device_token` /
   `proxy` / `weight` / `skip_tasks`），只在**新文件**时 `db.record_account_added`，
   再清「登录态失效」标记并 `reload.request_reload_or_restart`。**落盘失败不丢
   state**（与面板 `_save_and_finish` 同一条：目录权限修好后同一张码还能重试）。
3. **粘贴导入**（`key_import = True`）。整份账号 JSON 粘进「导入凭据」，嵌套
   `{"account": {…}, "auth": {…}}` 与扁平形状都认：必填 `uid` + `accessToken`，
   `expiresAt` 按毫秒归一、`expiresIn` 当**时长**（秒）、非法 / 负值直接报错。
   归一化口径与面板 `routers/accounts._uploaded_account` 一致。

4. **从本机导入**（`local_import`）：桌面端登录文件是 `$wbEncrypted` 字段
   信封，清单除登录文件外还带 `exe_key`——登录器在本机以 node 模式运行已
   安装的官方客户端（`versions/<ver>/WorkBuddy-app.exe`），把原生绑定
   `electron_browser_workbuddy_storage` 返回的密钥载荷发上来，服务端解密
   后写入上游 `auths/`。客户端必须在同一台机器上装好并登录过 WorkBuddy
   桌面端（支持国内版 + 国际版两个账号）。签到 / trial 仍归上游定时任务，
   登录器不重复做。

`login/start` 路由对同步 `login_start` 的调用发生在 uvicorn 的循环里，所以
WorkBuddy 适配器内部用 `_run_sync`（有循环就换工作线程）跑 `tencent` 的协程；
热加载再回投到 start 时记下的循环。这些都封装在适配器里，路由不需要知道。

## 客户端

`client/` 是一个 WinForms 程序（.NET Framework 4.x，Windows 自带运行时）：

```
client/
  build.ps1          # csc 编译成单文件 exe，产出 dist/TokenFarmLogin.exe + .sha256
  src/Program.cs     # 入口、TLS 1.2、未处理异常落盘
  src/Api.cs         # /api/login-client/* 薄封装
  src/CallbackServer.cs  # TcpListener 占端口、收 GET/POST 回调
  src/BrowserCookies.cs  # 调起本机浏览器 + 最小 CDP 客户端读明文 Cookie
  src/MainForm.cs    # 配对 / 平台列表 / 登录 / 轮询 / 导入
  src/Dialogs.cs     # 文本输入、分项导入、二维码与浏览器登录窗口
```

```powershell
# 构建（在仓库根目录）
powershell -ExecutionPolicy Bypass -File client\build.ps1
# 产物
client\dist\TokenFarmLogin.exe
client\dist\TokenFarmLogin.exe.sha256
```

使用流程：

1. 面板「设置 → 访问令牌」页的下半部分「本地登录器」里点「生成配对码」，
   把它抄下来（码只能用一次，10 分钟后失效）；
2. 打开 `TokenFarmLogin.exe`，填面板地址、本机名称、配对码 → 配对；
   （也可以在客户端里直接用面板的账号密码配对，密码用一次即弃、不写磁盘）
3. 选平台（分版本平台先选区域）→ 开始登录；
4. 按平台形态收尾：
   - 回调落在本机的（Trae / Accio / CodeArts / AutoClaw 国际站 / DevEco）登录器
     自动接住，不需要用户做任何事；DevEco 由登录器自己选端口，浏览器登录完成
     后直接 POST 到本机；
   - 设备码平台（Qoder / Kilo / Cline / MiniMax）会弹出设备码并复制到剪贴板；
   - **网页登录平台（Tabbit / Discovery / 豆包 / 灵犀 / Coze 等）会自动弹一个
     独立浏览器窗口**：在窗口里完成登录即可，登录器读到登录态 Cookie 自动收尾
     （也可以直接点「从浏览器登录」按钮走这条路，不点「开始登录」也行）；
   - **墨宝（MoBook）没有服务端网页登录**（`supports_web_login=False`）：走
     「导入凭据」（API Key / 整段网页 Cookie 分项填）、「从浏览器登录」（打开
     `mobook.me` 读 `_tk`，整段 Cookie 里同时带 `_uid` / `_oid`），或「从本机导入」
     （读桌面客户端登录态，**推荐**——能拿到 `dcg-` API Key，模型调用才走模型网关）；
   - 微信扫码转「绑手机号」（Loomy）时，登录器会接着收短信验证码；
5. 支持粘贴凭据的平台（灵犀 / ModelScope 等）也可以点「导入凭据」，粘贴整段
   Cookie 或账号 JSON；同时认两种凭据的（白鹿、墨宝、AStudio、Meoo、DevEco）会
   分项填写——API Key 和网页 Cookie 各一个框，填错地方服务端只会回一句看不懂的
   提示。网页登录平台（豆包 / 灵犀 / Tabbit 等）的「导入凭据」只是兜底：它**不
   联网校验**，Cookie 过期要等第一次对话才发现，能走「开始登录」就优先走那条。
6. 装了官方客户端 / CLI 的平台（DevEco、Trae、Raccoon、Loomy、DuMate、Qoder、豆包、墨宝、WorkBuddy）
   还有第三条路：点「从本机导入」，登录器按 manifest 的 `local_import` 读本机
   已保存的登录态，服务端解密后直接入库——不用手抄 token，也不用再登录一次
   网页。Qoder 这里只取 CLI 的登录态；桌面 App 的凭据由系统密钥保护，换一台
   机器解不开，仍请走设备码登录。墨宝的桌面端登录态（`dcg-` API Key + `botToken`
   + 网页 Cookie）都在明文 / DPAPI 可解范围内，推荐走这条以拿到能调模型网关的 Key。

设备令牌保存在 `%APPDATA%\token-farm-login\device.json`（**只存令牌，不存密码**）。
换机器或吊销后重新配对即可。

## 已知限制

- **回调端口被占用**：随机端口由服务端分配，重开一次登录会换端口；固定端口
  （AutoClaw）如果被本机其它程序占着，登录器会提示，可改用「粘贴回调」。
  DevEco 的端口由登录器自己选（内核分配），占不到时自动退回面板中继。
- **浏览器 Cookie 抓取要重新登录一次**：登录器打开的是**独立临时配置**的窗口，
  不共享你已登录的会话，所以要在窗口里再登录一遍；窗口顶部会有 Chrome 的
  「正在使用不受支持的调试端口」提示条，这是 CDP 的正常现象，不影响使用。
  嫌麻烦就一直用「粘贴 Cookie」，两条路并存。
- **短信类平台**：客户端只做「发码 / 输码」，风控（滑块）仍由用户在浏览器完成。
  验证码输错可以原地重输，不必重新发码；绑手机号时手机号被拒发也可以改号
  重试。手机号与验证码都只在这次登录里用，不落盘。
- **轮询失败**：偶发断网会继续重试（前两次与之后每 10 次写一条日志）；
  设备令牌失效（401）会清掉本机凭据并提示重新配对；会话在服务端已不存在
  （404 / 410）或连续 15 次轮询失败会结束本次登录，不再白等到超时。
- **浏览器窗口提前关闭**：启动期间关掉「浏览器登录」窗口会中止等待并清理
  临时配置与浏览器进程，不会在后台残留一个看不见的浏览器。
- **设备码平台的 `user_code` 只弹一次**：关闭弹窗后要重开一次登录才会重新显示
  （服务端会在下一次 `poll` 里带上同一个码，但客户端刻意不反复弹窗打扰用户）。
  码已经在剪贴板里了，粘贴即可。
- **`local_import` 依赖官方客户端已登录**：本机没登录过就没有凭据文件，登录器
  会列出它找过的路径，并提示改用「导入凭据」手贴。Chromium 系客户端（Tabbit /
  Coze / 豆包 / 墨宝）的 Cookie 库是 DPAPI + AES-256-GCM：登录器只在本机把
  `Local State` 里的主密钥用 DPAPI 解开（32 字节）作为派生文件上传，AES-GCM
  解密与 Cookie 语义仍在服务端——所以这些平台同样支持「从本机导入」，远程部署
  也不必同机。客户端正持有 Cookie 库时可能读到空库（回滚日志未落盘），先完全
  退出桌面客户端再导入最稳；只有网页 Cookie 的账号也能导入，但拿不到 `dcg-`
  API Key（模型调用会回落网页智能体会话）。
- **macOS / Linux**：客户端目前只做 Windows。跨平台的关键成本不在回调（任何
  语言都能占端口），而在 Cookie：Windows 现在靠「调起浏览器 + CDP」，跨到
  macOS / Linux 时同样的套路改改进程路径与 WS 客户端即可，不依赖 WebView2 /
  WKWebView / WebKitGTK 三套内嵌 API。真要内嵌时优先考虑 WebView2 / Electron
  或 MV3 扩展，本文件仍是同一套契约。

## 排障

| 现象 | 原因 / 处理 |
|---|---|
| 配对返回 403「配对码无效或已使用」 | 配对码一次性，且 10 分钟过期；回面板重新生成 |
| 配对返回 403「没有添加账号的权限」 | 用 admin / operator 账号配对，viewer 不能加号 |
| 配对返回 401「用户名或密码不对」 | 别重试同一组密码；确认账号本身能登录面板 |
| 配对返回 429 | 10 分钟内失败太多次，等窗口过去再试 |
| 一直「正在把回调交给面板…」后失败 | 服务端会话已过期（15 分钟）；重开一次登录 |
| 登录器提示端口占用 | 关掉占用该端口的程序，或重开登录换端口 |
| `401 缺少登录器令牌` | 客户端没配对或 `device.json` 被删；重新配对 |
| 设备码平台一直「等待授权」 | 设备码没在页面上输入；重开一次登录，码会自动复制到剪贴板 |
| 「从本机导入」说没找到文件 | 本机没登录过对应平台的官方客户端 / CLI；先在本机登录一次，或改用「导入凭据」手贴 token |
| 「从本机导入」说解不开 / 没有可导入的登录态 | 凭据文件被换过（换机 / 重装客户端）；重新在本机登录一次 |
| 「从浏览器登录」说没找到 Chrome / Edge / Brave | 本机没有这三者之一；安装其一，或改用「粘贴 Cookie」 |
| 「从浏览器登录」打开了窗口但一直「等待登录」 | 确认是在**那个独立窗口**里登录，不是自己常用的浏览器；临时配置里没有已登录的会话 |
| 「从浏览器登录」报「调试端口没有就绪」 | 端口被瞬时占用或安全软件拦截；重新点一次「从浏览器登录」 |
| 「粘贴 Cookie」提示没找到登录态字段（豆包） | 要的是整段 Cookie，且必须含 `sessionid` / `sid_tt` / `session_tt` 之一；只复制 `ttwid` / `s_v_web_id` 这类设备指纹不算登录（打开过网页就会有值） |
| 「导入凭据」提示只给 `_tk` 不够（墨宝） | 墨宝签到 / 任务按整段 Cookie 鉴权：`_tk` 与 `_uid` 必须一起（`_uid` 是签名里的 `_userId`）。用「从浏览器登录」会自动带全；手贴时从同一份 Cookie 里整段拷 |
| 提示「面板要求登录器版本不低于 …」 | 服务端已经用上新字段了，旧客户端按旧理解解析只会「点了没反应」；到发布页下载最新的 `TokenFarmLogin.exe` |