[CmdletBinding(SupportsShouldProcess=$true)]
param([string]$Path = (Split-Path -Parent $PSScriptRoot))
$ErrorActionPreference = "Stop"
$resolved = (Resolve-Path -LiteralPath $Path).Path
$current = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$system = "NT AUTHORITY\SYSTEM"
$admins = "BUILTIN\Administrators"
if ($PSCmdlet.ShouldProcess($resolved, "Restrict NTFS access to current user, SYSTEM and local Administrators")) {
    & icacls.exe $resolved /inheritance:r | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Failed to disable inherited ACLs." }
    & icacls.exe $resolved /grant:r "${current}:(OI)(CI)F" "${system}:(OI)(CI)F" "${admins}:(OI)(CI)F" /T /C | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "Failed to apply workspace ACLs." }
}
Write-Host "Workspace ACLs restricted for: $current, SYSTEM, Administrators"
Write-Warning "Local administrators and the host OS retain control. Use BitLocker for at-rest protection; ACLs do not protect against a compromised administrator or kernel."
