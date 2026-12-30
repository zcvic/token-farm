using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;

namespace TokenFarmLogin
{
    /// <summary>浏览器里一条明文 Cookie（只留筛选要用的几个字段）。</summary>
    internal sealed class BrowserCookie
    {
        public string Name = "";
        public string Value = "";
        public string Domain = "";
        public string Path = "";
    }

    /// <summary>
    /// 调起本机 Chromium 系浏览器（独立临时配置），用 CDP 读明文 Cookie。
    ///
    /// 为什么是「调起浏览器」而不是内嵌 WebView2：
    ///
    ///   · WebView2 要随 exe 一起发 `WebView2Loader.dll`（原生）与托管 DLL，
    ///     还要用户机器上装了 WebView2 Runtime——登录器本来是**单文件 50KB**
    ///     的兜底工具，为了取一次 Cookie 背上这套依赖不划算；
    ///   · 用户机器上 Windows 10/11 一定有 Edge，多数还有 Chrome。调起它，
    ///     用**临时配置**（`--user-data-dir`）走一遍真实登录页，登录态干净、
    ///     不碰用户自己的书签 / 扩展 / 已登录账号；
    ///   · 读 Cookie 走 CDP 的 `Storage.getCookies`：浏览器自己把**明文**交
    ///     出来，客户端因此不需要 DPAPI / AES-GCM / app-bound（`v20`）那一套，
    ///     也就没有「客户端解密」这条要维护的协议知识。
    ///
    /// 代价：用户在弹出窗口里要**重新登录一次**（临时配置没有他的登录态），
    /// 而且窗口顶部会有 Chrome 的「正在使用不受支持的调试端口」提示条。这两点
    /// 都在文档里写清楚了；「粘贴 Cookie」始终保留为兜底。
    /// </summary>
    internal sealed class BrowserSession : IDisposable
    {
        private static readonly JavaScriptSerializer Json = new JavaScriptSerializer();

        private Process _process;
        private string _profileDir;
        private CdpClient _cdp;
        private string _exe;
        private readonly List<Process> _auxProcesses = new List<Process>();

        public string BrowserName = "";
        /// <summary>Dispose 时是否保留临时 profile（双平台串行登录结束前共用同一份）。</summary>
        public bool KeepProfile;

        /// <summary>找本机浏览器：优先 Chrome，其次 Edge（Windows 自带）。</summary>
        public static string Locate()
        {
            // 测试 / 非标准安装：显式指定可执行文件。
            string overridePath = Environment.GetEnvironmentVariable("TOKENFARM_BROWSER");
            if (!string.IsNullOrEmpty(overridePath) && File.Exists(overridePath))
            {
                return overridePath;
            }
            string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string pf = Environment.GetEnvironmentVariable("ProgramFiles") ?? "";
            string pf86 = Environment.GetEnvironmentVariable("ProgramFiles(x86)") ?? "";
            string[] candidates = new string[]
            {
                Combine(local, "Google", "Chrome", "Application", "chrome.exe"),
                Combine(pf, "Google", "Chrome", "Application", "chrome.exe"),
                Combine(pf86, "Google", "Chrome", "Application", "chrome.exe"),
                Combine(pf86, "Microsoft", "Edge", "Application", "msedge.exe"),
                Combine(pf, "Microsoft", "Edge", "Application", "msedge.exe"),
                Combine(local, "Microsoft", "Edge", "Application", "msedge.exe"),
                Combine(pf, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
                Combine(local, "BraveSoftware", "Brave-Browser", "Application", "brave.exe"),
                Combine(pf, "Chromium", "Application", "chrome.exe"),
                Combine(local, "Chromium", "Application", "chrome.exe"),
            };
            foreach (string candidate in candidates)
            {
                if (candidate.Length > 0 && File.Exists(candidate))
                {
                    return candidate;
                }
            }
            return "";
        }

        private static string Combine(string root, params string[] parts)
        {
            if (string.IsNullOrEmpty(root))
            {
                return "";
            }
            string path = root;
            foreach (string part in parts)
            {
                path = Path.Combine(path, part);
            }
            return path;
        }

        /// <summary>开一个临时配置的浏览器窗口，并连上它的调试接口。</summary>
        public static BrowserSession Launch(string url)
        {
            return Launch(url, null);
        }

        /// <summary>
        /// 同上；`cancelled` 非空时用于在用户已经关掉登录窗口后尽快中止
        /// 启动等待（否则会在后台空等最多 40 秒，浏览器还会被拉起来）。
        /// </summary>
        public static BrowserSession Launch(string url, Func<bool> cancelled)
        {
            string exe = Locate();
            if (exe.Length == 0)
            {
                throw new InvalidOperationException(
                    "没找到 Chrome / Edge / Brave。请安装它们之一，或改用「粘贴 Cookie」");
            }
            if (cancelled != null && cancelled())
            {
                throw new OperationCanceledException();
            }
            int port = FreePort();
            string dir = Path.Combine(Path.GetTempPath(),
                                      "token-farm-browser-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(dir);
            string args =
                "--user-data-dir=\"" + dir + "\""
                + " --remote-debugging-port=" + port.ToString(CultureInfo.InvariantCulture)
                + " --no-first-run --no-default-browser-check"
                + " --disable-extensions --disable-sync --disable-default-apps"
                + " --disable-popup-blocking --window-size=1100,820";
            if (!string.IsNullOrEmpty(url))
            {
                // 只打开登录页，不让浏览器去猜一个搜索词。
                args += " \"" + url + "\"";
            }
            ProcessStartInfo info = new ProcessStartInfo(exe, args);
            info.UseShellExecute = false;
            Process process = Process.Start(info);
            if (process == null)
            {
                CleanupDirectory(dir);
                throw new InvalidOperationException("浏览器没有启动起来");
            }
            try
            {
                string wsUrl = WaitForPage(process, port, cancelled);
                CdpClient cdp = CdpClient.Connect(new Uri(wsUrl));
                BrowserSession session = new BrowserSession();
                session._process = process;
                session._profileDir = dir;
                session._cdp = cdp;
                session.BrowserName = NameOf(exe);
                return session;
            }
            catch (Exception)
            {
                Kill(process);
                CleanupDirectory(dir);
                throw;
            }
        }

        /// <summary>
        /// 开一个**隔离登录窗口**（独立临时 profile），不连 CDP、不读 Cookie。
        ///
        /// 双平台串行登录靠「同一个临时 profile」共享华为云 IAM 登录态：
        ///   · 每次登录新建独立临时目录，绝不使用用户日常 profile；
        ///   · `anchorTab` 为 true 时同时开一个 `about:blank` 锚点标签；
        ///   · `keepProfile` 为 true 时 Dispose 只关浏览器不删目录，供第二个平台复用。
        /// </summary>
        public static BrowserSession LaunchIsolated(string url, bool anchorTab,
                                                    bool keepProfile,
                                                    Func<bool> cancelled)
        {
            string exe = Locate();
            if (exe.Length == 0)
            {
                throw new InvalidOperationException(
                    "没找到 Chrome / Edge / Brave。请安装它们之一后再试");
            }
            if (cancelled != null && cancelled())
            {
                throw new OperationCanceledException();
            }
            string dir = Path.Combine(Path.GetTempPath(),
                                      "token-farm-browser-" + Guid.NewGuid().ToString("N"));
            Directory.CreateDirectory(dir);
            string args = BuildIsolatedArgs(dir, false);
            if (!string.IsNullOrEmpty(url))
            {
                args += " \"" + url + "\"";
            }
            if (anchorTab)
            {
                args += " about:blank";
            }
            ProcessStartInfo info = new ProcessStartInfo(exe, args);
            info.UseShellExecute = false;
            Process process = Process.Start(info);
            if (process == null)
            {
                CleanupDirectory(dir);
                throw new InvalidOperationException("浏览器没有启动起来");
            }
            BrowserSession session = new BrowserSession();
            session._process = process;
            session._profileDir = dir;
            session._exe = exe;
            session.KeepProfile = keepProfile;
            session.BrowserName = NameOf(exe);
            return session;
        }

        private static string BuildIsolatedArgs(string dir, bool newWindow)
        {
            string args =
                "--user-data-dir=\"" + dir + "\""
                + " --no-first-run --no-default-browser-check"
                + " --disable-extensions --disable-sync --disable-default-apps"
                + " --disable-popup-blocking --window-size=1100,820";
            if (newWindow)
            {
                args += " --new-window";
            }
            return args;
        }

        /// <summary>
        /// 在同一个隔离 profile 里再开一个窗口（复用已有登录态），并保留
        /// 第一个窗口继续运行。只用于双平台串行登录的第二个授权页。
        /// </summary>
        public void OpenWindow(string url, bool anchorTab)
        {
            if (string.IsNullOrEmpty(_exe) || string.IsNullOrEmpty(_profileDir))
            {
                throw new InvalidOperationException("当前窗口不是隔离登录窗口");
            }
            string args = BuildIsolatedArgs(_profileDir, true);
            if (!string.IsNullOrEmpty(url))
            {
                args += " \"" + url + "\"";
            }
            if (anchorTab)
            {
                args += " about:blank";
            }
            ProcessStartInfo info = new ProcessStartInfo(_exe, args);
            info.UseShellExecute = false;
            Process helper = Process.Start(info);
            if (helper != null)
            {
                _auxProcesses.Add(helper);
            }
        }

        /// <summary>关掉登录器自己启动的浏览器进程（不删 profile）。</summary>
        public void Close()
        {
            foreach (Process aux in _auxProcesses)
            {
                try
                {
                    if (!aux.HasExited)
                    {
                        aux.WaitForExit(1500);
                    }
                }
                catch (Exception)
                {
                    // 已退出 / 已转交给主进程。
                }
            }
            _auxProcesses.Clear();
            Kill(_process);
            _process = null;
        }

        /// <summary>
        /// 删除隔离 profile。只允许删本类创建的临时目录（拒绝日常 profile 路径），
        /// 重复调用安全。
        /// </summary>
        public void RemoveProfile()
        {
            string dir = _profileDir;
            _profileDir = null;
            if (string.IsNullOrEmpty(dir))
            {
                return;
            }
            try
            {
                string tempRoot = Path.GetFullPath(Path.GetTempPath());
                string full = Path.GetFullPath(dir);
                string name = Path.GetFileName(full.TrimEnd(
                    Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar));
                if (!full.StartsWith(tempRoot, StringComparison.OrdinalIgnoreCase)
                    || !name.StartsWith("token-farm-browser-",
                                         StringComparison.OrdinalIgnoreCase))
                {
                    return;
                }
            }
            catch (Exception)
            {
                return;
            }
            CleanupDirectory(dir);
        }

        private static string NameOf(string exe)
        {
            string name = Path.GetFileNameWithoutExtension(exe).ToLowerInvariant();
            switch (name)
            {
                case "msedge":
                    return "Edge";
                case "brave":
                    return "Brave";
                case "chromium":
                    return "Chromium";
                default:
                    return "Chrome";
            }
        }

        private static int FreePort()
        {
            // 端口由内核分配；紧接着交给浏览器。中间这段竞争窗口只有几毫秒，
            // 真被抢了会表现为「调试端口没就绪」，用户重试一次即可。
            TcpListener listener = new TcpListener(IPAddress.Loopback, 0);
            listener.Start();
            try
            {
                return ((IPEndPoint)listener.LocalEndpoint).Port;
            }
            finally
            {
                listener.Stop();
            }
        }

        /// <summary>等浏览器把页面开出来：`/json/list` 里有 page 目标才算就绪。</summary>
        private static string WaitForPage(Process process, int port, Func<bool> cancelled)
        {
            string endpoint = "http://127.0.0.1:" + port.ToString(CultureInfo.InvariantCulture)
                              + "/json/list";
            DateTime deadline = DateTime.UtcNow.AddSeconds(40);
            while (DateTime.UtcNow < deadline)
            {
                if (cancelled != null && cancelled())
                {
                    throw new OperationCanceledException();
                }
                if (process.HasExited)
                {
                    throw new InvalidOperationException("浏览器启动后立刻退出了");
                }
                string text = HttpGet(endpoint);
                if (text.Length > 0)
                {
                    object parsed = null;
                    try
                    {
                        parsed = Json.DeserializeObject(text);
                    }
                    catch (Exception)
                    {
                        parsed = null;
                    }
                    IList<object> items = parsed as IList<object>;
                    if (items != null)
                    {
                        foreach (object raw in items)
                        {
                            Dictionary<string, object> item = raw as Dictionary<string, object>;
                            if (item == null)
                            {
                                continue;
                            }
                            string type = CdpClient.Str(item, "type");
                            string ws = CdpClient.Str(item, "webSocketDebuggerUrl");
                            // 旧的 `background_page` / `service_worker` 也能连，
                            // 但 `Storage.getCookies` 的权限在 page 上最稳。
                            if (type == "page" && ws.Length > 0)
                            {
                                return ws;
                            }
                        }
                    }
                }
                Thread.Sleep(250);
            }
            throw new InvalidOperationException("浏览器调试端口 40 秒内没有就绪");
        }

        private static string HttpGet(string url)
        {
            try
            {
                HttpWebRequest request = (HttpWebRequest)WebRequest.Create(url);
                // 本机回环绝不能走系统代理：代理会把 127.0.0.1 也转出去。
                request.Proxy = null;
                request.Timeout = 2000;
                request.ReadWriteTimeout = 2000;
                request.KeepAlive = false;
                using (HttpWebResponse response = (HttpWebResponse)request.GetResponse())
                using (Stream stream = response.GetResponseStream())
                using (StreamReader reader = new StreamReader(stream, Encoding.UTF8))
                {
                    return reader.ReadToEnd();
                }
            }
            catch (Exception)
            {
                return "";
            }
        }

        /// <summary>
        /// 读 `domains` 匹配的 Cookie（含子域）。`domains` 为空表示全都不匹配——
        /// 宁可返回空列表，也不要因为 manifest 少一个字段就把整机 Cookie 发出去。
        /// </summary>
        public List<BrowserCookie> Cookies(IList<string> domains)
        {
            if (_cdp == null)
            {
                throw new InvalidOperationException("浏览器连接已关闭");
            }
            Dictionary<string, object> result = null;
            try
            {
                result = _cdp.Call("Storage.getCookies", null);
            }
            catch (InvalidOperationException)
            {
                // 老版本没有 Storage 域：退回 Network.getAllCookies（要先 enable）。
                try
                {
                    _cdp.Call("Network.enable", null);
                }
                catch (InvalidOperationException)
                {
                    // enable 失败也让后面的 getAllCookies 试一次。
                }
                result = _cdp.Call("Network.getAllCookies", null);
            }
            List<BrowserCookie> found = new List<BrowserCookie>();
            IList<object> items = CdpClient.Value(result, "cookies") as IList<object>;
            if (items == null)
            {
                return found;
            }
            double now = UnixNow();
            foreach (object raw in items)
            {
                Dictionary<string, object> item = raw as Dictionary<string, object>;
                if (item == null)
                {
                    continue;
                }
                string name = CdpClient.Str(item, "name");
                string domain = CdpClient.Str(item, "domain");
                if (name.Length == 0 || !DomainMatches(domain, domains))
                {
                    continue;
                }
                double expires = CdpClient.Num(item, "expires", -1);
                // -1 = 会话 Cookie（关窗口就没）；正数 = 过期时间戳。
                if (expires > 1 && expires < now - 60)
                {
                    continue;
                }
                BrowserCookie cookie = new BrowserCookie();
                cookie.Name = name;
                cookie.Value = CdpClient.Str(item, "value");
                cookie.Domain = domain;
                cookie.Path = CdpClient.Str(item, "path");
                found.Add(cookie);
            }
            return found;
        }

        public static bool DomainMatches(string host, IList<string> domains)
        {
            string text = (host ?? "").Trim().TrimStart('.').ToLowerInvariant();
            if (text.Length == 0 || domains == null)
            {
                return false;
            }
            foreach (string raw in domains)
            {
                string domain = (raw ?? "").Trim().TrimStart('.').ToLowerInvariant();
                if (domain.Length == 0)
                {
                    continue;
                }
                // 精确匹配或子域：`evilintern-ai.org.cn` 不算 `intern-ai.org.cn`。
                if (text == domain || text.EndsWith("." + domain, StringComparison.Ordinal))
                {
                    return true;
                }
            }
            return false;
        }

        /// <summary>登录态 Cookie 是否已经出现——出现了就可以收尾。</summary>
        public static bool HasRequired(IList<BrowserCookie> cookies, IList<string> names)
        {
            if (names == null || names.Count == 0)
            {
                return false;
            }
            foreach (BrowserCookie cookie in cookies)
            {
                if (cookie.Value.Length == 0)
                {
                    continue;
                }
                foreach (string name in names)
                {
                    if (string.Equals(cookie.Name, name, StringComparison.OrdinalIgnoreCase))
                    {
                        return true;
                    }
                }
            }
            return false;
        }

        /// <summary>
        /// 每个 `names` 都出现了才返回 true（`browser.required`）。
        ///
        /// 与 `HasRequired`（出现任意一个即可）相对：墨宝的签到 / 任务按**整段
        /// Cookie** 签名，`_tk` 与 `_uid` 必须一起；只等到 `_tk` 就收尾会把半截
        /// Cookie 交给服务端，换回「只给 _tk 不够」的失败。
        /// </summary>
        public static bool HasAllRequired(IList<BrowserCookie> cookies,
                                          IList<string> names)
        {
            if (names == null || names.Count == 0)
            {
                return false;
            }
            foreach (string name in names)
            {
                bool seen = false;
                foreach (BrowserCookie cookie in cookies)
                {
                    if (cookie.Value.Length == 0)
                    {
                        continue;
                    }
                    if (string.Equals(cookie.Name, name, StringComparison.OrdinalIgnoreCase))
                    {
                        seen = true;
                        break;
                    }
                }
                if (!seen)
                {
                    return false;
                }
            }
            return true;
        }

        /// <summary>
        /// 拼成 `Cookie:` 头。同名 Cookie 只留一条（域更长 / 路径更深的优先），
        /// 登录态那些排前面，超过 `maxChars` 就不再追加——服务端对粘贴长度有上限
        /// （16KB），宁少带几条埋点 Cookie，也不能让整次登录被 400 打回。
        /// </summary>
        public static string Header(IList<BrowserCookie> cookies, IList<string> names,
                                    int maxChars)
        {
            List<BrowserCookie> ordered = new List<BrowserCookie>();
            foreach (BrowserCookie cookie in cookies)
            {
                if (cookie.Value.Length == 0)
                {
                    continue;
                }
                int index = -1;
                for (int i = 0; i < ordered.Count; i++)
                {
                    if (string.Equals(ordered[i].Name, cookie.Name, StringComparison.Ordinal))
                    {
                        index = i;
                        break;
                    }
                }
                if (index < 0)
                {
                    ordered.Add(cookie);
                    continue;
                }
                BrowserCookie seen = ordered[index];
                // 同名的两条（父域 vs 子域、`/` vs `/app`）：留更具体的那条。
                if (cookie.Domain.Length > seen.Domain.Length
                    || (cookie.Domain.Length == seen.Domain.Length
                        && cookie.Path.Length > seen.Path.Length))
                {
                    ordered[index] = cookie;
                }
            }
            // 登录态优先（稳定排序：两段冒泡足够，数量是几十条）。
            for (int i = 0; i < ordered.Count; i++)
            {
                for (int j = i + 1; j < ordered.Count; j++)
                {
                    bool first = IsRequired(ordered[i], names);
                    bool second = IsRequired(ordered[j], names);
                    if (!first && second)
                    {
                        BrowserCookie temp = ordered[i];
                        ordered[i] = ordered[j];
                        ordered[j] = temp;
                    }
                }
            }
            StringBuilder builder = new StringBuilder();
            foreach (BrowserCookie cookie in ordered)
            {
                string value = cookie.Value.Replace("\r", "").Replace("\n", "");
                string pair = cookie.Name + "=" + value;
                if (builder.Length > 0)
                {
                    if (builder.Length + 2 + pair.Length > maxChars)
                    {
                        continue;
                    }
                    builder.Append("; ");
                }
                builder.Append(pair);
            }
            return builder.ToString();
        }

        private static bool IsRequired(BrowserCookie cookie, IList<string> names)
        {
            if (names == null)
            {
                return false;
            }
            foreach (string name in names)
            {
                if (string.Equals(cookie.Name, name, StringComparison.OrdinalIgnoreCase))
                {
                    return true;
                }
            }
            return false;
        }

        private static double UnixNow()
        {
            return (DateTime.UtcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc))
                .TotalSeconds;
        }

        /// <summary>浏览器窗口是不是已经关了（用户可能自己关掉它）。</summary>
        public bool Exited
        {
            get
            {
                try
                {
                    return _process == null || _process.HasExited;
                }
                catch (Exception)
                {
                    return true;
                }
            }
        }

        public void Dispose()
        {
            if (_cdp != null)
            {
                try
                {
                    _cdp.Dispose();
                }
                catch (Exception)
                {
                    // 连接已经断了。
                }
                _cdp = null;
            }
            Close();
            if (!KeepProfile)
            {
                RemoveProfile();
            }
        }

        private static void Kill(Process process)
        {
            if (process == null)
            {
                return;
            }
            try
            {
                if (process.HasExited)
                {
                    return;
                }
                // 先礼后兵：关窗口会让 Chrome 自己把子进程收干净。
                process.CloseMainWindow();
                if (!process.WaitForExit(3000))
                {
                    process.Kill();
                    process.WaitForExit(2000);
                }
            }
            catch (Exception)
            {
                // 已经退出 / 权限不足：临时目录能删多少算多少。
            }
        }

        private static void CleanupDirectory(string dir)
        {
            if (string.IsNullOrEmpty(dir))
            {
                return;
            }
            // 刚退出的浏览器还会短暂占用几个文件，重试几次即可。
            for (int attempt = 0; attempt < 5; attempt++)
            {
                try
                {
                    if (!Directory.Exists(dir))
                    {
                        return;
                    }
                    Directory.Delete(dir, true);
                    return;
                }
                catch (Exception)
                {
                    Thread.Sleep(300);
                }
            }
        }
    }

    /// <summary>
    /// CDP 的最小 WebSocket 客户端（只做「发一条命令、等它的 id」）。
    ///
    /// 为什么不用第三方库：登录器是用框架自带的 `csc.exe` 单文件编译的，多一个
    /// NuGet 依赖就多一份「用户机器上跑不起来」的可能。这里只实现握手、掩码
    /// 发送、长度解析与 ping/pong，几十行，够用且没有版本漂移。
    /// </summary>
    internal sealed class CdpClient : IDisposable
    {
        private static readonly JavaScriptSerializer Json = new JavaScriptSerializer();

        private TcpClient _tcp;
        private NetworkStream _stream;
        private readonly object _sync = new object();
        private int _nextId;

        public static CdpClient Connect(Uri ws)
        {
            TcpClient tcp = new TcpClient();
            tcp.NoDelay = true;
            tcp.ReceiveTimeout = 20000;
            tcp.SendTimeout = 20000;
            // Chrome 的 `/json/list` 在 Windows 上有时给 `ws://localhost:…`。
            // 直接连主机名可能先解析到 `::1`，而调试端口只绑在 IPv4 回环上；
            // 统一改连 127.0.0.1（握手里的 Host 仍保留原值）。
            string host = ws.Host;
            if (string.Equals(host, "localhost", StringComparison.OrdinalIgnoreCase))
            {
                host = "127.0.0.1";
            }
            tcp.Connect(host, ws.Port);
            CdpClient client = new CdpClient();
            client._tcp = tcp;
            client._stream = tcp.GetStream();
            try
            {
                client.Handshake(ws);
                return client;
            }
            catch (Exception)
            {
                client.Dispose();
                throw;
            }
        }

        private void Handshake(Uri ws)
        {
            string key = Convert.ToBase64String(Guid.NewGuid().ToByteArray());
            string request = "GET " + ws.PathAndQuery + " HTTP/1.1\r\n"
                + "Host: " + ws.Host + ":" + ws.Port.ToString(CultureInfo.InvariantCulture)
                + "\r\n"
                + "Upgrade: websocket\r\n"
                + "Connection: Upgrade\r\n"
                + "Sec-WebSocket-Key: " + key + "\r\n"
                + "Sec-WebSocket-Version: 13\r\n"
                + "\r\n";
            byte[] bytes = Encoding.ASCII.GetBytes(request);
            _stream.Write(bytes, 0, bytes.Length);
            _stream.Flush();
            StringBuilder head = new StringBuilder();
            while (true)
            {
                int b = ReadByte();
                head.Append((char)b);
                string text = head.ToString();
                if (text.Length > 8192)
                {
                    throw new IOException("浏览器握手响应过长");
                }
                if (text.EndsWith("\r\n\r\n", StringComparison.Ordinal))
                {
                    break;
                }
            }
            string response = head.ToString();
            if (response.IndexOf(" 101 ", StringComparison.Ordinal) < 0)
            {
                int end = response.IndexOf("\r\n", StringComparison.Ordinal);
                throw new IOException("浏览器拒绝了调试连接（"
                    + (end > 0 ? response.Substring(0, end) : response) + "）");
            }
        }

        /// <summary>发一条 CDP 命令，返回它的 `result`。错误抛 `InvalidOperationException`。</summary>
        public Dictionary<string, object> Call(string method, Dictionary<string, object> args)
        {
            lock (_sync)
            {
                int id = ++_nextId;
                Dictionary<string, object> message = new Dictionary<string, object>();
                message["id"] = id;
                message["method"] = method;
                if (args != null)
                {
                    message["params"] = args;
                }
                SendText(Json.Serialize(message));
                DateTime deadline = DateTime.UtcNow.AddSeconds(20);
                while (true)
                {
                    Dictionary<string, object> envelope = ReadEnvelope(deadline);
                    int gotId = ToInt(Value(envelope, "id"), -1);
                    if (gotId != id)
                    {
                        // 事件 / 别人的响应：跳过。
                        continue;
                    }
                    Dictionary<string, object> error =
                        Value(envelope, "error") as Dictionary<string, object>;
                    if (error != null)
                    {
                        throw new InvalidOperationException(Str(error, "message"));
                    }
                    Dictionary<string, object> result =
                        Value(envelope, "result") as Dictionary<string, object>;
                    return result ?? new Dictionary<string, object>();
                }
            }
        }

        private Dictionary<string, object> ReadEnvelope(DateTime deadline)
        {
            while (true)
            {
                if (DateTime.UtcNow > deadline)
                {
                    throw new IOException("浏览器调试接口没有响应（超时）");
                }
                byte[] message = ReadMessage();
                string text = Encoding.UTF8.GetString(message);
                try
                {
                    Dictionary<string, object> envelope =
                        Json.DeserializeObject(text) as Dictionary<string, object>;
                    if (envelope != null)
                    {
                        return envelope;
                    }
                }
                catch (Exception)
                {
                    // 不是 JSON：跳过（CDP 偶尔会发空消息）。
                }
            }
        }

        private void SendText(string text)
        {
            byte[] payload = Encoding.UTF8.GetBytes(text);
            byte[] mask = new byte[4];
            new Random(Guid.NewGuid().GetHashCode()).NextBytes(mask);
            byte[] header = BuildHeader(payload.Length, mask);
            _stream.Write(header, 0, header.Length);
            for (int i = 0; i < payload.Length; i++)
            {
                payload[i] = (byte)(payload[i] ^ mask[i % 4]);
            }
            _stream.Write(payload, 0, payload.Length);
            _stream.Flush();
        }

        private void SendControl(int opcode, byte[] payload)
        {
            byte[] mask = new byte[4];
            new Random(Guid.NewGuid().GetHashCode()).NextBytes(mask);
            List<byte> header = new List<byte>();
            header.Add((byte)(0x80 | opcode));
            if (payload.Length <= 125)
            {
                header.Add((byte)(0x80 | payload.Length));
            }
            else
            {
                header.Add((byte)(0x80 | 126));
                header.Add((byte)((payload.Length >> 8) & 0xFF));
                header.Add((byte)(payload.Length & 0xFF));
            }
            header.AddRange(mask);
            byte[] frame = header.ToArray();
            _stream.Write(frame, 0, frame.Length);
            byte[] masked = new byte[payload.Length];
            for (int i = 0; i < payload.Length; i++)
            {
                masked[i] = (byte)(payload[i] ^ mask[i % 4]);
            }
            _stream.Write(masked, 0, masked.Length);
            _stream.Flush();
        }

        private static byte[] BuildHeader(int length, byte[] mask)
        {
            List<byte> header = new List<byte>();
            header.Add(0x81); // FIN + text
            if (length <= 125)
            {
                header.Add((byte)(0x80 | length));
            }
            else if (length <= 0xFFFF)
            {
                header.Add((byte)(0x80 | 126));
                header.Add((byte)((length >> 8) & 0xFF));
                header.Add((byte)(length & 0xFF));
            }
            else
            {
                header.Add((byte)(0x80 | 127));
                for (int i = 7; i >= 0; i--)
                {
                    header.Add((byte)(((long)length >> (8 * i)) & 0xFF));
                }
            }
            header.AddRange(mask);
            return header.ToArray();
        }

        private byte[] ReadMessage()
        {
            MemoryStream buffer = new MemoryStream();
            bool started = false;
            while (true)
            {
                int b0 = ReadByte();
                int b1 = ReadByte();
                bool fin = (b0 & 0x80) != 0;
                int opcode = b0 & 0x0F;
                bool masked = (b1 & 0x80) != 0;
                long length = b1 & 0x7F;
                if (length == 126)
                {
                    length = (ReadByte() << 8) | ReadByte();
                }
                else if (length == 127)
                {
                    length = 0;
                    for (int i = 0; i < 8; i++)
                    {
                        // 逐字节移位：`ReadByte()` 是非负的 0..255，按 byte 拼不会
                        // 被符号扩展（CS0675）。
                        length = (length << 8) | (byte)ReadByte();
                    }
                }
                if (length < 0 || length > 32L * 1024 * 1024)
                {
                    throw new IOException("浏览器发来的帧过大");
                }
                byte[] mask = masked ? ReadBytes(4) : null;
                byte[] payload = ReadBytes((int)length);
                if (mask != null)
                {
                    for (int i = 0; i < payload.Length; i++)
                    {
                        payload[i] = (byte)(payload[i] ^ mask[i % 4]);
                    }
                }
                if (opcode == 0x8)
                {
                    throw new IOException("浏览器关闭了调试连接");
                }
                if (opcode == 0x9)
                {
                    SendControl(0xA, payload);
                    continue;
                }
                if (opcode == 0xA)
                {
                    continue;
                }
                if (opcode == 0x1 || opcode == 0x2 || opcode == 0x0)
                {
                    if (!started && (opcode == 0x1 || opcode == 0x2))
                    {
                        started = true;
                    }
                    buffer.Write(payload, 0, payload.Length);
                }
                if (fin && started)
                {
                    return buffer.ToArray();
                }
            }
        }

        private int ReadByte()
        {
            return ReadBytes(1)[0];
        }

        private byte[] ReadBytes(int count)
        {
            byte[] data = new byte[count];
            int offset = 0;
            while (offset < count)
            {
                int read = _stream.Read(data, offset, count - offset);
                if (read <= 0)
                {
                    throw new IOException("浏览器调试连接已断开");
                }
                offset += read;
            }
            return data;
        }

        public void Dispose()
        {
            try
            {
                if (_stream != null)
                {
                    _stream.Close();
                }
            }
            catch (Exception)
            {
                // 忽略。
            }
            try
            {
                if (_tcp != null)
                {
                    _tcp.Close();
                }
            }
            catch (Exception)
            {
                // 忽略。
            }
            _stream = null;
            _tcp = null;
        }

        // ── JSON 小工具 ────────────────────────────────────────
        public static object Value(Dictionary<string, object> obj, string key)
        {
            object value;
            if (obj != null && obj.TryGetValue(key, out value))
            {
                return value;
            }
            return null;
        }

        public static string Str(Dictionary<string, object> obj, string key)
        {
            object value = Value(obj, key);
            return value == null ? "" : Convert.ToString(value);
        }

        public static double Num(Dictionary<string, object> obj, string key, double fallback)
        {
            object value = Value(obj, key);
            if (value == null)
            {
                return fallback;
            }
            try
            {
                return Convert.ToDouble(value, CultureInfo.InvariantCulture);
            }
            catch (Exception)
            {
                return fallback;
            }
        }

        private static int ToInt(object value, int fallback)
        {
            if (value == null)
            {
                return fallback;
            }
            try
            {
                return Convert.ToInt32(value, CultureInfo.InvariantCulture);
            }
            catch (Exception)
            {
                return fallback;
            }
        }
    }
}