using System;
using System.Collections.Generic;
using System.Security.Cryptography;
using System.Text;
using System.Web.Script.Serialization;

namespace TokenFarmLogin
{
    /// <summary>
    /// 从 Chromium 的 `Local State` 里解出 DPAPI 保护的主密钥（master key）。
    ///
    /// 为什么客户端要做这一步：豆包 / 其它 Chromium 系桌面端的 Cookie 库是
    /// `Local State` 里的主密钥（DPAPI）+ AES-256-GCM 两层加密。DPAPI 只能在
    /// **同一台机器、同一个用户**下解，服务端在远端时解不开，所以这一步只能由
    /// 装在用户电脑上的登录器做（浏览器走 CDP 读明文 Cookie 也是同一个道理，
    /// 只是浏览器替我们解了）。
    ///
    /// 客户端只解出 32 字节主密钥，**AES-256-GCM 解密与 Cookie 语义仍在服务端**
    /// ——换 Cookie 格式 / 域名规则时只发服务端，不必重发 exe。
    /// </summary>
    internal static class Dpapi
    {
        private static readonly JavaScriptSerializer Json = new JavaScriptSerializer();

        /// <summary>
        /// `Local State` 字节 → 32 字节 master key；解不出返回 null。
        ///
        /// `keyPath` 是文件内 JSON 的点路径（默认 `os_crypt.encrypted_key`），
        /// 值是 base64 的 `"DPAPI" + CryptProtectData(key)`。剥掉 `DPAPI` 前缀后
        /// 用 `ProtectedData.Unprotect`（即 `CryptUnprotectData`）解。
        /// </summary>
        public static byte[] UnprotectChromiumKey(byte[] stateBytes, string keyPath)
        {
            if (stateBytes == null || stateBytes.Length == 0)
            {
                return null;
            }
            object node;
            try
            {
                node = Json.DeserializeObject(Encoding.UTF8.GetString(stateBytes));
            }
            catch (Exception)
            {
                return null;
            }
            string path = string.IsNullOrEmpty(keyPath)
                ? "os_crypt.encrypted_key" : keyPath;
            foreach (string part in path.Split('.'))
            {
                Dictionary<string, object> dict = node as Dictionary<string, object>;
                object next;
                if (dict == null || !dict.TryGetValue(part, out next) || next == null)
                {
                    return null;
                }
                node = next;
            }
            string base64 = node as string;
            if (string.IsNullOrEmpty(base64))
            {
                return null;
            }
            byte[] protectedKey;
            try
            {
                protectedKey = Convert.FromBase64String(base64.Trim());
            }
            catch (FormatException)
            {
                return null;
            }
            // Chromium 在密文前加 `DPAPI` 标记；CryptUnprotectData 只吃后面的部分。
            if (protectedKey.Length > 5
                && protectedKey[0] == (byte)'D' && protectedKey[1] == (byte)'P'
                && protectedKey[2] == (byte)'A' && protectedKey[3] == (byte)'P'
                && protectedKey[4] == (byte)'I')
            {
                byte[] stripped = new byte[protectedKey.Length - 5];
                Array.Copy(protectedKey, 5, stripped, 0, stripped.Length);
                protectedKey = stripped;
            }
            if (protectedKey.Length == 0)
            {
                return null;
            }
            try
            {
                byte[] key = ProtectedData.Unprotect(protectedKey, null,
                    DataProtectionScope.CurrentUser);
                return key != null && key.Length == 32 ? key : null;
            }
            catch (CryptographicException)
            {
                return null;
            }
            catch (Exception)
            {
                return null;
            }
        }
    }
}
