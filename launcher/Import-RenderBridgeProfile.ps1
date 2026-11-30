[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$ExistingProfile,
    [string]$Python,
    [string]$ProviderPoolBindingUrl,
    [switch]$LocalProviderBindingPool
)

$ErrorActionPreference = 'Stop'
if ($LocalProviderBindingPool -and $ProviderPoolBindingUrl) { throw 'Choose one provider binding pool.' }
if ($ProviderPoolBindingUrl) {
    $binding = $null
    if (-not [Uri]::TryCreate($ProviderPoolBindingUrl, [UriKind]::Absolute, [ref]$binding) -or
        $binding.Scheme -ne 'https' -or !$binding.Host -or $binding.AbsolutePath -ne '/' -or
        $binding.UserInfo -or $binding.Query -or $binding.Fragment) {
        throw 'The dedicated provider binding pool must be a trusted HTTPS origin.'
    }
}
if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot 'RenderBridge.exe') -PathType Leaf)) {
    throw 'Run this script from the extracted RenderBridge package.'
}
$target = Join-Path $PSScriptRoot 'takeover.json'
$stats = Join-Path $PSScriptRoot 'provider-stats.json'
if ((Test-Path -LiteralPath $target) -or (Test-Path -LiteralPath $stats)) {
    throw 'Extract a new package directory to import a profile.'
}

function Resolve-LocalPath([string]$Path, [string]$PathType) {
    if (-not [IO.Path]::IsPathRooted($Path) -or -not (Test-Path -LiteralPath $Path -PathType $PathType)) {
        throw "A required local $PathType is missing. Check the existing profile and Python environment."
    }
    return (Resolve-Path -LiteralPath $Path).Path
}

$data = Get-Content -LiteralPath $ExistingProfile -Raw -Encoding UTF8 | ConvertFrom-Json
$pool = @($data.Routes | Where-Object Kind -ceq 'pool')
$pull = @($data.Routes | Where-Object Kind -ceq 'pull')
if ($data.Version -ne 1 -or $data.Mode -cne 'existing' -or
    @($data.Routes).Count -ne 2 -or $pool.Count -ne 1 -or $pull.Count -ne 1) {
    throw 'A version 1 existing profile with one pool and one pull route is required.'
}
$profile = [ordered]@{
    Version = 1
    Mode = 'existing'
    CodexHome = Resolve-LocalPath $data.CodexHome 'Container'
    Routes = @()
}
foreach ($route in $data.Routes) {
    $source = Join-Path $PSScriptRoot "workers/$($route.Kind)/src"
    $runtime = $route.Python
    if ($Python) { $runtime = $Python }
    $entry = [ordered]@{
        Kind = $route.Kind
        Python = Resolve-LocalPath $runtime 'Leaf'
        SourceDir = Resolve-LocalPath $source 'Container'
        StateDir = Resolve-LocalPath $route.StateDir 'Container'
        AgentConfig = Resolve-LocalPath $route.AgentConfig 'Leaf'
        StatusUrl = $route.StatusUrl
        IntervalSeconds = $route.IntervalSeconds
    }
    if ($route.Kind -eq 'pull') {
        $entry.BridgeUrl = $route.BridgeUrl
        $entry.BindingId = $route.BindingId
        $entry.NodeTokenFile = Resolve-LocalPath $route.NodeTokenFile 'Leaf'
        $entry.StatsTokenFile = Resolve-LocalPath $route.StatsTokenFile 'Leaf'
        if ($route.NodeAccessKeyFile) { $entry.NodeAccessKeyFile = Resolve-LocalPath $route.NodeAccessKeyFile 'Leaf' }
        $entry.FastUploadRetry = [bool]$route.FastUploadRetry
        $statsData = [ordered]@{base_url=$entry.BridgeUrl; binding_id=$entry.BindingId; token_file=$entry.StatsTokenFile}
        if ($ProviderPoolBindingUrl) { $statsData.provider_binding_pool = $binding.GetLeftPart([UriPartial]::Authority) }
        if ($LocalProviderBindingPool) { $statsData.local_provider_binding_pool = $true }
    }
    $profile.Routes += $entry
}

# Publish the launch profile last so the manager cannot read a partial import.
$lock = [IO.File]::Open((Join-Path $PSScriptRoot 'profile-import.lock'), 'CreateNew', 'Write', 'None')
$tmp = $target + '.new'
try {
    if ((Test-Path -LiteralPath $target) -or (Test-Path -LiteralPath $stats) -or (Test-Path -LiteralPath $tmp)) {
        throw 'The package directory already contains a profile or incomplete import.'
    }
    [IO.File]::WriteAllText($tmp, ($profile | ConvertTo-Json -Depth 5))
    [IO.File]::WriteAllText($stats, ($statsData | ConvertTo-Json))
    [IO.File]::Move($tmp, $target)
} finally {
    $lock.Dispose()
    Remove-Item -LiteralPath $lock.Name
}
Write-Output 'Profile imported. The manager can now be opened when the existing managed workers are idle and have exited.'
