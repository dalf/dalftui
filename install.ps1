#requires -Version 5.1
<#
.SYNOPSIS
Install dssh, its host picker, and the PowerShell and Windows Terminal settings, or remove them with -Uninstall.
.EXAMPLE
.\install.ps1
.EXAMPLE
.\install.ps1 -VSCodePath 'C:\Tools\VS Code Portable'
.EXAMPLE
.\install.ps1 -Uninstall -DryRun
.EXAMPLE
.\install.ps1 -Check
Report, without writing anything, what setup would change. Exit status: 0 in sync, 1 when
something differs, 2 when the check could not run.
#>
[CmdletBinding()]
param(
    [string]$VSCodePath,
    [string]$ProfilePath,
    [switch]$SkipTerminal,
    [string[]]$TerminalSettingsPath,
    [switch]$Uninstall,
    [switch]$DryRun,
    [switch]$Check
)

$dalftuiSetupWasDotSourced = $MyInvocation.InvocationName -eq '.'
$dalftuiSetupCheckout = [IO.Path]::GetFullPath($PSScriptRoot)
. (Join-Path $dalftuiSetupCheckout 'dalftui\windows\setup.ps1')

if (-not $dalftuiSetupWasDotSourced -and $Check) {
    $checkStatus = 2
    try {
        if ($Uninstall -or $DryRun) { throw '-Check cannot be combined with -Uninstall or -DryRun.' }
        # Write-Host reports the items; only the status reaches the pipeline.
        $checkStatus = Invoke-DalftuiWindowsSetup -TargetProfile $ProfilePath -Checkout $dalftuiSetupCheckout `
            -NoTerminal:$SkipTerminal -SettingsPaths $TerminalSettingsPath `
            -SelectedVSCodePath $VSCodePath -Check
    } catch {
        Write-Error ('Check failed: ' + $_.Exception.Message) -ErrorAction Continue
        exit 2
    }
    exit ([int]$checkStatus)
}
if (-not $dalftuiSetupWasDotSourced) {
    try {
        Invoke-DalftuiWindowsSetup -TargetProfile $ProfilePath -Checkout $dalftuiSetupCheckout `
            -NoTerminal:$SkipTerminal -SettingsPaths $TerminalSettingsPath `
            -SelectedVSCodePath $VSCodePath -Uninstall:$Uninstall -DryRun:$DryRun
    } catch {
        $action = if ($Uninstall) { 'Uninstall' } else { 'Setup' }
        Write-Error ("$action failed: " + $_.Exception.Message) -ErrorAction Continue
        exit 1
    }
}
