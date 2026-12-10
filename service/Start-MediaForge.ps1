<#
.SYNOPSIS
    Supervises `mediaforge daemon` and never lets it stay down.

.DESCRIPTION
    Runs the daemon in a loop and restarts it when it exits - for any reason,
    including a clean exit, because nothing on this host is supposed to stop it.
    The python process writes the readable log (`<repo>\logs\mediaforge.log`),
    this wrapper writes `logs\supervisor.log`, and the two together answer "is it
    up, and what did it do".

    The daemon owns no state: every reconcile it starts is a `mediaforge sync`
    or `mediaforge sweep` child. So a restart costs a full pass, nothing more -
    it never leaves a half-written database behind.

    ONE INSTANCE, two layers, and both are needed:
      * this script takes `Global\MediaForgeSupervisor-<repo hash>`, so a second
        supervisor (a manual start beside the task's) exits at once instead of
        racing it;
      * `mediaforge daemon` takes its own mutex per state directory, so a second
        daemon exits code 4 even if a supervisor is bypassed entirely.

    Nothing here parses the source tree; that is the tool's job. Keep this
    script dumb: a supervisor that does work of its own is a second place to
    debug.
#>
[CmdletBinding()]
param(
    [string]$RepoRoot = (Split-Path -Parent (Split-Path -Parent $PSCommandPath)),
    [string]$Python = '',
    [int]$RestartDelaySeconds = 15,
    [string[]]$ExtraArgs = @()
)

$ErrorActionPreference = 'Stop'

$script:LogDir = Join-Path $RepoRoot 'logs'
$script:SupervisorLog = Join-Path $script:LogDir 'supervisor.log'
$script:MaxLogBytes = 5MB

function Write-Line {
    param([string]$Text)
    $line = '{0:yyyy-MM-dd HH:mm:ss} {1}' -f (Get-Date), $Text
    try {
        New-Item -ItemType Directory -Force -Path $script:LogDir | Out-Null
        if ((Test-Path -LiteralPath $script:SupervisorLog) -and
            (Get-Item -LiteralPath $script:SupervisorLog).Length -gt $script:MaxLogBytes) {
            Move-Item -LiteralPath $script:SupervisorLog `
                -Destination (Join-Path $script:LogDir 'supervisor.1.log') -Force
        }
        Add-Content -LiteralPath $script:SupervisorLog -Value $line -Encoding utf8
    }
    catch {
        # A supervisor that cannot write its own log must still supervise.
    }
    Write-Output $line
}

function Resolve-Python {
    param([string]$Repo)
    if ($Python) {
        if (-not (Test-Path -LiteralPath $Python)) {
            throw "the interpreter given in -Python does not exist: $Python"
        }
        return (Resolve-Path -LiteralPath $Python).Path
    }
    $venv = Join-Path $Repo '.venv\Scripts\python.exe'
    if (Test-Path -LiteralPath $venv) { return (Resolve-Path -LiteralPath $venv).Path }
    $onPath = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($onPath) { return $onPath.Source }
    throw "no interpreter found: create $venv or pass -Python <path>"
}

function Get-StreamTarget {
    # A 40 MB daemon.out from a month of full passes is not a log, it is a wall.
    param([string]$Path)
    if ((Test-Path -LiteralPath $Path) -and (Get-Item -LiteralPath $Path).Length -gt $script:MaxLogBytes) {
        Move-Item -LiteralPath $Path -Destination ($Path -replace '\.(out|err)$', '.1.$1') -Force
    }
    return $Path
}

function Enter-SingleInstance {
    # Global\, not Local\: a Local\ mutex is per-session, so a supervisor in a
    # task session and one in an interactive session would not exclude each
    # other - and both would then spawn a daemon over the same state directory.
    param([string]$Key)
    $sha = [System.Security.Cryptography.SHA1]::Create()
    try {
        $digest = $sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($Key.ToLowerInvariant()))
    }
    finally { $sha.Dispose() }
    $hash = ([BitConverter]::ToString($digest) -replace '-', '').Substring(0, 16).ToLowerInvariant()
    $script:Mutex = New-Object System.Threading.Mutex($false, "Global\MediaForgeSupervisor-$hash")
    try {
        return $script:Mutex.WaitOne(0)
    }
    catch [System.Threading.AbandonedMutexException] {
        # The previous supervisor died while holding it, which is exactly the
        # case this loop exists for.
        return $true
    }
}

if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot 'mediaforge\cli.py'))) {
    throw "RepoRoot does not look like a media-forge checkout: $RepoRoot"
}
$RepoRoot = (Resolve-Path -LiteralPath $RepoRoot).Path
Set-Location -LiteralPath $RepoRoot

if (-not (Enter-SingleInstance -Key $RepoRoot)) {
    Write-Line "another supervisor already holds this checkout ($RepoRoot); exiting"
    exit 0
}

# Task Scheduler's End action terminates the wscript it launched and nothing
# further, so a stopped task leaves this process (and the daemon) running with the
# mutex held: measured 2026-12-10, Stop-ScheduledTask left both alive and every
# later start exited at the mutex above. Watch the launcher instead: when it is
# gone, exit - the daemon follows within 5 s and the next start gets a clean tree.
try {
    $script:ParentPid = [int](Get-CimInstance Win32_Process -Filter "ProcessId=$PID").ParentProcessId
}
catch { $script:ParentPid = 0 }

function Test-LauncherAlive {
    if ($script:ParentPid -le 0) { return $true }
    return [bool](Get-Process -Id $script:ParentPid -ErrorAction SilentlyContinue)
}

function Wait-OrExit {
    param([int]$Seconds, [string]$Why = '')
    $deadline = (Get-Date).AddSeconds($Seconds)
    while ((Get-Date) -lt $deadline) {
        if (-not (Test-LauncherAlive)) {
            Write-Line "the task launcher (PID $script:ParentPid) is gone$Why; exiting"
            exit 0
        }
        Start-Sleep -Milliseconds 1000
    }
}

try { (Get-Process -Id $PID).PriorityClass = 'BelowNormal' } catch { }

# The readable log belongs in the workspace, not under %ProgramData% and never
# inside the clone tree: `logs\` is where a human (and .gitignore) expects it.
# Children inherit this - every sync/sweep writes its journal to the same file.
$env:MF_LOG_DIR = $script:LogDir
# accented titles are everywhere in this library; a pipe decoded as cp1252 would
# turn them into '?' in the daemon's copy of the child's report.
$env:PYTHONUTF8 = '1'
# The daemon exits when this pid is gone, so a supervisor that dies cannot leave
# an orphan holding the state directory and blocking every restart.
$env:MF_SUPERVISOR_PID = "$PID"

$pythonPath = Resolve-Python -Repo $RepoRoot
$argumentList = @('-m', 'mediaforge', 'daemon') + $ExtraArgs

Write-Line "supervisor up (PID $PID, mutex held; the daemon exits when this pid is gone)"
Write-Line "python: $pythonPath"
Write-Line "repo:   $RepoRoot"
Write-Line "logs:   $script:LogDir (daemon: mediaforge.log, wrapper: supervisor.log)"

$streak = 0
while ($true) {
    $outFile = Get-StreamTarget (Join-Path $script:LogDir 'daemon.out')
    $errFile = Get-StreamTarget (Join-Path $script:LogDir 'daemon.err')
    Write-Line 'starting mediaforge daemon'
    $started = Get-Date
    $code = 1
    try {
        # Never pipe a native command's stderr into a pipeline while
        # ErrorActionPreference is Stop: PowerShell turns each stderr line into an
        # ErrorRecord, the first one throws, the pipe closes and the child dies.
        # That produced a silent 30-second crash loop (measured 2026-11-12).
        # Redirect to files instead and report them after the child exits.
        $proc = Start-Process -FilePath $pythonPath -ArgumentList $argumentList `
            -WorkingDirectory $RepoRoot -NoNewWindow -PassThru `
            -RedirectStandardOutput $outFile -RedirectStandardError $errFile
        Write-Line "daemon PID $($proc.Id)"
        try { $proc.PriorityClass = 'BelowNormal' } catch { }
        # WaitForExit() alone would block for the daemon's whole life and never
        # notice that the task was stopped. Poll instead, so the child goes down
        # with this process.
        while (-not $proc.HasExited) {
            if (-not (Test-LauncherAlive)) {
                Write-Line "the task launcher (PID $script:ParentPid) is gone; stopping the daemon"
                try { Stop-Process -Id $proc.Id -Force } catch { }
                exit 0
            }
            Start-Sleep -Milliseconds 1000
        }
        $code = $proc.ExitCode
    }
    catch {
        Write-Line "daemon failed to start: $($_.Exception.Message)"
    }
    $ran = ((Get-Date) - $started).TotalSeconds
    Write-Line "mediaforge daemon exited with $code after $([int]$ran)s"
    foreach ($stream in @($errFile, $outFile)) {
        if (Test-Path -LiteralPath $stream) {
            Get-Content -LiteralPath $stream -Tail 15 | Where-Object { $_ } | ForEach-Object {
                Write-Line ("  " + $_)
            }
        }
    }

    # Exit code 4 is "another mediaforge holds the lock": a manual `sync`, or a
    # daemon somebody started by hand. Wait that one out rather than fighting
    # for the same state directory.
    if ($code -eq 4) {
        Wait-OrExit -Seconds 60 -Why ' (exit 4)'
        continue
    }

    # A run that lasted is a run that worked: restart it on the short clock. A
    # run that dies in seconds is a defect, and hammering it every 15 s would
    # bury the trace it is trying to leave. Back off, then keep going: this loop
    # never exits, so "it died" can never become "it stays dead".
    if ($ran -ge 60) { $streak = 0 } else { $streak = [Math]::Min($streak + 1, 4) }
    $delay = [Math]::Min($RestartDelaySeconds * [Math]::Pow(2, $streak), 300)
    if ($streak -gt 0) { Write-Line "short-lived run: waiting $([int]$delay)s before the next attempt" }
    Wait-OrExit -Seconds ([int]$delay) -Why ' while waiting to restart'
}
