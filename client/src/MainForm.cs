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

        // 回调形状（manifest 的 `callback`）。`Mode` 决定端口谁说了算：
        //   · `server_assigns` —— 服务端给 `callback_url`，客户端照抄端口；
        //   · `fixed_ports`    —— 端口白名单，客户端逐个占；
        //   · `client_chooses` —— 客户端自己占端口，把端口号交给服务端。
        public string CallbackMode = "";
        public string CallbackPath = "";
        public string CallbackPathPrefix = "";
        public string CallbackMethod = "";

        // 「从本机读文件导入」的清单（manifest 的 `local_import`）：客户端只
        // 负责按路径把文件读成 base64，怎么解由服务端决定。
        public readonly List<LocalFile> LocalImportFiles = new List<LocalFile>();
        // 导入接口路径也来自 manifest（`local_import.endpoint`）；老服务端没有
        // 这个字段时由 ApiClient 回退到默认路径。
        public string LocalImportEndpoint = "";
        // 需要客户端用 DPAPI 解开的机器绑定密钥（manifest 的 `local_import.dpapi`）。
        // 豆包的 Chromium Cookie 库就是这一类：解码主密钥只能在用户那台机器上做，
        // 解出来的 32 字节作为派生文件发上去，AES-GCM 仍在服务端。
        public readonly List<LocalDpapiKey> LocalDpapi = new List<LocalDpapiKey>();
        // 需要客户端运行本机官方客户端二进制取出的密钥载荷（manifest 的
        // `local_import.exe_key`）：WorkBuddy 桌面端的字段密钥只从它自己的
        // Electron 原生绑定暴露。客户端只负责运行并回传 stdout，解密在服务端。
        public readonly List<LocalExeKey> LocalExeKeys = new List<LocalExeKey>();

        // 「打开登录页 → 由登录器读浏览器 Cookie」的清单（manifest 的 `browser`）。
        // 客户端据此调起本机浏览器、按域名筛 Cookie；Cookie 名只用来判断
        // 「登录完成没有」，怎么解析由服务端决定。
        public string BrowserUrl = "";
        public readonly List<string> BrowserDomains = new List<string>();
        public readonly List<string> BrowserNames = new List<string>();

        // 「收尾前必须全部出现」的登录态 Cookie（manifest 的 `browser.required`）。
        // `BrowserNames` 是「出现任意一个就算登录完成」；有些平台（墨宝）的
        // 登录态是 `_tk` + `_uid` 一起用（服务端按整段 Cookie 签名），只等到
        // `_tk` 就把半截 Cookie 送上去会被拒。`required` 非空时改为要求全部出现。
        public readonly List<string> BrowserRequired = new List<string>();

        public bool HasBrowser
        {
            get { return BrowserDomains.Count > 0; }
        }

        // 「一次验证码登录两个平台」（manifest 的 `dual_login`）：入口决定先后
        // 顺序，客户端只按服务端给的 current 阶段开隔离窗口与回调监听。
        public string DualLoginLabel = "";
        public string DualLoginEndpoint = "";
        public readonly List<string> DualLoginOrder = new List<string>();

        public bool HasDualLogin
        {
            get { return DualLoginLabel.Length > 0 && DualLoginEndpoint.Length > 0; }
        }

        public string FlowFor(string realm)
        {
            string flow;
            if (realm.Length > 0 && Flows.TryGetValue(realm, out flow))
            {
                return flow;
            }
            return DefaultFlow;
        }

        /// <summary>这个平台的回调是否由登录器自己占端口。</summary>
        public bool ClientHostsCallback
        {
            get { return CallbackMode == "client_chooses"; }
        }
    }

    /// <summary>manifest 里要求客户端读取的一个本机文件。</summary>
    internal sealed class LocalFile
    {
        public string Name = "";
        public string Path = "";
        public bool Required;
        // 可选的环境变量覆盖：用户机器上设了它时改读
        // `<env 值>[/<Subdir>]/<Name>`。官方 CLI 的 config 目录就靠这个定位。
        public string Env = "";
        public string Subdir = "";
        // 读来只给 `local_import.dpapi` 当输入、**不上传**（例如 Chromium 的
        // `Local State`：只从中解出 DPAPI 主密钥，文件本身没必要交给服务端）。
        public bool Send = true;
    }

    /// <summary>客户端要用 DPAPI 从某个已读文件里解出来的密钥。</summary>
    internal sealed class LocalDpapiKey
    {
        public string File = "";
        // 文件内 JSON 的点路径，默认 `os_crypt.encrypted_key`。
        public string KeyPath = "";
        // 解出来后以这个文件名发上去（如 `master-key`）。
        public string Out = "";
    }

    /// <summary>客户端要运行的官方客户端（Electron node 模式）密钥来源。</summary>
    internal sealed class LocalExeKey
    {
        // stdout（密钥载荷 JSON）以这个文件名发上去（如 `workbuddy-atrest-key.json`）。
        public string Name = "";
        // 传给 `process._linkedBinding(<binding>).loggerGet()` 的绑定名。
        public string Binding = "";
        // 可选：环境变量覆盖，值直接当可执行文件路径 / 通配符模板。
        public string Env = "";
        // 可执行文件候选路径（`~` / `%VAR%` / `*` 由客户端展开）。
        public readonly List<string> Paths = new List<string>();
    }

    internal sealed class MainForm : Form
    {
        private const string AppTitle = "token-farm 登录器";
        private const string StateDirName = "token-farm-login";
        // 「从本机导入」一次最多读多少份文件：清单由服务端下发，正常情况下
        // 十几个；这个上限（与服务端 bundle 的上限一致）是防止通配符写错时
        // 把整个目录扫进上传请求。
        private const int MaxLocalFiles = 48;
        // 单个文件上限：凭据文件都很小，但豆包的 `Cookies` 是 Chromium 的
        // SQLite 库，可能到几百 KB；放到 4 MB，与服务端 bundle 的上限一致。
        private const int MaxLocalFileBytes = 4 * 1024 * 1024;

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
        private Button _localButton;
        private Button _browserButton;
        private Button _dualButton;
        private Button _cancelButton;
        private Button _refreshButton;
        private Label _statusLabel;
        private Label _versionLabel;
        private Panel _statusBar;
        private ProgressBar _busyBar;
        private Panel _connPill;
        private DotPanel _connDot;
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
        // 会话剩余时间：`expires_in` 来自 `login/start`（各平台不同：Cline 5 分钟、
        // Kilo 10 分钟、AutoClaw 15 分钟）。用它倒计时比数「轮询了几次」准，也
        // 不会在服务端已经过期后还让用户白等。
        private int _sessionSeconds;
        private DateTime _sessionStarted;
        // 形态提示的「底稿」：倒计时追加在它后面，结束时能原样还原。
        private string _modeBase = "";
        private bool _polling;
        // 连续轮询失败次数：偶发断网照常重试，连续多次失败就别每 2 秒刷一条
        // 日志，也别让用户对着一个永远连不上的会话白等。
        private int _pollErrors;
        private bool _updatingRealm;
        private bool _bindPrompted;
        private string _shownQr = "";
        private string _shownUserCode = "";

        // 双平台串行登录（一次验证码登录两个平台）：同一隔离浏览器 profile
        // 串行完成两次 OAuth，结束时关窗并删临时 profile。
        private string _dualId = "";
        private string _dualEndpoint = "";
        private string _dualShownPlatform = "";
        private string _dualShownLoginId = "";
        private BrowserSession _dualBrowser;
        private bool _dualPolling;
        private int _dualErrors;
        private readonly List<CallbackServer> _dualListeners = new List<CallbackServer>();

        public MainForm()
        {
            string version = Program.ClientVersion;
            Text = version.Length > 0 && version != "0.0.0"
                ? AppTitle + " v" + version : AppTitle;

            // DPI：在 app.manifest 里声明 system-DPI-aware 后，WinForms 用
            // AutoScaleMode.Dpi 按当前屏幕缩放一次。基准尺寸写 96，100% 缩放下
            // 比例是 1，行为与原版一致；125% / 150% 下文字才清晰、不糊。
            AutoScaleMode = AutoScaleMode.Dpi;
            AutoScaleDimensions = new SizeF(96F, 96F);
            BackColor = Theme.PageBg;
            Font = Theme.Ui(9F);

            // 用 ClientSize 而不是 Width/Height：控件坐标都落在**客户区**里，
            // 而 Width/Height 含标题栏与边框。940 x 764 是下面这套卡片布局的
            // 设计尺寸；最小尺寸保证客户区宽度不缩到比设计宽度还窄，避免绝对
            // 坐标的右半边控件被压出边框（高度可以缩，日志卡片挂了底边锚点）。
            ClientSize = new Size(940, 764);
            MinimumSize = new Size(956, 738);
            StartPosition = FormStartPosition.CenterScreen;

            BuildUi();
            LoadState();
        }

        // ── 界面 ──────────────────────────────────────────────
        private void BuildUi()
        {
            DoubleBuffered = true;

            // ── 头部：标题 + 连接状态胶囊 ──────────────────────
            Label title = new Label();
            title.Text = "token-farm 上号器";
            title.Font = Theme.UiBold(15F);
            title.ForeColor = Theme.TextPrimary;
            title.AutoSize = true;
            title.Location = new Point(18, 10);
            Controls.Add(title);

            Label subtitle = new Label();
            subtitle.Text = "本地登录 · 代收回调 · 导入凭据";
            subtitle.Font = Theme.Ui(9F);
            subtitle.ForeColor = Theme.TextMuted;
            subtitle.AutoSize = true;
            subtitle.Location = new Point(20, 42);
            Controls.Add(subtitle);

            _connPill = new Panel();
            _connPill.BackColor = Theme.CardBg;
            _connPill.SetBounds(624, 14, 292, 32);
            _connPill.Anchor = AnchorStyles.Top | AnchorStyles.Right;
            _connPill.Paint += delegate(object s, PaintEventArgs e)
            {
                ControlPaint.DrawBorder(e.Graphics, _connPill.ClientRectangle,
                    Theme.Border, ButtonBorderStyle.Solid);
            };
            Controls.Add(_connPill);

            _connDot = new DotPanel();
            _connDot.SetBounds(13, 12, 9, 9);
            _connDot.DotColor = Theme.TextMuted;
            _connPill.Controls.Add(_connDot);

            _connLabel = new Label();
            _connLabel.SetBounds(28, 7, 250, 18);
            _connLabel.Text = "未连接";
            _connLabel.ForeColor = Theme.TextMuted;
            _connLabel.Font = Theme.Ui(9F);
            _connLabel.AutoEllipsis = true;
            _connPill.Controls.Add(_connLabel);

            // ── 连接面板 ──────────────────────────────────────
            Panel conn = AddCard("连接面板", 16, 82, 908, 120);

            // 标签宽度按「用户名」「密码」这类 3 字标题算：WinForms 的 Label
            // 不会自动让位，宽度不够就直接把后面的输入框盖住。这里都留足余量。
            AddLabel(conn, "面板地址", 16, 44, 64);
            _serverBox = AddBox(conn, 84, 42, 300);
            _serverBox.Text = "http://127.0.0.1:7864";

            AddLabel(conn, "本机名称", 404, 44, 64);
            _nameBox = AddBox(conn, 472, 42, 220);
            _nameBox.Text = Environment.MachineName;

            AddLabel(conn, "配对码", 16, 82, 52);
            _codeBox = AddBox(conn, 72, 80, 140);
            AddButton(conn, "配对", 220, 79, 80, PairWithCode);

            AddLabel(conn, "用户名", 320, 82, 48);
            _userBox = AddBox(conn, 372, 80, 110);
            AddLabel(conn, "密码", 494, 82, 36);
            _passBox = AddBox(conn, 534, 80, 110);
            _passBox.UseSystemPasswordChar = true;
            AddButton(conn, "用密码配对", 656, 79, 120, PairWithPassword);

            // ── 平台 ──────────────────────────────────────────
            Panel platform = AddCard("平台", 16, 214, 908, 312);

            _list = new ListView();
            _list.View = View.Details;
            _list.FullRowSelect = true;
            _list.MultiSelect = false;
            _list.BorderStyle = BorderStyle.FixedSingle;
            _list.BackColor = Theme.CardBg;
            _list.Font = Theme.Ui(9F);
            _list.SetBounds(16, 40, 876, 150);
            _list.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
            _list.Columns.Add("平台", 200);
            _list.Columns.Add("登录方式", 280);
            _list.Columns.Add("区域", 150);
            _list.Columns.Add("导入", 220);
            _list.SelectedIndexChanged += delegate { SelectPlatform(); };
            platform.Controls.Add(_list);

            AddLabel(platform, "区域", 16, 202, 34);
            _realmBox = new ComboBox();
            _realmBox.DropDownStyle = ComboBoxStyle.DropDownList;
            _realmBox.Font = Theme.Ui(9F);
            _realmBox.SetBounds(54, 198, 170, 24);
            _realmBox.SelectedIndexChanged += delegate { UpdateModeHint(); };
            platform.Controls.Add(_realmBox);

            _modeLabel = new Label();
            // 模式提示独占第一行的剩余宽度：这一行不放按钮，写长了也不会压到
            // 按钮上（WinForms 的 Label 不会自动让位）。
            _modeLabel.SetBounds(238, 202, 650, 20);
            _modeLabel.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
            _modeLabel.ForeColor = Theme.TextMuted;
            _modeLabel.AutoEllipsis = true;
            platform.Controls.Add(_modeLabel);

            // 左侧是「可选动作」按钮组，按 manifest 能力显隐；右侧固定放
            // 刷新 / 取消 / 开始登录。绝对坐标 + 最小宽度限制，不做换行重排，
            // 这样任何宽度下都不会互相压住。
            _pasteButton = AddButton(platform, "粘贴回调", 16, 230, 96, PasteCallback);
            _pasteButton.Visible = false;
            _importButton = AddButton(platform, "导入凭据", 118, 230, 96, ImportCredential);
            _importButton.Visible = false;
            _localButton = AddButton(platform, "从本机导入", 220, 230, 108,
                                     ImportFromLocal);
            _localButton.Visible = false;
            _browserButton = AddButton(platform, "从浏览器登录", 334, 230, 120,
                                       BrowserLogin);
            _browserButton.Visible = false;

            _cancelButton = AddButton(platform, "取消登录", 576, 230, 88,
                                      CancelActiveLogin);
            Theme.StyleDanger(_cancelButton);
            _cancelButton.Anchor = AnchorStyles.Top | AnchorStyles.Right;
            _cancelButton.Visible = false;

            _refreshButton = AddButton(platform, "刷新", 672, 230, 64, RefreshManifest);
            _refreshButton.Anchor = AnchorStyles.Top | AnchorStyles.Right;

            _startButton = AddPrimaryButton(platform, "开始登录", 744, 230, 148, StartLogin);
            _startButton.Anchor = AnchorStyles.Top | AnchorStyles.Right;
            _startButton.Enabled = false;

            // 「一次验证码登录两个平台」：只在 manifest 给了 `dual_login` 的
            // 平台（果办 / 码道）出现；入口决定先登哪个、后登哪个。
            _dualButton = AddButton(platform, "一次验证码登录两个平台", 16, 270, 240,
                                    StartDualLogin);
            _dualButton.Visible = false;

            // ── 日志 ──────────────────────────────────────────
            Panel logGroup = AddCard("日志", 16, 538, 908, 168);
            logGroup.Anchor = AnchorStyles.Top | AnchorStyles.Bottom
                | AnchorStyles.Left | AnchorStyles.Right;

            Button copyLog = AddButton(logGroup, "复制日志", 748, 8, 68, CopyLog);
            copyLog.Anchor = AnchorStyles.Top | AnchorStyles.Right;
            Button clearLog = AddButton(logGroup, "清空", 824, 8, 60, ClearLog);
            clearLog.Anchor = AnchorStyles.Top | AnchorStyles.Right;

            _logBox = new TextBox();
            _logBox.Multiline = true;
            _logBox.ReadOnly = true;
            _logBox.ScrollBars = ScrollBars.Vertical;
            _logBox.BorderStyle = BorderStyle.FixedSingle;
            _logBox.Font = new Font("Consolas", 9F);
            _logBox.BackColor = Color.FromArgb(0xFB, 0xFB, 0xFC);
            _logBox.SetBounds(16, 40, 876, 108);
            _logBox.Anchor = AnchorStyles.Top | AnchorStyles.Bottom
                | AnchorStyles.Left | AnchorStyles.Right;
            logGroup.Controls.Add(_logBox);

            // ── 状态栏 ────────────────────────────────────────
            _statusBar = new Panel();
            _statusBar.SetBounds(16, 720, 908, 26);
            _statusBar.BackColor = Theme.PageBg;
            _statusBar.Anchor = AnchorStyles.Bottom | AnchorStyles.Left | AnchorStyles.Right;
            _statusBar.Paint += delegate(object s, PaintEventArgs e)
            {
                using (Pen pen = new Pen(Theme.Border))
                {
                    e.Graphics.DrawLine(pen, 0, 0, _statusBar.Width, 0);
                }
            };
            Controls.Add(_statusBar);

            _statusLabel = new Label();
            _statusLabel.SetBounds(2, 5, 624, 18);
            _statusLabel.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
            _statusLabel.Text = "就绪";
            _statusLabel.ForeColor = Theme.TextMuted;
            _statusLabel.Font = Theme.Ui(9F);
            _statusLabel.AutoEllipsis = true;
            _statusBar.Controls.Add(_statusLabel);

            _busyBar = new ProgressBar();
            _busyBar.Style = ProgressBarStyle.Marquee;
            _busyBar.MarqueeAnimationSpeed = 30;
            _busyBar.SetBounds(636, 7, 160, 12);
            _busyBar.Anchor = AnchorStyles.Top | AnchorStyles.Right;
            _busyBar.Visible = false;
            _statusBar.Controls.Add(_busyBar);

            _versionLabel = new Label();
            _versionLabel.SetBounds(806, 5, 100, 18);
            _versionLabel.Anchor = AnchorStyles.Top | AnchorStyles.Right;
            _versionLabel.TextAlign = ContentAlignment.MiddleRight;
            _versionLabel.ForeColor = Theme.TextMuted;
            _versionLabel.Font = Theme.Ui(8.5F);
            string ver = Program.ClientVersion;
            _versionLabel.Text = (ver.Length > 0 && ver != "0.0.0") ? "v" + ver : "";
            _statusBar.Controls.Add(_versionLabel);

            _pollTimer = new System.Windows.Forms.Timer();
            _pollTimer.Interval = 2000;
            _pollTimer.Tick += delegate { Poll(); };
        }

        /// <summary>画一个白色卡片：白底 + 1px 灰边 + 左上角标题。</summary>
        private Panel AddCard(string titleText, int x, int y, int width, int height)
        {
            Panel card = new Panel();
            card.BackColor = Theme.CardBg;
            card.SetBounds(x, y, width, height);
            card.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
            card.Paint += delegate(object s, PaintEventArgs e)
            {
                ControlPaint.DrawBorder(e.Graphics, card.ClientRectangle,
                    Theme.Border, ButtonBorderStyle.Solid);
            };

            Label title = new Label();
            title.Text = titleText;
            title.Font = Theme.UiBold(10F);
            title.ForeColor = Theme.TextPrimary;
            title.AutoSize = true;
            title.Location = new Point(16, 9);
            card.Controls.Add(title);

            Controls.Add(card);
            return card;
        }

        /// <summary>
        /// 加一个标签。宽度必须显式给足：WinForms 的 Label 不会自动让位，
        /// 宽度不够就直接盖住后面那个输入框。不要提供「默认宽度」的重载——
        /// 这些标签大多只有 3~4 个字，默认宽度反而更容易压到紧邻的控件。
        /// </summary>
        private static void AddLabel(Control parent, string text, int x, int y, int width)
        {
            Label label = new Label();
            label.Text = text;
            label.ForeColor = Theme.TextPrimary;
            label.Font = Theme.Ui(9F);
            label.SetBounds(x, y, width, 20);
            parent.Controls.Add(label);
        }

        private static TextBox AddBox(Control parent, int x, int y, int width)
        {
            TextBox box = new TextBox();
            // 单行 TextBox 的高度由字体决定（SetBounds 里的高度会被 WinForms
            // 按字体重算成 23），这里只关心 x / y / width；高度照常见值给 24。
            box.Font = Theme.Ui(9F);
            box.BorderStyle = BorderStyle.FixedSingle;
            box.SetBounds(x, y, width, 24);
            parent.Controls.Add(box);
            return box;
        }

        private Button AddButton(Control parent, string text, int x, int y, int width,
                                 EventHandler handler)
        {
            Button button = new Button();
            button.Text = text;
            button.SetBounds(x, y, width, 30);
            Theme.StyleSecondary(button);
            if (handler != null)
            {
                button.Click += handler;
            }
            parent.Controls.Add(button);
            return button;
        }

        private Button AddPrimaryButton(Control parent, string text, int x, int y, int width,
                                        EventHandler handler)
        {
            Button button = new Button();
            button.Text = text;
            button.SetBounds(x, y, width, 30);
            Theme.StylePrimary(button);
            if (handler != null)
            {
                button.Click += handler;
            }
            parent.Controls.Add(button);
            return button;
        }

        /// <summary>连接状态胶囊：同时更新圆点颜色与文字（两处颜色永远一致）。</summary>
        private void SetConnection(string text, Color color)
        {
            Ui(delegate
            {
                _connLabel.Text = text;
                _connLabel.ForeColor = color;
                if (_connDot != null)
                {
                    _connDot.DotColor = color;
                }
            });
        }

        /// <summary>登录进行中：状态栏走马灯 + 亮出「取消登录」。结束时收起。</summary>
        private void SetBusy(bool busy)
        {
            Ui(delegate
            {
                if (_busyBar != null)
                {
                    _busyBar.Visible = busy;
                }
                if (_cancelButton != null)
                {
                    _cancelButton.Visible = busy;
                }
            });
        }

        /// <summary>「取消登录」按钮：单平台走 CancelLogin，双平台走 EndDual。</summary>
        private void CancelActiveLogin(object sender, EventArgs e)
        {
            if (_dualId.Length > 0)
            {
                EndDual("已取消双平台登录", true);
                return;
            }
            if (_loginId.Length > 0)
            {
                CancelLogin(_loginPlatform, _loginId, "已取消登录");
                return;
            }
            SetBusy(false);
        }

        private void ClearLog(object sender, EventArgs e)
        {
            _logBox.Clear();
        }

        private void CopyLog(object sender, EventArgs e)
        {
            try
            {
                if (_logBox.TextLength > 0)
                {
                    Clipboard.SetText(_logBox.Text);
                }
            }
            catch (Exception)
            {
                MessageBox.Show(this, "剪贴板被其它程序占用，请稍后再试。", AppTitle);
            }
        }

        // ── 状态与日志 ────────────────────────────────────────
        private void Log(string message)
        {
            Ui(delegate
            {
                _logBox.AppendText(DateTime.Now.ToString("HH:mm:ss") + "  " + message
                                   + Environment.NewLine);
                _logBox.SelectionStart = _logBox.TextLength;
                _logBox.ScrollToCaret();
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

        /// <summary>在 UI 线程同步执行（回调线程要等结果才能回浏览器）；窗口关了返回 false。</summary>
        private bool UiSync(Action action)
        {
            if (IsDisposed)
            {
                return false;
            }
            if (!InvokeRequired)
            {
                action();
                return true;
            }
            try
            {
                Invoke(action);
                return true;
            }
            catch (ObjectDisposedException)
            {
                return false;
            }
            catch (InvalidOperationException)
            {
                return false;
            }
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
                    // 401 表示设备令牌被停用 / 删除 / 过期：继续拿着它只会让
                    // 每个按钮都失败，直接清掉本机凭据并提示重新配对。
                    // 配对本身没有令牌，它的 401 是「用户名或密码不对」，不能
                    // 当成令牌失效处理。
                    if (ex.Status == 401 && label != "配对")
                    {
                        HandleAuthFailure();
                        return;
                    }
                    // 登录会话在服务端已经不存在（重启 / 过期清理 / 已被取消）：
                    // 继续轮询只会每 2 秒报一次错，直接收尾让用户重新开始。
                    if ((ex.Status == 404 || ex.Status == 410) && IsLoginAction(label))
                    {
                        EndSession("登录会话已失效：" + ex.Message);
                        return;
                    }
                    SetStatus(label + " 失败：" + ex.Message);
                    if (label == "刷新平台")
                    {
                        SetConnection("连接失败", Theme.Danger);
                    }
                    if (label == "配对")
                    {
                        // 配对失败的状态码带着「下一步该做什么」，别浪费掉。
                        // 网络错误这类没有 hint 的也要弹出来：状态栏一闪而过，
                        // 用户点了「配对」却什么都没发生会以为按钮坏了。
                        string hint = PairHint(ex);
                        string text = ex.Message + (hint.Length > 0
                            ? Environment.NewLine + Environment.NewLine + hint : "");
                        Ui(delegate
                        {
                            MessageBox.Show(this, text, AppTitle,
                                MessageBoxButtons.OK, MessageBoxIcon.Warning);
                        });
                    }
                }
                catch (Exception ex)
                {
                    Log(label + " 出错：" + ex.Message);
                    SetStatus(label + " 出错：" + ex.Message);
                    if (label == "刷新平台")
                    {
                        SetConnection("连接失败", Theme.Danger);
                    }
                }
            });
        }

        /// <summary>哪些动作失败 404/410 时意味着「这次登录会话已经没了」。</summary>
        private static bool IsLoginAction(string label)
        {
            return label == "查询登录状态"
                || label == "提交回调"
                || label == "提交 Cookie"
                || label == "提交验证码"
                || label == "发送验证码";
        }

        /// <summary>
        /// 设备令牌失效：清掉本机保存的令牌，停止所有登录相关的后台动作，
        /// 并把界面恢复成「需要重新配对」的状态。
        /// </summary>
        private void HandleAuthFailure()
        {
            ForgetState();
            _loginId = "";
            _loginFlow = "";
            _sessionSeconds = 0;
            _pollErrors = 0;
            _bindPrompted = false;
            _shownQr = "";
            _shownUserCode = "";
            ResetDualLocal();
            StopListeners();
            Ui(delegate
            {
                _pollTimer.Stop();
                _platforms.Clear();
                _list.Items.Clear();
                _realmBox.Items.Clear();
                _startButton.Enabled = false;
                _startButton.Text = "开始登录";
                _modeBase = "";
                _modeLabel.Text = "";
                _pasteButton.Visible = false;
                _importButton.Visible = false;
                _localButton.Visible = false;
                _browserButton.Visible = false;
                _dualButton.Visible = false;
                _sessionSeconds = 0;
                QrForm.CloseCurrent();
                SetBusy(false);
                SetConnection("凭据已失效，请重新配对", Theme.Danger);
                _statusLabel.Text = "凭据已失效，请重新配对";
            });
        }

        /// <summary>
        /// 结束当前登录会话（超时 / 服务端会话丢失 / 连续断网）：停轮询、
        /// 收监听器与二维码窗口，并清掉会话标识。
        /// </summary>
        private void EndSession(string message)
        {
            StopListeners();
            _loginId = "";
            _loginFlow = "";
            _sessionSeconds = 0;
            _pollErrors = 0;
            _bindPrompted = false;
            _shownQr = "";
            _shownUserCode = "";
            Ui(delegate
            {
                _pollTimer.Stop();
                _pasteButton.Visible = false;
                _sessionSeconds = 0;
                _modeLabel.Text = _modeBase;
                QrForm.CloseCurrent();
                SetBusy(false);
                if (message.Length > 0)
                {
                    _statusLabel.Text = message;
                }
            });
        }

        /// <summary>
        /// 在后台取消服务端会话。取消失败（会话早已过期 / 404）不打扰用户，
        /// 也不要覆盖当前状态栏——它多半正在显示「已取消」或新会话的提示。
        /// </summary>
        private void CancelServerSession(string platform, string loginId)
        {
            if (loginId.Length == 0)
            {
                return;
            }
            ApiClient api = _api;
            if (api == null)
            {
                return;
            }
            ThreadPool.QueueUserWorkItem(delegate
            {
                try
                {
                    api.Cancel(platform, loginId);
                }
                catch (ApiException ex)
                {
                    if (ex.Status != 404 && ex.Status != 410 && ex.Status != 401)
                    {
                        Log("取消登录 失败：" + ex.Message);
                    }
                }
                catch (Exception ex)
                {
                    Log("取消登录 出错：" + ex.Message);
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
                    SetConnection("已保存凭据，正在校验…", Theme.TextMuted);
                    RefreshManifest(null, EventArgs.Empty);
                }
            }
            catch (Exception ex)
            {
                Log("读取本机状态失败：" + ex.Message);
            }
        }

        private void SaveState(string name)
        {
            try
            {
                Dictionary<string, object> state = new Dictionary<string, object>();
                state["server"] = _serverUrl;
                state["token"] = _token;
                state["name"] = (name ?? "").Trim();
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
                ApplyPairResult(outObj, name);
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
                ApplyPairResult(outObj, name);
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

        private void ApplyPairResult(Dictionary<string, object> outObj, string name)
        {
            _token = ApiClient.Str(outObj, "token");
            _api = new ApiClient(_serverUrl, _token);
            // 密码只在这一步用过：不落盘、不留在控件里。
            Ui(delegate
            {
                _passBox.Text = "";
                _codeBox.Text = "";
                SetConnection("配对成功，正在加载平台…", Theme.TextMuted);
            });
            SaveState(name);
            Log("配对成功，设备编号 " + ApiClient.Str(outObj, "id"));
            // 配对与刷新分开跑：manifest 拉取失败不该把「配对」报成失败
            // （令牌其实已经存好了），错误提示也应该走「刷新平台」那条路。
            Run("刷新平台", LoadManifest);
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
                _realmBox.Items.Clear();
                _startButton.Enabled = false;
                _startButton.Text = "开始登录";
                _modeBase = "";
                _modeLabel.Text = "";
                _pasteButton.Visible = false;
                _importButton.Visible = false;
                _localButton.Visible = false;
                _browserButton.Visible = false;
                _dualButton.Visible = false;
                QrForm.CloseCurrent();
                SetConnection("登录器版本过旧", Theme.Danger);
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
            Dictionary<string, object> manifest = _api.Manifest();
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
                info.CallbackMode = ApiClient.Str(callback, "mode");
                info.CallbackPath = ApiClient.Str(callback, "path");
                info.CallbackPathPrefix = ApiClient.Str(callback, "path_prefix");
                info.CallbackMethod = ApiClient.Str(callback, "method");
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
                Dictionary<string, object> local = ApiClient.Dict(item, "local_import");
                info.LocalImportEndpoint = ApiClient.Str(local, "endpoint");
                foreach (object fileRaw in ApiClient.Arr(local, "files"))
                {
                    Dictionary<string, object> file = fileRaw as Dictionary<string, object>;
                    if (file == null)
                    {
                        continue;
                    }
                    LocalFile entry = new LocalFile();
                    entry.Name = ApiClient.Str(file, "name");
                    entry.Path = ApiClient.Str(file, "path");
                    entry.Env = ApiClient.Str(file, "env");
                    entry.Subdir = ApiClient.Str(file, "subdir");
                    entry.Required = ApiClient.Bool(file, "required");
                    // `send: false` 的文件只当 DPAPI 的输入，不放进上传请求。
                    object sendValue;
                    entry.Send = !(file.TryGetValue("send", out sendValue)
                        && sendValue is bool && !(bool)sendValue);
                    if (entry.Name.Length > 0
                        && (entry.Path.Length > 0 || entry.Env.Length > 0))
                    {
                        info.LocalImportFiles.Add(entry);
                    }
                }
                // 机器绑定的 DPAPI 密钥（豆包的 Chromium Cookie 库）：客户端解出来
                // 后作为派生文件一起交上去，AES-GCM 与字段提取仍在服务端。
                foreach (object dpapiRaw in ApiClient.Arr(local, "dpapi"))
                {
                    Dictionary<string, object> dp = dpapiRaw as Dictionary<string, object>;
                    if (dp == null)
                    {
                        continue;
                    }
                    LocalDpapiKey key = new LocalDpapiKey();
                    key.File = ApiClient.Str(dp, "file");
                    key.KeyPath = ApiClient.Str(dp, "key_path");
                    key.Out = ApiClient.Str(dp, "out");
                    if (key.File.Length > 0 && key.Out.Length > 0)
                    {
                        info.LocalDpapi.Add(key);
                    }
                }
                // 官方客户端 Electron 原生绑定里的字段密钥（WorkBuddy）：客户端只
                // 负责在本机运行 exe 取 stdout，解密与密钥挑选仍在服务端。
                foreach (object exeRaw in ApiClient.Arr(local, "exe_key"))
                {
                    Dictionary<string, object> spec = exeRaw as Dictionary<string, object>;
                    if (spec == null)
                    {
                        continue;
                    }
                    LocalExeKey key = new LocalExeKey();
                    key.Name = ApiClient.Str(spec, "name");
                    key.Binding = ApiClient.Str(spec, "binding");
                    key.Env = ApiClient.Str(spec, "env");
                    foreach (object pathRaw in ApiClient.Arr(spec, "paths"))
                    {
                        string path = Convert.ToString(pathRaw).Trim();
                        if (path.Length > 0)
                        {
                            key.Paths.Add(path);
                        }
                    }
                    if (key.Name.Length > 0 && key.Binding.Length > 0
                        && key.Paths.Count > 0)
                    {
                        info.LocalExeKeys.Add(key);
                    }
                }
                Dictionary<string, object> browser = ApiClient.Dict(item, "browser");
                info.BrowserUrl = ApiClient.Str(browser, "url");
                foreach (object domainRaw in ApiClient.Arr(browser, "domains"))
                {
                    string domain = Convert.ToString(domainRaw).Trim();
                    if (domain.Length > 0)
                    {
                        info.BrowserDomains.Add(domain);
                    }
                }
                foreach (object nameRaw in ApiClient.Arr(browser, "names"))
                {
                    string cookieName = Convert.ToString(nameRaw).Trim();
                    if (cookieName.Length > 0)
                    {
                        info.BrowserNames.Add(cookieName);
                    }
                }
                foreach (object reqRaw in ApiClient.Arr(browser, "required"))
                {
                    string cookieName = Convert.ToString(reqRaw).Trim();
                    if (cookieName.Length > 0)
                    {
                        info.BrowserRequired.Add(cookieName);
                    }
                }
                Dictionary<string, object> dual = ApiClient.Dict(item, "dual_login");
                info.DualLoginLabel = ApiClient.Str(dual, "label");
                info.DualLoginEndpoint = ApiClient.Str(dual, "endpoint");
                foreach (object orderRaw in ApiClient.Arr(dual, "order"))
                {
                    string step = Convert.ToString(orderRaw).Trim();
                    if (step.Length > 0)
                    {
                        info.DualLoginOrder.Add(step);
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
                SetConnection("已连接 " + _serverUrl, Theme.Success);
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
                _modeBase = "";
                _modeLabel.Text = "";
                _pasteButton.Visible = false;
                _importButton.Visible = false;
                _localButton.Visible = false;
                _browserButton.Visible = false;
                _dualButton.Visible = false;
                return;
            }
            string realmValue = SelectedRealm(info);
            string flow = info.FlowFor(realmValue);
            _modeBase = FlowLabel(flow);
            _modeLabel.Text = _modeBase;
            _startButton.Enabled = flow != "unsupported";
            // 形态本身就是「导入」时（`cookie` / `key`），开始按钮直接改名，
            // 不必再点一次那个独立的导入按钮。
            bool importIsTheFlow = flow == "cookie" || flow == "key";
            _startButton.Text = importIsTheFlow ? "导入凭据" : "开始登录";
            // 有些平台**两条路都走得通**：既能网页登录（扫码、OAuth），也能手工
            // 导入凭据（DuMate 能贴 Cookie、DevEco 能贴 Token）。这时把导入按钮
            // 也亮出来——否则用户只有扫码这一条路，上游二维码过期了就没辙。
            _importButton.Visible = !importIsTheFlow && CanImport(info);
            // 「从本机导入」只在 manifest 给了 `local_import` 时出现。它读的是
            // **用户这台电脑**上的文件（DevEco 官方 CLI 的 token.enc），比让
            // 用户手抄 token 靠谱得多。
            _localButton.Visible = info.LocalImportFiles.Count > 0;
            // 「从浏览器登录」只在 manifest 给了 `browser` 时出现（域名 / 登录页
            // / 登录态 Cookie 名都由服务端下发）。
            _browserButton.Visible = info.HasBrowser;
            // 「一次验证码登录两个平台」只在 manifest 给了 `dual_login` 时出现。
            _dualButton.Visible = info.HasDualLogin;
            _dualButton.Text = info.HasDualLogin
                ? info.DualLoginLabel : "一次验证码登录两个平台";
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
            CancelDualForRestart();
            _pollTimer.Stop();
            QrForm.CloseCurrent();
            _loginId = "";
            _loginFlow = "";
            _shownQr = "";
            _shownUserCode = "";
            _bindPrompted = false;
            _sessionSeconds = 0;
            _pollErrors = 0;
            _modeLabel.Text = _modeBase;
            _pasteButton.Visible = false;
            CancelServerSession(previousPlatform, previousLoginId);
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
            // `web_paste`（Tabbit / Discovery / 豆包）同样是「打开登录页」起步，区别只在
            // 收尾：回调不是地址而是**整段 Cookie**，由用户在页面里复制后粘回来。
            // 传给 `mode` 的仍是 `qr`——这些适配器的 `mode` 只是路由统一签名的一部分。
            //
            // DevEco（`callback.mode == "client_chooses"`）先在本机占一个端口，
            // 再把端口号交给服务端写进授权页：浏览器登录完成后直接 POST 到用户
            // 电脑上，不必经面板中继改写华为页面。端口占不到就退回中继（不传
            // `callback_port`，服务端照旧绑端口 / 给中继入口）。
            int callbackPort = 0;
            if (info.ClientHostsCallback)
            {
                callbackPort = TryStartListener(info);
                if (callbackPort > 0)
                {
                    Log("本机接管回调端口 " + callbackPort);
                }
                else
                {
                    Log("本机没有可用回调端口，改用面板中继");
                }
            }
            int port = callbackPort;
            Run("开始登录", delegate
            {
                Dictionary<string, object> started;
                try
                {
                    started = _api.StartLogin(info.Name, realm, "qr", port);
                }
                catch (Exception)
                {
                    // 发起失败就别一直占着刚才那个回调端口。
                    if (info.ClientHostsCallback)
                    {
                        StopListeners();
                    }
                    throw;
                }
                ApplyStarted(info, realm, flow, started);
            });
        }

        // ── 双平台串行登录（一次验证码登录两个平台）────────────
        private void StartDualLogin(object sender, EventArgs e)
        {
            PlatformInfo info = SelectedPlatform();
            if (info == null || !info.HasDualLogin)
            {
                return;
            }
            if (_token.Length == 0)
            {
                MessageBox.Show(this, "先配对再登录", AppTitle);
                return;
            }
            string realm = SelectedRealm(info);
            // 先把单平台登录与上一次双平台登录收干净。
            string previousPlatform = _loginPlatform;
            string previousLoginId = _loginId;
            StopListeners();
            CancelServerSession(previousPlatform, previousLoginId);
            CancelDualForRestart();
            QrForm.CloseCurrent();
            _pollTimer.Stop();
            _loginPlatform = "";
            _loginId = "";
            _loginFlow = "";
            _shownQr = "";
            _shownUserCode = "";
            _bindPrompted = false;
            _sessionSeconds = 0;
            _pollErrors = 0;
            _modeBase = info.DualLoginLabel;
            Ui(delegate
            {
                _modeLabel.Text = _modeBase;
                _pasteButton.Visible = false;
                _statusLabel.Text = "正在发起双平台登录…";
            });
            Log("开始双平台登录：" + info.DualLoginLabel + "（" + info.Label + " 入口）");
            string endpoint = info.DualLoginEndpoint;
            string entry = info.Name;
            Run("双平台登录", delegate
            {
                Dictionary<string, object> started =
                    _api.DualLoginStart(endpoint, entry, realm, "qr");
                ApplyDualStarted(info, endpoint, started);
            });
        }

        private void ApplyDualStarted(PlatformInfo info, string endpoint,
                                      Dictionary<string, object> started)
        {
            string dualId = ApiClient.Str(started, "dual_id");
            if (dualId.Length == 0)
            {
                throw new ApiException("面板没有返回双平台登录会话", 0);
            }
            _dualId = dualId;
            _dualEndpoint = endpoint;
            _dualErrors = 0;
            _dualPolling = false;
            _dualShownPlatform = "";
            _dualShownLoginId = "";
            _pollTicks = 0;
            _sessionSeconds = ApiClient.Int(started, "expires_in", 1800);
            if (_sessionSeconds <= 0)
            {
                _sessionSeconds = 1800;
            }
            _sessionStarted = DateTime.UtcNow;
            _modeBase = info.DualLoginLabel;
            Ui(delegate
            {
                _modeLabel.Text = _modeBase;
                UpdateCountdown();
                _pollTimer.Start();
            });
            HandleDualPayload(started);
            SetBusy(true);
        }

        private void HandleDualPayload(Dictionary<string, object> payload)
        {
            string dualId = ApiClient.Str(payload, "dual_id");
            if (dualId.Length == 0 || dualId != _dualId)
            {
                return;
            }
            string status = ApiClient.Str(payload, "status");
            string message = ApiClient.Str(payload, "message");
            if (status == "pending")
            {
                Dictionary<string, object> current = ApiClient.Dict(payload, "current");
                string platform = ApiClient.Str(current, "platform");
                string label = ApiClient.Str(current, "label");
                string loginId = ApiClient.Str(current, "login_id");
                string url = ApiClient.Str(current, "url");
                string callbackUrl = ApiClient.Str(current, "callback_url");
                if (platform.Length > 0 && url.Length > 0
                    && (platform != _dualShownPlatform || loginId != _dualShownLoginId))
                {
                    if (url.StartsWith("/", StringComparison.Ordinal))
                    {
                        url = _serverUrl + url;
                    }
                    try
                    {
                        if (_dualBrowser == null)
                        {
                            // 第一个平台：新建隔离 profile，保留窗口与 profile 到
                            // 第二个平台完成；同时开 about:blank 锚点标签。
                            _dualBrowser = BrowserSession.LaunchIsolated(
                                url, true, true, delegate { return _dualId != dualId; });
                        }
                        else
                        {
                            // 第二个平台：复用同一 profile，在保留第一个窗口的
                            // 前提下再开一个隔离窗口（同样带 about:blank 锚点）。
                            _dualBrowser.OpenWindow(url, true);
                        }
                    }
                    catch (Exception ex)
                    {
                        Log("打开隔离授权窗口失败：" + ex.Message);
                        EndDual("打开隔离登录窗口失败：" + ex.Message, true);
                        return;
                    }
                    _dualShownPlatform = platform;
                    _dualShownLoginId = loginId;
                    Log("已打开隔离授权窗口：" + (label.Length > 0 ? label : platform));
                }
                if (callbackUrl.Length > 0 && loginId.Length > 0)
                {
                    EnsureDualListener(dualId, platform, loginId, callbackUrl);
                }
                if (message.Length > 0)
                {
                    SetStatus(message);
                }
                else if (label.Length > 0)
                {
                    SetStatus("请在隔离窗口中完成授权：" + label);
                }
                return;
            }
            FinishDual(payload);
        }

        private void EnsureDualListener(string dualId, string platform, string loginId,
                                        string callbackUrl)
        {
            Uri parsed;
            if (!Uri.TryCreate(callbackUrl, UriKind.Absolute, out parsed) || parsed.Port <= 0)
            {
                return;
            }
            // 已经在监听同一个端口时不要重复起（poll 每 2 秒回来一次）。
            foreach (CallbackServer existing in _dualListeners)
            {
                if (existing.Port == parsed.Port)
                {
                    return;
                }
            }
            string path = parsed.AbsolutePath;
            if (path.Length == 0 || path == "/")
            {
                foreach (PlatformInfo info in _platforms)
                {
                    if (info.Name == platform && info.CallbackPath.Length > 0)
                    {
                        path = info.CallbackPath;
                        break;
                    }
                }
            }
            try
            {
                CallbackServer server = new CallbackServer(parsed.Port, path, "");
                server.Responder = delegate(CallbackHit hit)
                {
                    return OnDualCallback(dualId, platform, loginId, hit);
                };
                server.Start();
                _dualListeners.Add(server);
                Log("本机监听回调端口 " + server.Port);
            }
            catch (Exception ex)
            {
                Log("本机回调端口不可用：" + ex.Message);
                SetStatus("本机回调端口不可用：" + ex.Message);
            }
        }

        /// <summary>
        /// 同步处理一次本机回调：把地址交给面板，返回需要让浏览器继续跳转的
        /// 目标（空串表示回 200 并结束监听）。日志只写状态，不写完整回调 URL
        /// （里面带授权码 / secret）。
        /// </summary>
        private string OnDualCallback(string dualId, string platform, string loginId,
                                      CallbackHit hit)
        {
            if (dualId != _dualId)
            {
                return "";
            }
            Log("收到本机回调：" + platform);
            SetStatus("正在把回调交给面板…");
            string endpoint = _dualEndpoint;
            ApiClient api = _api;
            if (api == null)
            {
                return "";
            }
            Dictionary<string, object> outObj;
            try
            {
                outObj = api.DualLoginCallback(
                    endpoint, dualId, platform, loginId, hit.Url, hit.Body);
            }
            catch (ApiException ex)
            {
                if (ex.Status == 401)
                {
                    Log("提交双平台回调 失败：" + ex.Message);
                    Ui(delegate { HandleAuthFailure(); });
                    return "";
                }
                if (ex.Status == 404 || ex.Status == 410)
                {
                    Ui(delegate { EndDual("双平台登录会话已失效：" + ex.Message, false); });
                    return "";
                }
                Log("提交双平台回调 失败：" + ex.Message);
                SetStatus("提交双平台回调 失败：" + ex.Message);
                return "";
            }
            catch (Exception ex)
            {
                Log("提交双平台回调 出错：" + ex.Message);
                return "";
            }
            if (dualId != _dualId)
            {
                return "";
            }
            string redirect = ApiClient.Str(outObj, "browser_redirect");
            UiSync(delegate
            {
                if (dualId == _dualId)
                {
                    HandleDualPayload(outObj);
                }
            });
            return redirect;
        }

        private void FinishDual(Dictionary<string, object> payload)
        {
            string status = ApiClient.Str(payload, "status");
            string message = ApiClient.Str(payload, "message");
            foreach (object raw in ApiClient.Arr(payload, "platforms"))
            {
                Dictionary<string, object> item = raw as Dictionary<string, object>;
                if (item == null)
                {
                    continue;
                }
                string label = ApiClient.Str(item, "label");
                string pstatus = ApiClient.Str(item, "status");
                string pmsg = ApiClient.Str(item, "message");
                if (pstatus == "success")
                {
                    Log("双平台登录：" + label + " 登录成功");
                }
                else if (pstatus == "exists")
                {
                    Log("双平台登录：" + label + " "
                        + (pmsg.Length > 0 ? pmsg : "已有同身份账号记录，未覆盖已存在账号"));
                }
                else if (pstatus == "failed" || pstatus == "timeout"
                         || pstatus == "cancelled")
                {
                    Log("双平台登录：" + label + " 未完成（" + pstatus + "）"
                        + (pmsg.Length > 0 ? "：" + pmsg : ""));
                }
            }
            string finalText = message;
            if (finalText.Length == 0)
            {
                finalText = status == "success" ? "两个平台均已登录" : "双平台登录已结束";
            }
            EndDual(finalText, false);
        }

        private void PollDual()
        {
            if (_dualId.Length == 0 || _dualPolling)
            {
                return;
            }
            if (_sessionSeconds > 0 && RemainingSeconds() <= 0)
            {
                string message = "双平台登录会话已超时，请重新开始";
                Log(message);
                EndDual(message, true);
                return;
            }
            UpdateCountdown();
            string dualId = _dualId;
            string endpoint = _dualEndpoint;
            _dualPolling = true;
            Run("查询双平台登录状态", delegate
            {
                try
                {
                    Dictionary<string, object> outObj =
                        _api.DualLoginPoll(endpoint, dualId);
                    if (dualId != _dualId)
                    {
                        return;
                    }
                    _dualErrors = 0;
                    HandleDualPayload(outObj);
                }
                catch (ApiException ex)
                {
                    if (dualId != _dualId)
                    {
                        return;
                    }
                    if (ex.Status == 401)
                    {
                        Log("查询双平台登录状态 失败：" + ex.Message);
                        HandleAuthFailure();
                        return;
                    }
                    if (ex.Status == 404 || ex.Status == 410)
                    {
                        Log("查询双平台登录状态 失败：" + ex.Message);
                        EndDual("双平台登录会话已失效：" + ex.Message, false);
                        return;
                    }
                    HandleDualPollFailure(ex.Message, dualId);
                }
                catch (Exception ex)
                {
                    if (dualId == _dualId)
                    {
                        HandleDualPollFailure(ex.Message, dualId);
                    }
                }
                finally
                {
                    _dualPolling = false;
                }
            });
        }

        private void HandleDualPollFailure(string message, string dualId)
        {
            if (dualId != _dualId)
            {
                return;
            }
            _dualErrors += 1;
            if (_dualErrors <= 2 || _dualErrors % 10 == 0)
            {
                Log("查询双平台登录状态 失败：" + message
                    + "（连续第 " + _dualErrors + " 次）");
                SetStatus("查询双平台登录状态 失败：" + message);
            }
            if (_dualErrors >= 15)
            {
                string text = "与面板的连接中断，请检查网络后重新开始登录";
                Log(text);
                EndDual(text, true);
            }
        }

        private void EndDual(string message, bool cancelServer)
        {
            string dualId = _dualId;
            string endpoint = _dualEndpoint;
            ResetDualLocal();
            _sessionSeconds = 0;
            _pollErrors = 0;
            if (cancelServer && dualId.Length > 0)
            {
                CancelDualServer(endpoint, dualId);
            }
            if (message.Length > 0)
            {
                Log(message);
                SetStatus(message);
            }
            Ui(delegate
            {
                if (_loginId.Length == 0)
                {
                    _pollTimer.Stop();
                }
                _modeLabel.Text = _modeBase;
                _sessionSeconds = 0;
                SetBusy(false);
            });
        }

        private void ResetDualLocal()
        {
            StopDualListeners();
            CleanupDualBrowser();
            _dualId = "";
            _dualEndpoint = "";
            _dualShownPlatform = "";
            _dualShownLoginId = "";
            _dualErrors = 0;
        }

        private void CancelDualForRestart()
        {
            string dualId = _dualId;
            string endpoint = _dualEndpoint;
            ResetDualLocal();
            if (dualId.Length > 0)
            {
                CancelDualServer(endpoint, dualId);
            }
        }

        private void CancelDualServer(string endpoint, string dualId)
        {
            if (dualId.Length == 0)
            {
                return;
            }
            ApiClient api = _api;
            if (api == null)
            {
                return;
            }
            ThreadPool.QueueUserWorkItem(delegate
            {
                try
                {
                    api.DualLoginCancel(endpoint, dualId);
                }
                catch (ApiException ex)
                {
                    if (ex.Status != 404 && ex.Status != 410 && ex.Status != 401)
                    {
                        Log("取消双平台登录 失败：" + ex.Message);
                    }
                }
                catch (Exception ex)
                {
                    Log("取消双平台登录 出错：" + ex.Message);
                }
            });
        }

        private void StopDualListeners()
        {
            foreach (CallbackServer server in _dualListeners)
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
            _dualListeners.Clear();
        }

        private void CleanupDualBrowser()
        {
            BrowserSession browser = _dualBrowser;
            _dualBrowser = null;
            if (browser == null)
            {
                return;
            }
            try
            {
                browser.Close();
            }
            catch (Exception)
            {
                // 忽略。
            }
            try
            {
                browser.RemoveProfile();
            }
            catch (Exception)
            {
                // 忽略。
            }
        }

        /// <summary>
        /// 在用户本机占一个空闲端口（端口由内核分配），返回真正拿到的端口。
        /// 失败返回 0，由调用方退回「面板中继」。
        /// </summary>
        private int TryStartListener(PlatformInfo info)
        {
            StopListeners();
            try
            {
                CallbackServer server = new CallbackServer(0, info.CallbackPath,
                                                           info.CallbackPathPrefix);
                server.Hit += OnCallbackHit;
                server.Start();
                _listeners.Add(server);
                return server.Port;
            }
            catch (Exception ex)
            {
                Log("占回调端口失败（" + ex.Message + "）");
                StopListeners();
                return 0;
            }
        }

        private void ApplyStarted(PlatformInfo info, string realm, string flow,
                                  Dictionary<string, object> started)
        {
            _loginPlatform = info.Name;
            _loginId = ApiClient.Str(started, "login_id");
            _loginFlow = flow;
            _pollTicks = 0;
            _pollErrors = 0;
            _bindPrompted = false;
            _shownQr = "";
            _shownUserCode = "";
            // 服务端给的 `expires_in` 才是这次会话的真实寿命：扫码 5 分钟、
            // 设备码 10 分钟、OAuth 15 分钟各不相同。拿不到就按 15 分钟保底。
            _sessionSeconds = ApiClient.Int(started, "expires_in", 900);
            if (_sessionSeconds <= 0)
            {
                _sessionSeconds = 900;
            }
            _sessionStarted = DateTime.UtcNow;
            _modeBase = FlowLabel(flow);
            // 服务端认了 `callback_port` 才会回 `client_hosted`。老服务端不认识
            // 这个字段时会照旧给中继入口——那刚才占的端口就没人会用，收掉它，
            // 状态提示也按中继那条路走（轮询照样能拿到结果）。
            bool clientHosted = ApiClient.Bool(started, "client_hosted");
            if (info.ClientHostsCallback && !clientHosted)
            {
                StopListeners();
            }

            // 监听器只在「服务端指定端口」的形态下由这里拉起：
            //   · `client_loopback` —— 服务端给 `callback_url`（随机端口），或
            //     manifest 给了固定端口白名单（AutoClaw），客户端逐个占；
            //   · `client_chooses`  —— 端口已经在 `StartLogin` 里占好了
            //     （服务端照着它写授权页），这里不能再重开一个：重开会换端口，
            //     授权页指向的那个端口就没人监听了。
            if (flow == "client_loopback" && !info.ClientHostsCallback)
            {
                string callbackUrl = ApiClient.Str(started, "callback_url");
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
                StartListeners(ports, info);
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
                else if (url.Length > 0 && !(flow == "web_paste" && info.HasBrowser))
                {
                    // 网页登录类平台（manifest 给了 `browser`）不打开用户的默认
                    // 浏览器：要打开的是**独立临时配置**的窗口，登录器才读得到
                    // Cookie（下面的 `CaptureBrowserCookie`）。默认浏览器里的
                    // 登录态读不到——那正是「粘贴 Cookie」存在的原因。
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
                if (clientHosted && _listeners.Count > 0)
                {
                    // 端口由登录器自己占着（DevEco）：浏览器直接 POST 到本机。
                    // 不要露「粘贴回调」——它的回调是表单 POST，地址栏里
                    // 根本没有可粘贴的东西。
                    _pasteButton.Visible = false;
                    SetStatus("在浏览器里完成华为账号登录，登录器会在本机接住回调");
                }
                else if (flow == "client_loopback")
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
                    SetStatus(info.HasBrowser
                        ? "正在打开独立浏览器窗口：登录完成后会自动读取 Cookie"
                        : "登录后把网页 Cookie 粘回来（点「粘贴 Cookie」）");
                }
                else
                {
                    SetStatus("按页面提示完成登录，登录器会自动轮询结果");
                }
                _pollTimer.Start();
                UpdateCountdown();
                if (flow == "web_paste" && info.HasBrowser)
                {
                    CaptureBrowserCookie(info, url);
                }
            });
            Log("登录已发起（" + info.Label + "），会话 " + _loginId);
            SetBusy(true);
        }

        private void ShowDeviceCode(string userCode, string url)
        {
            Ui(delegate
            {
                // 复制到剪贴板：设备码只有八位左右，手抄容易抄错一个字符，
                // 而抄错了服务端只会一直等不到授权。先复制再弹窗，用户看到
                // 弹窗时剪贴板里已经有了。
                bool copied = false;
                try
                {
                    Clipboard.SetText(userCode);
                    copied = true;
                }
                catch (Exception)
                {
                    // 剪贴板被别的程序占着：用户还能手抄。
                }
                string text = "在打开的页面上输入这串设备码："
                    + (copied ? "（已复制到剪贴板）" : "（请手动抄写）")
                    + Environment.NewLine + Environment.NewLine + userCode;
                if (url.Length > 0)
                {
                    text += Environment.NewLine + Environment.NewLine + url;
                }
                text += Environment.NewLine + Environment.NewLine
                    + "登录器会自动轮询结果。";
                MessageBox.Show(this, text, AppTitle, MessageBoxButtons.OK,
                    MessageBoxIcon.Information);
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
                try
                {
                    _api.SendCode(platform, loginId, phone);
                }
                catch (ApiException ex)
                {
                    Log("发送验证码 失败：" + ex.Message);
                    if (ex.Status == 401)
                    {
                        HandleAuthFailure();
                        return;
                    }
                    if (ex.Status == 404 || ex.Status == 410)
                    {
                        EndSession("登录会话已失效：" + ex.Message);
                        return;
                    }
                    SetStatus("发送验证码 失败：" + ex.Message);
                    // 手机号填错 / 上游拒发时让用户能改号重来：解除「只提示
                    // 一次」的闸门，下一次 poll 会重新弹手机号输入框。
                    Ui(delegate
                    {
                        if (_loginId != loginId)
                        {
                            return;
                        }
                        MessageBox.Show(this, ex.Message, AppTitle, MessageBoxButtons.OK,
                            MessageBoxIcon.Warning);
                        _bindPrompted = false;
                    });
                    return;
                }
                Log("验证码已发送");
                Ui(delegate
                {
                    if (_loginId != loginId)
                    {
                        return;
                    }
                    AskBindCode(platform, loginId);
                });
            });
        }

        /// <summary>绑定手机号流程里的输码步骤；验证码不对可以原地重输，不必从头扫码。</summary>
        private void AskBindCode(string platform, string loginId)
        {
            if (_loginId != loginId)
            {
                return;
            }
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
                Dictionary<string, object> outObj;
                try
                {
                    outObj = _api.SubmitCode(platform, loginId, code);
                }
                catch (ApiException ex)
                {
                    Log("提交验证码 失败：" + ex.Message);
                    if (ex.Status == 401)
                    {
                        HandleAuthFailure();
                        return;
                    }
                    if (ex.Status == 404 || ex.Status == 410)
                    {
                        EndSession("登录会话已失效：" + ex.Message);
                        return;
                    }
                    SetStatus("提交验证码 失败：" + ex.Message);
                    // 验证码输错不该把整次登录判死：提示原因后回到输码框。
                    Ui(delegate
                    {
                        if (_loginId != loginId)
                        {
                            return;
                        }
                        MessageBox.Show(this, ex.Message, AppTitle, MessageBoxButtons.OK,
                            MessageBoxIcon.Warning);
                        AskBindCode(platform, loginId);
                    });
                    return;
                }
                HandleLoginPayload(outObj);
            });
        }

        /// <summary>用户中途放弃：停轮询、收起按钮，并把服务端会话一起取消。</summary>
        private void CancelLogin(string platform, string loginId, string message)
        {
            Ui(delegate
            {
                _pollTimer.Stop();
                _pasteButton.Visible = false;
                _sessionSeconds = 0;
                _pollErrors = 0;
                _modeLabel.Text = _modeBase;
                QrForm.CloseCurrent();
                SetBusy(false);
            });
            _loginId = "";
            _loginFlow = "";
            SetStatus(message);
            // 服务端那边的会话也要取消：它一直占着一个待处理的登录会话，
            // 而并发上限有限，白占着会让别人登不上。
            CancelServerSession(platform, loginId);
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
                if (loginId.Length == 0)
                {
                    throw new ApiException("面板没有返回登录会话", 0);
                }
                // 先把会话记下来：后面的发送 / 提交失败都要能取消它，取消按钮
                // 与 401 处理也才有东西可清。
                _loginPlatform = info.Name;
                _loginId = loginId;
                _loginFlow = "sms";
                _modeBase = FlowLabel("sms");
                Ui(delegate
                {
                    _modeLabel.Text = _modeBase;
                    _pasteButton.Visible = false;
                });
                SetBusy(true);
                try
                {
                    _api.SendCode(info.Name, loginId, phone);
                }
                catch (ApiException ex)
                {
                    Log("发送验证码 失败：" + ex.Message);
                    if (ex.Status == 401)
                    {
                        HandleAuthFailure();
                        return;
                    }
                    if (ex.Status != 404 && ex.Status != 410)
                    {
                        SetStatus("发送验证码 失败：" + ex.Message);
                    }
                    EndSession("发送验证码失败：" + ex.Message);
                    CancelServerSession(info.Name, loginId);
                    Ui(delegate
                    {
                        MessageBox.Show(this, ex.Message, AppTitle, MessageBoxButtons.OK,
                            MessageBoxIcon.Warning);
                    });
                    return;
                }
                Log("验证码已发送");
                // 收码要在 UI 线程上弹窗，提交又回到后台线程。
                Ui(delegate
                {
                    if (_loginId != loginId)
                    {
                        return;
                    }
                    AskSmsCode(info, loginId);
                });
            });
        }

        /// <summary>短信登录的输码步骤；验证码不对可以原地重输，不必重新发短信。</summary>
        private void AskSmsCode(PlatformInfo info, string loginId)
        {
            if (_loginId != loginId)
            {
                return;
            }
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
                Dictionary<string, object> outObj;
                try
                {
                    outObj = _api.SubmitCode(info.Name, loginId, code);
                }
                catch (ApiException ex)
                {
                    Log("提交验证码 失败：" + ex.Message);
                    if (ex.Status == 401)
                    {
                        HandleAuthFailure();
                        return;
                    }
                    if (ex.Status == 404 || ex.Status == 410)
                    {
                        EndSession("登录会话已失效：" + ex.Message);
                        return;
                    }
                    SetStatus("提交验证码 失败：" + ex.Message);
                    Ui(delegate
                    {
                        if (_loginId != loginId)
                        {
                            return;
                        }
                        MessageBox.Show(this, ex.Message, AppTitle, MessageBoxButtons.OK,
                            MessageBoxIcon.Warning);
                        AskSmsCode(info, loginId);
                    });
                    return;
                }
                HandleLoginPayload(outObj);
            });
        }

        private void StartListeners(List<int> ports, PlatformInfo info)
        {
            StopListeners();
            string path = info == null ? "" : info.CallbackPath;
            string prefix = info == null ? "" : info.CallbackPathPrefix;
            foreach (int port in ports)
            {
                try
                {
                    CallbackServer server = new CallbackServer(port, path, prefix);
                    server.Hit += OnCallbackHit;
                    server.Start();
                    _listeners.Add(server);
                    Log("本机监听回调端口 " + server.Port);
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
            // `web_paste`（Tabbit / Discovery / 豆包）要的是**整段 Cookie**，不是地址；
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

        /// <summary>「从浏览器登录」按钮：调起本机浏览器，读到 Cookie 后提交。</summary>
        private void BrowserLogin(object sender, EventArgs e)
        {
            PlatformInfo info = SelectedPlatform();
            if (info == null || !info.HasBrowser)
            {
                return;
            }
            CaptureBrowserCookie(info, "");
        }

        /// <summary>
        /// 调起**独立临时配置**的浏览器窗口登录，读 Cookie 后提交。
        ///
        /// `startUrl` 优先：`login/start` 给的页面带会话参数（tabbit 的
        /// `oauth/login` 就是这种）；为空时用 manifest 里的登录页。
        ///
        /// 提交方式按当前形态决定：
        ///   · 正在 `web_paste` 会话里 → `SubmitCallback`（服务端把整段 Cookie
        ///     当成「回调」校验并入库，错误文案更具体）；
        ///   · 其它（`cookie` 形态 / 扫码平台另走一路）→ `Import`，与手工粘贴
        ///     同一条路。
        /// </summary>
        private void CaptureBrowserCookie(PlatformInfo info, string startUrl)
        {
            if (_token.Length == 0)
            {
                MessageBox.Show(this, "先配对再登录", AppTitle);
                return;
            }
            string url = startUrl.Length > 0 ? startUrl : info.BrowserUrl;
            bool bySession = _loginPlatform == info.Name && _loginFlow == "web_paste"
                && _loginId.Length > 0;
            if (!bySession && !CanImport(info))
            {
                SetStatus("先点「开始登录」，再在这个窗口里完成登录");
                return;
            }
            string cookie;
            try
            {
                cookie = BrowserCookieForm.Ask(this, info.Label + " · 浏览器登录",
                                               url, info.BrowserDomains,
                                               info.BrowserNames,
                                               info.BrowserRequired);
            }
            catch (Exception ex)
            {
                SetStatus("打开浏览器失败：" + ex.Message);
                Log("打开浏览器失败：" + ex.Message);
                return;
            }
            if (string.IsNullOrEmpty(cookie))
            {
                SetStatus("没有读取浏览器 Cookie，可以改用「粘贴 Cookie」");
                return;
            }
            SetStatus("已读取浏览器 Cookie，正在提交…");
            Log("已从浏览器读取 Cookie（" + info.Label + "）");
            string platform = info.Name;
            if (bySession)
            {
                string loginId = _loginId;
                Run("提交 Cookie", delegate
                {
                    HandleLoginPayload(_api.SubmitCallback(platform, loginId, cookie, ""));
                });
                return;
            }
            Dictionary<string, object> account = new Dictionary<string, object>();
            account["cookie"] = cookie;
            Run("导入账号", delegate
            {
                Dictionary<string, object> outObj = _api.Import(platform, account);
                Dictionary<string, object> imported = ApiClient.Dict(outObj, "imported");
                string uid = ApiClient.Str(imported, "uid");
                SetStatus("已导入" + (uid.Length > 0 ? "：" + Mask(uid) : ""));
                Log("导入成功（" + info.Label + "，浏览器 Cookie）");
            });
        }

        private void Poll()
        {
            if (_dualId.Length > 0)
            {
                PollDual();
                return;
            }
            if (_loginId.Length == 0 || _polling)
            {
                return;
            }
            _pollTicks += 1;
            // 会话寿命由 `expires_in` 决定（Cline 5 分钟 / Kilo 10 分钟 /
            // OAuth 15 分钟）。只数 tick 的话，界面会一直说「等待中」而服务端
            // 其实早就过期了；这里到点就停，并告诉用户具体等了多久。
            if (_sessionSeconds > 0 && RemainingSeconds() <= 0)
            {
                int minutes = Math.Max(1, _sessionSeconds / 60);
                string message = "登录会话已超时（约 " + minutes + " 分钟），请重新开始";
                Log(message);
                EndSession(message);
                return;
            }
            // 老服务端 / 平台没给 `expires_in` 时的保底：15 分钟。
            if (_sessionSeconds <= 0 && _pollTicks > 450)
            {
                string message = "登录会话超时，请重新开始";
                Log(message);
                EndSession(message);
                return;
            }
            UpdateCountdown();
            string platform = _loginPlatform;
            string loginId = _loginId;
            _polling = true;
            Run("查询登录状态", delegate
            {
                try
                {
                    Dictionary<string, object> outObj = _api.Poll(platform, loginId);
                    _pollErrors = 0;
                    HandleLoginPayload(outObj);
                }
                catch (ApiException ex)
                {
                    HandlePollError(ex);
                }
                catch (Exception ex)
                {
                    HandlePollFailure(ex.Message);
                }
                finally
                {
                    _polling = false;
                }
            });
        }

        /// <summary>轮询返回的业务错误：401 / 404 / 410 直接收尾，其余按连续失败计数。</summary>
        private void HandlePollError(ApiException ex)
        {
            if (ex.Status == 401)
            {
                Log("查询登录状态 失败：" + ex.Message);
                HandleAuthFailure();
                return;
            }
            if (ex.Status == 404 || ex.Status == 410)
            {
                Log("查询登录状态 失败：" + ex.Message);
                EndSession("登录会话已失效：" + ex.Message);
                return;
            }
            HandlePollFailure(ex.Message);
        }

        private void HandlePollFailure(string message)
        {
            _pollErrors += 1;
            // 偶发断网不刷屏：前两次照常提示，之后每 10 次提醒一次，用户仍能
            // 从日志里看出「还在重试」。
            if (_pollErrors <= 2 || _pollErrors % 10 == 0)
            {
                Log("查询登录状态 失败：" + message
                    + "（连续第 " + _pollErrors + " 次）");
                SetStatus("查询登录状态 失败：" + message);
            }
            if (_pollErrors >= 15)
            {
                string text = "与面板的连接中断，请检查网络后重新开始登录";
                Log(text);
                EndSession(text);
            }
        }

        /// <summary>这次登录会话还剩几秒（0 = 已经到点）。</summary>
        private int RemainingSeconds()
        {
            if (_sessionSeconds <= 0)
            {
                return 0;
            }
            double elapsed = (DateTime.UtcNow - _sessionStarted).TotalSeconds;
            int left = (int)Math.Ceiling(_sessionSeconds - elapsed);
            return left > 0 ? left : 0;
        }

        /// <summary>
        /// 把剩余时间写在形态提示后面（「扫码 · 剩余 04:12」）。
        ///
        /// 为什么不写状态栏：状态栏是服务端消息的地盘（「请填写手机号」之类），
        /// 倒计时每 2 秒盖一次，用户就永远看不到提示了。形态提示平时是静态的，
        /// 追加一段不会打架，登录结束时再还原成底稿。
        /// </summary>
        private void UpdateCountdown()
        {
            if (_sessionSeconds <= 0)
            {
                _modeLabel.Text = _modeBase;
                return;
            }
            int left = RemainingSeconds();
            _modeLabel.Text = _modeBase + " · 剩余 "
                + (left / 60).ToString("00") + ":" + (left % 60).ToString("00");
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
                _loginId = "";
                _loginFlow = "";
                _sessionSeconds = 0;
                _pollErrors = 0;
                _shownQr = "";
                _shownUserCode = "";
                _bindPrompted = false;
                Ui(delegate
                {
                    _pollTimer.Stop();
                    _pasteButton.Visible = false;
                    _startButton.Enabled = true;
                    _sessionSeconds = 0;
                    _modeLabel.Text = _modeBase;
                    QrForm.CloseCurrent();
                    SetBusy(false);
                });
                return;
            }
            if (status == "error" || status == "expired")
            {
                StopListeners();
                string text = message.Length > 0 ? message : "登录失败，请重新开始";
                SetStatus(text);
                Log(text);
                _loginId = "";
                _loginFlow = "";
                _sessionSeconds = 0;
                _pollErrors = 0;
                _shownQr = "";
                _shownUserCode = "";
                _bindPrompted = false;
                Ui(delegate
                {
                    _pollTimer.Stop();
                    _pasteButton.Visible = false;
                    _sessionSeconds = 0;
                    _modeLabel.Text = _modeBase;
                    QrForm.CloseCurrent();
                    SetBusy(false);
                });
                return;
            }
            if (status == "needs_bind")
            {
                // 微信扫码成功但没绑手机号：继续轮询是没用的，必须走「发码 + 输码」。
                // 面板里也是这条路径（`platforms/loomy/login.py` 的 send_code 会
                // 按 `needs_bind` 切到 `bind/sendMsg`）。
                //
                // 只弹一次：`poll` 每 2 秒回来一次，状态一直是 `needs_bind`，
                // 不加这个闸门就会每 2 秒弹一个手机号输入框。发送失败时会把这个
                // 闸门放开，让用户能改号重试。
                if (!_bindPrompted)
                {
                    SetStatus("需要绑定手机号才能完成登录");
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

        /// <summary>
        /// 从**用户这台电脑**读取 manifest 指定的凭据文件，交给服务端解密导入。
        ///
        /// 为什么不让客户端自己解：DevEco 官方 CLI 把 jwtToken 存成 AES-256-GCM
        /// 信封（`token.enc` + `token.dek` + `keys/kek-vN.bin`）。客户端的加密
        /// 知识必须是零——信封换版本时只发服务端，不必重发一个 exe。这里只做
        /// 「按路径读成 base64」，字段含义、解密、换发 accessToken 全在适配器里。
        /// </summary>
        private void ImportFromLocal(object sender, EventArgs e)
        {
            PlatformInfo info = SelectedPlatform();
            if (info == null || info.LocalImportFiles.Count == 0)
            {
                return;
            }
            if (_token.Length == 0)
            {
                MessageBox.Show(this, "先配对再导入", AppTitle);
                return;
            }
            List<object> files = new List<object>();
            string endpoint = info.LocalImportEndpoint;
            // 同一个文件名可能有多处候选（CLI 与插件各存一份、kek-v1..v3 里只有
            // 一份是真的）。全部读上来交给服务端试，客户端不判断「哪份才对」。
            HashSet<string> seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            List<string> found = new List<string>();
            List<string> missing = new List<string>();
            HashSet<string> missingSeen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            // 按名字保留原始字节：`send: false` 的文件不上传，但要给 DPAPI 当输入。
            Dictionary<string, List<byte[]>> byName =
                new Dictionary<string, List<byte[]>>(StringComparer.OrdinalIgnoreCase);
            foreach (LocalFile entry in info.LocalImportFiles)
            {
                List<string> paths = ResolveLocalPaths(entry);
                if (paths.Count == 0)
                {
                    string label = LocalFileLabel(entry);
                    if (label.Length > 0 && missingSeen.Add(label))
                    {
                        missing.Add(label);
                    }
                    continue;
                }
                foreach (string path in paths)
                {
                    byte[] data;
                    try
                    {
                        data = ReadLocalFile(path);
                    }
                    catch (Exception ex)
                    {
                        Log("读取 " + path + " 失败：" + ex.Message);
                        if (missingSeen.Add(path))
                        {
                            missing.Add(path);
                        }
                        continue;
                    }
                    if (data.Length > MaxLocalFileBytes)
                    {
                        // 通配符可能扫到日志 / 数据库这类大文件；凭据文件都是小 JSON。
                        Log("跳过过大的文件（" + data.Length + " 字节）：" + path);
                        continue;
                    }
                    List<byte[]> bucket;
                    if (!byName.TryGetValue(entry.Name, out bucket))
                    {
                        bucket = new List<byte[]>();
                        byName[entry.Name] = bucket;
                    }
                    bucket.Add(data);
                    string key = entry.Name + "|" + Convert.ToBase64String(data);
                    if (!seen.Add(key))
                    {
                        continue;
                    }
                    if (!entry.Send)
                    {
                        continue;
                    }
                    Dictionary<string, object> file = new Dictionary<string, object>();
                    // 只发**文件名**：服务端按名字找 kek-vN.bin，路径是用户电脑上
                    // 的私事，没必要（也不该）传到服务器。
                    file["name"] = entry.Name;
                    file["data"] = Convert.ToBase64String(data);
                    files.Add(file);
                    found.Add(path);
                    if (files.Count >= MaxLocalFiles)
                    {
                        break;
                    }
                }
                if (files.Count >= MaxLocalFiles)
                {
                    break;
                }
            }
            // 机器绑定的 DPAPI 主密钥（豆包的 Chromium Cookie 库）：客户端只做
            // 这一步（`ProtectedData.Unprotect`），解出来的 32 字节作为派生文件
            // 上传；AES-GCM 解密与 Cookie 语义仍在服务端。
            foreach (LocalDpapiKey keySpec in info.LocalDpapi)
            {
                List<byte[]> sources;
                if (!byName.TryGetValue(keySpec.File, out sources) || sources.Count == 0)
                {
                    Log("没有读到 DPAPI 源文件：" + keySpec.File);
                    if (missingSeen.Add(keySpec.File))
                    {
                        missing.Add(keySpec.File);
                    }
                    continue;
                }
                byte[] master = null;
                foreach (byte[] source in sources)
                {
                    master = Dpapi.UnprotectChromiumKey(source, keySpec.KeyPath);
                    if (master != null)
                    {
                        break;
                    }
                }
                if (master == null)
                {
                    Log("DPAPI 解不开 " + keySpec.File + " 里的主密钥");
                    if (missingSeen.Add(keySpec.Out))
                    {
                        missing.Add(keySpec.Out + "（DPAPI 解不开）");
                    }
                    continue;
                }
                Dictionary<string, object> derived = new Dictionary<string, object>();
                derived["name"] = keySpec.Out;
                derived["data"] = Convert.ToBase64String(master);
                files.Add(derived);
                found.Add(keySpec.Out + "（DPAPI 解出）");
            }
            // 官方客户端 Electron 原生绑定里的字段密钥（WorkBuddy）：在本机把
            // 已安装的客户端以 node 模式运行一次，stdout 的密钥载荷原样上传；
            // 一台机器可能装了多个版本，全部发上去让服务端按信封 keyId 挑。
            foreach (LocalExeKey keySpec in info.LocalExeKeys)
            {
                List<string> exes = ResolveExePaths(keySpec);
                if (exes.Count == 0)
                {
                    Log("没有找到 " + keySpec.Name + " 对应的官方客户端程序");
                    continue;
                }
                foreach (string exe in exes)
                {
                    string error;
                    byte[] payload = LocalExe.FetchElectronKey(exe, keySpec.Binding, out error);
                    if (payload == null)
                    {
                        Log("取密钥失败（" + exe + "）：" + error);
                        continue;
                    }
                    Dictionary<string, object> derived = new Dictionary<string, object>();
                    derived["name"] = keySpec.Name;
                    derived["data"] = Convert.ToBase64String(payload);
                    files.Add(derived);
                    found.Add(keySpec.Name + "（" + Path.GetFileName(exe) + "）");
                }
            }
            if (files.Count == 0)
            {
                MessageBox.Show(this,
                    "没找到本机凭据文件。请先在本机登录一次官方客户端 / CLI，"
                    + "再回来点「从本机导入」；也可以改用「导入凭据」手工粘贴 token。"
                    + Environment.NewLine + Environment.NewLine
                    + "找过的位置：" + Environment.NewLine
                    + string.Join(Environment.NewLine, missing.ToArray()),
                    AppTitle, MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }
            Log("读到本机凭据文件：" + string.Join("、", found.ToArray()));
            Run("从本机导入", delegate
            {
                Dictionary<string, object> outObj = _api.ImportLocal(info.Name, files, endpoint);
                Dictionary<string, object> imported = ApiClient.Dict(outObj, "imported");
                string uid = ApiClient.Str(imported, "uid");
                string name = ApiClient.Str(imported, "name");
                string label = name.Length > 0 ? name : Mask(uid);
                int count = ApiClient.Int(outObj, "imported_count", 1);
                int failed = ApiClient.Int(outObj, "failed_count", 0);
                if (count > 1 || failed > 0)
                {
                    string text = "已从本机导入 " + count + " 个账号";
                    if (failed > 0)
                    {
                        text += "（" + failed + " 个未能导入）";
                    }
                    SetStatus(text);
                }
                else
                {
                    SetStatus("已从本机导入" + (label.Length > 0 ? "：" + label : ""));
                }
                Log("从本机导入成功（" + info.Label + "）：" + count + " 个账号"
                    + (failed > 0 ? "，" + failed + " 个未能导入" : ""));
            });
        }

        /// <summary>
        /// 读一个本机文件，**共享读**：豆包 / 浏览器这类 Chromium 客户端可能正
        /// 持有 Cookie 库。共享位能读到时就不必让用户先退出；仍然读不到由调用方
        /// 把异常提示出来（客户端独占时只能退出后再试）。
        /// </summary>
        private static byte[] ReadLocalFile(string path)
        {
            using (FileStream stream = new FileStream(path, FileMode.Open,
                FileAccess.Read, FileShare.ReadWrite | FileShare.Delete))
            {
                using (MemoryStream memory = new MemoryStream())
                {
                    stream.CopyTo(memory);
                    return memory.ToArray();
                }
            }
        }

        /// <summary>
        /// 按 manifest 的一条记录算出要读的绝对路径（可能多条）。
        ///
        /// `env` 优先：用户机器上设了那个环境变量时，用它当目录（官方 CLI 的
        /// `DEVECO_CLI_DATA_DIR` / `DUMATE_USER_DATA_DIR` 就靠这个）。没设时
        /// 用 `path` 模板，`~` 展开成用户主目录，`%APPDATA%` 这类环境变量
        /// 按本机环境展开。
        ///
        /// 路径里带 `*` / `?` 时按通配符展开：Loomy 的公共目录里有一段随
        /// 用户/安装变化的 `<hash>`，Qoder 的 `user*` 还要覆盖多个 profile。
        /// 客户端仍然只负责「找到文件、读成 base64」，不理解通配符背后是哪
        /// 个账号。
        /// </summary>
        private static List<string> ResolveLocalPaths(LocalFile entry)
        {
            string pattern = "";
            if (entry.Env.Length > 0)
            {
                string raw = Environment.GetEnvironmentVariable(entry.Env);
                if (!string.IsNullOrEmpty(raw))
                {
                    string dir = raw.Trim();
                    if (entry.Subdir.Length > 0)
                    {
                        dir = System.IO.Path.Combine(dir, entry.Subdir);
                    }
                    pattern = System.IO.Path.Combine(dir, entry.Name);
                }
            }
            if (pattern.Length == 0 && entry.Path.Length > 0)
            {
                pattern = entry.Path;
            }
            if (pattern.Length == 0)
            {
                return new List<string>();
            }
            pattern = ExpandHome(ExpandEnv(pattern));
            return ExpandGlob(pattern);
        }

        /// <summary>
        /// 按 manifest 的 `exe_key` 记录找出本机要运行的官方客户端路径。
        ///
        /// 环境变量覆盖优先（值直接当可执行文件路径或通配符模板），其次按
        /// `paths` 逐个展开（`~` / `%VAR%` / `*`）。去重并限制候选数量，避免
        /// 清单写错时启动一长串进程；多个版本都留着，让服务端按 keyId 挑。
        /// </summary>
        private static List<string> ResolveExePaths(LocalExeKey spec)
        {
            const int MaxCandidates = 8;
            List<string> patterns = new List<string>();
            if (spec.Env.Length > 0)
            {
                string overridePath = Environment.GetEnvironmentVariable(spec.Env);
                if (!string.IsNullOrEmpty(overridePath))
                {
                    patterns.Add(overridePath.Trim());
                }
            }
            patterns.AddRange(spec.Paths);
            List<string> outPaths = new List<string>();
            HashSet<string> seen = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (string pattern in patterns)
            {
                if (pattern.Length == 0)
                {
                    continue;
                }
                foreach (string path in ExpandGlob(ExpandHome(ExpandEnv(pattern))))
                {
                    if (seen.Add(path))
                    {
                        outPaths.Add(path);
                    }
                    if (outPaths.Count >= MaxCandidates)
                    {
                        return outPaths;
                    }
                }
            }
            return outPaths;
        }

        /// <summary>manifest 记录对应的人类可读位置（没找到文件时列给用户看）。</summary>
        private static string LocalFileLabel(LocalFile entry)
        {
            if (entry.Path.Length > 0)
            {
                return entry.Path;
            }
            if (entry.Env.Length > 0)
            {
                string sub = entry.Subdir.Length > 0 ? entry.Subdir + "/" : "";
                return "%" + entry.Env + "%/" + sub + entry.Name;
            }
            return entry.Name;
        }

        /// <summary>把 manifest 里的 `~/…` 展开成当前用户的主目录。</summary>
        private static string ExpandHome(string path)
        {
            string text = (path ?? "").Trim();
            if (text.Length == 0)
            {
                return text;
            }
            if (text == "~" || text.StartsWith("~/", StringComparison.Ordinal)
                || text.StartsWith("~\\", StringComparison.Ordinal))
            {
                string home = Environment.GetFolderPath(
                    Environment.SpecialFolder.UserProfile);
                text = home + text.Substring(1);
            }
            return text.Replace('/', Path.DirectorySeparatorChar);
        }

        /// <summary>
        /// 展开 `%APPDATA%` 这类环境变量（manifest 可以写 Windows 惯例路径）。
        /// 变量不存在时原样保留，最终表现为「没找到文件」而不是误读别处。
        /// </summary>
        private static string ExpandEnv(string path)
        {
            string text = (path ?? "").Trim();
            if (text.Length == 0 || text.IndexOf('%') < 0)
            {
                return text;
            }
            return Environment.ExpandEnvironmentVariables(text);
        }

        /// <summary>
        /// 把带 `*` / `?` 的路径展开成实际文件列表（逐段展开，只允许文件名
        /// 段是文件，中间段必须是目录）。最大 48 个匹配，避免清单写错时把
        /// 整个磁盘扫一遍。
        /// </summary>
        private static List<string> ExpandGlob(string pattern)
        {
            List<string> outPaths = new List<string>();
            if (pattern.Length == 0)
            {
                return outPaths;
            }
            bool wildcard = pattern.IndexOf('*') >= 0 || pattern.IndexOf('?') >= 0;
            if (!wildcard)
            {
                if (File.Exists(pattern))
                {
                    outPaths.Add(pattern);
                }
                return outPaths;
            }

            string root = Path.GetPathRoot(pattern);
            if (root.Length == 0)
            {
                root = Environment.CurrentDirectory;
            }
            string rest = pattern.Substring(root.Length);
            string[] parts = rest.Split(
                new char[] { Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar },
                StringSplitOptions.RemoveEmptyEntries);
            if (parts.Length == 0)
            {
                return outPaths;
            }

            List<string> dirs = new List<string>();
            dirs.Add(root);
            for (int i = 0; i < parts.Length; i++)
            {
                bool last = i == parts.Length - 1;
                List<string> next = new List<string>();
                foreach (string dir in dirs)
                {
                    try
                    {
                        if (last)
                        {
                            foreach (string file in Directory.GetFiles(dir, parts[i]))
                            {
                                next.Add(file);
                                if (next.Count >= MaxLocalFiles)
                                {
                                    break;
                                }
                            }
                        }
                        else if (parts[i].IndexOf('*') >= 0 || parts[i].IndexOf('?') >= 0)
                        {
                            foreach (string sub in Directory.GetDirectories(dir, parts[i]))
                            {
                                next.Add(sub);
                                if (next.Count >= MaxLocalFiles)
                                {
                                    break;
                                }
                            }
                        }
                        else
                        {
                            string sub = Path.Combine(dir, parts[i]);
                            if (Directory.Exists(sub))
                            {
                                next.Add(sub);
                            }
                        }
                    }
                    catch (Exception)
                    {
                        // 权限不足 / 目录消失：当作这一条没匹配，不阻断其它候选。
                    }
                    if (next.Count >= MaxLocalFiles)
                    {
                        break;
                    }
                }
                dirs = next;
                if (dirs.Count == 0)
                {
                    break;
                }
            }
            outPaths.AddRange(dirs);
            return outPaths;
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
            string dualId = _dualId;
            string endpoint = _dualEndpoint;
            ResetDualLocal();
            if (dualId.Length > 0)
            {
                CancelDualServer(endpoint, dualId);
            }
            StopListeners();
            QrForm.CloseCurrent();
            base.OnFormClosing(e);
        }
    }
}