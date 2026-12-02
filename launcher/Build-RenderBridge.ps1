[CmdletBinding()]
param(
    [string]$OutputZip = (Join-Path $PSScriptRoot '../dist/RenderBridge-v1.1-win-x64.zip'),
    [string]$VerifiedSdkPackage,
    [Parameter(Mandatory)][string]$BuildPython,
    [Parameter(Mandatory)][string]$PythonEmbedZip,
    [Parameter(Mandatory)][string]$WebView2OfflineInstaller,
    [Parameter(Mandatory)][string]$WheelDirectory,
    [string]$ProviderPoolOrigin,
    [switch]$IncludeWorkingTreeWorkerChanges
)

$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$OutputZip = [IO.Path]::GetFullPath($ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputZip))
if ([IO.Path]::GetExtension($OutputZip) -ine '.zip' -or (Test-Path -LiteralPath $OutputZip)) {
    throw 'Choose a new .zip output path.'
}
$csc = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
if (-not (Test-Path -LiteralPath $csc -PathType Leaf)) { throw 'The x64 .NET Framework compiler is required.' }

Add-Type -AssemblyName System.IO.Compression.FileSystem
$temp = [IO.Path]::GetFullPath([IO.Path]::GetTempPath()).TrimEnd('\')
$scratch = Join-Path $temp ('rb-' + [Guid]::NewGuid().ToString('N').Substring(0, 12))
New-Item -ItemType Directory -Path $scratch | Out-Null
try {
    $payload = Join-Path $scratch 'package'
    $sdk = Join-Path $scratch 'sdk'
    $sdkArchive = Join-Path $scratch 'webview2.nupkg'
    $baseArchive = Join-Path $scratch 'worker-source.zip'
    $archive = Join-Path $scratch 'RenderBridge.zip'
    New-Item -ItemType Directory -Path $payload | Out-Null

    $version = '1.0.4370.26'
    $sdkUrl = "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/$version/microsoft.web.webview2.$version.nupkg"
    if ($VerifiedSdkPackage) {
        New-Item -ItemType Directory -Path $sdk | Out-Null
        $archiveReader = [IO.Compression.ZipFile]::OpenRead((Resolve-Path -LiteralPath $VerifiedSdkPackage).Path)
        try {
            $hashes = [ordered]@{
                'Microsoft.Web.WebView2.Core.dll' = '43319ABB99F77A74CC7E05C987E8E3DC9029BFD95BB2BBB9EEF61C4976998313'
                'Microsoft.Web.WebView2.WinForms.dll' = 'AD7FA76950F997368C17E8CC83CBAA2E75F8F9B4E66AD793CED7DB82CB66CAEC'
                'WebView2Loader.dll' = '37996D81F0F3A13E93549F74F722FCE25D70B00E93E4A470C34B75D7231BFD1D'
                'WebView2-SDK-LICENSE.txt' = '0AF8F1B807512AAE39C2AC1AA4D0CAE65CABECB6FD554B8439A5162A0D6ECA55'
            }
            foreach ($name in $hashes.Keys) {
                $entry = $archiveReader.GetEntry($name)
                if (!$entry) { throw "SDK file missing in verified package: $name" }
                $output = Join-Path $sdk $name
                [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $output)
                if ((Get-FileHash -LiteralPath $output -Algorithm SHA256).Hash -ne $hashes[$name]) {
                    throw "WebView2 SDK checksum mismatch: $name"
                }
            }
        } finally {
            $archiveReader.Dispose()
        }
        $core = Join-Path $sdk 'Microsoft.Web.WebView2.Core.dll'
        $forms = Join-Path $sdk 'Microsoft.Web.WebView2.WinForms.dll'
        $loader = Join-Path $sdk 'WebView2Loader.dll'
        $sdkLicense = Join-Path $sdk 'WebView2-SDK-LICENSE.txt'
    } else {
        Invoke-WebRequest -UseBasicParsing -Uri $sdkUrl -OutFile $sdkArchive
        $expectedHash = '1C0DACAC84B70109B3FD42F90C53A0BA942ABC3A87590D7A4E0CCD86E4A06CF4'
        if ((Get-FileHash -LiteralPath $sdkArchive -Algorithm SHA256).Hash -ne $expectedHash) {
            throw 'WebView2 SDK checksum mismatch.'
        }
        [IO.Compression.ZipFile]::ExtractToDirectory($sdkArchive, $sdk)
        $core = Join-Path $sdk 'lib/net462/Microsoft.Web.WebView2.Core.dll'
        $forms = Join-Path $sdk 'lib/net462/Microsoft.Web.WebView2.WinForms.dll'
        $loader = Join-Path $sdk 'runtimes/win-x64/native/WebView2Loader.dll'
        $sdkLicense = Join-Path $sdk 'LICENSE.txt'
    }

    $revision = & git -C $repo rev-parse --verify HEAD
    if ($LASTEXITCODE) { throw 'Build from a Git checkout.' }
    & git -C $repo -c core.autocrlf=false archive --format=zip "--output=$baseArchive" $revision src/render_bridge
    if ($LASTEXITCODE) { throw 'Cannot export the committed Worker source.' }
    $workerOverlay = Join-Path $scratch 'worker-overlay.patch'
    if ($IncludeWorkingTreeWorkerChanges) {
        $untracked = & git -C $repo ls-files --others --exclude-standard -- src/render_bridge
        if ($LASTEXITCODE -or $untracked) { throw 'Review and stage new Worker source files before building with an overlay.' }
        & git -C $repo diff --binary "--output=$workerOverlay" HEAD -- src/render_bridge
        if ($LASTEXITCODE) { throw 'Cannot export the working-tree Worker changes.' }
        if ((Get-Item -LiteralPath $workerOverlay).Length -gt 0) {
            [IO.File]::WriteAllText((Join-Path $payload 'worker-overlay-sha256.txt'),
                (Get-FileHash -LiteralPath $workerOverlay).Hash + [Environment]::NewLine)
        }
    }
    foreach ($kind in @('pool', 'pull')) {
        $worker = Join-Path $payload "workers/$kind"
        New-Item -ItemType Directory -Path $worker -Force | Out-Null
        [IO.Compression.ZipFile]::ExtractToDirectory($baseArchive, $worker)
        if (Test-Path -LiteralPath (Join-Path $payload 'worker-overlay-sha256.txt')) {
            & git -C $worker -c core.autocrlf=false apply --whitespace=nowarn $workerOverlay
            if ($LASTEXITCODE) { throw 'Cannot apply working-tree Worker changes to the release payload.' }
        }
        $patch = Join-Path $PSScriptRoot "worker-patches/$kind.patch"
        $workerSource = Join-Path $worker 'src'
        & git -C $workerSource -c core.autocrlf=false apply --whitespace=nowarn $patch
        if ($LASTEXITCODE) { throw "The $kind Worker patch needs to be updated for $revision." }
    }
    [IO.File]::WriteAllText((Join-Path $payload 'source-revision.txt'), $revision + [Environment]::NewLine)
    Copy-Item -LiteralPath (Join-Path $repo 'requirements-runtime.txt') -Destination $payload
    if ($ProviderPoolOrigin) {
        $origin = $null
        if (-not [uri]::TryCreate($ProviderPoolOrigin, [UriKind]::Absolute, [ref]$origin) -or
            $origin.Scheme -ne 'https' -or !$origin.Host -or $origin.AbsolutePath -notin @('/', '/renderbridge-pool') -or
            $origin.UserInfo -or $origin.Query -or $origin.Fragment) {
            throw 'Automatic provider enrollment requires a trusted HTTPS origin.'
        }
        $onboarding = @{origin = $origin.GetLeftPart([UriPartial]::Path).TrimEnd('/')} | ConvertTo-Json
        [IO.File]::WriteAllText((Join-Path $payload 'provider-onboarding.json'), $onboarding)
    }

    $runtimePayload = Join-Path $payload 'runtime'
    $pythonStage = Join-Path $scratch 'python'
    New-Item -ItemType Directory -Path $runtimePayload | Out-Null
    $pythonArchive = (Resolve-Path -LiteralPath $PythonEmbedZip).Path
    # CPython 3.12.10 official Windows x64 embeddable distribution.
    if ((Get-FileHash -LiteralPath $pythonArchive).Hash -ne '4ACBED6DD1C744B0376E3B1CF57CE906F9DC9E95E68824584C8099A63025A3C3') {
        throw 'The CPython x64 embedding archive does not match the pinned release.'
    }
    $installer = Get-Item -LiteralPath $WebView2OfflineInstaller
    $signature = Get-AuthenticodeSignature -LiteralPath $installer.FullName
    # Pinned x64 standalone payload from the Microsoft LinkId=2124701 download.
    $webviewHash = '45769D66809A9652050F8A91AB5329881B65CC4123FE7C733841DEEFBEF91BF6'
    if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notmatch '^CN=Microsoft Corporation(?:,|$)' -or
        (Get-FileHash -LiteralPath $installer.FullName).Hash -ne $webviewHash) {
        throw 'Supply a verified Microsoft Evergreen Standalone Installer for x64, not the online bootstrapper.'
    }
    Copy-Item -LiteralPath $installer.FullName -Destination (Join-Path $runtimePayload 'WebView2-Evergreen-x64.exe')

    [IO.Compression.ZipFile]::ExtractToDirectory($pythonArchive, $pythonStage)
    $sitePackages = Join-Path $pythonStage 'Lib/site-packages'
    $wheelPath = (Resolve-Path -LiteralPath $WheelDirectory).Path
    $buildInterpreter = (Resolve-Path -LiteralPath $BuildPython).Path
    & $buildInterpreter -c 'import sys,sysconfig; sys.exit(0 if sys.version_info[:2] == (3,12) and sysconfig.get_platform() == ''win-amd64'' else 1)'
    if ($LASTEXITCODE) { throw 'BuildPython must be Windows CPython 3.12 x64.' }
    $pipArgs = @('--isolated', 'install', '--disable-pip-version-check', '--no-input', '--no-index', '--no-cache-dir',
        '--find-links', $wheelPath, '--only-binary=:all:', '--require-hashes', '--no-compile', '--target', $sitePackages,
        '-r', (Join-Path $payload 'requirements-runtime.txt'))
    & $buildInterpreter -m pip @pipArgs
    if ($LASTEXITCODE) { throw 'Cannot build the offline runtime from the locked Windows wheels.' }
    [IO.File]::WriteAllLines((Join-Path $pythonStage 'python312._pth'), @('python312.zip', '.', 'Lib\site-packages'))
    & (Join-Path $pythonStage 'python.exe') -B -c 'import ssl, sqlite3, fastapi, httpx, uvicorn, pydantic_core; from PIL import Image; Image.new(''RGB'', (1, 1))'
    if ($LASTEXITCODE) { throw 'The bundled Python failed its native dependency check.' }
    [IO.Compression.ZipFile]::CreateFromDirectory($pythonStage, (Join-Path $runtimePayload 'Python312-x64.zip'))
    $checksums = [ordered]@{}
    foreach ($name in @('Python312-x64.zip', 'WebView2-Evergreen-x64.exe')) {
        $checksums[$name] = (Get-FileHash -LiteralPath (Join-Path $runtimePayload $name)).Hash
    }
    [IO.File]::WriteAllText((Join-Path $runtimePayload 'sha256.json'), ($checksums | ConvertTo-Json))

    $exe = Join-Path $payload 'RenderBridge.exe'
    $icon = Join-Path $PSScriptRoot 'theme/RenderBridge.ico'
    $manifest = Join-Path $PSScriptRoot 'RenderBridge.manifest'
    $compile = @('/nologo', '/codepage:65001', '/platform:x64', '/target:winexe', '/define:TAKEOVER_V11',
        "/win32manifest:$manifest", "/win32icon:$icon", "/out:$exe", "/reference:$core", "/reference:$forms",
        '/reference:System.dll', '/reference:System.Core.dll', '/reference:System.Drawing.dll',
        '/reference:System.Windows.Forms.dll', '/reference:System.Management.dll', '/reference:System.Net.Http.dll',
        '/reference:System.Web.Extensions.dll')
    $sources = @('RenderBridgeLauncher.cs', 'GlassTheme.cs', 'takeover/TakeoverRuntime.cs') |
        ForEach-Object { Join-Path $PSScriptRoot $_ }
    & $csc @compile @sources
    if ($LASTEXITCODE -or -not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw 'Manager compilation failed.' }

    Copy-Item -LiteralPath @($core, $forms, $loader, $icon) -Destination $payload
    Copy-Item -LiteralPath $sdkLicense -Destination (Join-Path $payload 'WebView2-SDK-LICENSE.txt')
    $files = @('RenderBridge.exe.config', 'dashboard.css', 'dashboard.js', 'provider_stats.py', 'provider_stats.js',
        'takeover/managed_worker.py', 'takeover/managed_account.py', 'Import-RenderBridgeProfile.ps1', 'FirstRunSetup.ps1',
        'Prepare-RenderBridgeRuntime.ps1', 'README.md', 'theme/RenderBridge-logo.png')
    $files | ForEach-Object { Copy-Item -LiteralPath (Join-Path $PSScriptRoot $_) -Destination $payload }
    New-Item -ItemType Directory -Path (Join-Path $payload 'theme') | Out-Null
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'theme/dashboard-lines.webp') -Destination (Join-Path $payload 'theme')

    [IO.Compression.ZipFile]::CreateFromDirectory($payload, $archive, [IO.Compression.CompressionLevel]::Optimal, $false)
    [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($OutputZip)) | Out-Null
    Copy-Item -LiteralPath $archive -Destination $OutputZip
    Get-FileHash -LiteralPath $OutputZip -Algorithm SHA256
} finally {
    $resolvedScratch = (Resolve-Path -LiteralPath $scratch).Path
    if ($resolvedScratch -ieq $scratch -and (Split-Path -Parent $resolvedScratch) -ieq $temp) {
        Remove-Item -LiteralPath $resolvedScratch -Recurse -Force -ErrorAction Continue
    }
}
