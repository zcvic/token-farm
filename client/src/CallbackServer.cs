using System;
using System.Collections.Generic;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;

namespace TokenFarmLogin
{
    /// <summary>一次回调：完整 URL（带 query）与表单体（POST 时才有）。</summary>
    internal sealed class CallbackHit
    {
        public string Url = "";
        public string Body = "";
    }

    /// <summary>
    /// 在**用户本机**占住平台注册过的回调端口。
    ///
    /// 为什么不用 HttpListener：它需要 URL ACL（非管理员会直接抛
    /// `HttpListenerException: 拒绝访问`），而登录器不能让用户为了登录去提权。
    /// TcpListener 没有这层限制，代价是要自己读一个极简的 HTTP 请求。
    ///
    /// **同时监听 IPv4 与 IPv6**：AutoClaw 的回调地址是 `http://localhost:...`，
    /// 而 Windows 上 `localhost` 常常先解析到 `::1`。只绑 `127.0.0.1` 会让浏览器
    /// 的连接直接被拒，表现为「授权完了但登录器毫无反应」——最难查的那种。
    ///
    /// 端口可以给 0：此时由内核分配，`Port` 返回真正拿到的那个。manifest 里
    /// `callback.mode == "client_chooses"` 的平台（DevEco）走这条——客户端先占好
    /// 端口，再把端口号交给服务端写进授权页，回调直接落到用户电脑上，不必经
    /// 面板中继改写上游页面。
    ///
    /// 只收一个回调就停：多余请求（favicon、别的程序乱连）按 404 回掉，不算命中。
    /// 路径也按 manifest 校验：不校验的话，任何连到这个端口的请求都会被当成
    /// 「登录成功」，把真正的回调挡在门外（`_hit` 是一次性的）。
    /// </summary>
    internal sealed class CallbackServer : IDisposable
    {
        private readonly List<TcpListener> _listeners = new List<TcpListener>();
        private readonly List<Thread> _threads = new List<Thread>();
        private readonly string _path;
        private readonly string _pathPrefix;
        private int _port;
        private volatile bool _stopped;
        private int _hit;

        public event Action<CallbackHit> Hit;

        /// <summary>
        /// 可选同步应答器：返回 http/https 地址时服务器回 302 并**继续监听**
        /// （CodeArts 的第一次回调只带 secret + redirect，浏览器还要继续跳到
        /// 登录页）；返回空串则按普通回调回 200 并停止监听。
        /// 与 <see cref="Hit"/> 互斥：设了它就由它接管一次回调。
        /// </summary>
        public Func<CallbackHit, string> Responder;

        public CallbackServer(int port, string path, string pathPrefix)
        {
            _port = port;
            _path = (path ?? "").Trim();
            _pathPrefix = (pathPrefix ?? "").Trim();
        }

        public int Port
        {
            get { return _port; }
        }

        public void Start()
        {
            // 只绑**回环**，且 v4 / v6 各绑一个：
            //   · 绑 `IPAddress.Any` 会把回调端口暴露到局域网——那是别人可以
            //     往里灌伪造回调的口子，绝不能图省事；
            //   · `DualMode` 绑 `::1` 又收不到 `127.0.0.1` 的连接（v4 映射地址
            //     是 `::ffff:127.0.0.1`，不匹配 `::1`），所以老老实实两个 socket。
            // 谁先失败都不影响另一个：只要有一个起来，登录就能完成。
            TryListen(IPAddress.Loopback);
            // 端口 0 时 v4 先拿到真实端口，v6 必须绑同一个（否则两个 socket
            // 各拿一个随机端口，浏览器访问哪个都可能落空）。
            if (_port == 0)
            {
                LearnPort();
            }
            TryListen(IPAddress.IPv6Loopback);
            if (_port == 0)
            {
                LearnPort();
            }
            if (_listeners.Count == 0)
            {
                // 两个都起不来（端口被占 / 权限）：把异常抛给调用方，
                // 由界面提示「端口占用」并建议改用「粘贴回调」。
                TcpListener probe = new TcpListener(IPAddress.Loopback, _port);
                probe.Start();
                _listeners.Add(probe);
                LearnPort();
            }
            foreach (TcpListener listener in _listeners)
            {
                TcpListener target = listener;
                Thread thread = new Thread(new ThreadStart(delegate { Loop(target); }));
                thread.IsBackground = true;
                thread.Name = "callback-" + _port;
                thread.Start();
                _threads.Add(thread);
            }
        }

        private void LearnPort()
        {
            if (_port != 0 || _listeners.Count == 0)
            {
                return;
            }
            IPEndPoint end = _listeners[0].LocalEndpoint as IPEndPoint;
            if (end != null && end.Port > 0)
            {
                _port = end.Port;
            }
        }

        private void TryListen(IPAddress address)
        {
            try
            {
                TcpListener listener = new TcpListener(address, _port);
                listener.Start();
                _listeners.Add(listener);
            }
            catch (Exception)
            {
                // 这一族地址不可用：交给另一个。
            }
        }

        public void Stop()
        {
            _stopped = true;
            foreach (TcpListener listener in _listeners)
            {
                try
                {
                    listener.Stop();
                }
                catch (Exception)
                {
                    // 已经停了。
                }
            }
        }

        public void Dispose()
        {
            Stop();
        }

        private void Loop(TcpListener listener)
        {
            while (!_stopped)
            {
                TcpClient client;
                try
                {
                    client = listener.AcceptTcpClient();
                }
                catch (Exception)
                {
                    break;
                }
                ThreadPool.QueueUserWorkItem(HandleClient, client);
            }
        }

        private void HandleClient(object state)
        {
            TcpClient client = (TcpClient)state;
            try
            {
                using (client)
                {
                    client.ReceiveTimeout = 5000;
                    NetworkStream stream = client.GetStream();
                    string head = ReadHead(stream);
                    if (head.Length == 0)
                    {
                        return;
                    }
                    string[] lines = head.Split(new string[] { "\r\n" },
                                                StringSplitOptions.None);
                    string requestLine = lines[0];
                    int contentLength = 0;
                    for (int i = 1; i < lines.Length; i++)
                    {
                        int colon = lines[i].IndexOf(':');
                        if (colon <= 0)
                        {
                            continue;
                        }
                        if (string.Equals(lines[i].Substring(0, colon).Trim(),
                                          "Content-Length",
                                          StringComparison.OrdinalIgnoreCase))
                        {
                            int.TryParse(lines[i].Substring(colon + 1).Trim(),
                                         out contentLength);
                        }
                    }
                    string body = "";
                    if (contentLength > 0 && contentLength <= 65536)
                    {
                        body = ReadBody(stream, contentLength);
                    }
                    string target = "";
                    string method = "";
                    string[] parts = requestLine.Split(' ');
                    if (parts.Length >= 2)
                    {
                        method = parts[0];
                        target = parts[1];
                    }
                    // 路径不在本次登录的回调形状里就当杂音：浏览器会自动请求
                    // favicon，端口扫描器也会乱连，而 `_hit` 只有一次机会——
                    // 让杂音吃掉它，真正的回调就进不来了。
                    bool ignored = !MethodMatches(method) || !PathMatches(target, method, body);
                    if (ignored)
                    {
                        WriteResponse(stream, 404);
                        return;
                    }
                    if (Interlocked.Exchange(ref _hit, 1) == 0)
                    {
                        CallbackHit hit = new CallbackHit();
                        // 平台要求回调主机就是 localhost / 127.0.0.1，这里原样
                        // 保留它们的端口与路径；服务端只做解析，不重新拼地址。
                        hit.Url = "http://127.0.0.1:" + _port + target;
                        hit.Body = body;
                        string redirect = "";
                        Func<CallbackHit, string> responder = Responder;
                        if (responder != null)
                        {
                            try
                            {
                                redirect = responder(hit) ?? "";
                            }
                            catch (Exception)
                            {
                                redirect = "";
                            }
                        }
                        else
                        {
                            Action<CallbackHit> handler = Hit;
                            if (handler != null)
                            {
                                try
                                {
                                    handler(hit);
                                }
                                catch (Exception)
                                {
                                    // 事件处理器失败不应该卡住浏览器。
                                }
                            }
                        }
                        if (IsSafeRedirect(redirect))
                        {
                            // 中间跳转：回 302 后继续监听等最终带 code 的回调。
                            WriteRedirect(stream, redirect);
                            Interlocked.Exchange(ref _hit, 0);
                            return;
                        }
                        WriteResponse(stream, 200);
                    }
                    else
                    {
                        WriteResponse(stream, 200);
                    }
                    // 收到一个回调就收摊：浏览器可能还会发 favicon，多停一会儿
                    // 没意义，反而可能把下一个登录会话的端口占住。
                    Stop();
                }
            }
            catch (Exception)
            {
                // 单个连接出错不该影响整个登录流程：用户重新点一次即可。
            }
        }

        /// <summary>回调只可能是浏览器的 GET 跳转或表单 POST，其它方法一律当杂音。</summary>
        private static bool MethodMatches(string method)
        {
            return string.Equals(method, "GET", StringComparison.OrdinalIgnoreCase)
                || string.Equals(method, "POST", StringComparison.OrdinalIgnoreCase);
        }

        /// <summary>
        /// 请求路径是否匹配本次登录的回调形状。
        ///
        /// manifest 给了 `path`（精确，如 `/authorize`）或 `path_prefix`
        /// （前缀，如 AutoClaw 的 `/auth/callback-`）。两个都没给时**放行
        /// 一切**——那是老服务端的 manifest，宁可多收一个杂音也不要漏掉回调。
        /// </summary>
        private bool PathMatches(string target, string method, string body)
        {
            if (target.Length == 0)
            {
                return false;
            }
            if (target.StartsWith("/favicon", StringComparison.OrdinalIgnoreCase))
            {
                return false;
            }
            if (_path.Length == 0 && _pathPrefix.Length == 0)
            {
                return true;
            }
            string path = target;
            int cut = path.IndexOfAny(new char[] { '?', '#' });
            if (cut >= 0)
            {
                path = path.Substring(0, cut);
            }
            if (_pathPrefix.Length > 0
                && path.StartsWith(_pathPrefix, StringComparison.OrdinalIgnoreCase))
            {
                return true;
            }
            if (_path.Length > 0
                && string.Equals(path, _path, StringComparison.OrdinalIgnoreCase))
            {
                return true;
            }
            // DevEco 的 appid 1009 在部分版本上把表单 POST 到 `/`（授权页里
            // 写死的地址随上游版本变过）。路径对不上但**带表单体的 POST** 时
            // 仍然收下：服务端会按参数名解析，`code` 不匹配就会被它拒掉。
            //
            // 必须同时要求 POST 与非空表单体：只认路径 `/` 的话，端口扫描器
            // 或浏览器随便一个 GET `/` 就会把一次性回调吃掉（真正带 code 的
            // 那次反而被 404），这正是 `_hit` 只有一次机会时最坏的情况。
            return _path.Length > 0
                && path == "/"
                && string.Equals(method, "POST", StringComparison.OrdinalIgnoreCase)
                && body.Length > 0;
        }

        private static string ReadHead(NetworkStream stream)
        {
            List<byte> buffer = new List<byte>(256);
            while (buffer.Count < 8192)
            {
                int value = stream.ReadByte();
                if (value < 0)
                {
                    break;
                }
                buffer.Add((byte)value);
                int count = buffer.Count;
                if (count >= 4
                    && buffer[count - 4] == 13 && buffer[count - 3] == 10
                    && buffer[count - 2] == 13 && buffer[count - 1] == 10)
                {
                    break;
                }
            }
            return Encoding.ASCII.GetString(buffer.ToArray());
        }

        private static string ReadBody(NetworkStream stream, int length)
        {
            byte[] buffer = new byte[length];
            int read = 0;
            while (read < length)
            {
                int n = stream.Read(buffer, read, length - read);
                if (n <= 0)
                {
                    break;
                }
                read += n;
            }
            return Encoding.UTF8.GetString(buffer, 0, read);
        }

        private static bool IsSafeRedirect(string url)
        {
            if (string.IsNullOrEmpty(url) || url.Length > 4096)
            {
                return false;
            }
            if (url.IndexOf('\r') >= 0 || url.IndexOf('\n') >= 0)
            {
                return false;
            }
            Uri parsed;
            if (!Uri.TryCreate(url, UriKind.Absolute, out parsed))
            {
                return false;
            }
            return parsed.Scheme == Uri.UriSchemeHttp
                || parsed.Scheme == Uri.UriSchemeHttps;
        }

        private static void WriteRedirect(NetworkStream stream, string location)
        {
            string head = "HTTP/1.1 302 Found"
                + "\r\nLocation: " + location
                + "\r\nContent-Length: 0"
                + "\r\nCache-Control: no-store"
                + "\r\nConnection: close\r\n\r\n";
            byte[] headBytes = Encoding.ASCII.GetBytes(head);
            stream.Write(headBytes, 0, headBytes.Length);
            stream.Flush();
        }

        private static void WriteResponse(NetworkStream stream, int status)
        {
            string body = status == 200
                ? "<!doctype html><meta charset=\"utf-8\">"
                  + "<title>登录完成</title>"
                  + "<div style=\"font-family:system-ui;margin:15vh auto;max-width:520px;"
                  + "line-height:1.7\"><h2>已收到登录回调</h2>"
                  + "<p>回到 <b>token-farm 登录器</b> 查看结果，本页可以关闭。</p></div>"
                : "";
            byte[] payload = Encoding.UTF8.GetBytes(body);
            string head = "HTTP/1.1 " + (status == 200 ? "200 OK" : "404 Not Found")
                + "\r\nContent-Type: text/html; charset=utf-8"
                + "\r\nContent-Length: " + payload.Length
                + "\r\nConnection: close\r\n\r\n";
            byte[] headBytes = Encoding.ASCII.GetBytes(head);
            stream.Write(headBytes, 0, headBytes.Length);
            stream.Write(payload, 0, payload.Length);
            stream.Flush();
        }
    }
}