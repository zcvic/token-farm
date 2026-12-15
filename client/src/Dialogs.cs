using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Drawing;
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
            Font = new Font("Microsoft YaHei UI", 9F);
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
            Controls.Add(ok);

            Button cancel = new Button();
            cancel.Text = "取消";
            cancel.DialogResult = DialogResult.Cancel;
            cancel.SetBounds(Width - 100, multiline ? Height - 70 : 80, 80, 28);
            cancel.Anchor = (multiline ? AnchorStyles.Bottom : AnchorStyles.Top)
                | AnchorStyles.Right;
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
            Font = new Font("Microsoft YaHei UI", 9F);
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
            Controls.Add(ok);

            Button cancel = new Button();
            cancel.Text = "取消";
            cancel.DialogResult = DialogResult.Cancel;
            cancel.SetBounds(Width - 100, Height - 40, 80, 28);
            cancel.Anchor = AnchorStyles.Bottom | AnchorStyles.Right;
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
    /// 二维码窗口。扫码类平台（Loomy / DuMate）的 `qr` 是一个图片地址；拿不到
    /// 图片时退化成可复制 / 可打开的链接，而不是让用户对着空白框猜。
    /// </summary>
    internal sealed class QrForm : Form
    {
        private static QrForm _current;

        private QrForm(string qr, string fallbackUrl)
        {
            Text = "扫码登录";
            StartPosition = FormStartPosition.CenterParent;
            Width = 420;
            Height = 480;
            MinimizeBox = false;
            ShowInTaskbar = false;
            Font = new Font("Microsoft YaHei UI", 9F);

            bool isUrl = qr.StartsWith("http://", StringComparison.OrdinalIgnoreCase)
                || qr.StartsWith("https://", StringComparison.OrdinalIgnoreCase);

            if (isUrl)
            {
                PictureBox picture = new PictureBox();
                picture.SetBounds(30, 20, 360, 360);
                picture.SizeMode = PictureBoxSizeMode.Zoom;
                picture.BorderStyle = BorderStyle.FixedSingle;
                picture.WaitOnLoad = false;
                picture.LoadCompleted += delegate(object sender, System.ComponentModel.AsyncCompletedEventArgs e)
                {
                    if (e.Error != null)
                    {
                        picture.Visible = false;
                    }
                };
                picture.LoadAsync(qr);
                Controls.Add(picture);
            }
            else
            {
                TextBox text = new TextBox();
                text.Multiline = true;
                text.ReadOnly = true;
                text.ScrollBars = ScrollBars.Vertical;
                text.SetBounds(20, 20, 380, 360);
                text.Text = qr;
                Controls.Add(text);
            }

            string target = fallbackUrl.Length > 0 ? fallbackUrl : qr;
            if (target.Length > 0 && target.StartsWith("http", StringComparison.OrdinalIgnoreCase))
            {
                Button open = new Button();
                open.Text = "打开链接";
                open.SetBounds(20, 400, 100, 28);
                open.Click += delegate { Open(target); };
                Controls.Add(open);

                Button copy = new Button();
                copy.Text = "复制链接";
                copy.SetBounds(130, 400, 100, 28);
                copy.Click += delegate { Clipboard.SetText(target); };
                Controls.Add(copy);
            }

            Button close = new Button();
            close.Text = "关闭";
            close.DialogResult = DialogResult.OK;
            close.SetBounds(300, 400, 80, 28);
            Controls.Add(close);
        }

        public static void Show(IWin32Window owner, string qr, string fallbackUrl)
        {
            if (_current != null)
            {
                try
                {
                    _current.Close();
                }
                catch (Exception)
                {
                    // 已经关了。
                }
            }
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
}