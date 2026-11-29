# 平台协议参考笔记

这里放每个平台适配层的**协议事实来源与取舍记录**：参考仓库 / 官方客户端的已核对
基线、端点与字段形状、签名与设备指纹、以及哪些改动「有意不跟」。

这些文件是维护者用的工作笔记，不是用户文档：

- 不属于部署脚本，所以从 `deploy/` 移到了这里；
- 不在发布包白名单里，**不会随 Release 分发**（见
  `.github/workflows/release.yml` 的 `docs-pack` 段）；
- 代码里的注释与 `docs/*.md` 直接引用本目录，改文件名时记得一起改。

| 文件 | 对应适配层 | 参考源 |
|---|---|---|
| `trae-ref.txt` | `server/platforms/trae/` | `trae2api-hub`（同时是 `deploy/sync-upstream.*` 的基线锁） |
| `qoder-ref.txt` | `server/platforms/qoder/` | Qoder 源码副本与本地补丁 |
| `loomy-ref.txt` | `server/platforms/loomy/` | 讯飞星火 Loomy |
| `dumate-ref.txt` | `server/platforms/dumate/` | 百度 DuMate |
| `minimax-ref.txt` | `server/platforms/minimax/` | MiniMax Code |
| `discovery-ref.txt` | `server/platforms/discovery/` | Intern TokenPlan |
| `kilo-ref.txt` | `server/platforms/kilo/` | Kilo 官方客户端 |
| `cline-ref.txt` | `server/platforms/cline/` | Cline |
| `doubao-ref.txt` | `server/platforms/doubao/` | 豆包 |
| `lingxi-ref.txt` | `server/platforms/lingxi/` | WPS 灵犀 |
| `raccoon-ref.txt` | `server/platforms/raccoon/` | 商汤小浣熊 |
| `codearts-ref.txt` | `server/platforms/codearts/` | 华为云 CodeArts |
| `autoclaw-ref.txt` | `server/platforms/autoclaw/` | AutoClaw（智谱 / Z.ai） |
| `accio-ref.txt` | `server/platforms/accio/` | Accio（阿里国际站） |
| `workbuddy-panel-ref.txt` | 面板上游 `workbuddy-manager` | 逐批同步记录与取舍 |

## 约定

- **一次同步写一段**：记录本次核对到的基线（提交号）与取了什么、没取什么及原因。
- **未核对的提交号不要提前写进来**，避免把「没看过」当成「已核对」。
- 升级流程：对照参考源 diff → 改本仓库对应适配层 → 补
  `server/tests/test_platform_<平台>_adapter.py` → 再更新本目录里的锚点与差异说明。
