using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

namespace TokenFarmLogin
{
    /// <summary>manifest 里一个平台在客户端侧的投影。</summary>
    internal sealed class PlatformInfo
    {
        public string Name = "";
        public string Label = "";
        public string DefaultFlow = "unsupported";
        public readonly Dictionary<string, string> Flows =
            new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        public readonly List<KeyValuePair<string, string>> Realms =
            new List<KeyValuePair<string, string>>();
        public readonly List<int> CallbackPorts = new List<int>();
        public bool CookieImport;
        public bool KeyImport;
        // 适配器认识的字段名（`key` / `cookie` / `jwt_token` …）：只用来给粘贴框
        // 写提示。**不在这里判断哪个平台该填什么**——那是 manifest 的事。
        public readonly List<string> ImportFields = new List<string>();

        public string FlowFor(string realm)
        {
            string flow;
            if (realm.Length > 0 && Flows.TryGetValue(realm, out flow))
            {
                return flow;
            }
            return DefaultFlow;
        }
    }

    internal sealed class MainForm : Form
    {
        private const string AppTitle = "token-farm 登录器";
        private const string StateDirName = "token-farm-login";

        private readonly JavaScriptSerializer _json = new JavaScriptSerializer();

        private TextBox _serverBox;
        private TextBox _nameBox;
        private TextBox _codeBox;
        private TextBox _userBox;
        private TextBox _passBox;
        private Label _connLabel;
        private ListView _list;
        private ComboBox _realmBox;
        private Button _startButton;
        private Button _pasteButton;
        private Button _importButton;
        private Label _statusLabel;
        private TextBox _logBox;
        private Label _modeLabel;

        private ApiClient _api;
        private string _token = "";
        private string _serverUrl = "";
        private readonly List<PlatformInfo> _platforms = new List<PlatformInfo>();

        private string _loginPlatform = "";
        private string _loginId = "";
        private string _loginFlow = "";
        private readonly List<CallbackServer> _listeners = new List<CallbackServer>();
        private System.Windows.Forms.Timer _pollTimer;
        private int _pollTicks;
        private bool _polling;
        private bool _updatingRealm;
        private bool _bindPrompted;
        private string _shownQr = "";
        private string _shownUserCode = "";

        public MainForm()
        {
            Text = AppTitle;
            // 用 ClientSize 而不是 Width/Height：控件的坐标都落在**客户区**里，
            // 而 Width/Height 含标题栏与边框（实测 640 的外框只有 601 的客户区，
            // 底部那行状态栏就被切掉了）。640 x 660 是「日志组 426..622 +
            // 状态栏 630..650」这一套坐标算出来的下限，再留 10 px 余量。
            ClientSize = new Size(744, 660);
            // 宽度不给缩：连接组里那三行是绝对坐标（没挂左右锚点），一缩就把
            // 「用密码配对」压在右边框外。高度可以缩 —— 日志组与状态栏都挂了
            // 底边锚点，会跟着一起收。
            MinimumSize = new Size(760, 620);
            StartPosition = FormStartPosition.CenterScreen;
            Font = new Font("Microsoft YaHei UI", 9F);

            BuildUi();
            LoadState();
        }

        // ── 界面 ──────────────────────────────────────────────
        private void BuildUi()
        {
            GroupBox conn = new GroupBox();
            conn.Text = "连接面板";
            conn.SetBounds(12, 10, 720, 120);
            conn.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
            Controls.Add(conn);

            AddLabel(conn, "面板地址", 14, 26);
            _serverBox = AddBox(conn, 84, 22, 300);
            _serverBox.Text = "http://127.0.0.1:7864";

            AddLabel(conn, "本机名称", 396, 26);
            _nameBox = AddBox(conn, 462, 22, 170);
            _nameBox.Text = Environment.MachineName;

            AddLabel(conn, "配对码", 14, 60);
            _codeBox = AddBox(conn, 84, 56, 140);
            AddButton(conn, "配对", 232, 55, 70, PairWithCode);

            AddLabel(conn, "用户名", 316, 60);
            _userBox = AddBox(conn, 366, 56, 120);
            AddLabel(conn, "密码", 494, 60);
            _passBox = AddBox(conn, 532, 56, 100);
            _passBox.UseSystemPasswordChar = true;
            AddButton(conn, "用密码配对", 638, 55, 70, PairWithPassword);

            _connLabel = new Label();
            _connLabel.SetBounds(14, 92, 690, 20);
            _connLabel.Text = "未连接";
            _connLabel.ForeColor = Color.DimGray;
            conn.Controls.Add(_connLabel);

            GroupBox platform = new GroupBox();
            platform.Text = "平台";
            platform.SetBounds(12, 138, 720, 280);
            platform.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
            Controls.Add(platform);

            _list = new ListView();
            _list.View = View.Details;
            _list.FullRowSelect = true;
            _list.MultiSelect = false;
            _list.SetBounds(12, 22, 696, 168);
            _list.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
            _list.Columns.Add("平台", 200);
            _list.Columns.Add("登录方式", 220);
            _list.Columns.Add("区域", 120);
            _list.Columns.Add("导入", 120);
            _list.SelectedIndexChanged += delegate { SelectPlatform(); };
            platform.Controls.Add(_list);

            AddLabel(platform, "区域", 12, 204);
            _realmBox = new ComboBox();
            _realmBox.DropDownStyle = ComboBoxStyle.DropDownList;
            _realmBox.SetBounds(50, 200, 150, 24);
            _realmBox.SelectedIndexChanged += delegate { UpdateModeHint(); };
            platform.Controls.Add(_realmBox);

            _modeLabel = new Label();
            // 模式提示独占第一行的剩余宽度：这一行不再放按钮，写长了也不会压到
            // 按钮上（WinForms 的 Label 不会自动让位）。
            _modeLabel.SetBounds(214, 204, 480, 20);
            _modeLabel.ForeColor = Color.DimGray;
            platform.Controls.Add(_modeLabel);

            // 按钮排第二行：既要放「粘贴回调」，又要放「导入凭据」——有些平台
            // 两条路都走得通（既能网页登录，也能手工导入 Cookie / Key）。
            _pasteButton = AddButton(platform, "粘贴回调", 12, 232, 100, PasteCallback);
            _pasteButton.Visible = false;
            _importButton = AddButton(platform, "导入凭据", 120, 232, 100, ImportCredential);
            _importButton.Visible = false;
            AddButton(platform, "刷新", 228, 232, 56, RefreshManifest);
            _startButton = AddButton(platform, "开始登录", 292, 232, 140, StartLogin);
            _startButton.Enabled = false;

            GroupBox logGroup = new GroupBox();
            logGroup.Text = "日志";
            logGroup.SetBounds(12, 426, 720, 196);
            logGroup.Anchor = AnchorStyles.Top | AnchorStyles.Bottom
                | AnchorStyles.Left | AnchorStyles.Right;
            Controls.Add(logGroup);

            _logBox = new TextBox();
            _logBox.Multiline = true;
            _logBox.ReadOnly = true;
            _logBox.ScrollBars = ScrollBars.Vertical;
            _logBox.SetBounds(12, 22, 696, 140);
            _logBox.Anchor = AnchorStyles.Top | AnchorStyles.Bottom
                | AnchorStyles.Left | AnchorStyles.Right;
            _logBox.BackColor = Color.White;
            logGroup.Controls.Add(_logBox);

            _statusLabel = new Label();
            _statusLabel.SetBounds(14, 630, 716, 20);
            _statusLabel.Anchor = AnchorStyles.Bottom | AnchorStyles.Left | AnchorStyles.Right;
            _statusLabel.Text = "就绪";
            Controls.Add(_statusLabel);

            _pollTimer = new System.Windows.Forms.Timer();
            _pollTimer.Interval = 2000;
            _pollTimer.Tick += delegate { Poll(); };
        }

        private static void AddLabel(Control parent, string text, int x, int y)
        {
            Label label = new Label();
            label.Text = text;
            label.SetBounds(x, y, 70, 20);
            parent.Controls.Add(label);
        }

        private static TextBox AddBox(Control parent, int x, int y, int width)
        {
            TextBox box = new TextBox();
            box.SetBounds(x, y, width, 24);
            parent.Controls.Add(box);
            return box;
        }

        private Button AddButton(Control parent, string text, int x, int y, int width,
                                 EventHandler handler)
        {
            Button button = new Button();
            button.Text = text;
            button.SetBounds(x, y, width, 28);
            if (handler != null)
            {
                button.Click += handler;
            }
            parent.Controls.Add(button);
            return button;
        }

        // ── 状态与日志 ────────────────────────────────────────
        private void Log(string message)
        {
            Ui(delegate
            {
                _logBox.AppendText(DateTime.Now.ToString("HH:mm:ss") + "  " + message
                                   + Environment.NewLine);
            });
        }

        private void SetStatus(string message)
        {
            Ui(delegate { _statusLabel.Text = message; });
        }

        private void Ui(Action action)
        {
            if (IsDisposed)
            {
                return;
            }
            if (InvokeRequired)
            {
                try
                {
                    BeginInvoke(action);
                }
                catch (InvalidOperationException)
                {
                    // 窗口正在关闭。
                }
                return;
            }
            action();
        }

        private void Run(string label, Action work)
        {
            ThreadPool.QueueUserWorkItem(delegate
            {
                try
                {
                    work();
                }
                catch (ApiException ex)
                {
                    Log(label + " 失败：" + ex.Message);
                    SetStatus(label + " 失败：" + ex.Message);
                    // 配对失败的状态码带着「下一步该做什么」，别浪费掉。
                    string hint = PairHint(ex);
                    if (hint.Length > 0 && label == "配对")
                    {
                        Ui(delegate
                        {
                            MessageBox.Show(this, ex.Message + Environment.NewLine
                                + Environment.NewLine + hint, AppTitle,
                                MessageBoxButtons.OK, MessageBoxIcon.Warning);
                        });
                    }
                }
                catch (Exception ex)
                {
                    Log(label + " 出错：" + ex.Message);
                    SetStatus(label + " 出错：" + ex.Message);
                }
            });
        }

        // ── 设备状态 ──────────────────────────────────────────
        private static string StatePath()
        {
            string dir = Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
                StateDirName);
            Directory.CreateDirectory(dir);
            return Path.Combine(dir, "device.json");
        }

        private void LoadState()
        {
            try
            {
                string path = StatePath();
                if (!File.Exists(path))
                {
                    return;
                }
                Dictionary<string, object> state =
                    _json.DeserializeObject(File.ReadAllText(path, Encoding.UTF8))
                    as Dictionary<string, object>;
                if (state == null)
                {
                    return;
                }
                _token = ApiClient.Str(state, "token");
                _serverUrl = ApiClient.Str(state, "server");
                string name = ApiClient.Str(state, "name");
                if (_serverUrl.Length > 0)
                {
                    _serverBox.Text = _serverUrl;
                }
                if (name.Length > 0)
                {
                    _nameBox.Text = name;
                }
                if (_token.Length > 0)
                {
                    _connLabel.Text = "已保存凭据，正在校验…";
                    _connLabel.ForeColor = Color.DimGray;
                    RefreshManifest(null, EventArgs.Empty);
                }
            }
            catch (Exception ex)
            {
                Log("读取本机状态失败：" + ex.Message);
            }
        }

        private void SaveState()
        {
            try
            {
                Dictionary<string, object> state = new Dictionary<string, object>();
                state["server"] = _serverUrl;
                state["token"] = _token;
                state["name"] = _nameBox.Text.Trim();
                File.WriteAllText(StatePath(), _json.Serialize(state), Encoding.UTF8);
            }
            catch (Exception ex)
            {
                Log("保存本机状态失败：" + ex.Message);
            }
        }

        private void ForgetState()
        {
            try
            {
                File.Delete(StatePath());
            }
            catch (Exception)
            {
                // 没有就没有。
            }
            _token = "";
        }

        // ── 配对 ──────────────────────────────────────────────
        private void PairWithCode(object sender, EventArgs e)
        {
            string code = _codeBox.Text.Trim();
            if (code.Length == 0)
            {
                MessageBox.Show(this, "先在面板里生成配对码", AppTitle);
                return;
            }
            _serverUrl = ApiClient.Normalize(_serverBox.Text);
            string name = _nameBox.Text.Trim();
            Run("配对", delegate
            {
                ApiClient api = new ApiClient(_serverUrl, "");
                Dictionary<string, object> outObj = api.PairWithCode(name, code);
                ApplyPairResult(outObj);
            });
        }

        private void PairWithPassword(object sender, EventArgs e)
        {
            string user = _userBox.Text.Trim();
            string password = _passBox.Text;
            if (user.Length == 0 || password.Length == 0)
            {
                MessageBox.Show(this, "填用户名和密码，或用配对码", AppTitle);
                return;
            }
            _serverUrl = ApiClient.Normalize(_serverBox.Text);
            string name = _nameBox.Text.Trim();
            Run("配对", delegate
            {
                ApiClient api = new ApiClient(_serverUrl, "");
                Dictionary<string, object> outObj =
                    api.PairWithPassword(name, user, password);
                ApplyPairResult(outObj);
            });
        }

        /// <summary>配对失败时按状态码给「下一步该做什么」。
        ///
        /// 服务端刻意把 400 / 401 / 403 / 429 分开（见 docs/local-login-client.md），
        /// 客户端必须用上这个区分：把「码填错了」和「试太多次」显示成同一句话，
        /// 用户只会反复重试，越试越被锁。
        /// </summary>
        private static string PairHint(ApiException ex)
        {
            switch (ex.Status)
            {
                case 400:
                    return "配对码格式不对（8 位字母或数字，中间的横杠可以不带）。"
                        + "请照着面板上的码重新抄一遍。";
                case 401:
                    return "用户名或密码不对。请确认这个账号能登录面板，"
                        + "别反复重试——连续失败会被锁十分钟。";
                case 403:
                    // 403 有两种含义：配对码无效 / 过期，或者这个账号没有
                    // 「添加账号」权限。服务端返回的 detail 已经写明是哪一种
                    // （上面那行就是它），这里只补「下一步」。
                    return "如果是配对码：它只能用一次、10 分钟失效，"
                        + "请回面板重新生成。"
                        + "如果是权限：请换 admin / operator 账号配对。";
                case 429:
                    return "配对失败次数过多，请等十分钟后再试。";
                default:
                    return "";
            }
        }

        private void ApplyPairResult(Dictionary<string, object> outObj)
        {
            _token = ApiClient.Str(outObj, "token");
            _api = new ApiClient(_serverUrl, _token);
            // 密码只在这一步用过：不落盘、不留在控件里。
            Ui(delegate { _passBox.Text = ""; _codeBox.Text = ""; });
            SaveState();
            Log("配对成功，设备编号 " + ApiClient.Str(outObj, "id"));
            LoadManifest();
        }

        // ── manifest ──────────────────────────────────────────
        private void RefreshManifest(object sender, EventArgs e)
        {
            _serverUrl = ApiClient.Normalize(_serverBox.Text);
            Run("刷新平台", LoadManifest);
        }

        /// <summary>manifest 的版本闸门：客户端太旧就别让它按旧理解去跑。
        ///
        /// 服务端在 `client.min_version` 里写下「这个 manifest 至少要哪个版本的
        /// 客户端才看得懂」。少了这道闸门，旧客户端会**静默**按旧字段名解析
        /// 新 manifest——表现是某个平台的登录方式认不出来、按钮点下去没反应，
        /// 而日志里什么都看不到。
        ///
        /// 返回 false 表示「别往下解析了」：字段含义已经变了，硬着头皮解析只会
        /// 得到一堆看起来正常、点下去没反应的行。让用户去下载新版，比给他一个
        /// 半坏的界面好。
        /// </summary>
        private bool CheckManifestVersion(Dictionary<string, object> manifest)
        {
            Dictionary<string, object> client = ApiClient.Dict(manifest, "client");
            string minVersion = ApiClient.Str(client, "min_version");
            if (minVersion.Length == 0)
            {
                // 老服务端没有这个字段：不拦（它本来也就只发 v1 manifest）。
                return true;
            }
            string current = Program.ClientVersion;
            if (current.Length == 0 || current == "0.0.0")
            {
                // 版本读不出来（不是用 build.ps1 编的）：**不拦**。
                // 宁可让它按旧理解跑、表现成一个平台的按钮不对，也不要把它
                // 彻底锁死——用户根本没法从界面里知道该干什么。
                Log("读不到自己的版本号，跳过 manifest 版本检查");
                return true;
            }
            if (CompareVersion(current, minVersion) >= 0)
            {
                return true;
            }
            string text = "面板要求登录器版本不低于 " + minVersion
                + "，当前是 " + current
                + "。请到发布页下载最新版本。";
            Log(text);
            SetStatus(text);
            Ui(delegate
            {
                _list.Items.Clear();
                _platforms.Clear();
                _startButton.Enabled = false;
                _modeLabel.Text = "";
                _pasteButton.Visible = false;
                _connLabel.Text = "登录器版本过旧";
                _connLabel.ForeColor = Color.Firebrick;
                MessageBox.Show(this, text, AppTitle, MessageBoxButtons.OK,
                    MessageBoxIcon.Warning);
            });
            return false;
        }

        /// <summary>比较两个「数字.数字.数字」版本：左边大返回正数。</summary>
        private static int CompareVersion(string left, string right)
        {
            string[] a = (left ?? "").Split('.');
            string[] b = (right ?? "").Split('.');
            int n = Math.Max(a.Length, b.Length);
            for (int i = 0; i < n; i++)
            {
                int x = i < a.Length ? ParseVersionPart(a[i]) : 0;
                int y = i < b.Length ? ParseVersionPart(b[i]) : 0;
                if (x != y)
                {
                    return x > y ? 1 : -1;
                }
            }
            return 0;
        }

        private static int ParseVersionPart(string text)
        {
            int value;
            return int.TryParse(text, out value) ? value : 0;
        }

        private void LoadManifest()
        {
            _api = new ApiClient(_serverUrl, _token);
            Dictionary<string, object> manifest;
            try
            {
                manifest = _api.Manifest();
            }
            catch (ApiException ex)
            {
                if (ex.Status == 401)
                {
                    // 令牌被停用 / 删除 / 过期：不要让它继续留在本机。
                    ForgetState();
                    Ui(delegate
                    {
                        _connLabel.Text = "凭据已失效，请重新配对";
                        _connLabel.ForeColor = Color.Firebrick;
                    });
                }
                throw;
            }
            if (!CheckManifestVersion(manifest))
            {
                // 版本过旧：字段含义可能已经变了，不再往下解析。界面上留一句
                // 「请下载最新版」，比给一堆点了没反应的行好。
                return;
            }
            List<PlatformInfo> parsed = new List<PlatformInfo>();
            IList<object> items = ApiClient.Arr(manifest, "platforms");
            foreach (object raw in items)
            {
                Dictionary<string, object> item = raw as Dictionary<string, object>;
                if (item == null)
                {
                    continue;
                }
                PlatformInfo info = new PlatformInfo();
                info.Name = ApiClient.Str(item, "name");
                info.Label = ApiClient.Str(item, "label");
                info.CookieImport = ApiClient.Bool(item, "cookie_import");
                info.KeyImport = ApiClient.Bool(item, "key_import");
                foreach (object fieldRaw in ApiClient.Arr(item, "import_fields"))
                {
                    string field = Convert.ToString(fieldRaw);
                    if (field.Length > 0)
                    {
                        info.ImportFields.Add(field);
                    }
                }
                Dictionary<string, object> flows = ApiClient.Dict(item, "flows");
                foreach (KeyValuePair<string, object> pair in flows)
                {
                    info.Flows[pair.Key] = Convert.ToString(pair.Value);
                }
                string fallback;
                if (info.Flows.TryGetValue("default", out fallback))
                {
                    info.DefaultFlow = fallback;
                }
                else if (info.Flows.Count > 0)
                {
                    foreach (KeyValuePair<string, string> pair in info.Flows)
                    {
                        info.DefaultFlow = pair.Value;
                        break;
                    }
                }
                foreach (object realmRaw in ApiClient.Arr(item, "realms"))
                {
                    Dictionary<string, object> realm = realmRaw as Dictionary<string, object>;
                    if (realm == null)
                    {
                        continue;
                    }
                    info.Realms.Add(new KeyValuePair<string, string>(
                        ApiClient.Str(realm, "value"), ApiClient.Str(realm, "label")));
                }
                Dictionary<string, object> callback = ApiClient.Dict(item, "callback");
                // 只取固定端口（AutoClaw）。动态端口的平台由服务端在 `login/start`
                // 里回一个完整 `callback_url`，客户端从那里读端口——manifest 里的
                // `dynamic` 标记客户端用不上，所以不投影。
                foreach (object portRaw in ApiClient.Arr(callback, "ports"))
                {
                    int port;
                    if (int.TryParse(Convert.ToString(portRaw), out port) && port > 0)
                    {
                        info.CallbackPorts.Add(port);
                    }
                }
                parsed.Add(info);
            }
            Ui(delegate
            {
                _platforms.Clear();
                _platforms.AddRange(parsed);
                _list.Items.Clear();
                foreach (PlatformInfo info in _platforms)
                {
                    ListViewItem row = new ListViewItem(info.Label.Length > 0
                        ? info.Label : info.Name);
                    // 按区域分流的平台（AutoClaw：国内短信 / 国际回环）没有单一
                    // 形态：显示其中任意一个都会误导——用户看到「本机回调」，
                    // 选了国内区却是在等短信。这种情况只写「按区域」。
                    bool byRealm = !info.Flows.ContainsKey("default")
                        && info.Flows.Count > 1;
                    row.SubItems.Add(byRealm ? "按区域" : FlowLabel(info.DefaultFlow));
                    row.SubItems.Add(info.Realms.Count > 0 ? "可选" : "—");
                    string imports = "";
                    if (info.CookieImport)
                    {
                        imports = "Cookie";
                    }
                    if (info.KeyImport)
                    {
                        imports = imports.Length > 0 ? imports + " / Key" : "Key";
                    }
                    row.SubItems.Add(imports.Length > 0 ? imports : "—");
                    row.Tag = info;
                    _list.Items.Add(row);
                }
                if (_list.Items.Count > 0)
                {
                    _list.Items[0].Selected = true;
                }
                _connLabel.Text = "已连接 " + _serverUrl;
                _connLabel.ForeColor = Color.ForestGreen;
                SetStatus("已连接，选一个平台开始");
            });
        }

        private static string FlowLabel(string flow)
        {
            switch (flow)
            {
                case "client_loopback":
                    return "本机回调（登录器代收）";
                case "server_relay":
                    return "浏览器授权（服务端中继）";
                case "web_paste":
                    return "网页登录 + 粘贴 Cookie";
                case "device_code":
                    return "设备码";
                case "qr":
                    return "扫码";
                case "sms":
                    return "短信验证码";
                case "cookie":
                    return "网页 Cookie";
                case "key":
                    return "凭据";
                default:
                    return "不支持";
            }
        }

        private PlatformInfo SelectedPlatform()
        {
            if (_list.SelectedItems.Count == 0)
            {
                return null;
            }
            return _list.SelectedItems[0].Tag as PlatformInfo;
        }

        /// <summary>换平台：重建区域下拉框，再刷新形态提示。</summary>
        private void SelectPlatform()
        {
            if (_updatingRealm)
            {
                return;
            }
            PlatformInfo info = SelectedPlatform();
            _updatingRealm = true;
            try
            {
                _realmBox.Items.Clear();
                if (info != null)
                {
                    foreach (KeyValuePair<string, string> realm in info.Realms)
                    {
                        _realmBox.Items.Add(realm.Value.Length > 0 ? realm.Value : realm.Key);
                    }
                    if (_realmBox.Items.Count > 0)
                    {
                        _realmBox.SelectedIndex = 0;
                    }
                }
            }
            finally
            {
                _updatingRealm = false;
            }
            UpdateModeHint();
        }

        /// <summary>只刷新「形态 / 按钮」这两处，**不动**区域下拉框。
        ///
        /// 这两件事必须分开：重建下拉框时 `SelectedIndex = 0` 会再触发一次
        /// `SelectedIndexChanged`，如果那一路也去重建下拉框，用户刚选的
        /// 「国际版」会被立刻打回第一项——表现是「区域根本选不动」。
        /// </summary>
        private void UpdateModeHint()
        {
            if (_updatingRealm)
            {
                return;
            }
            PlatformInfo info = SelectedPlatform();
            if (info == null)
            {
                _startButton.Enabled = false;
                _modeLabel.Text = "";
                _pasteButton.Visible = false;
                _importButton.Visible = false;
                return;
            }
            string realmValue = SelectedRealm(info);
            string flow = info.FlowFor(realmValue);
            _modeLabel.Text = FlowLabel(flow);
            _startButton.Enabled = flow != "unsupported";
            // 形态本身就是「导入」时（`cookie` / `key`），开始按钮直接改名，
            // 不必再点一次那个独立的导入按钮。
            bool importIsTheFlow = flow == "cookie" || flow == "key";
            _startButton.Text = importIsTheFlow ? "导入凭据" : "开始登录";
            // 有些平台**两条路都走得通**：既能网页登录（扫码、OAuth），也能手工
            // 导入凭据（DuMate 能贴 Cookie、DevEco 能贴 Token）。这时把导入按钮
            // 也亮出来——否则用户只有扫码这一条路，上游二维码过期了就没辙。
            _importButton.Visible = !importIsTheFlow && CanImport(info);
            // 换平台时把上一次登录留下的「粘贴回调」收起来：它是按
            // `client_loopback` / `web_paste` 才需要的按钮，留着会让用户以为
            // 当前这次登录也能粘（粘进去只会得到「会话不存在」）。
            _pasteButton.Visible = false;
            _pasteButton.Text = "粘贴回调";
        }

        /// <summary>这个平台能不能手工导入凭据。</summary>
        private static bool CanImport(PlatformInfo info)
        {
            return info.CookieImport || info.KeyImport || info.ImportFields.Count > 0;
        }

        private string SelectedRealm(PlatformInfo info)
        {
            int index = _realmBox.SelectedIndex;
            if (info == null || index < 0 || index >= info.Realms.Count)
            {
                return "";
            }
            return info.Realms[index].Key;
        }

        // ── 登录 ──────────────────────────────────────────────
        private void StartLogin(object sender, EventArgs e)
        {
            PlatformInfo info = SelectedPlatform();
            if (info == null)
            {
                return;
            }
            string realm = SelectedRealm(info);
            string flow = info.FlowFor(realm);
            // 换平台前先把上一次登录收干净：还在跑的监听器会继续占着端口，
            // 轮询还会把上一个会话的结果写进状态栏，看起来像「新平台登录成功了」。
            // 服务端那个会话也要取消——它会一直占着一个待处理名额（并发有上限）。
            string previousPlatform = _loginPlatform;
            string previousLoginId = _loginId;
            StopListeners();
            _pollTimer.Stop();
            _loginId = "";
            _shownQr = "";
            _shownUserCode = "";
            _bindPrompted = false;
            _pasteButton.Visible = false;
            if (previousLoginId.Length > 0)
            {
                Run("取消上一次登录", delegate
                {
                    _api.Cancel(previousPlatform, previousLoginId);
                });
            }
            _loginPlatform = info.Name;
            if (flow == "cookie" || flow == "key")
            {
                ImportCredential(sender, e);
                return;
            }
            if (flow == "sms")
            {
                StartSmsLogin(info, realm);
                return;
            }
            if (flow == "unsupported")
            {
                SetStatus("这个平台还不支持在登录器里登录，请回面板操作");
                return;
            }
            // `web_paste`（Tabbit / Discovery）同样是「打开登录页」起步，区别只在
            // 收尾：回调不是地址而是**整段 Cookie**，由用户在页面里复制后粘回来。
            // 传给 `mode` 的仍是 `qr`——这些适配器的 `mode` 只是路由统一签名的一部分。
            Run("开始登录", delegate
            {
                Dictionary<string, object> started =
                    _api.StartLogin(info.Name, realm, "qr");
                ApplyStarted(info, realm, flow, started);
            });
        }

        private void ApplyStarted(PlatformInfo info, string realm, string flow,
                                  Dictionary<string, object> started)
        {
            _loginPlatform = info.Name;
            _loginId = ApiClient.Str(started, "login_id");
            _loginFlow = flow;
            _pollTicks = 0;
            _bindPrompted = false;
            _shownQr = "";
            _shownUserCode = "";

            StopListeners();
            string callbackUrl = ApiClient.Str(started, "callback_url");
            if (flow == "client_loopback")
            {
                List<int> ports = new List<int>();
                Uri parsed;
                if (callbackUrl.Length > 0
                    && Uri.TryCreate(callbackUrl, UriKind.Absolute, out parsed)
                    && parsed.Port > 0)
                {
                    ports.Add(parsed.Port);
                }
                else
                {
                    ports.AddRange(info.CallbackPorts);
                }
                StartListeners(ports);
            }

            string url = ApiClient.Str(started, "url");
            string qr = ApiClient.Str(started, "qr");
            string userCode = ApiClient.Str(started, "user_code");
            // DevEco 的中继入口是**面板相对路径**（`/api/platforms/deveco/...`），
            // 直接交给 Process.Start 会当成文件路径。相对路径一律补面板前缀。
            if (url.StartsWith("/", StringComparison.Ordinal))
            {
                url = _serverUrl + url;
            }
            if (qr.StartsWith("/", StringComparison.Ordinal))
            {
                qr = _serverUrl + qr;
            }
            Ui(delegate
            {
                if (qr.Length > 0)
                {
                    QrForm.Show(this, qr, url);
                }
                else if (url.Length > 0)
                {
                    OpenUrl(url);
                }
                if (userCode.Length > 0)
                {
                    // 设备码平台（Qoder / Kilo / Cline / MiniMax）要求用户在页面上
                    // 输入这串码。不显示出来，用户会以为登录「卡住了」。
                    //
                    // 注意：这几个平台的 `start` 返回的 `user_code` 往往是**空的**
                    // （真正的码要等服务端后台线程拿到设备信息才填上，见
                    // platforms/kilo/login.py），所以真正显示它的是轮询那条路。
                    // 这里显示的是「万一有就直接给」的那部分。
                    _shownUserCode = userCode;
                    ShowDeviceCode(userCode, url);
                }
                if (flow == "client_loopback")
                {
                    _pasteButton.Visible = true;
                    _pasteButton.Text = "粘贴回调";
                    SetStatus("浏览器里完成授权后，登录器会自动接住回调");
                }
                else if (flow == "web_paste")
                {
                    _pasteButton.Visible = true;
                    // 按钮文案跟着形态走：这一类要的是**整段 Cookie**，不是回调地址。
                    // 按钮上写「粘贴回调」而状态栏让用户贴 Cookie，两处说法不一致
                    // 会让人以为贴错了。
                    _pasteButton.Text = "粘贴 Cookie";
                    SetStatus("登录后把网页 Cookie 粘回来（点「粘贴 Cookie」）");
                }
                else
                {
                    SetStatus("按页面提示完成登录，登录器会自动轮询结果");
                }
                _pollTimer.Start();
            });
            Log("登录已发起（" + info.Label + "），会话 " + _loginId);
        }

        private void ShowDeviceCode(string userCode, string url)
        {
            Ui(delegate
            {
                string text = "在打开的页面上输入这串设备码：" + Environment.NewLine
                    + Environment.NewLine + userCode;
                if (url.Length > 0)
                {
                    text += Environment.NewLine + Environment.NewLine + url;
                }
                text += Environment.NewLine + Environment.NewLine
                    + "登录器会自动轮询结果。";
                MessageBox.Show(this, text, AppTitle, MessageBoxButtons.OK,
                    MessageBoxIcon.Information);
                // 复制到剪贴板：设备码只有八位左右，手抄容易抄错一个字符，
                // 而抄错了服务端只会一直等不到授权。
                try
                {
                    Clipboard.SetText(userCode);
                }
                catch (Exception)
                {
                    // 剪贴板被别的程序占着：用户还能手抄。
                }
            });
        }

        /// <summary>微信扫码后的「绑手机号」收尾：发码 → 输码，成功后会话即完成。</summary>
        private void PromptBindPhone()
        {
            if (_loginId.Length == 0)
            {
                return;
            }
            string phone = TextPromptForm.Ask(this, "绑定手机号", "手机号（+86）", "", false);
            if (phone.Length == 0)
            {
                // 用户主动放弃：这一轮登录到此为止。继续轮询没有意义（状态一直
                // 是 `needs_bind`），只会白等到会话超时——那是 15 分钟。
                CancelLogin(_loginPlatform, _loginId, "已取消绑定手机号，请重新开始登录");
                return;
            }
            string platform = _loginPlatform;
            string loginId = _loginId;
            Run("发送验证码", delegate
            {
                _api.SendCode(platform, loginId, phone);
                Log("验证码已发送");
                Ui(delegate
                {
                    string code = TextPromptForm.Ask(this, "绑定手机号", "短信验证码", "", false);
                    if (code.Length == 0)
                    {
                        // 短信已经发出去了，但用户不输码：这一轮同样到此为止，
                        // 否则轮询会一直停在 `needs_bind` 白等到超时。
                        CancelLogin(platform, loginId, "已取消绑定手机号，请重新开始登录");
                        return;
                    }
                    Run("提交验证码", delegate
                    {
                        HandleLoginPayload(_api.SubmitCode(platform, loginId, code));
                    });
                });
            });
        }

        /// <summary>用户中途放弃：停轮询、收起按钮，并把服务端会话一起取消。</summary>
        private void CancelLogin(string platform, string loginId, string message)
        {
            Ui(delegate
            {
                _pollTimer.Stop();
                _pasteButton.Visible = false;
            });
            _loginId = "";
            SetStatus(message);
            // 服务端那边的会话也要取消：它一直占着一个待处理的登录会话，
            // 而并发上限有限，白占着会让别人登不上。
            Run("取消登录", delegate { _api.Cancel(platform, loginId); });
        }

        private void StartSmsLogin(PlatformInfo info, string realm)
        {
            string phone = TextPromptForm.Ask(this, "短信登录", "手机号（+86）", "", false);
            if (phone.Length == 0)
            {
                return;
            }
            Run("发送验证码", delegate
            {
                Dictionary<string, object> started =
                    _api.StartLogin(info.Name, realm, "sms");
                string loginId = ApiClient.Str(started, "login_id");
                _api.SendCode(info.Name, loginId, phone);
                Log("验证码已发送");
                // 收码要在 UI 线程上弹窗，提交又回到后台线程。
                Ui(delegate
                {
                    string code = TextPromptForm.Ask(this, "短信登录", "短信验证码", "", false);
                    if (code.Length == 0)
                    {
                        // 用户放弃输入：服务端那个会话还挂着（并发上限有限，
                        // 白占着会让别人登不上），一并取消。
                        CancelLogin(info.Name, loginId, "已取消短信登录");
                        return;
                    }
                    Run("提交验证码", delegate
                    {
                        Dictionary<string, object> outObj =
                            _api.SubmitCode(info.Name, loginId, code);
                        _loginPlatform = info.Name;
                        _loginId = loginId;
                        _loginFlow = "sms";
                        HandleLoginPayload(outObj);
                    });
                });
            });
        }

        private void StartListeners(List<int> ports)
        {
            StopListeners();
            foreach (int port in ports)
            {
                try
                {
                    CallbackServer server = new CallbackServer(port);
                    server.Hit += OnCallbackHit;
                    server.Start();
                    _listeners.Add(server);
                    Log("本机监听回调端口 " + port);
                }
                catch (Exception ex)
                {
                    Log("端口 " + port + " 占用，换一次登录或先关掉占用它的程序（" + ex.Message + "）");
                }
            }
            if (_listeners.Count == 0)
            {
                Ui(delegate
                {
                    SetStatus("本机没有可用的回调端口：可以等浏览器跳转后手动「粘贴回调」");
                    _pasteButton.Visible = true;
                });
            }
        }

        private void StopListeners()
        {
            foreach (CallbackServer server in _listeners)
            {
                try
                {
                    server.Dispose();
                }
                catch (Exception)
                {
                    // 忽略。
                }
            }
            _listeners.Clear();
        }

        private void OnCallbackHit(CallbackHit hit)
        {
            Log("收到本机回调：" + ShortUrl(hit.Url));
            SetStatus("正在把回调交给面板…");
            string platform = _loginPlatform;
            string loginId = _loginId;
            Run("提交回调", delegate
            {
                Dictionary<string, object> outObj =
                    _api.SubmitCallback(platform, loginId, hit.Url, hit.Body);
                HandleLoginPayload(outObj);
            });
        }

        private void PasteCallback(object sender, EventArgs e)
        {
            if (_loginId.Length == 0)
            {
                SetStatus("先点「开始登录」，再把浏览器地址栏里的完整链接粘回来");
                return;
            }
            // `web_paste`（Tabbit / Discovery）要的是**整段 Cookie**，不是地址；
            // 提示写错会让用户把一条 URL 粘进来，然后收到「没读到凭据」。
            bool pasteCookie = _loginFlow == "web_paste";
            string url = TextPromptForm.Ask(this, pasteCookie ? "粘贴 Cookie" : "粘贴回调",
                pasteCookie
                    ? "登录后从浏览器开发者工具复制整段 Cookie（或会话 JSON）"
                    : "浏览器地址栏里的完整链接",
                "", true);
            if (url.Length == 0)
            {
                return;
            }
            string platform = _loginPlatform;
            string loginId = _loginId;
            Run("提交回调", delegate
            {
                Dictionary<string, object> outObj =
                    _api.SubmitCallback(platform, loginId, url, "");
                HandleLoginPayload(outObj);
            });
        }

        private void Poll()
        {
            if (_loginId.Length == 0 || _polling)
            {
                return;
            }
            _pollTicks += 1;
            if (_pollTicks > 450)
            {
                _pollTimer.Stop();
                SetStatus("登录会话超时，请重新开始");
                return;
            }
            string platform = _loginPlatform;
            string loginId = _loginId;
            _polling = true;
            Run("查询登录状态", delegate
            {
                try
                {
                    Dictionary<string, object> outObj = _api.Poll(platform, loginId);
                    HandleLoginPayload(outObj);
                }
                finally
                {
                    _polling = false;
                }
            });
        }

        /// <summary>把 start / poll / callback 三种响应统一按「会话视图」处理。</summary>
        private void HandleLoginPayload(Dictionary<string, object> payload)
        {
            string status = ApiClient.Str(payload, "status");
            string message = ApiClient.Str(payload, "message");
            Dictionary<string, object> account = ApiClient.Dict(payload, "account");

            if (status == "success")
            {
                StopListeners();
                string uid = ApiClient.Str(account, "uid");
                string label = ApiClient.Str(account, "label");
                SetStatus("登录成功" + (label.Length > 0 ? "：" + label : "")
                          + (uid.Length > 0 ? "（" + Mask(uid) + "）" : ""));
                Log("账号已入库，可以关闭浏览器了");
                Ui(delegate
                {
                    _pollTimer.Stop();
                    _pasteButton.Visible = false;
                    _startButton.Enabled = true;
                });
                _loginId = "";
                return;
            }
            if (status == "error" || status == "expired")
            {
                StopListeners();
                string text = message.Length > 0 ? message : "登录失败，请重新开始";
                SetStatus(text);
                Log(text);
                Ui(delegate
                {
                    _pollTimer.Stop();
                    _pasteButton.Visible = false;
                });
                _loginId = "";
                return;
            }
            if (status == "needs_bind")
            {
                // 微信扫码成功但没绑手机号：继续轮询是没用的，必须走「发码 + 输码」。
                // 面板里也是这条路径（`platforms/loomy/login.py` 的 send_code 会
                // 按 `needs_bind` 切到 `bind/sendMsg`）。
                //
                // 只弹一次：`poll` 每 2 秒回来一次，状态一直是 `needs_bind`，
                // 不加这个闸门就会每 2 秒弹一个手机号输入框。
                SetStatus("需要绑定手机号才能完成登录");
                if (!_bindPrompted)
                {
                    _bindPrompted = true;
                    Ui(delegate { PromptBindPhone(); });
                }
                return;
            }
            if (message.Length > 0)
            {
                SetStatus(message);
            }
            string qr = ApiClient.Str(payload, "qr");
            if (qr.StartsWith("/", StringComparison.Ordinal))
            {
                qr = _serverUrl + qr;
            }
            // 二维码只在**变化时**重开窗口：`poll` 每 2 秒回来一次，同样的 `qr`
            // 每次都重开会让窗口一直闪、还每次都重新下载图片。
            if (qr.Length > 0 && qr != _shownQr)
            {
                _shownQr = qr;
                Ui(delegate { QrForm.Show(this, qr, ""); });
            }
            // 设备码平台的 `user_code` **不是**在 `start` 里下发的，而是服务端
            // 第一次 `poll` 才拿到（见 platforms/kilo/login.py 的 `start`：
            // 它返回空的 `user_code`，真正的码在后台线程拿到设备信息后才填上）。
            // 只看 `start` 的话，这个码永远显示不出来，用户会以为登录卡住了。
            string userCode = ApiClient.Str(payload, "user_code");
            if (userCode.Length > 0 && userCode != _shownUserCode)
            {
                _shownUserCode = userCode;
                Ui(delegate { ShowDeviceCode(userCode, ""); });
            }
        }

        // ── 导入 ──────────────────────────────────────────────
        private void ImportCredential(object sender, EventArgs e)
        {
            PlatformInfo info = SelectedPlatform();
            if (info == null)
            {
                return;
            }
            if (_token.Length == 0)
            {
                MessageBox.Show(this, "先配对再导入", AppTitle);
                return;
            }
            // 认两种以上凭据的平台（API Key + 网页 Cookie）要**分开填**：
            // 面板那边就是分开两个框的，这里照做。粘错地方的话服务端只会回一句
            // 「需要提供 X 的 API Key 或网页 Cookie」，用户看不出是自己填错了。
            if (info.ImportFields.Count > 1)
            {
                ImportCredentialByField(info);
                return;
            }
            string hint = info.CookieImport
                ? "粘贴网页 Cookie（整段），或直接贴账号 JSON"
                : "粘贴凭据（API Key / token），或直接贴账号 JSON";
            if (info.ImportFields.Count > 0)
            {
                // 字段名来自 manifest：这里**只显示**，不据此决定怎么解析——
                // 决定权在服务端适配器，客户端多写一份判断就会分叉。
                // 单行追加：`TextPromptForm` 的说明标签只有一行高，换行会被裁掉。
                hint += "（该平台认识：" + string.Join(" / ", info.ImportFields.ToArray()) + "）";
            }
            string text = TextPromptForm.Ask(this, "导入凭据", hint, "", true);
            if (text.Length == 0)
            {
                return;
            }
            Dictionary<string, object> account = ParseAccount(text, info);
            if (account == null)
            {
                MessageBox.Show(this, "这段内容不是合法的 JSON 对象", AppTitle);
                return;
            }
            Run("导入账号", delegate
            {
                Dictionary<string, object> outObj = _api.Import(info.Name, account);
                Dictionary<string, object> imported =
                    ApiClient.Dict(outObj, "imported");
                string uid = ApiClient.Str(imported, "uid");
                SetStatus("已导入" + (uid.Length > 0 ? "：" + Mask(uid) : ""));
                Log("导入成功（" + info.Label + "）");
            });
        }

        /// <summary>分项导入：manifest 给了几个字段就画几个框。</summary>
        private void ImportCredentialByField(PlatformInfo info)
        {
            List<KeyValuePair<string, string>> fields =
                new List<KeyValuePair<string, string>>();
            foreach (string field in info.ImportFields)
            {
                fields.Add(new KeyValuePair<string, string>(field, FieldLabel(info.Name, field)));
            }
            Dictionary<string, object> filled;
            try
            {
                filled = ImportForm.Ask(this, "导入凭据", fields);
            }
            catch (ArgumentException ex)
            {
                MessageBox.Show(this, ex.Message, AppTitle,
                    MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }
            if (filled == null || filled.Count == 0)
            {
                return;
            }
            Dictionary<string, object> account = filled;
            Run("导入账号", delegate
            {
                Dictionary<string, object> outObj = _api.Import(info.Name, account);
                Dictionary<string, object> imported =
                    ApiClient.Dict(outObj, "imported");
                string uid = ApiClient.Str(imported, "uid");
                SetStatus("已导入" + (uid.Length > 0 ? "：" + Mask(uid) : ""));
                Log("导入成功（" + info.Label + "）");
            });
        }

        /// <summary>
        /// 字段名的中文说法。
        ///
        /// 只覆盖**通用叫法会误导**的那几个（与面板那边同一套判断）：
        /// Meoo 的 `key` 是「个人 AK」不是模型凭据；Discovery 的 `cookie` 实际是
        /// 「控制台 Token」（整段 Cookie 也行）；DevEco 的两个字段分别是 Code
        /// 的 accessToken 与 jwtToken。
        /// </summary>
        private static string FieldLabel(string platform, string field)
        {
            if (platform == "meoo" && field == "key")
            {
                return "个人 AK";
            }
            if (platform == "discovery" && field == "cookie")
            {
                return "控制台 Token（或整段 Cookie）";
            }
            switch (field)
            {
                case "key":
                    return platform == "deveco"
                        ? "accessToken（Code 的访问令牌）" : "模型凭据 / API Key";
                case "project_ak":
                    return "项目 API Key";
                case "cookie":
                    return "网页 Cookie（整段）";
                case "jwt_token":
                    return "jwtToken（用户身份令牌）";
                default:
                    return field;
            }
        }

        private Dictionary<string, object> ParseAccount(string text, PlatformInfo info)
        {
            string trimmed = text.Trim();
            if (trimmed.StartsWith("{", StringComparison.Ordinal))
            {
                try
                {
                    return _json.DeserializeObject(trimmed) as Dictionary<string, object>;
                }
                catch (Exception)
                {
                    return null;
                }
            }
            Dictionary<string, object> account = new Dictionary<string, object>();
            if (info.CookieImport)
            {
                account["cookie"] = trimmed;
            }
            else
            {
                account["key"] = trimmed;
            }
            return account;
        }

        // ── 杂项 ──────────────────────────────────────────────
        private static void OpenUrl(string url)
        {
            try
            {
                Process.Start(url);
            }
            catch (Exception ex)
            {
                MessageBox.Show("没能打开浏览器，请手动访问：" + Environment.NewLine + url
                                + Environment.NewLine + ex.Message, AppTitle);
            }
        }

        private static string Mask(string value)
        {
            if (value.Length <= 8)
            {
                return value.Length <= 2 ? "**" : value.Substring(0, 2) + "**";
            }
            return value.Substring(0, 4) + "…" + value.Substring(value.Length - 4);
        }

        private static string ShortUrl(string url)
        {
            if (url.Length <= 100)
            {
                return url;
            }
            return url.Substring(0, 100) + "…";
        }

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            _pollTimer.Stop();
            StopListeners();
            base.OnFormClosing(e);
        }
    }
}