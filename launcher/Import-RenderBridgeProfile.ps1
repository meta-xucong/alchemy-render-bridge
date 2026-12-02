[CmdletBinding(DefaultParameterSetName='Import')]
param(
    [Parameter(Mandatory, ParameterSetName='Import')][string]$ExistingProfile,
    [Parameter(Mandatory, ParameterSetName='LocalAlchemy')][switch]$UseLocalAlchemyNode,
    [string]$Python,
    [string]$ProviderPoolBindingUrl,
    [switch]$LocalProviderBindingPool,
    [switch]$AutomaticProviderBinding
)

$ErrorActionPreference = 'Stop'
$onboarding = Join-Path $PSScriptRoot 'provider-onboarding.json'
if (Test-Path -LiteralPath $onboarding -PathType Leaf) {
    if ($ProviderPoolBindingUrl -or $LocalProviderBindingPool) { throw 'This package already defines its provider pool.' }
    $ProviderPoolBindingUrl = (Get-Content -LiteralPath $onboarding -Raw -Encoding UTF8 | ConvertFrom-Json).origin
    $AutomaticProviderBinding = $true
}
if ($LocalProviderBindingPool -and $ProviderPoolBindingUrl) { throw 'Choose one provider binding pool.' }
if ($AutomaticProviderBinding -and -not $ProviderPoolBindingUrl) { throw 'Automatic enrollment requires a trusted provider pool origin.' }
if ($ProviderPoolBindingUrl) {
    $binding = $null
    if (-not [Uri]::TryCreate($ProviderPoolBindingUrl, [UriKind]::Absolute, [ref]$binding) -or
        $binding.Scheme -ne 'https' -or !$binding.Host -or
        ($binding.AbsolutePath -ne '/' -and (-not $AutomaticProviderBinding -or $binding.AbsolutePath -ne '/renderbridge-pool')) -or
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

if ($UseLocalAlchemyNode) {
    if (-not $AutomaticProviderBinding -or -not $Python) { throw 'The prepared Python and automatic pool are required.' }
    $localAlchemy = Join-Path $env:LOCALAPPDATA 'AlchemyRenderBridge\SharedPool'
    $alchemyState = Join-Path $localAlchemy 'agent-state'
    if (-not (Test-Path -LiteralPath (Join-Path $alchemyState 'shared-node.json') -PathType Leaf)) {
        throw 'The Alchemy node has not yet been registered on this computer.'
    }
    $codexDirectory = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE '.codex' }
    $data = [pscustomobject]@{Version=1; Mode='existing'; CodexHome=$codexDirectory; Routes=@(
        [pscustomobject]@{Kind='pool'; StateDir=$alchemyState; AgentConfig=(Join-Path $localAlchemy 'agent.json');
            StatusUrl='http://127.0.0.1:8766/api/status'; IntervalSeconds=2}
    )}
} else {
    $data = Get-Content -LiteralPath $ExistingProfile -Raw -Encoding UTF8 | ConvertFrom-Json
}
$pool = @($data.Routes | Where-Object Kind -ceq 'pool')
$pull = @($data.Routes | Where-Object Kind -ceq 'pull')
if ($data.Version -ne 1 -or $data.Mode -cne 'existing' -or
    $pool.Count -ne 1 -or @($data.Routes).Count -ne $pool.Count + $pull.Count -or
    $pull.Count -gt 1 -or (-not $AutomaticProviderBinding -and $pull.Count -ne 1)) {
    throw 'An existing Alchemy route is required. The legacy provider mode also requires a pull route.'
}
$profile = [ordered]@{
    Version = 1
    Mode = 'existing'
    CodexHome = Resolve-LocalPath $data.CodexHome 'Container'
    Routes = @()
}
$selectedRoutes = if ($AutomaticProviderBinding) { $pool } else { $data.Routes }
foreach ($route in $selectedRoutes) {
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
if ($AutomaticProviderBinding) {
    $parent = $profile.Routes[0]
    $parentStatus = [uri]$parent.StatusUrl
    if ($parentStatus.Host -ne '127.0.0.1' -or $parentStatus.Scheme -ne 'http' -or
        $parentStatus.AbsolutePath -ne '/api/status' -or $parentStatus.Port -eq 8768) {
        throw 'The Alchemy status URL must be loopback and must leave port 8768 available for 404token.'
    }
    $origin = $binding.GetLeftPart([UriPartial]::Path).TrimEnd('/')
    $keyBytes = [Text.Encoding]::UTF8.GetBytes($origin + "|" + $parent.StateDir.ToUpperInvariant())
    $sha = [Security.Cryptography.SHA256]::Create()
    try { $key = [BitConverter]::ToString($sha.ComputeHash($keyBytes)).Replace('-', '').Substring(0, 24) }
    finally { $sha.Dispose() }
    $state = Join-Path $env:LOCALAPPDATA ('RenderBridge\ProviderNodes\' + $key)
    [void][IO.Directory]::CreateDirectory($state)
    $profile.Routes += [ordered]@{
        Kind = 'pull'
        Python = $parent.Python
        SourceDir = Resolve-LocalPath (Join-Path $PSScriptRoot 'workers/pull/src') 'Container'
        StateDir = $state
        AgentConfig = $parent.AgentConfig
        StatusUrl = 'http://127.0.0.1:8768/api/status'
        IntervalSeconds = 0.5
        BridgeUrl = $origin
        AutomaticProviderBinding = $true
    }
}

# Publish the launch profile last so the manager cannot read a partial import.
$lock = [IO.File]::Open((Join-Path $PSScriptRoot 'profile-import.lock'), 'CreateNew', 'Write', 'None')
$tmp = $target + '.new'
try {
    if ((Test-Path -LiteralPath $target) -or (Test-Path -LiteralPath $stats) -or (Test-Path -LiteralPath $tmp)) {
        throw 'The package directory already contains a profile or incomplete import.'
    }
    [IO.File]::WriteAllText($tmp, ($profile | ConvertTo-Json -Depth 5))
    if (-not $AutomaticProviderBinding) { [IO.File]::WriteAllText($stats, ($statsData | ConvertTo-Json)) }
    [IO.File]::Move($tmp, $target)
} finally {
    $lock.Dispose()
    Remove-Item -LiteralPath $lock.Name
}
Write-Output 'Profile imported. The manager can now be opened when the existing managed workers are idle and have exited.'
