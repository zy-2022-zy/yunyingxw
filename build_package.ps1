# 一键打包脚本：生成免安装部署包（内嵌 Python 运行时 + 依赖 + 业务代码）。
# 用法：在 PowerShell 中执行 & '.\build_package.ps1'
# 产物：dist/ 下的 ZIP。传入 -KeepExpanded 可同时保留解压目录。
# 业务人员电脑要求：已安装 Google Chrome、已按公司要求连接 VPN；无需安装 Python。

param (
    [ValidatePattern('^[\p{L}\p{N}][\p{L}\p{N}._-]*$')]
    [string]$PackageName = "运营商报备助手-$(Get-Date -Format 'yyyyMMdd-HHmmss-fff')-win64",
    [switch]$KeepExpanded
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

$pyVersion = "3.11.9"
$embedUrl = "https://www.python.org/ftp/python/$pyVersion/python-$pyVersion-embed-amd64.zip"
$distDir = Join-Path $root "dist"
$pkgDir = Join-Path $distDir $PackageName
$zipPath = Join-Path $distDir "$PackageName.zip"
$downloadDir = Join-Path $distDir "_downloads"
$embedZip = Join-Path $downloadDir "python-$pyVersion-embed-amd64.zip"

Write-Host "== 1/6 准备输出目录 =="
if ((Test-Path -LiteralPath $pkgDir) -or (Test-Path -LiteralPath $zipPath)) {
    throw "输出已存在，请通过 -PackageName 指定新的包名。"
}
$sourcePython = conda run -n yunyingxw python -c "import sys; print(sys.executable)"
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $sourcePython)) {
    throw "没有找到 yunyingxw 环境的 Python。"
}
$sourcePrefix = Split-Path -Parent $sourcePython
$nodeCommand = (Get-Command node.exe -ErrorAction Stop).Source
$nodePath = & $nodeCommand -p "process.arch === 'x64' && Number(process.versions.node.split('.')[0]) >= 20 ? process.execPath : ''"
if (-not $nodePath -or -not (Test-Path -LiteralPath $nodePath)) {
    throw "打包长沙移动功能需要 Windows x64 Node.js 20 或以上版本及 npm。"
}
$npmCommand = (Get-Command npm.cmd -ErrorAction Stop).Source
New-Item -ItemType Directory -Force -Path $pkgDir, $downloadDir | Out-Null
$distRoot = (Resolve-Path -LiteralPath $distDir).Path.TrimEnd('\') + '\'
$packageDir = (Resolve-Path -LiteralPath $pkgDir).Path
if (-not [string]::Equals($packageDir, "$distRoot$PackageName", [StringComparison]::OrdinalIgnoreCase) -or
    (Get-Item -LiteralPath $distDir).Attributes.HasFlag([IO.FileAttributes]::ReparsePoint) -or
    (Get-Item -LiteralPath $packageDir).Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {
    throw "打包目录不在预期路径：$packageDir"
}
$packageRoot = $packageDir.TrimEnd('\') + '\'

Write-Host "== 2/6 下载内嵌 Python $pyVersion =="
if (-not (Test-Path $embedZip)) {
    Invoke-WebRequest -Uri $embedUrl -OutFile $embedZip -UseBasicParsing
}

Write-Host "== 3/6 解压 Python 运行时 =="
$runtimeDir = Join-Path $pkgDir "runtime"
Expand-Archive -Path $embedZip -DestinationPath $runtimeDir -Force

# 内嵌 Python 默认只认 python311.zip 和当前目录；放开路径限制并加入依赖目录和上级业务代码目录。
$pthFile = Join-Path $runtimeDir "python311._pth"
@"
python311.zip
.
..
Lib\site-packages
import site
"@ | Set-Content -Path $pthFile -Encoding ascii

Write-Host "== 4/6 安装依赖到包内（使用 yunyingxw 环境的 pip 解析依赖）=="
$siteDir = Join-Path $runtimeDir "Lib\site-packages"
& $sourcePython -m pip install --target $siteDir -r (Join-Path $root "requirements.txt") --quiet --no-warn-script-location --timeout 15 --retries 2 --no-compile
if ($LASTEXITCODE -ne 0) { throw "依赖安装失败" }

Write-Host "== 5/6 复制业务代码 =="
# 杭州电信接口使用 OpenSSL 进行 SM2/SM3 运算。附带运行文件和发行许可。
$opensslMeta = Get-ChildItem -LiteralPath (Join-Path $sourcePrefix "conda-meta") -Filter "openssl-*.json" -File | Select-Object -First 1
if (-not $opensslMeta) { throw "yunyingxw 环境未安装 OpenSSL。" }
$opensslPackage = Get-Content -LiteralPath $opensslMeta.FullName -Raw -Encoding UTF8 | ConvertFrom-Json
$opensslSource = Join-Path $sourcePrefix "Library\bin"
foreach ($file in @("openssl.exe", "libcrypto-3-x64.dll", "libssl-3-x64.dll")) {
    Copy-Item -LiteralPath (Join-Path $opensslSource $file) -Destination $runtimeDir
}
$opensslLicenses = Join-Path $opensslPackage.link.source "info\licenses"
if (-not (Test-Path -LiteralPath $opensslLicenses -PathType Container)) {
    throw "未找到 OpenSSL 的发行许可，请恢复 Conda 的 OpenSSL 包缓存。"
}
Copy-Item -LiteralPath $opensslLicenses -Destination (Join-Path $runtimeDir "OpenSSL-Licenses") -Recurse
& (Join-Path $runtimeDir "openssl.exe") version
if ($LASTEXITCODE -ne 0) { throw "包内 OpenSSL 启动失败。" }

& robocopy.exe (Join-Path $root "app") (Join-Path $pkgDir "app") /E /XD node_modules dist __pycache__ /NFL /NDL /NJH /NJS /NP
if ($LASTEXITCODE -ge 8) { throw "复制业务代码失败。" }

Copy-Item -LiteralPath $nodePath -Destination (Join-Path $runtimeDir "node.exe")
Copy-Item -LiteralPath (Join-Path (Split-Path -Parent $nodePath) "LICENSE") -Destination (Join-Path $runtimeDir "Node-LICENSE.txt")
$workerDir = Join-Path $packageDir "app\operators\changsha_mobile\worker"
Push-Location $workerDir
try {
    & $npmCommand ci --include=dev --ignore-scripts --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) { throw "长沙移动依赖安装失败。" }
    & $npmCommand run build
    if ($LASTEXITCODE -ne 0) { throw "长沙移动代码构建失败。" }
    & $npmCommand prune --omit=dev --ignore-scripts --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) { throw "长沙移动生产依赖整理失败。" }
} finally {
    Pop-Location
}

# TypeScript 源码和构建配置留在源码仓库。包内运行已编译的工作进程。
$workerSource = (Resolve-Path -LiteralPath (Join-Path $workerDir "src")).Path
if (-not $workerSource.StartsWith($packageRoot, [StringComparison]::OrdinalIgnoreCase)) {
    throw "工作进程源码目录超出了打包目录：$workerSource"
}
Remove-Item -LiteralPath $workerSource -Recurse -Force
Remove-Item -LiteralPath (Join-Path $workerDir "tsconfig.json" -ErrorAction Stop) -Force

Copy-Item -Force (Join-Path $root "run.py") $pkgDir
Copy-Item -Force (Join-Path $root "README.md") $pkgDir
Copy-Item -Recurse -Force (Join-Path $root "docs") (Join-Path $pkgDir "docs")
$utf8NoBom = New-Object System.Text.UTF8Encoding($false)
$envContent = Get-Content -LiteralPath (Join-Path $root ".env.example") -Raw -Encoding UTF8
$envContent = $envContent -replace '(?m)^HANGZHOU_TELECOM_OPENSSL=[^\r\n]*', 'HANGZHOU_TELECOM_OPENSSL=runtime/openssl.exe'
[IO.File]::WriteAllText((Join-Path $pkgDir ".env"), $envContent, $utf8NoBom)
if (Test-Path (Join-Path $root "static")) {
    Copy-Item -Recurse -Force (Join-Path $root "static") (Join-Path $pkgDir "static")
}

# 清理 __pycache__，减小包体积。
$caches = @(Get-ChildItem -LiteralPath $pkgDir -Recurse -Directory -Filter "__pycache__")
foreach ($cache in $caches) {
    $cachePath = (Resolve-Path -LiteralPath $cache.FullName).Path
    if (-not $cachePath.StartsWith($packageRoot, [StringComparison]::OrdinalIgnoreCase)) {
        throw "缓存路径超出了打包目录：$cachePath"
    }
    Remove-Item -LiteralPath $cachePath -Recurse -Force
}

# 启动脚本：双击即可启动；报错时窗口不会一闪而过。
$batPath = Join-Path $pkgDir "启动.bat"
$batContent = @"
@echo off
setlocal
chcp 65001 >nul
title Carrier Registration Workbench
pushd "%~dp0" || (
    echo Could not open the deployment folder. Extract the ZIP to a local drive first.
    pause
    exit /b 1
)

if not exist "%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe" if not exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" if not exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" (
    echo [Warning] Google Chrome was not detected. Install Chrome before using this tool.
)

echo Connect the carrier VPN if required. Keep this window open.
echo Default workbench URL: http://127.0.0.1:8000/
echo.
"runtime\python.exe" -B run.py
set "SERVICE_EXIT_CODE=%errorlevel%"
popd

echo.
echo The service has stopped. If there is an error above, capture a screenshot for support.
pause
exit /b %SERVICE_EXIT_CODE%
"@
# 批处理保持 ASCII，避免 cmd.exe 在部分 Windows 环境下误解析 UTF-8 命令行。
# 仍使用无 BOM 的 CRLF 文件，项目目录和程序日志可使用中文。
$lineEnding = [Environment]::NewLine
[IO.File]::WriteAllText($batPath, (($batContent -replace '\r?\n', $lineEnding) + $lineEnding), $utf8NoBom)

Write-Host "== 6/6 压缩为 zip =="
Compress-Archive -LiteralPath $pkgDir -DestinationPath $zipPath

$workerPath = "app/operators/changsha_mobile/worker"
$requiredFiles = @("启动.bat", "run.py", ".env", "runtime/python.exe", "runtime/node.exe", "static/index.html",
    "$workerPath/dist/platform.js", "$workerPath/dist/modes/api.js", "$workerPath/dist/modes/automation.js",
    "$workerPath/resources/province-city-reference.json", "$workerPath/node_modules/playwright/package.json",
    "$workerPath/node_modules/xlsx/package.json", "$workerPath/node_modules/jszip/package.json")
Add-Type -AssemblyName System.IO.Compression.FileSystem
$archive = [IO.Compression.ZipFile]::OpenRead($zipPath)
try {
    $entries = $archive.Entries.FullName -replace '\\', '/'
    foreach ($file in $requiredFiles) {
        if ($entries -notcontains "$PackageName/$file") { throw "压缩包缺少运行文件：$file" }
    }
} finally {
    $archive.Dispose()
}

if ($KeepExpanded) {
    Write-Host "解压目录：$packageDir"
} else {
    $cleanupPath = (Resolve-Path -LiteralPath $pkgDir).Path
    if (-not [string]::Equals($cleanupPath, "$distRoot$PackageName", [StringComparison]::OrdinalIgnoreCase)) {
        throw "解压目录不在预期的打包路径：$cleanupPath"
    }
    Remove-Item -LiteralPath $cleanupPath -Recurse -Force
}

$sizeMB = [math]::Round((Get-Item -LiteralPath $zipPath).Length / 1MB, 1)
Write-Host "打包完成：$zipPath（约 $sizeMB MB）"
