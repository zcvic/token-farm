# token-farm —— 本地登录器构建脚本
#
# 产出单文件 exe（目标机零环境要求：.NET Framework 4.x 是 Windows 自带的）。
#
# 为什么用 csc 而不是 dotnet SDK：与 `windows/launcher/build.ps1` 同一套路子 ——
# 仓库的发布作业在 windows-latest 上不装 SDK 也能出包，且产物只有一个 exe。
# 代价是只认 .NET Framework 4.x 的 API；需要 WebView2 取 Cookie 时再升级构建链。
#
# 用法（在仓库根目录）：
#   powershell -ExecutionPolicy Bypass -File client\build.ps1
#   powershell -ExecutionPolicy Bypass -File client\build.ps1 -Version v1.1.39
param(
    [string]$Version = ''
)

$ErrorActionPreference = 'Stop'

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$srcDir = Join-Path $scriptDir 'src'
$distDir = Join-Path $scriptDir 'dist'
$outExe = Join-Path $distDir 'TokenFarmLogin.exe'

function Write-Step($message) { Write-Host ('[LOGIN] ' + $message) -ForegroundColor Cyan }

# ── 版本号 ────────────────────────────────────────────────
# 跟随仓库 tag：登录器不单独维护语义化版本，用户只需要知道「这是 v1.1.39 那一版」。
if (-not $Version) {
    Push-Location $scriptDir
    try {
        $Version = (& git describe --tags --abbrev=0 2>$null)
    }
    catch {
        $Version = ''
    }
    finally {
        Pop-Location
    }
}
if (-not $Version) { $Version = '1.0.0' }
$bare = $Version.Trim()
if ($bare.StartsWith('v')) { $bare = $bare.Substring(1) }
$parts = @($bare -split '[.\-+]' | Where-Object { $_ -match '^\d+$' } | Select-Object -First 4)
while ($parts.Count -lt 3) { $parts += '0' }
$assemblyVersion = ($parts -join '.')
if ($parts.Count -lt 4) { $assemblyVersion += '.0' }

# ── 编译器 ────────────────────────────────────────────────
$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path $csc)) {
    $csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe'
}
if (-not (Test-Path $csc)) {
    throw '未找到 csc.exe：需要 .NET Framework 4.x（Windows 自带）'
}

# 不要用 RuntimeEnvironment.GetRuntimeDirectory()：在 PowerShell 7（pwsh）下它返回
# .NET Core 运行时目录，里面没有 System.Web.Extensions.dll。GitHub Actions 的
# windows-latest 用 pwsh 执行本脚本，v1.1.41 发布时因此直接报错。csc.exe 已经
# 定位到 .NET Framework 4.x 目录，JSON 程序集就从同一目录取。
$frameworkDir = Split-Path -Parent $csc
$webExtensions = Join-Path $frameworkDir 'System.Web.Extensions.dll'
if (-not (Test-Path $webExtensions)) {
    throw ('未找到 System.Web.Extensions.dll（用于 JSON）：' + $webExtensions)
}

New-Item -ItemType Directory -Force -Path $distDir | Out-Null

# Win32 清单：system-DPI 感知 + Common-Controls 6.0（视觉样式）。
# 缺了它，125%/150% 缩放下界面会被系统位图拉伸变糊，按钮也会退回旧式 3D 外观。
$manifest = Join-Path $srcDir 'app.manifest'
if (-not (Test-Path $manifest)) { throw ('未找到 app.manifest：' + $manifest) }

$sources = @(Get-ChildItem -LiteralPath $srcDir -Filter '*.cs' | Sort-Object Name |
    ForEach-Object { $_.FullName })
if ($sources.Count -eq 0) { throw (srcDir + ' 下没有 .cs 源码') }

# 程序集属性单独生成：源码里不写死版本号，发版时由 tag 决定。
$assemblyInfo = Join-Path $env:TEMP ('tf-login-assembly-' + [Guid]::NewGuid().ToString('N') + '.cs')
@"
using System.Reflection;
[assembly: AssemblyTitle("token-farm 登录器")]
[assembly: AssemblyDescription("token-farm 本地登录器：把网页登录的回调带给远程面板")]
[assembly: AssemblyProduct("token-farm")]
[assembly: AssemblyVersion("$assemblyVersion")]
[assembly: AssemblyFileVersion("$assemblyVersion")]
"@ | Set-Content -LiteralPath $assemblyInfo -Encoding UTF8

Write-Step ('编译登录器 ' + $Version + '（程序集 ' + $assemblyVersion + '）')
& $csc -nologo -target:winexe -codepage:65001 -optimize+ `
    ('-out:' + $outExe) `
    -reference:System.dll,System.Core.dll,System.Drawing.dll,System.Windows.Forms.dll,System.Security.dll `
    ('-reference:' + $webExtensions) `
    ('-win32manifest:' + $manifest) `
    $assemblyInfo `
    $sources
$code = $LASTEXITCODE
Remove-Item -LiteralPath $assemblyInfo -Force -ErrorAction SilentlyContinue
if ($code -ne 0) { throw ('csc 编译失败（退出码 ' + $code + '）') }
if (-not (Test-Path -LiteralPath $outExe)) { throw '构建脚本没有产出 TokenFarmLogin.exe' }

$hash = (Get-FileHash -LiteralPath $outExe -Algorithm SHA256).Hash.ToLowerInvariant()
$size = (Get-Item -LiteralPath $outExe).Length
"$hash  TokenFarmLogin.exe" | Set-Content -LiteralPath ($outExe + '.sha256') -Encoding ascii
Write-Step ('产出：' + $outExe)
Write-Step ('大小：{0:N0} KB' -f ($size / 1KB))
Write-Step ('sha256：' + $hash)