[CmdletBinding(SupportsShouldProcess=$true)]
param(
    [Parameter(Mandatory=$true)]
    [ValidateScript({ Test-Path -LiteralPath $_ -PathType Leaf })]
    [string]$WindowsIso,
    [string]$VMName = "AIMS-ORBIT-Lab",
    [string]$Root = "$env:PUBLIC\Documents\Hyper-V\AIMS-ORBIT-Lab",
    [UInt64]$MemoryStartupBytes = 8GB,
    [UInt64]$VHDSizeBytes = 100GB,
    [int]$CPUCount = 4
)

$ErrorActionPreference = "Stop"
if (-not (Get-Command New-VM -ErrorAction SilentlyContinue)) {
    throw "Hyper-V PowerShell cmdlets are unavailable. Enable the Hyper-V feature on a supported Windows edition."
}
$existingVm = Get-VM -Name $VMName -ErrorAction SilentlyContinue
if ($null -ne $existingVm) {
    throw "A VM named '$VMName' already exists. Choose another name or inspect the existing VM first."
}

New-Item -ItemType Directory -Path $Root -Force | Out-Null
$switchName = "$VMName-Private"
if (-not (Get-VMSwitch -Name $switchName -ErrorAction SilentlyContinue)) {
    if ($PSCmdlet.ShouldProcess($switchName, "Create private Hyper-V virtual switch")) {
        New-VMSwitch -Name $switchName -SwitchType Private | Out-Null
    }
}
$vhdPath = Join-Path $Root "$VMName.vhdx"
if ($PSCmdlet.ShouldProcess($VMName, "Create Generation 2 isolated development VM")) {
    New-VM -Name $VMName -Generation 2 -MemoryStartupBytes $MemoryStartupBytes `
        -NewVHDPath $vhdPath -NewVHDSizeBytes $VHDSizeBytes -SwitchName $switchName | Out-Null
    Set-VMProcessor -VMName $VMName -Count $CPUCount
    Set-VMMemory -VMName $VMName -DynamicMemoryEnabled $true -MinimumBytes 4GB -MaximumBytes 16GB
    Set-VMFirmware -VMName $VMName -EnableSecureBoot On -SecureBootTemplate MicrosoftWindows
    Set-VMKeyProtector -VMName $VMName -NewLocalKeyProtector
    Enable-VMTPM -VMName $VMName
    Set-VM -Name $VMName -AutomaticCheckpointsEnabled $true -CheckpointType Production
    Add-VMDvdDrive -VMName $VMName -Path (Resolve-Path -LiteralPath $WindowsIso).Path | Out-Null
    # No shared folders, host drives, clipboard integration or guest-service file copy is configured.
    $guestCopy = Get-VMIntegrationService -VMName $VMName | Where-Object { $_.Name -eq "Guest Service Interface" }
    if ($null -ne $guestCopy) {
        Disable-VMIntegrationService -VMName $VMName -Name $guestCopy.Name -ErrorAction SilentlyContinue
    }
}
Write-Host "Created isolated VM configuration: $VMName"
Write-Host "Virtual switch: $switchName (Private; no external network route)"
Write-Host "Install Windows from the attached ISO, then copy the AIMS project into the guest using an offline ISO or guest-local download media."
Write-Warning "This is a development isolation boundary, not an inaccessible vault. The host administrator/hypervisor can still control or inspect the VM. EAC support in a VM is not guaranteed."
