# 本地登录器（Windows）

> 状态：**服务端契约、Windows 客户端与面板入口都已落地**。`GET /api/login-client/manifest`、
> 配对、设备令牌、登录转发与账号导入都在 `server/loginclient.py` 与
> `server/routers/login_client.py`；客户端源码在 `client/`；面板入口在
> 「设置 → 访问令牌」页的下半部分（生成配对码 + 设备列表）。
> Cookie 自动提取（WebView2）是下一批。

## 为什么需要它

本项目可以装在一台公网服务器上，但**平台登录的回调落在用户自己的电脑上**：

| 平台 | 回调地址 | 远程部署时的表现 |
|---|---|---|
| Trae | `http://127.0.0.1:<随机端口>/authorize` | 浏览器跳回用户本机，服务器上的监听收不到 |
| Accio | `http://127.0.0.1:<随机端口>/auth/callback` | 同上 |
| CodeArts | `http://127.0.0.1:<随机端口>/oauth/callback` | 同上 |
| AutoClaw（国际） | `http://localhost:<白名单端口>/auth/callback-<vendor>` | 同上 |
| DevEco | `http://localhost:<端口>/callback`（**POST 表单**） | 已由服务端中继解决，客户端只需要打开链接 |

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
| `server_relay` | 只打开授权页；服务端已经能把回调中继回来（DevEco） |
| `web_paste` | 打开登录页；用户登录后把**整段 Cookie / 会话 JSON** 粘回来（Tabbit / Discovery） |
| `device_code` | 打开授权页；若轮询结果里带 `user_code` 就显示出来，等用户授权（Qoder / Kilo / Cline / MiniMax） |
| `qr` / `sms` | 展示二维码 / 收短信验证码，再轮询 |
| `cookie` / `key` | 粘贴整段 Cookie 或裸凭据，走 `POST /accounts/import` |
| `unsupported` | 界面上禁用，提示回面板操作 |

`flows` 是**按区域**给的表（`{"default": …}` 或 `{"cn": …, "global": …}`）：同一
个平台在不同区域可能是完全不同的登录方式（AutoClaw 国内是短信、国际是 OAuth
回环）。客户端先按选中的区域取，取不到再退到 `default`。

`web_paste` 与 `client_loopback` 的区别只在收尾：前者等不到回调，用户的凭据在
浏览器 Cookie 里；后者是浏览器会跳到 `127.0.0.1` 的某个端口。两者都要求
**登录发生在用户自己的电脑上**——这也正是登录器存在的理由。

设备码平台的 `user_code` **通常不在 `login/start` 的返回里**：Kilo / Cline / MiniMax
要等服务端后台线程拿到上游的设备信息才填得出真正的码（`start` 返回的是空串），
Qoder 甚至没有这个字段（它的授权页就是设备页本身）。客户端因此从**轮询结果**里
取它——只看 `start` 的话这个码永远显示不出来，用户会以为登录卡住了。

`flows` 未登记的适配器按能力兜底（能网页登录 → `server_relay`，能贴 Cookie →
`cookie`）。兜底刻意保守：猜错端口只会让用户白等，不如回面板。反过来说，凡是
「收整段 Cookie」的平台都必须显式登记成 `web_paste`：兜底成 `server_relay`
会让客户端去等服务端读用户电脑上的 Cookie，而那是永远等不到的。

## 客户端

`client/` 是一个 WinForms 程序（.NET Framework 4.x，Windows 自带运行时）：

```
client/
  build.ps1          # csc 编译成单文件 exe，产出 dist/TokenFarmLogin.exe + .sha256
  src/Program.cs     # 入口、TLS 1.2
  src/Api.cs         # /api/login-client/* 薄封装
  src/CallbackServer.cs  # TcpListener 占端口、收 GET/POST 回调
  src/MainForm.cs    # 配对 / 平台列表 / 登录 / 轮询 / 导入
  src/Dialogs.cs     # 文本输入与二维码窗口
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
   - 回调落在本机的（Trae / Accio / CodeArts / AutoClaw 国际站）登录器自动
     接住，不需要用户做任何事；
   - 设备码平台（Qoder / Kilo / Cline / MiniMax）会弹出设备码并复制到剪贴板；
   - Tabbit / Discovery 登录后点「粘贴 Cookie」，把整段 Cookie 贴进来；
   - 微信扫码转「绑手机号」（Loomy）时，登录器会接着收短信验证码；
5. Cookie / Key 类平台（豆包、灵犀、ModelScope 等）点「导入凭据」，粘贴整段
   Cookie 或账号 JSON；同时认两种凭据的（白鹿、墨宝、AStudio、Meoo）会分项
   填写——API Key 和网页 Cookie 各一个框，填错地方服务端只会回一句看不懂的
   提示。

设备令牌保存在 `%APPDATA%\token-farm-login\device.json`（**只存令牌，不存密码**）。
换机器或吊销后重新配对即可。

## 已知限制

- **回调端口被占用**：随机端口由服务端分配，重开一次登录会换端口；固定端口
  （AutoClaw）如果被本机其它程序占着，登录器会提示，可改用「粘贴回调」。
- **Cookie 自动提取**：当前是手工粘贴。下一步用 WebView2 打开平台网页、用户
  登录完成后由 `CookieManager.GetCookiesAsync` 读取（含 HttpOnly），仍不自动
  点选、不碰人机验证。
- **短信类平台**：客户端只做「发码 / 输码」，风控（滑块）仍由用户在浏览器完成。
- **设备码平台的 `user_code` 只弹一次**：关闭弹窗后要重开一次登录才会重新显示
  （服务端会在下一次 `poll` 里带上同一个码，但客户端刻意不反复弹窗打扰用户）。
  码已经在剪贴板里了，粘贴即可。
- **macOS / Linux**：客户端目前只做 Windows。跨平台的关键成本不在回调（任何
  语言都能占端口），而在 Cookie：WebView2 / WKWebView / WebKitGTK 是三套 API。
  真要跨平台时优先考虑 Electron 或 MV3 扩展，本文件仍是同一套契约。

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
| 提示「面板要求登录器版本不低于 …」 | 服务端已经用上新字段了，旧客户端按旧理解解析只会「点了没反应」；到发布页下载最新的 `TokenFarmLogin.exe` |