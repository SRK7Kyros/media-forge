<#
.SYNOPSIS
    Registers (or replaces) the MediaForge scheduled task that keeps the clone
    tree current for as long as the machine is on.

.DESCRIPTION
    One task, one long-lived supervisor, no window and no timer that regenerates
    the world:

      * at boot          - the stack is up before anyone signs in, and the
                           daemon's first pass reconciles whatever changed while
                           it was down;
      * at logon         - the safety net for a boot logon that failed (a rotated
                           password, a slow profile), because the same task
                           object is restarted but not re-triggered;
      * RestartOnFailure - the task's own process is the hidden launcher, so a
                           supervisor that dies comes back within a minute even
                           if nothing else is watching.

    The window is suppressed at CREATE time by `wscript.exe` running
    `launch-daemon-hidden.vbs` (shell.Run with SW_HIDE). `-WindowStyle Hidden` on
    a console action would not do it: Windows Terminal is the default terminal on
    this host and takes over any console created visible.

    Principal: DESKTOP-1EHVJ82\Giulio, the account that owns the state directory
    and the .env. Task Scheduler cannot hand an existing task's stored password
    to a new one, so the password has to be supplied here:
    `-AccountPassword '<windows password>'` or `$env:OC_ACCOUNT_PASSWORD`
    (the variable `setup.ps1` in the opencode-remote config directory reads).
    Without one the task is registered as S4U instead: same account, same boot
    trigger, same elevated token, but no user profile, no DPAPI and no network
    credentials for that process - none of which media-forge needs, and the host
    ran this task that way until 2026-12-10.

.EXAMPLE
    .\Install-MediaForgeTask.ps1

.EXAMPLE
    $env:OC_ACCOUNT_PASSWORD = '<windows password>'; .\Install-MediaForgeTask.ps1
#>
[CmdletBinding()]
param(
    [string]$RepoRoot = (Split-Path -Parent (Split-Path -Parent $PSCommandPath)),
    [string]$TaskName = 'MediaForge',
    [string]$AccountPassword = ''
)

$ErrorActionPreference = 'Stop'

$launcher = Join-Path (Split-Path -Parent $PSCommandPath) 'launch-daemon-hidden.vbs'
$supervisor = Join-Path (Split-Path -Parent $PSCommandPath) 'Start-MediaForge.ps1'
foreach ($needed in @($launcher, $supervisor)) {
    if (-not (Test-Path -LiteralPath $needed)) { throw "missing service script: $needed" }
}
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path
$serviceDir = Split-Path -Parent $launcher
$user = "$env:USERDOMAIN\$env:USERNAME"

$action = New-ScheduledTaskAction -Execute (Join-Path $env:SystemRoot 'System32\wscript.exe') `
    -Argument "`"$launcher`"" -WorkingDirectory $serviceDir

$triggers = @(
    New-ScheduledTaskTrigger -AtStartup
    New-ScheduledTaskTrigger -AtLogOn -User $user
    # The only timer in the design, and it does no work of its own: while the
    # supervisor is alive the task is Running, so `IgnoreNew` makes this trigger
    # a no-op; when it is Ready (the supervisor died) this launches the hidden
    # wrapper again within a minute. Measured 2026-12-10: `RestartOnFailure` alone
    # did NOT bring a killed supervisor back, whatever its exit code.
    New-ScheduledTaskTrigger -Once -At (Get-Date).Date.AddMinutes(2) `
        -RepetitionInterval (New-TimeSpan -Minutes 1) `
        -RepetitionDuration (New-TimeSpan -Days 3650)
)

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -DontStopOnIdleEnd `
    -StartWhenAvailable `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Seconds 0) `
    -MultipleInstances IgnoreNew `
    -Priority 7
$settings.DisallowStartIfOnBatteries = $false
$settings.StopIfGoingOnBatteries = $false
$settings.Hidden = $true
$settings.RunOnlyIfIdle = $false
$settings.WakeToRun = $false

Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue | ForEach-Object {
    Unregister-ScheduledTask -TaskName $_.TaskName -Confirm:$false
}

if (-not $AccountPassword) { $AccountPassword = $env:OC_ACCOUNT_PASSWORD }
if ($AccountPassword) {
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers `
        -Settings $settings -User $user -Password $AccountPassword -RunLevel Highest `
        -Description 'Keeps the media-forge clone tree, artwork and library current: one hidden supervisor, event-driven regenerations.' | Out-Null
}
else {
    Write-Warning ('no -AccountPassword / OC_ACCOUNT_PASSWORD: registering S4U. ' +
        'Re-run with the Windows password for LogonType Password.')
    $principal = New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Highest
    Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $triggers `
        -Settings $settings -Principal $principal `
        -Description 'Keeps the media-forge clone tree, artwork and library current: one hidden supervisor, event-driven regenerations.' | Out-Null
}

$task = Get-ScheduledTask -TaskName $TaskName
Write-Output "registered $($task.TaskName) as $($task.Principal.UserId) ($($task.Principal.LogonType), $($task.Principal.RunLevel))"
Write-Output "hidden: $($task.Settings.Hidden)  multiple instances: $($task.Settings.MultipleInstances)"
Write-Output "restart: count $($task.Settings.RestartCount) every $($task.Settings.RestartInterval)"
Write-Output "action: wscript.exe `"$launcher`""
Write-Output "logs: $RepoRoot\logs (supervisor.log + mediaforge.log)"
Write-Output "next: Start-ScheduledTask -TaskName $TaskName"
