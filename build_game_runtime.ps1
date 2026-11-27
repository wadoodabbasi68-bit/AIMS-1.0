param(
    [ValidateSet('Debug','Release')][string]$Configuration = 'Release',
    [string]$Platform = 'x64'
)
$ErrorActionPreference = 'Stop'
$project = Join-Path $PSScriptRoot 'driver\runtime\AimsOrbitGameRuntime.vcxproj'
if (-not (Test-Path $project)) { throw "Project not found: $project" }
$msbuild = Get-Command msbuild.exe -ErrorAction SilentlyContinue
if (-not $msbuild) { throw 'Run from a Visual Studio Developer PowerShell with the WDK installed (msbuild.exe was not found).' }
& $msbuild.Source $project /m /t:Build "/p:Configuration=$Configuration" "/p:Platform=$Platform" "/p:SignMode=Off" /v:minimal
if ($LASTEXITCODE -ne 0) { throw "AimsOrbitGameRuntime build failed with exit code $LASTEXITCODE" }
$output = Join-Path $PSScriptRoot "bin\runtime\$Configuration\AimsOrbitGameRuntime.sys"
if (-not (Test-Path $output)) { throw "MSBuild completed but the driver image is missing: $output" }
Write-Host "Built: $output"
Get-Item $output | Format-List FullName,Length,LastWriteTime
Get-FileHash $output -Algorithm SHA256 | Format-List
