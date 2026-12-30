using System;
using System.Diagnostics;
using System.IO;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;

namespace TokenFarmLogin
{
    /// <summary>
    /// 运行本机已安装的 Electron 官方客户端（node 模式），向它自己的原生绑定
    /// 要字段密钥载荷。
    ///
    /// 为什么需要这一步：WorkBuddy 桌面端把 token 存成 `$wbEncrypted` 字段信封，
    /// 字段密钥不落盘，只由客户端二进制里的原生模块（`workbuddyStorage.loggerGet`）
    /// 提供。服务端在远端时解不开，所以只能由登录器在用户电脑上启动客户端一次，
    /// 把 stdout 的密钥载荷原样交上去——**客户端不解析、不解密**，选哪把钥、怎么
    /// 解信封都在服务端（与 DPAPI / 其它平台的边界一致）。
    /// </summary>
    internal static class LocalExe
    {
        // 绑定名来自 manifest，只允许标识符字符，防止拼进 JS 脚本时被注入。
        private static readonly Regex BindingPattern =
            new Regex("^[A-Za-z0-9_.-]+$", RegexOptions.CultureInvariant);

        /// <summary>
        /// 以 node 模式运行 <paramref name="exe"/>，调用
        /// `process._linkedBinding(binding).loggerGet()` 并返回 stdout 字节；
        /// 失败返回 null 并给出可读原因。
        /// </summary>
        public static byte[] FetchElectronKey(string exe, string binding, out string error)
        {
            error = "";
            if (string.IsNullOrEmpty(exe) || !File.Exists(exe))
            {
                error = "找不到可执行文件";
                return null;
            }
            string name = (binding ?? "").Trim();
            if (name.Length == 0 || !BindingPattern.IsMatch(name))
            {
                error = "绑定名不合法";
                return null;
            }
            // 与官方客户端自身读取密钥的方式一致：Electron 以 node 模式启动，
            // 直接向原生模块要 loggerGet() 的 JSON 载荷。脚本只用单引号，外层
            // 参数用双引号包住即可，不需要额外转义。
            string script =
                "try{process.stdout.write(process._linkedBinding('" + name + "').loggerGet())}"
                + "catch(e){process.exitCode=3;process.stderr.write(String((e&&e.message)||e))}";
            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = exe;
            psi.Arguments = "-e \"" + script + "\"";
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.WindowStyle = ProcessWindowStyle.Hidden;
            psi.RedirectStandardOutput = true;
            psi.RedirectStandardError = true;
            psi.EnvironmentVariables["ELECTRON_RUN_AS_NODE"] = "1";
            Process proc = null;
            try
            {
                proc = Process.Start(psi);
                if (proc == null)
                {
                    error = "进程没有启动";
                    return null;
                }
                Task<string> outTask = proc.StandardOutput.ReadToEndAsync();
                Task<string> errTask = proc.StandardError.ReadToEndAsync();
                if (!proc.WaitForExit(15000))
                {
                    try { proc.Kill(); } catch (Exception) { }
                    error = "等待超时";
                    return null;
                }
                // 进程已退出，管道随之关闭；留一点余量让异步读取收尾。
                if (!outTask.Wait(3000))
                {
                    error = "读取输出超时";
                    return null;
                }
                errTask.Wait(3000);
                string stdout = (outTask.Result ?? "").Trim();
                string stderr = errTask.IsCompleted && errTask.Result != null
                    ? errTask.Result.Trim() : "";
                if (proc.ExitCode != 0)
                {
                    error = "退出码 " + proc.ExitCode
                        + (stderr.Length > 0 ? "：" + stderr : "");
                    return null;
                }
                if (stdout.Length == 0)
                {
                    error = "没有输出密钥载荷";
                    return null;
                }
                if (stdout.Length > 256 * 1024)
                {
                    error = "输出过大";
                    return null;
                }
                if (!stdout.StartsWith("{", StringComparison.Ordinal))
                {
                    error = "输出不是 JSON 对象";
                    return null;
                }
                return Encoding.UTF8.GetBytes(stdout);
            }
            catch (Exception ex)
            {
                error = ex.Message;
                return null;
            }
            finally
            {
                if (proc != null)
                {
                    proc.Dispose();
                }
            }
        }
    }
}
