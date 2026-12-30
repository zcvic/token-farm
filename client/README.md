# token-farm 本地登录器

远程部署的 token-farm 收不到平台登录的回调（浏览器跳回的是**你自己电脑**的
`127.0.0.1`）。这个 Windows 小程序在本机接住回调，再把原始回调交给面板——
平台协议、token 兑换与账号落盘仍然只在服务器上。

完整契约、manifest 字段、安全边界与排障见
[`docs/local-login-client.md`](../docs/local-login-client.md)。

## 构建

```powershell
# 在仓库根目录
powershell -ExecutionPolicy Bypass -File client\build.ps1
```

产物：

| 文件 | 说明 |
|---|---|
| `client\dist\TokenFarmLogin.exe` | 单文件客户端（.NET Framework 4.x，Windows 自带；约 50 KB） |
| `client\dist\TokenFarmLogin.exe.sha256` | 与发布页同口径的摘要，可 `certutil -hashfile TokenFarmLogin.exe SHA256` 核对 |

构建依赖只要 `.NET Framework 4.x` 的 `csc.exe`（Windows 自带），不装 SDK、
不需要 Node/Python/Go。发布作业会把 exe 与 `.sha256` 一起挂到 Release。

## 使用

1. 面板「设置 → 访问令牌」页的下半部分「本地登录器」里点「生成配对码」，
   抄下来（只能用一次，10 分钟失效）；也可以直接在客户端里用 admin / operator
   账号的用户名 + 密码配对；
2. 运行 `TokenFarmLogin.exe`，填面板地址、本机名称、配对码 → 配对；
3. 选平台（分版本平台先选区域）→ 开始登录 → 按平台的形态收尾：

   | 形态 | 平台 | 收尾动作 |
   |---|---|---|
   | 本机回调 | Trae / Accio / CodeArts / AutoClaw 国际站 / DevEco | 什么都不用做，登录器自动接住回调 |
   | 浏览器授权（服务端中继） | 没装登录器、或本机端口占不到时 | 什么都不用做，登录器轮询结果 |
   | 设备码 | Qoder / Kilo / Cline / MiniMax | 登录器弹出设备码（已复制到剪贴板） |
   | 扫码 | Loomy / DuMate | 登录器弹出二维码；微信若要绑手机号会接着收验证码 |
   | 扫码（授权页自带二维码） | WorkBuddy | 登录器打开腾讯授权页，页面里扫码 / 手机号登录即可；登录器只轮询结果 |
   | 网页登录 + 浏览器 Cookie | Tabbit / Discovery / 豆包 / 灵犀 / Coze / 墨宝 等 | 自动打开独立浏览器窗口，登录完成自动读 Cookie；也可点「从浏览器登录」 |
   | 网页 Cookie / 凭据 | 灵犀 / ModelScope / 豆包（兜底）/ WorkBuddy 等 | 点「导入凭据」粘贴整段 Cookie 或账号 JSON；这条路不联网校验，能走「开始登录」就优先走 |
   | 分项导入 | 白鹿、墨宝、AStudio、Meoo、DevEco | 每个字段一个框（DevEco 是 accessToken / jwtToken） |
   | 从本机导入 | DevEco / Trae / Raccoon / Loomy / DuMate / Qoder / 豆包 / 墨宝 / WorkBuddy | 直接读本机官方客户端 / CLI 已保存的登录态，不用手抄 token（Qoder 仅 CLI；豆包需先完全退出桌面客户端；墨宝推荐走这条以拿到 `dcg-` API Key；WorkBuddy 会运行一次已安装的客户端取字段密钥，国内版 / 国际版可各导一个；一次可导入多个账号） |

设备令牌存在 `%APPDATA%\token-farm-login\device.json`，**不存密码**。面板里可以
随时停用或删除这台设备。

## 边界

- 只做「占回调端口 + 提交凭据」，不实现任何平台协议；
- 设备令牌只能发起登录、提交回调、导入账号，读不到日志 / 密钥 / 设置；
- 浏览器 Cookie 抓取：调起**独立临时配置**的浏览器窗口，读明文 Cookie 只按
  manifest 下发的域名筛选；不读本机 Cookie 库、不解密任何东西；要重新登录一次；
- 「从本机导入」：按 manifest 的路径读文件转 base64；**例外是两处机器绑定的
  密钥**——豆包的 Chromium Cookie 库是 DPAPI + AES-256-GCM，DPAPI 只能在用户
  这台机器解，所以登录器只把 `Local State` 里的主密钥用 DPAPI 解开（32 字节），
  AES-GCM 解密与 Cookie 语义仍在服务端；WorkBuddy 的桌面端登录文件是
  `$wbEncrypted` 字段信封，字段密钥只能向本机官方客户端的原生绑定要，登录器
  以 node 模式运行一次客户端并把 stdout 的密钥载荷原样发上去，选钥与解密仍在
  服务端；
- 不自动点选页面、不碰人机验证；
- 目前只有 Windows 版（Cookie 读取走「调起浏览器 + CDP」，跨平台只是进程路径
  与 WebSocket 客户端的事，不依赖内嵌 WebView2）。