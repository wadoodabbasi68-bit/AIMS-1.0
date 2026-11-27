param(
    [ValidateSet('Debug','Release')][string]$Configuration = 'Release',
    [string]$Platform = 'x64',
    [switch]$SkipDriver
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

Write-Host 'AIMS ORBIT v1.3.1 - Windows Game Runtime build'
Write-Host 'The external mapper is supplied separately; this build does not map or load the driver.'

if (-not $SkipDriver) {
    & (Join-Path $Root 'build_game_runtime.ps1') -Configuration $Configuration -Platform $Platform
} else {
    Write-Host 'Skipping WDK driver build.'
}

$Required = @(
    'src\aim_assist_studio.py',
    'src\aims_orbit_next\shared_runtime_channel.py',
    'driver\runtime\AimsOrbitGameRuntime.c',
    'driver\runtime\AimsOrbitGameRuntime.vcxproj',
    'data\dumps\AllDumpedRVA.txt',
    'data\dumps\TYPEINFO_DUMP.txt'
)
foreach ($RelativePath in $Required) {
    $Path = Join-Path $Root $RelativePath
    if (-not (Test-Path $Path)) { throw "Required runtime file missing: $Path" }
}

$ManifestAudit = Join-Path $Root 'tools\audit_manifest.py'
if (Test-Path $ManifestAudit) {
    python $ManifestAudit
    if ($LASTEXITCODE -ne 0) { throw 'Native launcher integrity manifest is stale or invalid.' }
}

Write-Host 'Runtime source/package checks passed.'
Write-Host 'Launch run_aim_studio.bat after the signed runtime driver is loaded.'
