[CmdletBinding()]
param(
    [string]$RuntimeRoot = (Join-Path $env:LOCALAPPDATA 'RenderBridge\Runtime')
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName System.IO.Compression.FileSystem

function Test-WebView2 {
    $client = 'Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}'
    foreach ($key in @("HKLM:\SOFTWARE\WOW6432Node\$client", "HKCU:\SOFTWARE\$client")) {
        $raw = (Get-ItemProperty -LiteralPath $key -Name pv -ErrorAction SilentlyContinue).pv
        $version = $null
        if ([version]::TryParse($raw, [ref]$version) -and $version.Major -gt 0) { return $true }
    }
    return $false
}

function Assert-PayloadHash([string]$Path, [string]$Expected) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf) -or
        $Expected -notmatch '\A[a-f0-9]{64}\z' -or
        (Get-FileHash -LiteralPath $Path).Hash -ne $Expected) {
        throw "安装包文件缺失或校验失败：$([IO.Path]::GetFileName($Path))。请重新解压完整安装包。"
    }
}

function Test-BundledPython([string]$Interpreter) {
    if (-not (Test-Path -LiteralPath $Interpreter -PathType Leaf)) { return $false }
    try {
        $null = & $Interpreter -B -c 'import sys, ssl, sqlite3, fastapi, httpx, uvicorn, pydantic_core; from PIL import Image; Image.new(''RGB'', (1, 1)); assert sys.version_info[:2] == (3, 12)' 2>$null
        return ($LASTEXITCODE -eq 0)
    } catch { return $false }
}

$architecture = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
if ($architecture -ine 'AMD64') { throw '此安装包需要 Windows x64。' }
$payload = Join-Path $PSScriptRoot 'runtime'
$checksums = Get-Content -LiteralPath (Join-Path $payload 'sha256.json') -Raw | ConvertFrom-Json
$archive = Join-Path $payload 'Python312-x64.zip'
Assert-PayloadHash $archive $checksums.'Python312-x64.zip'

$root = [IO.Path]::GetFullPath($RuntimeRoot).TrimEnd('\')
[void][IO.Directory]::CreateDirectory($root)
$target = Join-Path $root ('python312-' + $checksums.'Python312-x64.zip'.ToLowerInvariant())
$interpreter = Join-Path $target 'python.exe'
$lockPath = Join-Path $root 'install.lock'
try {
    $lock = [IO.File]::Open($lockPath, 'OpenOrCreate', 'ReadWrite', 'None')
} catch [IO.IOException] {
    throw '另一个 RenderBridge 引导正在准备运行环境。请等待它结束后重试。'
}
try {
    if (-not (Test-BundledPython $interpreter)) {
        if (Test-Path -LiteralPath $target) { throw "已安装的专用 Python 损坏。请关闭使用它的程序，将此目录移走后重试：$target" }
        $stage = Join-Path $root ('staging-' + [guid]::NewGuid().ToString('N'))
        try {
            [IO.Compression.ZipFile]::ExtractToDirectory($archive, $stage)
            if (-not (Test-BundledPython (Join-Path $stage 'python.exe'))) {
                throw '包内 Python 或 Worker 依赖无法加载。请检查系统要求和安装包完整性。'
            }
            [IO.Directory]::Move($stage, $target)
        } finally {
            if (Test-Path -LiteralPath $stage -PathType Container) {
                $resolved = (Resolve-Path -LiteralPath $stage).ProviderPath
                if ($resolved -ieq $stage -and (Split-Path -Parent $resolved) -ieq $root) {
                    Remove-Item -LiteralPath $resolved -Recurse -Force
                }
            }
        }
    }

    if (-not (Test-WebView2)) {
        $installer = Join-Path $payload 'WebView2-Evergreen-x64.exe'
        Assert-PayloadHash $installer $checksums.'WebView2-Evergreen-x64.exe'
        $process = Start-Process -FilePath $installer -ArgumentList '/silent', '/install' -PassThru -WindowStyle Hidden
        try {
            $process.WaitForExit()
            if ($process.ExitCode -in @(1641, 3010)) { throw '请重启 Windows，再打开 RenderBridge 继续设置。' }
            if (-not (Test-WebView2)) {
                throw "未检测到 WebView2 Runtime。微软离线安装器退出码：$($process.ExitCode)。"
            }
        } finally { $process.Dispose() }
    }
    Write-Output $interpreter
} finally {
    $lock.Dispose()
}
