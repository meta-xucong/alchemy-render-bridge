param([Parameter(Mandatory)][string]$FixtureRoot, [switch]$ReportOnly)
$ErrorActionPreference = 'Stop'
$path = (Resolve-Path -LiteralPath $FixtureRoot).Path
$marker = Join-Path $path '.renderbridge-simulation'
$profilePath = Join-Path $path 'manager/takeover.json'
if (!(Test-Path -LiteralPath $marker -PathType Leaf) -or
    (Get-Content -LiteralPath $marker -Raw) -cne 'synthetic-loopback-only' -or
    !(Test-Path -LiteralPath $profilePath -PathType Leaf) -or
    (Get-Content -LiteralPath $profilePath -Raw | ConvertFrom-Json).Mode -cne 'simulation') {
    throw 'Missing simulation fixture'
}
$wanted = @((Join-Path $path 'pool-worker'),(Join-Path $path 'pull-worker'))
$viewer = Join-Path $path 'manager/provider_stats.py'
$webviewData = Join-Path $path 'manager/webview-test-data'
$workers = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='msedgewebview2.exe'") | Where-Object {
    $line = $_.CommandLine
    $line -and ($line.IndexOf('"' + $viewer + '"', [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
        ($_.Name -eq 'msedgewebview2.exe' -and $line.IndexOf($webviewData, [StringComparison]::OrdinalIgnoreCase) -ge 0) -or
        (($line.Contains('render_bridge.agent.pool_node') -or $line.Contains('render_bridge.agent.hatchet_sidecar')) -and
        ($line.IndexOf('"' + $wanted[0] + '"', [StringComparison]::OrdinalIgnoreCase) -ge 0 -or
         $line.IndexOf('"' + $wanted[1] + '"', [StringComparison]::OrdinalIgnoreCase) -ge 0)))
}
if ($ReportOnly) { @($workers).Count; return }
foreach ($worker in $workers) {
    $current = Get-CimInstance Win32_Process -Filter ('ProcessId=' + $worker.ProcessId)
    if ($current -and $current.CommandLine -eq $worker.CommandLine) {
        Stop-Process -Id $worker.ProcessId -Force -ErrorAction SilentlyContinue
    }
}
