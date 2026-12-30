using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows.Forms;

namespace TokenFarmLogin
{
    /// <summary>单行 / 多行文本输入。回调链接很长，多行模式是必需的。</summary>
    internal sealed class TextPromptForm : Form
    {
        private readonly TextBox _box;

        private TextPromptForm(string title, string label, string initial, bool multiline)
        {
            Text = title;
            StartPosition = FormStartPosition.CenterParent;
            FormBorderStyle = FormBorderStyle.FixedDialog;
            MaximizeBox = false;
            MinimizeBox = false;
            ShowInTaskbar = false;
            Theme.StyleDialog(this);
            Width = multiline ? 760 : 460;
            Height = multiline ? 320 : 170;

            Label caption = new Label();
            caption.Text = label;
            caption.SetBounds(14, 14, Width - 40, 20);
            Controls.Add(caption);

            _box = new TextBox();
            _box.Text = initial ?? "";
            _box.SetBounds(14, 40, Width - 40, multiline ? 190 : 24);
            _box.Multiline = multiline;
            _box.ScrollBars = multiline ? ScrollBars.Vertical : ScrollBars.None;
            _box.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right
                | (multiline ? AnchorStyles.Bottom : 0);
            Controls.Add(_box);

            Button ok = new Button();
            ok.Text = "确定";
            ok.DialogResult = DialogResult.OK;
            ok.SetBounds(Width - 190, multiline ? Height - 70 : 80, 80, 28);
            ok.Anchor = (multiline ? AnchorStyles.Bottom : AnchorStyles.Top)
                | AnchorStyles.Right;
            Theme.StylePrimary(ok);
            Controls.Add(ok);

            Button cancel = new Button();
            cancel.Text = "取消";
            cancel.DialogResult = DialogResult.Cancel;
            cancel.SetBounds(Width - 100, multiline ? Height - 70 : 80, 80, 28);
            cancel.Anchor = (multiline ? AnchorStyles.Bottom : AnchorStyles.Top)
                | AnchorStyles.Right;
            Theme.StyleSecondary(cancel);
            Controls.Add(cancel);

            AcceptButton = ok;
            CancelButton = cancel;
        }

        public static string Ask(IWin32Window owner, string title, string label,
                                 string initial, bool multiline)
        {
            using (TextPromptForm form = new TextPromptForm(title, label, initial, multiline))
            {
                return form.ShowDialog(owner) == DialogResult.OK ? form._box.Text.Trim() : "";
            }
        }
    }

    /// <summary>
    /// 分项导入：每个字段一个输入框。
    ///
    /// 为什么需要它：有些平台**同时**认两种凭据（API Key 与网页 Cookie），
    /// 面板那边是分开两个框的。登录器若只给一个框，用户粘 API Key 就会被当成
    /// Cookie 送上去，服务端回一句「需要提供 X 的 API Key 或网页 Cookie」——
    /// 用户根本看不出是自己粘错了地方。字段名由 manifest 的 `import_fields`
    /// 下发，这里只按顺序画框，不判断哪个平台该填什么。
    ///
    /// 顶上那个「贴账号 JSON」的口子是**兜底**：面板那边也有同一个口子。有些
    /// 凭据（整套会话 JSON）没法拆成单个字段，分项框就装不下。
    /// </summary>
    internal sealed class ImportForm : Form
    {
        private readonly List<KeyValuePair<string, TextBox>> _boxes =
            new List<KeyValuePair<string, TextBox>>();
        private readonly TextBox _jsonBox;

        private ImportForm(string title, IList<KeyValuePair<string, string>> fields)
        {
            Text = title;
            StartPosition = FormStartPosition.CenterParent;
            FormBorderStyle = FormBorderStyle.FixedDialog;
            MaximizeBox = false;
            MinimizeBox = false;
            ShowInTaskbar = false;
            Theme.StyleDialog(this);
            Width = 700;

            Label jsonCaption = new Label();
            jsonCaption.Text = "账号 JSON（下面分项填的会忽略这一栏）";
            jsonCaption.SetBounds(14, 14, Width - 40, 20);
            Controls.Add(jsonCaption);

            _jsonBox = new TextBox();
            _jsonBox.Multiline = true;
            _jsonBox.ScrollBars = ScrollBars.Vertical;
            _jsonBox.SetBounds(14, 36, Width - 40, 64);
            _jsonBox.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
            Controls.Add(_jsonBox);

            int top = 110;
            foreach (KeyValuePair<string, string> field in fields)
            {
                Label caption = new Label();
                caption.Text = field.Value;
                caption.SetBounds(14, top, Width - 40, 20);
                Controls.Add(caption);

                TextBox box = new TextBox();
                box.Multiline = true;
                box.ScrollBars = ScrollBars.Vertical;
                box.SetBounds(14, top + 22, Width - 40, 64);
                box.Anchor = AnchorStyles.Top | AnchorStyles.Left | AnchorStyles.Right;
                Controls.Add(box);
                _boxes.Add(new KeyValuePair<string, TextBox>(field.Key, box));

                top += 96;
            }
            Height = top + 56;

            Button ok = new Button();
            ok.Text = "确定";
            ok.DialogResult = DialogResult.OK;
            ok.SetBounds(Width - 190, Height - 40, 80, 28);
            ok.Anchor = AnchorStyles.Bottom | AnchorStyles.Right;
            Theme.StylePrimary(ok);
            Controls.Add(ok);

            Button cancel = new Button();
            cancel.Text = "取消";
            cancel.DialogResult = DialogResult.Cancel;
            cancel.SetBounds(Width - 100, Height - 40, 80, 28);
            cancel.Anchor = AnchorStyles.Bottom | AnchorStyles.Right;
            Theme.StyleSecondary(cancel);
            Controls.Add(cancel);

            AcceptButton = ok;
            CancelButton = cancel;
        }

        /// <summary>
        /// 返回要导入的凭据。**优先用 JSON 栏**：它填了就是整份账号对象，
        /// 分项框就忽略（面板那边是同一个优先级）。
        ///
        /// 返回 null = 用户点了取消；抛 `ArgumentException` = JSON 栏里那段
        /// 不是合法对象。两者必须分开：当成「取消」的话，用户填错一次就
        /// 看着窗口消失，什么提示都没有。
        /// </summary>
        public static Dictionary<string, object> Ask(
            IWin32Window owner, string title, IList<KeyValuePair<string, string>> fields)
        {
            using (ImportForm form = new ImportForm(title, fields))
            {
                if (form.ShowDialog(owner) != DialogResult.OK)
                {
                    return null;
                }
                string json = form._jsonBox.Text.Trim();
                if (json.Length > 0)
                {
                    // 整份账号 JSON 原样送去：里面可能有数字 / 嵌套对象，
                    // 一律转成字符串会把凭据改坏。
                    try
                    {
                        JavaScriptSerializer serializer = new JavaScriptSerializer();
                        return serializer.Deserialize<Dictionary<string, object>>(json);
                    }
                    catch (Exception)
                    {
                        throw new ArgumentException("账号 JSON 不是一个合法的对象");
                    }
                }
                Dictionary<string, object> outObj = new Dictionary<string, object>();
                foreach (KeyValuePair<string, TextBox> pair in form._boxes)
                {
                    string value = pair.Value.Text.Trim();
                    if (value.Length > 0)
                    {
                        outObj[pair.Key] = value;
                    }
                }
                return outObj;
            }
        }
    }

    /// <summary>
    /// 二维码窗口。扫码类平台（Loomy / DuMate）的 `qr` 可能是**图片地址**，
    /// 也可能是 `data:image/png;base64,…`（DuMate 的二维码由服务端内联下发，
    /// 因为百度图片带同源 CSP，前端直接引会被拦）。两种都要能显示：只认
    /// `http(s)` 的话，data URI 会掉进「可复制文本」分支，用户看到的是几十 KB
    /// 的 base64 字符串，等于没有二维码。
    /// </summary>
    internal sealed class QrForm : Form
    {
        private static QrForm _current;

        /// <summary>data URI 解出来的位图：由本窗口负责释放。</summary>
        private Image _ownedImage;

        private QrForm(string qr, string fallbackUrl)
        {
            Text = "扫码登录";
            StartPosition = FormStartPosition.CenterParent;
            Width = 420;
            Height = 480;
            MinimizeBox = false;
            ShowInTaskbar = false;
            Theme.StyleDialog(this);

            string image = qr ?? "";
            if (image.StartsWith("//", StringComparison.Ordinal))
            {
                // 协议相对地址：服务端个别平台会下发 `//host/path`。
                image = "https:" + image;
            }
            bool isData = image.StartsWith("data:", StringComparison.OrdinalIgnoreCase);
            bool isUrl = image.StartsWith("http://", StringComparison.OrdinalIgnoreCase)
                || image.StartsWith("https://", StringComparison.OrdinalIgnoreCase);

            if (isData)
            {
                Image decoded = DecodeDataUri(image);
                if (decoded != null)
                {
                    _ownedImage = decoded;
                    AddPicture(null);
                }
                else
                {
                    AddText("这张二维码解不出来。请重新点「开始登录」，"
                        + "或改用「从浏览器登录」/「导入凭据」。");
                }
            }
            else if (isUrl)
            {
                AddPicture(image);
            }
            else
            {
                AddText(image);
            }

            string target = fallbackUrl.Length > 0 ? fallbackUrl : image;
            if (target.Length > 0 && target.StartsWith("http", StringComparison.OrdinalIgnoreCase))
            {
                Button open = new Button();
                open.Text = "打开链接";
                open.SetBounds(20, 400, 100, 28);
                Theme.StyleSecondary(open);
                open.Click += delegate { Open(target); };
                Controls.Add(open);

                Button copy = new Button();
                copy.Text = "复制链接";
                copy.SetBounds(130, 400, 100, 28);
                Theme.StyleSecondary(copy);
                copy.Click += delegate
                {
                    try
                    {
                        Clipboard.SetText(target);
                    }
                    catch (Exception)
                    {
                        MessageBox.Show(this, "剪贴板被其它程序占用，请稍后再试。",
                            "扫码登录");
                    }
                };
                Controls.Add(copy);
            }

            Button close = new Button();
            close.Text = "关闭";
            close.DialogResult = DialogResult.OK;
            close.SetBounds(300, 400, 80, 28);
            Theme.StylePrimary(close);
            Controls.Add(close);
        }

        /// <summary>二维码位置：`url` 为空时画内存里的图，否则异步下载。</summary>
        private void AddPicture(string url)
        {
            PictureBox picture = new PictureBox();
            picture.SetBounds(30, 20, 360, 360);
            picture.SizeMode = PictureBoxSizeMode.Zoom;
            picture.BorderStyle = BorderStyle.FixedSingle;
            if (url == null)
            {
                picture.Image = _ownedImage;
            }
            else
            {
                picture.WaitOnLoad = false;
                picture.LoadCompleted += delegate(object sender, System.ComponentModel.AsyncCompletedEventArgs e)
                {
                    if (e.Error != null)
                    {
                        picture.Visible = false;
                    }
                };
                picture.LoadAsync(url);
            }
            Controls.Add(picture);
        }

        private void AddText(string text)
        {
            TextBox box = new TextBox();
            box.Multiline = true;
            box.ReadOnly = true;
            box.ScrollBars = ScrollBars.Vertical;
            box.SetBounds(20, 20, 380, 360);
            box.Text = text;
            Controls.Add(box);
        }

        /// <summary>解 `data:image/…;base64,…`。失败返回 null（由调用方降级）。</summary>
        private static Image DecodeDataUri(string uri)
        {
            int comma = uri.IndexOf(',');
            if (comma < 0)
            {
                return null;
            }
            string meta = uri.Substring(5, comma - 5);
            if (!meta.EndsWith(";base64", StringComparison.OrdinalIgnoreCase))
            {
                return null;
            }
            byte[] raw;
            try
            {
                raw = Convert.FromBase64String(uri.Substring(comma + 1).Trim());
            }
            catch (FormatException)
            {
                return null;
            }
            try
            {
                using (System.IO.MemoryStream stream = new System.IO.MemoryStream(raw))
                using (Image loaded = Image.FromStream(stream))
                {
                    // 必须复制一份：`Image.FromStream` 的图会一直引用那个流，
                    // 流一释放，后面重绘就抛「参数无效」。
                    return new Bitmap(loaded);
                }
            }
            catch (Exception)
            {
                return null;
            }
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing && _ownedImage != null)
            {
                _ownedImage.Dispose();
                _ownedImage = null;
            }
            base.Dispose(disposing);
        }

        /// <summary>关闭当前二维码窗口（登录成功 / 失败 / 取消 / 重新开始时要收掉它）。</summary>
        public static void CloseCurrent()
        {
            QrForm current = _current;
            if (current == null)
            {
                return;
            }
            _current = null;
            try
            {
                current.Close();
            }
            catch (Exception)
            {
                // 已经关了。
            }
        }

        public static void Show(IWin32Window owner, string qr, string fallbackUrl)
        {
            CloseCurrent();
            QrForm form = new QrForm(qr, fallbackUrl ?? "");
            form.FormClosed += delegate { _current = null; };
            _current = form;
            form.Show(owner);
        }

        private static void Open(string url)
        {
            try
            {
                Process.Start(url);
            }
            catch (Exception ex)
            {
                MessageBox.Show("没能打开浏览器：" + ex.Message, "扫码登录");
            }
        }
    }

    /// <summary>
    /// 「从浏览器登录」：开一个**独立临时配置**的浏览器窗口，用户在里面登录，
    /// 登录器读到登录态 Cookie 就自动收尾。
    ///
    /// 为什么不能像面板那样直接读浏览器的 Cookie 库：那是 `v10` + DPAPI +
    /// AES-256-GCM（新版还有 app-bound `v20`），客户端要自带加解密与 Windows
    /// 凭据调用——正好违背「客户端不进平台协议 / 不碰加密」这条边界。走 CDP
    /// 时浏览器自己把明文交出来，客户端只做「按域名筛、拼成 Cookie 头」。
    ///
    /// 窗口里是干净的临时配置：不共享用户的书签、扩展，也不会顶掉他自己已经
    /// 登录的会话。代价是**要重新登录一次**——所以「粘贴 Cookie」始终保留。
    /// </summary>
    internal sealed class BrowserCookieForm : Form
    {
        // 服务端对整段 Cookie 有 16KB 上限（见 discovery / tabbit / 豆包 的
        // `_MAX_PASTE_LEN`）；留一点余量，先带登录态那些。
        private const int MaxHeaderChars = 15 * 1024;

        private readonly string _url;
        private readonly IList<string> _domains;
        private readonly IList<string> _names;
        // 「必须全部出现」的登录态 Cookie；非空时优先用它判断收尾（墨宝的
        // `_tk` + `_uid` 必须一起，否则服务端按整段 Cookie 签名会判未登录）。
        private readonly IList<string> _required;
        private readonly Label _hint;
        private readonly Label _status;
        private readonly Button _readButton;
        private readonly System.Windows.Forms.Timer _timer;
        private BrowserSession _session;
        private string _cookie;
        private bool _busy;
        private bool _launched;
        private volatile bool _closed;

        private BrowserCookieForm(string title, string url, IList<string> domains,
                                  IList<string> names, IList<string> required)
        {
            Text = title;
            StartPosition = FormStartPosition.CenterParent;
            FormBorderStyle = FormBorderStyle.FixedDialog;
            MaximizeBox = false;
            MinimizeBox = false;
            ShowInTaskbar = false;
            Theme.StyleDialog(this);
            // 用 ClientSize：下面所有坐标都落在客户区里，`Height` 含标题栏会让
            // 底部按钮被切掉。
            ClientSize = new Size(544, 196);
            const int width = 544;
            const int height = 196;

            _url = url ?? "";
            _domains = domains ?? new string[0];
            _names = names ?? new string[0];
            _required = required ?? new string[0];

            _hint = new Label();
            _hint.SetBounds(16, 14, width - 32, 56);
            _hint.Text = "正在启动浏览器…" + Environment.NewLine
                + "登录完成后会自动读取 Cookie，不需要手动复制。";
            Controls.Add(_hint);

            _status = new Label();
            _status.SetBounds(16, 76, width - 32, 44);
            _status.ForeColor = Theme.TextMuted;
            Controls.Add(_status);

            _readButton = new Button();
            _readButton.Text = "立即读取";
            _readButton.SetBounds(width - 300, height - 48, 100, 28);
            _readButton.Enabled = false;
            Theme.StylePrimary(_readButton);
            _readButton.Click += delegate { Check(true); };
            Controls.Add(_readButton);

            Button cancel = new Button();
            cancel.Text = "取消";
            cancel.SetBounds(width - 190, height - 48, 80, 28);
            cancel.DialogResult = DialogResult.Cancel;
            Theme.StyleSecondary(cancel);
            Controls.Add(cancel);
            CancelButton = cancel;

            _timer = new System.Windows.Forms.Timer();
            _timer.Interval = 1500;
            _timer.Tick += delegate { Check(false); };
        }

        /// <summary>返回 Cookie 头；用户取消 / 读不到返回 null。</summary>
        public static string Ask(IWin32Window owner, string title, string url,
                                 IList<string> domains, IList<string> names,
                                 IList<string> required)
        {
            using (BrowserCookieForm form = new BrowserCookieForm(title, url, domains, names, required))
            {
                return form.ShowDialog(owner) == DialogResult.OK ? form._cookie : null;
            }
        }

        protected override void OnShown(EventArgs e)
        {
            base.OnShown(e);
            // 启动浏览器最长要等 40 秒：放到后台线程，别把窗口冻住。
            ThreadPool.QueueUserWorkItem(delegate { Launch(); });
        }

        private void Launch()
        {
            if (_closed)
            {
                return;
            }
            BrowserSession session;
            try
            {
                session = BrowserSession.Launch(_url, delegate { return _closed; });
            }
            catch (Exception ex)
            {
                Ui(delegate
                {
                    _launched = true;
                    _hint.Text = "没能打开浏览器。";
                    _status.Text = ex.Message + "。可以改用「粘贴 Cookie」。";
                    _readButton.Enabled = false;
                });
                return;
            }
            if (_closed || IsDisposed)
            {
                // 用户在浏览器启动期间已经关掉了窗口：Ui() 会直接丢弃回调，
                // 所以必须在进入 Ui 之前把会话收掉，否则浏览器进程与临时配置
                // 目录会一直留在后台。
                session.Dispose();
                return;
            }
            try
            {
                BeginInvoke((Action)delegate
                {
                    if (_closed || IsDisposed)
                    {
                        session.Dispose();
                        return;
                    }
                    _launched = true;
                    _session = session;
                    _hint.Text = "已打开 " + session.BrowserName + " 的独立窗口。"
                        + Environment.NewLine
                        + "请在那个窗口里完成登录（别关掉它），登录器会自动读取 Cookie。";
                    _status.Text = "等待登录…";
                    _readButton.Enabled = true;
                    _timer.Start();
                });
            }
            catch (InvalidOperationException)
            {
                // 窗口句柄已经销毁：BeginInvoke 投递不进去，直接收掉会话。
                session.Dispose();
            }
        }

        /// <summary>读一次 Cookie。`manual` = 用户点了「立即读取」。</summary>
        private void Check(bool manual)
        {
            if (_closed || _busy)
            {
                return;
            }
            if (_session == null)
            {
                if (manual)
                {
                    _status.Text = _launched
                        ? "浏览器窗口已经关了。重新点「从浏览器登录」即可。"
                        : "浏览器还在启动，请稍等。";
                }
                return;
            }
            if (!manual && _session.Exited)
            {
                // 用户自己把窗口关了：停表，别每 1.5 秒报一次「连接断开」。
                _timer.Stop();
                _status.Text = "浏览器窗口已关闭。可以重新点「从浏览器登录」，"
                    + "或改用「粘贴 Cookie」。";
                return;
            }
            _busy = true;
            BrowserSession session = _session;
            ThreadPool.QueueUserWorkItem(delegate
            {
                List<BrowserCookie> found = null;
                string error = "";
                try
                {
                    found = session.Cookies(_domains);
                }
                catch (Exception ex)
                {
                    error = ex.Message;
                }
                Ui(delegate
                {
                    _busy = false;
                    if (_closed)
                    {
                        return;
                    }
                    if (error.Length > 0)
                    {
                        _timer.Stop();
                        _status.Text = "读 Cookie 失败：" + error
                            + "。可以重新点「从浏览器登录」，或改用「粘贴 Cookie」。";
                        return;
                    }
                    // 自动模式只在**登录态 Cookie 出现**时收尾：这些站点还有
                    // 埋点 / csrf Cookie，随便读到一个就当完成会把半截登录态
                    // 送上去。`required` 非空时要求「全部出现」（墨宝 `_tk`+`_uid`）。
                    bool ready = _required.Count > 0
                        ? BrowserSession.HasAllRequired(found, _required)
                        : BrowserSession.HasRequired(found, _names);
                    if (!manual && !ready)
                    {
                        _status.Text = "等待登录…（已读到 " + found.Count + " 个相关 Cookie）";
                        return;
                    }
                    string header = BrowserSession.Header(found, _names, MaxHeaderChars);
                    if (header.Length == 0)
                    {
                        _status.Text = "还没读到有效 Cookie：请确认已经在该窗口里登录完成。";
                        return;
                    }
                    _cookie = header;
                    DialogResult = DialogResult.OK;
                    Close();
                });
            });
        }

        private void Ui(Action action)
        {
            if (_closed || IsDisposed)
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

        protected override void OnFormClosing(FormClosingEventArgs e)
        {
            _closed = true;
            _timer.Stop();
            base.OnFormClosing(e);
        }

        protected override void Dispose(bool disposing)
        {
            if (disposing)
            {
                _timer.Dispose();
                if (_session != null)
                {
                    // 关浏览器可能要几秒：临时配置里还开着登录页。
                    _session.Dispose();
                    _session = null;
                }
            }
            base.Dispose(disposing);
        }
    }
}