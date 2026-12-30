using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Windows.Forms;

namespace TokenFarmLogin
{
    /// <summary>
    /// 一套和面板（web/）对齐的视觉常量与控件样式。
    ///
    /// 为什么单独抽一层：主窗体与几个对话框（粘贴、导入、二维码、浏览器登录）
    /// 都要用同一套颜色与按钮观感，散落在各处很容易越改越花。这里只放「长什么
    /// 样」，不放任何业务逻辑——改配色只动这一个文件。
    /// </summary>
    internal static class Theme
    {
        // 与 web/app/globals.css 的语义色对齐（Tailwind 默认色板）。
        public static readonly Color PageBg = Color.FromArgb(0xF5, 0xF6, 0xF8); // gray-50
        public static readonly Color CardBg = Color.White;
        public static readonly Color Border = Color.FromArgb(0xE5, 0xE7, 0xEB); // gray-200
        public static readonly Color TextPrimary = Color.FromArgb(0x1F, 0x29, 0x37); // gray-800
        public static readonly Color TextMuted = Color.FromArgb(0x6B, 0x72, 0x80); // gray-500
        public static readonly Color Primary = Color.FromArgb(0x1F, 0x29, 0x37); // 近黑，与面板主按钮一致
        public static readonly Color PrimaryHover = Color.FromArgb(0x37, 0x41, 0x51);
        public static readonly Color PrimaryDown = Color.FromArgb(0x11, 0x18, 0x27);
        public static readonly Color Hover = Color.FromArgb(0xF3, 0xF4, 0xF6); // gray-100
        public static readonly Color Pressed = Color.FromArgb(0xE5, 0xE7, 0xEB);
        public static readonly Color Success = Color.FromArgb(0x10, 0xB9, 0x81); // emerald-500
        public static readonly Color Danger = Color.FromArgb(0xEF, 0x44, 0x44); // red-500
        public static readonly Color Warning = Color.FromArgb(0xF5, 0x9E, 0x0B); // amber-500
        public static readonly Color Info = Color.FromArgb(0x3B, 0x82, 0xF6); // blue-500
        public static readonly Color DangerBorder = Color.FromArgb(0xFC, 0xA5, 0xA5);
        public static readonly Color DangerText = Color.FromArgb(0xB9, 0x1C, 0x1C);

        public static Font Ui(float size)
        {
            return new Font("Microsoft YaHei UI", size);
        }

        public static Font UiBold(float size)
        {
            return new Font("Microsoft YaHei UI", size, FontStyle.Bold);
        }

        /// <summary>次要按钮：白底、细灰边、悬停浅灰。用于绝大多数动作。</summary>
        public static void StyleSecondary(Button button)
        {
            button.FlatStyle = FlatStyle.Flat;
            button.FlatAppearance.BorderSize = 1;
            button.FlatAppearance.BorderColor = Border;
            button.FlatAppearance.MouseOverBackColor = Hover;
            button.FlatAppearance.MouseDownBackColor = Pressed;
            button.BackColor = CardBg;
            button.ForeColor = TextPrimary;
            button.Font = Ui(9F);
            button.Cursor = Cursors.Hand;
            button.UseVisualStyleBackColor = false;
        }

        /// <summary>主按钮：近黑底白字。一屏只应有一个（「开始登录」）。</summary>
        public static void StylePrimary(Button button)
        {
            button.FlatStyle = FlatStyle.Flat;
            button.FlatAppearance.BorderSize = 0;
            button.FlatAppearance.MouseOverBackColor = PrimaryHover;
            button.FlatAppearance.MouseDownBackColor = PrimaryDown;
            button.BackColor = Primary;
            button.ForeColor = Color.White;
            button.Font = UiBold(9F);
            button.Cursor = Cursors.Hand;
            button.UseVisualStyleBackColor = false;
        }

        /// <summary>危险 / 取消类按钮：白底红字红边。</summary>
        public static void StyleDanger(Button button)
        {
            button.FlatStyle = FlatStyle.Flat;
            button.FlatAppearance.BorderSize = 1;
            button.FlatAppearance.BorderColor = DangerBorder;
            button.FlatAppearance.MouseOverBackColor = Color.FromArgb(0xFE, 0xF2, 0xF2);
            button.FlatAppearance.MouseDownBackColor = Color.FromArgb(0xFD, 0xE2, 0xE2);
            button.BackColor = CardBg;
            button.ForeColor = DangerText;
            button.Font = Ui(9F);
            button.Cursor = Cursors.Hand;
            button.UseVisualStyleBackColor = false;
        }

        /// <summary>统一对话框底色与字体（贴纸面风格，白底）。</summary>
        public static void StyleDialog(Form form)
        {
            form.BackColor = CardBg;
            form.Font = Ui(9F);
            form.AutoScaleMode = AutoScaleMode.Dpi;
            form.AutoScaleDimensions = new SizeF(96F, 96F);
        }
    }

    /// <summary>
    /// 一个会自己画圆点的面板。用来做「连接状态胶囊」左边那颗状态灯：
    /// 绿=已连接、红=失败、琥珀=进行中、灰=未连接。Panel 没有圆形，
    /// 只能自己 OnPaint 画一个填充圆——比塞一张图片干净，也跟随 DPI 缩放。
    /// </summary>
    internal sealed class DotPanel : Panel
    {
        private Color _dotColor = Theme.TextMuted;

        public Color DotColor
        {
            get { return _dotColor; }
            set
            {
                if (_dotColor != value)
                {
                    _dotColor = value;
                    Invalidate();
                }
            }
        }

        protected override void OnPaint(PaintEventArgs e)
        {
            base.OnPaint(e);
            e.Graphics.SmoothingMode = SmoothingMode.AntiAlias;
            int diameter = Math.Max(1, Math.Min(Width, Height) - 2);
            using (Brush brush = new SolidBrush(_dotColor))
            {
                e.Graphics.FillEllipse(brush, 1, 1, diameter, diameter);
            }
        }
    }
}
