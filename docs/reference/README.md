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
| `trae-ref.txt` | `server/platforms/trae/` | `trae2api-hub`（基线在 `refs.json` 的 `sources.trae`） |
| `qoder-ref.txt` | `server/platforms/qoder/` | Qoder 源码副本与本地补丁 |
| `loomy-ref.txt` | `server/platforms/loomy/` | 讯飞星火 Loomy |
| `dumate-ref.txt` | `server/platforms/dumate/` | 百度 DuMate |
| `minimax-ref.txt` | `server/platforms/minimax/` | MiniMax Code |
| `discovery-ref.txt` | `server/platforms/discovery/` | Intern TokenPlan |
| `inkstone-ref.txt` | `server/platforms/discovery/` | 书生·端砚控制台（墨点 / 签到） |
| `kilo-ref.txt` | `server/platforms/kilo/` | Kilo 官方客户端 |
| `cline-ref.txt` | `server/platforms/cline/` | Cline |
| `doubao-ref.txt` | `server/platforms/doubao/` | 豆包 |
| `lingxi-ref.txt` | `server/platforms/lingxi/` | WPS 灵犀 |
| `raccoon-ref.txt` | `server/platforms/raccoon/` | 商汤小浣熊 |
| `codearts-ref.txt` | `server/platforms/codearts/` | 华为云 CodeArts |
| `deveco-ref.txt` | `server/platforms/deveco/` | 华为 DevEco Code |
| `autoclaw-ref.txt` | `server/platforms/autoclaw/` | AutoClaw（智谱 / Z.ai） |
| `accio-ref.txt` | `server/platforms/accio/` | Accio（阿里国际站） |
| `runable-ref.txt` | `server/platforms/runable/` | Runable |
| `bailu-ref.txt` | `server/platforms/bailu/` | 白鹿 BAILU |
| `mobook-ref.txt` | `server/platforms/mobook/` | 墨宝 MoBook |
| `tabbit-ref.txt` | `server/platforms/tabbit/` | Tabbit |
| `astudio-ref.txt` | `server/platforms/astudio/` | 讯飞星辰 AStudio |
| `meoo-ref.txt` | `server/platforms/meoo/` | 秒悟 Meoo |
| `lobsterai-ref.txt` | `server/platforms/lobsterai/` | LobsterAI（网易有道龙虾） |
| `quwork-ref.txt` | `server/platforms/quwork/` | QuWork（qurvis）：`magpie-quwork` / `dsh-connect-quwork` |
| `officeace-ref.txt` | `server/platforms/officeace/` | 华为云果办 OfficeAce：`magpie-officeace` / `dsh-connect-officeAce` / `OfficeAce-Daily` / `magpie-officeace-plugin` / `magpie-officeace-aksk` |
| `ccode-ref.txt` | `server/platforms/ccode/` | CCode（ccode.si）：`aqiu817/magpie-ccode` / `top728272-oss/magpie-ccode` |
| `dtmaas-ref.txt` | `server/platforms/dtmaas/` | 蚂蚁数科 DTMaaS：`magpie-dtmaas-auth` / `dsh-antdigital-credits` / `magpie-maas-antdigital` |
| `workbuddy-panel-ref.txt` | 面板上游 `workbuddy-manager` | 协议事实与有意偏离 |

## 约定

- **状态只在 `refs.json`**：每个来源的 `anchor`（最后一次真正取到内容的提交）、
  `checked`（最后一次核对过的 HEAD）、`repo` / `branch` / `watch` / `tests` 都在
  那里；`*-ref.txt` 只写**协议事实**、**有意偏离**与**未同步评估**（见下条），
  不写批次流水、不写散文锚点。
- **历史交给 git**：逐批说明不另存，`git log -p docs/reference/<file>-ref.txt` 就是流水。
- **未同步的怎么记**：`*-ref.txt` 里可以留「候选（记录理由，留待后续）」与
  「未同步评估（注明参考仓 + `checked`）」——只写**协议事实 + 这次为什么不取**，
  方便下次接着判断；要推进的条目和优先级仍以 `docs/upstream-sync-misakano.md`
  （`M-` / `B-` / `D-`）和 `docs/upstream-sync-baseline-gaps.md`（`G-`）为准。
  某项落地后，把 `*-ref.txt` 里那条改成「已落地：<落点模块> + 回归用例」，
  不另开批次流水。
- **参考源只作协议事实来源**：本仓库不 fork、不共享历史、不 vendor 源码
  （`qoder` 例外——`server/platforms/qoder/_vendor/` 是源码副本，按
  `tools/vendor_qoder.py` 整目录升级）。
- **升级流程**：`python dev/refs_status.py status <来源>` 看参考仓新提交 →
  改本仓库对应适配层 → 跑 `refs.json` 里 `tests` 列的用例 →
  `python dev/refs_status.py mark <来源>` 推进锚点。
