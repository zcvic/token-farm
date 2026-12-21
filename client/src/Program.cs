using System;
using System.IO;
using System.Net;
using System.Reflection;
using System.Text;
using System.Windows.Forms;

namespace TokenFarmLogin
{
    internal static class Program
    {
        /// <summary>
        /// 客户端自己的版本号（跟随仓库 tag，由构建脚本写进程序集属性）。
        ///
        /// 它要和 manifest 里的 `client.min_version` 比对，所以必须是
        /// 「数字.数字.数字」形状——发版时改了 tag 的形状，这里的比较会失灵。
        /// </summary>
        internal static readonly string ClientVersion = ReadVersion();

        private static string ReadVersion()
        {
            try
            {
                AssemblyName name = Assembly.GetExecutingAssembly().GetName();
                string version = name.Version == null ? "" : name.Version.ToString();
                // 程序集版本是四段（1.2.3.0），manifest 里写的是三段。
                string[] parts = version.Split('.');
                if (parts.Length >= 3)
                {
                    return parts[0] + "." + parts[1] + "." + parts[2];
                }
                return version;
            }
            catch (Exception)
            {
                return "0.0.0";
            }
        }

        [STAThread]
        private static void Main()
        {
            // 面板常见部署是 HTTPS（自签或 Let's Encrypt）。用 4.0 的编译器编译，
            // 但运行在 4.8 上：TLS 1.2 的枚举值在 4.0 里没有，按数值设置。
            try
            {
                ServicePointManager.SecurityProtocol |= (SecurityProtocolType)3072;
            }
            catch (NotSupportedException)
            {
                // 更老的运行时：交给系统默认。
            }
            // 证书校验保持系统默认：登录器会把凭据送回面板，这里不能放水。

            // 兜底：任何没被业务代码接住的异常都写一份日志到
            // `%APPDATA%\token-farm-login\error.log`，并给用户一句人话，
            // 而不是让 WinForms 默认的英文崩溃对话框把窗口直接带走。
            Application.SetUnhandledExceptionMode(UnhandledExceptionMode.CatchException);
            Application.ThreadException += delegate(object sender,
                                                     System.Threading.ThreadExceptionEventArgs e)
            {
                ReportCrash(e.Exception);
            };
            AppDomain.CurrentDomain.UnhandledException += delegate(object sender,
                                                                  UnhandledExceptionEventArgs e)
            {
                ReportCrash(e.ExceptionObject as Exception);
            };

            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            try
            {
                Application.Run(new MainForm());
            }
            catch (Exception ex)
            {
                ReportCrash(ex);
            }
        }

        /// <summary>把未处理异常追加到本机日志，并提示用户去哪里看。</summary>
        private static void ReportCrash(Exception ex)
        {
            string detail = ex == null ? "未知错误" : ex.ToString();
            string path = "";
            try
            {
                string dir = Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.ApplicationData),
                    "token-farm-login");
                Directory.CreateDirectory(dir);
                path = Path.Combine(dir, "error.log");
                File.AppendAllText(path,
                    "[" + DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss") + "] "
                    + detail + Environment.NewLine + Environment.NewLine,
                    Encoding.UTF8);
            }
            catch (Exception)
            {
                // 日志写不进去也不能再抛异常。
            }
            string text = "登录器遇到未处理的错误：" + Environment.NewLine
                + (ex == null ? detail : ex.Message)
                + (path.Length > 0 ? Environment.NewLine + Environment.NewLine
                    + "详情已写入：" + path : "");
            try
            {
                MessageBox.Show(text, "token-farm 登录器", MessageBoxButtons.OK,
                    MessageBoxIcon.Error);
            }
            catch (Exception)
            {
                // 界面已经不可用。
            }
        }
    }
}