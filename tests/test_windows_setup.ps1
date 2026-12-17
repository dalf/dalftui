#requires -Version 5.1
# Standalone assertions: no Pester, package installations, or personal profiles.
$ErrorActionPreference = 'Stop'
$repo = Split-Path $PSScriptRoot -Parent
. (Join-Path $repo 'install.ps1')
$root = Join-Path ([IO.Path]::GetTempPath()) ('dalftui-setup-test-' + [guid]::NewGuid().ToString('N'))
[IO.Directory]::CreateDirectory($root) | Out-Null
$checks = 0
function Assert-True($Condition, [string]$Message) {
    if (-not $Condition) { throw $Message }
    $script:checks++
}
function Assert-Throws([scriptblock]$Action, [string]$Message) {
    $thrown = $false
    try { & $Action } catch { $thrown = $true }
    Assert-True $thrown $Message
}
function Copy-DalftuiWindowsCheckout([string]$Source, [string]$Destination) {
    [IO.Directory]::CreateDirectory((Join-Path $Destination 'dalftui\windows')) | Out-Null
    foreach ($file in @('install.cmd', 'install.ps1', 'bin/profile.ps1', 'bin/ssh-tab.ps1',
                         'bin/terminal_settings.py', 'dalftui\__init__.py',
                         'dalftui\windows\__init__.py', 'dalftui\windows\setup.ps1',
                         'dalftui\windows\profile.ps1', 'dalftui\windows\ssh-tab.ps1',
                         'dalftui\windows\find-uv.ps1', 'dalftui\windows\terminal_settings.py',
                         'config\oh-my-posh.omp.json')) {
        $destinationPath = Join-Path $Destination $file
        [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($destinationPath)) | Out-Null
        Copy-Item -LiteralPath (Join-Path $Source $file) -Destination $destinationPath
    }
}
function ConvertTo-DalftuiSingleQuotedLiteral([string]$Value) {
    return "'" + $Value.Replace("'", "''") + "'"
}
try {
    foreach ($function in @('Find-DalftuiApplication', 'Write-DalftuiProfile',
                             'Set-DalftuiTerminalShortcut', 'Invoke-DalftuiWindowsSetup',
                             'Get-DalftuiProfileUpdate', 'Invoke-DalftuiWindowsCheck')) {
        Assert-True (Test-Path -LiteralPath ("Function:\" + $function)) `
            "Dot-sourcing root install.ps1 must expose $function without running setup"
    }
    foreach ($file in @('install.ps1', 'bin/profile.ps1', 'bin/ssh-tab.ps1',
                         'dalftui\windows\setup.ps1', 'dalftui\windows\profile.ps1',
                         'dalftui\windows\ssh-tab.ps1', 'dalftui\windows\find-uv.ps1')) {
        $parseErrors = $null
        [Management.Automation.Language.Parser]::ParseFile((Join-Path $repo $file),
            [ref]$null, [ref]$parseErrors) | Out-Null
        Assert-True (-not $parseErrors) "$file must parse in this PowerShell version"
    }

    # Exercise the public setup command in a child process with a harmless
    # implementation probe. This covers parameter binding, arrays, switches,
    # effective defaults, checkout forwarding, and failure status handling.
    $forwardingCheckout = Join-Path $root ("forwarding checkout's " + [char]0xe9)
    Copy-DalftuiWindowsCheckout -Source $repo -Destination $forwardingCheckout
    $probeImplementation = @'
function Invoke-DalftuiWindowsSetup {
    [CmdletBinding()]
    param([string]$TargetProfile,
          [string]$Checkout, [switch]$NoTerminal, [string[]]$SettingsPaths,
          [string]$SelectedVSCodePath, [switch]$Uninstall, [switch]$DryRun, [switch]$Check)
    if ($env:DALFTUI_SETUP_PROBE_FAIL) { throw 'probe failure' }
    $result = [ordered]@{
        TargetProfile = $TargetProfile
        Checkout = $Checkout
        NoTerminal = [bool]$NoTerminal
        Uninstall = [bool]$Uninstall
        DryRun = [bool]$DryRun
        Check = [bool]$Check
        SettingsPaths = @($SettingsPaths)
        SelectedVSCodePath = $SelectedVSCodePath
        ProcessPolicy = (Get-ExecutionPolicy -Scope Process).ToString()
    }
    [IO.File]::WriteAllText($env:DALFTUI_SETUP_PROBE,
        (ConvertTo-Json -Compress -Depth 3 -InputObject $result),
        [Text.UTF8Encoding]::new($false))
    if ($Check) { return [int]$env:DALFTUI_SETUP_PROBE_STATUS }
}
'@
    [IO.File]::WriteAllText((Join-Path $forwardingCheckout 'dalftui\windows\setup.ps1'),
        $probeImplementation, [Text.UTF8Encoding]::new($true))
    $unrelated = Join-Path $root 'unrelated working directory'
    [IO.Directory]::CreateDirectory($unrelated) | Out-Null
    $probeLog = Join-Path $root 'setup-forwarding.json'
    $runner = Join-Path $root 'setup-forwarding-runner.ps1'
    $targetProfile = Join-Path $root ("profile target's " + [char]0xe9 + '.ps1')
    $selectedCode = Join-Path $root ("VS Code portable's " + [char]0xe9)
    $settingsOne = Join-Path $root 'Terminal stable settings.json'
    $settingsTwo = Join-Path $root ("Terminal preview's " + [char]0xe9 + '.json')
    $wrapperLiteral = ConvertTo-DalftuiSingleQuotedLiteral `
        (Join-Path $forwardingCheckout 'install.ps1')
    # Group concatenations so commas separate lines instead of joining operands.
    $runnerLines = @(
        '$ErrorActionPreference = ''Stop''',
        ('Push-Location -LiteralPath ' + (ConvertTo-DalftuiSingleQuotedLiteral $unrelated)),
        'try {',
        ('    & ' + $wrapperLiteral +
            ' -VSCodePath ' + (ConvertTo-DalftuiSingleQuotedLiteral $selectedCode) +
            ' -ProfilePath ' + (ConvertTo-DalftuiSingleQuotedLiteral $targetProfile) +
            ' -SkipTerminal -TerminalSettingsPath @(' +
            (ConvertTo-DalftuiSingleQuotedLiteral $settingsOne) + ', ' +
            (ConvertTo-DalftuiSingleQuotedLiteral $settingsTwo) + ')'),
        '} finally { Pop-Location }',
        'exit $LASTEXITCODE'
    )
    [IO.File]::WriteAllLines($runner, $runnerLines, [Text.UTF8Encoding]::new($true))
    $probeShellName = 'powershell.exe'
    if ($PSVersionTable.PSVersion.Major -ge 6) { $probeShellName = 'pwsh.exe' }
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) { $probeShellName = 'pwsh' }
    $probeShell = Join-Path $PSHOME $probeShellName
    $env:DALFTUI_SETUP_PROBE = $probeLog
    $null = & $probeShell -NoLogo -NoProfile -File $runner
    Assert-True ($LASTEXITCODE -eq 0) 'The public setup wrapper must forward non-default arguments successfully'
    $forwarded = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($probeLog))
    Assert-True ($forwarded.TargetProfile -eq $targetProfile -and $forwarded.NoTerminal -and
                 $forwarded.SelectedVSCodePath -eq $selectedCode) `
        'The public setup wrapper must preserve non-default scalar and switch arguments'
    Assert-True ($forwarded.Checkout -eq $forwardingCheckout) `
        'Setup must resolve the copied checkout independently of the working directory'
    Assert-True ($forwarded.SettingsPaths.Count -eq 2 -and
                 $forwarded.SettingsPaths[0] -eq $settingsOne -and
                 $forwarded.SettingsPaths[1] -eq $settingsTwo) `
        'The public setup wrapper must preserve TerminalSettingsPath arrays'

    [IO.File]::WriteAllLines($runner, @(('& ' + $wrapperLiteral), 'exit $LASTEXITCODE'),
        [Text.UTF8Encoding]::new($true))
    $null = & $probeShell -NoLogo -NoProfile -File $runner
    Assert-True ($LASTEXITCODE -eq 0) 'The public setup wrapper must forward defaults successfully'
    $forwarded = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($probeLog))
    Assert-True (-not $forwarded.NoTerminal -and -not $forwarded.TargetProfile -and
                 $forwarded.Checkout -eq $forwardingCheckout) `
        'The public setup wrapper must leave profile discovery to the installer by default'
    Assert-True (-not $forwarded.Uninstall -and -not $forwarded.DryRun) 'Setup must not uninstall by default'
    Assert-True (-not $forwarded.Check) 'Setup must not only check by default'
    [IO.File]::WriteAllLines($runner, @(('& ' + $wrapperLiteral + ' -Uninstall -DryRun -SkipTerminal'),
        'exit $LASTEXITCODE'), [Text.UTF8Encoding]::new($true))
    $null = & $probeShell -NoLogo -NoProfile -File $runner
    $forwarded = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($probeLog))
    Assert-True ($LASTEXITCODE -eq 0 -and $forwarded.Uninstall -and $forwarded.DryRun -and $forwarded.NoTerminal) `
        'The public setup wrapper must forward -Uninstall and -DryRun'
    [IO.File]::WriteAllLines($runner, @(('& ' + $wrapperLiteral), 'exit $LASTEXITCODE'),
        [Text.UTF8Encoding]::new($true))
    $env:DALFTUI_SETUP_PROBE_FAIL = '1'
    # Windows PowerShell 5.1 turns captured native stderr into error records.
    # Allow the expected failure output while still checking its exit status.
    $previousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $failureOutput = & $probeShell -NoLogo -NoProfile -File $runner 2>&1
        $failureExitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousErrorActionPreference
    }
    Assert-True ($failureExitCode -eq 1) 'A setup implementation failure must return status 1'
    Assert-True (($failureOutput | Out-String).Contains('Setup failed: probe failure')) `
        'A setup implementation failure must retain the Setup failed message'
    Remove-Item Env:\DALFTUI_SETUP_PROBE_FAIL
    # -Check forwards the other options and exits with the check's status.
    foreach ($checkStatus in @(0, 1, 2)) {
        $env:DALFTUI_SETUP_PROBE_STATUS = [string]$checkStatus
        [IO.File]::WriteAllLines($runner, @(('& ' + $wrapperLiteral + ' -Check -SkipTerminal -ProfilePath ' +
            (ConvertTo-DalftuiSingleQuotedLiteral $targetProfile)), 'exit $LASTEXITCODE'),
            [Text.UTF8Encoding]::new($true))
        $null = & $probeShell -NoLogo -NoProfile -File $runner
        $checkExitCode = $LASTEXITCODE
        $forwarded = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($probeLog))
        Assert-True ($checkExitCode -eq $checkStatus) "-Check must exit with the check status $checkStatus"
        Assert-True ($forwarded.Check -and $forwarded.NoTerminal -and $forwarded.TargetProfile -eq $targetProfile -and
                     -not $forwarded.Uninstall -and -not $forwarded.DryRun -and
                     $forwarded.Checkout -eq $forwardingCheckout) `
            'The public setup wrapper must forward -Check with the other options'
    }
    Remove-Item Env:\DALFTUI_SETUP_PROBE_STATUS
    foreach ($conflicting in @('-Uninstall', '-DryRun', '-Uninstall -DryRun')) {
        [IO.File]::Delete($probeLog)
        [IO.File]::WriteAllLines($runner, @(('& ' + $wrapperLiteral + ' -Check ' + $conflicting),
            'exit $LASTEXITCODE'), [Text.UTF8Encoding]::new($true))
        try {
            $ErrorActionPreference = 'Continue'
            $failureOutput = & $probeShell -NoLogo -NoProfile -File $runner 2>&1
            $failureExitCode = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $previousErrorActionPreference
        }
        Assert-True ($failureExitCode -eq 2 -and -not [IO.File]::Exists($probeLog)) `
            "-Check $conflicting must fail with status 2 before running setup"
        Assert-True (($failureOutput | Out-String).Contains('Check failed: -Check cannot')) `
            "-Check $conflicting must explain the conflict"
    }
    [IO.File]::WriteAllLines($runner, @(('& ' + $wrapperLiteral + ' -Check'), 'exit $LASTEXITCODE'),
        [Text.UTF8Encoding]::new($true))
    $env:DALFTUI_SETUP_PROBE_FAIL = '1'
    try {
        $ErrorActionPreference = 'Continue'
        $failureOutput = & $probeShell -NoLogo -NoProfile -File $runner 2>&1
        $failureExitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousErrorActionPreference
        Remove-Item Env:\DALFTUI_SETUP_PROBE_FAIL
    }
    Assert-True ($failureExitCode -eq 2 -and ($failureOutput | Out-String).Contains('Check failed: probe failure')) `
        'A check that cannot run must return status 2 with the Check failed message'
    [IO.File]::WriteAllLines($runner, @(('& ' + $wrapperLiteral), 'exit $LASTEXITCODE'),
        [Text.UTF8Encoding]::new($true))
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        # Exercise the CMD installer through the renamed PowerShell entrypoint
        # in a copied checkout, without touching any real profile or packages.
        $cmdInstaller = Join-Path $forwardingCheckout 'install.cmd'
        $modulePathBefore = $env:PSModulePath
        Push-Location -LiteralPath $unrelated
        try {
            $null = & $cmdInstaller `
                -VSCodePath $selectedCode -ProfilePath $targetProfile -SkipTerminal `
                -TerminalSettingsPath $settingsOne
            Assert-True ($LASTEXITCODE -eq 0) 'install.cmd must preserve successful setup status'
            $forwarded = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($probeLog))
            Assert-True ($forwarded.Checkout -eq $forwardingCheckout -and
                         $forwarded.TargetProfile -eq $targetProfile -and $forwarded.NoTerminal -and
                         $forwarded.SelectedVSCodePath -eq $selectedCode -and
                         $forwarded.SettingsPaths[0] -eq $settingsOne) `
                'install.cmd must locate install.ps1 and preserve options from another directory'
            Assert-True ($forwarded.ProcessPolicy -eq 'Bypass') `
                'install.cmd must set the bypass policy for its child process'
            # An empty environment value can become absent across CMD on Windows.
            Assert-True ([string]$env:PSModulePath -eq [string]$modulePathBefore) `
                'install.cmd must preserve the calling shell module paths'
            $env:DALFTUI_SETUP_PROBE_FAIL = '1'
            $ErrorActionPreference = 'Continue'
            $failureOutput = & $cmdInstaller 2>&1
            $failureExitCode = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $previousErrorActionPreference
            Remove-Item Env:\DALFTUI_SETUP_PROBE_FAIL -ErrorAction SilentlyContinue
            Pop-Location
        }
        Assert-True ($failureExitCode -eq 1) 'install.cmd must preserve failed setup status'
        Assert-True (($failureOutput | Out-String).Contains('Setup failed: probe failure')) `
            'install.cmd must retain the setup failure message'
    }
    Remove-Item Env:\DALFTUI_SETUP_PROBE

    # Check Windows qualification semantics on every platform; IsPathRooted
    # would incorrectly accept drive-relative and current-drive-rooted paths.
    foreach ($path in @('', ' ', 'bin', '.\bin', '..\bin', 'C:', 'C:bin', 'C:.\bin', '\bin', '/bin')) {
        Assert-True (-not (Test-DalftuiFullyQualifiedWindowsPath $path)) "Windows path must be rejected before normalization: $path"
    }
    foreach ($path in @('C:\Tools\Code', 'C:/Tools/Code', '\\server\share\Code',
                         '//server/share/Code', '\\?\C:\Tools\Code', '\\?\UNC\server\share\Code')) {
        Assert-True (Test-DalftuiFullyQualifiedWindowsPath $path) "Fully qualified Windows path must be accepted: $path"
    }

    # VS Code discovery must inspect only explicit absolute PATH directories.
    # In particular, neither Windows' implicit current-directory lookup nor an
    # empty/relative PATH component may select a project-controlled Code.exe.
    $project = Join-Path $root 'untrusted project'
    $fakeCli = Join-Path $project 'resources\app\out\cli.js'
    [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($fakeCli)) | Out-Null
    [IO.File]::WriteAllText((Join-Path $project 'Code.exe'), '')
    [IO.File]::WriteAllText($fakeCli, '')
    $fakeBin = Join-Path $project 'bin'
    [IO.Directory]::CreateDirectory($fakeBin) | Out-Null
    [IO.File]::WriteAllText((Join-Path $fakeBin 'code.cmd'), '')
    $ordinaryBin = Join-Path $root 'ordinary absolute bin'
    [IO.Directory]::CreateDirectory($ordinaryBin) | Out-Null
    $portable = Join-Path $root ("portable VS Code spaces " + [char]0xe9)
    $portableBin = Join-Path $portable 'bin'
    $portableCli = Join-Path $portable 'resources\app\out\cli.js'
    [IO.Directory]::CreateDirectory($portableBin) | Out-Null
    [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($portableCli)) | Out-Null
    [IO.File]::WriteAllText((Join-Path $portable 'Code.exe'), '')
    [IO.File]::WriteAllText((Join-Path $portableBin 'code.cmd'), '')
    [IO.File]::WriteAllText($portableCli, '')
    Push-Location -LiteralPath $project
    try {
        Assert-True ($null -eq (Find-DalftuiVSCode $ordinaryBin)) 'An ordinary absolute PATH must not search the current directory'
        Assert-True ($null -eq (Find-DalftuiVSCode $project)) 'Even an absolute PATH entry equal to the current project must be excluded'
        $unsafeEntries = @('', '.', 'relative-bin', $ordinaryBin, '') -join [IO.Path]::PathSeparator
        Assert-True ($null -eq (Find-DalftuiVSCode $unsafeEntries)) 'Empty and relative PATH entries must not search the current directory'
        $mixedEntries = @('', '.', 'relative-bin', $ordinaryBin, $portableBin) -join [IO.Path]::PathSeparator
        $found = Find-DalftuiVSCode $mixedEntries
        Assert-True ($found -eq (Join-Path $portable 'Code.exe')) 'Discovery must find a valid installation only in an absolute PATH directory'
        if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
            # Match the process and PowerShell directories so Windows resolves
            # the rejected entries to the real fake installation above.
            $previousDirectory = [Environment]::CurrentDirectory
            $previousLocalAppData = $env:LOCALAPPDATA
            $knownLocalAppData = [Environment]::GetFolderPath(
                [Environment+SpecialFolder]::LocalApplicationData)
            try {
                [Environment]::CurrentDirectory = $project
                $drive = [IO.Path]::GetPathRoot($project).Substring(0, 2)
                $relativeEntries = @(($drive + 'bin'), ($drive + '.\bin'), $fakeBin.Substring(2),
                                     $fakeBin.Substring(2).Replace('\', '/'))
                foreach ($entry in $relativeEntries) {
                    Assert-True ([IO.Path]::IsPathRooted($entry)) "Regression fixture must exercise a rooted relative path: $entry"
                    Assert-True (([IO.Path]::GetFullPath($entry)).Equals(
                        [IO.Path]::GetFullPath($fakeBin), [StringComparison]::OrdinalIgnoreCase)) 'Rejected PATH fixture must resolve to the fake installation directory'
                    Assert-True ($null -eq (Find-DalftuiVSCode $entry)) "Rooted relative PATH must not select the project executable: $entry"
                    $mixedEntries = @($entry, $portableBin) -join [IO.Path]::PathSeparator
                    Assert-True ((Find-DalftuiVSCode $mixedEntries) -eq (Join-Path $portable 'Code.exe')) 'Rejected entries must not hide a later trusted installation'
                }
                foreach ($entry in @(($drive + 'Code.exe'), ($drive + '.\Code.exe'),
                                     (Join-Path $project 'Code.exe').Substring(2))) {
                    Assert-True ([IO.File]::Exists([IO.Path]::GetFullPath($entry))) 'Rejected explicit-path fixture must point to the existing fake executable'
                    Assert-Throws { Resolve-DalftuiVSCode $entry } "Explicit rooted relative executable must be rejected: $entry"
                }
                $unwrittenConfig = Join-Path $root 'rejected-config.json'
                Assert-Throws { Set-DalftuiVSCodeConfiguration -RequestedPath ($drive + 'Code.exe') -ConfigPath $unwrittenConfig } 'Rejected installation must not be persisted'
                Assert-True (-not [IO.File]::Exists($unwrittenConfig)) 'Rejected installation must leave no configuration file'
                $env:LOCALAPPDATA = $drive + 'local-app-data'
                Assert-True ((Get-DalftuiVSCodeConfigPath) -eq (Join-Path $knownLocalAppData 'dalftui\config.json')) 'A rooted relative application-data directory must use the Windows known-folder fallback'
            } finally {
                [Environment]::CurrentDirectory = $previousDirectory
                $env:LOCALAPPDATA = $previousLocalAppData
            }
        }
    } finally { Pop-Location }
    Assert-Throws { Resolve-DalftuiVSCode '.\portable' } 'An explicit portable installation must use an absolute path'
    Assert-True ((Resolve-DalftuiVSCode $portable) -eq (Join-Path $portable 'Code.exe')) 'An explicit portable installation with spaces and Unicode must work'
    $editorConfig = Join-Path $root 'local app data\dalftui\config.json'
    Write-DalftuiVSCodeConfig -ConfigPath $editorConfig -Application $portable
    Assert-True ((Read-DalftuiVSCodeConfig $editorConfig) -eq (Join-Path $portable 'Code.exe')) 'Setup must persist and reuse the absolute Code.exe path'
    Assert-True ((Set-DalftuiVSCodeConfiguration -ConfigPath $editorConfig) -eq (Join-Path $portable 'Code.exe')) 'Repeated setup must prefer the configured installation over discovery'
    $configuredJson = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($editorConfig))
    Assert-True (Test-DalftuiFullyQualifiedPath ([string]$configuredJson.code)) 'The persisted VS Code path must be fully qualified'
    $previousAppData = $env:APPDATA
    try {
        $portableApp = Join-Path $portable 'Code.exe'
        $env:APPDATA = Join-Path $root 'roaming'
        Assert-True ((Get-DalftuiVSCodeSettingsPath $portableApp) -eq (Join-Path $env:APPDATA 'Code\User\settings.json')) 'An installed VS Code must use its roaming settings'
        $portableData = Join-Path $portable 'data'
        [IO.Directory]::CreateDirectory($portableData) | Out-Null
        Assert-True ((Get-DalftuiVSCodeSettingsPath $portableApp) -eq (Join-Path $portableData 'user-data\User\settings.json')) 'A portable VS Code must use the settings in its data folder'
        [IO.Directory]::Delete($portableData)
        $env:APPDATA = ''
        Assert-True ($null -eq (Get-DalftuiVSCodeSettingsPath $portableApp 3>$null)) 'Without APPDATA, setup must not guess the VS Code settings'
    } finally { $env:APPDATA = $previousAppData }

    [IO.File]::WriteAllText((Join-Path $portableBin 'code'), '')
    Assert-True ((Resolve-DalftuiVSCode (Join-Path $portableBin 'code')) -eq (Join-Path $portable 'Code.exe')) 'The Git Bash launcher must resolve to the installation executable'
    if ([IO.Path]::DirectorySeparatorChar -eq [char]92) {
        $bashPath = '/' + $portable.Substring(0, 1).ToLowerInvariant() +
            $portable.Substring(2).Replace('\', '/') + '/bin/code'
        Assert-True (-not (Test-DalftuiFullyQualifiedWindowsPath $bashPath)) 'Git Bash syntax must not relax PATH discovery rules'
        Assert-True ((Set-DalftuiVSCodeConfiguration -RequestedPath $bashPath -ConfigPath $editorConfig) -eq
            (Join-Path $portable 'Code.exe')) 'An explicit Git Bash path must configure the selected installation'
        $configuredJson = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($editorConfig))
        Assert-True ($configuredJson.code -eq (Join-Path $portable 'Code.exe')) 'Git Bash paths must be persisted as fully qualified Windows executable paths'
        Assert-Throws { Set-DalftuiVSCodeConfiguration -RequestedPath '/bin/code' -ConfigPath $editorConfig } 'Current-drive-rooted paths must still be rejected'
    }

    # Model an update leaving both a flat tree and multiple version directories.
    $versioned = Join-Path $root 'versioned VS Code'
    $versionedApp = Join-Path $versioned 'Code.exe'
    $versionedBin = Join-Path $versioned 'bin'
    [IO.Directory]::CreateDirectory($versionedBin) | Out-Null
    [IO.File]::WriteAllText($versionedApp, '')
    $versionedLauncher = Join-Path $versionedBin 'code.cmd'
    foreach ($version in @('', '04c0d99f4f', '07f806f999')) {
        $versionCli = Join-Path (Join-Path $versioned $version) 'resources\app\out\cli.js'
        [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($versionCli)) | Out-Null
        [IO.File]::WriteAllText($versionCli, '')
    }
    foreach ($version in @('04c0d99f4f', '07f806f999')) {
        $versionCli = Join-Path (Join-Path $versioned $version) 'resources\app\out\cli.js'
        $launcherText = '@echo off' + [Environment]::NewLine +
            '"%~dp0..\Code.exe" "%~dp0..\' + $version + '\resources\app\out\cli.js" %*'
        [IO.File]::WriteAllText($versionedLauncher, $launcherText)
        Assert-True ((Get-DalftuiVSCodeCli $versionedApp) -eq $versionCli) 'The installed launcher must select the active CLI, including after an update'
        Assert-True ((Find-DalftuiVSCode $versionedBin) -eq $versionedApp) 'PATH discovery must support versioned installations'
        Assert-True ((Set-DalftuiVSCodeConfiguration -RequestedPath $versionedApp -ConfigPath $editorConfig) -eq $versionedApp) 'Setup must accept versioned installations'
    }
    [IO.File]::Delete($versionCli)
    Assert-Throws { Resolve-DalftuiVSCode $versionedApp } 'A missing active CLI must not fall back to an old flat tree or another version'
    Assert-True ($null -eq (Find-DalftuiVSCode $versionedBin)) 'Discovery must reject an installation with a missing active CLI'

    $outsideCli = Join-Path $root 'resources\app\out\cli.js'
    [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($outsideCli)) | Out-Null
    [IO.File]::WriteAllText($outsideCli, '')
    [IO.File]::Delete((Join-Path $versioned 'resources\app\out\cli.js'))
    [IO.File]::WriteAllText($versionedLauncher,
        '"%~dp0..\Code.exe" "%~dp0..\..\resources\app\out\cli.js" %*')
    Assert-Throws { Resolve-DalftuiVSCode $versionedApp } 'The launcher must not select CLI paths outside the installation'

    # Profile discovery is read-only, even when both real shells are installed.
    $nativeProfiles = @(Get-DalftuiProfilePaths)
    Assert-True ($nativeProfiles -contains $PROFILE.CurrentUserCurrentHost) `
        'Default setup must include the shell running the installer'
    $otherShellName = 'pwsh'
    if ($PSVersionTable.PSVersion.Major -ge 6) { $otherShellName = 'powershell' }
    if (Find-DalftuiApplication $otherShellName) {
        Assert-True ($nativeProfiles.Count -eq 2) `
            'Default setup must discover both installed PowerShell profiles'
    }
    $otherProfile = Join-Path $root ("redirected Documents's " + [char]0xe9 + '/PowerShell/Microsoft.PowerShell_profile.ps1')
    $fakeShell = Join-Path $root 'profile-shell.ps1'
    $shellProbe = @(
        'param([switch]$NoLogo, [switch]$NoProfile, [switch]$NonInteractive, [string]$Command)',
        'if (-not ($NoLogo -and $NoProfile -and $NonInteractive)) { throw ''Profile discovery must not load profiles or prompt.'' }',
        'if ($env:PSModulePath) { throw ''Profile discovery must reset inherited module paths.'' }',
        ('[Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes(' + (ConvertTo-DalftuiSingleQuotedLiteral $otherProfile) + '))'),
        '$global:LASTEXITCODE = 0'
    )
    [IO.File]::WriteAllLines($fakeShell, $shellProbe, [Text.UTF8Encoding]::new($true))
    & {
        function Find-DalftuiApplication([string]$Name) { throw 'Explicit profiles must skip shell discovery.' }
        $explicit = @(Get-DalftuiProfilePaths -TargetProfile $otherProfile)
        Assert-True ($explicit.Count -eq 1 -and $explicit[0] -eq $otherProfile) `
            'An explicit ProfilePath must target only that file'
        function Find-DalftuiApplication([string]$Name) { return $null }
        $single = @(Get-DalftuiProfilePaths)
        Assert-True ($single.Count -eq 1 -and $single[0] -eq $PROFILE.CurrentUserCurrentHost) `
            'Setup must work when only its own PowerShell version is installed'
        function Find-DalftuiApplication([string]$Name) {
            Assert-True ($Name -eq $otherShellName) 'Discovery must query the other PowerShell version'
            return [pscustomobject]@{Source = $fakeShell}
        }
        $modulePathBefore = $env:PSModulePath
        $discovered = @(Get-DalftuiProfilePaths)
        Assert-True ($discovered.Count -eq 2 -and $discovered[1] -eq $otherProfile) `
            'Discovery must preserve redirected profile paths with spaces, apostrophes, and Unicode'
        Assert-True ([string]$env:PSModulePath -eq [string]$modulePathBefore) `
            'Profile discovery must restore the installer module paths'
        [IO.File]::WriteAllText($fakeShell, '$global:LASTEXITCODE = 17')
        Assert-Throws { Get-DalftuiProfilePaths } 'A failed profile query must fail setup visibly'
        Assert-True ([string]$env:PSModulePath -eq [string]$modulePathBefore) `
            'A failed profile query must still restore module paths'
    }

    # The moved implementation must derive its default checkout from its own
    # package location when callers invoke the setup function directly.
    $uvCommand = Get-Command uv -CommandType Application -All -ErrorAction Stop |
        Where-Object { $_.Extension -eq '.exe' } | Select-Object -First 1
    $script:directSetupCheckout = $null
    $previousSystemRoot = $env:SystemRoot
    try {
        if (-not $env:SystemRoot) { $env:SystemRoot = [IO.Path]::GetPathRoot($root) }
        & {
            function Test-DalftuiWindowsPlatform { return $true }
            function Find-DalftuiApplication([string]$Name) {
                Assert-True ($Name -notin @('fzf', 'winget', 'choco')) `
                    'Setup must not look for an external picker or package manager'
                Assert-True ($Name -notin @('py', 'python')) 'Setup must run Python through uv'
                if ($Name -eq 'uv') { return $uvCommand }
                if ($Name -eq 'ssh') {
                    return [pscustomobject]@{Name = 'ssh'; Source = 'ssh'}
                }
                if ($Name -eq 'oh-my-posh' -and -not $script:missingOhMyPosh) {
                    return [pscustomobject]@{Name = 'oh-my-posh'; Source = 'fake-oh-my-posh'}
                }
                if ($Name -eq 'pwsh') { return [pscustomobject]@{Name = 'pwsh'; Source = 'fake-pwsh'} }
                return $null
            }
            function Update-DalftuiProcessPath {}
            function Install-DalftuiNerdFont([string]$OhMyPosh) { $script:fontInstaller = $OhMyPosh }
            function Set-DalftuiVSCodeConfiguration([string]$RequestedPath, [string]$ConfigPath) {
                return $null
            }
            function Write-DalftuiProfile([string]$Path, [string]$Checkout) {
                $script:directSetupCheckout = $Checkout
            }
            Invoke-DalftuiWindowsSetup -TargetProfile (Join-Path $root 'direct profile.ps1') `
                -NoTerminal -WarningAction SilentlyContinue
            Assert-True ($script:fontInstaller -eq 'fake-oh-my-posh') `
                'Setup must install the FiraCode Nerd Font with the discovered oh-my-posh'
            $script:missingOhMyPosh = $true
            $script:directSetupCheckout = $null
            $message = ''
            try {
                Invoke-DalftuiWindowsSetup -TargetProfile (Join-Path $root 'direct profile.ps1') `
                    -NoTerminal -WarningAction SilentlyContinue
            } catch { $message = $_.Exception.Message }
            Assert-True ($message.Contains('winget install JanDeDobbeleer.OhMyPosh') -and
                         $null -eq $script:directSetupCheckout) `
                'Setup must require oh-my-posh before changing any profile'
            $script:missingOhMyPosh = $false
            Invoke-DalftuiWindowsSetup -TargetProfile (Join-Path $root 'direct profile.ps1') `
                -NoTerminal -WarningAction SilentlyContinue
            function Set-DalftuiTerminalShortcut([string]$Python, [string[]]$PythonArguments,
                    [string]$Checkout, [string[]]$SettingsPaths, [string]$PowerShell7,
                    [string]$VSCodeSettingsPath) {
                $script:terminalPwsh = $PowerShell7
                $script:vscodeSettings = $VSCodeSettingsPath
            }
            Invoke-DalftuiWindowsSetup -TargetProfile (Join-Path $root 'direct profile.ps1') `
                -WarningAction SilentlyContinue
            Assert-True ($script:terminalPwsh -eq 'fake-pwsh') `
                'Setup must pass the discovered PowerShell 7 to the Terminal profiles'
            Assert-True (-not $script:vscodeSettings) 'Without VS Code, setup must not pass VS Code settings'
            function Set-DalftuiVSCodeConfiguration([string]$RequestedPath, [string]$ConfigPath) {
                return 'fake Code.exe'
            }
            function Get-DalftuiVSCodeSettingsPath([string]$Application) { return "settings of $Application" }
            Invoke-DalftuiWindowsSetup -TargetProfile (Join-Path $root 'direct profile.ps1') `
                -WarningAction SilentlyContinue
            Assert-True ($script:vscodeSettings -eq 'settings of fake Code.exe') `
                'Setup must pass the configured VS Code settings to the font setup'
            Remove-Item Function:\Set-DalftuiTerminalShortcut

            # Run default installation twice against disposable profiles. Keep
            # real discovery separate so these tests never edit personal files.
            Remove-Item Function:\Write-DalftuiProfile
            $defaultWindowsProfile = Join-Path $root 'WindowsPowerShell/Microsoft.PowerShell_profile.ps1'
            $defaultPwshProfile = Join-Path $root 'PowerShell/Microsoft.PowerShell_profile.ps1'
            function Get-DalftuiProfilePaths([string]$TargetProfile) {
                Assert-True (-not $TargetProfile) 'Default setup must not restrict discovery to its own profile'
                return @($defaultWindowsProfile, $defaultPwshProfile)
            }
            Invoke-DalftuiWindowsSetup -NoTerminal -WarningAction SilentlyContinue
            Invoke-DalftuiWindowsSetup -NoTerminal -WarningAction SilentlyContinue
            foreach ($installedProfile in @($defaultWindowsProfile, $defaultPwshProfile)) {
                $installedText = [IO.File]::ReadAllText($installedProfile)
                Assert-True ([regex]::Matches($installedText, '(?m)^# >>> dalftui >>>').Count -eq 1) `
                    'Default installation must configure each PowerShell profile exactly once'
                . $installedProfile
                $keyHandlers = @(Get-PSReadLineKeyHandler | Where-Object { $_.Function -in @('DalftuiSshPicker', 'DalftuiOpenFolderInCode') })
                Assert-True ($keyHandlers.Count -eq 3) `
                    'Each installed profile must load the Ctrl+B F2, F3 and v handlers'
                Assert-True (@(Get-ChildItem -LiteralPath (Split-Path $installedProfile) -Filter '*.bak').Count -eq 0) `
                    'Repeating default setup must leave configured profiles unchanged'
            }
        }
    } finally {
        $env:SystemRoot = $previousSystemRoot
    }
    Assert-True ($script:directSetupCheckout -eq [IO.Path]::GetFullPath($repo)) `
        'Direct Invoke-DalftuiWindowsSetup must default to the actual checkout root'

    $checkout = Join-Path $root ("repo's unicode " + [char]0xe9)
    Copy-DalftuiWindowsCheckout -Source $repo -Destination $checkout
    # Install the font only when it is absent, and check the result.
    $fakeOhMyPosh = Join-Path $root 'fake-oh-my-posh.ps1'
    $fontLog = Join-Path $root 'font-install.txt'
    [IO.File]::WriteAllLines($fakeOhMyPosh, @(
        ('[IO.File]::WriteAllText(' + (ConvertTo-DalftuiSingleQuotedLiteral $fontLog) + ', ($args -join '' ''))'),
        '$global:dalftuiFontInstalled = $true',
        '$global:LASTEXITCODE = 0'), [Text.UTF8Encoding]::new($true))
    & {
        $global:dalftuiFontInstalled = $true
        function Test-DalftuiNerdFont { return $global:dalftuiFontInstalled }
        Install-DalftuiNerdFont -OhMyPosh $fakeOhMyPosh
        Assert-True (-not [IO.File]::Exists($fontLog)) 'An installed FiraCode Nerd Font must not be reinstalled'
        $global:dalftuiFontInstalled = $false
        Install-DalftuiNerdFont -OhMyPosh $fakeOhMyPosh
        Assert-True ([IO.File]::ReadAllText($fontLog) -eq `
                     'font install https://github.com/ryanoasis/nerd-fonts/releases/latest/download/FiraCode.zip') `
            'A missing FiraCode Nerd Font must use the direct official asset URL, avoiding GitHub API discovery'
        [IO.File]::WriteAllText($fakeOhMyPosh, '$global:LASTEXITCODE = 0')
        $global:dalftuiFontInstalled = $false
        Assert-Throws { Install-DalftuiNerdFont -OhMyPosh $fakeOhMyPosh } `
            'A font installation that leaves the font missing must fail setup'
    }
    & {
        function Get-ItemProperty { return $global:dalftuiRegisteredFonts }
        $global:dalftuiRegisteredFonts = [pscustomobject]@{
            'Hack Nerd Font Mono Regular (TrueType)' = 'HackNerdFontMono-Regular.ttf'
            'FiraCode Nerd Font Reg (TrueType)' = 'FiraCodeNerdFont-Regular.ttf'
            'FiraCode Nerd Font Propo Reg (TrueType)' = 'FiraCodeNerdFontPropo-Regular.ttf'
            'FiraCodeNerdFont-Regular (TrueType)' = 'FiraCodeNerdFont-Regular.ttf'
            'FiraCodeNerdFontPropo-Regular (TrueType)' = 'FiraCodeNerdFontPropo-Regular.ttf' }
        Assert-True (-not (Test-DalftuiNerdFont)) 'Hack or other FiraCode families must not count as FiraCode Nerd Font Mono'
        # Scoop registers the file-stem name rather than the full font name.
        foreach ($name in @('FiraCode Nerd Font Mono Reg (TrueType)', 'FiraCodeNerdFontMono-Regular (TrueType)')) {
            $global:dalftuiRegisteredFonts = [pscustomobject]@{ $name = 'FiraCodeNerdFontMono-Regular.ttf' }
            Assert-True (Test-DalftuiNerdFont) "A registered FiraCode Nerd Font Mono must be detected: $name"
        }
    }

    $profile = Join-Path (Join-Path $root 'profile directory') 'profile.ps1'
    Write-DalftuiProfile -Path $profile -Checkout $checkout
    Assert-True (Test-Path -LiteralPath $profile) 'A missing profile and parent directory must be created'
    $parseErrors = $null
    [Management.Automation.Language.Parser]::ParseFile($profile, [ref]$null, [ref]$parseErrors) | Out-Null
    Assert-True (-not $parseErrors) 'Checkout apostrophes and Unicode must form a valid profile'
    $bytes = [IO.File]::ReadAllBytes($profile)
    Write-DalftuiProfile -Path $profile -Checkout $checkout
    Assert-True ([Convert]::ToBase64String($bytes) -eq [Convert]::ToBase64String([IO.File]::ReadAllBytes($profile))) 'Repeated setup must leave the profile bytes unchanged'
    Assert-True (@(Get-ChildItem -LiteralPath (Split-Path $profile) -Filter '*.bak').Count -eq 0) 'Repeated setup must avoid unnecessary backups'

    # Preserve existing UTF-16 text and append the managed loader after an old dssh.
    $existing = "# personal " + [char]0xe9 + "`r`nfunction dssh { 'old' }`r`n"
    [IO.File]::WriteAllText($profile, $existing, [Text.Encoding]::Unicode)
    $before = [IO.File]::ReadAllBytes($profile)
    Write-DalftuiProfile -Path $profile -Checkout $checkout
    $content = [IO.File]::ReadAllText($profile)
    Assert-True ($content.StartsWith($existing)) 'Existing profile text and line endings must be preserved'
    $backups = @(Get-ChildItem -LiteralPath (Split-Path $profile) -Filter '*.bak')
    Assert-True ($backups.Count -eq 1) 'A changed existing profile must have one backup'
    Assert-True ([Convert]::ToBase64String($before) -eq [Convert]::ToBase64String([IO.File]::ReadAllBytes($backups[0].FullName))) 'Backup must preserve the original profile bytes'
    Write-DalftuiProfile -Path $profile -Checkout $checkout
    Assert-True ([regex]::Matches([IO.File]::ReadAllText($profile), '(?m)^# >>> dalftui >>>').Count -eq 1) 'Rerunning setup must not duplicate its block'
    $moved = Join-Path $root 'moved checkout'
    Copy-DalftuiWindowsCheckout -Source $repo -Destination $moved
    Write-DalftuiProfile -Path $profile -Checkout $moved
    Assert-True ([IO.File]::ReadAllText($profile).Contains($moved)) 'Rerunning from a moved checkout must update the loader'
    Assert-True ([IO.File]::ReadAllText($profile).StartsWith($existing)) 'Moving a checkout must preserve personal settings'
    [IO.File]::WriteAllText($profile, '# >>> dalftui >>>')
    Assert-Throws { Write-DalftuiProfile -Path $profile -Checkout $checkout } 'An incomplete block must not be overwritten'
    Assert-True ([IO.File]::ReadAllText($profile) -eq '# >>> dalftui >>>') 'Malformed profile must remain untouched'

    # The check reports what setup would change in each profile, VS Code configuration and
    # dependency, without writing. Terminal settings have Python tests; -NoTerminal skips them.
    $checkDirectory = Join-Path $root 'check profiles'
    [IO.Directory]::CreateDirectory($checkDirectory) | Out-Null
    $checkProfiles = [ordered]@{}
    foreach ($name in @('missing', 'personal', 'installed', 'moved', 'edited', 'duplicated')) {
        $checkProfiles[$name] = Join-Path $checkDirectory ($name + ' profile.ps1')
    }
    [IO.File]::WriteAllText($checkProfiles['personal'], "# personal`r`n")
    Write-DalftuiProfile -Path $checkProfiles['installed'] -Checkout $checkout
    Write-DalftuiProfile -Path $checkProfiles['moved'] -Checkout $moved
    [IO.File]::WriteAllText($checkProfiles['edited'],
        "# >>> dalftui >>>`n. 'C:\old\bin/profile.ps1'`nSet-Alias x y`n# <<< dalftui <<<`n")
    [IO.File]::WriteAllText($checkProfiles['duplicated'], "# >>> dalftui >>>`n# >>> dalftui >>>`n# <<< dalftui <<<`n")
    $checkConfig = Join-Path $checkDirectory 'dalftui\config.json'
    function Get-DalftuiCheckSnapshot {
        return (@(Get-ChildItem -LiteralPath $checkDirectory -Recurse -File | Sort-Object FullName | ForEach-Object {
            $_.FullName + '=' + $_.LastWriteTimeUtc.Ticks + '=' + [Convert]::ToBase64String([IO.File]::ReadAllBytes($_.FullName))
        }) -join "`n")
    }
    $checkBefore = Get-DalftuiCheckSnapshot
    $previousSystemRoot = $env:SystemRoot
    $global:dalftuiCheckFont = $true
    $global:dalftuiCheckPython = $true
    $global:dalftuiCheckOhMyPosh = $true
    $global:dalftuiCheckFoundCode = $null
    $global:dalftuiCheckUv = $null
    # A fake uv that knows of an installed Python only when dalftuiCheckPythonPath is set, and
    # a fake Python that records its arguments instead of checking Terminal settings.
    $checkTools = Join-Path $root 'check tools'
    [IO.Directory]::CreateDirectory($checkTools) | Out-Null
    $fakeUv = Join-Path $checkTools 'uv.ps1'
    [IO.File]::WriteAllText($fakeUv, @'
$global:dalftuiCheckUvArguments = @($args)
if (-not $global:dalftuiCheckPythonPath) { [Console]::Error.WriteLine('No interpreter found'); exit 2 }
$global:dalftuiCheckPythonPath
exit 0
'@)
    $fakePython = Join-Path $checkTools 'python.ps1'
    [IO.File]::WriteAllText($fakePython, @'
$global:dalftuiCheckPythonArguments = @($args)
'Differs: fake terminal settings (profile defaults)'
exit 1
'@)
    $global:dalftuiCheckProfiles = @($checkProfiles.Values)
    try {
        if (-not $env:SystemRoot) { $env:SystemRoot = [IO.Path]::GetPathRoot($root) }
        & {
            function Test-DalftuiWindowsPlatform { return $true }
            function Get-DalftuiProfilePaths([string]$TargetProfile) { return $global:dalftuiCheckProfiles }
            function Find-DalftuiPython {
                if (-not $global:dalftuiCheckPython) { throw 'Install uv first.' }
                $source = 'unused-uv'
                if ($global:dalftuiCheckUv) { $source = $global:dalftuiCheckUv }
                return [pscustomobject]@{Source = $source; Arguments = @('run')}
            }
            function Find-DalftuiApplication([string]$Name) {
                if ($Name -eq 'oh-my-posh' -and -not $global:dalftuiCheckOhMyPosh) { return $null }
                return [pscustomobject]@{Name = $Name; Source = 'fake-' + $Name}
            }
            # Setup also searches the User and Machine PATH entries; the check must too.
            function Update-DalftuiProcessPath { $env:PATH += [IO.Path]::PathSeparator + 'dalftui-user-path' }
            function Install-DalftuiNerdFont([string]$OhMyPosh) { throw 'The check must not install a font.' }
            function Test-DalftuiNerdFont { return $global:dalftuiCheckFont }
            function Get-DalftuiVSCodeConfigPath { return $checkConfig }
            function Find-DalftuiVSCode([string]$PathValue) {
                if (-not $env:PATH.Contains('dalftui-user-path')) { return $null }
                return $global:dalftuiCheckFoundCode
            }
            # Collect the reported lines; only the status may reach the pipeline.
            function Write-Host([string]$Object) { $global:dalftuiCheckLines.Add($Object) }
            function Get-DalftuiCheckResult([string]$SelectedVSCodePath, [switch]$Terminal) {
                $global:dalftuiCheckLines = [Collections.Generic.List[string]]::new()
                $status = @(Invoke-DalftuiWindowsSetup -Check -NoTerminal:(-not $Terminal) -Checkout $checkout `
                    -SelectedVSCodePath $SelectedVSCodePath)
                Assert-True (-not $env:PATH.Contains('dalftui-user-path')) 'The check must restore the process PATH' 
                return [pscustomobject]@{Status = $status; Text = ($global:dalftuiCheckLines -join "`n")}
            }

            $result = Get-DalftuiCheckResult
            $expected = @(
                ('Missing: ' + $checkProfiles['missing']),
                ('Missing: ' + $checkProfiles['personal'] + ' (no dalftui block)'),
                ('OK: ' + $checkProfiles['installed']),
                ('Differs: ' + $checkProfiles['moved'] + ' (loads ' + (Join-Path $moved 'bin/profile.ps1') + ')'),
                ('Differs: ' + $checkProfiles['edited'] + ' (the dalftui block was edited)'),
                ('Edited: ' + $checkProfiles['duplicated'] +
                    ' (the dalftui block is incomplete or duplicated; repair its markers)'),
                'OK: FiraCode Nerd Font Mono',
                'Note: VS Code not found; setup leaves it unconfigured.',
                'Note: -SkipTerminal; Windows Terminal and VS Code settings are not checked.',
                '5 item(s) differ; repair the edited file(s) first, then run .\install.cmd to update.')
            foreach ($line in $expected) {
                Assert-True ($result.Text.Contains($line)) "The check must report '$line': $($result.Text)"
            }
            Assert-True ($result.Status.Count -eq 1 -and $result.Status[0] -eq 1) `
                "Profiles that setup would change must make the check return 1: $($result.Status)"

            $global:dalftuiCheckProfiles = @($checkProfiles['installed'])
            $result = Get-DalftuiCheckResult
            Assert-True ($result.Status[0] -eq 0 -and $result.Text.Contains('In sync with the Windows installation.')) `
                "A configured installation must be in sync: $($result.Text)"
            $global:dalftuiCheckFont = $false
            $result = Get-DalftuiCheckResult
            Assert-True ($result.Status[0] -eq 1 -and $result.Text.Contains('Missing: FiraCode Nerd Font Mono') -and
                         $result.Text.Contains('1 item(s) differ')) "A missing font must be reported: $($result.Text)"
            $global:dalftuiCheckFont = $true

            # Dependencies that setup requires make the check fail with status 1.
            $global:dalftuiCheckPython = $false
            $global:dalftuiCheckOhMyPosh = $false
            $result = Get-DalftuiCheckResult
            Assert-True ($result.Status[0] -eq 1 -and $result.Text.Contains('Requires: uv') -and
                         $result.Text.Contains('Requires: Oh My Posh')) "Missing dependencies must be reported: $($result.Text)"
            $global:dalftuiCheckPython = $true
            $global:dalftuiCheckOhMyPosh = $true

            # The VS Code configuration follows setup's selection without being written.
            $portableApp = Join-Path $portable 'Code.exe'
            $result = Get-DalftuiCheckResult -SelectedVSCodePath $portable
            Assert-True ($result.Status[0] -eq 1 -and $result.Text.Contains('Missing: ' + $checkConfig) -and
                         -not [IO.File]::Exists($checkConfig)) "A missing VS Code configuration must be reported: $($result.Text)"
            Write-DalftuiVSCodeConfig -ConfigPath $checkConfig -Application $portable
            $configBytes = [Convert]::ToBase64String([IO.File]::ReadAllBytes($checkConfig))
            $result = Get-DalftuiCheckResult -SelectedVSCodePath $portable
            Assert-True ($result.Status[0] -eq 0 -and $result.Text.Contains('OK: ' + $checkConfig)) `
                "A matching VS Code configuration must be in sync: $($result.Text)"
            $result = Get-DalftuiCheckResult
            Assert-True ($result.Status[0] -eq 0) 'Without -VSCodePath, the configured installation must be in sync'
            $result = Get-DalftuiCheckResult -SelectedVSCodePath $project
            Assert-True ($result.Status[0] -eq 1 -and
                         $result.Text.Contains('Differs: ' + $checkConfig + ' (points to ' + $portableApp)) `
                "Another selected installation must be reported: $($result.Text)"
            Assert-True ($configBytes -eq [Convert]::ToBase64String([IO.File]::ReadAllBytes($checkConfig))) `
                'The check must not rewrite the VS Code configuration'
            [IO.File]::WriteAllText($checkConfig, '{"code": ""}')
            $result = Get-DalftuiCheckResult
            Assert-True ($result.Status[0] -eq 1 -and $result.Text.Contains('Requires: VS Code')) `
                "An invalid configuration without VS Code must be reported: $($result.Text)"
            $global:dalftuiCheckFoundCode = $portableApp
            $result = Get-DalftuiCheckResult
            Assert-True ($result.Status[0] -eq 1 -and
                         $result.Text.Contains('Differs: ' + $checkConfig + ' (invalid VS Code installation)')) `
                "An invalid configuration that setup would replace must be reported: $($result.Text)"
            Assert-True ([IO.File]::ReadAllText($checkConfig) -eq '{"code": ""}') 'The check must keep an invalid configuration'
            # Setup rewrites a configuration that names the same installation in another form.
            [IO.File]::WriteAllText($checkConfig, (ConvertTo-Json -InputObject @{code = $portable}))
            $result = Get-DalftuiCheckResult
            Assert-True ($result.Status[0] -eq 1 -and $result.Text.Contains(
                    'Differs: ' + $checkConfig + ' (setup rewrites it to name ' + $portableApp + ')')) `
                "A configuration that setup would rewrite must be reported: $($result.Text)"
            # VS Code found only through the User or Machine PATH, as setup finds it.
            [IO.File]::Delete($checkConfig)
            $result = Get-DalftuiCheckResult
            Assert-True ($result.Status[0] -eq 1 -and $result.Text.Contains('Missing: ' + $checkConfig)) `
                "VS Code on the User PATH must be checked like setup configures it: $($result.Text)"

            # Without an installed Python 3.11+, setup's uv would download one; the check stays
            # offline and reports it instead of failing.
            $global:dalftuiCheckFoundCode = $null
            $global:dalftuiCheckUv = $fakeUv
            $global:dalftuiCheckPythonPath = $null
            $result = Get-DalftuiCheckResult -Terminal
            Assert-True ($result.Status[0] -eq 1 -and
                         $result.Text.Contains('Missing: Python 3.11 or newer (setup downloads it through uv)') -and
                         -not $result.Text.Contains('Some items could not be checked')) `
                "A Python that setup would download must be reported as drift: $($result.Text)"
            Assert-True (($global:dalftuiCheckUvArguments -join ' ') -eq
                         'python find --offline --no-cache --no-project >=3.11') `
                "The check must ask uv for an installed Python offline: $global:dalftuiCheckUvArguments"
            $global:dalftuiCheckPythonPath = $fakePython
            $global:dalftuiCheckPythonArguments = $null
            $result = Get-DalftuiCheckResult -Terminal
            Assert-True ($result.Status[0] -eq 1 -and
                         $result.Text.Contains('Differs: fake terminal settings (profile defaults)') -and
                         -not $result.Text.Contains('Missing: Python')) `
                "The installed Python must check the Terminal settings: $($result.Text)"
            Assert-True ($global:dalftuiCheckPythonArguments[0] -eq '-B' -and
                         $global:dalftuiCheckPythonArguments[-1] -eq '--check' -and
                         $global:dalftuiCheckPythonArguments -notcontains 'run') `
                "The check must run Python directly, not through uv run: $global:dalftuiCheckPythonArguments"
            $global:dalftuiCheckUv = $null
            [IO.File]::Delete($checkConfig)
            [IO.Directory]::Delete([IO.Path]::GetDirectoryName($checkConfig))

            Assert-Throws { Invoke-DalftuiWindowsSetup -Check -Uninstall -NoTerminal -Checkout $checkout } `
                '-Check with -Uninstall must be rejected'
            Assert-Throws { Invoke-DalftuiWindowsSetup -Check -DryRun -NoTerminal -Checkout $checkout } `
                '-Check with -DryRun must be rejected'
        }
    } finally {
        $env:SystemRoot = $previousSystemRoot
        Remove-Variable -Scope Global -Name dalftuiCheckFont, dalftuiCheckPython, dalftuiCheckOhMyPosh,
            dalftuiCheckFoundCode, dalftuiCheckProfiles, dalftuiCheckLines, dalftuiCheckUv,
            dalftuiCheckUvArguments, dalftuiCheckPythonPath, dalftuiCheckPythonArguments -ErrorAction SilentlyContinue
    }
    Assert-True ((Get-DalftuiCheckSnapshot) -eq $checkBefore) 'The check must leave every profile unchanged'
    Assert-True (@(Get-ChildItem -LiteralPath $checkDirectory -Filter '*.bak').Count -eq 0) 'The check must not create backups'

    # Exercise the installed profile -> bin launcher -> profile implementation
    # without SSH or a GUI.
    [IO.File]::WriteAllText((Join-Path $checkout 'bin/ssh_picker.py'), 'import json, sys; print(json.dumps(sys.argv[1:])); sys.exit(17)')
    $connectionProfile = Join-Path $root 'connection-profile.ps1'
    $existingLoader = ". '" + (Join-Path $checkout 'bin/profile.ps1').Replace("'", "''") + "'"
    [IO.File]::WriteAllText($connectionProfile, $existingLoader + [Environment]::NewLine,
        [Text.UTF8Encoding]::new($true))
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        # A fake oh-my-posh must receive the checkout theme; its output is evaluated.
        $poshBin = Join-Path $root 'fake posh bin'
        [IO.Directory]::CreateDirectory($poshBin) | Out-Null
        $poshLog = Join-Path $root 'posh-init.txt'
        [IO.File]::WriteAllLines((Join-Path $poshBin 'oh-my-posh.cmd'), @(
            '@echo off', ('echo %*> "' + $poshLog + '"'),
            'echo $global:dalftuiPoshLoaded = $true'))
        $previousPath = $env:PATH
        $env:PATH = $poshBin + [IO.Path]::PathSeparator + $env:PATH
        try { . $connectionProfile } finally { $env:PATH = $previousPath }
        $poshArguments = [IO.File]::ReadAllText($poshLog)
        Assert-True ($global:dalftuiPoshLoaded -and $poshArguments.StartsWith('init pwsh --config ') -and
                     $poshArguments.Contains('oh-my-posh.omp.json')) `
            "The profile must initialise oh-my-posh with the checkout theme: $poshArguments"
    }
    . $connectionProfile
    $argumentJson = dssh 'alice@vm-alias'
    $arguments = ConvertFrom-Json -InputObject $argumentJson
    Assert-True (($arguments -join ' ') -eq '--connect alice@vm-alias') "dssh HOST must preserve its host and route through the launcher: $argumentJson"
    Assert-True ($LASTEXITCODE -eq 17) 'dssh must preserve the launcher exit status'
    $argumentJson = dssh
    $arguments = ConvertFrom-Json -InputObject $argumentJson
    Assert-True (($arguments -join ' ') -eq '--pick') "dssh without a host must open the picker: $argumentJson"
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        # cmd.exe would read >=3.11 as a redirection in a batch shim such as mise's uv.cmd.
        $shimBin = Join-Path $root 'fake uv shim'
        [IO.Directory]::CreateDirectory($shimBin) | Out-Null
        [IO.File]::WriteAllLines((Join-Path $shimBin 'uv.cmd'), @('@echo off', 'echo ["shim"]'))
        $previousPath = $env:PATH
        $env:PATH = $shimBin + [IO.Path]::PathSeparator + $env:PATH
        try { $argumentJson = dssh } finally { $env:PATH = $previousPath }
        $arguments = ConvertFrom-Json -InputObject $argumentJson
        Assert-True (($arguments -join ' ') -eq '--pick') "dssh must run uv.exe, not a batch shim: $argumentJson"
    }
    Assert-Throws { dssh server unexpected } 'Unsupported positional arguments must not be silently ignored'
    $previousPath = $env:PATH
    $env:PATH = ''
    try { Assert-Throws { dssh } 'dssh must report that uv is missing' } finally { $env:PATH = $previousPath }
    [IO.File]::WriteAllText((Join-Path $checkout 'bin/ssh_picker.py'), 'import json, sys; print(json.dumps(sys.argv[1:])); sys.exit(0)')
    . $connectionProfile
    $null = dssh
    Assert-True ($LASTEXITCODE -eq 0) 'Repeated profile loading must not capture or reuse an old exit status'
    [IO.File]::WriteAllText((Join-Path $checkout 'bin/ssh_picker.py'), 'import json, sys; print(json.dumps(sys.argv[1:])); sys.exit(17)')
    # Run the local editor callback with a fake Python backend. The folder is
    # passed as one argument, including drive letters and shell metacharacters.
    [IO.File]::WriteAllText((Join-Path $checkout 'bin/vscode.py'), 'import json, sys; print(json.dumps(sys.argv[1:]))')
    $editorFolder = Join-Path $root ("project's %cash & " + [char]0xe9)
    [IO.Directory]::CreateDirectory($editorFolder) | Out-Null
    Push-Location -LiteralPath $editorFolder
    try {
        $argumentJson = Open-DalftuiCurrentFolder
        $arguments = ConvertFrom-Json -InputObject $argumentJson
        Assert-True ($arguments.Count -eq 2 -and $arguments[0] -eq '--folder' -and $arguments[1] -eq $editorFolder) 'Editor callback must use the current folder and preserve its path'
        # A key handler discards a program's error output, so the error text travels in the exception.
        [IO.File]::WriteAllText((Join-Path $checkout 'bin/vscode.py'), 'import sys; print("VS Code: boom", file=sys.stderr); sys.exit(1)')
        $editorError = $null
        try { Open-DalftuiCurrentFolder } catch { $editorError = $_.Exception.Message }
        Assert-True ($editorError -eq 'boom') "A failed editor launch must report the editor's error: $editorError"
    } finally { Pop-Location }
    # Windows PowerShell ships an older PSReadLine without the -Chord option on Get-PSReadLineKeyHandler.
    $handlers = @(Get-PSReadLineKeyHandler)
    foreach ($chord in 'Ctrl+b,F3', 'Ctrl+b,v') {
        $handler = $handlers | Where-Object { $_.Key -eq $chord }
        Assert-True ($handler.Function -eq 'DalftuiOpenFolderInCode') "$chord must have a local PowerShell handler"
    }
    $handler = $handlers | Where-Object { $_.Key -eq 'Ctrl+b,F2' }
    Assert-True ($handler.Function -eq 'DalftuiSshPicker') 'Ctrl+B F2 must have a local PowerShell handler'
    Assert-True ((Get-PSReadLineOption).EditMode -eq 'Emacs') 'The profile must enable Emacs editing'
    foreach ($binding in @(@('Ctrl+b,Ctrl+b', 'BackwardChar'), @('Ctrl+LeftArrow', 'BackwardWord'), @('Ctrl+RightArrow', 'ForwardWord'))) {
        $handler = $handlers | Where-Object { $_.Key -eq $binding[0] }
        Assert-True ($handler.Function -eq $binding[1]) "$($binding[0]) must run $($binding[1])"
    }
    Assert-True (-not ($handlers | Where-Object { $_.Key -in @('Shift+Ctrl+F3', 'Ctrl+Shift+F3') })) `
        'The profile must not bind Ctrl+Shift+F3'
    # The Ctrl+B F2 handler starts the picker as a console process.
    $pickLog = Join-Path $root 'pick.json'
    [IO.File]::WriteAllText((Join-Path $checkout 'bin/ssh_picker.py'),
        "import json, sys; open(r'$pickLog', 'w').write(json.dumps(sys.argv[1:]))")
    Start-DalftuiSshPicker
    $arguments = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($pickLog))
    Assert-True (($arguments -join ' ') -eq '--pick') 'Ctrl+B F2 must open the picker from the checkout'
    $shellName = 'powershell.exe'
    if ($PSVersionTable.PSVersion.Major -ge 6) { $shellName = 'pwsh.exe' }
    if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) { $shellName = 'pwsh' }
    $terminalShell = Join-Path $PSHOME $shellName
    # Terminal's Ctrl+Shift+F2 tab runs the bin launcher in a fresh process without a
    # personal PowerShell profile; it must also reach uv.exe past a batch shim.
    [IO.File]::WriteAllText((Join-Path $checkout 'bin/ssh_picker.py'),
        "import json, os, sys; print(json.dumps({'args': sys.argv[1:], 'mise': os.environ.get('DALFTUI_TAB_MISE'), 'python': sys.executable})); sys.exit(17)")
    $previousPath = $env:PATH
    # The tab never shows a prompt, so it must not load the interactive profile:
    # fakes first on PATH record a mise activation or an Oh My Posh init. mise's
    # environment still applies, as after activation: its [env] variables reach SSH.
    $tabTools = Join-Path $root 'tab tools'
    [IO.Directory]::CreateDirectory($tabTools) | Out-Null
    $tabLog = Join-Path $root 'tab-tools.txt'
    if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
        [IO.File]::WriteAllLines((Join-Path $tabTools 'oh-my-posh.cmd'), @('@echo off', ('echo oh-my-posh %*>> "' + $tabLog + '"')))
        [IO.File]::WriteAllLines((Join-Path $tabTools 'mise.cmd'), @('@echo off', ('echo mise %*>> "' + $tabLog + '"'),
            "echo `$env:DALFTUI_TAB_MISE = 'env'"))
        $env:PATH = $tabTools + [IO.Path]::PathSeparator + $shimBin + [IO.Path]::PathSeparator + $env:PATH
    }
    # The tab remembers its Python under LOCALAPPDATA: only a temporary one here.
    $previousLocalAppData = $env:LOCALAPPDATA
    $env:LOCALAPPDATA = Join-Path $root ("tab app data " + [char]0xe9)
    $tabCache = Join-Path $env:LOCALAPPDATA 'dalftui\python-path.txt'
    # The tab must also start under Windows' default Restricted policy; the variable
    # sets that policy for the process unless the command line overrides it.
    $previousPolicy = $env:PSExecutionPolicyPreference
    $env:PSExecutionPolicyPreference = 'Restricted'
    try {
        $argumentJson = & $terminalShell -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $checkout 'bin/ssh-tab.ps1')
        $tabExitCode = $LASTEXITCODE
        Assert-True ($tabExitCode -eq 17) 'The Terminal launcher must preserve SSH/picker exit status'
        $tabResult = ConvertFrom-Json -InputObject $argumentJson
        Assert-True (($tabResult.args -join ' ') -eq '--pick') "The Terminal launcher must open the picker through uv.exe: $argumentJson"
        if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
            Assert-True ([IO.File]::ReadAllText($tabLog).Trim() -eq 'mise env -s pwsh') 'The Terminal launcher must not load the interactive profile'
            Assert-True ($tabResult.mise -eq 'env') "The Terminal launcher must apply mise's environment with uv.exe on PATH: $argumentJson"
            # The first tab remembers the Python uv found and runs the picker with it.
            $cachedPython = [IO.File]::ReadAllText($tabCache)
            Assert-True ([IO.File]::Exists($cachedPython) -and $cachedPython -match '\\python[0-9.]*\.exe\z' -and
                         $tabResult.python -eq $cachedPython) "The Terminal launcher must remember its Python: $cachedPython $argumentJson"
            Remove-Item -LiteralPath $tabLog, $tabCache
            # Without uv.exe on PATH, the tab takes uv.exe from mise's environment.
            $uvDirectory = Split-Path -Parent (Get-Command uv -CommandType Application -All |
                Where-Object { $_.Extension -eq '.exe' } | Select-Object -First 1).Source
            [IO.File]::WriteAllLines((Join-Path $tabTools 'mise.cmd'), @('@echo off', ('echo mise %*>> "' + $tabLog + '"'),
                ('echo $env:PATH = ' + (ConvertTo-DalftuiSingleQuotedLiteral $uvDirectory) + ' + [IO.Path]::PathSeparator + $env:PATH')))
            $env:PATH = $tabTools + [IO.Path]::PathSeparator + (Join-Path $env:SystemRoot 'System32')
            $argumentJson = & $terminalShell -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $checkout 'bin/ssh-tab.ps1')
            Assert-True ($LASTEXITCODE -eq 17 -and ((ConvertFrom-Json -InputObject $argumentJson).args -join ' ') -eq '--pick') `
                "The Terminal launcher must find uv.exe through mise: $argumentJson"
            Assert-True ([IO.File]::ReadAllText($tabLog).Trim() -eq 'mise env -s pwsh') 'The Terminal launcher must load only mise env'
            # With less on PATH, uv may find another Python, such as its own on CI runners.
            $cachedPython = [IO.File]::ReadAllText($tabCache)
            Assert-True ([IO.File]::Exists($cachedPython) -and
                         (ConvertFrom-Json -InputObject $argumentJson).python -eq $cachedPython) `
                "The Terminal launcher must remember the Python found through mise: $cachedPython $argumentJson"
            # A remembered Python needs neither uv nor mise; the picker's status passes through.
            $env:PATH = Join-Path $env:SystemRoot 'System32'
            $argumentJson = & $terminalShell -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $checkout 'bin/ssh-tab.ps1')
            $tabResult = ConvertFrom-Json -InputObject $argumentJson
            Assert-True ($LASTEXITCODE -eq 17 -and ($tabResult.args -join ' ') -eq '--pick' -and $tabResult.python -eq $cachedPython) `
                "The Terminal launcher must run the remembered Python without uv: $argumentJson"
            # A remembered Python that is gone, unreadable or cannot start is asked of uv again.
            $brokenPython = Join-Path $root 'broken python\python.exe'
            [IO.Directory]::CreateDirectory((Split-Path -Parent $brokenPython)) | Out-Null
            [IO.File]::WriteAllText($brokenPython, 'not a program')
            $env:PATH = $tabTools + [IO.Path]::PathSeparator + (Join-Path $env:SystemRoot 'System32')
            foreach ($stale in @((Join-Path $root 'gone\python.exe'), "garbage`0`n", $brokenPython)) {
                [IO.File]::WriteAllText($tabCache, $stale)
                $argumentJson = & $terminalShell -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $checkout 'bin/ssh-tab.ps1')
                $tabResult = ConvertFrom-Json -InputObject $argumentJson
                Assert-True ($LASTEXITCODE -eq 17 -and $tabResult.python -eq $cachedPython -and
                             [IO.File]::ReadAllText($tabCache) -eq $cachedPython) `
                    "The Terminal launcher must replace a remembered Python that cannot run ($stale): $argumentJson"
            }
            # uv uses a .venv in the starting directory; the tab remembers its base Python.
            $venvStart = Join-Path $root 'venv start'
            & (Join-Path $uvDirectory 'uv.exe') venv --quiet --python $cachedPython (Join-Path $venvStart '.venv')
            Assert-True ($LASTEXITCODE -eq 0) 'uv must create the test virtual environment'
            Remove-Item -LiteralPath $tabCache
            Push-Location -LiteralPath $venvStart
            try { $argumentJson = & $terminalShell -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $checkout 'bin/ssh-tab.ps1') }
            finally { Pop-Location }
            # uv run would report the virtual environment's Python: the picker ran the remembered one.
            Assert-True ($LASTEXITCODE -eq 17 -and [IO.File]::ReadAllText($tabCache) -eq $cachedPython -and
                         (ConvertFrom-Json -InputObject $argumentJson).python -eq $cachedPython) `
                "The Terminal launcher must not remember a virtual environment's Python: $argumentJson"
            # Without a fully qualified LOCALAPPDATA, the tab remembers nothing.
            $env:LOCALAPPDATA = 'relative app data'
            Push-Location -LiteralPath $root
            try { $argumentJson = & $terminalShell -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $checkout 'bin/ssh-tab.ps1') }
            finally { Pop-Location }
            # uv may keep its own cache there; only the tab's folder must be absent.
            Assert-True ($LASTEXITCODE -eq 17 -and -not (Test-Path -LiteralPath (Join-Path $root 'relative app data\dalftui'))) `
                "The Terminal launcher must ignore a relative LOCALAPPDATA: $argumentJson"
            # Without uv.exe, mise or a remembered Python, the tab explains what is missing.
            $env:LOCALAPPDATA = Split-Path -Parent (Split-Path -Parent $tabCache)
            [IO.File]::WriteAllText($tabCache, $brokenPython)
            $previousErrorActionPreference = $ErrorActionPreference
            $env:PATH = Join-Path $env:SystemRoot 'System32'
            try {
                $ErrorActionPreference = 'Continue'
                $failureOutput = & $terminalShell -NoLogo -NoProfile -ExecutionPolicy Bypass -File (Join-Path $checkout 'bin/ssh-tab.ps1') 2>&1
                $failureExitCode = $LASTEXITCODE
            } finally { $ErrorActionPreference = $previousErrorActionPreference }
            Assert-True ($failureExitCode -eq 1 -and ($failureOutput | Out-String).Contains('uv is required')) `
                "The Terminal launcher must report that uv is missing: $failureOutput"
        }
    } finally {
        $env:PATH = $previousPath
        $env:PSExecutionPolicyPreference = $previousPolicy
        $env:LOCALAPPDATA = $previousLocalAppData
    }

    # Unix-like aliases need their tools. Load the profile at global scope in a
    # fresh shell, first without the tools, then with fakes that echo arguments.
    $fakeTools = Join-Path $root 'fake unix tools'
    $noTools = Join-Path $root 'no unix tools'
    [IO.Directory]::CreateDirectory($fakeTools) | Out-Null
    [IO.Directory]::CreateDirectory($noTools) | Out-Null
    foreach ($tool in @('lsd', 'wget2', 'btop', 'gsudo', 'notepad++', 'curl', 'bat', 'du')) {
        if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
            [IO.File]::WriteAllText((Join-Path $fakeTools "$tool.cmd"), "@echo $tool %*")
        } else {
            [IO.File]::WriteAllText((Join-Path $fakeTools $tool), "#!/bin/sh`necho $tool `"`$@`"`n")
            chmod +x (Join-Path $fakeTools $tool)
        }
    }
    $unixScript = Join-Path $root 'unix-aliases.ps1'
    [IO.File]::WriteAllLines($unixScript, @(
        '$ErrorActionPreference = ''Stop''',
        'if ([Environment]::OSVersion.Platform -ne [PlatformID]::Win32NT) {',
        '    # Like Windows PowerShell 5.1, whose ls and cat are AllScope aliases.',
        '    Set-Alias ls Get-ChildItem -Option AllScope -Scope Global',
        '    Set-Alias cat Get-Content -Option AllScope -Scope Global',
        '}',
        'function Get-UnixNames {',
        '    (@(''ls'', ''cat'', ''wget'', ''htop'', ''sudo'', ''notepad'', ''curl'', ''du'') | ForEach-Object {',
        '        $command = Get-Command $_ -ErrorAction SilentlyContinue | Select-Object -First 1',
        '        "$_=$($command.CommandType):$(if ($command.CommandType -eq ''Alias'') { $command.Definition })"',
        '    }) -join '' ''',
        '}',
        '$env:PATH = $env:DALFTUI_TEST_NO_TOOLS',
        ('. ' + (ConvertTo-DalftuiSingleQuotedLiteral $connectionProfile)),
        'Get-UnixNames',
        '$env:PATH = $env:DALFTUI_TEST_FAKE_TOOLS',
        ('. ' + (ConvertTo-DalftuiSingleQuotedLiteral $connectionProfile)),
        'Get-UnixNames',
        'cat ''some file.txt'''), [Text.UTF8Encoding]::new($true))
    $env:DALFTUI_TEST_NO_TOOLS = $noTools
    $env:DALFTUI_TEST_FAKE_TOOLS = $fakeTools
    try {
        $unixOutput = @(& $terminalShell -NoLogo -NoProfile -Command (
            '. ' + (ConvertTo-DalftuiSingleQuotedLiteral $unixScript)))
    } finally {
        Remove-Item Env:DALFTUI_TEST_NO_TOOLS, Env:DALFTUI_TEST_FAKE_TOOLS
    }
    Assert-True ($LASTEXITCODE -eq 0 -and $unixOutput.Count -eq 3) "The profile must load with and without Unix tools: $unixOutput"
    Assert-True ($unixOutput[0] -match '^ls=Alias:Get-ChildItem cat=Alias:Get-Content ' -and
                 $unixOutput[0] -notmatch 'wget2|btop|gsudo|notepad\+\+|fake unix tools' -and $unixOutput[0] -match ' du=Function:$') `
        "Missing Unix tools must keep the built-in commands: $($unixOutput[0])"
    $fakeCurl = (Get-Command (Join-Path $fakeTools 'curl') -CommandType Application).Source
    Assert-True ($unixOutput[1] -eq "ls=Alias:lsd cat=Function: wget=Alias:wget2 htop=Alias:btop sudo=Alias:gsudo notepad=Alias:notepad++ curl=Alias:$fakeCurl du=Application:") `
        "Installed Unix tools must replace the built-in commands: $($unixOutput[1])"
    # A Windows .cmd fake echoes the quotes PowerShell adds around "some file.txt".
    Assert-True (($unixOutput[2] -replace '"') -eq 'bat --style=plain some file.txt') "cat must run bat: $($unixOutput[2])"

    # mise prints nothing when it cannot start (no VC++ runtime); the profile must skip it quietly.
    foreach ($case in @(@('broken', ''), @('working', 'function global:_mise_hook {}'))) {
        $miseTools = Join-Path $root "mise $($case[0])"
        [IO.Directory]::CreateDirectory($miseTools) | Out-Null
        if ([Environment]::OSVersion.Platform -eq [PlatformID]::Win32NT) {
            [IO.File]::WriteAllText((Join-Path $miseTools 'mise.cmd'), $(if ($case[1]) { "@echo $($case[1])" } else { '@exit /b 1' }))
        } else {
            [IO.File]::WriteAllText((Join-Path $miseTools 'mise'), "#!/bin/sh`n" + $(if ($case[1]) { "echo '$($case[1])'`n" } else { "exit 1`n" }))
            chmod +x (Join-Path $miseTools 'mise')
        }
        $miseScript = Join-Path $root "mise-$($case[0]).ps1"
        [IO.File]::WriteAllLines($miseScript, @(
            '$ErrorActionPreference = ''Stop''',
            ('$env:PATH = ' + (ConvertTo-DalftuiSingleQuotedLiteral $miseTools)),
            ('. ' + (ConvertTo-DalftuiSingleQuotedLiteral $connectionProfile)),
            '"hook=$(Test-Path Function:\_mise_hook)"'), [Text.UTF8Encoding]::new($true))
        $miseOutput = @(& $terminalShell -NoLogo -NoProfile -Command ('. ' + (ConvertTo-DalftuiSingleQuotedLiteral $miseScript)) 2>&1)
        $expected = "hook=$([bool]$case[1])"
        Assert-True ($LASTEXITCODE -eq 0 -and ($miseOutput -join "`n") -eq $expected) `
            "The profile must load with a $($case[0]) mise: $miseOutput"
    }

    Push-Location -LiteralPath $root
    try {
        touch 'touch a.txt' 'touch b.txt'
        Assert-True ((Test-Path 'touch a.txt') -and (Test-Path 'touch b.txt')) 'touch must create every file'
        (Get-Item 'touch a.txt').LastWriteTime = [datetime]'2020-01-01'
        touch 'touch a.txt'
        Assert-True ((Get-Item 'touch a.txt').LastWriteTime.Year -gt 2020) 'touch must update an existing file'
        # A real wc on PATH (Linux, Git for Windows) replaces the profile's function.
        if ((Get-Command wc | Select-Object -First 1).CommandType -eq 'Function') {
            Assert-True ((@('one two', 'three') | wc -l -w) -eq "2`t3") 'wc -l -w must count piped text'
        }
    } finally { Pop-Location }

    $settingsPath = Join-Path $root 'terminal-settings.json'
    # Earlier versions installed Ctrl+Shift+F2/F3 actions; setup updates the F2 one and removes F3.
    # The old setup gist's PowerShell 7 profile is replaced once PowerShell 7 is found.
    [IO.File]::WriteAllText($settingsPath, '{"actions":[{"id":"User.DalftuiSshPicker","command":{"action":"newTab"}},' +
        '{"id":"User.DalftuiOpenFolderInCode","command":{"action":"sendInput","input":"x"}}],' +
        '"keybindings":[{"id":"User.DalftuiSshPicker","keys":"ctrl+shift+f2"},' +
        '{"id":"User.DalftuiOpenFolderInCode","keys":"ctrl+shift+f3"}],' +
        '"defaultProfile":"Windows PowerShell 7","profiles":{"list":[' +
        '{"guid":"{6c1d3b1e-0000-4000-8000-000000000001}","name":"Windows PowerShell 7","commandline":"pwsh.exe"}]}}')
    $python = Find-DalftuiPython
    $pythonArguments = $python.Arguments
    Set-DalftuiTerminalShortcut -Python $python.Source -PythonArguments $pythonArguments `
        -Checkout $checkout -SettingsPaths @($settingsPath)
    $settings = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($settingsPath))
    $actions = @($settings.actions)
    $keybindings = @($settings.keybindings)
    Assert-True ($actions.Count -eq 1 -and $actions[0].id -eq 'User.DalftuiSshPicker' -and
                 $keybindings.Count -eq 1 -and $keybindings[0].id -eq 'User.DalftuiSshPicker' -and
                 $keybindings[0].keys -eq 'ctrl+shift+f2') `
        "Setup must keep only the Ctrl+Shift+F2 action of earlier versions: $($actions | ConvertTo-Json -Compress -Depth 4)"
    $command = $actions[0].command
    # The shell is quoted only when its path has spaces; Python resolves 8.3 temp paths.
    $commandline = [string]$command.commandline
    Assert-True ($command.action -eq 'newTab' -and
                 ($commandline.StartsWith($terminalShell + ' -NoLogo -NoProfile -ExecutionPolicy Bypass -File ') -or
                  $commandline.StartsWith('"' + $terminalShell + '" -NoLogo -NoProfile -ExecutionPolicy Bypass -File ')) -and
                 $commandline.EndsWith([IO.Path]::Combine([IO.Path]::GetFileName($checkout), 'bin', 'ssh-tab.ps1') + '"')) `
        "Ctrl+Shift+F2 must open a new tab running the bin launcher with setup's PowerShell: $commandline"
    $defaults = $settings.profiles.defaults
    Assert-True ($defaults.font.face -eq 'FiraCode Nerd Font Mono' -and $defaults.cursorShape -eq 'bar' -and
                 $defaults.padding -eq '8, 8, 8, 8' -and $defaults.bellStyle -eq 'none') `
        "Setup must set the Terminal profile defaults: $($defaults | ConvertTo-Json -Compress)"
    $installedSettings = [IO.File]::ReadAllBytes($settingsPath)
    $terminalBackups = @(Get-ChildItem -LiteralPath $root -Filter 'terminal-settings.json*.bak')
    Set-DalftuiTerminalShortcut -Python $python.Source -PythonArguments $pythonArguments `
        -Checkout $checkout -SettingsPaths @($settingsPath)
    Assert-True ([Convert]::ToBase64String($installedSettings) -eq
                 [Convert]::ToBase64String([IO.File]::ReadAllBytes($settingsPath))) `
        'An unchanged setup must not rewrite an already configured Terminal'
    Assert-True (@(Get-ChildItem -LiteralPath $root -Filter 'terminal-settings.json*.bak').Count -eq
                 $terminalBackups.Count) `
        'An idempotent Terminal rerun must not create another backup'
    Assert-True (@($settings.profiles.list).Count -eq 1 -and $settings.defaultProfile -eq 'Windows PowerShell 7') `
        'Without PowerShell 7, setup must neither add nor replace Terminal profiles'
    # A Ctrl+Shift+F2 binding of the user's own is kept and reported; setup still
    # succeeds, on reruns too, and applies the other Terminal settings.
    $conflictPath = Join-Path $root 'conflict-settings.json'
    [IO.File]::WriteAllText($conflictPath, '{"keybindings":[{"id":"Personal.Action","keys":"ctrl+shift+f2"}]}')
    foreach ($run in 1, 2) {
        try {
            Set-DalftuiTerminalShortcut -Python $python.Source -PythonArguments $pythonArguments `
                -Checkout $checkout -SettingsPaths @($conflictPath)
        } catch { throw "A Ctrl+Shift+F2 binding of the user's own must not fail setup (run $run): $_" }
    }
    $conflict = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($conflictPath))
    Assert-True (@($conflict.keybindings).Count -eq 1 -and $conflict.keybindings[0].id -eq 'Personal.Action' -and
                 -not $conflict.actions -and $conflict.profiles.defaults.cursorShape -eq 'bar') `
        "Setup must keep the user's Ctrl+Shift+F2 binding and apply the other settings: $($conflict | ConvertTo-Json -Compress -Depth 4)"
    $vscodeSettingsPath = Join-Path $root 'vscode-settings.json'
    [IO.File]::WriteAllText($vscodeSettingsPath, "{`r`n    // personal`r`n}`r`n")
    Set-DalftuiTerminalShortcut -Python $python.Source -PythonArguments $pythonArguments `
        -Checkout $checkout -SettingsPaths @($settingsPath) -VSCodeSettingsPath $vscodeSettingsPath
    $vscodeText = [IO.File]::ReadAllText($vscodeSettingsPath)
    Assert-True ($vscodeText.Contains('// personal') -and
                 $vscodeText.Contains('"terminal.integrated.fontFamily": "FiraCode Nerd Font Mono"') -and
                 $vscodeText.Contains('"terminal.integrated.fontSize": 12')) `
        "Setup must set the VS Code terminal font and keep comments: $vscodeText"
    $fakePwsh = Join-Path $root 'Power Shell\pwsh.exe'
    foreach ($run in 1, 2) {
        Set-DalftuiTerminalShortcut -Python $python.Source -PythonArguments $pythonArguments `
            -Checkout $checkout -SettingsPaths @($settingsPath) -PowerShell7 $fakePwsh
        if ($run -eq 1) { $installedSettings = [IO.File]::ReadAllBytes($settingsPath) }
    }
    Assert-True ([Convert]::ToBase64String($installedSettings) -eq
                 [Convert]::ToBase64String([IO.File]::ReadAllBytes($settingsPath))) `
        'A PowerShell 7 profile rerun must not rewrite Terminal settings'
    $settings = ConvertFrom-Json -InputObject ([IO.File]::ReadAllText($settingsPath))
    $profiles = @($settings.profiles.list)
    Assert-True ($profiles.Count -eq 2 -and $profiles[0].source -eq 'Windows.Terminal.PowershellCore' -and
                 $profiles[1].name -eq 'Windows PowerShell 7 (Admin)' -and $profiles[1].elevate -and
                 $profiles[1].commandline -eq ('"' + $fakePwsh + '"')) `
        "Setup must customize PowerShell 7, add an elevated copy and remove the gist's: $($profiles | ConvertTo-Json -Compress)"
    Assert-True ($settings.defaultProfile -eq $profiles[0].guid) `
        "A default gist profile must be replaced by PowerShell 7: $($settings.defaultProfile)"
    # Uninstall removes only setup's block, keeps the rest and reports a second run.
    $uninstallProfile = Join-Path $root 'uninstall profile.ps1'
    $personalText = "# personal " + [char]0xe9 + "`r`nfunction dssh { 'old' }`r`n"
    [IO.File]::WriteAllText($uninstallProfile, $personalText, [Text.Encoding]::Unicode)
    Write-DalftuiProfile -Path $uninstallProfile -Checkout $checkout
    $installedBytes = [IO.File]::ReadAllBytes($uninstallProfile)
    Remove-DalftuiProfile -Path $uninstallProfile -DryRun
    Assert-True ([Convert]::ToBase64String($installedBytes) -eq
                 [Convert]::ToBase64String([IO.File]::ReadAllBytes($uninstallProfile))) 'A dry run must leave the profile unchanged'
    $backupCount = @(Get-ChildItem -LiteralPath $root -Filter 'uninstall profile.ps1*.bak').Count
    Remove-DalftuiProfile -Path $uninstallProfile
    Assert-True ([IO.File]::ReadAllText($uninstallProfile) -eq $personalText) 'Uninstall must keep personal profile text and line endings'
    Assert-True (@(Get-ChildItem -LiteralPath $root -Filter 'uninstall profile.ps1*.bak').Count -eq $backupCount + 1) `
        'Uninstall must back up the profile it changes'
    $uninstalledBytes = [IO.File]::ReadAllBytes($uninstallProfile)
    Assert-True ($uninstalledBytes[0] -eq 0xEF -and $uninstalledBytes[1] -eq 0xBB) 'Uninstall must keep the profile encoding'
    $output = Remove-DalftuiProfile -Path $uninstallProfile 6>&1 | Out-String
    Assert-True ($output.Contains('No dalftui block') -and
                 @(Get-ChildItem -LiteralPath $root -Filter 'uninstall profile.ps1*.bak').Count -eq $backupCount + 1) `
        'A second uninstall must report nothing to remove'
    $editedBlock = "# >>> dalftui >>>`n. 'C:\old\bin/profile.ps1'`nSet-Alias x y`n# <<< dalftui <<<`n"
    [IO.File]::WriteAllText($uninstallProfile, $editedBlock)
    Remove-DalftuiProfile -Path $uninstallProfile -WarningAction SilentlyContinue
    Assert-True ([IO.File]::ReadAllText($uninstallProfile) -eq $editedBlock) 'A block with personal lines must be kept'

    # Exercise -Uninstall end to end on the settings installed above.
    Write-DalftuiProfile -Path $uninstallProfile -Checkout $checkout
    [IO.File]::WriteAllText($uninstallProfile, "# mine`n" + [IO.File]::ReadAllText($uninstallProfile))
    $before = @($uninstallProfile, $settingsPath, $vscodeSettingsPath) | ForEach-Object { [Convert]::ToBase64String([IO.File]::ReadAllBytes($_)) }
    & {
        function Test-DalftuiWindowsPlatform { return $true }
        function Get-DalftuiInstalledVSCodeSettingsPath([string]$RequestedPath) { return $vscodeSettingsPath }
        Invoke-DalftuiWindowsSetup -Uninstall -DryRun -TargetProfile $uninstallProfile -Checkout $checkout `
            -SettingsPaths @($settingsPath) | Out-Null
        $after = @($uninstallProfile, $settingsPath, $vscodeSettingsPath) | ForEach-Object { [Convert]::ToBase64String([IO.File]::ReadAllBytes($_)) }
        Assert-True (($before -join ',') -eq ($after -join ',')) 'An uninstall dry run must change no file'
        Invoke-DalftuiWindowsSetup -Uninstall -TargetProfile $uninstallProfile -Checkout $checkout `
            -SettingsPaths @($settingsPath) | Out-Null
    }
    Assert-True ([IO.File]::ReadAllText($uninstallProfile) -eq "# mine`n") 'Uninstall must remove the profile block'
    $terminalText = [IO.File]::ReadAllText($settingsPath)
    Assert-True (-not $terminalText.Contains('Dalftui') -and -not $terminalText.Contains('FiraCode Nerd Font') -and
                 -not $terminalText.Contains('cursorShape') -and
                 -not $terminalText.Contains('Windows PowerShell 7 (Admin)')) "Uninstall must remove Terminal entries: $terminalText"
    $vscodeText = [IO.File]::ReadAllText($vscodeSettingsPath)
    Assert-True ($vscodeText.Contains('// personal') -and -not $vscodeText.Contains('terminal.integrated')) `
        "Uninstall must remove the VS Code font and keep comments: $vscodeText"
    # A -VSCodePath whose Code.exe was removed still finds portable data, or is skipped.
    $removedCode = Join-Path $root 'removed VS Code'
    [IO.Directory]::CreateDirectory((Join-Path $removedCode 'data')) | Out-Null
    Assert-True ((Get-DalftuiInstalledVSCodeSettingsPath $removedCode) -eq
                 (Join-Path $removedCode 'data\user-data\User\settings.json')) 'Uninstall must find portable data without Code.exe'
    Assert-True ($null -eq (Get-DalftuiInstalledVSCodeSettingsPath (Join-Path $root 'missing') 3>$null)) `
        'A missing -VSCodePath must skip VS Code instead of failing'
    & {
        function Test-DalftuiWindowsPlatform { return $true }
        Assert-Throws { Invoke-DalftuiWindowsSetup -DryRun -TargetProfile $uninstallProfile -NoTerminal } `
            '-DryRun without -Uninstall must be rejected'
    }
    Write-Host "Passed $checks Windows setup assertions."
    # The exit-status test above deliberately ran a failing native command.
    $global:LASTEXITCODE = 0
} finally {
    Remove-Item -LiteralPath $root -Recurse -Force
}
