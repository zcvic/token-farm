import axios, {AxiosError} from 'axios';
import {BASE_PATH} from './base-path';
import {t, tp} from './i18n';
import type {Realm} from './realm-context';
import type {
  Account,
  AccountsResponse,
  RefreshPlan,
  DailyPlan,
  DailyTask,
  TaskSchedulerStatus,
  TaskSchedulerApply,
  CreditsFlow,
  AccountUsageResponse,
  AccountModelUsageResponse,
  IpUsageResponse,
  ApiKey,
  ApiToken,
  AuditLogPage,
  Changelog,
  CheckinLogPage,
  CheckinActivity,
  ClaimInfo,
  ProxyProbe,
  ProxyPool,
  RouteBindingsResponse,
  ProxyRoute,
  ProxyRouteReload,
  ProxyRouteList,
  ProxySettings,
  CreatedApiToken,
  CreatedRedPacket,
  LoginClient,
  LoginClientPairing,
  CreditExpiry,
  CreditsMeta,
  DrawResult,
  AccountBackfillInfo,
  AutoUpdateConfig,
  AutoUpdateInfo,
  GithubMirror,
  GatewayCors,
  IpAccessLog,
  IpRule,
  KeyExportResult,
  KeyImportDetectResult,
  KeyImportResult,
  KeyImportStatus,
  Me,
  ModelCatalog,
  PricingInfo,
  ModelListResponse,
  Page,
  PgSyncConfig,
  PgSyncConfigResponse,
  PgSyncStatus,
  PgSyncTestResult,
  PlatformAccount,
  PlatformCatalog,
  PlatformCheckinAllResult,
  PlatformCheckinResult,
  PlatformCreditsResult,
  PlatformExportDocument,
  PlatformImportResult,
  PlatformInfo,
  PlatformLoginPoll,
  PlatformLoginStart,
  PlatformModel,
  PlatformModelCatalog,
  PlatformModelRates,
  PlatformSettingField,
  PlatformSettings,
  PlatformTaskResult,
  PlatformTaskStatus,
  PlatformUsage,
  Combo,
  ComboLogsResponse,
  ComboLogQuery,
  PlaygroundModels,
  ProbeModelsResponse,
  RedPacket,
  RedPacketDetail,
  RedPacketKind,
  RedPacketMode,
  ReloadState,
  RequestLog,
  SecurityConfig,
  StatsRealtime,
  StatsSummary,
  TaskLogResponse,
  TaskRunCatalogItem,
  TaskRunStatus,
  UpdateCheck,
  UpdatePackageMeta,
  UpdateStatus,
  UpstreamConfig,
  UpstreamEndpoint,
  UpstreamStats,
  UpstreamStatus,
  UsageBreakdown,
  UsageHourPoint,
  UsagePoint,
  UserItem,
  Versions,
  WatchdogConfigResponse,
  WatchdogEgress,
  WatchdogLlmConfig,
  WatchdogMailConfig,
  WatchdogMailTest,
  WatchdogQqBotsResult,
  WatchdogQqConfig,
  WatchdogQqTest,
  WatchdogRunResult,
  WatchdogSaveResult,
  WatchdogStatus,
  WatchdogVerdict,
  WatchdogWebhookConfig,
  WatchdogWebhookResult,
} from './types';

export const http = axios.create({
  // 子路径部署时接口也挂在前缀下（反向代理剥掉前缀再转发给本服务）。
  // 这里必须用 basePath，否则所有请求都会打到域名根路径的 /api 上。
  baseURL: BASE_PATH,
  withCredentials: true,
  timeout: 60000,
});

/**
 * 统一抽取后端错误信息。
 *
 * 后端的报错是中文（服务端不做多语言，见 README 的多语言说明），这里过一遍
 * 短语表：命中已收录的后端文案就换成当前语言，没收录的原样展示——既不需要
 * 后端改造，也不会因为漏收录而显示成键名或空白。
 *
 * 403 **不做统一改写**。这个状态码在本项目里有四种互不相干的含义：角色不够
 * （`require_admin`）、接口只收会话不收 API Token（`require_session_admin`）、
 * 本机导入的开关没开、以及调用方不是面板所在的机器。后两种的原文是**可照做的
 * 操作说明**（去哪儿开开关、改用「导出配置」），一律改写成「权限不足」会把
 * 用户唯一能照着做的那句话抹掉。所以只要后端给了文案，就永远优先用它。
 *
 * 兜底只在后端**没给**文案时生效。那种情况下原本会露出 axios 自己的英文
 * message（"Request failed with status code 403"）——界面明明是多语言的，
 * 偏偏在这条路径上漏出英文，而且对用户没有任何指导意义。
 */
export function errText(e: unknown): string {
  const ax = e as AxiosError<{detail?: string; error?: string}>;
  const d = ax?.response?.data;
  const raw = (typeof d === 'string' ? d : d?.detail || d?.error) || '';
  if (raw) return tp(raw);
  if (ax?.response?.status === 403) return t('error.forbidden');
  const fallback = ax?.message || '';
  return fallback ? tp(fallback) : tp('请求失败');
}

http.interceptors.response.use(
  (r) => r,
  (error: AxiosError) => {
    if (error.response?.status === 401 && typeof window !== 'undefined') {
      // 会话失效：清掉缓存的登录态，避免仍显示管理员入口。
      // `hadSession` 决定要不要说「会话已过期」：首次访问本来就没有会话，
      // 那是「请登录」而不是「过期了」（用户会以为面板坏了）。
      const hadSession = !!window.sessionStorage.getItem('wb-me');
      window.sessionStorage.removeItem('wb-me');
      const path = window.location.pathname;
      // **公开页不跳登录页**：红包抽奖页就是给没账号的人看的（同事朋友收到链接
      // 直接打开），而它自己也会加载 /api/me（根 layout 的 AuthProvider 一挂载
      // 就校验一次会话）—— 未登录必然 401，于是被这个拦截器立刻踢去登录页，
      // 用户根本没机会点「开启」。那正是「不注册也能领」的反面。
      // 这不改变服务端的鉴权（那些端点本来就是公开的），只是别在前端自己拦自己。
      // 将来再加公开页，往这个清单里加一条即可。
      // 路径必须带 basePath：basePath 只自动作用于 next/router 的跳转，裸的
      // window.location.href 会跳到域名根（通常 404）—— 登录页与公开页都一样。
      const loginPath = `${BASE_PATH}/login`;
      const publicPaths = [loginPath, `${BASE_PATH}/claim`];
      // 根路径只是「跳到 /dashboard」的中转页，不在这里拦（否则首次访问者
      // 会先被重定向到登录页并显示「会话已过期」）。
      const isRoot = path === BASE_PATH || path === `${BASE_PATH}/`;
      if (!isRoot && !publicPaths.some((p) => path.startsWith(p))) {
        // 带上 `?expired=1`：登录页据此显示「会话已过期，请重新登录」，而不是毫无
        // 解释地把人丢回登录页 —— 实测用户会以为自己点了退出、或面板坏了（明明刚才
        // 还在用）。服务端鉴权不受影响，这只是给跳转补一个原因。
        window.location.href = `${loginPath}${hadSession ? '?expired=1' : ''}`;
      }
    }
    return Promise.reject(error);
  },
);

const get = async <T>(url: string, params?: Record<string, unknown>): Promise<T> =>
  (await http.get<T>(url, {params})).data;
const post = async <T>(url: string, body?: unknown): Promise<T> =>
  (await http.post<T>(url, body)).data;
const patch = async <T>(url: string, body?: unknown): Promise<T> =>
  (await http.patch<T>(url, body)).data;
const put = async <T>(url: string, body?: unknown): Promise<T> =>
  (await http.put<T>(url, body)).data;
const del = async <T>(url: string): Promise<T> => (await http.delete<T>(url)).data;

/* ── 鉴权 ───────────────────────────────────────────── */
export const authApi = {
  me: () => get<Me>('/api/me'),
  login: (username: string, password: string) =>
    post<{ok: boolean; username: string; role: string}>('/api/login', {username, password}),
  logout: () => post<{ok: boolean}>('/api/logout'),
  /** 吊销当前用户的**全部**会话（含本机）——服务端递增会话版本，所有 cookie 立即失效。 */
  revokeSessions: () => post<{ok: boolean; relogin_required: boolean}>('/api/sessions/revoke'),
};

/* ── 账号 ───────────────────────────────────────────── */
/**
 * 账号接口的分组参数（`?upstream_id=`）。默认分组（null / undefined）= 不带
 * 参数，与升级前的请求逐字一致——「默认分组的定义」只有后端一份（upstreamsvc）。
 */
const groupQs = (upstreamId?: number | null): string =>
  upstreamId == null ? '' : `?upstream_id=${encodeURIComponent(String(upstreamId))}`;

export interface AccountRiskEvent {
  id: string; uid: string; nickname: string; group: string; realm: string;
  operation: string; http_status: number; ts: number; historical: boolean;
  acknowledged: boolean; paused: boolean | null; action_error: string;
  pause_until: number; needs_review: boolean; failures: number;
}

export const accountRiskApi = {
  list: (realm: string, upstreamId: number | null = null, allGroups = false, includeAcknowledged = false) =>
    get<{items: AccountRiskEvent[]; failed_groups: string[]; total: number}>('/api/account-risk',
      {realm, upstream_id: upstreamId ?? undefined, all_groups: allGroups, include_acknowledged: includeAcknowledged}),
  resume: (id: string) => post<{ok: boolean}>(`/api/account-risk/${encodeURIComponent(id)}/resume`),
  acknowledge: (id: string) => post<{ok: boolean}>(`/api/account-risk/${encodeURIComponent(id)}/acknowledge`),
};

/**
 * `POST /api/auth/start` 的响应。
 *
 * `target` 只有**重登**（请求里带了 `uid`）时才有：后端据此回显「这次到底在给
 * 哪个账号换凭证」，界面拿它显示标题与版本，并在扫错号时继续显示目标是谁。
 */
export interface AuthStartResult {
  state: string;
  authUrl: string;
  realm: Realm;
  target?: {
    uid: string;
    nickname: string;
    realm: Realm;
    file: string;
    /** 面板里被「临时停用」：重登只刷凭证，不会自动启用它 */
    panel_disabled: boolean;
  };
}

export const accountApi = {
  proxies: () => get<{routes: string[]; default: string}>('/api/proxies'),
  /** 上游「账号管理接口」（admin.enabled）开关状态；供解禁队列判断能否真的解封。
   *  非默认分组返回 null（面板读不到那套实例的 config.json）。 */
  adminApiStatus: (upstreamId?: number | null) =>
    get<{enabled: boolean | null}>('/api/accounts/admin-api-status' + groupQs(upstreamId)),
  setProxy: (filename: string, proxy: string, upstreamId?: number | null) =>
    put<{ok: boolean; proxy: string; reload_triggered: boolean}>(
      `/api/accounts/${encodeURIComponent(filename)}/proxy` + groupQs(upstreamId), {proxy}),
  /**
   * 设置 / 清除账号手写权重（issue #187）。`weight = 0` 表示恢复默认（1.0）。
   *
   * 写的是上游 auth 文件顶层 `weight`（不是本端库）：选号发生在上游，它必须能读到。
   * 后端会顺带请求重载上游 —— 权重和线路一样是**加载时**解析进内存的。
   */
  setWeight: (filename: string, weight: number, upstreamId?: number | null) =>
    put<{ok: boolean; weight: number; reload_triggered: boolean}>(
      `/api/accounts/${encodeURIComponent(filename)}/weight` + groupQs(upstreamId), {weight}),
  /**
   * 设置 / 清除账号级「不参与定时任务」（issue #437）。
   *
   * 写的是上游 auth 文件顶层 `skip_tasks`（不是本端库）：任务挑选发生在上游，
   * 它必须能读到。`true` 只是让定时任务跳过该账号，**转发不受影响**——
   * 与「临时停用」把账号摘出池子是两回事。
   *
   * 走 POST body 而不是 query：`enabled` 是布尔值，放 query 容易出现字符串
   * "false" 被当成真值的静默错绑。
   */
  setSkipTasks: (file: string, enabled: boolean, upstreamId?: number | null) =>
    post<{ok: boolean; file: string; uid: string; skip_tasks: boolean;
          changed: boolean; reload_triggered: boolean}>(
      '/api/accounts/skip-tasks', {file, enabled, upstream_id: upstreamId ?? undefined}),
  /**
   * 某分组的账号列表。upstreamId 省略 / null = 默认分组。
   *
   * 「分组」= 一套上游实例（账号池）：账号文件读该分组的目录、运行状态问该
   * 分组的上游。两者必须成对——只换其中一个会把别的组的账号标错状态。
   */
  list: (upstreamId?: number | null) =>
    get<AccountsResponse>('/api/accounts',
                          upstreamId == null ? undefined : {upstream_id: upstreamId}),
  /**
   * 本分组的自定义顺序（拖拽排序）。
   *
   * 顺序存在服务端而不是浏览器里：它是这份部署的**共享视图**，换设备 / 换浏览器
   * 打开要看到同一份顺序。它只是展示顺序，不影响上游选号或任何一次调用的结果。
   */
  order: (upstreamId?: number | null) =>
    get<{order: string[]}>('/api/accounts/order' + groupQs(upstreamId)),
  saveOrder: (order: string[], upstreamId?: number | null) =>
    put<{order: string[]}>('/api/accounts/order' + groupQs(upstreamId), {order}),
  exportZip: async (upstreamId?: number | null) => {
    const response = await http.get<Blob>('/api/accounts/export' + groupQs(upstreamId), {
      responseType: 'blob',
    });
    return response.data;
  },
  upload: (files: File[], upstreamId?: number | null, overwrite = false) => {
    const body = new FormData();
    files.forEach((file) => body.append('files', file, file.name));
    const group = groupQs(upstreamId);
    const separator = group ? '&' : '?';
    return http.post<{
      ok: boolean;
      uploaded: Array<{file: string; uid: string; updated: boolean}>;
      added: Array<{file: string; uid: string; updated: boolean}>;
      overwritten: Array<{file: string; uid: string; updated: boolean}>;
      rejected: Array<{file: string; uid?: string; message: string}>;
      failed: Array<{file: string; message: string}>;
    }>('/api/accounts/upload' + group + separator + `overwrite=${overwrite ? 'true' : 'false'}`, body)
      .then((r) => r.data);
  },
  /**
   * 发起扫码登录；realm 决定国内版 / 国际版端点。
   *
   * region 也一并带上：服务端会替我们盯着这张码（前端被节流也不影响），
   * 而地区登记必须在落盘**前**完成 —— 后台那条路径拿不到 region 就会漏掉它
   * （国际版新号聊天报 14017）。用户在弹窗里改地区会重新发码，所以这里带的
   * 总是当前这张码对应的地区。
   */
  /**
   * 发起扫码登录。
   *
   * `uid` 非空 = **重登这个账号**（见后端 `auth_start` 的说明）：版本会跟随该
   * 账号、扫到的账号必须就是它、落盘就地写它已有的那份文件。不传 = 添加新账号。
   */
  start: (realm: Realm = 'cn', upstreamId?: number | null, region?: string,
          proxy?: string, uid?: string) =>
    post<AuthStartResult>(
      '/api/auth/start' + groupQs(upstreamId), {realm, region, proxy, uid}),
  /** 轮询扫码结果。region 仅国际版需要（新号必须先做地区注册） */
  poll: (state: string, realm?: Realm, region?: string, upstreamId?: number | null) =>
    get<{
      status: 'waiting' | 'success' | 'expired' | 'invalid' | 'realm_mismatch'
        | 'account_mismatch';
      uid?: string;
      nickname?: string;
      updated?: boolean;
      realm?: Realm;
      region_note?: string;
      expected?: Realm;
      got?: Realm;
      /** account_mismatch：要重登的是谁、扫到的又是谁 */
      expected_uid?: string;
      expected_name?: string;
      /**
       * 重登成功后**当场**解除上游系统禁用的结果。没有这个字段 = 不是重登。
       * `ok=false` 时 `message` 就是要给用户看的原因（管理接口没开 / api_key
       * 不对 / 账号被封禁）；`pending=true` = 还在后台尝试。
       */
      revive?: {
        attempted: boolean;
        ok: boolean;
        still_disabled?: boolean | null;
        pending?: boolean;
        message?: string;
      };
    }>('/api/auth/poll', {state, realm, region, upstream_id: upstreamId ?? undefined}),
  remove: (file: string, upstreamId?: number | null) =>
    del<{success: boolean}>(`/api/accounts/${encodeURIComponent(file)}${groupQs(upstreamId)}`),
  /**
   * 把账号**移动**到另一个分组（账号页「移动到分组…」）。
   *
   * 后端移动的是账号文件本身（凭证不改一个字节）；`toUpstreamId = 0` 表示
   * 移回默认分组（见 routers/accounts.py 的 move 端点）。upstreamId = 源分组。
   */
  move: (file: string, toUpstreamId: number, upstreamId?: number | null) =>
    post<{ok: boolean; file: string; uid: string;
          from: {id: number | null; name: string};
          to: {id: number | null; name: string}}>(
      `/api/accounts/${encodeURIComponent(file)}/move${groupQs(upstreamId)}`,
      {to_upstream_id: toUpstreamId}),
  /** 临时禁用 / 启用账号（issue #21）：改文件名 + 触发上游重载。 */
  setDisabled: (file: string, disabled: boolean, upstreamId?: number | null) =>
    post<{ok: boolean; file: string; disabled: boolean; changed: boolean;
          reload_triggered: boolean; message: string;
          /** 实际用的机制：`manual_disabled` = 状态位暂停转发；`rename` = 改名退出号池 */
          via?: string}>(
      `/api/accounts/${encodeURIComponent(file)}/disabled${groupQs(upstreamId)}`, {disabled}),
  /**
   * 批量临时停用 / 启用账号（issue #553）。
   *
   * 逐账号复用单账号路径（优先上游状态位，不行回退改名）；单个失败不中断整批，
   * 结果逐条返回。改名回退所需的上游重载由后端在整批结束后统一触发一次。
   */
  batchSetDisabled: (files: string[], disabled: boolean, upstreamId?: number | null,
                     reason?: string) =>
    post<{
      ok: boolean;
      total: number;
      succeeded: number;
      failed: number;
      disabled: boolean;
      results: {
        ok: boolean;
        file: string;
        changed?: boolean;
        disabled?: boolean;
        via?: string;
        bit_code?: string;
        reload_triggered?: boolean;
        message?: string;
      }[];
      reload_triggered: boolean;
    }>('/api/accounts/batch-disabled', {
      files, disabled, reason, upstream_id: upstreamId ?? undefined,
    }),
  /** 批量删除账号（issue #553）：不可逆，删除凭证文件；单条失败不中断整批。 */
  batchRemove: (files: string[], upstreamId?: number | null) =>
    post<{
      ok: boolean;
      total: number;
      succeeded: number;
      failed: number;
      results: {ok: boolean; file: string; uid?: string; message?: string}[];
      reload_triggered: boolean;
    }>('/api/accounts/batch-delete', {files, upstream_id: upstreamId ?? undefined}),
  checkin: (file: string, upstreamId?: number | null) =>
    post<{
      ok: boolean;
      code: number;
      skipped?: boolean;
      inactive?: boolean;
      message: string;
      /** 今天已经签过：后端没打上游请求，直接就地返回。提示语要与「刚签上」分开 */
      already?: boolean;
      credits?: number | null;
      /** 签到活动快照（签到后重读一次；上游查询失败时为 null） */
      activity?: CheckinActivity | null;
      /** 5.13.2 的 credit_delayed：积分稍后到账，不是「发了 0 分」 */
      credit_delayed?: boolean;
      /** 本次「已签到」是上游 today_checked_in 判定的（权威事实，本端可能没记录） */
      upstream_today_checked_in?: boolean;
    }>(`/api/accounts/${encodeURIComponent(file)}/checkin${groupQs(upstreamId)}`),
  /** 单个账号的签到活动状态（只读；today_checked_in 是上游权威口径） */
  checkinActivity: (file: string, upstreamId?: number | null) =>
    get<{
      ok: boolean;
      message: string;
      activity: CheckinActivity | null;
      upstream_today_checked_in?: boolean;
    }>(`/api/accounts/${encodeURIComponent(file)}/checkin-activity`,
       upstreamId == null ? undefined : {upstream_id: upstreamId}),
  /** 单个账号的实时积分（直接向腾讯查询） */
  credits: (file: string, upstreamId?: number | null) =>
    get<{
      ok: boolean;
      credits: number | null;
      message: string;
      cached: boolean;
      cache_age: number | null;
      expiries?: CreditExpiry[];
    }>(`/api/accounts/${encodeURIComponent(file)}/credits`,
       upstreamId == null ? undefined : {upstream_id: upstreamId}),
  /** 并发刷新所有账号的实时积分；传 file 时只刷新该账号（issue #432） */
  /** 查询全部账号积分；force=false 时 60 秒内命中服务端缓存 */
  refreshCredits: (force = true, upstreamId?: number | null, file?: string | null) =>
    post<{
      total: number;
      succeeded: number;
      credits: Record<string, number | null>;
      meta: Record<string, CreditsMeta>;
      failed: string[];
    }>('/api/accounts/refresh-credits?force=' + (force ? 'true' : 'false')
       + (upstreamId == null ? '' : `&upstream_id=${encodeURIComponent(String(upstreamId))}`)
       + (file ? `&file=${encodeURIComponent(file)}` : '')),
  checkinAll: (upstreamId?: number | null) =>
    post<{
      /**
       * 只统计**本次真正发起签到**的账号：国际版（不适用）与今天已签到的都不进
       * 分母，分别见 skipped / already。原先 total 里混着「今天已签过」的账号，
       * 界面会把「无需重复」说成「刚签成功」。
       */
      total: number;
      succeeded: number;
      /** 今天已签到、本次被跳过的账号数（没打上游请求） */
      already: number;
      /** 不适用的账号数（国际版没有签到体系）。它既不算成功也不算失败 */
      skipped: number;
      /** 已设置「不参与定时任务」而跳过的账号数（issue #437，单列） */
      skip_tasks: number;
      results: {
        nickname: string; ok: boolean; message: string;
        code?: number; skipped?: boolean; already?: boolean;
      }[];
    }>('/api/accounts/checkin-all' + groupQs(upstreamId)),
  /** 签到记录（分页）。days 用于时间范围筛选；platform 用于平台页只看本平台 */
  checkinLogs: (limit = 20, offset = 0, uid?: string, days?: number, realm?: Realm,
                platform?: string) =>
    get<CheckinLogPage>('/api/checkin-logs', {limit, offset, uid, days, realm, platform}),
  clearCheckinLogs: (platform?: string) =>
    // 传空串是有效值（只清 WorkBuddy 行）；只有不传才是「清全部」。
    post<{ok: boolean}>('/api/checkin-logs/clear'
      + (platform !== undefined ? `?platform=${encodeURIComponent(platform)}` : '')),
  /** 自动任务记录（分页）。kind / days 为筛选条件；platform / realm 用于平台任务页 */
  taskLogs: (limit = 20, offset = 0, kind?: string, uid?: string, days?: number,
             realm?: Realm, platform?: string) =>
    get<TaskLogResponse>('/api/task-logs',
                         {limit, offset, kind, uid, days, realm, platform}),
  collectTaskLogs: () => post<{ok: boolean; parsed: number; added: number}>('/api/task-logs/collect'),
  clearTaskLogs: (platform?: string) =>
    // 传空串是有效值（只看 WorkBuddy 行）；只有不传才是「清全部」。
    post<{ok: boolean}>('/api/task-logs/clear'
      + (platform !== undefined ? `?platform=${encodeURIComponent(platform)}` : '')),
  upstreamLogs: (limit = 200) =>
    get<{available: boolean; lines: string[]; total: number}>('/api/upstream/logs', {limit}),
  test: (file: string, upstreamId?: number | null) =>
    post<{ok: boolean; message: string}>(
      `/api/accounts/${encodeURIComponent(file)}/test${groupQs(upstreamId)}`),
  refresh: (file: string, upstreamId?: number | null) =>
    post<{ok: boolean; message: string}>(
      `/api/accounts/${encodeURIComponent(file)}/refresh${groupQs(upstreamId)}`),
  /** 账号 × 模型主动探测（issue #270）：files 为账号文件名，models 为模型 id。 */
  probeModels: (files: string[], models: string[], upstreamId?: number | null) =>
    post<ProbeModelsResponse>(`/api/accounts/probe-models${groupQs(upstreamId)}`,
                              {accounts: files, models}),
  /** 一键刷新所有账号的 accessToken（真实续期，末尾只重载一次上游） */
  refreshAllTokens: (upstreamId?: number | null) =>
    post<{
      total: number;
      succeeded: number;
      failed: string[];
      results: {file: string; nickname: string; uid: string; ok: boolean; message: string}[];
      reload_triggered: boolean;
    }>(`/api/accounts/refresh-tokens${groupQs(upstreamId)}`),
  /** 令牌刷新计划（计划任务：每 N 天自动全量刷新一次） */
  refreshPlan: () => get<RefreshPlan>('/api/accounts/refresh-plan'),
  saveRefreshPlan: (enabled: boolean, intervalDays: number, hour: number) =>
    put<RefreshPlan>('/api/accounts/refresh-plan',
                     {enabled, interval_days: intervalDays, hour}),
  /** 立即执行一次计划（全量刷新；串行，不重载上游） */
  runRefreshPlan: () => post<{
    checked: number; renewed: number; failed: number; skipped: number;
    last_run: number; next_run: number | null;
  }>('/api/accounts/refresh-plan/run'),
  /** 每日任务计划（签到 / 领奖 / 做任务，到点自动跑） */
  dailyPlan: () => get<DailyPlan>('/api/accounts/daily-plan'),
  saveDailyPlan: (plan: DailyPlan) =>
    put<DailyPlan>('/api/accounts/daily-plan', plan),
  /** 立即执行一次某个每日任务（不等定时） */
  runDailyTask: (task: DailyTask) =>
    post<{ok: boolean; message: string; task: string; plan: DailyPlan}>(
      '/api/accounts/daily-plan/run', {task}),
  /** 上游与面板两套调度的重叠状态（issue #375） */
  taskScheduler: () => get<TaskSchedulerStatus>('/api/accounts/task-scheduler'),
  keepTaskScheduler: (keep: 'upstream' | 'panel') =>
    put<TaskSchedulerApply>('/api/accounts/task-scheduler', {keep}),
  /** 强制清除账号级冷却、熔断/降权与模型级限流（会重启一次上游）。 */
  clearCooling: (file: string, upstreamId?: number | null) =>
    post<{ok: boolean; message: string; uid?: string; backup?: string}>(
      `/api/accounts/${encodeURIComponent(file)}/clear-cooling${groupQs(upstreamId)}`,
    ),
  /** 强制设定账号级冷却（会重启一次上游）。 */
  forceCooling: (
    file: string,
    body: {duration_seconds?: number; until?: string; permanent?: boolean; reason?: string},
    upstreamId?: number | null,
  ) =>
    post<{ok: boolean; message: string; uid?: string; until?: string; backup?: string}>(
      `/api/accounts/${encodeURIComponent(file)}/force-cooling${groupQs(upstreamId)}`,
      body,
    ),
  /**
   * 给账号写备注（issue #67）。传空串 = 清除备注。
   * 存的是本端库、按 uid 关联——临时停用（改文件名）不会丢。
   */
  setNote: (file: string, note: string, upstreamId?: number | null) =>
    put<{ok: boolean; uid: string; note: string}>(
      `/api/accounts/${encodeURIComponent(file)}/note${groupQs(upstreamId)}`,
      {note},
    ),
  restart: (upstreamId?: number | null) =>
    post<{ok: boolean; message: string}>('/api/restart' + groupQs(upstreamId)),

  /* ── 成长任务一键执行（issue #19）─────────────────────
   * 调用上游自带的 scripts/task_runner.py。full（点亮）会伪造活跃上报，
   * 因此单独要求 confirm，与幂等的 claim 区分开。 */
  taskRunStatus: () => get<TaskRunStatus>('/api/task-run'),
  /** 可勾选的任务清单（从上游脚本 MAPPING 解析，见后端 taskrun.catalog）。 */
  taskRunCatalog: () => get<{tasks: TaskRunCatalogItem[]}>('/api/task-run/catalog'),
  /** upstreamId 选分组（issue #274）：null/省略 = 默认分组的账号目录。
   *  codes 勾选要执行的任务码（空数组/省略 = 全量），落到脚本的 `--only`。 */
  taskRunStart: (mode: 'preview' | 'claim' | 'full', target = 'ALL', confirm = false,
                 upstreamId: number | null = null, codes: string[] = []) =>
    post<{ok: boolean; message: string}>('/api/task-run',
      {mode, target, confirm, upstream_id: upstreamId, codes}),
  taskRunStop: () => post<{ok: boolean; message: string}>('/api/task-run/stop'),

  /* ── 定时领奖配置：**后端有、前端有意不做 UI** ───────────────
   * 这两个封装是**故意留着但没人调**的，不要当成「漏接线的死代码」删掉，
   * 也不要顺手补一个入口——这是一次明确的决策，不是疏忽：
   *
   *   1. 定时领奖本身只跑幂等认领（不伪造行为），但它是**无人值守**的写操作：
   *      用户设完就忘了，出了问题（上游限流、账号失效）没有任何人在场看到。
   *   2. 设置页的「定时任务」区块走的是**上游配置**（`SCHEDULE_FIELDS`），
   *      而这里走的是**管理端自己的调度器**——两套独立机制。界面只暴露前者时，
   *      这层困惑不会被放大；**一旦补了入口，用户会看到两个都叫「定时」的东西**。
   *      所以补入口之前必须先决定这两套是合并还是分层展示。
   *
   * 也就是说：入口的问题不是「没做」，是「还差一个前置决策」。详见
   * `server/services/taskrun.py` 的 `get_schedule()` 与 UI-UX-ROADMAP 的 P1-8 / P1-9。 */
  taskClaimSchedule: () => get<{enabled: boolean; hours: number[]}>('/api/task-claim-schedule'),
  saveTaskClaimSchedule: (enabled: boolean, hours: number[]) =>
    put<{enabled: boolean; hours: number[]}>('/api/task-claim-schedule', {enabled, hours}),
};

/* ── 上游状态 ───────────────────────────────────────── */
export const upstreamApi = {
  /** 上游运行状态。upstreamId 非空时查**该分组**的实例（多账号池）。 */
  status: (upstreamId?: number | null) =>
    get<UpstreamStatus>('/api/upstream/status',
                        upstreamId == null ? undefined : {upstream_id: upstreamId}),
  /** 上游模型简表；realm 非空时只返回该版本的条目 */
  models: (realm?: Realm) => get<ModelListResponse>('/api/models', {realm}),
};

/* ── 模型中心 ───────────────────────────────────────── */
export const modelApi = {
  /** 指定版本的模型目录；force=true 绕过 5 分钟缓存 */
  catalog: (realm: Realm = 'cn', force = false) =>
    get<ModelCatalog>('/api/model-catalog', {realm, force}),
};

/* ── 多平台（Trae 等，见 docs/multi-platform.md）─────────
 *
 * 平台名进路径而不是查询参数：后端按注册表精确匹配（不做模糊匹配），
 * 拼错会直接 404，而不是悄悄导到别的平台。
 *
 * 写接口的权限分两档（后端强制）：刷新 / 签到要 `require_admin`；导入 /
 * 删除动的是**凭据**，只对会话管理员开放（`require_session_admin`）。前端
 * 只是把不可用的按钮藏掉，真正的拦截在服务端。
 */
const platformPath = (name: string) => `/api/platforms/${encodeURIComponent(name)}`;

export const platformApi = {
  /** 平台能力清单（前端据此决定显示哪些按钮） */
  list: () => get<{platforms: PlatformInfo[]}>('/api/platforms'),
  accounts: (name: string) =>
    get<{platform: string; accounts: PlatformAccount[]}>(`${platformPath(name)}/accounts`),
  /** 手工导入：接受单个账号对象，或 `{accounts: [...]}` 批量 */
  import: (name: string, body: unknown) =>
    post<PlatformImportResult>(`${platformPath(name)}/accounts/import`, body),
  /**
   * 导出全部账号（含明文凭据），返回可直接再导入的 JSON 文档。
   *
   * 仅会话管理员可调：后端会校验权限并写审计日志。
   */
  exportAccounts: (name: string) =>
    get<PlatformExportDocument>(`${platformPath(name)}/accounts/export`),
  /** 从本机客户端一键导入（Trae：读 %APPDATA%\Trae CN 的登录态） */
  importDesktop: (name: string, realm?: string | null) =>
    post<PlatformImportResult>(
      `${platformPath(name)}/accounts/import-desktop`
      + (realm ? `?realm=${encodeURIComponent(realm)}` : '')),
  remove: (name: string, uid: string) =>
    del<{platform: string; deleted: string}>(
      `${platformPath(name)}/accounts/${encodeURIComponent(uid)}`),
  /** force=true 无视 access token 的剩余有效期，直接轮换一次 */
  refresh: (name: string, uid: string, force = false) =>
    post<{platform: string; account: PlatformAccount}>(
      `${platformPath(name)}/accounts/${encodeURIComponent(uid)}/refresh`
      + (force ? '?force=true' : '')),
  /**
   * 把该平台全部账号刷一遍（任务页的「立即刷新令牌」）。
   *
   * 只对 `supports_token_refresh` 的平台可用；不支持时后端回 400，不去伪装
   * 成「刷了 0 个」。
   */
  refreshAll: (name: string, force = true) =>
    post<{platform: string; checked: number; renewed: number;
          failed: number; skipped: number}>(
      `${platformPath(name)}/accounts-refresh` + (force ? '?force=true' : '')),
  usage: (name: string, uid: string) =>
    get<{platform: string; usage: PlatformUsage}>(
      `${platformPath(name)}/accounts/${encodeURIComponent(uid)}/usage`),
  /** 全部账号的积分余额（一次请求；单个账号失败只体现在该条的 error 上） */
  credits: (name: string) =>
    get<PlatformCreditsResult>(`${platformPath(name)}/credits`),
  checkin: (name: string, uid: string) =>
    post<{platform: string; result: PlatformCheckinResult}>(
      `${platformPath(name)}/accounts/${encodeURIComponent(uid)}/checkin`),
  /**
   * 全部账号签到。账号之间按平台设置的间隔（默认 8–25 秒）依次开始，
   * 账号一多就会超过全局 60s：这里放宽到 5 分钟。超时只影响这次等待，
   * 后端仍会跑完并落库。
   */
  checkinAll: async (name: string) =>
    (await http.post<PlatformCheckinAllResult>(
      `${platformPath(name)}/checkin-all`, {}, {timeout: 300000})).data,
  /** 模型目录默认读缓存；refresh=true 强制向上游拉一次 */
  models: (name: string, refresh = false) =>
    get<{platform: string; models: PlatformModel[]}>(
      `${platformPath(name)}/models`, refresh ? {refresh: true} : undefined),
  /**
   * 当前生效的积分倍率表。
   *
   * 合并顺序：面板导入 > 本机客户端快照 > 内置默认值。服务器部署没有客户端
   * 快照，靠内置默认值或导入的 JSON 也能显示倍率。
   */
  modelRates: (name: string) =>
    get<{platform: string} & PlatformModelRates>(`${platformPath(name)}/model-rates`),
  /** 导出成可直接再导入的 JSON（面板「导出」按钮下载它） */
  exportModelRates: (name: string) =>
    get<{platform: string; version: number; updated_at: string;
      source: string; rates: Record<string, number>}>(
      `${platformPath(name)}/model-rates/export`),
  /** 导入倍率 JSON：接受 `{模型: 倍率}` / `{rates: {...}}` / 数组三种形状 */
  importModelRates: (name: string, body: unknown) =>
    post<{platform: string} & PlatformModelRates>(
      `${platformPath(name)}/model-rates/import`, body),
  /** 丢弃导入的倍率表，回到底层来源 */
  resetModelRates: (name: string) =>
    del<{platform: string} & PlatformModelRates>(
      `${platformPath(name)}/model-rates/import`),
  /**
   * 当前生效的模型目录来源统计。
   *
   * 合并顺序与倍率相同：面板导入 > 本机客户端快照 > 内置默认值。模型明细仍走
   * `models()`，这里只说明「这份目录是从哪来的」。
   */
  modelCatalog: (name: string) =>
    get<{platform: string} & PlatformModelCatalog>(
      `${platformPath(name)}/model-catalog`),
  /** 导出成可直接再导入的 JSON（面板「导出目录」按钮下载它） */
  exportModelCatalog: (name: string) =>
    get<{platform: string; version: number; updated_at: string; source: string;
      models: PlatformModel[]}>(
      `${platformPath(name)}/model-catalog/export`),
  /** 导入目录 JSON：接受 `{models: [...]}` / 裸数组 / id→字段 映射 */
  importModelCatalog: (name: string, body: unknown) =>
    post<{platform: string} & PlatformModelCatalog>(
      `${platformPath(name)}/model-catalog/import`, body),
  /** 丢弃导入的目录，回到底层来源 */
  resetModelCatalog: (name: string) =>
    del<{platform: string} & PlatformModelCatalog>(
      `${platformPath(name)}/model-catalog/import`),
  /**
   * 发起「网页登录」：后端在 `127.0.0.1:<随机端口>` 起临时服务收回调，
   * 返回的 `url` 由前端打开（`window.open`）。
   *
   * 只对 `supports_web_login` 的平台可用。Trae 等旧流程要求面板后端与
   * 浏览器同机；DevEco 会把授权页和 POST 回调都经面板中继转发（`url` 即
   * 中继入口），远程部署也能直接用。
   */
  loginStart: (name: string, realm = 'cn', mode: 'qr' | 'sms' = 'qr') =>
    post<PlatformLoginStart>(`${platformPath(name)}/login/start`, {realm, mode}),
  /**
   * 下发短信验证码（Loomy）。
   *
   * 两种用法共用同一个接口：验证码登录（`mode=sms`）直接发短信；微信
   * `bind=0` 的会话（`status=needs_bind`）则由后端改用 `bind/sendMsg` 走绑定。
   * 同一会话 60 秒内只能发一次，超频返回 429（`retry_after` 秒）。
   */
  loginSendCode: (name: string, loginId: string, phone: string) =>
    post<PlatformLoginPoll>(
      `${platformPath(name)}/login/${encodeURIComponent(loginId)}/send-code`,
      {phone}),
  /** 提交短信验证码；成功返回带 `account` 的会话。 */
  loginSubmitCode: (name: string, loginId: string, code: string) =>
    post<PlatformLoginPoll>(
      `${platformPath(name)}/login/${encodeURIComponent(loginId)}/code`,
      {code}),
  /**
   * 提交浏览器地址栏里的回调 URL。
   *
   * 授权页只肯回调 `http://127.0.0.1:<port>/authorize`：面板与浏览器不在
   * 同一台机器时，这个地址指向用户自己的电脑，浏览器会打不开；把完整链接
   * 粘贴回来，后端仍能解析出 `refreshToken` 并完成兑换。
   */
  loginCallback: (name: string, loginId: string, url: string) =>
    post<PlatformLoginPoll>(
      `${platformPath(name)}/login/${encodeURIComponent(loginId)}/callback`,
      {url}),
  /** 轮询网页登录状态（建议 2 秒一次，直到非 pending/exchanging） */
  loginPoll: (name: string, loginId: string) =>
    get<PlatformLoginPoll>(
      `${platformPath(name)}/login/poll`,
      {login_id: loginId}),
  /** 取消登录（关弹窗时调用，释放后端回调端口） */
  loginCancel: (name: string, loginId: string) =>
    del<{platform: string; cancelled: boolean}>(
      `${platformPath(name)}/login/${encodeURIComponent(loginId)}`),
  /**
   * 跨平台的模型目录（`/api/platforms/model-catalog`）——组合配置选成员时用。
   *
   * 与 `models(name)` 的区别：那个是「一页一个平台」，这里一次拿全，单个平台
   * 失败只体现在该条的 `error` 上，不会让整份清单为空。
   */
  catalog: () => get<PlatformCatalog>('/api/platforms/model-catalog'),
  /**
   * 平台设置：单账号推理并发（0 = 不限；总量按可用账号数折算）+ 批量签到节奏（并发 / 账号间隔）+
   * 请求预算与平台专属开关。
   *
   * 只提交需要改的字段即可，未提交的保持原值；数值 / 布尔 / 枚举三类字段的
   * 名字由 `PlatformSettingField` 统一约束，新增字段不必回来改签名。
   */
  settings: (name: string) =>
    get<PlatformSettings>(`${platformPath(name)}/settings`),
  saveSettings: (name: string, body: {
    max_in_flight?: number;
    checkin_concurrency?: number;
    checkin_delay_min?: number;
    checkin_delay_max?: number;
  } & Partial<Record<PlatformSettingField, number | boolean | string>>) =>
    put<PlatformSettings>(`${platformPath(name)}/settings`, body),
  /**
   * 账号调度参数：权重（0 = 恢复默认）、临时冻结（`disabled`）与仅签到
   * （`checkin_only`）。
   *
   * 与 WorkBuddy 账号的 `weight` 同一口径；平台账号的选号在适配器内部完成，
   * 不经过上游账号池。冻结只影响调度与批量任务，不动凭据；仅签到只退出
   * 推理选号，签到与平台任务照常。`proxy` 空串 = 跟随号池，`__direct__` =
   * 强制直连，其余为「设置 → 代理」里的线路名。
   */
  updateAccount: (
    name: string,
    uid: string,
    body: {
      weight?: number;
      disabled?: boolean;
      checkin_only?: boolean;
      proxy?: string;
      reason?: string;
    },
  ) =>
    patch<{platform: string; account: PlatformAccount}>(
      `${platformPath(name)}/accounts/${encodeURIComponent(uid)}`, body),
  /**
   * 强制冷却到某个时刻。
   *
   * 三种写法任选其一：`duration_seconds`（相对时长）、`until`（ISO / epoch
   * 秒）、`permanent`（永久）。冷却期间账号不会被选号，到期自动恢复。
   */
  setCooling: (
    name: string,
    uid: string,
    body: {duration_seconds?: number; until?: string | number; permanent?: boolean; reason?: string},
  ) =>
    post<{platform: string; account: PlatformAccount}>(
      `${platformPath(name)}/accounts/${encodeURIComponent(uid)}/cooling`, body),
  /** 立即解除强制冷却（含永久） */
  clearCooling: (name: string, uid: string) =>
    del<{platform: string; account: PlatformAccount}>(
      `${platformPath(name)}/accounts/${encodeURIComponent(uid)}/cooling`),
  /**
   * 账号的任务状态（Loomy：激活情况 + 上次同步的签到 / 邀请码缓存；
   * DuMate：成长任务 / 抽奖 / 邀请码）。
   *
   * 只读，不会顺手签到——签到是显式动作，走 `runTask(name, uid, 'checkin')`。
   */
  taskStatus: (name: string, uid: string) =>
    get<{platform: string; task: PlatformTaskStatus}>(
      `${platformPath(name)}/accounts/${encodeURIComponent(uid)}/tasks`),
  /**
   * 执行任务动作：`checkin`（签到 + 同步邀请码）/ `bind_invite` / `redeem`
   * / `complete_task` / `draw` / `claim_prize`。
   *
   * 绑定邀请码是一次性的（绑错无法解绑），后端在已绑定时直接 409；
   * DuMate 抽奖每次必须由后端生成新的幂等键。
   */
  runTask: (
    name: string,
    uid: string,
    action:
      | 'checkin'
      | 'bind_invite'
      | 'redeem'
      | 'complete_task'
      | 'draw'
      | 'claim_prize'
      | 'redeem_reward'
      | 'makeup',
    body?: {
      invite_code?: string;
      code?: string;
      task_id?: string;
      draw_record_id?: string;
      contact?: string;
      reward_id?: number | string;
      stat_id?: number | string;
      date?: string;
      makeup_time?: string;
    },
  ) =>
    post<{platform: string; action: string; task: PlatformTaskResult}>(
      `${platformPath(name)}/accounts/${encodeURIComponent(uid)}/tasks/${action}`,
      body ?? {}),
};

/* ── 模型组合（跨平台加权路由组）─────────────────────────
 *
 * 组合把多个平台/模型挂到同一个下游名（`combo/<name>`）上，每个请求按权重挑
 * 一个成员发出去——整体上积分从多个平台扣。成员不要求同名。
 *
 * 写接口是**整份替换**（不是单条增删）：配置量很小，整份提交让「删掉一个成员」
 * 与「改权重」走同一条路径，也便于后端做跨条目的重名校验。
 */
export const comboApi = {
  list: () => get<{combos: Combo[]}>('/api/settings/combos'),
  save: (combos: Combo[]) =>
    post<{combos: Combo[]}>('/api/settings/combos', {combos}),
};

/* ── 聊天测试台 ─────────────────────────────────────── */
export const playgroundApi = {
  /**
   * 可选模型 + 各自支持的推理档位（与模型中心同源）。
   *
   * `platform` 非空（且不是 WorkBuddy）时改读平台适配器的清单——
   * 平台模型与腾讯目录没有交集，混用会让下拉里全是调不通的名字。
   */
  models: (realm: Realm = 'cn', platform?: string) =>
    get<PlaygroundModels>('/api/playground/models', {realm, platform}),
};

/* ── API 密钥 ───────────────────────────────────────── */
/* ── 多上游（账号池分组，见 server/upstreamsvc.py）────
 * 密钥绑定上游后，它的请求只走那个上游的账号池；未绑定 = 默认上游。
 * 写接口是**会话管理员**专属（带着上游 api_key，属配置级凭据）。
 *
 * 注意 `UpstreamWrite` 与 `UpstreamEndpoint` 是**两套形状**：`api_key` 只在请求里
 * 出现（响应只回脱敏值与 has_key，见 routers/upstreams.py 的 _serialize）。 */
export type UpstreamWrite = {
  name: string;
  base_url: string;
  api_key?: string;
  note?: string;
  enabled?: boolean;
  /**
   * 该分组的本地账号目录（绝对路径）。账号页的「分组」视图按它列账号 /
   * 添号 / 移动账号；空串 = 该分组只用于密钥转发。
   */
  auth_dir?: string;
  /** 该分组上游实例的容器名（可选）：「重启该分组」按它 docker restart。 */
  container?: string;
};

export const upstreamsApi = {
  list: () => get<{items: UpstreamEndpoint[]}>('/api/upstreams'),
  create: (body: UpstreamWrite) => post<UpstreamEndpoint>('/api/upstreams', body),
  update: (id: number, body: Partial<UpstreamWrite>) =>
    patch<UpstreamEndpoint>(`/api/upstreams/${id}`, body),
  remove: (id: number) => del<{ok: boolean}>(`/api/upstreams/${id}`),
  /** 探测该上游是否可达（走它的 /healthz）；失败原因原样返回给界面。 */
  probe: (id: number) => post<{ok: boolean; message: string}>(`/api/upstreams/${id}/probe`),
};

export const keyApi = {
  list: () => get<ApiKey[]>('/api/keys'),
  create: (body: Partial<ApiKey>) => post<ApiKey>('/api/keys', body),
  update: (id: number, body: Partial<ApiKey>) => patch<ApiKey>(`/api/keys/${id}`, body),
  remove: (id: number) => del<{ok: boolean}>(`/api/keys/${id}`),
  resetUsage: (id: number) => post<{ok: boolean}>(`/api/keys/${id}/reset-usage`),
  /**
   * 取回一把已创建密钥的明文（「再复制一次」）。
   *
   * 面板现在把明文也存了一份（只为这一下；网关校验仍走哈希）。这条接口要求
   * **会话管理员**，且每次调用都写一条审计日志——列表只回前缀，只能在这里拿。
   * 存量密钥（保存明文之前的版本）回 409，界面据此提示「需要重新建一把」。
   */
  reveal: (id: number) => post<{id: number; name: string; prefix: string; key: string}>(
    `/api/keys/${id}/reveal`),
  /**
   * 检查模型白名单里哪些名字匹配不到已知模型（issue #46）。
   *
   * 判据在后端（与调用侧同一份），前端只负责显示——不然就是第二份事实来源。
   * `checked: false` 表示拿不到模型清单（缓存未就绪），此时**不能**把空
   * `unknown` 当成「全部正确」展示。
   */
  checkModels: (models: string[], realm: string) =>
    post<{checked: boolean; unknown: string[]; reason?: string}>(
      '/api/keys/check-models', {models, realm}),
  /**
   * 把一把**刚创建**的密钥导出为客户端配置片段（cc-switch / ZCode）。
   *
   * 必须传明文 `token`：这个端点刻意不按 key_id 查库，前提就是「调用方此刻
   * 手里有明文」。因此它只在一次性展示弹窗里被调用，密钥列表那行（只有
   * prefix）导不出来。
   */
  exportConfig: (body: {
    client: 'ccswitch' | 'zcode';
    token: string;
    app?: 'claude' | 'codex';
    baseUrl?: string;
    providerName?: string;
    models?: string[];
    defaultModel?: string;
  }) => post<KeyExportResult>('/api/keys/export', body),
  /**
   * 本机导入的可用状态（**只读探测**，不写任何东西）。
   *
   * 要看三件事：面板侧开关是否打开、这次请求是否来自面板所在机器、目标
   * 客户端是否已安装且未在运行。三者齐了才谈得上「一键导入」——界面据此
   * 提前把不能用的原因说清楚，用户就不会点完才知道不行。
   *
   * 开关关着时返回 200 + `enabled: false`（报错会被当成故障，而这里只是
   * 一个默认关闭的可选特性）。
   */
  importLocalStatus: () => get<KeyImportStatus>('/api/keys/import-local/status'),
  /**
   * 把刚创建的密钥**直接写进本机**的 cc-switch / ZCode 配置（真一键）。
   *
   * 与 `exportConfig` 同一份参数、同一份配置生成逻辑，区别只在去向：导出把
   * 片段交给用户，导入替用户落盘。返回体里**没有密钥**。
   *
   * 可预期的失败都有明确状态码，`errText` 能直接取到可照做的说明：
   * 403 = 开关没开或不是本机访问；404 = 本机没装该客户端；
   * 409 = 客户端正在运行（或探测不到），退出客户端后可重试。
   */
  importLocal: (body: {
    client: 'ccswitch' | 'zcode';
    token: string;
    app?: 'claude' | 'codex';
    baseUrl?: string;
    providerName?: string;
    models?: string[];
    defaultModel?: string;
    /** 是否把导入的供应商设为当前（cc-switch 置 is_current；ZCode 移到最前） */
    setCurrent?: boolean;
    /**
     * 导入方式。`auto`（默认）= 能走客户端官方深链就走深链；
     * `deeplink` / `direct` 是给它兜底和排障用的强制值。
     */
    mode?: 'auto' | 'deeplink' | 'direct';
    /**
     * 直写方式下，客户端正在运行就替用户关掉、写完再拉起来。
     * 关掉前会先确认定位得到它的可执行文件——关掉却拉不起来比不改更糟。
     */
    closeRunning?: boolean;
  }) => post<KeyImportResult>('/api/keys/import-local', body),
  /**
   * 自动检测客户端装在哪（「自动检测」按钮）。
   *
   * 为什么需要：安装路径因机器而异——绿色版可能解压在 `E:\cc swich\`，安装版在
   * `%LOCALAPPDATA%\Programs\…`。检测顺序是"可信度从高到低"：环境变量 →
   * 运行中的进程 → 注册表里的协议处理器 → 上次结果 → 常见安装位 → 受限扫描。
   * 命中后会缓存在面板数据目录，之后不用再扫。**只读**，不写用户配置。
   */
  importLocalDetect: (client: 'ccswitch' | 'zcode' = 'ccswitch') =>
    get<KeyImportDetectResult>('/api/keys/import-local/detect', {client}),
};

/* ── 红包：批量发放带额度的密钥（见 server/redpacket.py）────
 * create 返回**明文 key**；红包份额里也保留明文供领取者抽走。 */
export const redPacketApi = {
  list: () => get<RedPacket[]>('/api/red-packets'),
  detail: (id: number) => get<RedPacketDetail>(`/api/red-packets/${id}`),
  create: (body: {
    title: string;
    quota_kind: RedPacketKind;
    total_amount: number;
    shares: number;
    mode: RedPacketMode;
    /** 有效期（天）。null = 用后端默认值（7 天） */
    ttl_days: number | null;
    /** 模型白名单：**token 红包必填、积分红包必须为空**（见 server/redpacket.py） */
    models: string[];
  }) => post<CreatedRedPacket>('/api/red-packets', body),
  /** 收回整批（停用这批密钥，可逆）。返回停用的数量。 */
  revoke: (id: number) => post<{revoked: number}>(`/api/red-packets/${id}/revoke`),
};

/* ── 抽奖（**公开**，不需要登录）─────────────────────────
 * 收到链接的是同事朋友，不该要求他们注册账号。防滥用靠「每 IP 一次」
 * + 128 位抽奖码 + 有效期。 */
export const claimApi = {
  info: (code: string) => get<ClaimInfo>(`/api/claim/${encodeURIComponent(code)}`),
  /** 抽一份。同一 IP 第二次会 409（提示「你已经抽过了」）。 */
  draw: (code: string) => post<DrawResult>(`/api/claim/${encodeURIComponent(code)}`, {}),
};

/* ── 访问令牌（管理面作用域化 API Token）──────────────────
 * 与 keyApi 是两套：那个是给下游调模型的网关密钥，这个授权管理接口。
 * 明文只在创建时返回一次。 */
export const tokenApi = {
  list: () => get<ApiToken[]>('/api/tokens'),
  create: (body: {name: string; scope: 'readonly' | 'admin'; expires_at: number | null}) =>
    post<CreatedApiToken>('/api/tokens', body),
  update: (id: number, body: {
    name?: string;
    scope?: 'readonly' | 'admin';
    enabled?: boolean;
    expires_at?: number | null;
  }) => patch<ApiToken>(`/api/tokens/${id}`, body),
  remove: (id: number) => del<{ok: boolean}>(`/api/tokens/${id}`),
};

/* ── 本地登录器（Windows 客户端）─────────────────────────
 * 契约见 docs/local-login-client.md。
 *
 * 与 tokenApi 的分工：令牌给脚本 / CI 免登录调管理接口；登录器给**用户自己
 * 电脑上的那个程序**——它拿到的是一枚窄作用域的设备令牌，只能发起登录 /
 * 提交回调 / 导入账号。 */
export const loginClientApi = {
  /** 生成一次性配对码（面板侧生成，客户端拿去换设备令牌）。 */
  createPairing: () => post<LoginClientPairing>('/api/login-client/pairing', {}),
  /** 列出已配对的登录器（不含明文与哈希）。 */
  list: () => get<LoginClient[]>('/api/login-client/devices'),
  update: (id: number, body: {enabled?: boolean}) =>
    patch<{id: number; enabled: boolean}>(`/api/login-client/devices/${id}`, body),
  remove: (id: number) => del<{id: number; deleted: boolean}>(`/api/login-client/devices/${id}`),
};

/* ── 日志 ───────────────────────────────────────────── */
export const logApi = {
  list: (params: Record<string, unknown>) => get<Page<RequestLog>>('/api/logs', params),
  clear: () => post<{ok: boolean}>('/api/logs/clear'),
  /** 账号列的自诊断：日志从哪读、读到几行、为什么可能是空的（issue #232） */
  accountBackfill: () => get<AccountBackfillInfo>('/api/logs/account-backfill'),
  /**
   * 某一个组合的请求日志（按 `combo/<name>` 精确匹配，不是 LIKE）。
   *
   * 组合卡片看的是「这个组合实际把请求发给了谁」，日志页的模型模糊筛选
   * 会把 `combo/fast` 与 `combo/fast2` 混在一起。
   */
  comboLogs: (name: string, params?: ComboLogQuery) =>
    get<ComboLogsResponse>(
      `/api/logs/combo/${encodeURIComponent(name)}`,
      params as Record<string, unknown> | undefined,
    ),
  /**
   * 组合日志导出（CSV）。不受弹窗分页限制，按所选时间范围导出。
   *
   * 后端有行数上限，超出时只给最近的一段；`truncated` / `rows` / `total`
   * 直接取自响应头，前端据此**如实**提示用户缩小范围，而不是假装导全了。
   */
  comboLogsExport: async (name: string, params?: ComboLogQuery) => {
    const response = await http.get<Blob>(
      `/api/logs/combo/${encodeURIComponent(name)}/export`,
      {params, responseType: 'blob'},
    );
    const disposition = String(response.headers['content-disposition'] || '');
    const filename = /filename="?([^";]+)"?/.exec(disposition)?.[1]
      || `combo-${name}-logs.csv`;
    return {
      blob: response.data,
      filename,
      truncated: response.headers['x-export-truncated'] === '1',
      rows: Number(response.headers['x-export-rows'] || 0),
      total: Number(response.headers['x-export-total'] || 0),
    };
  },
};

/* ── 用量统计 ───────────────────────────────────────── */
/** 自定义日期范围（issue #257）：两端都含；与 days 同时传时后端优先用日期。 */
export interface StatsRange {
  start?: string;
  end?: string;
}

export const statsApi = {
  /** realm 非空时只统计该版本；platform 非空时只统计该平台（见平台下拉） */
  summary: (realm?: Realm, platform?: string) =>
    get<StatsSummary>('/api/stats/summary', {realm, platform}),
  daily: (days = 30, realm?: Realm, platform?: string, range?: StatsRange) =>
    get<UsagePoint[]>('/api/stats/daily', {days, realm, platform, ...range}),
  /**
   * 某天**按小时**的用量（默认今天）。「今日」趋势图用它 —— 范围只有一天时
   * 按天聚合只有一根柱子。后端固定返回 24 个桶（补零），前端不必再补。
   */
  hourly: (day?: string, realm?: Realm, platform?: string) =>
    get<UsageHourPoint[]>('/api/stats/hourly', {day, realm, platform}),

  /** 积分收支（收入 / 支出）按天聚合 + 今日 / 近 7 天合计 */
  creditsFlow: (days = 30, realm?: Realm, platform?: string, range?: StatsRange) =>
    get<CreditsFlow>('/api/stats/credits', {days, realm, platform, ...range}),
  byModel: (days = 30, realm?: Realm, platform?: string, range?: StatsRange) =>
    get<UsageBreakdown[]>('/api/stats/by-model', {days, realm, platform, ...range}),
  byKey: (days = 30, realm?: Realm, platform?: string, range?: StatsRange) =>
    get<UsageBreakdown[]>('/api/stats/by-key', {days, realm, platform, ...range}),
  /** 按「日期 × 账号」聚合（issue #402）；同一范围解析规则 */
  byAccount: (days = 30, realm?: Realm, platform?: string, range?: StatsRange) =>
    get<AccountUsageResponse>('/api/stats/by-account',
      {days, realm, platform, ...range}),
  /** 按「账号 × 模型」聚合（issue #369） */
  byAccountModel: (days = 30, realm?: Realm, platform?: string, range?: StatsRange) =>
    get<AccountModelUsageResponse>('/api/stats/by-account-model',
      {days, realm, platform, ...range}),
  /** 按「IP × 密钥」聚合：看哪个来源用哪把密钥、用了多少 */
  byIp: (days = 30, realm?: Realm, platform?: string, range?: StatsRange) =>
    get<IpUsageResponse>('/api/stats/by-ip', {days, realm, platform, ...range}),
  /**
   * 上游自己那份统计（issue #59）。口径与本页其它数字不同：含**直连上游**的调用，
   * 且是自上游进程启动以来的累计（没有时段概念）。
   */
  upstream: () => get<UpstreamStats>('/api/stats/upstream'),
  /** 按请求日志回填用量缺口（幂等） */
  rebuildUsage: () =>
    post<{rows_before: number; rows_after: number; requests_delta: number; tokens_delta: number}>(
      '/api/stats/rebuild-usage',
    ),
  repairUsage: () =>
    post<{repaired: number; requests: number; tokens: number}>('/api/stats/repair-usage'),
  /**
   * 实时并发 / RPM / 近 3 分钟走势。
   *
   * 与上面那些「按天聚合」的不是一回事：`inflight`/`capacity` 是**此刻**的瞬时值
   * （来自上游 /status），`rpm_*`/`peaks`/`series` 来自本库、只含已完成请求。所以
   * 它们的刷新节奏也不同（界面每 1 秒拉一次），也不跟 `range` 自定义区间走。
   */
  realtime: (days = 1) => get<StatsRealtime>('/api/stats/realtime', {days}),
};

/* ── 安全 / IP ──────────────────────────────────────── */
export const securityApi = {
  config: () => get<SecurityConfig>('/api/security/config'),
  saveConfig: (body: SecurityConfig) => post<SecurityConfig>('/api/security/config', body),
  rules: () => get<IpRule[]>('/api/security/rules'),
  addRule: (body: {kind: 'allow' | 'deny'; cidr: string; note?: string}) =>
    post<IpRule>('/api/security/rules', body),
  removeRule: (id: number) => del<{ok: boolean}>(`/api/security/rules/${id}`),
  logs: (limit = 200) => get<IpAccessLog[]>('/api/security/logs', {limit}),
  logsClear: () => post<{ok: boolean}>('/api/security/logs/clear'),
};

/* ── 上游配置 / 用户 ───────────────────────────────── */
/** 代理线路与全局出口代理（设置 → 代理）。凭据一律走服务端的脱敏口径。 */
export const proxyApi = {
  routes: (upstreamId?: number | null) =>
    get<ProxyRouteList>('/api/proxy-routes' + groupQs(upstreamId)),
  create: (name: string, url: string, weight?: number, enabled?: boolean) =>
    post<ProxyRoute & ProxyRouteReload>('/api/proxy-routes', {name, url, weight, enabled}),
  update: (name: string, body: {url?: string; new_name?: string; weight?: number; enabled?: boolean},
           upstreamId?: number | null) =>
    put<ProxyRoute & ProxyRouteReload & {bound_failed?: number}>(`/api/proxy-routes/${encodeURIComponent(name)}` + groupQs(upstreamId), body),
  remove: (name: string, force: boolean, upstreamId?: number | null) => {
    // 查询串自己拼：groupQs 只负责分组参数，force 是这条接口特有的
    const qs = new URLSearchParams();
    if (upstreamId) qs.set('upstream_id', String(upstreamId));
    if (force) qs.set('force', '1');
    const query = qs.toString();
    return del<ProxyRouteReload & {name: string; bound_cleared: number; bound_failed?: number}>(
      `/api/proxy-routes/${encodeURIComponent(name)}${query ? `?${query}` : ''}`);
  },
  import: (text: string) =>
    post<ProxyRouteReload & {imported: number; problems: string[]}>('/api/proxy-routes/import', {text}),
  probe: (name: string) => post<ProxyProbe>('/api/proxy-routes/probe', {name}),
  /** 绑定管理：全部账号 + 各自绑定的线路（空 = 跟随池策略） */
  bindings: (upstreamId?: number | null) =>
    get<RouteBindingsResponse>('/api/proxy-routes/bindings' + groupQs(upstreamId)),
  /** 自动分配 N 台账号到这条线路（未绑定的优先，挑完仍可手动增删） */
  autoAssign: (name: string, count: number, upstreamId?: number | null) =>
    post<{updated: number; requested: number; candidates: number; unbound_left: number}>(
      `/api/proxy-routes/${encodeURIComponent(name)}/auto-assign` + groupQs(upstreamId),
      {count}),
  /** 池配置：开关 / 策略 / 间隔 */
  savePool: (body: {enabled?: boolean; strategy?: string; interval_seconds?: number}) =>
    put<ProxyPool>('/api/settings/proxy-pool', body),
  settings: () => get<ProxySettings>('/api/settings/proxy'),
  saveSettings: (body: {http_proxy?: string; update_proxy?: string;
                           global_proxy_enabled?: boolean}) =>
    put<ProxySettings>('/api/settings/proxy', body),
  probeGlobal: () => post<ProxyProbe>('/api/settings/proxy/probe', {}),
};

export const settingsApi = {
  upstream: () => get<UpstreamConfig>('/api/settings/upstream'),
  saveUpstream: (body: Record<string, unknown>) =>
    post<UpstreamConfig>('/api/settings/upstream', body),
  /** 测试 Upstash 连通性；token 留空表示使用已保存的值 */
  testUpstash: (url: string, token?: string) =>
    post<{ok: boolean; message: string}>('/api/settings/upstash/test', {url, token}),
  /** 上游重载状态（保存配置后自动重启） */
  reloadState: () => get<ReloadState>('/api/upstream/reload-state'),
  /** 立即重启上游（一般无需手动调用，保存配置会自动重载） */
  reloadUpstream: () =>
    post<{ok: boolean; message: string}>('/api/settings/upstash/reload'),
  /** 计费价目表（issue #380）：版本、生效档、覆盖情况、节假日缺口 */
  pricing: () => get<PricingInfo>('/api/settings/pricing'),
  /** 保存覆盖价目；传 null 恢复成随版本分发的那份 */
  savePricing: (body: Record<string, unknown> | null) =>
    put<PricingInfo>('/api/settings/pricing', body),
  modelMap: () => get<Record<string, string>>('/api/settings/model-map'),
  saveModelMap: (body: Record<string, string>) =>
    post<Record<string, string>>('/api/settings/model-map', body),
  /** 全局模型可见性策略：`hidden` 藏掉 + `allowed` 只开放这些（空 = 不限制）。
   *  列表与点名调用同时生效；`allowed` ∩ `hidden` 以隐藏为准（见 services/modelpolicy） */
  modelPolicy: () => get<{hidden: string[]; allowed: string[]}>('/api/settings/model-policy'),
  saveModelPolicy: (body: {hidden?: string[]; allowed?: string[]}) =>
    post<{hidden: string[]; allowed: string[]}>('/api/settings/model-policy', body),
  users: () => get<UserItem[]>('/api/users'),
  /** 管理端审计日志（登录/改密码/增删用户等，仅管理员可读） */
  auditLogs: (limit = 200) => get<AuditLogPage>('/api/audit-logs', {limit}),
  addUser: (body: {username: string; password: string; role: string}) =>
    post<UserItem>('/api/users', body),
  /** 改密码 / 改角色；会吊销该用户的既有会话（改自己则需重新登录） */
  updateUser: (username: string, body: {password?: string; role?: string}) =>
    patch<UserItem & {sessions_revoked?: boolean; relogin_required?: boolean}>(
      `/api/users/${encodeURIComponent(username)}`, body),
  removeUser: (username: string) => del<{ok: boolean}>(`/api/users/${encodeURIComponent(username)}`),
};

/* ── 页面监控（watchdog）──────────────────────────────── */
/**
 * 上游网页改版监控：配置 / 状态 / 立即检测 / 基线 / 邮件出口 / 测试发信。
 *
 * 全部要求管理员 —— 状态里有账号昵称与收件地址，配置里有 LLM 地址与打码凭据。
 * 「立即检测」是同步返回的：一轮是几次页面抓取 + 一两个只读查询，正常几秒内
 * 结束，界面可以直接把结果写出来，不用再引入一套任务轮询。
 */
export const watchdogApi = {
  config: () => get<WatchdogConfigResponse>('/api/watchdog/config'),
  /** 只传要改的段即可；打码值 `********` 表示保持原密码/密钥不变 */
  saveConfig: (body: Record<string, unknown>) =>
    put<WatchdogSaveResult>('/api/watchdog/config', body),
  status: () => get<WatchdogStatus>('/api/watchdog/status'),
  /**
   * 一轮可能是「页面 25s + 资源预算 40s + LLM 60s」，超过全局 60s 上限——
   * 超时只影响这一次等待，后端仍会跑完并落库；但界面会显示一条失败，
   * 用户会以为没检测。这里单独放宽到 4 分钟。
   */
  run: async () => (await http.post<WatchdogRunResult>(
    '/api/watchdog/run', {}, {timeout: 240000})).data,
  /** 清掉全部基线：下次检测只重建指纹，不告警（改版后误报时用） */
  resetBaseline: () =>
    post<{ok: boolean; cleared: number; message: string}>('/api/watchdog/baseline', {}),
  /**
   * 三个「测试」都接受表单当前值（不必先保存）：用户填完 SMTP 主机就会点
   * 检测，要求先保存再测试等于把一步藏在别处。未传 body 时后端用已保存配置。
   */
  checkEgress: (mail?: Partial<WatchdogMailConfig>) =>
    post<WatchdogEgress>('/api/watchdog/mail/egress', mail ?? {}),
  testMail: (mail?: Partial<WatchdogMailConfig>) =>
    post<WatchdogMailTest>('/api/watchdog/mail/test', mail ?? {}),
  /** 检测 AstrBot 地址 / 密钥 / scope，并列出可用平台适配器（拼 UMO 用） */
  qqBots: (qq?: Partial<WatchdogQqConfig>) =>
    post<WatchdogQqBotsResult>('/api/watchdog/qq/bots', qq ?? {}),
  /** 发一条 QQ 测试消息（同样用表单当前值，不要求先保存） */
  testQq: async (qq?: Partial<WatchdogQqConfig>) =>
    (await http.post<WatchdogQqTest>(
      '/api/watchdog/qq/test', qq ?? {}, {timeout: 60000})).data,
  testLlm: async (llm?: Partial<WatchdogLlmConfig>) =>
    (await http.post<{ok: boolean; verdict: WatchdogVerdict}>(
      '/api/watchdog/llm/test', llm ?? {}, {timeout: 120000})).data,
  testWebhook: async (webhook?: Partial<WatchdogWebhookConfig>) =>
    (await http.post<WatchdogWebhookResult>(
      '/api/watchdog/webhook/test', webhook ?? {}, {timeout: 30000})).data,
};

export type {Account};

/* ── 系统维护（一键更新）──────────────────────────────── */
export const systemApi = {
  updateStatus: () => get<UpdateStatus>('/api/system/update-status'),
  /** 检测新版本；force=true 绕过 6 小时缓存 */
  checkUpdate: (force = false) => get<UpdateCheck>('/api/system/check-update', {force}),
  versions: () => get<Versions>('/api/system/versions'),
  /** GitHub Token（版本检测 / 一键更新的认证）：读回掩码，写只传明文 */
  githubToken: () => get<{configured: boolean; masked: string; source: 'env' | 'panel' | ''}>(
    '/api/settings/github-token'),
  saveGithubToken: (token: string) =>
    put<{configured: boolean; masked: string}>('/api/settings/github-token', {token}),
  /** GitHub 镜像（issue #216）：国内机器用它加速版本检测与发布包下载 */
  githubMirror: () => get<GithubMirror>('/api/settings/github-mirror'),
  saveGithubMirror: (mirror: string) =>
    put<GithubMirror>('/api/settings/github-mirror', {mirror}),
  /** 网关数据面 CORS（上游 #445）：给浏览器里的前端页面直连 `/v1` 用 */
  gatewayCors: () => get<GatewayCors>('/api/settings/gateway-cors'),
  saveGatewayCors: (body: Partial<Pick<GatewayCors, 'enabled' | 'origins' | 'max_age'>>) =>
    put<GatewayCors>('/api/settings/gateway-cors', body),
  /** 自动更新：定时检测，在时间窗内自动执行一键更新 */
  autoUpdate: () => get<AutoUpdateInfo>('/api/settings/auto-update'),
  saveAutoUpdate: (cfg: AutoUpdateConfig) =>
    put<AutoUpdateInfo>('/api/settings/auto-update', cfg),
  /**
   * 启动一键更新；target: manager | upstream | both。
   * source='uploaded' 用面板里已上传的离线升级包（issue #153）。
   */
  startUpdate: (target: 'manager' | 'upstream' | 'both', source: 'release' | 'uploaded' = 'release') =>
    post<{ok: boolean; message: string}>('/api/system/update', {target, source}),
  /** 已上传的离线升级包元信息 */
  packageMeta: () => get<UpdatePackageMeta>('/api/system/update-package'),
  /**
   * 上传离线升级包（发布页下载的 .tar.gz）。
   * `expectedSha256` 是发布页那串摘要；服务端默认必填，缺失会直接拒收。
   */
  uploadPackage: (file: File, expectedSha256: string) => {
    const body = new FormData();
    body.append('file', file, file.name);
    body.append('expected_sha256', expectedSha256);
    return post<UpdatePackageMeta>('/api/system/update-package', body);
  },
  deletePackage: () => del<{ok: boolean}>('/api/system/update-package'),
  /**
   * 清除上次更新的结果与日志（issue #105）。
   *
   * 此前失败记录只能靠「下次发起更新」覆盖：状态文件与 update.log 都留着，
   * 界面上那条「更新未完成」与日志永远擦不掉，用户得进容器手删文件。
   * 更新进行中后端会拒绝（409）——那会把「正在更新」看丢。
   */
  clearUpdateStatus: () =>
    del<{ok: boolean; message: string}>('/api/system/update-status'),
  /** 更新日志（解析仓库根目录 CHANGELOG.md，离线可用） */
  changelog: () => get<Changelog>('/api/system/changelog'),
};

/* ── PostgreSQL 异地备份（设置 → 数据备份）────────────── */
export const pgSyncApi = {
  config: () => get<PgSyncConfigResponse>('/api/settings/pg-sync'),
  /** 保存连接配置；password 传掩码或空串表示沿用已保存的值 */
  save: (body: Partial<PgSyncConfig>) =>
    post<{config: PgSyncConfig}>('/api/settings/pg-sync', body),
  /** 探测连通性。表单里刚填的值优先，没填的字段回落到已保存的配置 */
  test: (body: Partial<PgSyncConfig>) =>
    post<PgSyncTestResult>('/api/settings/pg-sync/test', body),
  /** 把本地数据全量推到 PostgreSQL（只读本地，不会改动它） */
  exportData: () =>
    post<{ok: boolean; message: string; status: PgSyncStatus}>('/api/settings/pg-sync/export'),
  /** 从 PostgreSQL 拉回数据。**会覆盖本地数据**，前端必须先二次确认 */
  importData: () =>
    post<{ok: boolean; message: string; status: PgSyncStatus}>('/api/settings/pg-sync/import'),
  status: () => get<PgSyncStatus>('/api/settings/pg-sync/status'),
};
