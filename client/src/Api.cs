using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Text;
using System.Web.Script.Serialization;

namespace TokenFarmLogin
{
    /// <summary>接口调用失败：`Message` 是面板返回的 `detail`（可直接给用户看）。</summary>
    internal sealed class ApiException : Exception
    {
        public readonly int Status;

        public ApiException(string message, int status) : base(message)
        {
            Status = status;
        }
    }

    /// <summary>
    /// 管理面 `/api/login-client/*` 的薄封装。
    ///
    /// 刻意不在这里判断「平台支持什么」：能力来自 `GET /manifest`，客户端只照着
    /// 下发的结果调用。任何平台协议知识出现在这个文件里，都是要撤回的改动。
    /// </summary>
    internal sealed class ApiClient
    {
        private static readonly JavaScriptSerializer Json = new JavaScriptSerializer();

        public string BaseUrl;
        public string Token;

        public ApiClient(string baseUrl, string token)
        {
            BaseUrl = Normalize(baseUrl);
            Token = token ?? "";
        }

        public static string Normalize(string url)
        {
            string s = (url ?? "").Trim();
            if (s.Length == 0)
            {
                return "";
            }
            if (!s.StartsWith("http://", StringComparison.OrdinalIgnoreCase)
                && !s.StartsWith("https://", StringComparison.OrdinalIgnoreCase))
            {
                s = "http://" + s;
            }
            return s.TrimEnd('/');
        }

        // ── 配对 ──────────────────────────────────────────────
        public Dictionary<string, object> PairWithCode(string name, string code)
        {
            Dictionary<string, object> body = new Dictionary<string, object>();
            body["name"] = name;
            body["code"] = code;
            return Post("/api/login-client/pair", body);
        }

        public Dictionary<string, object> PairWithPassword(string name, string username,
                                                           string password)
        {
            Dictionary<string, object> body = new Dictionary<string, object>();
            body["name"] = name;
            body["username"] = username;
            body["password"] = password;
            return Post("/api/login-client/pair", body);
        }

        // ── manifest ──────────────────────────────────────────
        public Dictionary<string, object> Manifest()
        {
            return Get("/api/login-client/manifest");
        }

        // ── 登录 ──────────────────────────────────────────────
        public Dictionary<string, object> StartLogin(string platform, string realm, string mode)
        {
            return StartLogin(platform, realm, mode, 0);
        }

        /// <summary>发起登录；`callbackPort &gt; 0` 表示「端口由客户端决定」。</summary>
        public Dictionary<string, object> StartLogin(string platform, string realm, string mode,
                                                     int callbackPort)
        {
            Dictionary<string, object> body = new Dictionary<string, object>();
            body["platform"] = platform;
            body["realm"] = realm;
            body["mode"] = mode;
            if (callbackPort > 0)
            {
                // 只有 manifest 里 `callback.mode == "client_chooses"` 的平台才传：
                // 老服务端不认识这个字段会直接忽略，认识它的会跳过绑端口/中继。
                body["callback_port"] = callbackPort;
            }
            return Post("/api/login-client/login/start", body);
        }

        public Dictionary<string, object> Poll(string platform, string loginId)
        {
            return Get("/api/login-client/login/poll?platform="
                       + Uri.EscapeDataString(platform)
                       + "&login_id=" + Uri.EscapeDataString(loginId));
        }

        public Dictionary<string, object> SubmitCallback(string platform, string loginId,
                                                         string url, string formBody)
        {
            Dictionary<string, object> body = new Dictionary<string, object>();
            body["platform"] = platform;
            body["url"] = url ?? "";
            body["body"] = formBody ?? "";
            return Post("/api/login-client/login/" + Uri.EscapeDataString(loginId)
                        + "/callback", body);
        }

        public Dictionary<string, object> SendCode(string platform, string loginId, string phone)
        {
            Dictionary<string, object> body = new Dictionary<string, object>();
            body["platform"] = platform;
            body["phone"] = phone;
            return Post("/api/login-client/login/" + Uri.EscapeDataString(loginId)
                        + "/send-code", body);
        }

        public Dictionary<string, object> SubmitCode(string platform, string loginId, string code)
        {
            Dictionary<string, object> body = new Dictionary<string, object>();
            body["platform"] = platform;
            body["code"] = code;
            return Post("/api/login-client/login/" + Uri.EscapeDataString(loginId)
                        + "/code", body);
        }

        public void Cancel(string platform, string loginId)
        {
            Send("DELETE", "/api/login-client/login/" + Uri.EscapeDataString(loginId)
                 + "?platform=" + Uri.EscapeDataString(platform), null);
        }

        // ── 双平台串行登录（一次验证码登录两个平台）──────────
        public Dictionary<string, object> DualLoginStart(string endpoint, string platform,
                                                         string realm, string mode)
        {
            string basePath = DualBase(endpoint);
            Dictionary<string, object> body = new Dictionary<string, object>();
            body["platform"] = platform;
            body["realm"] = realm;
            body["mode"] = mode;
            return Post(basePath + "/start", body);
        }

        public Dictionary<string, object> DualLoginPoll(string endpoint, string dualId)
        {
            return Get(DualBase(endpoint) + "/poll?dual_id="
                       + Uri.EscapeDataString(dualId));
        }

        public Dictionary<string, object> DualLoginCallback(string endpoint, string dualId,
                                                            string platform, string loginId,
                                                            string url, string formBody)
        {
            Dictionary<string, object> body = new Dictionary<string, object>();
            body["platform"] = platform;
            body["login_id"] = loginId;
            body["url"] = url ?? "";
            body["body"] = formBody ?? "";
            return Post(DualBase(endpoint) + "/"
                        + Uri.EscapeDataString(dualId) + "/callback", body);
        }

        public void DualLoginCancel(string endpoint, string dualId)
        {
            Send("DELETE", DualBase(endpoint) + "/"
                 + Uri.EscapeDataString(dualId), null);
        }

        private static string DualBase(string endpoint)
        {
            string path = (endpoint ?? "").Trim();
            if (path.Length == 0)
            {
                path = "/api/login-client/dual-login";
            }
            if (!path.StartsWith("/", StringComparison.Ordinal))
            {
                path = "/" + path;
            }
            return path.TrimEnd('/');
        }

        // ── 导入 ──────────────────────────────────────────────
        public Dictionary<string, object> Import(string platform, Dictionary<string, object> account)
        {
            Dictionary<string, object> body = new Dictionary<string, object>();
            body["platform"] = platform;
            body["account"] = account;
            return Post("/api/login-client/accounts/import", body);
        }

        /// <summary>把从本机读到的凭据文件（base64）交上去导入。</summary>
        public Dictionary<string, object> ImportLocal(string platform, IList<object> files)
        {
            return ImportLocal(platform, files, "/api/login-client/accounts/import-local");
        }

        /// <summary>
        /// 同上，但导入路径来自 manifest 的 `local_import.endpoint`：客户端不写死
        /// 服务端路由，服务端以后换路径（或挂子路径）时旧客户端也能跟上。
        /// </summary>
        public Dictionary<string, object> ImportLocal(string platform, IList<object> files,
                                                      string endpoint)
        {
            string path = (endpoint ?? "").Trim();
            if (path.Length == 0)
            {
                path = "/api/login-client/accounts/import-local";
            }
            if (!path.StartsWith("/", StringComparison.Ordinal))
            {
                path = "/" + path;
            }
            Dictionary<string, object> body = new Dictionary<string, object>();
            body["platform"] = platform;
            body["files"] = files;
            return Post(path, body);
        }

        // ── 传输 ──────────────────────────────────────────────
        private Dictionary<string, object> Get(string path)
        {
            return Send("GET", path, null);
        }

        private Dictionary<string, object> Post(string path, Dictionary<string, object> body)
        {
            return Send("POST", path, body);
        }

        private Dictionary<string, object> Send(string method, string path,
                                                Dictionary<string, object> body)
        {
            if (BaseUrl.Length == 0)
            {
                throw new ApiException("还没有填面板地址", 0);
            }
            HttpWebRequest request = (HttpWebRequest)WebRequest.Create(BaseUrl + path);
            request.Method = method;
            request.Timeout = 20000;
            request.ReadWriteTimeout = 20000;
            request.Accept = "application/json";
            string version = Program.ClientVersion;
            request.UserAgent = "TokenFarmLogin/"
                + (version.Length > 0 && version != "0.0.0" ? version : "1.0");
            if (Token.Length > 0)
            {
                request.Headers["Authorization"] = "Bearer " + Token;
            }
            if (body != null)
            {
                byte[] data = Encoding.UTF8.GetBytes(Json.Serialize(body));
                request.ContentType = "application/json; charset=utf-8";
                request.ContentLength = data.Length;
                using (Stream stream = request.GetRequestStream())
                {
                    stream.Write(data, 0, data.Length);
                }
            }
            try
            {
                using (HttpWebResponse response = (HttpWebResponse)request.GetResponse())
                using (Stream stream = response.GetResponseStream())
                {
                    return ParseObject(ReadAll(stream));
                }
            }
            catch (WebException ex)
            {
                HttpWebResponse response = ex.Response as HttpWebResponse;
                if (response != null)
                {
                    string text = "";
                    try
                    {
                        using (Stream stream = response.GetResponseStream())
                        {
                            text = ReadAll(stream);
                        }
                    }
                    catch (Exception)
                    {
                        // 读错误体失败时退回状态码，不吞掉原始错误。
                    }
                    throw new ApiException(DetailOf(text, (int)response.StatusCode),
                        (int)response.StatusCode);
                }
                throw new ApiException("连不上面板 " + BaseUrl + "：" + ex.Message, 0);
            }
        }

        private static string ReadAll(Stream stream)
        {
            if (stream == null)
            {
                return "";
            }
            using (StreamReader reader = new StreamReader(stream, Encoding.UTF8))
            {
                return reader.ReadToEnd();
            }
        }

        private static Dictionary<string, object> ParseObject(string text)
        {
            if (string.IsNullOrEmpty(text))
            {
                return new Dictionary<string, object>();
            }
            object parsed = Json.DeserializeObject(text);
            Dictionary<string, object> obj = parsed as Dictionary<string, object>;
            return obj ?? new Dictionary<string, object>();
        }

        private static string DetailOf(string text, int status)
        {
            try
            {
                Dictionary<string, object> obj = ParseObject(text);
                string detail = Str(obj, "detail");
                if (detail.Length > 0)
                {
                    return detail;
                }
            }
            catch (Exception)
            {
                // 非 JSON 的错误体（反代 502 之类）直接给状态码。
            }
            return "面板返回 HTTP " + status;
        }

        // ── JSON 取值小工具（JavaScriptSerializer 的形状）────────
        public static string Str(Dictionary<string, object> obj, string key)
        {
            object value;
            if (obj != null && obj.TryGetValue(key, out value) && value != null)
            {
                return Convert.ToString(value);
            }
            return "";
        }

        public static int Int(Dictionary<string, object> obj, string key, int fallback)
        {
            object value;
            if (obj != null && obj.TryGetValue(key, out value) && value != null)
            {
                try
                {
                    return Convert.ToInt32(value);
                }
                catch (Exception)
                {
                    return fallback;
                }
            }
            return fallback;
        }

        public static bool Bool(Dictionary<string, object> obj, string key)
        {
            object value;
            return obj != null && obj.TryGetValue(key, out value) && value is bool && (bool)value;
        }

        public static Dictionary<string, object> Dict(Dictionary<string, object> obj, string key)
        {
            object value;
            if (obj != null && obj.TryGetValue(key, out value))
            {
                Dictionary<string, object> dict = value as Dictionary<string, object>;
                if (dict != null)
                {
                    return dict;
                }
            }
            return new Dictionary<string, object>();
        }

        public static IList<object> Arr(Dictionary<string, object> obj, string key)
        {
            object value;
            if (obj != null && obj.TryGetValue(key, out value))
            {
                IList<object> list = value as IList<object>;
                if (list != null)
                {
                    return list;
                }
            }
            return new object[0];
        }
    }
}