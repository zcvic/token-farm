export type Role = 'admin' | 'operator' | 'viewer';

export interface Me {
  username: string;
  role: Role;
}

export interface RefreshRisk {
  until: number; last_failure_at: number; failures: number;
  needs_review: boolean; retry_after_sec: number; paused: boolean;
}

export interface Account {
  /** 本面板记录的添加时间（Unix 秒）；旧账号/直接拷贝的文件可能未知。 */
  added_at?: number | null;
  refresh_risk?: RefreshRisk | null;
  proxy?: string;
  /**
   * 手写权重（issue #187）：上游选号的**乘数**，默认 1；0 = 未设置（等价 1）。
   * 写在上游 auth 文件顶层 `weight` 里 —— 上游刷新 token 时会保留它。
   */
  weight?: number;
  /**
   * 账号级「不参与定时任务」（issue #437）：写在上游 auth 文件顶层 `skip_tasks`。
   *
   * true = 账号**仍在号池里、照常参与转发**，但上游调度器的签到 / 保活 / 旅行 /
   * 活跃 / 开学季 / 夜猫子等任务逐号跳过它。与「临时停用」不同：后者会把账号
   * 摘出池子、连转发一起停掉。企业账号不支持签到（400/10001），用这个开关既
   * 不退池、也不再让任务白打上游。
   */
  skip_tasks?: boolean;
  /** 该令牌签发的总时长（秒）；后端从 JWT 解出，解不出为 null */
  ttl_seconds?: number | null;
  /** 令牌签发时间（秒）≈ 最近一次刷新时间；后端从 JWT iat 解出，解不出为 null */
  issued_at?: number | null;
  file: string;
  uid: string;
  nickname: string;
  enterprise_id: string;
  expires_at: number;
  is_expired: boolean;
  remain_seconds: number;
  /** 当前可花费积分余额（上游聚合套餐剩余额度），null 表示尚未同步 */
  credits?: number | null;
  /** 来自 workbuddy2api /status 的运行时字段，可能为空 */
  healthy?: boolean | null;
  disabled?: boolean | null;
  /** 被上游禁用时的原因（如 11140 request illegal 需重新登录）；空串表示未给出 */
  disabled_reason?: string | null;
  in_flight?: number | null;
  cooling?: boolean | null;
  /** 冷却剩余秒数（上游权威值：可能是上游明说的重置时刻，也可能是有界退避）；null = 未在冷却 */
  cool_remaining_sec?: number | null;
  /**
   * 被限流的模型清单（上游限额台账）。多模型限流时各模型的恢复时刻**不同**，
   * 账号级冷却时间不足以表达，故逐条列出。
   * 字段名照上游 /status 的 JSON：model / until / reset_at / reason。
   */
  /**
   * 本端给这个账号写的备注（issue #67）。按 uid 存在本端库里，不在上游账号文件里，
   * 所以临时停用（改文件名）不会丢。没有备注时是空串（不是缺字段）。
   */
  note?: string;
  /**
   * 今天成功签到的时刻（epoch 秒）；null / 缺省 = 今天还没签。
   *
   * 判定依据是本端签到记录（腾讯对「今天已签过」回 10001，我们照记成功），
   * 所以它同时代表「本面板签过」与「今天已签到」。界面据此把签到按钮变成
   * 已签到态，避免重复点击（详见 server/routers/accounts.py 的 `_today_start`）。
   */
  checkin_today?: number | null;
  rate_limited_models?: {
    model: string;
    /** 该模型的冷却截止（已被 soft_rate_max 截断） */
    until?: string;
    /** 上游明说的重置时刻（未截断）；无时间文案时缺省 */
    reset_at?: string;
    reason?: string;
  }[];
  success_count?: number | null;
  err_total?: number | null;
  breaker_fails?: number | null;
  /**
   * 连败降权截止（上游 issue #114，RFC3339 字符串）。在未来 = 正被降权。
   *
   * 为什么要有：上游把降权**计入 cooling**，所以「冷却中」里混着两类原因完全不同
   * 的情况——限流退避（等一会儿就好）与连败降权（这个号在持续失败）。不区分时
   * 用户看到「冷却中」无从判断该等还是该处理。
   */
  degrade_until?: string | null;
  /** 连续失败计数（降权进度：达阈值即降权，成功后清零） */
  consecutive_fails?: number | null;
  last_success?: string | null;
  last_used?: number | null;
  source: 'file' | 'pool';
  /**
   * 该账号是否出现在上游账号池里（`/status.accounts`）。
   *
   * 我们读的是 auths/ 目录下的文件，上游读的才是池——两者不总一致：上游
   * `LoadDir` 对解析失败的文件静默跳过（`Parse` 在 accessToken 为空时报错）。
   * 那种文件不在池里、永远选不中；若不标出来，界面会显示成「在线」，
   * 出现「面板全绿但调用报没有健康账号」的矛盾。
   */
  in_pool?: boolean;
  /**
   * 本次没取到上游状态（`/status` 里 `connected: false`）——运行时字段全部未知。
   *
   * 与 `in_pool: false` 是**两回事**：前者是「看不到上游」，后者是「上游明确没
   * 加载它」。混为一谈会把正常账号误报成文件损坏（实测确认过这个误报）。
   */
  poolUnknown?: boolean;
  /** 已知上游不会加载该文件时的原因（空 = 未发现明显问题） */
  invalid_reason?: string;
  /** panel_disabled 仅表示改名停用导致未入池，不是登录态失效。 */
  invalid_reason_code?: 'panel_disabled';
  /**
   * 登录态被上游作废（billing 连续返回 401，issue #490）。
   *
   * 为 true 时后端已把 `credits` 置空（旧快照会误导），界面应显示「需重登」
   * 而不是一个看起来正常的余额。重新登录成功或任意一次积分查询成功后自动清除。
   */
  needs_relogin?: boolean;
  /**
   * 本面板**主动临时停用**（issue #21）——文件名带 `.disabled` 后缀，
   * 上游的 `workbuddy*.json` glob 因此不再匹配它、不加载该账号。
   *
   * 与 `disabled` 是两回事：那个是上游按错误分类自动禁的（需重新登录），
   * 这个是运维手动停用的，在面板上再点一次「启用」即可恢复。
   *
   * **注意**：新版上游走 `manual_disabled` 状态位停用（见下），那时本字段为
   * false 而 `manual_disabled` 为 true。两种停用都要当「已停用」看。
   */
  disabled_by_panel?: boolean;
  /**
   * 上游的**手动停用**状态位（上游 issue #138/#118，本面板 issue #45）。
   *
   * 语义是「对话流量摘除」而非「账号冻结」：账号仍在池里、**签到 / token 保活 /
   * 猫猫旅行照常执行**，凭证与积分都是活的，只是不被选中转发。与 `disabled`
   * 并列独立（上游对叠加态分别透出），两位都清才真正回池。
   *
   * 有它的时候优先用它：副作用比改名（`disabled_by_panel`）小得多。
   *
   * `null` = 上游这份快照里没这个字段（账号不在池里，或旧版上游没有该状态位）。
   * 与 `false`（明确未停用）区分，同 `disabled` 的口径。
   */
  manual_disabled?: boolean | null;
  /** 手动停用的原因文案（仅 `manual_disabled` 为真时有值） */
  manual_reason?: string;
  /**
   * 「仅签到」：不参与对话转发（不消耗积分），但签到 / 保活 / 平台任务照常。
   *
   * WorkBuddy 侧由上游的 `manual_disabled` 承担，后端已折算成这个字段；
   * 多平台账号由各自账号文件里的 `checkinOnly` 位承担。
   */
  checkin_only?: boolean;
  /** 账号所属版本（cn / global）；存量账号按域名回退，无该字段时视为 cn */
  realm?: 'cn' | 'global';
  /** 国内版与国际版个人账号支持签到，企业账号不支持。 */
  checkin_supported?: boolean;
  /** auth 文件里的 domain，便于确认归属 */
  domain?: string;
}

export interface AccountsResponse {
  total: number;
  accounts: Account[];
  /** 已从上游同步到运行时状态的账号数 */
  pool_synced?: number;
  /** 上游是否可达 */
  pool_available?: boolean;
  /**
   * 分组上下文（多账号池）：这次列表来自哪个分组。默认分组也带这个字段
   * （is_default = true）——界面靠它标注「本列表属于哪一组」。
   */
  upstream?: {id: number | null; name: string; is_default: boolean};
  /** 该分组的本地账号目录；空串 = 未配置（该分组在面板里只能看、不能管理账号） */
  auth_dir?: string;
  /** 该分组能否在面板管理账号（= 配置了本地账号目录） */
  manageable?: boolean;
}

/**
 * 令牌刷新计划（计划任务）：每 `interval_days` 天的 `hour` 整点，全量刷新一次
 * 所有账号的 accessToken。与「快过期才续期」的自动续期是并列的两条路径。
 *
 * `last_run` / `next_run` 都是 epoch 秒；`last_run=0` = 从未跑过，
 * `next_run=null` = 计划未启用。
 */
export interface RefreshPlan {
  enabled: boolean;
  interval_days: number;
  hour: number;
  last_run: number;
  next_run: number | null;
}

/** 每日任务计划里的单个任务（签到 / 领取补偿 / 领奖 / 做任务） */
export interface DailyTaskConfig {
  enabled: boolean;
  /** 0-23 整点 */
  hour: number;
  /** 本小时是否已跑（`YYYY-MM-DD-HH`；空串 = 从未） */
  last_run: string;
}

export type DailyTask = 'checkin' | 'compensation' | 'claim' | 'full' | 'platform_checkin';

/**
 * 每日任务计划（`/api/accounts/daily-plan`）。
 *
 * 与「令牌刷新计划」并列，跑的是管理端的「一键」动作。三者安全等级不同：`claim`
 * 只认领已完成任务的奖励（幂等）、`checkin` 与 `compensation` 幂等，而 `full` 会
 * **伪造活跃上报**（上游脚本自己都标「慎用」）——所以有写风险的那个默认关，界面对
 * full 必须带警告。`compensation` 是唯一默认开的：见 dailyplan._DEFAULTS 的说明。
 */
export interface DailyPlan {
  checkin: DailyTaskConfig;
  compensation: DailyTaskConfig;
  claim: DailyTaskConfig;
  full: DailyTaskConfig;
  /** 平台账号（Trae 等）的签到：对象是 `data/platforms/<name>/accounts`。 */
  platform_checkin: DailyTaskConfig;
}

/** 上游与面板两套调度的重叠状态（issue #375）。 */
export interface TaskSchedulerStatus {
  upstream: {
    available: boolean;
    /** 上游 config.json 的 schedule.checkin_enabled */
    checkin: boolean;
    /** 上游 schedule.activity_enabled（内部含领取补偿） */
    activity: boolean;
  };
  panel: Record<DailyTask, boolean>;
  /** 两套都开的重叠任务：checkin / compensation */
  conflicts: string[];
}

export interface TaskSchedulerApply {
  plan: DailyPlan;
  scheduler: TaskSchedulerStatus;
  reload_scheduled: boolean | null;
  reload_hint?: string;
}

/** 上游为一组账号给出的计数（`/status` 的顶层汇总与 realm_totals 同构） */
export interface PoolCounts {
  total: number;
  healthy: number;
  cooling: number;
  disabled: number;
  in_flight_full: number;
}

export interface UpstreamStatus {
  connected: boolean;
  accounts?: Record<string, unknown>[];
  cooling?: number;
  disabled?: number;
  healthy?: number;
  total?: number;
  in_flight_full?: number;
  /**
   * 上游**按版本分好组**的计数（cn / global）。
   * 界面切到某个版本时要的是这一份，而不是顶层那份全局汇总——
   * 后者的 healthy/cooling 含两个版本，直接用会在国际版视图下显示国内版的数。
   * 注意 healthy 是**汇总层**字段，账号明细里没有它（曾因此在界面上恒显示 0）。
   */
  realm_totals?: Record<string, PoolCounts>;
  redis_mode?: string;
  sticky_sessions?: number;
  error?: string;
}

/** 线路表写入后的重载结果。不把“已保存”当成上游已经切换。 */
export interface ProxyRouteReload {
  reload_scheduled: boolean;
  reload_hint?: 'manual' | 'unknown';
}

export interface ProxyRoute {
  name: string;
  scheme: string;
  host: string;
  port: number | null;
  has_auth: boolean;
  masked: string;
  local?: boolean;
  /** 绑定账号数（列表接口一定会给） */
  bound: number;
  /** 池里的启用开关：停用的线路不会被自动挑选（显式绑定仍会报错提醒） */
  enabled: boolean;
  /** 按权重分摊/挑选（越大越常被选中） */
  weight: number;
  /** 前几个绑定账号的昵称（列表里显示 chips） */
  bound_names?: string[];
  /** 绑了 ≥3 台时的风控提示（同一个出口 IP 上的号容易被上游按 IP 聚类） */
  shared_warning?: boolean;
  /** 上次测试的结果（面板里记着） */
  probe?: {ok: boolean; ms: number; at: number; exit_ip?: string; error?: string} | null;
}

export interface RouteAccount {
  file: string;
  uid: string;
  nickname: string;
  /** 绑定的线路名；空 = 跟随池策略 */
  proxy: string;
}

export interface ProxyPool {
  enabled: boolean;
  strategy: 'priority' | 'round_robin' | 'random' | 'least_connections';
  interval_seconds: number;
  strategies: string[];
  routes_total: number;
  routes_enabled: number;
}

export interface RouteBindingsResponse {
  accounts: RouteAccount[];
  routes: string[];
  pool: ProxyPool;
}

export interface ProxyRouteList {
  routes: ProxyRoute[];
  default: string;
  schemes: string[];
  bound_total: number;
  /** 池配置（开关 / 策略 / 间隔） */
  pool: ProxyPool;
}

export interface ProxyProbe {
  ok: boolean;
  ms: number;
  exit_ip?: string;
  exit_info?: string;
  error?: string;
  /** 失败时的可行动提示（协议/端口/认证/规则），原始 error 仍保留 */
  hint?: string;
}

export interface ProxySettings {
  http_proxy: string;
  update_proxy: string;
  http_configured: boolean;
  update_configured: boolean;
  env_http_proxy: string;
  env_update_proxy: string;
  effective: string;
  source: 'panel' | 'env' | 'none' | 'off';
  probe_url: string;
  global_proxy_enabled: boolean;
}

export interface ModelInfo {
  id: string;
  owned_by?: string;
  /** 上下文窗口（上游动态拉取给出；静态回退表为固定值） */
  context_length?: number;
  context_window?: number;
  /**
   * 最大输出 token。**只有上游动态拉取的条目才带这个键**，内置静态回退表没有，
   * 前端据此判断列表来源（见 ModelListResponse.source）。
   */
  max_output_tokens?: number | null;
}

/** 模型列表来源：dynamic = 上游实时动态拉取；static = 上游内置静态回退表 */
export type ModelSource = 'dynamic' | 'static' | 'unknown';

export interface ModelListResponse {
  models: ModelInfo[];
  source: ModelSource;
  count: number;
}

/* ── 模型中心（模型目录）────────────────────────────────── */

/** 模型目录里的一条：比 /v1/models 多显示名与推理档位 */
export interface CatalogModel {
  id: string;
  /** 显示名，来自腾讯模型接口；上游回退数据为空串 */
  name: string;
  /** 上下文窗口（token，0 = 未知） */
  context_length: number;
  /** 最大输出（token，0 = 未知） */
  max_output_tokens: number;
  /** 支持的推理档位，如 ['low','high','max']；空数组 = 非推理模型或未提供 */
  efforts: string[];
  /** 模型描述（腾讯的 descriptionZh，中文）；空串 = 未提供 */
  description?: string;
  /**
   * 积分倍率原文（如 "x0.05"）：同一 prompt 在不同模型上的扣费倍率。
   * **仅展示**，不参与选号（与上游口径一致）。空串 = 未提供。
   */
  credits?: string;
  /** 厂商标识（如 volc / deepseek）；空串 = 未提供 */
  vendor?: string;
  /** 模型标签（含 badge:限时免费 等） */
  tags?: string[];
  /** 是否默认模型 */
  is_default?: boolean;
  supports_reasoning?: boolean;
  supports_tool_call?: boolean;
  /** 纯推理模型（不产出正文，只出思维链） */
  only_reasoning?: boolean;
  /** 推理摘要模式（如 "auto"） */
  reasoning_summary?: string;
  /** 默认推理档位；空串 = 上游未声明（由上游自行回退到硬编码默认） */
  default_effort: string;
  /** 平台声明的图片输入能力；null 表示未知或冲突，不代表模型原生多模态 */
  supports_images: boolean | null;
  native_modality?: 'text' | 'multimodal' | 'router' | 'unknown';
  native_modality_source?: string;
  native_modality_verified_at?: string;
  image_input_conflict?: boolean;
  image_input_sources?: Record<string, boolean | null>;
  /** 系列归属（按 id 前缀推导，仅用于分组浏览） */
  series: string;
}

export interface CatalogSummary {
  total: number;
  /** 带推理档位的模型数 */
  reasoning: number;
  /** 上下文 ≥128K 的模型数 */
  large_context: number;
  /** 最大上下文（token） */
  max_context: number;
  /** 涉及系列 */
  series: string[];
  unique_ids: number;
}

/**
 * 数据来源：
 * - `tencent`：直连腾讯模型接口，字段最全（含显示名与推理档位）
 * - `upstream`：回退到上游 /v1/models，字段有限
 * - `platform`：来自平台适配器（Trae 等），只有名字与区域
 * - `none`：两者都拿不到
 */
export type CatalogSourceKind = 'tencent' | 'upstream' | 'platform' | 'none';

export interface ModelCatalog {
  models: CatalogModel[];
  source: CatalogSourceKind;
  /** 来源的中文说明，直接用于界面标注 */
  source_label: string;
  /** 本次数据取自哪个账号（回退时为 workbuddy2api） */
  via: string;
  /** 逐次尝试的失败原因，便于排查（不展示给普通用户也要留着） */
  errors: string[];
  /** 命中缓存时为 true */
  cached: boolean;
  /** 缓存已存在多少秒 */
  cache_age: number;
  summary: CatalogSummary;
}

/**
 * 上游接入点（多上游 / 账号池分组）。
 *
 * `id === null && is_default` 那条是**默认上游**：来自环境变量 / 上游 config.json，
 * 不是数据库记录，所以它没有 id、也不可改不可删。
 */
export interface UpstreamEndpoint {
  id: number | null;
  name: string;
  base_url: string;
  /**
   * 上游凭据**不明文回传**（与 api_key / upstash.token 同规矩）：接口只给
   * 「有没有配」与脱敏值。编辑时留空即不修改。
   */
  has_key: boolean;
  api_key_masked: string;
  note: string;
  enabled: boolean;
  is_default: boolean;
  /**
   * 该分组的**本地账号目录**（绝对路径）：面板按它列账号 / 添号 / 移动账号。
   * 空串 = 该分组只用于密钥转发，不管账号。默认分组 = 部署时的 WB_AUTH_DIR。
   */
  auth_dir: string;
  /**
   * 该分组上游实例的容器名（可选）：面板「重启该分组」按它 docker restart。
   * 空串 = 不能从面板重启（账号文件的增删改由上游热加载自动收录）。
   */
  container: string;
  /** 有多少把密钥绑定在它上面（默认上游那行 = 未绑定上游的密钥数） */
  bound_keys: number;
  created_at?: number | null;
  updated_at?: number | null;
}

export interface ApiKey {
  id: number;
  name: string;
  prefix: string;
  enabled: boolean;
  expires_at: number | null;
  max_ips: number;
  ip_allowlist: string[];
  models: string[];
  /**
   * 版本归属：'cn' | 'global'，空串 = 不限制（两版都能调）。
   *
   * 空串是**存量密钥**的形态（该字段引入前创建的），保持其原有行为不变；
   * 新建密钥会跟随当前所在版本写入。
   */
  realm: 'cn' | 'global' | '';
  quota: number | null;
  used_tokens: number;
  /**
   * 积分额度与已用量（issue #27）：按上游返回的**真实扣费**（usage.credit）累计。
   *
   * 与 token 额度各自独立，任一超限即拒绝调用；0 = 不限。
   * 为什么不只按 token 限额：同样 1M token，便宜模型与贵模型的扣费能差几十倍，
   * 按 token 估不出实际花了多少积分（提需求的人遇到的正是这个问题）。
   */
  quota_credit: number;
  used_credit: number;
  /** 每日 token 限额：0 = 不限；与 quota 各自独立，任一超限即拒绝 */
  daily_quota: number;
  /** 今天（服务器本地日期）已用的 token，次日 0 点归零 */
  daily_used_tokens: number;
  /**
   * 每日积分限额：0 = 不限；与 quota_credit 各自独立，任一超限即拒绝。
   * 日期口径与每日 token 限额相同，但两者分别记账（只有 token 没有积分的调用
   * 不该重置积分当日用量）。
   */
  daily_quota_credit?: number;
  /** 今天（服务器本地日期）已用的积分，次日 0 点归零 */
  daily_used_credit?: number;
  /**
   * 绑定的上游接入点（多上游 / 分组隔离）；null = 默认上游。
   *
   * 为什么是可空 id 而不是「上游名字」：默认上游不是数据库里的一行
   * （见 server/upstreamsvc.py），空值本身就代表「走默认」这个合法状态。
   */
  upstream_id?: number | null;
  /**
   * 优先消耗哪个上游账号的积分（账号 uid）；空串 = 不指定，按账号池自动选。
   *
   * 只是「优先」：该账号不可用时上游会回落到普通选号，不会让密钥失败。
   * 值由面板转成 `X-Preferred-Account` 头带给上游，客户端无法伪造。
   */
  preferred_account?: string;
  /**
   * 自定义分组名（管理员自己起的标签，如「客服组」「客户A」）；空串 = 未分组。
   *
   * 与上面的 `upstream_id`（上游 / 账号池分组）**不是一个维度**：那个决定请求走
   * 哪个账号池、直接影响能不能调通；这个只用于列表筛选与归类，不参与任何判定。
   */
  group_name?: string;
  /**
   * 来源红包的 id；null = 手工建的。
   *
   * 密钥列表按它分成两个 tab：红包一次生成一批、额度零碎，与手工建的混在
   * 一起很难看（也从没人会去逐把编辑红包发出去的密钥）。
   */
  packet_id: number | null;
  created_at: number;
  last_used_at: number | null;
  /** 仅在创建时返回一次 */
  key?: string;
}

/**
 * 密钥导出结果（`POST /api/keys/export`）。
 *
 * 两个客户端的载荷载体不同，故用可选字段而不是联合类型：调用方按 `client`
 * 取值即可，避免为两个分支各写一份收窄逻辑。
 *   · ccswitch → `app_type` + `settings_config`
 *   · zcode    → `provider`（片段，含 providerRule 与 providerModelRules）
 */
export interface KeyExportResult {
  client: 'ccswitch' | 'zcode';
  /** 面板对外地址 + /v1，客户端实际要填的 base URL */
  base_url: string;
  realm: 'cn' | 'global';
  /** **网关口径**的模型 id（带 cn: / global: 前缀） */
  models: string[];
  name: string;
  app_type?: 'claude' | 'codex';
  settings_config?: Record<string, unknown>;
  provider?: Record<string, unknown>;
}

/**
 * 本机一键导入：单个客户端的可写状态（见 server/services/keyimport.py）。
 *
 * `running` 是**三态**：true / false / null，null = 探测不到。后端把 null 也
 * 当作"不能写"（fail-closed）：漏判的代价是写坏用户本机配置，误判的代价只是
 * 让用户改用导出，两者不对称。
 */
export interface KeyImportClientStatus {
  client: 'ccswitch' | 'zcode';
  /** 该客户端的配置文件是否存在 */
  installed: boolean;
  /** 是否正在运行；null = 探测不到 */
  running: boolean | null;
  /** 综合结论：现在能不能*直接写*（客户端没在跑时才为 true） */
  importable: boolean;
  /** 不能直写的原因；可写时为空串 */
  reason: '' | 'not_installed' | 'client_running' | 'cannot_detect';
  /** 会被写入的文件路径 */
  target: string;
  /**
   * 面板认得的可执行文件；null = 还没定位到（界面提示可点「自动检测」）。
   * 直写模式下要在写完后把客户端拉起来，靠的就是它。
   */
  exe: string | null;
  /** 上面那个路径是从哪认出来的：env / process / protocol / cache / registry / known-dir / scan */
  exe_source: string;
  /** 正在运行、但可以自动关闭（定位到了 exe）——界面要提前说清"会先替你关掉它" */
  needs_close: boolean;
  /** 本机支持客户端官方的 ccswitch:// 深链导入（首选路径：不用关客户端、不用改它的库） */
  deeplink: boolean;
}

export interface KeyImportStatus {
  /** 面板侧开关（WB_LOCAL_IMPORT），默认关 */
  enabled: boolean;
  /** 这次请求是否来自面板所在机器；false 时只能导出后手动导入 */
  local_caller: boolean;
  clients: KeyImportClientStatus[];
}

/**
 * 导入结果。**不含密钥**——服务端刻意不回显：配置已经落盘，没必要再把明文
 * 放进响应体（明文只该在「创建密钥」那一次出现）。
 */
export interface KeyImportResult {
  client: 'ccswitch' | 'zcode';
  app: '' | 'claude' | 'codex';
  realm: 'cn' | 'global';
  base_url: string;
  model_count: number;
  /**
   * 走的是哪条路：
   *  · `deeplink` = 把配置拼成客户端官方的 ccswitch:// 链接交给系统，
   *    由客户端自己弹确认框、自己入库（此时 `action` 是 `handed-off`）；
   *  · `direct`   = 面板直接改它的配置/数据库。
   */
  method: 'deeplink' | 'direct';
  /** created = 新增；updated = 更新了已有项；handed-off = 已交给客户端去导入 */
  action: 'created' | 'updated' | 'handed-off';
  provider_id: string;
  /** 实际写入的文件（深链模式下为空：面板没碰文件） */
  target: string;
  /** 写入前的备份（可据此回滚）；深链模式下为空 */
  backup: string;
  /** 直写模式才有的进程生命周期：是否被面板关掉/重新拉起 */
  lifecycle: {
    stopped: boolean;
    forced: boolean;
    /** null = 没关过（谈不上重开）；false = 关了但没拉起来 */
    restarted: boolean | null;
    exe: string;
  } | null;
  name?: string;
  app_type?: 'claude' | 'codex';
  /** 深链模式：真正接收这条链接的客户端可执行文件 */
  handler?: string;
}

/** 自动检测客户端位置的结果（面板的「自动检测」按钮）。 */
export interface KeyImportDetectResult {
  client: 'ccswitch' | 'zcode';
  found: boolean;
  exe: string | null;
  /** 从哪找到的；没找到时为空串。界面据此说明"是从注册表/扫描里认出来的" */
  source: '' | 'env' | 'process' | 'protocol' | 'cache' | 'registry'
    | 'known-dir' | 'scan';
}

/**
 * 管理面**作用域化 API Token**（见 docs/api-tokens.md）。
 *
 * 与上面那把网关密钥（`ApiKey`）是**两套东西**：`ApiKey` 只授权模型调用；
 * 本类型授权的是管理接口 `/api/*`，供脚本 / CI 免登录调用。
 */
export interface ApiToken {
  id: number;
  name: string;
  /** 明文前 12 字符，用于展示与识别（明文本身不会再回传） */
  prefix: string;
  /** 权限：只读 / 管理员（角色由它决定） */
  scope: 'readonly' | 'admin';
  enabled: boolean;
  /** 到期时刻（epoch 秒）；null = 永不过期 */
  expires_at: number | null;
  created_at: number;
  /** 创建者用户名（审计用） */
  created_by: string;
  last_used_at: number | null;
  last_used_ip: string | null;
}

/** 创建令牌的返回：比 ApiToken 多一个**仅此一次**的明文字段。 */
export interface CreatedApiToken extends ApiToken {
  token: string;
}

/**
 * 本地登录器设备（见 docs/local-login-client.md）。
 *
 * 与 ApiToken 是两套凭据：那个授权管理接口，这个只授权「发起登录 / 提交回调 /
 * 导入账号」，且**只接受设备令牌**（不接受会话）。
 */
export interface LoginClient {
  id: number;
  name: string;
  /** 明文前缀（`wbc_…`），只用于让人认得出是哪一台 */
  prefix: string;
  enabled: boolean;
  /** 到期时刻（epoch 秒）；null = 永不过期 */
  expires_at: number | null;
  created_at: number;
  /** 配对者（用户名或 `pair:<username>`） */
  created_by: string;
  last_used_at: number | null;
  last_used_ip: string | null;
}

/**
 * 配对码生成结果：八位字母数字，10 分钟内有效、**只能用一次**。
 *
 * 这是给人抄到登录器里的，所以它带分隔符（`AB12-CD34`）——
 * 少抄一位的概率明显下降。
 */
export interface LoginClientPairing {
  code: string;
  /** 有效秒数 */
  expires_in: number;
}

/**
 * 组合的「选路现场」（`request_logs.combo_route`，见
 * `server/platforms/combo/adapter.py::_route_snapshot`）。
 *
 * 只用于展示与排障，不参与筛选：`reason` 是初选依据，`attempts` 是实际尝试
 * 顺序（含初选），`failures` 是每次失败的成员 + 原因。null / 缺失 = 非组合
 * 请求，或该字段上线前的历史记录。
 */
export interface ComboRoute {
  v?: number;
  /** 初选依据：pinned（粘性命中）/ pinned-cooling（粘性成员冷却）/ weighted / realm */
  reason: string;
  /** 初选成员（`平台/模型`，带版本时为 `平台/版本/模型`）；空串 = 无候选 */
  chosen: string;
  /** 末次尝试不等于初选：本次发生了故障切换 */
  switched: boolean;
  /** 实际尝试过的成员，按发生顺序 */
  attempts: string[];
  /** 失败的成员与原因，形如 `trae/x: 429 限流` */
  failures: string[];
  /** 本次选路时被跳过的冷却成员 */
  cooling: string[];
  /**
   * 选路阶段被跳过的成员与原因：账号池无账号（no_accounts）/ 全部冷却
   * （all_cooling）/ 无可用账号（unavailable）/ 成员冷却（cooling）。
   */
  skipped?: ComboRouteSkipped[];
}

export interface ComboRouteSkipped {
  /** 成员键（`平台/模型`，带版本时为 `平台/版本/模型`） */
  member: string;
  /** no_accounts / all_cooling / unavailable / cooling / realm */
  reason: string;
  /** 可读说明 */
  detail: string;
}

export interface RequestLog {
  id: number;
  ts: number;
  key_id: number | null;
  key_name: string | null;
  ip: string;
  model: string | null;
  mapped_model: string | null;
  /**
   * 思考强度（reasoning_effort）：客户端在请求体里**显式传的**档位
   * （low / medium / high / max…，不同模型档位不同）。
   *
   * null = 客户端没传（走模型默认档）或该字段上线前的历史记录——界面显示「—」。
   * 刻意不做推断：把「默认」写成某个具体档位，排查时会误判客户端行为
   * （例如以为客户端一直在要 max）。
   */
  effort: string | null;
  /**
   * 客户端渠道（issue #233）：按 User-Agent 归类（codex / vscode / cli / wb /
   * web / api / other / unknown）。
   *
   * 只用于排查「哪类客户端在把账号打进 429」，**不改变网关行为**。
   * null = 该列上线前的历史记录（界面显示「—」）。
   */
  channel: string | null;
  /**
   * 响应头 `X-Request-Id` 的值：用户报障时带过来即可精确定位这次调用。
   * null = 该功能上线前的记录，或后台任务产生的日志。
   */
  request_id: string | null;
  status: number;
  prompt_tokens: number;
  completion_tokens: number;
  /**
   * 按 DeepSeek 官方价估算的费用（元，issue #380）。
   * null = 这个模型没收录价目（glm / kimi / minimax…）或该行在功能上线前写入，
   * 界面显示「—」——不能显示 ¥0，那会被读成「这次调用免费」。
   */
  cost: number | null;
  latency_ms: number;
  /**
   * 首字延迟（毫秒）：从发起上游请求到收到第一个含正文的 delta。
   * null = 未采集（非流式请求，或升级前的历史记录）。
   * 与 latency_ms 的区别：latency_ms 含模型生成全部内容的耗时，回答越长越大，
   * 反映不出上游响应快慢；首字延迟才是「上游多久开始回话」。
   */
  first_token_ms: number | null;
  /**
   * 首帧延迟（毫秒）：从发起上游请求到收到第一个**带负载的 `data:` 帧**，
   * 不区分 role / 推理 / 正文（issue #493）。保活注释帧与 `data: [DONE]`
   * 都不算，否则这个数会退化成建连延迟。
   *
   * 与 first_token_ms 并列：后者要等到首个含正文或推理的 delta，max 档下推理
   * 阶段很长时两者能差上百秒。判断「排队 / 建连」快慢看这一列。
   * null = 未采集（非流式、只有保活与 [DONE] 的空流，或本列上线前的记录）。
   */
  first_frame_ms: number | null;
  /**
   * 提示词缓存的三段 token（issue #69）：上游（腾讯）在流式末帧 usage 里给。
   * **null = 上游没给这三个字段**（老上游），与「给了 0」不是一回事——
   * 后者代表这次请求确实没命中缓存。界面据此显示「—」而不是 0%。
   *
   * 前缀缓存是**按账号**存的，所以「换了号」与「没命中」常常一起出现，
   * 与下面那个 account 列对着看才有意义。
   */
  cache_hit_tokens: number | null;
  cache_miss_tokens: number | null;
  cache_write_tokens: number | null;
  ua: string | null;
  error: string | null;
  stream: boolean;
  /** 本次调用的真实扣费（上游 usage.credit）；null = 上游未返回，不是 0 */
  credit: number | null;
  /**
   * 本次实际用了哪个上游账号，形如 `昵称(uid8)`。
   *
   * 账号由上游决定、不在响应里回传，本端是**采集上游容器日志后按时间对回来的**，
   * 所以比请求本身晚几秒——刚打完的请求这一列可能还是 null（界面显示「—」，
   * 稍后刷新即有）。null 也可能是「日志已滚掉」或「上游没在跑容器」。
   */
  account: string | null;
  /** false 表示无需回填。旧版 API 缺少该字段时沿用原有提示。 */
  account_expected?: boolean;
  /**
   * 平台归属（`''` = WorkBuddy，其他值如 `trae`）。
   *
   * 平台调用在上游侧写成 `<platform>/<model>`，网关按这个前缀归档；日志页
   * 跟随顶部平台下拉过滤后，这一列仍如实返回，便于排查归属。
   */
  platform: string;
  /**
   * 本次实际走的版本（db 口径 `cn` / `global`，由实际账号或模型前缀判定）。
   * 组合卡片用它区分「同一个模型两版都有」时这次落到了哪一版。
   */
  realm: string;
  /**
   * 组合选路现场（JSON 解析后的对象）。null = 非组合请求或旧记录。
   * 组合日志弹窗用它标出「这次为什么落到这个成员 / 有没有故障切换」。
   */
  combo_route: ComboRoute | null;
}

/** 组合卡片的日志汇总（`/api/logs/combo/{name}`）。 */
export interface ComboLogSummary {
  total: number;
  success: number;
  failed: number;
  /** 0–1；0 条记录时为 null（不是 0，避免被读成「全部失败」） */
  success_rate: number | null;
  /** 只统计成功请求的平均总耗时；没有成功请求时为 null */
  avg_latency_ms: number | null;
  total_tokens: number;
  total_credit: number;
}

export interface ComboLogsResponse {
  /** 实际查询的组合名（`combo/<name>`） */
  model: string;
  /** 符合筛选条件的总条数（不是当前页条数） */
  total: number;
  /** 实际返回的页码（后端钳制后的值） */
  page: number;
  /** 当前页的 N 条，按时间倒序 */
  items: RequestLog[];
  /** 筛选下拉的候选成员：这个组合在时间范围内落过的成员（不受其余筛选影响） */
  members: string[];
  summary: ComboLogSummary;
}

/** 组合日志的查询参数；列表、导出与「成员下拉」共用同一套口径。 */
export interface ComboLogQuery {
  days?: number;
  /** 页码，从 1 开始；列表翻页用，导出不需要 */
  page?: number;
  /** 每页条数；导出忽略此参数（导出按整个时间范围给） */
  limit?: number;
  /** 实际成员（`mapped_model`）精确匹配；'all' / 空 = 全部 */
  member?: string;
  /** 'ok' | 'error'；'all' / 空 = 全部 */
  status?: string;
  /** 密钥 id；'all' / 空 = 全部 */
  key_id?: string;
}

export interface UsagePoint {
  day: string;
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  /** 当日实际扣费合计 */
  credit: number;
  /** 按 DeepSeek 官方价估算的费用（元）；null = 这天没有可计价的调用 */
  cost?: number | null;
  /** 这天里没计入费用的请求数 */
  unpriced_requests?: number;
  /**
   * 当日失败请求数（4xx + 5xx 合计）。
   *
   * 单独来自 `request_logs` 而非用量汇总——后者只含有 token 或扣费的请求，
   * 被拒绝的调用与全池不可用（503，零 token）在里面根本不存在。所以这一项
   * 补上了「用量表天然看不到失败」的盲区。
   *
   * 可选：老版本后端不返回该字段，界面按 0 处理（不显示失败）。
   */
  failed?: number;
  /** 当日成功请求数（2xx）；与 `failed` 同源（请求日志）。旧后端不返回。 */
  success?: number;
}

/**
 * 某一天**按小时**的用量（`/api/stats/hourly`）。
 *
 * 「今日」趋势图用：范围只有一天时按天聚合只会得到一根柱子（那正是用户反馈的
 * 「今日还是柱状图，不太对劲」）。与 `UsagePoint` **同源同口径** —— 小时表与
 * 按天表由同一处写入累计，所以图与页头卡片永远一致，清日志也不会打架。
 */
export interface UsageHourPoint {
  /** `YYYY-MM-DD` */
  day: string;
  /** 0-23（本地时区） */
  hour: number;
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  credit: number;
  /** 该小时的估算费用（元）；null / 缺省 = 这个桶没有可计价调用 */
  cost?: number | null;
  /** 该小时里没计入费用的请求数 */
  unpriced_requests?: number;
  /** 该小时的失败请求数（来自请求日志，与 `UsagePoint.failed` 同一口径） */
  failed: number;
  /** 该小时的成功请求数（2xx）；与 `failed` 对称。旧后端不返回。 */
  success?: number;
}

/** 一天的积分收入 / 支出（`/api/stats/credits` 的 daily 项） */
export interface CreditsFlowPoint {
  day: string;
  /** 收入：余额增加流水（kind='credit'）当日合计 */
  income: number;
  /** 支出：调用实际扣费（usage.credit）当日合计 */
  expense: number;
  /** income - expense */
  net: number;
}

/**
 * 单日按小时桶（`days=1` 时后端额外返回，粒度规则与用量趋势图一致）。
 *
 * 固定 24 个桶补零：X 轴长度不随「今天走到几点」变化，图上不会因为还没到的
 * 时段而抖动。
 */
export interface CreditsFlowHourPoint {
  day: string;
  hour: number;
  income: number;
  expense: number;
  net: number;
}

/**
 * 积分收支统计。
 *
 * 收入与支出是**两套口径**（见后端 `credits_flow` 的说明）：收入是「余额比
 * 上次查询增加的部分」，按查询时刻归日，属于近似值；支出是每次调用的真实扣费，
 * 精确到请求。所以界面上必须分开标注，不能只拿「净额」下结论。
 */
export interface CreditsFlow {
  days: number;
  from: string;
  to: string;
  /**
   * 收入是否被追踪。平台模式下收入来自本端签到记录（只覆盖签到渠道），
   * 所以同时返回 `income_partial=true`；WorkBuddy 仍是完整的余额增加流水。
   * 旧后端不返回该字段，按 true 处理。
   */
  income_tracked?: boolean;
  /** 平台模式下收入只含签到到账，界面应说明「仅统计签到收入」。 */
  income_partial?: boolean;
  /** 本次统计的平台口径（`''` = 不过滤 / WorkBuddy）。 */
  platform?: string;
  today: {income: number; expense: number; net: number};
  week: {income: number; expense: number; net: number};
  total: {income: number; expense: number; net: number};
  daily: CreditsFlowPoint[];
  /** 范围只有一天时为 hour（此时带 hourly），否则 day。旧后端不返回。 */
  granularity?: 'day' | 'hour';
  /** 24 个小时桶；仅 granularity === 'hour' 时存在。 */
  hourly?: CreditsFlowHourPoint[];
}

/** 按「日期 × 账号」的一行（`/api/stats/by-account`，issue #402）。 */
export interface AccountUsageRow {
  day: string;
  account: string;
  nickname: string;
  uid8: string;
  /** 账号备注（#528）；空串表示未设置，界面显示「无备注」。 */
  note: string;
  requests: number;
  tokens: number;
  credit: number;
  cost: number | null;
  /** 输入侧命中 / 未命中缓存的 token 合计（来自请求日志） */
  cache_hit_tokens?: number;
  cache_miss_tokens?: number;
  /** hit / (hit + miss)；null = 该行没有缓存计量（两列都是 0） */
  cache_hit_rate?: number | null;
}

/** 按「账号 × 模型」的一行（`/api/stats/by-account-model`，issue #369）。 */
export interface AccountModelUsageRow {
  account: string;
  nickname: string;
  uid8: string;
  /** 账号备注（#528）；空串表示未设置，界面显示「无备注」。 */
  note: string;
  model: string;
  requests: number;
  tokens: number;
  credit: number;
  cost: number | null;
  /** 输入侧命中 / 未命中缓存的 token 合计（来自请求日志） */
  cache_hit_tokens?: number;
  cache_miss_tokens?: number;
  /** hit / (hit + miss)；null = 该行没有缓存计量（两列都是 0） */
  cache_hit_rate?: number | null;
}

export interface AccountModelUsageResponse {
  items: AccountModelUsageRow[];
  total: number;
  truncated: boolean;
  from: string;
  to: string;
}

export interface AccountUsageResponse {
  items: AccountUsageRow[];
  total: number;
  truncated: boolean;
  from: string;
  to: string;
}

/** 按「IP × 密钥」的一行（`/api/stats/by-ip`）。 */
export interface IpUsageRow {
  ip: string;
  key_id: number | null;
  /** 密钥名称；密钥已删除时为记录的 ID */
  key: string;
  requests: number;
  tokens: number;
  credit: number;
  cost: number | null;
  /** 输入侧命中 / 未命中缓存的 token 合计（来自请求日志） */
  cache_hit_tokens?: number;
  cache_miss_tokens?: number;
  /** hit / (hit + miss)；null = 该行没有缓存计量（两列都是 0） */
  cache_hit_rate?: number | null;
}

export interface IpUsageResponse {
  items: IpUsageRow[];
  total: number;
  truncated: boolean;
  from: string;
  to: string;
}

export interface UsageBreakdown {
  name: string;
  requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  /** 该维度实际扣费合计 */
  credit: number;
  /**
   * 按 DeepSeek 官方价估算的费用（元，issue #380）。
   * null = 这个模型没收录价目（glm / kimi / minimax…）或全在该列上线前，
   * 界面显示「—」。**不是 0**：0 会被读成「免费」。
   */
  cost?: number | null;
  /** 同一维度里没有计入费用的请求数（模型不在价目表 / 历史行） */
  unpriced_requests?: number;
  /**
   * 输出速率（tokens/秒，issue #214）：按「生成耗时 = 总耗时 − 首字耗时」估算。
   * null / 缺省 = 没有可用样本（日志已清或该模型没成功请求），界面显示「—」。
   */
  tokens_per_sec?: number | null;
  /** 参与速率计算的请求条数（只覆盖日志保留期内的成功请求） */
  throughput_samples?: number;
  /**
   * 输入侧命中 / 未命中缓存的 token 合计（`usage_daily.cache_*`）。
   * 平台调用也走同一条累计路径，所以多平台下同样有值。
   */
  cache_hit_tokens?: number;
  cache_miss_tokens?: number;
  /**
   * 缓存命中率 = hit / (hit + miss)，0~1。
   * null / 缺省 = 没有缓存计量（上游两份字段都没给），界面显示「—」而不是 0%。
   */
  cache_hit_rate?: number | null;
}

/**
 * 实时指标（`GET /api/stats/realtime`）。
 *
 * 与 `StatsSummary` 那类累计值口径不同，界面上必须分组显示：
 * `inflight` / `capacity` 是**此刻**的瞬时值（来自上游 `/status`），上游不可达时
 * 整组缺失；`rpm_*` / `peaks` / `series` 来自本库 `request_logs`，只含已完成请求。
 */
export interface StatsRealtimeSeries {
  /** 窗口长度（秒） */
  window: number;
  /** 每个桶多少秒 */
  step: number;
  /** 窗口起点（epoch 秒，已对齐到 step 的整数倍） */
  start: number;
  end: number;
  /** 每个桶的请求数 */
  rpm: number[];
  /** 每个桶内的并发峰值 */
  concurrency: number[];
}

export interface StatsRealtimePeaks {
  concurrency: number;
  rpm: number;
  /** 参与计算的行数：0 表示这段时间没有任何已完成请求 */
  samples: number;
}

export interface StatsRealtime {
  /** 上游 `/status` 是否取到；false 时只有 rpm_* / peaks / series 有效 */
  available: boolean;
  /**
   * 客户端在途：面板正在处理、还没把响应写完的条数（含流式全过程、含排队）。
   * 与 `inflight`（上游槽位占用）是两个视角，界面上一个当主数字、一个当小字。
   */
  client_inflight?: number;
  /** 取不到上游时的原因（直接展示，服务端文案） */
  error?: string;
  days: number;
  updated_at: number;
  /** 最近 60 秒的请求数（即「此刻的 RPM」） */
  rpm_60: number;
  rpm_5m: number;
  rpm_3m: number;
  peaks: StatsRealtimePeaks;
  series: StatsRealtimeSeries;
  /** 以下仅在 available 时存在 */
  inflight?: number;
  busy_accounts?: number;
  accounts_total?: number;
  /** 国内版（`cn`）账号的单账号在途上限（`pool.max_in_flight`） */
  per_account_limit?: number;
  /** 国际版账号的单账号在途上限（`pool.max_in_flight_global`，不是全池上限） */
  per_account_limit_global?: number;
  /** 总在途上限；`null` = 不限（上游 `pool.max_in_flight` 为 0）。缺失 = 上游不可达。 */
  capacity?: number | null;
  full_accounts?: number;
  healthy?: number;
  sticky?: number;
}

export interface StatsSummary {
  today_requests: number;
  today_tokens: number;
  /** 实际扣费（上游 usage.credit 合计）；上游未返回该字段时恒为 0 */
  today_credit: number;
  week_credit: number;
  total_credit: number;
  /**
   * 按 DeepSeek 官方价估算的费用（元，issue #380）。
   * null = 该区间内没有任何可计价的调用（与「0 元」不同，界面显示「—」）。
   */
  today_cost?: number | null;
  week_cost?: number | null;
  total_cost?: number | null;
  /** 同一区间内**没有**计入费用的请求数——有它才能说清金额只覆盖了一部分调用 */
  today_unpriced?: number;
  week_unpriced?: number;
  total_unpriced?: number;
  /** 费用币种（目前只有 CNY） */
  cost_currency?: string;
  week_requests: number;
  week_tokens: number;
  total_requests: number;
  total_tokens: number;
  /**
   * 输入侧缓存命中（今日 / 近 7 天 / 累计）。
   *
   * `cache_*_hit_rate` 是 hit / (hit + miss)，0~1；null = 该区间没有缓存计量
   * （上游两份字段都没给），界面显示「—」而不是 0%。平台模式下照常返回，
   * 用量页因此不再只有 WorkBuddy 的「上游官方统计」能看命中率。
   */
  today_cache_hit_tokens?: number;
  today_cache_miss_tokens?: number;
  today_cache_hit_rate?: number | null;
  week_cache_hit_tokens?: number;
  week_cache_miss_tokens?: number;
  week_cache_hit_rate?: number | null;
  total_cache_hit_tokens?: number;
  total_cache_miss_tokens?: number;
  total_cache_hit_rate?: number | null;
  active_keys: number;
  top_model: string | null;
  /**
   * 统计写入的健康状态。`ok: false` 时详情说明为什么可疑。
   *
   * 存在意义：统计是旁路写入（失败不影响转发），坏了以后界面看不出异常——
   * 数字只是停着不动，页面照常轮询。所以要把「今天有请求但统计为 0」这种
   * 组合显式报出来，而不是等用户自己发现。
   */
  /**
   * `logs_today` 是**本该累计用量**的今日调用数（服务端按与 `bump_usage`
   * 相同的条件统计）。界面用它拼译文，不要去正则解析 `detail` 那句中文——
   * 那样改文案会让译文静默失效（曾经如此）。
   */
  usage_health?: {ok: boolean; detail: string; logs_today?: number};
  /**
   * 失败请求数（4xx / 5xx 分档，今天与近 7 天）。
   *
   * 为什么不在 `today_requests` 里体现：那个数来自用量汇总，只含**成功**
   * 请求（有 token 或有扣费）。失败请求在汇总里完全不存在，于是界面上的
   * 「请求数」与趋势图都只反映成功量——全池中断那天看起来像「没有请求」。
   * 这一项把失败显式补出来。
   *
   * 可选：老版本后端不返回，界面按全 0 处理（不显示失败相关提示）。
   */
  failures?: {
    today_4xx: number;
    today_5xx: number;
    week_4xx: number;
    week_5xx: number;
  };
}

export interface IpRule {
  id: number;
  kind: 'allow' | 'deny';
  cidr: string;
  note: string;
  created_at: number;
}

export interface IpAccessLog {
  id: number;
  ts: number;
  ip: string;
  path: string;
  blocked: boolean;
  ua: string | null;
  /**
   * 拦截原因短码（issue #33）：missing_key / invalid_key / ip_blocked /
   * key_disabled / key_expired / quota_exhausted / daily_quota_exhausted /
   * daily_credit_quota_exhausted / credit_quota_exhausted /
   * ip_not_allowed / too_many_ips / realm_mismatch / model_not_allowed /
   * rate_limited / key_auth_flood 等。
   *
   * `key_auth_flood` 不是「这一条被什么拦了」，而是一条**汇总标记**：同一个 IP
   * 在一分钟窗口内用无效/缺失密钥刷了太多次，后面的同类记录被折叠，这一行代表
   * 那批被折叠的请求（后端 `_auth_log_verdict`）。
   *
   * 稳定短码而非散文：展示侧按语言翻译，改文案不必迁移历史数据。
   * 存量记录为 null（那时没记原因），界面显示「未记录」。
   */
  reason?: string | null;
}

export interface SecurityConfig {
  enabled: boolean;
  mode: 'whitelist' | 'blacklist';
}

export interface UserItem {
  username: string;
  role: Role;
}

export interface UpstashConfig {
  /** Upstash 地址，支持 https://xxx.upstash.io 或 xxx.upstash.io */
  url: string;
  /** 是否已配置 token（内容不回传） */
  has_token: boolean;
  /** token 掩码，仅用于展示 */
  token_masked: string;
}

export interface UpstreamConfig {
  reload_scheduled?: boolean;
  /** 是否成功读取到上游配置文件；false 时前端应提示并禁止保存 */
  available?: boolean;
  /**
   * 保存后若需要用户手动做一步（容器部署下无法自动重启上游），后端带回此提示。
   * 有值时界面用醒目提示转达，而不是显示「正在自动应用」。
   */
  reload_hint?: string;
  /** 上游配置文件路径 */
  config_path?: string;
  /** 读取失败原因 */
  error?: string;
  listen?: string;
  api_key_masked?: string;
  auth_dir?: string;
  /**
   * 思考内容兜底（上游 config.json 的**顶层**键，不在 features 段里）：
   * 正文为空时把推理原文当正文下发。缺省按上游默认 true 回显。
   */
  reasoning_as_content?: boolean;
  /** 上游 config.json 中声明的 auth_dir，与管理端不一致时出现 */
  upstream_auth_dir?: string;
  schedule?: Record<string, unknown>;
  pool?: Record<string, unknown>;
  cooldown?: Record<string, unknown>;
  features?: Record<string, unknown>;
  session_sticky?: Record<string, unknown>;
  prompt?: Record<string, unknown>;
  server?: Record<string, unknown>;
  upstream?: Record<string, unknown>;
  /** 国际版（workbuddy.ai）路由：enabled / chat_base / billing_base */
  global?: Record<string, unknown>;
  /**
   * 上游的运维管理端点开关：enabled。
   *
   * 决定账号页「临时停用」走哪条路——开启后走上游的停用接口（只摘转发流量，
   * 签到与保活照常），不开启则回退为改文件名（账号完全退出账号池）。
   * 上游默认关闭，所以面板提供一个开关，否则用户只能手改 config.json。
   */
  admin?: Record<string, unknown>;
  upstash?: UpstashConfig;
}

/** 一个套餐的到期时刻与它名下的可用额度 */
export interface CreditExpiry {
  /** 到期时刻（epoch 秒）。腾讯下发的是 UTC+8 墙钟，后端已换算成绝对时刻 */
  at: number;
  /** 该套餐当前的可用额度 */
  amount: number;
}

/** 积分查询来源：实时查询 or 命中 60 秒缓存 */
export interface CreditsMeta {
  cached: boolean;
  cache_age: number | null;
  message?: string;
  /** 各套餐到期时间，按到期时刻升序；只含仍有余额的套餐 */
  expiries?: CreditExpiry[];
}

export interface CheckinLog {
  id: number;
  ts: number;
  uid: string;
  nickname: string;
  /** 账号备注（后端按 uid/唯一前缀从本端库解析） */
  note?: string;
  /** 触发来源：manual 手动 / manual-batch 批量 / add 添加账号 / auto 上游自动 */
  source: string;
  /** 类型：checkin 签到 / keepalive 保活 */
  kind: string;
  success: boolean;
  code: number | null;
  message: string;
  /** true = 来自上游自动签到（采集器落库），false = 本端触发 */
  auto?: boolean;
  /** 平台归属（trae / qoder）；空串 / 缺省 = WorkBuddy 或上游自动签到 */
  platform?: string;
  /** 平台签到记录的版本口径（cn / global）；平台行才有 */
  realm?: string;
  /** 本次签到实际到账的积分（平台签到才有，0 = 没赚到 / 不适用） */
  credits?: number;
}

/** 上游自动任务留痕（猫猫旅行 / 活跃上报 / 自动签到 / 保活） */
export interface TaskLog {
  id: number;
  ts: number;
  uid: string;
  /** travel / activity / checkin / keepalive / user-resource / credit */
  kind: string;
  /** credit 有积分收益 / ok 成功 / info 跳过 / warn 警告 / error 失败 */
  level: string;
  credits: number;
  /** 上游英文原文（排查用，界面上作为悬浮提示） */
  message: string;
  /** 中文展示文案 */
  message_cn?: string;
  /** 账号昵称（后端按 uid/前缀解析；上游日志只带 uid 前 8 位） */
  nickname?: string;
  /** 账号备注（后端按 uid/唯一前缀从本端库解析） */
  note?: string;
  /** 平台归属（trae / qoder …）；空串 / 缺省 = WorkBuddy */
  platform?: string;
  /** 平台记录的版本口径（cn / global）；WorkBuddy 行为空 */
  realm?: string;
}

export interface TaskLogResponse {
  logs: TaskLog[];
  /** 当前筛选下的总条数（分页用；与 stats.total 在未筛选时一致） */
  total: number;
  stats: {
    by_kind: Record<string, {count: number; credits: number}>;
    total: number;
    total_credits: number;
  };
  kinds: Record<string, string>;
  collector: {at?: number; parsed?: number; added?: number; error?: string};
}

/**
 * 成长任务一键执行的状态（调用上游自带的 scripts/task_runner.py）。
 *
 * 三种模式按**风险分级**，界面必须让用户看清区别：
 *   preview 只查询（dry-run，不发写请求）
 *   claim   只领已完成任务的奖励（幂等，不伪造行为）
 *   full    点亮 + 领奖（会伪造活跃上报，有风控风险，需二次确认）
 */
/** 活动任务的一行摘要（后端 task_summary.summarize 产出，issue #189） */
export interface TaskRunSummaryItem {
  /** 上游任务码，如 `Sequential_Tasks_2`；认不出的就原样显示 */
  code: string;
  state: 'pending' | 'claimed' | 'skipped' | 'failed';
  /** 该任务最有代表性的一条原始日志行（未翻译） */
  line: string;
  /** 命中该任务的行数（多行时取最需要行动的那条做代表） */
  count: number;
}

/** 可勾选的任务（后端从上游脚本 MAPPING 解析，见 server/services/taskrun.catalog）。 */
export interface TaskRunCatalogItem {
  /** 上游任务码，如 `Sequential_Tasks_3` */
  code: string;
  /** 判据类型（`minichat` / `expertx` …），仅用于分组展示 */
  kind: string;
  /** 展示分组：desktop / mini / school / expert / manual / other */
  group: string;
  /** 兜底次数（服务端 progress.target 优先）；0 = 由服务端下发 */
  target: number;
  /** 不可伪造（真实业务副作用，如捐款）—— 列表里禁用勾选 */
  unforgeable: boolean;
  reason: string;
}

export interface TaskRunStatus {
  running: boolean;
  mode: string;
  target: string;
  /** 执行的分组名（issue #274）；空串 = 默认分组 */
  group?: string;
  /** 本次筛选的任务码（空 = 全量）：界面用它回显「这一轮跑的是哪几项」 */
  codes?: string[];
  started_at: number;
  finished_at: number;
  exit_code: number | null;
  timed_out: boolean;
  error: string;
  /** 输出尾部（脚本按行打印，后端只保留最近若干行） */
  lines: string[];
  /**
   * 按任务聚合的摘要（issue #189）：每条 `{code, state, line, count}`。
   * `line` 是原始日志行（前端按当前语言渲染），`state` 是机器可读枚举。
   * 后端按「失败 → 待处理 → 已领取 → 跳过」排好序，前端不再重排。
   */
  tasks?: TaskRunSummaryItem[];
  /** 上游脚本与账号目录是否就位；false 时 unavailable_reason 说明原因与做法 */
  available: boolean;
  unavailable_reason: string;
  /** 定时领奖配置（只有幂等的认领，不含点亮） */
  schedule: {enabled?: boolean; hours?: number[]};
}


/** 账号 × 模型探测的单条结果（issue #270） */
export type ProbeStatus = 'ok' | 'rate' | 'credit' | 'auth' | 'no_model' | 'error';

export interface ProbeModelResult {
  /** 探测成功且已同步网关（解除该模型 11102 误标）；上游没开管理接口时缺省 */
  gateway_synced?: boolean;
  /** 上游未注册管理接口（admin.enabled=false）：不是失败，只是无从同步 */
  gateway_sync_skipped?: boolean;
  gateway_sync_message?: string;
  file: string;
  uid: string;
  nickname: string;
  realm: string;
  model: string;
  status: ProbeStatus;
  code: string | null;
  message: string;
  latency_ms: number;
}

export interface ProbeModelsResponse {
  results: ProbeModelResult[];
  summary: Record<ProbeStatus, number>;
  requests: number;
}

/** 签到记录分页返回 */
export interface CheckinLogPage {
  items: CheckinLog[];
  /** 当前筛选下的总条数（本端触发 + 上游自动） */
  total: number;
  /** 其中本端触发的条数 */
  local_total?: number;
  /** 其中上游自动签到的条数 */
  auto_total?: number;
}

export interface UpdateLogLine {
  ts: number;
  level: string;
  text: string;
}

export interface UpdateStatus {
  available: boolean;
  /** 是否运行在容器里（决定能力边界，见 can_update_upstream） */
  in_container?: boolean;
  /**
   * 是否支持「更新上游」。容器部署为 false —— 重建上游容器需要 docker CLI，
   * 而挂载 docker.sock 会把宿主 root 权限交给容器内进程，是本项目刻意不做的事。
   */
  can_update_upstream?: boolean;
  /** 原生或 systemd 管理的上游由宿主机自行维护。 */
  upstream_self_managed?: boolean;
  /** 是否正在更新 */
  running: boolean;
  /** 上次更新是否成功（null = 未运行过） */
  ok: boolean | null;
  /** 文件已就位，服务仍待重启。旧版更新器不返回此字段。 */
  restart_required?: boolean;
  /** 管理端已更新，但上游未能重建或运行标识未同步。 */
  upstream_pending?: boolean;
  version_mismatch?: boolean;
  step: string;
  logs: UpdateLogLine[];
  /** 当前部署版本 */
  version: string;
  updater_found: boolean;
  upstream_dir: string;
  /** 随包上游的稳定标识（空 = 旧部署没有 .upstream-id） */
  upstream_id?: string;
  started_at?: number;
  finished_at?: number | null;
  duration?: number;
  pid?: number;
  /** 日志原文（便于复制反馈） */
  log_tail?: string;
  /**
   * 发布包完整性校验结果。
   * digest = sha256 与发布页一致；none = 走的回退路径拿不到发布页摘要，
   * 只打印了本地摘要（如实标注，不假装校验过）；缺失 = 更新器太旧，没这一项。
   */
  integrity?: {status: 'digest' | 'none'; digest?: string};
}

export interface VersionSide {
  /** 当前版本 */
  current: string;
  /** 远端最新 */
  latest: string;
  /** 是否有更新可用 */
  has_update: boolean;
  /** 检测失败原因 */
  error: string;
  /**
   * 这一侧的值是否来自**上一次**成功检测（本次失败了）。
   *
   * 为 true 时界面不能下「已是最新」的结论 —— 那等于把一次 403/网络失败说成
   * 「确实没有新版本」（issue #204）。
   */
  stale?: boolean;
  /** 旧值的检测时间（秒，配合 stale 显示「下面是 X 时的结果」） */
  stale_at?: number;
}

export interface ManagerVersion extends VersionSide {
  /** Release 页面地址 */
  url: string;
  /**
   * 该 Release 的产物（.tar.gz）是否就位。
   *
   * `false` = 版本可见但产物还没上传（手工建的 Release 会这样）：这时点了更新
   * 只会拿到 404，界面要**先说清楚**。`null` = 未知（旧缓存）。
   */
  assets_ready: boolean | null;
  /** Release 正文（纯文本，截断）；更新前展示，避免装完才知道配套要求 */
  release_notes?: string;
  /** Release 发布时间（ISO 字符串） */
  published_at?: string;
  /** 本次发布包内的上游与本机不一致（由 Release 正文里的 upstream-id 判断） */
  upstream_changed?: boolean;
  repo: string;
}

/** 上游两个版本之间的单条提交 */
export interface UpstreamChange {
  sha: string;
  subject: string;
  date: string;
}

export interface UpstreamVersion extends VersionSide {
  /** 最新提交时间 */
  date: string;
  /** 最新提交说明 */
  subject: string;
  /** 本地落后远端多少个提交（0 = 未知或不落后） */
  ahead?: number;
  /** 两版本之间的提交总数 */
  total?: number;
  /** 变更说明列表（最新在前，最多 20 条） */
  changes?: UpstreamChange[];
  /** 提交数超过展示上限，列表被截断 */
  truncated?: boolean;
  repo: string;
}

export interface UpdateCheck {
  /** 检测时间（秒） */
  checked_at: number;
  /** 是否为缓存结果 */
  cached: boolean;
  manager: ManagerVersion;
  upstream: UpstreamVersion;
  /** 任一组件有更新 */
  has_any: boolean;
}

/** 已上传的离线升级包（issue #153）：内网机器用它代替「从 GitHub 拉最新」 */
export interface UpdatePackageMeta {
  /** 文件是否还在（记录存在但文件被清掉时为 false） */
  present: boolean;
  /** 上传时的原始文件名（只用于显示） */
  name?: string;
  /** 文件大小（字节） */
  size?: number;
  /** 服务端算出的 sha256 */
  sha256?: string;
  /** 用户在界面上填的「发布页 sha256」，空 = 没填、更新时只做结构校验 */
  expected_sha256?: string;
  /** 包内 .version（发布包打进包里的版本号） */
  version?: string;
  uploaded_at?: number;
  uploaded_by?: string;
}

export interface Versions {
  manager: string;
  upstream_connected: boolean;
  upstream_accounts: number | null;
  upstream_dir: string;
}

/**
 * GitHub 镜像（issue #216）：国内机器直连 GitHub 超时时，用加速服务取
 * Release 元信息与发布包。走镜像时**不会**发送 GitHub Token。
 */
/**
 * 账号列的自诊断（issue #232）。
 *
 * 请求日志的「账号」来自上游运行日志回填，面板转发时并不知道用了哪个号。
 * 这一列空的时候有四种完全不同的原因，后端把事实与判断依据一起返回。
 */
export interface AccountBackfillInfo {
  /** native = 日志文件；docker = docker logs；systemd = journal */
  mode: 'native' | 'docker' | 'systemd';
  /** native 是文件路径，docker 是容器名，systemd 是 unit 名 */
  source: string;
  /** 最近一次采集的时刻（epoch 秒，0 = 还没跑过） */
  checked_at: number;
  /** 那次读到的日志行数 */
  lines: number;
  /** 解析出的请求行数 */
  parsed: number;
  /** 成功回填到本地请求记录的行数 */
  filled: number;
  /** 采集抛出的异常原文（空 = 没有异常） */
  error: string;
  /** native: 日志文件是否存在；docker: 能否操作 docker */
  exists: boolean;
  /** native 的日志文件大小（字节） */
  size?: number;
  /** 人读的判断结论；空串表示当前没有异常 */
  hint: string;
}

/** 自动更新设置（设置 → 更新） */
export interface AutoUpdateConfig {
  enabled: boolean;
  /** 检测间隔（小时，1–168） */
  interval_hours: number;
  /** 允许动手的时间窗（服务器本地时间整点，[start, end)，相等 = 全天） */
  window_start: number;
  window_end: number;
  /** auto：上游变了且能操作 docker 时一起更新；manager：只更新管理端 */
  target: 'auto' | 'manager';
}

export interface AutoUpdateInfo extends AutoUpdateConfig {
  state: {
    last_check_at: number;
    /** none / wait / started / error / 空 = 还没跑过 */
    last_action: string;
    last_message: string;
    pending_version: string;
  };
  docker_ok: boolean;
  /** 非空 = 当前部署形态不支持自动更新（如 Windows 原生），开关禁用 */
  unsupported_reason: string;
  server_tz_offset_minutes: number;
}

export interface GithubMirror {
  /** 生效的镜像基址（规范化后带尾斜杠）；空串 = 直连 */
  mirror: string;
  /** 面板里存的值（空 = 没设过） */
  stored: string;
  /** 部署时注入的环境变量 WB_GITHUB_MIRROR */
  env_mirror: string;
  source: 'panel' | 'env' | '';
  /** 界面上的快捷选项 */
  presets: string[];
}

/**
 * 网关数据面 CORS（上游 #445）。
 *
 * 与 `WB_CORS_ORIGINS`（管理面 `/api/*`，Cookie 会话）是**两套**东西：
 * 这里管 `/v1`、`/v2`，鉴权走 Bearer，所以允许 `*`。
 */
export interface GatewayCors {
  enabled: boolean;
  /** 来源白名单；`*` = 任意，`null` = file:// 页面的字面量来源 */
  origins: string[];
  /** 预检结果缓存秒数（0 = 不缓存） */
  max_age: number;
  /** 条数上限（超过时保存会被拒） */
  max_origins: number;
  /** 本配置作用的路径前缀 */
  prefixes: string[];
  /** 管理面来源（`WB_CORS_ORIGINS`，只读展示） */
  admin_origins: string[];
}

/** 更新日志中的一条（level 1 = 二级缩进，作为子项展示） */
export interface ChangelogItem {
  level: number;
  text: string;
}

export interface ChangelogSection {
  /** 中文分类：安全 / 新增 / 修复 / 改进 / 说明 / 计划中 */
  title: string;
  items: ChangelogItem[];
}

export interface ChangelogVersion {
  /** 版本号，未发布的开发内容为「未发布」 */
  version: string;
  /** 发布日期，未发布时为空串 */
  date: string;
  /** 是否为尚未发布的开发内容 */
  unreleased: boolean;
  sections: ChangelogSection[];
}

export interface Changelog {
  /** CHANGELOG.md 是否可读 */
  available: boolean;
  /** 不可读时的原因 */
  error?: string;
  /** 文件路径（便于排查） */
  path?: string;
  /** 版本总数（未被截断时） */
  total?: number;
  versions: ChangelogVersion[];
  /** 版本过多，列表被截断 */
  truncated?: boolean;
  /** 当前部署版本，用于高亮 */
  current?: string;
}

export interface ReloadState {
  /** 正在执行重启 */
  running: boolean;
  /** 有重启在排队（短时间内多次改动的合并） */
  pending: boolean;
  /** 上次重启完成时间（秒） */
  last_at: number;
  last_ok: boolean | null;
  last_message: string;
  restart_count: number;
}

export interface Page<T> {
  total: number;
  items: T[];
}

/* ── 聊天测试台 ─────────────────────────────────────── */

export interface PlaygroundModel {
  id: string;
  name: string;
  /** 支持的推理档位；空数组 = 该模型不支持调整 */
  efforts: string[];
  series: string;
}

export interface PlaygroundModels {
  models: PlaygroundModel[];
  source: CatalogSourceKind;
  source_label: string;
  /** 非空表示这份清单来自平台适配器（如 trae）而不是 WorkBuddy 目录 */
  platform?: string;
}

/* ── 管理端审计日志 ─────────────────────────────────── */

export interface AuditLog {
  id: number;
  ts: number;
  /** 操作者用户名（anonymous 表示未认证） */
  actor: string;
  /** login / login_failed / update_user / delete_user ... */
  action: string;
  target: string;
  detail: string;
  ip: string;
}

export interface AuditLogPage {
  items: AuditLog[];
  total: number;
}

/**
 * 上游自己那份统计（`/v1/stats`，issue #59）。
 *
 * 字段名照上游 JSON。**口径与面板的用量统计不同**：这份含直连上游的调用，
 * 且自上游进程启动累计——界面必须标注清楚，别与按时段统计的数字混着看。
 */
export interface UpstreamStatRow {
  model?: string;
  requests?: number;
  success?: number;
  failed?: number;
  total_tokens?: number;
  prompt_tokens?: number;
  completion_tokens?: number;
  credit?: number;
  cache_hit_rate?: number;
}

export interface UpstreamStats {
  /** 取不到时为 false，此时只有 error */
  available: boolean;
  error?: string;
  /** 上游可关闭统计采集；关闭时 enabled=false 且 message 说明原因 */
  enabled?: boolean;
  message?: string;
  since?: string;
  uptime_sec?: number;
  total?: UpstreamStatRow;
  models?: UpstreamStatRow[];
}

/* ── 红包：一次建一批带额度的密钥，管理员自己分发 ──────────
 * 见 server/redpacket.py 的模块说明（为什么不做领取页/分享码）。 */

/**
 * 额度类别。两者**限制的对象不同**，不只是单位不同：
 * credit 限制上游返回的真实扣费（口径准）；token 限制 token 总数（直观）。
 */
export type RedPacketKind = 'credit' | 'token';

/** 分配方式：lucky = 拼手气（有人多有人少），even = 均分 */
export type RedPacketMode = 'lucky' | 'even';

export interface RedPacket {
  id: number;
  title: string;
  quota_kind: RedPacketKind;
  total_amount: number;
  shares: number;
  mode: RedPacketMode;
  /**
   * 限定的模型范围。**token 红包非空、积分红包恒为空**（两类规则相反，见
   * server/redpacket.py 的 validate）：token 是「量」与模型强相关，
   * 积分是「钱」任何模型都能用。
   */
  models: string[];
  /**
   * 抽奖码 —— 拼出分享链接用。**它是凭据**：拿到就能抽走一份，
   * 所以只在管理端接口下发，不要贴到公开场合。
   */
  code: string;
  created_by: string;
  created_at: number;
  expires_at: number;
  /** 已被抽走的份数（抽奖式红包看的就是这个进度） */
  claimed: number;
  /** 整批都已停用 = 已收回（部分停用不算，那种情况去密钥页看单把） */
  revoked: boolean;
}

/** 红包里的一份（= 一个密钥）。**不含明文** —— 库里只有哈希。 */
export interface RedPacketItem {
  key_id: number;
  prefix: string;
  amount: number;
  enabled: boolean;
  used_tokens: number;
  used_credit: number;
}

export interface RedPacketDetail extends RedPacket {
  items: RedPacketItem[];
}

/**
 * 创建红包的结果：含**明文 key**，且**仅此一次**（与 keyApi.create 同理）。
 *
 * 界面上必须提示「离开后无法再看到」并提供复制/导出 —— 这是「直接发 key」
 * 方案的固有代价，不是缺陷。
 */
/** 抽奖页的元信息。**不含密钥** —— 没点「开启」之前不该能拿到。 */
export interface ClaimInfo {
  title: string;
  quota_kind: RedPacketKind;
  shares: number;
  /** 还剩几份 */
  left: number;
  models: string[];
  expires_at: number;
  expired: boolean;
  /** 本机（IP）是不是已经抽过了 */
  claimed: boolean;
  /**
   * 本机领到的那一份（没领过时为 null）。
   *
   * 第二次打开时会**直接展示**：关掉弹窗才想起没存密钥是很常见的，而明文
   * 只显示那一次 —— 刷新就能找回来，比「请联系发红包的人」有用。
   * 代价是同一 NAT 出口下的人能看到彼此的那份（红包的熟人场景下可接受）。
   */
  my_amount: number | null;
  my_key: string | null;
}

/** 抽到的那一份。`key` 是**明文**，只在抽的这一刻返回。 */
export interface DrawResult {
  amount: number;
  quota_kind: RedPacketKind;
  models: string[];
  key: string;
  expires_at: number;
}

export interface CreatedRedPacket {
  id: number;
  title: string;
  quota_kind: RedPacketKind;
  total_amount: number;
  shares: number;
  mode: RedPacketMode;
  /** 同上：token 红包非空、积分红包恒为空 */
  models: string[];
  /** 抽奖码 —— 拼分享链接用（仅此一次能拿到，之后详情接口还会给） */
  code: string;
  created_at: number;
  expires_at: number;
  keys: ApiKey[];
}

/* ── PostgreSQL 异地备份（设置 → 数据备份）────────────── */

/**
 * 连接配置。密码在读取时恒为掩码（`********`），保存时原样回传表示「不改动」——
 * 见 `server/services/pgsync.py` 的 merge_form。
 */
export interface PgSyncConfig {
  /** 是否开启定时自动备份 */
  enabled: boolean;
  host: string;
  port: number;
  dbname: string;
  user: string;
  password: string;
  /** libpq 的 sslmode；prefer 是默认值，不写进连接串 */
  sslmode: string;
  /** 自动备份间隔（分钟）；0 = 只手动 */
  interval_minutes: number;
  /** 恢复前是否自动备份本地库 */
  keep_local_backup: boolean;
  /** 上次导出完成的时刻（0 = 从未） */
  last_export_at: number;
  /** 上次恢复完成的时刻（0 = 从未） */
  last_import_at: number;
}

export interface PgSyncLogLine {
  ts: number;
  level: string;
  text: string;
}

export interface PgSyncStatus {
  running: boolean;
  /** 空串 = 从未跑过 */
  kind: '' | 'export' | 'import';
  /** null = 未运行过 */
  ok: boolean | null;
  step: string;
  /** 0-100 */
  percent: number;
  tables_total: number;
  tables_done: number;
  rows: number;
  logs: PgSyncLogLine[];
  started_at: number;
  finished_at: number;
}

export interface PgSyncConfigResponse {
  config: PgSyncConfig;
  status: PgSyncStatus;
}

export interface PgSyncTestResult {
  ok: boolean;
  message: string;
  server_version?: string;
}

/* ── 页面监控（watchdog）──────────────────────────────── */
/**
 * 监控目标。`kind` 决定「比什么」：
 *   · `html`   —— 页面结构行（标签 + 可见文本）；
 *   · `assets` —— 页面骨架 + 它引用的前端 bundle（JS 里的字符串与端点）。
 *     前端发版时页面骨架往往一个字都不变，变的是 bundle 的哈希与内容——
 *     活动入口和领取文案都在那里，所以默认目标用的是这个。
 *   · `js` / `text` —— 目标本身就是一个 JS 文件 / 纯文本，直接比其中的字符串。
 */
export interface WatchdogTarget {
  name: string;
  url: string;
  kind: 'html' | 'js' | 'text' | 'assets';
  enabled: boolean;
}

/** 通知时机：任意变化 / 只有出现可领取 / 只有异常（含可领取）。 */
export type WatchdogNotifyOn = 'change' | 'claimable' | 'anomaly';

export interface WatchdogLlmConfig {
  enabled: boolean;
  /** OpenAI 兼容的 base url；不带 /v1 时自动补 */
  base_url: string;
  /** 打码值 `********` 表示保持不变 */
  api_key: string;
  model: string;
  timeout_seconds: number;
}

export interface WatchdogMailConfig {
  enabled: boolean;
  host: string;
  port: number;
  security: 'ssl' | 'starttls' | 'none';
  username: string;
  /** 打码值 `********` 表示保持不变 */
  password: string;
  from: string;
  to: string[];
  subject_prefix: string;
}

/**
 * QQ 通知（经 AstrBot HTTP OpenAPI 中转）。
 *
 * 管理端不持有 QQ 官方机器人的 AppID/Secret：那是 AstrBot 的职责。这里只有
 * 「AstrBot 在哪、用什么密钥、发给哪个会话」三样。
 */
export interface WatchdogQqConfig {
  enabled: boolean;
  /** AstrBot 地址；不带路径时自动补 `/api/v1` */
  base_url: string;
  /** 开发者访问密钥 `abk_...`（需 `im` scope）；打码值 `********` 表示保持不变 */
  api_key: string;
  /** UMO：`平台:消息类型:会话ID`，如 `qq_official:GroupMessage:<group_openid>` */
  umo: string;
  timeout_seconds: number;
}

/**
 * 通用 Webhook：把告警 POST 到任意 HTTP 端点。
 *
 * 消息体是稳定 JSON（source / event / subject / text / ts），不绑定厂商模板；
 * `secret` 非空时附带 `X-WorkBuddy-Signature: sha256=...` 供接收方验签。
 */
export interface WatchdogWebhookConfig {
  enabled: boolean;
  url: string;
  /** 空 = 不签名；打码值 `********` 表示保持不变 */
  secret: string;
  timeout_seconds: number;
}

export interface WatchdogConfig {
  enabled: boolean;
  interval_minutes: number;
  targets: WatchdogTarget[];
  timeout_seconds: number;
  /** kind=assets 时最多抓几个静态资源（0 = 不抓 bundle） */
  asset_limit: number;
  notify_on: WatchdogNotifyOn;
  /** 检测到变化后，逐账号只读查询「活动补偿」状态 */
  scan_compensation: boolean;
  /** 扫描明确可领时才真的领取（复用每日计划里的补偿任务） */
  auto_claim: boolean;
  /** 允许监控内网地址（默认关闭：SSRF 防护） */
  allow_private_targets: boolean;
  llm: WatchdogLlmConfig;
  mail: WatchdogMailConfig;
  qq: WatchdogQqConfig;
  webhook: WatchdogWebhookConfig;
}

/** 单个 SMTP 端口的出口探测结果。 */
export interface WatchdogPortProbe {
  port: number;
  ok: boolean;
  banner: string;
  error: string;
}

export interface WatchdogEgress {
  ok: boolean;
  host: string;
  port?: number;
  banner?: string;
  error?: string;
  ports: WatchdogPortProbe[];
  checked_at: number;
}

/** 判读结论（LLM 或规则退化；`source=rule` 表示 LLM 未启用/失败）。 */
export interface WatchdogVerdict {
  layout_changed: boolean;
  claimable: boolean;
  anomaly: boolean;
  confidence: number;
  summary: string;
  evidence: string[];
  actions: string[];
  source: string;
  llm_error?: string;
}

export interface WatchdogTargetResult {
  name: string;
  url: string;
  /** baseline_created = 首次建立基线（不告警） */
  status: 'baseline_created' | 'unchanged' | 'changed' | 'error';
  digest: string;
  previous_digest?: string;
  lines: number;
  diff?: {added: number; removed: number; truncated: boolean};
  verdict?: WatchdogVerdict;
}

export interface WatchdogScanSummary {
  ok: boolean;
  total?: number;
  claimable?: number;
  already?: number;
  unknown?: number;
  failed?: number;
  error?: string;
}

export interface WatchdogRunResult {
  ok: boolean;
  trigger: string;
  started_at?: number;
  finished_at?: number;
  targets?: WatchdogTargetResult[];
  changed?: string[];
  errors?: {name: string; error: string}[];
  scan?: WatchdogScanSummary | null;
  claim?: {ok: boolean; message: string} | null;
  mail?: {ok: boolean; message?: string; skipped?: string} | null;
  qq?: WatchdogQqResult | null;
  webhook?: WatchdogWebhookResult | null;
  /** 已有一次检测在运行时返回 */
  skipped?: string;
}

export interface WatchdogWebhookResult {
  ok: boolean;
  /** HTTP 状态码（连不上时没有这个字段） */
  status?: number;
  skipped?: string;
  error?: string;
  url?: string;
  sent_at?: number;
}

export interface WatchdogQqResult {
  ok: boolean;
  message?: string;
  skipped?: string;
  error?: string;
  /** 已发送的目标 UMO */
  umo?: string;
}

export interface WatchdogState {
  last_run_at?: number;
  last_result?: WatchdogRunResult;
  last_error?: string;
  egress?: WatchdogEgress;
}

export interface WatchdogStatus {
  config: WatchdogConfig;
  state: WatchdogState;
  /** 现在是否已到下一次检测时间 */
  due: boolean;
  next_run_at: number | null;
}

export interface WatchdogConfigResponse {
  config: WatchdogConfig;
}

export interface WatchdogSaveResult {
  config: WatchdogConfig;
  mail_egress?: WatchdogEgress | null;
  warning?: string;
}

export interface WatchdogMailTest {
  ok: boolean;
  message?: string;
  skipped?: string;
  egress: WatchdogEgress;
}

/** AstrBot 平台适配器（`GET /api/v1/im/bots` 的返回项）。 */
export interface WatchdogQqBot {
  id?: string;
  name?: string;
  type?: string;
  [key: string]: unknown;
}

export interface WatchdogQqBotsResult {
  ok: boolean;
  error?: string;
  status?: number;
  bots?: WatchdogQqBot[];
}

export interface WatchdogQqTest extends WatchdogQqBotsResult {
  /** auth = 地址/密钥/scope 没过；send = 已通过鉴权，问题在 UMO 或发送 */
  stage?: 'auth' | 'send';
  message?: string;
  sent_at?: number;
  umo?: string;
}

/* ── 多平台（Trae 等，见 docs/multi-platform.md）─────────────
 *
 * 平台账号与 WorkBuddy 的 `Account` 是**两套形状**：后者是上游账号池里的
 * 一个文件（带 credits / cooling / 权重），前者是本端自己维护的凭据
 * （uid + token + refreshToken），字段少得多，而且**永远不含明文 token**。
 */

/** `GET /api/platforms` 的一项：平台能力清单。 */
export interface PlatformInfo {
  name: string;
  label: string;
  /** 网关兼容前缀：`trae/<model>` 仍然有效；分版本平台另有 `traecn/`、`traecom/` 别名 */
  model_prefix: string;
  supports_checkin: boolean;
  /** 能否查积分余额（Trae 走签到状态接口；没有积分概念的平台为 false） */
  supports_credits: boolean;
  /** 能否从本机客户端一键导入（读 IDE 的登录态） */
  supports_desktop_import: boolean;
  /**
   * 能否在网页里直接登录（后端在本机回环端口收授权回调）。
   * 只有「面板后端与浏览器同机」时才真的能用——远程部署会回调到用户自己的
   * 127.0.0.1，后端收不到。
   */
  supports_web_login: boolean;
  /**
   * 凭证是整段网页 Cookie（豆包 / DuMate / 灵犀）：为 true 时「手工导入」
   * 允许直接把整段 Cookie 粘进来，前端按 `{cookie: '...'}` 提交。
   * 缺省时前端退回自己的兼容名单（旧后端没有这个字段）。
   */
  supports_cookie_import?: boolean;
  /**
   * 能否把一段**裸凭据**（API Key / token）直接粘进来导入：为 true 时前端在
   * 「手工导入」里把裸串按 `{key: '...'}` 提交。与 `supports_cookie_import`
   * 并列——前者管整段 Cookie，后者管裸 token。
   * 缺省时前端退回兼容名单（旧后端没有这个字段）。
   */
  supports_key_import?: boolean;
  /**
   * 手工导入弹窗按「一段凭据一个输入框」渲染时的字段顺序。
   *
   * 取值是后端 `import_account` 接受的别名：`key`（模型 Bearer / API Key /
   * 主凭据）、`cookie`（网页会话）、`project_ak`（项目 AK）。空数组或缺省
   * 表示仍用整段 JSON / Cookie 文本域。旧后端没有这个字段，前端会自动退回
   * 文本域，不会把双凭据平台渲染成空表单。
   */
  import_fields?: string[];
  /**
   * 平台官网 / 登录入口，导入弹窗据此显示「打开官网」按钮。
   * 缺省（旧后端）时不显示按钮。分版本平台另给 `homepage_intl`。
   */
  homepage?: string;
  /** 分版本平台的国际版官网；当前是国内版时前端仍用 `homepage`。 */
  homepage_intl?: string;
  /**
   * 账号是否分国内版 / 国际版（Trae）。
   *
   * 为 true 时前端显示右上角的版本切换，并按账号 / 模型的 `realm` 过滤；
   * 导入与网页登录也要带上当前版本。WorkBuddy 的版本由内置上下文承担，
   * 不走这个字段。
   */
  supports_realm?: boolean;
  /**
   * 能否维护「积分消耗倍率」表（Trae：面板导入 / 导出 JSON）。
   * 服务器部署拿不到本机客户端快照时，靠导入的 JSON 提供默认倍率。
   */
  supports_model_rates?: boolean;
  /**
   * 能否维护「模型目录」表（Trae：面板导入 / 导出 JSON）。
   * 与倍率同构的三层来源：面板导入 > 本机客户端快照 > 内置默认值。
   */
  supports_model_catalog?: boolean;
  /**
   * 能否修改账号权重（非池化平台没有池内权重，为 false）。
   * 缺省按 true 处理，兼容旧后端。
   */
  supports_weight?: boolean;
  /**
   * 能否设置强制冷却（非池化平台没有冷却 API，为 false）。
   * 缺省按 true 处理，兼容旧后端。
   */
  supports_cooling?: boolean;
  /**
   * 能否「仅签到」：把账号从推理选号池里摘出去（不消耗积分），但保留
   * 签到与平台任务。缺省按 false 处理，旧后端没有这个能力。
   */
  supports_checkin_only?: boolean;
  /**
   * 能否给单个账号绑定出口线路（跟随号池 / 直连 / 指定线路）。
   * 国际站账号常需要境外出口；为 true 时账号行露出「代理线路」入口。
   */
  supports_proxy?: boolean;
  /**
   * 网页登录是否需要「粘贴回调地址」。Trae 的本机回环回调需要，Qoder 的
   * 设备授权轮询不需要（为 false）。
   */
  supports_login_callback?: boolean;
  /**
   * 能否用手机号 + 短信验证码登录（Loomy：验证码登录，以及微信未绑手机号
   * 时的补绑）。为 true 时前端在登录弹窗里显示「验证码登录」入口。
   */
  supports_login_code?: boolean;
  /**
   * 「一次验证码登录两个平台」入口（果办 OfficeAce / 码道 CodeArts）：
   * 必须经由本机登录器在同一隔离浏览器 profile 里串行完成两次 OAuth，
   * 不能由浏览器默认窗口完成。`order` 是入口决定的先后顺序。
   */
  dual_login?: {
    label: string;
    order: string[];
    endpoint: string;
  } | null;
  /**
   * 是否有「平台任务」面板（Loomy：签到 / 绑定邀请码 / 兑换兑换码）。
   * 这是任务页里的**平台专属动作**；任务页本身对所有平台都出现。
   */
  supports_tasks?: boolean;
  /**
   * 是否接入令牌自动续期（Trae / Qoder / MiniMax …）。
   * 为 true 时任务页显示「令牌续期」卡片、续期记录与立即刷新按钮。
   */
  supports_token_refresh?: boolean;
  /**
   * 能否导出账号（含明文凭据）为可再导入的 JSON。
   * 虚拟平台（组合 / WorkBuddy 成员）没有账号文件，为 false。
   */
  supports_export?: boolean;
  account_count: number;
  /** 单个平台坏掉时的原因（该平台其余字段仍然有效） */
  error?: string;
}

/**
 * 平台账号的对外形态（`server/platforms/trae/store.py: public_account`）。
 *
 * 脱敏由后端负责：`token_preview` 已经是 `abc123…7890`，没有 `token` /
 * `refreshToken` 字段。前端不要试图还原完整令牌——那说明后端漏了脱敏。
 */
export interface PlatformAccount {
  platform: string;
  uid: string;
  nickname: string;
  email: string;
  realm: string;
  /** 后端给的区域显示名（国内版 / 国际版） */
  realm_label: string;
  proxy: string;
  /** ISO 时间串（不是 epoch 秒，与 WorkBuddy 的 `expires_at` 不同） */
  expiredAt: string;
  refreshExpiredAt: string;
  /**
   * access token 是否由后端按需自动刷新（MiniMax Code）。
   *
   * 为 true 时 `expiredAt` 过期不代表账号不可用——适配器在每次使用前会换一份。
   * 判断「会不会掉线」要看 `refreshExpiredAt`（前端用 `platformExpiryOf`）。
   */
  token_auto_refresh?: boolean;
  has_token: boolean;
  has_refresh_token: boolean;
  token_preview: string;
  /** 是否有对话凭据（API Key）。Discovery 可以只绑控制台 Token，只签到不对话。 */
  has_api_key?: boolean;
  /** 是否有控制台 Token（墨点余额 / 免费墨点领取）。Discovery 专属。 */
  has_console_token?: boolean;
  /** 控制台 Token 的脱敏预览（与 `token_preview` 同一口径） */
  console_token_preview?: string;
  /** 是否有网页 Cookie（签到 / 每日登录积分）。白鹿 / 墨宝 / Tabbit / Meoo 等。 */
  has_cookie?: boolean;
  /** 只有网页 Cookie、访问令牌待自动换出（ModelScope / AStudio）。 */
  key_auto?: boolean;
  /** 是否有项目 AK（Meoo 调模型网关的凭证）。 */
  has_project_ak?: boolean;
  /** 项目 AK 的脱敏预览（与 `token_preview` 同一口径） */
  project_ak_preview?: string;
  /**
   * desktop = 一键导入自本机客户端（刷新后会回写 IDE）；web = 网页登录；manual = 手工粘贴；
   * coze = 复用 Coze 桌面端的共享登录态（Cookie 模式，无 refreshToken）。
   */
  source: 'desktop' | 'web' | 'manual' | 'coze';
  /** 字节融合账号 ID（Trae businessUid == Coze user_id_str），相等即同一账号 / 积分池。 */
  shared_uid?: string;
  business_uid?: string;
  old_uid?: string;
  auth_mode?: 'token' | 'cookie';
  /**
   * 上游应用 id（豆包）：`1044603` = 桌面客户端当前 aid（旧版 `582478` 同为桌面），
   * `497858` = 网页版。
   * 网页版账号不支持接口签到（会被上游 710010702 拒绝），批量签到会跳过它。
   */
  local_app_id?: string;
  createdAt: number;
  updatedAt: number;
  refreshedAt: string;
  lastRefreshError: string;
  /** 设备指纹摘要（userId / machineId / deviceId…），诊断用，不含 token */
  fingerprint: Record<string, string>;
  /**
   * 账号权重（0 = 未设置，等价 1.0）。与 WorkBuddy 账号的 `auth.weight`
   * **同一口径**（0.1–100）。它决定同一平台内多个账号之间的分摊比例。
   */
  weight: number;
  /** 临时冻结（停用）：退出选号与批量任务，凭据仍保留 */
  disabled: boolean;
  disabled_reason: string;
  /** 冻结时刻（epoch 秒；0 = 没有记录） */
  disabled_at: number;
  /** 仅签到：退出推理选号（不消耗积分），签到与平台任务照常 */
  checkin_only: boolean;
  /** 强制冷却：期间不会被选号，到期自动恢复 */
  cooling: boolean;
  /** 冷却截止时刻（epoch 秒；0 = 未冷却） */
  cooling_until: number;
  /** 冷却剩余秒数（0 = 未冷却） */
  cool_remaining_sec: number;
  cooling_reason: string;
  /**
   * 上次签到的本地状态。各平台字段不完全一致（按需读取）：
   * 小浣熊额外给出 `checked_day`（实际统计到的发放日）与 `bills_scanned`。
   */
  checkin?: {
    last_at?: number;
    last_result?: string;
    continuous_days?: number | null;
    reward?: number | string | null;
    checked_day?: string;
    bills_scanned?: number;
    /** 小浣熊 1.3.x：`claimable` = 今天还需在客户端过验证码领取；`claimed` = 已领 */
    claim_status?: string;
    /** 小浣熊 1.3.x：本次可领取 / 已领取的积分数 */
    claim_points?: number;
    /** MiniMax：连签天数 */
    streak?: number | null;
    /** CodeArts：签到活动明细 */
    campaigns?: unknown[];
  } | null;
}

/** 平台模型（`/api/platforms/{name}/models` 的一项，形状与 OpenAI 的 model 一致）。 */
export interface PlatformModel {
  /** 带平台前缀的对外名（`traecn/glm-5.2`、`qodercom/Qwen3.8-Max`）——客户端要填的就是它 */
  id: string;
  object: string;
  created: number;
  owned_by: string;
  name: string;
  platform: string;
  realm: string;
  /**
   * 该模型可用的版本。当前接口**按区域各列一条**，数组通常是单元素
   * （`['cn']` / `['intl']`）；兼容旧接口的双区合并条目（`['cn', 'intl']`）。
   * 缺省表示只看 `realm`；有值时优先按数组过滤。
   */
  realms?: string[];
  context_window: number;
  max_tokens: number;
  supports_reasoning: boolean;
  /**
   * 支持的推理档位（如 `['low', 'high', 'max']`）；空数组 / 缺省 = 未提供。
   * 目前来自 Kilo 的 `reasoning_options` 与 DuMate 的白名单后端。
   */
  efforts?: string[];
  modalities: {input: string[]};
  /** 上游真正认的裸模型名（`deepseek-V3`） */
  model_name: string;
  /**
   * 「积分消耗速度」：同一 prompt 在这个模型上的扣费倍数（`0.06` = 0.06 ×）。
   *
   * 只有平台能读到倍率时才有值（Trae 从本机客户端快照里取）；`null` = 未知，
   * 不要当成 0（0 会被读成「这个模型不扣积分」）。
   */
  credit_ratio?: number | null;
  /**
   * 客户端模型选择器里是否展示该模型。`false` 只是不展示，**仍可直接按 id
   * 调用**（小浣熊的三个 `raccoon-*` 内建路由位就是这样）。缺省按展示处理。
   */
  visible?: boolean;
}

/**
 * 积分消耗倍率表（`/api/platforms/{name}/model-rates`）。
 *
 * 三个来源按优先级合并：面板导入 > 本机客户端快照 > 内置默认值。
 * `sources` 只是条数统计，用来在界面上说明「这份值是从哪来的」。
 */
export interface PlatformModelRates {
  /** 模型 id → 倍率（已按上面三层合并） */
  rates: Record<string, number>;
  sources: {imported: number; desktop: number; bundled: number};
  /** 导入表落盘位置（只在排查时有用） */
  imported_path?: string;
  /** 导入时间（没有导入过就是空串） */
  imported_at?: string;
}

/**
 * 模型目录（`/api/platforms/{name}/model-catalog`）。
 *
 * 只返回「各来源条数 + 合并后总数」，明细仍由 `/models` 提供——面板已经有一份
 * 完整模型表，再返回一遍只会让两个列表打架。优先级同样三层：面板导入 >
 * 本机客户端快照 > 内置默认值。
 */
export interface PlatformModelCatalog {
  sources: {imported: number; desktop: number; bundled: number};
  /** 合并后的模型总数 */
  total: number;
  /** 导入表落盘位置（只在排查时有用） */
  imported_path?: string;
  /** 导入时间（没有导入过就是空串） */
  imported_at?: string;
}

/** 平台用量（两个上游接口各自独立，可能一个成功一个失败）。 */
export interface PlatformUsage {
  uid: string;
  realm: string;
  session_usage: Record<string, unknown> | null;
  entitlement: Record<string, unknown> | null;
  /**
   * Loomy：近 7 日消耗统计（`GET /points/usage`）。
   * 上游返回不自洽（桶数不是 7 / 求和对不上）时为 null。
   */
  daily_usage?: {
    days: {date: string; points: number}[];
    today: string;
    timezone: string;
    /** 7 日合计 */
    total: number;
    /** 今日消耗 */
    current: number;
    /** 昨日消耗 */
    yesterday: number;
    /** 日均 */
    average: number;
    /** 今日占 7 日比例（0~1） */
    today_share: number;
    /** 今日较昨日涨跌幅（%）；昨日为 0 时为 null */
    change_percent: number | null;
  } | null;
  /** DuMate：对话消耗（按会话记账，来自 `/points/records/usage`） */
  consumed?: {
    /** 今日消耗积分（正数） */
    today: number;
    today_records: number;
    /** 近 7 天消耗积分（含今天） */
    week: number;
    week_records: number;
    /** 近 7 天最近若干条明细（points 为负值） */
    recent?: {
      at?: number | null;
      points?: number | null;
      conversation?: string;
      package_id?: string;
    }[];
    /** DuMate：这些消耗是否已计入「积分收支」的支出（由平台设置决定） */
    ledger?: boolean;
    /** 入账时回溯同步的窗口（天）；未开启时为 0 */
    ledger_days?: number;
    /**
     * 本平台有没有「对话消耗入账」这个开关。
     * 只有 DuMate 有；Accio 恒为 false —— 界面据此不显示「可在上游配置开启」
     * 这类指向不存在开关的提示。
     */
    ledger_supported?: boolean;
  };
  /**
   * Accio：每一批积分的来源与有效期（「奖励明细」）。
   * 上游时间戳是**毫秒**；`type=DAILY_REWARD` 表示每日自动发放。
   */
  grants?: {
    id: string;
    source: string;
    sourceName: string;
    type: string;
    amount: number;
    /** 发放时刻（毫秒 epoch）；上游没给时为 0 */
    grantedAt: number;
    /** 到期时刻（毫秒 epoch）；上游没给时为 0 */
    expiresAt: number;
    reason: string;
  }[];
  errors: {endpoint: string; code: string; message: string}[];
}

/**
 * 平台的调度设置（`/api/platforms/{name}/settings`）。
 *
 * 两组口径互不相干：
 *   · `max_in_flight` —— **单账号**推理并发（每个账号最多几个在途请求，默认 1，0 = 不限）；
 *     总吞吐 = 该上限 × 可用账号数。Trae 严格按账号占位；Qoder 由内置网关
 *     选号，按「单账号上限 × 可用账号数」折算成整池总闸门。
 *   · `checkin_*` —— **批量签到**节奏：同时签到的账号数 + 相邻两个账号开始
 *     签到之间的随机间隔（秒，0 = 不间隔）。
 */

/** 数值型运行参数：与后端 `platforms/settings.py` 的 `_INT_FIELDS` 同名同口径。 */
export type PlatformNumericField =
  | 'request_timeout' | 'idle_timeout' | 'max_accounts_try'
  | 'session_affinity_ttl'
  // Loomy：保底积分（低于该值的账号只作最后候选）
  | 'min_credits'
  // DuMate：对话消耗入账的回补窗口（天）
  | 'usage_sync_days'
  // DuMate：每日自动抽奖的整点（0-23）
  | 'auto_draw_hour'
  // Trae：模型目录缓存 / 刷新退避
  | 'catalog_ttl' | 'catalog_retry_ttl' | 'catalog_timeout'
  | 'catalog_backoff_base' | 'catalog_backoff_max'
  // Trae：积分查询
  | 'credits_ttl' | 'credits_timeout'
  // Trae：429 / 5xx 冷却（0 = 旧行为：直接上抛）
  | 'cooldown_429' | 'cooldown_5xx'
  // 小浣熊：模型级限流冷却 / 同账号请求最小间隔
  | 'cooldown_model_rate' | 'request_interval'
  // Trae：SOLO 通道的默认输出预算
  | 'solo_max_tokens'
  // 积分倍率：本平台原生积分 → 面板统一积分（小数，默认 1）
  | 'credit_scale';

/** 布尔开关：会话 / 回写 / 本地 Web 工具 + Trae 的协议兼容开关。 */
export type PlatformSwitchField =
  | 'session_affinity' | 'desktop_sync' | 'web_tools'
  // DuMate：把对话扣费计入积分收支（默认关闭）
  | 'usage_ledger'
  // DuMate：每天到点把有次数的账号抽完（默认开启，次数过期作废）
  | 'auto_draw'
  | 'native_tools' | 'text_tool_rescue' | 'text_tool_tags'
  | 'tool_protocol_hint' | 'degenerate_call_error' | 'rescue_tail_strict'
  | 'reasoning_effort' | 'reasoning_as_content'
  | 'empty_output_error' | 'strict_stream_end';

/** 枚举型开关：空串统一表示「跟随上游 / 网关默认」。 */
export type PlatformEnumField =
  | 'tool_echo_mode' | 'anthropic_thinking' | 'structured_tool_history'
  | 'image_transcode' | 'credit_meter';

export type PlatformSettingField =
  | PlatformNumericField | PlatformSwitchField | PlatformEnumField;

/**
 * 平台设置页顶部「概况」卡的数据（后端本地读账号池 + 积分快照，不查上游）。
 *
 * 积分合计是**快照**，`snapshot_at` 是登记时刻；`next_expire_at` 取快照里
 * 最近的一笔到期。`error` 非空表示账号列表读不到（内置网关没起来），
 * 此时其余计数为 0，界面应显示原因而不是「0 个账号」。
 */
export interface PlatformSettingsOverview {
  accounts: number;
  /** 当前参与推理选号的账号数（不含停用、仅签到与冷却中） */
  active: number;
  checkin_only: number;
  disabled: number;
  cooling: number;
  /** 已登记余额的合计；没有任何登记时为 null */
  credits: number | null;
  /**
   * 合计的单位：`usd`（Kilo / Trae 国际版的美元额度）或 `credits`（积分）。
   * 整批账号都是美元时才标 `usd`，混合单位退回 `credits`。
   */
  credits_unit?: 'usd' | 'credits';
  /** 有余额登记的账号数 */
  credits_known: number;
  /** 积分快照的登记时刻（epoch 秒；0 = 还没登记过） */
  snapshot_at: number;
  /** 快照里最近的一笔到期时刻（epoch 秒） */
  next_expire_at: number | null;
  /** 账号列表读不到时的原因 */
  error: string | null;
}

export interface PlatformSettings {
  platform: string;
  /** 每个账号的在途请求上限（默认 1，0 = 不限）；总量 = 该值 × 可用账号数 */
  max_in_flight: number;
  limits: {min: number; max: number};
  /** 同时进行签到的账号数（默认 1） */
  checkin_concurrency: number;
  /** 相邻两个账号开始签到之间的随机间隔下限 / 上限（秒，默认 8–25） */
  checkin_delay_min: number;
  checkin_delay_max: number;
  /** 签到节奏的可填范围（界面据此校验） */
  checkin_limits: {
    concurrency_min: number;
    concurrency_max: number;
    delay_min: number;
    delay_max: number;
  };
  /** 单次上游请求的读超时（秒，默认 300） */
  request_timeout: number;
  /** 流式响应连续多久没有新数据就中止（秒，默认 60） */
  idle_timeout: number;
  /** 单次对话最多尝试几个账号（仅部分平台支持，默认 3） */
  max_accounts_try: number;
  /** 保底积分（仅 Loomy，默认 5000）：低于该值的账号只作最后候选；0 = 关闭 */
  min_credits: number;
  /** DuMate：对话消耗入账时回溯同步最近多少天（1–90，默认 7） */
  usage_sync_days: number;
  /** DuMate：是否把对话扣费计入积分收支（默认关闭 = 只在用量弹窗展示） */
  usage_ledger: boolean;
  /** DuMate：是否每天到点自动抽奖（默认开启） */
  auto_draw: boolean;
  /** DuMate：自动抽奖的整点（0–23，默认 10 点） */
  auto_draw_hour: number;
  /** 同一会话是否固定到同一账号（仅 Trae，默认开启） */
  session_affinity: boolean;
  /** 会话亲和的滑动 TTL（秒，默认 30 分钟） */
  session_affinity_ttl: number;
  /** 刷新令牌后是否写回本机客户端（仅 Trae，默认开启） */
  desktop_sync: boolean;
  /** 模型目录缓存时长（秒，仅 Trae，默认 6 小时） */
  catalog_ttl: number;
  /** 目录刷新失败后多久不再尝试（秒，默认 10 分钟） */
  catalog_retry_ttl: number;
  /** 首次隐式拉取目录的超时（秒，默认 10） */
  catalog_timeout: number;
  /** 目录刷新失败的指数退避起点 / 封顶（秒） */
  catalog_backoff_base: number;
  catalog_backoff_max: number;
  /** 账号积分缓存（秒，默认 60）与查询超时（秒，默认 20） */
  credits_ttl: number;
  credits_timeout: number;
  /** 429 / 5xx 时冻结账号的秒数（0 = 不冻结、直接上抛，默认 0） */
  cooldown_429: number;
  cooldown_5xx: number;
  /** 小浣熊：模型级限流（user_model_rate_limited）冷却秒数（0 = 内置默认 25 分钟） */
  cooldown_model_rate: number;
  /** 小浣熊：同一账号相邻对话请求的最小间隔（毫秒，0 = 不间隔） */
  request_interval: number;
  /** SOLO 通道的默认输出预算（token；客户端显式传 max_tokens 时以客户端为准） */
  solo_max_tokens: number;
  /**
   * 积分倍率（默认 1）：面板统一积分 = 本平台积分 × 倍率。
   * 网关记账、积分收支与密钥的积分限额都按统一积分计算；平台自己的
   * 签到 / 任务记录仍显示上游原生积分。
   */
  credit_scale: number;
  /**
   * 实扣积分口径：空串 = 不计量，`delta` = 前后累计求差，`detail` = 按会话明细。
   * 未保存过时跟随 `TF_TRAE_CREDIT_METER`。
   */
  credit_meter: string;
  /**
   * Trae 协议兼容开关（原先只能靠 `TF_TRAE_*` 环境变量改）。未保存过时回显
   * 环境变量的现值；保存过就以面板为准。
   */
  native_tools: boolean;
  text_tool_rescue: boolean;
  text_tool_tags: boolean;
  tool_protocol_hint: boolean;
  degenerate_call_error: boolean;
  rescue_tail_strict: boolean;
  reasoning_effort: boolean;
  reasoning_as_content: boolean;
  empty_output_error: boolean;
  strict_stream_end: boolean;
  /**
   * Qoder 内置网关的协议兼容开关：空串 = 跟随网关默认。
   * 这些值由网关**每次请求现读**，保存后立即生效。
   */
  tool_echo_mode: string;
  anthropic_thinking: string;
  structured_tool_history: string;
  image_transcode: string;
  /** 本地 Web 工具（仅 Qoder，默认关闭）：唯一由模型驱动出网的能力 */
  web_tools: boolean;
  /** 枚举字段的可选值（含空串 = 跟随默认） */
  enum_choices?: Partial<Record<PlatformEnumField, string[]>>;
  /** 以上数值字段的可填范围 */
  runtime_limits: Record<PlatformNumericField, {min: number; max: number}>;
  /** 当前平台真正支持的字段；不支持的不要显示，而不是让用户点了才收到 400 */
  capabilities: Record<PlatformSettingField, boolean>;
  /** 顶部概况卡：账号池状态 + 已登记积分（本地读，不发上游） */
  overview?: PlatformSettingsOverview;
}

/** 跨平台模型目录里的一项（一个平台一份）。 */
export interface PlatformCatalogPlatform {
  name: string;
  label: string;
  models: PlatformModel[];
  /**
   * 该平台是否分版本（Trae / MiniMax / Qoder 的 `traecn` / `traecom`）。
   *
   * 分版本平台的同一个裸模型可能在两个版本都存在；组合编辑页据此显示
   * 「版本」选择器。非分版本平台（WorkBuddy）的版本写在模型名前缀里，
   * 不需要也不接受额外的 realm。
   */
  realm_aware?: boolean;
  /** 该平台取目录失败时的原因；此时 `models` 为空，其余平台照常可用 */
  error?: string;
  /**
   * 权重是**池级**的（如 WorkBuddy）：成员的 `weight` 只决定组合内选到它的概率，
   * 与账号怎么分流是两个口径。界面据此提示，避免让人以为能在这里调账号权重。
   */
  pool_weight?: boolean;
}

/** 跨平台模型目录（组合配置选成员时用）。 */
export interface PlatformCatalog {
  platforms: PlatformCatalogPlatform[];
}

/**
 * 组合里的一个成员：`<platform>/<model>` + 权重。
 *
 * 成员**不要求同名**：`combo/fast` 可以挂 `trae/deepseek-V3` 与别家的等价模型。
 */
export interface ComboMember {
  platform: string;
  model: string;
  /**
   * 成员固定走的版本（`cn` / `global`）。
   *
   * 分版本平台的同一个裸模型可能在两个版本都存在（MiniMax / Trae / Qoder），
   * 只有裸名时请求会由平台在账号池里自行分摊。留空 = 不指定，沿用平台原有
   * 的自动判断；选了版本则该成员只走对应版本的账号池。
   */
  realm?: 'cn' | 'global';
  /** 相对权重（0.1–100）：3:1 表示长期大约 3/4 的请求走第一个 */
  weight: number;
  enabled: boolean;
}

/**
 * 一个模型组合：对外叫 `combo/<name>`。
 *
 * 每个请求只落到**一个**成员上（上游一次对话没法拆成两半计费），「多平台扣
 * 积分」指的是请求级的分摊，不是单请求拆账。
 */
export interface Combo {
  name: string;
  enabled: boolean;
  members: ComboMember[];
}
/**
 * 一个账号的积分余额（`/api/platforms/{name}/credits` 的一项）。
 *
 * 失败时只有 `uid` / `error` / `code`：某个号的令牌过期不该让整张表都变 0，
 * 界面显示「—」并把原因放进 title。
 */
export interface PlatformCreditsExpiry {
  /** 这一包**当前剩余**的积分（已扣掉该包自己的消耗，不是包的上限） */
  amount: number;
  /** 到期时刻（epoch 秒） */
  expire_at: number;
  /** 上游给的包名（新用户福利 / 每月登录赠送 / 签到奖励…） */
  label: string;
}

export interface PlatformCredits {
  uid: string;
  /** 主数字：套餐积分池的剩余量（Trae 客户端右上角那个数） */
  credits?: number;
  /** 剩余 / 总额 / 已用（`credits` 是 `remain` 取整；这两个给弹窗展示口径用） */
  remain?: number | null;
  limit?: number | null;
  used?: number | null;
  /** 签到奖池（单独一池，不能和主余额相加）；CodeArts 是「今日签到」且已并入余额 */
  checkin_credits?: number | null;
  /** 签到所得是否已经算在主余额里（CodeArts：不是独立奖池） */
  checkin_included?: boolean;
  checked_in?: boolean;
  /** 分批过期的权益包，按到期时间升序 */
  expires?: PlatformCreditsExpiry[];
  /** 最早到期的那个时刻（epoch 秒） */
  next_expire_at?: number | null;
  /** 主数字来源：entitlement / entitlement+checkin / checkin */
  source?: string;
  /**
   * Loomy：永久余额与当日额度（客户端「可用」= 两者之和）。
   * 上游只回 `balance` + `dailyBalance` 时，`credits` 已是两者相加，
   * 这两个字段给界面分别展示。
   */
  permanent?: number | null;
  daily?: number | null;
  /** 数值单位：`usd`（Kilo / Trae 国际版的美元余额），其余为 `credits`（积分） */
  unit?: 'usd' | 'credits';
  realm?: string;
  /** 本次查询成功时的登记时刻（epoch 秒） */
  registered_at?: number;
  /** 查询失败时：上一次成功登记的值（界面须用 `~` 等方式标成旧值） */
  last_credits?: number;
  /** 上一次成功登记的时刻（epoch 秒） */
  last_registered_at?: number | null;
  /** 上一次成功登记时的到期明细（失败回退时照常画有效期） */
  last_expires?: PlatformCreditsExpiry[];
  /** 上一次成功登记时的最早到期时刻（epoch 秒） */
  last_next_expire_at?: number | null;
  error?: string;
  code?: string;
  /** 部分接口失败但仍有可用数字时的明细 */
  errors?: {code: string; message: string}[];
}

/** 批量积分查询结果。 */
export interface PlatformCreditsResult {
  platform: string;
  credits: PlatformCredits[];
}

/** 单个账号的签到结果（`client.claim_checkin`）。 */
export interface PlatformCheckinResult {
  ok: boolean;
  checked_in: boolean;
  /** 今天此前已经签过（幂等：不是失败） */
  already: boolean;
  credits: number;
  earned_credit: number;
  message: string;
  uid: string;
  realm: string;
  /** 豆包：本次实际拿到的奖励文案（没有奖励时为空串） */
  reward?: string;
  /** 豆包：连签天数（上游没给时为 null） */
  continuous_days?: number | null;
  /** 豆包：上游原始错误码（只在被拒时出现，例如 710010702） */
  upstream_code?: number | string | null;
  /** 豆包：被拒时回查到的只读签到面板（今日是否已签 / 连签 / 待领额度） */
  status?: PlatformCheckinStatus | null;
  /** 小浣熊 1.3.x：`claimable` / `claimed` / `failed`（空串 = 账号没有显式领取入口） */
  claim_status?: string;
  /** Loomy：签到响应里下发的「自己名下的邀请码」 */
  invite_codes?: PlatformInviteCode[];
}

/** 豆包：`/alice/ug/campaign/v3/detail/` 的只读签到状态（被拒时用于回查）。 */
export interface PlatformCheckinStatus {
  /** 是否真的读到了活动面板（false = 网络 / 上游结构变化，不能当成「没有活动」） */
  known: boolean;
  /** 当前账号是否投放了每日签到活动 */
  available: boolean;
  checked_in_today: boolean | null;
  continuous_days: number | null;
  reward_amount: number | null;
  total_days: number | null;
  message: string;
}

/** 邀请码（Loomy `points/first-login` 的 `invitationCodes` 条目）。 */
export interface PlatformInviteCode {
  inviteCode?: string;
  status?: string;
  usedCount?: number;
  maxUses?: number;
  [key: string]: unknown;
}

/** 账号的邀请码激活状态（Loomy `GET /points/activation`）。 */
export interface PlatformActivation {
  /** true = 已绑定邀请码，此时不能再绑 */
  activated?: boolean;
  /** 已绑定的邀请码 */
  applied_invitation_code?: string;
  /** AutoClaw：主活动（优先取进行中的那个） */
  activity?: PlatformFissionActivity | null;
  /** AutoClaw：上游返回的全部活动 */
  activities?: PlatformFissionActivity[];
  /** AutoClaw：是否存在进行中的活动 */
  has_activity?: boolean;
  /** 上游原始 data（排障用） */
  raw?: Record<string, unknown>;
  /** 查询失败时的原因 */
  error?: string;
  code?: string;
}

/** 裂变活动（AutoClaw `fission-v2/online-activity-info`）。 */
export interface PlatformFissionActivity {
  activity_id?: string;
  business?: string;
  enabled?: boolean;
  /** 是否在进行中（按 `starts_at`/`ends_at` 与当前时间算） */
  active?: boolean;
  status?: string;
  /** 开始 / 结束时刻（epoch 秒） */
  starts_at?: number;
  ends_at?: number;
  /** 邀请人可得积分 */
  inviter_reward?: number;
  /** 被邀请人可得积分 */
  invitee_reward?: number;
  /** 邀请人奖励上限（次数） */
  inviter_limit?: number;
  placements?: string[];
}

/**
 * 邀请入口（AutoClaw `conf-get` 的 `settings_page.credits.invite_fission`）。
 *
 * 官方 `renderUrlTemplate` 会把 `{{token}}` 等占位符填成本人凭证后
 * `window.open`，所以这条链接是「打开我的邀请页」的入口，**不是**可直接转发
 * 给别人的分享链接。AutoClaw 也没有「查看自己邀请码」的读接口。
 */
export interface PlatformInviteEntry {
  /** 模板里 `{{activity_id}}` 被替换成的活动 id */
  activity_id?: string;
  /** 上游原始模板（含占位符） */
  url_template?: string;
  /** 已按官方语义渲染好的链接；取不到活动或账号信息时为空串 */
  url?: string;
  /** 上游给的入口文案（一般 ≤32 字） */
  text?: string;
}

/** 任务面板里缓存的签到明细。 */
export interface PlatformTaskCheckin {
  ok?: boolean;
  already?: boolean;
  balance?: number | null;
  permanent?: number | null;
  daily?: number | null;
  daily_quota?: number | null;
  message?: string;
  /** 最近一次**真正到账**的签到奖励（重复点击不清零） */
  earned_credit?: number;
  /** 本次动作的实际到账额（重复点击为 0） */
  earned_this_run?: number;
  /** 上面这笔奖励的到账时刻（epoch 秒） */
  earned_at?: number | null;
  credits?: number;
  /** DuMate：累计签到次数 */
  total_times?: number | null;
  /** DuMate：累计签到积分 */
  total_points?: number | null;
  /** DuMate：本月签到积分 */
  month_points?: number | null;
  /** DuMate：本月已签到的日期列表 */
  sign_in_days?: unknown[];
  /** 灵犀：连签天数（上游 `extra.consecutive_days`） */
  continuous_days?: number | null;
  /** AutoClaw：签到卡是否对当前账号可见 */
  visible?: boolean | null;
  /** AutoClaw：`claim_status`（`unclaimed` / `claimed` / `processing`） */
  claim_status?: string;
  /** AutoClaw：本周期可领总额 */
  claimable_amount?: number | null;
  /** AutoClaw：今日单日额度 */
  daily_amount?: number | null;
  /** AutoClaw：目标连续天数 */
  target_days?: number | null;
  /** AutoClaw：连签上限（`projected_max_streak_days`） */
  max_days?: number | null;
  /** AutoClaw：签到卡业务日期（`YYYY-MM-DD`） */
  biz_date?: string;
}

/** Loomy 新手任务的一项（`onboarding/tasks` 的 `data.tasks` 展开）。 */
export interface PlatformOnboardingTask {
  /** 上游 key：`first_message` / `pick_skill` / … */
  key: string;
  /** 是否已完成 */
  done: boolean;
  /** 完成可得积分 */
  reward: number;
  /** 需服务端核实证据（loomy-core），本仓库不能直接领 */
  server_verified?: boolean;
}

/** Loomy 新手任务清单（`GET /onboarding/tasks`）。 */
export interface PlatformOnboarding {
  tasks: PlatformOnboardingTask[];
  /** 已获得积分 */
  earned?: number;
  /** 总奖励积分 */
  total?: number;
  /** 读取失败时的原因（此时 `tasks` 为空） */
  error?: string;
  code?: string;
}

/** `GET /api/platforms/{name}/accounts/{uid}/tasks`：任务面板状态。 */
export interface PlatformTaskStatus {
  uid: string;
  nickname?: string;
  realm?: string;
  /** Loomy：邀请码激活状态（DuMate 没有这个概念） */
  activation?: PlatformActivation;
  /** 上次同步到的签到结果（null = 还没同步过） */
  checkin?: PlatformTaskCheckin | null;
  invite_codes?: PlatformInviteCode[];
  /** AutoClaw：「打开我的邀请页」入口（已渲染的链接 + 文案） */
  invite_entry?: PlatformInviteEntry | null;
  /** 上次同步时刻（epoch 秒） */
  synced_at: number;
  /** Loomy：邀请码列表读取失败时的原因（null = 正常） */
  invite_error?: {error?: string; code?: string} | null;
  /** Loomy：新手任务清单（`onboarding/tasks` 只读快照） */
  onboarding?: PlatformOnboarding | null;
  /** DuMate：成长任务（扁平列表，便于统计进度） */
  tasks?: PlatformTaskItem[];
  /** DuMate：按分组展示的成长任务 */
  task_groups?: PlatformTaskGroup[];
  /** DuMate：抽奖状态（没有活动 / 读取失败时为 null） */
  draw?: PlatformDrawStatus | null;
  /** DuMate：邀请码与邀请统计 */
  invite?: PlatformInviteStatus;
  /** MoBook：活跃签到奖励与补签卡概览 */
  active?: PlatformActiveOverview | null;
  /** MoBook：活跃统计 */
  active_stat?: PlatformActiveStat | null;
  /** MoBook：活跃档位奖励清单 */
  active_rewards?: PlatformActiveReward[];
  /** MoBook：当前可用补登卡数 */
  makeup_cards?: number | null;
  /** MoBook：当月活跃记录（对话日 / 补登日） */
  active_records?: PlatformActiveRecord[];
  /** MoBook：活跃地图所在月份（YYYY-MM） */
  active_month?: string;
  /** MoBook：本月已对话日（1-31） */
  dialogued_days?: number[];
  /** MoBook：本月补登日（1-31） */
  makeup_days?: number[];
  /** MoBook：本月可补登日期（YYYY-MM-DD，已过去的未对话日） */
  makeup_options?: string[];
  /** MoBook：今天是否已对话 */
  today_dialogued?: boolean;
  /** MoBook：全年活跃统计 */
  year_active?: PlatformActiveYear | null;
  /** MoBook：全年活跃率（0-1） */
  active_rate?: number | null;
  /** DuMate：单路读取失败的明细（面板照常显示其它分段） */
  errors?: PlatformTaskEndpointError[];
}

/** 成长任务的一条（DuMate `/activity/growth-plan/tasks`）。 */
export interface PlatformTaskItem {
  task_id: string;
  task_type?: string;
  title?: string;
  sub_title?: string;
  query?: string;
  suite_name?: string;
  jump_link?: string;
  reward_count?: number;
  reward_points?: number;
  repeat_count?: number;
  completed_count?: number;
  /** completed_count >= repeat_count */
  done?: boolean;
  /** QUERY_INPUT / USE_SKILL：后端可以自动完成 */
  auto?: boolean;
  /**
   * 后端当前能推进的动作（MoBook）：
   * `accept` = 领取任务（addUserTask）、`claim` = 领取墨滴（earnUserTaskPoint）。
   * 其它平台没有这个字段，按钮仍按 `auto` 显示「完成」。
   */
  action?: string;
  /** 任务所属活动是否仍在有效期内（MoBook；false 时不再给按钮） */
  active?: boolean;
  /** 不能自动完成的原因（invite / subscription / client / expired），供界面提示 */
  manual_reason?: string;
  /** MoBook：规则类型码 / 名称（用于「去完成」时提示任务形态） */
  rule_type?: number | null;
  rule_code?: string;
  rule_name?: string;
  product_name?: string;
  skill_name?: string;
  /** MoBook：公众号 / 服务号任务二维码图片地址 */
  qr_code_url?: string;
  display_terminal?: string[];
  group_code?: string;
  group_name?: string;
  /** 平台原始状态（灵犀：`incomplete` / `claimable` / `claimed`） */
  status?: string;
  /** 执行结果（`results[]` 里用）：是否成功 / 是否本来就已完成 */
  ok?: boolean;
  already?: boolean;
  code?: string;
  error?: string;
  skipped?: boolean;
}

/** 成长任务分组。 */
export interface PlatformTaskGroup {
  group_code?: string;
  group_name?: string;
  tasks: PlatformTaskItem[];
}

/** 单路读取失败（任务面板是尽力而为，不因一路失败整页报错）。 */
export interface PlatformTaskEndpointError {
  endpoint: string;
  code?: string;
  message: string;
}

/** MoBook：活跃签到档位奖励（入门 / 进阶 / 巅峰）。 */
export interface PlatformActiveReward {
  id?: string;
  reward_id?: number;
  user_active_reward_id?: number;
  type?: number | null;
  name?: string;
  reward_name?: string;
  status?: string;
  status_code?: number | null;
  available?: boolean;
  /** 连续活跃天数是否已达到该档位（含已领取 / 已兑换） */
  reached?: boolean;
  /** 解锁所需连续活跃天数（7 / 14 / 28） */
  unlock_days?: number | null;
  ink_drops?: number;
  makeup_cards?: number;
  ext?: Record<string, unknown>;
}

/** MoBook：当月活跃地图的一条记录。 */
export interface PlatformActiveRecord {
  id?: number | string;
  active_time?: string;
  makeup?: boolean;
}

/** MoBook：全年活跃统计（`queryUserYearActiveStat`）。 */
export interface PlatformActiveYear {
  active_days?: number;
  active_rate?: number;
  raw?: Record<string, unknown>;
}

/** MoBook：活跃统计（活跃天数 / 补登卡 / 已兑换档位）。 */
export interface PlatformActiveStat {
  stat_id?: number | string | null;
  id?: number | string | null;
  active_days?: number;
  makeup_cards?: number;
  makeup_card_counts?: number;
  redeem_counts?: number;
  current_reward?: PlatformActiveReward | null;
}

export interface PlatformActiveOverview {
  stat?: PlatformActiveStat;
  rewards?: PlatformActiveReward[];
  active_days?: number;
  makeup_cards?: number;
  redeem_counts?: number;
  dialogued_days?: number[];
  makeup_days?: number[];
  today_dialogued?: boolean;
  year_active?: PlatformActiveYear | null;
}

/** 抽奖状态（DuMate `/activity/growth-plan/draw/status`）。 */
export interface PlatformDrawStatus {
  /** null / undefined = 上游没给，不等于 0 次 */
  remaining_draws?: number | null;
  prizes?: Record<string, unknown>[];
  my_prizes?: Record<string, unknown>[];
  winning_records?: Record<string, unknown>[];
}

/** 邀请码与邀请统计（DuMate `/invitation_code/*`）。 */
export interface PlatformInviteStatus {
  invitation_code?: string;
  type?: string;
  created_at?: number;
  invite_message?: string;
  invited_count?: number;
  total_points?: number;
  /** 邀请码生成时间距今是否在 7 天内（null = 未知） */
  within_7_days?: boolean | null;
  error?: string;
}

/** 任务动作的执行结果（签到 / 绑定邀请码 / 兑换）。 */
export interface PlatformTaskResult extends Partial<PlatformTaskStatus> {
  ok?: boolean;
  desc?: string;
  message?: string;
  invite_code?: string;
  account?: string;
  data?: Record<string, unknown>;
  /** DuMate：抽奖返回 */
  draw_record_id?: string;
  remaining_draws?: number;
  prize?: Record<string, unknown> | null;
  prize_name?: string;
  prize_type?: string;
  needs_claim?: boolean;
  /** DuMate：一批任务的逐项结果 */
  results?: PlatformTaskItem[];
  done_count?: number;
  new_count?: number;
  already_count?: number;
  skipped_count?: number;
  fail_count?: number;
  task_total?: number;
  task_done?: number;
  auto_pending?: number;
  /** Loomy：领取的新手任务 key */
  task_id?: string;
  /** Loomy：该任务此前已领过 */
  already_completed?: boolean;
  /** Loomy：领取后余额 */
  balance?: number | null;
  /** MoBook：兑换的活跃奖励 id */
  reward_id?: number | string;
  /** MoBook：本次兑换成功的奖励数 */
  redeemed_count?: number;
  /** MoBook：补签的日期 / 时间 */
  makeup_time?: string;
  makeup_date?: string;
  result?: Record<string, unknown>;
}

/** 批量签到里每个账号的结局。 */
export interface PlatformCheckinAllResult {
  platform: string;
  total: number;
  ok: number;
  results: {
    uid: string;
    ok: boolean;
    message: string;
    code?: string;
    result?: PlatformCheckinResult;
  }[];
}

/**
 * 网页登录会话（`POST /api/platforms/{name}/login/start`）。
 *
 * `url` 是要在浏览器里打开的授权页；`login_id` 用于轮询与取消。
 * 后端在 `127.0.0.1:<随机端口>` 起临时服务收回调，所以**必须同机**。
 */
export interface PlatformLoginStart {
  platform: string;
  login_id: string;
  url: string;
  /**
   * 扫码登录的二维码图片地址（Loomy 微信扫码）。
   *
   * 有值时面板内嵌显示二维码，**不**自动打开 `url`；为空时退回
   * 「打开授权页 + 粘贴回调」的旧流程（Trae / Qoder）。
   */
  qr?: string;
  /** 后端给的初始状态文案（Loomy：「正在获取二维码…」）；其它平台为空。 */
  message?: string;
  /** 登录方式：`qr` 扫码 / `sms` 短信验证码（Loomy，其它平台恒为 qr）。 */
  mode?: 'qr' | 'sms';
  /** 直连上游的授权页地址（DevEco 调试 / 兼容用；正常走 `url` 中继入口）。 */
  direct_url?: string;
  /** 会话有效期（秒） */
  expires_in: number;
}

/**
 * 网页登录状态机：`pending` → `exchanging` → `success` / `error`；超时 →
 * `expired`。`needs_bind` 是 Loomy 专有分支：微信授权成功但该微信没绑手机号，
 * 需要就地补填手机号 + 短信验证码（此时 `mode` 仍是 `qr`）。
 */
export type PlatformLoginStatus =
  | 'pending'
  | 'exchanging'
  | 'needs_bind'
  | 'success'
  | 'error'
  | 'expired';

export interface PlatformLoginPoll {
  platform: string;
  login_id: string;
  status: PlatformLoginStatus;
  realm: string;
  /** 成功后是脱敏后的账号（与手工导入返回的形状一致） */
  account: PlatformAccount | null;
  /** 失败原因（`status === 'error'` 时有值） */
  message: string;
  /** 扫码登录的二维码图片（Loomy 微信扫码；未取到时为空） */
  qr?: string;
  /** 授权页地址（扫码不可用时的粘贴兜底） */
  url?: string;
  /** 登录方式：`qr` 扫码 / `sms` 短信验证码 */
  mode?: 'qr' | 'sms';
  /** 微信已授权但未绑手机号：前端显示手机号 + 验证码输入 */
  needs_bind?: boolean;
  /** 当前会话已经下发过验证码（验证码输入可用） */
  code_sent?: boolean;
  /** 距下次可以重新获取验证码还有多少秒（0 = 现在就能发） */
  retry_after?: number;
  /** 已填手机号（脱敏，`138****8000`） */
  phone?: string;
}

/** 导入的逐条结果：单个失败不中断整批。 */
export interface PlatformImportResult {
  platform: string;
  imported: PlatformAccount[];
  failed: {uid?: string; error: string; code?: string}[];
  /** 一键导入时还会带上读取过的客户端存储路径 */
  sources?: string[];
  /**
   * 一键导入没导到账号时的原因说明（例如豆包客户端还开着、Cookie 库被独占）；
   * 与「没有登录态」的默认文案区分开，面板直接展示这条。
   */
  message?: string;
}

/**
 * 平台账号导出文档。
 *
 * `accounts` 里是**含明文凭据**的原始账号行（与导入接口接受的形状一致）；
 * 只有管理员能拿到，服务端会记审计。`format` / `version` 供未来兼容判断，
 * 回灌时直接把这个对象或它里面的 `accounts` 交给导入接口即可。
 */
export interface PlatformExportDocument {
  format: string;
  version: number;
  exportedAt: string;
  count: number;
  accounts: unknown[];
}

/* ── 计费价目（issue #380）──────────────────────────────── */
export interface PricingModelRate {
  effective_from?: string;
  verified_at?: string;
  source?: string;
  cache_hit?: {peak?: number; off_peak?: number};
  cache_miss?: {peak?: number; off_peak?: number};
  output?: {peak?: number; off_peak?: number};
}

export interface PricingVersion {
  effective_from: string;
  verified_at: string;
  source: string;
  source_note?: string;
  holiday_source?: string;
  models: Record<string, PricingModelRate & {label?: string}>;
  peak_windows: number[][];
  peak_days: number[];
  holiday_years: string[];
  /** 是否是管理员自己覆盖的版本（不是随版本分发的那份） */
  overridden: boolean;
  /** 距上次核对官方价目的天数；null = 没写核验日期 */
  age_days: number | null;
}

/**
 * 价目表状态。
 *
 * `missing_holiday_years` 非空表示**节假日安排缺这一年**：那段时间的高峰判定
 * 会退化成「只看周几」，节假日里本来该按空闲价算的调用会被按高峰价计（高估一倍）。
 */
export interface PricingInfo {
  currency: string;
  money_unit: string;
  versions: PricingVersion[];
  active: PricingVersion | null;
  is_peak_now: boolean;
  override: Record<string, unknown> | null;
  has_override: boolean;
  override_invalid?: boolean;
  missing_holiday_years: number[];
  stale_after_days: number;
  aliases: Record<string, string>;
  priced_models: string[];
}


/** 签到活动里程碑（WorkBuddy 5.13.2 `checkinStatus().milestones`）。
 *  `type=streak` 按连续天数、`cumulative` 按累计天数；`claimed` 是上游回显，
 *  领取由上游在签到时自动完成，面板只读展示。 */
export interface CheckinMilestone {
  days: number;
  type: 'streak' | 'cumulative';
  credit: number;
  claimed: boolean;
}

/** 签到档位的每日额度（`tier_info.current` / `upgrades[]`）。 */
export interface CheckinTier {
  daily_credit: number;
  max_credits: number;
  max_credits_diff?: number;
}

export interface CheckinTierInfo {
  current: CheckinTier;
  upgrades: CheckinTier[];
}

/** 签到活动状态（WorkBuddy 5.13.2 `checkin-activity-status`）。
 *  `today_checked_in` 是**权威事实**：本端签到记录只覆盖本端发起的签到。 */
export interface CheckinActivity {
  active: boolean;
  /** active 字段是否存在；缺字段（未知）时不能据此跳过签到 */
  active_known?: boolean;
  today_checked_in: boolean;
  streak_days: number;
  cumulative_days: number;
  daily_credit: number;
  today_credit: number;
  bonus_credit: number;
  tomorrow_credit: number;
  is_streak_day: boolean;
  next_streak_day: number;
  streak_bonus_days: number;
  streak_bonus_credit: number;
  total_credits: number;
  start_time: string;
  end_time: string;
  theme_name: string;
  season: string;
  activity_name: string;
  claim_button_text: string;
  milestones: CheckinMilestone[];
  tier_info: CheckinTierInfo | null;
}
