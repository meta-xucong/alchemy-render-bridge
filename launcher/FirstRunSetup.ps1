[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
[System.Windows.Forms.Application]::EnableVisualStyles()

$package = $PSScriptRoot
$automaticProvider = Test-Path -LiteralPath (Join-Path $package 'provider-onboarding.json') -PathType Leaf
$script:python = $null
$script:prepareProcess = $null
$setupComplete = $false

$form = New-Object System.Windows.Forms.Form
$form.Text = 'RenderBridge 首次运行引导'
$form.StartPosition = 'CenterScreen'
$form.ClientSize = New-Object System.Drawing.Size(710, 490)
$form.MinimumSize = New-Object System.Drawing.Size(720, 520)
$form.Font = New-Object System.Drawing.Font('Microsoft YaHei UI', 9)
$form.AutoScaleMode = 'Dpi'

$intro = New-Object System.Windows.Forms.Label
$intro.Location = New-Object System.Drawing.Point(24, 18)
$intro.Size = New-Object System.Drawing.Size(650, 122)
$intro.Text = "首次使用请依次完成以下步骤。`r`n1. 检测并准备 WebView2、Python 3.12 和程序依赖。`r`n2. 在本机登录要使用的 Codex 账号。`r`n3. 选择本机已配置的 RenderBridge 配置文件，导入节点信息。`r`n新电脑还没有节点配置？请先由服务管理员为本机开通 Alchemy 和 404token 节点；不要复制其他设备的凭据。"
if ($automaticProvider) {
    $intro.Text = "环境准备完成后，请登录本机 Codex，然后继续使用本机 Alchemy 节点。完成 Alchemy 账号绑定后，RenderBridge 会自动登记 404token。继续即授权这台电脑加入专用池，接收 404token 任务。"
}
$form.Controls.Add($intro)

$status = New-Object System.Windows.Forms.TextBox
$status.Multiline = $true
$status.ReadOnly = $true
$status.ScrollBars = 'Vertical'
$status.Location = New-Object System.Drawing.Point(24, 232)
$status.Size = New-Object System.Drawing.Size(650, 172)
$status.Text = '等待开始。'
$form.Controls.Add($status)
function Report([string]$message) { $status.AppendText("`r`n" + $message); $status.Refresh() }

function New-Button([string]$text, [int]$x, [int]$y, [int]$width) {
    $button = New-Object System.Windows.Forms.Button
    $button.Text = $text
    $button.Location = New-Object System.Drawing.Point($x, $y)
    $button.Size = New-Object System.Drawing.Size($width, 38)
    $form.Controls.Add($button)
    return $button
}
$prepare = New-Button '1. 准备离线环境' 24 150 200
$login = New-Button '2. 登录 Codex' 240 150 190
$profile = New-Button '3. 导入本机配置' 446 150 210
if ($automaticProvider) { $profile.Text = '3. 继续使用 Alchemy 节点' }
$close = New-Button '关闭' 574 422 100
$login.Enabled = $false
$profile.Enabled = $false
$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 250

$timer.Add_Tick({
    if (-not $script:prepareProcess.HasExited) { return }
    $timer.Stop()
    try {
        $output = $script:prepareOutput.GetAwaiter().GetResult().Trim()
        $failure = $script:prepareError.GetAwaiter().GetResult().Trim()
        if ($script:prepareProcess.ExitCode -ne 0) {
            Report ('环境准备未完成。' + $failure)
            return
        }
        if (-not (Test-Path -LiteralPath $output -PathType Leaf)) { throw '未找到安装好的 Python。' }
        $script:python = $output
        $login.Enabled = $true
        $profile.Enabled = $true
        Report '环境已就绪。可在本机登录 Codex，再导入已有配置。'
    } catch { Report ('环境准备未完成。' + $_.Exception.Message) }
    finally {
        $script:prepareProcess.Dispose()
        $script:prepareProcess = $null
        $prepare.Enabled = $true
        $close.Enabled = $true
    }
})

$prepare.Add_Click({
    $prepare.Enabled = $false
    $close.Enabled = $false
    $login.Enabled = $false
    $profile.Enabled = $false
    $script:python = $null
    try {
        Report '正在从安装包检查和准备环境。此步骤无需联网。'
        $info = New-Object System.Diagnostics.ProcessStartInfo
        $info.FileName = Join-Path ([Environment]::GetFolderPath('System')) 'WindowsPowerShell\v1.0\powershell.exe'
        $helper = Join-Path $package 'Prepare-RenderBridgeRuntime.ps1'
        $info.Arguments = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' + $helper + '"'
        $info.WorkingDirectory = $package
        $info.UseShellExecute = $false
        $info.CreateNoWindow = $true
        $info.RedirectStandardOutput = $true
        $info.RedirectStandardError = $true
        $info.StandardOutputEncoding = [Text.Encoding]::UTF8
        $info.StandardErrorEncoding = [Text.Encoding]::UTF8
        $script:prepareProcess = [System.Diagnostics.Process]::Start($info)
        $script:prepareOutput = $script:prepareProcess.StandardOutput.ReadToEndAsync()
        $script:prepareError = $script:prepareProcess.StandardError.ReadToEndAsync()
        $timer.Start()
    } catch {
        Report ('无法启动环境准备。' + $_.Exception.Message)
        $prepare.Enabled = $true
        $close.Enabled = $true
    }
})
$login.Add_Click({
    try {
        $codex = Get-Command codex.cmd -ErrorAction SilentlyContinue
        if (-not $codex) { $codex = Get-Command codex.exe -ErrorAction SilentlyContinue }
        if (-not $codex) { $codex = Get-Command codex.ps1 -ErrorAction SilentlyContinue }
        if (-not $codex) { throw '未找到 Codex CLI。请先在本机安装 Codex CLI，再点击此按钮。' }
        if ([IO.Path]::GetExtension($codex.Source) -ieq '.ps1') {
            $powershell = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
            Start-Process -FilePath $powershell -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', ('"' + $codex.Source + '"'), 'login') -Wait
        } else {
            Start-Process -FilePath $codex.Source -ArgumentList 'login' -Wait
        }
        Report '登录窗口已关闭。请确认使用的是本机目标账号，再继续。'
    } catch { Report ('未能启动登录：' + $_.Exception.Message) }
})
$profile.Add_Click({
    try {
        if (-not $script:python) { throw '请先完成环境准备。' }
        $import = Join-Path $package 'Import-RenderBridgeProfile.ps1'
        $defaultAlchemy = Join-Path $env:LOCALAPPDATA 'AlchemyRenderBridge\SharedPool'
        if ($automaticProvider -and (Test-Path -LiteralPath (Join-Path $defaultAlchemy 'agent-state\shared-node.json') -PathType Leaf) -and
            (Test-Path -LiteralPath (Join-Path $defaultAlchemy 'agent.json') -PathType Leaf)) {
            & $import -UseLocalAlchemyNode -Python $script:python
        } else {
            $picker = New-Object System.Windows.Forms.OpenFileDialog
            $picker.Title = '选择本机已有的 takeover.json'
            $picker.Filter = 'RenderBridge 配置 (takeover.json)|takeover.json|JSON 文件 (*.json)|*.json'
            try {
                if ($picker.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) { return }
                & $import -ExistingProfile $picker.FileName -Python $script:python
            } finally { $picker.Dispose() }
        }
        $script:setupComplete = $true
        Report '配置导入完成，即将打开 RenderBridge。'
        $form.Close()
    } catch { Report ('配置未导入：' + $_.Exception.Message) }
})
$close.Add_Click({ $form.Close() })
$form.Add_Shown({ $prepare.PerformClick() })
$form.Add_FormClosing({ param($sender, $e) if ($script:prepareProcess) { $e.Cancel = $true } })
[void]$form.ShowDialog()
$timer.Dispose()
$form.Dispose()
if ($setupComplete) { exit 0 }
exit 1
