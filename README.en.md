> **token-farm** — this repository is a multi-platform fork of [workbuddy-manager](https://github.com/ithtelab/workbuddy-manager): every WorkBuddy capability is kept, plus the **Trae** platform (account import / check-in / models / `traecn/` and `traecom/` regional routing, with legacy `trae/` compatibility), the **Qoder** platform (CN / international, protocol layer embedded, `qodercn/` and `qodercom/` regional routing, with legacy `qoder/` compatibility), the **Loomy** platform (iFlytek Spark, single region, `loomy/` routing), the **DuMate** platform (Baidu, QR login / web cookie credentials, `dumate/` routing), the **MiniMax Code** platform (CN / international, OAuth device-code login, `minimaxcn/` and `minimaxcom/` regional routing, with legacy `minimax/` compatibility), the **Discovery** platform (Intern TokenPlan / Intern InkStone, API-key pool plus a console token for ink-credit balance and the monthly free-credit check-in, `discovery/` routing), the **Kilo** platform (device-auth login, `kilo/` routing), the **Cline** platform (WorkOS device-code login, `cline/` routing), the **Doubao** platform (web-cookie credentials imported from a capture, `doubao/` routing), the **WPS Lingxi** platform (web-cookie `wps_sid` credentials over the desktop app's private protocol, `lingxi/` routing), the **SenseTime Raccoon** platform (JWT access plus one-time refresh tokens over standard OpenAI Chat Completions, `raccoon/` routing), the **Huawei Cloud CodeArts** platform (Huawei Cloud OAuth2 PKCE sign-in, STS temporary AK/SK plus DPoP, `codearts/` routing), the **AutoClaw** platform (Zhipu / Z.ai, CN SMS and international OAuth with one-time refresh tokens, `autoclawcn/` and `autoclawcom/` regional routing, with legacy `autoclaw/` compatibility), the **Accio** platform (Alibaba.com AI e-commerce workspace, CN / international sites, OAuth 2.0 + PKCE sign-in, `acciocn/` and `acciocom/` regional routing, with legacy `accio/` compatibility and no check-in), the **Runable** platform (runable.com web-session token, custom SSE over a flattened prompt, `runable/` routing, only three free Claude models, no check-in and no credits endpoint), the **BAILU** platform (API key plus portal cookie, `bailu/` routing, check-in reports human-verification truthfully), the **MoBook** platform (API key plus web cookie, `mobook/` routing), the **Tabbit** platform (`token` cookie, custom three-step SSE, `tabbit/` routing, credits are a periodic usage percentage only), the **iFlytek Astron Studio (AStudio)** platform (model credential plus web cookie, OpenAI Responses, `astudio/` routing, check-in judged by the daily-login grant ledger) and the **Meoo** platform (personal AK plus project AK plus optional web cookie, OpenAI-compatible gateway, `meoo/` routing, check-in needs the web cookie) and the **Coze** platform (Coze desktop app / Coze Claw by Volcano Engine, branded "TRAE Lite" since 1.1.54, whole `.coze.cn` cookie, three-step polling chat, `coze/` routing, daily-login credits check-in), the **Huawei DevEco Code** platform (AI coding backend built into DevEco Studio, `accessToken` + `jwtToken`, Huawei OAuth loopback sign-in plus one-click import from the local official CLI, OpenAI-compatible SSE, `deveco/` routing, no check-in and no credits endpoint), the **ModelScope** platform (modelscope.cn / modelscope.ai, an `ms-...` access token or whole web cookie, with automatic token creation/reuse from the cookie, `modelscopecn/` and `modelscopeai/` regional routing keeping legacy `modelscope/` and `modelscopecom/` compatibility, OpenAI-compatible chat billed per call in magic credits, check-in confirmed against the transaction ledger), the **LobsterAI** platform (NetEase Youdao Lobster, OAuth code plus loopback sign-in, stream-only OpenAI Chat Completions, `lobsterai/` routing, daily check-in and credits), the **QuWork** platform (qurvis; a model credential `llmToken` plus a platform token, two separate bases, OpenAI-compatible chat through `llm.quwork.cn/v1`, `quwork/` routing, phone + SMS-code sign-in, automatic platform-token refresh, credits and check-in confirmed by re-reading platform state), the **Huawei Cloud OfficeAce** platform (OfficeClaw / AgentArts; a non-expiring model-gateway `Basic` credential plus subscription-side STS credentials, three separate domains, `V11-HMAC-SHA256` signing on the subscription surface, Huawei Cloud OAuth2 PKCE + DPoP sign-in with cloud-side state polling, one-time `refresh_token` rotation persisted before use, idempotent check-in, and a catalog that only lists the 7 of 37 models that actually work, `officeace/` routing), the **Ant Digital DTMaaS** platform (Ant Digital MaaS; an API key for OpenAI-compatible chat and the model catalog, a console cookie plus `tenantId` for the Credits balance and package expiry, an API key alone still chats, an expired console cookie never affects chat, the catalog tags limited-time free models, detects vision and filters non-chat models, and Ling streams missing `[DONE]` get a terminal frame; `dtmaas/` routing, no check-in and no web sign-in), the **CCode** platform (ccode.si; a single API key created at `app.ccode.si/keys` is the only credential, and OpenAI-compatible clients call `ccode/<model>`; chat requests carry the official client headers and a prepended CCode system opening, a free-plan rejection outside the official app returns a clear upgrade hint while other errors pass through unchanged; the catalog keeps `-free` models and falls back to a bundled snapshot when empty; USD 5-hour / weekly / monthly quota pools, paid balance and 30-day usage; no check-in, web login or cookie flow) and a platforms page. Project layout, reference sync and one-command deployment live in **[TOKEN-FARM.md](TOKEN-FARM.md)**; what follows is the upstream documentation (brand, download source and installer names are this repository's), and the upstream Go source is maintained in this repository under `upstream/`.

<div align="center">

# token-farm

**Management console for Tencent CodeBuddy account pools · OpenAI-compatible gateway**

A web console for [`workbuddy2api`](https://github.com/Sliverkiss/workbuddy2api): QR onboarding, scheduled check-in and keep-alive, per-group key distribution, IP and model allowlists, request logs and usage stats; the upstream source ships inside the release package (MIT) — see the [deployment guide](deploy/README.md#〇上游源码从哪来随发布包分发) for migration.

![Next.js](https://img.shields.io/badge/Next.js-15-000000?logo=nextdotjs&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-22c55e)

[![Release](https://img.shields.io/github/v/release/zcvic/token-farm?color=22c55e&label=Release)](https://github.com/zcvic/token-farm/releases)
[![Changelog](https://img.shields.io/badge/Changelog-CHANGELOG-blue)](CHANGELOG.md)
[![Issues](https://img.shields.io/github/issues/zcvic/token-farm?color=f59e0b&label=Issues)](https://github.com/zcvic/token-farm/issues)
[![Stars](https://img.shields.io/github/stars/zcvic/token-farm?color=f5c542&label=Stars)](https://github.com/zcvic/token-farm)

**English** · [简体中文](README.md)

<p align="center">
  <strong>⚠️ Intended use:</strong> this project is only for managing accounts that <strong>you or your family members have voluntarily authorized</strong>. Bulk registration, account trading, registration-on-behalf, SMS-code farming, account theft, bypassing platform risk controls, resale, or any for-profit use are prohibited. By using this project you agree to the <a href="#intended-use--disclaimer">full disclaimer</a>.
</p>

<img src="docs/images/dashboard.png" alt="token-farm dashboard" width="100%" />

**Interface preview**

</div>

<p align="center">
  Repository: <a href="https://github.com/zcvic/token-farm">github.com/zcvic/token-farm</a> — issues and pull requests are welcome.
  If this project is useful to you, a <a href="https://github.com/zcvic/token-farm">star</a> is appreciated.
</p>

---

## What is this

`workbuddy2api` (its original repository has been deleted by its author) wraps a Tencent CodeBuddy
account pool into an OpenAI-compatible API (written in Go). Its capabilities are complete,
but they are command-line only: adding an account means running a script, checking status
means `curl /status`, and handing out API keys has no interface at all.

This project fills that gap — a web console you can safely run on the public internet:

| What you used to do | What you do now |
|---|---|
| Run `login.sh` on the server to scan a QR code | Click "Add account", scan, and it is checked in and managed automatically |
| `curl /status` to see which account is down | Dashboard shows health, cooldown and token expiry in real time |
| Hand-edit `config.json` for check-in / concurrency | Visual settings with toggles and number inputs |
| Every downstream client shares one global key | Issue multiple keys, each with its own quota, IP and model allowlist |
| No idea who consumed how much | Every call is logged: model, tokens, latency, source IP |
| No IP protection at all | Inbound allow/deny lists plus per-key IP limits and allowlists |

> **Not a single line of workbuddy2api is modified.** Account rotation, concurrency and
> circuit breaking stay its job; this project is a separate console and gateway.

**How this relates to workbuddy2api**: this project is the **visual companion** to it —
it makes a capable upstream gateway visible and manageable. The two fit together naturally:

- **The upstream provides the capabilities, the panel presents them**: account scheduling,
  token refresh and circuit breaking are workbuddy2api's job; the panel visualises those
  capabilities and adds the operational side — key distribution, IP control, usage stats
- **We learn from each other and evolve together**: when the upstream gains a capability
  this project follows, and operational needs discovered on the panel side feed back to the
  upstream. The upstream lists this project among its "community front-end panels", and we
  hope to make that ecosystem better together
- **The upstream stays focused on its core**: the panel does not ask the upstream to change
  code for it, so the upstream can stay lean

Contributions are welcome: both panel and upstream-source issues and ideas belong in
[this repository](https://github.com/zcvic/token-farm/issues) — the original
upstream repo is gone, and its source is now maintained here.

---

## Highlights

### Accounts

- **QR onboarding** — WeChat / QQ scan-to-authorize, then daily check-in, auth file write and upstream reload
- **Token monitoring** — expiry bars with warnings, one-click renewal, connectivity probe, manual check-in
- **Account groups** — several pools side by side; lists, check-in and keys stay per-group
- **Credits & expiry** — live balance, graded colouring, countdown for soon-to-expire credits
- **Task history** — check-in / travel / activity / keep-alive results and credit flow, paged
- **Local login client** — on a remote deployment, platform login callbacks land on a small
  Windows tool running on your own PC and are handed back to the panel
  (see [local login client](docs/local-login-client.md))

### Gateway (`/v1`)

- **OpenAI compatible** — standard SDKs connect directly; streaming and non-streaming
- **Key distribution** — per-key realm, expiry, IP count, IP / model allowlists and quota
- **Model aliases** — map the names your downstream uses onto the real models
- **Model centre** — every usable model on one page: context, max output, thinking tiers
- **Full audit trail** — key, IP, model, status, TTFB, billing and cache hits per call
- **Web search passthrough** — the same key also calls `POST /v1/tools/search`; search calls go through the same logs and group isolation (see [Web search passthrough](docs/web-search-passthrough.md))

### Visual settings

- **Scheduled tasks** — check-in / travel / activity / keep-alive, each with its own switch and time
- **Multiple upstreams** — configure several instances, each with its own address and `api_key`
- **Security** — inbound IP allow / deny lists (CIDR), audit log, separate session and API tokens
- **Updates & backup** — one-click update (checksum-verified), off-site PostgreSQL backup
- **Five locales** — Simplified / Traditional Chinese, English, Japanese, Korean

The exhaustive list (with detail per item) lives in [the full feature list](docs/features.md).

---

## Screenshots

<img src="docs/images/accounts.png" alt="Accounts" width="100%" />

Accounts: group switcher, availability tiers, credits and expiry

<img src="docs/images/keys.png" alt="API keys" width="100%" />

Keys: realm, quota, IP and model allowlists

<img src="docs/images/stats.png" alt="Usage stats" width="100%" />

Usage: daily / hourly, failures and latency

<img src="docs/images/logs.png" alt="Request logs" width="100%" />

Request logs: model, status, TTFB and billing per call

More screenshots: [full gallery](docs/screenshots.md).

---

## Official download source

**We recommend downloading from this repository's [Releases](https://github.com/zcvic/token-farm/releases).** Each release note lists a sha256 for every artifact, and the updater verifies it. Packages obtained elsewhere cannot be verified through that chain, so judge the source yourself — and **never disable the digest check** (`WB_SKIP_SIGNATURE=1`, etc.) to install one.

This project is open source under the MIT licence, and anyone may use, modify and redistribute it within that licence. Builds from other sources existing is expected; treat this repository's release notes and checksums as the reference.

---

## Quick start

You need a server that can run Docker (1 vCPU / 1 GB is enough). Pick one:

**① Docker (run the container yourself)**

```bash
docker run -d --name token-farm -p 7864:7864 -v /opt/token-farm/data:/app/data ghcr.io/zcvic/token-farm:latest
```

**② One-shot installer (dependencies, package, systemd)**

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/zcvic/token-farm/main/deploy/install.sh)
```

Then open `http://<your-server>:7864`; the initial admin password is printed in the first
startup log.

> The upstream source ships inside the release package, so a fresh install just works.
> Reverse proxy / HTTPS, port hardening, Windows (no Docker) and local development are
> covered in the [deployment guide](deploy/README.md) and
> [development notes](docs/development.md).

---

## Usage

Three steps in daily use: **onboard accounts → hand out keys → point your downstream at
`/v1`**. How each step works, client snippets (OpenAI SDK, cc-switch, …) and the FAQ live
in [the usage guide](docs/usage.md).

---

## API reference

| Method | Path | Auth | Description |
|---|---|---|---|
| `POST` | `/v1/chat/completions` | gateway key | OpenAI-compatible chat (streaming / non-streaming) |
| `POST` | `/v2/chat/completions` | gateway key | Same as above (v2 path) |
| `POST` | `/v1/responses` `/responses` | gateway key | OpenAI Responses API compatible (streaming / non-streaming) |
| `POST` | `/v1/messages` | gateway key | Anthropic Messages API compatible (Claude Code, etc.) |
| `POST` | `/v1/messages/count_tokens` | gateway key | Rough input-token estimate (by character count) |
| `GET` | `/v1/models` | gateway key | Model list |
| `GET` | `/v1/capacity?model=` | gateway key | Accounts currently able to serve that model (capacity pre-check; makes no call) |
| `POST` | `/v1/tools/search` | gateway key | Web search passthrough (same key, see [docs/web-search-passthrough.md](docs/web-search-passthrough.md)) |
| `GET` | `/v1/usage` | gateway key | Self-check for one key: used / remaining quota, expiry, model scope (reads panel records; makes no call) |
| `GET` | `/healthz` | none | Liveness probe (includes upstream connectivity) |
| `GET` | `/api/me` | session | Current user |
| `POST` | `/api/login` `/api/logout` | none | Sign in / out |
| `GET` | `/api/accounts` | session | Account list |
| `GET` | `/api/accounts/credits-snapshot` | session / read-only token | Read-only snapshot of recorded credits (dashboards / reconciliation; never queries upstream) |
| `GET` | `/api/platforms/{name}/credits-snapshot` | session / read-only token | Same snapshot for Trae / Qoder accounts (also never queries upstream) |
| `POST` | `/api/auth/start` `/api/auth/poll` | admin | QR authorisation flow |
| `POST` | `/api/accounts/{file}/checkin` `/test` `/refresh` | admin | Check-in / probe / refresh |
| `DELETE` | `/api/accounts/{file}` | admin | Delete an account |
| `GET/POST/PATCH/DELETE` | `/api/keys[/{id}]` | session / admin | Key management (handed to downstream callers) |
| `GET/POST/PATCH/DELETE` | `/api/upstreams[/{id}]` | session (admin) | Multiple upstream endpoints (a key bound to one = account-pool group); `POST /api/upstreams/{id}/probe` checks connectivity |
| `GET/POST/PATCH/DELETE` | `/api/tokens[/{id}]` | session (admin) | Admin API tokens (for scripts / CI, see [docs/api-tokens.md](docs/api-tokens.md)) |
| `GET` | `/api/logs` `/api/stats/*` | session | Logs and usage |
| `GET/POST/DELETE` | `/api/security/*` | session / admin | IP rules and audit |
| `GET/POST` | `/api/settings/*` | session / admin | Upstream config, model mapping |
| `GET/POST` | `/api/settings/pg-sync*` | session (admin) | PostgreSQL off-site backup: config / test / migrate / restore |

Admin API details are available at `/docs` (Swagger UI) when enabled.

---

## Security

- Keys are shown once and stored as hashes; account credentials never reach the browser
- Inbound IP allow / deny lists (CIDR) plus per-key IP and model allowlists
- Every sensitive action is audited (who, when, what)
- One-click updates verify the published SHA-256 and file size before installing

Threat model and hardening notes: [security notes](docs/security-notes.md) and the
[security audit report](docs/SECURITY-AUDIT.md).

---

## Known limitations

- **No outbound IP pool**: only **inbound** IP control is implemented. Binding a dedicated
  egress IP / proxy per Tencent account would require proxy-pool support in the upstream Go
  service and is out of scope here.
- Request and response **bodies are not stored** — only metadata (model, status, tokens,
  latency, source), to protect privacy.
- Usage is aggregated per day × key × model; hourly granularity would require extending the
  `usage_daily` table.

---

## More docs

- [Usage guide](docs/usage.md) — the three steps and client integrations
- [Full feature list](docs/features.md) — every feature in detail
- [Screenshot gallery](docs/screenshots.md) — all screenshots
- [Development & architecture](docs/development.md) — local dev, architecture, layout
- [Security notes](docs/security-notes.md) — threat model and hardening
- [Deployment guide](deploy/README.md) — reverse proxy, HTTPS, Windows, updates
- [Account proxy routes](docs/account-proxy-routes.md) — per-account egress
- [Web search passthrough](docs/web-search-passthrough.md) — `POST /v1/tools/search` on the same key
- [API tokens](docs/api-tokens.md) — read-only tokens and scopes
- [Local login client](docs/local-login-client.md) — carry platform login callbacks back to the
  panel from a Windows PC
- [Page watchdog](docs/watchdog.md) — upstream page change detection, LLM triage, email / QQ / webhook alerts
- [Prometheus metrics](docs/metrics.md) — scrape config, metric semantics and auth
- [Qoder](docs/qoder.md) — CN / international editions, model prefixes and the built-in gateway
- [Loomy](docs/loomy.md) — iFlytek Spark accounts, points / check-in and the `loomy/` prefix
- [DuMate](docs/dumate.md) — Baidu DuMate cookie, QR login, growth tasks / lucky draw / invite codes
- [QQ notifications & open API](docs/qq-bot.md) — AstrBot integration, UMO, bot control boundaries

---

## Changelog & feedback

- **Changelog**: [CHANGELOG.md](CHANGELOG.md) — additions, fixes and changes per version
- **Releases**: [Releases](https://github.com/zcvic/token-farm/releases) — each
  version ships a deployable `.tar.gz` / `.zip` (with the built frontend); unpack and run
  `sudo bash deploy/install.sh`
- **Feedback**: [report a bug](https://github.com/zcvic/token-farm/issues/new?template=bug_report.yml) ·
  [request a feature](https://github.com/zcvic/token-farm/issues/new?template=feature_request.yml)

> Please include the version and error logs, and **remove any keys or tokens first**.
> For issues with the upstream workbuddy2api itself, use
> [this repository](https://github.com/zcvic/token-farm/issues) — the upstream
> source ships with our releases.

### Release process

Maintainers only need to push a tag:

```bash
git tag v1.0.1 && git push origin v1.0.1
```

CI builds the frontend, packages the artifacts, extracts the matching CHANGELOG section as
release notes, and creates a Release with the archives attached.

---

## Related projects

- [**sanguine886/workbuddy-sdk**](https://github.com/sanguine886/workbuddy-sdk) (Go, MIT) —
  a community-maintained Go client library covering both of this project's API surfaces:
  the control plane `/api/*` (accounts, keys, stats, logs, security, settings, users,
  updates) and the data plane `/v1/*` (Chat Completions / Responses / Anthropic
  Messages / Models). Handy for Go tooling — `go get` it instead of wiring HTTP and
  session auth by hand.

> A community project with **no code dependency on this repository**; please report
> issues to [its tracker](https://github.com/sanguine886/workbuddy-sdk/issues).

---

## Credits

- [**LINUX DO**](https://linux.do) — the community where this project is published and discussed
- [**linux-do/cdk**](https://github.com/linux-do/cdk) (MIT) — design tokens and floating
  dock component; this project's UI follows its visual language
- [**Sliverkiss/workbuddy2api**](https://github.com/Sliverkiss/workbuddy2api) — the account
  pool and OpenAI-compatible proxy underneath (MIT; its source is distributed with
  this project's releases)
- [**lbjlaq/Antigravity-Manager**](https://github.com/lbjlaq/Antigravity-Manager) — feature
  reference for the console

---

## Intended use & disclaimer

**This project exists to help individuals manage accounts they or their family members have voluntarily authorized. It is not designed for bulk operations or commercial gain.**

Permitted use:

- Managing Tencent CodeBuddy accounts that you own or that your family members have explicitly authorized you to manage;
- Learning, research and personal use on your own devices or private network.

Prohibited use:

- Bulk registration, registration-on-behalf, SMS-code farming, or buying, selling, renting or trading accounts;
- Account theft, credential stuffing, or bypassing identity verification, risk controls, regional restrictions or other platform security mechanisms;
- Charging for, reselling, lead-generating with, or otherwise monetizing this project or any derived service;
- Any use that violates Tencent's terms of service, applicable laws, or the rights of others.

You are responsible for confirming that your account authorization and use are lawful. Any account ban, data loss, service interruption or legal liability caused by abuse, misuse or violation of these boundaries is the user's responsibility; the authors and contributors are not responsible for your actions and provide no warranty of any kind.

This project is not affiliated with or endorsed by Tencent or CodeBuddy. Related trademarks belong to their respective owners. The project is provided "as is" under the [MIT](LICENSE) license.

---

## License

[MIT](LICENSE)
