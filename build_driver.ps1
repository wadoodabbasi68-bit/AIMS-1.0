param(
    [ValidateSet('Debug','Release')][string]$Configuration = 'Release',
    [string]$Platform = 'x64'
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$BuildScript = Join-Path $Root 'build_game_runtime.ps1'

if (-not (Test-Path $BuildScript)) {
    throw "Game Runtime build script not found: $BuildScript"
}

& $BuildScript -Configuration $Configuration -Platform $Platform
