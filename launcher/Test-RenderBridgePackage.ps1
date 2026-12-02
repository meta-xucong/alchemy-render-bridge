[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Zip,
    [Parameter(Mandatory)][string]$Python,
    [Parameter(Mandatory)][string]$OutputDirectory
)

$ErrorActionPreference = 'Stop'
$zipPath = (Resolve-Path -LiteralPath $Zip).Path
$pythonPath = (Resolve-Path -LiteralPath $Python).Path
$root = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)
if (Test-Path -LiteralPath $root) { throw 'Choose a fresh simulation directory.' }
New-Item -ItemType Directory -Path $root | Out-Null
Add-Type -AssemblyName System.IO.Compression.FileSystem
$package = Join-Path $root 'extracted'
[IO.Compression.ZipFile]::ExtractToDirectory($zipPath, $package)

$csc = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
$harness = Join-Path $root 'Test-RenderBridgeLifecycle.exe'
$references = @('System.dll', 'System.Core.dll', 'System.Drawing.dll', 'System.Windows.Forms.dll', 'System.Web.Extensions.dll') |
    ForEach-Object { '/reference:' + $_ }
$references += @('Microsoft.Web.WebView2.Core.dll', 'Microsoft.Web.WebView2.WinForms.dll') |
    ForEach-Object { '/reference:' + (Join-Path $package $_) }
& $csc /nologo /codepage:65001 /platform:x64 /target:exe "/out:$harness" @references (Join-Path $PSScriptRoot 'Test-RenderBridgeLifecycle.cs')
if ($LASTEXITCODE) { throw 'Lifecycle harness compilation failed.' }

$oldSource = $env:PYTHONPATH
try {
    $env:PYTHONPATH = Join-Path $package 'workers/pull/src'
    # The embeddable interpreter ignores PYTHONPATH. Keep the fixture usable with
    # both the packaged interpreter and a conventional developer Python.
    $bootstrap = 'import runpy, sys; sys.path.insert(0, sys.argv.pop(1)); script = sys.argv.pop(1); runpy.run_path(script, run_name=''__main__'')'
    & $pythonPath -B -c $bootstrap $env:PYTHONPATH (Join-Path $PSScriptRoot 'takeover/acceptance.py') (Join-Path $root 'fixture') $package $harness
    if ($LASTEXITCODE) { throw "Package simulation failed. See $root." }
} finally {
    $env:PYTHONPATH = $oldSource
}
