' Launches the media-forge supervisor with no visible window.
' Called by the "MediaForge" scheduled task at BOOT (as DESKTOP-1EHVJ82\Giulio).
' shell.Run(..., 0, ...) passes SW_HIDE at CREATE time - hiding the window after
' start does not work on this host, because Windows Terminal is the default
' terminal and takes over any console created visible.
Option Explicit

Dim shell, fso, here, supervisor, host, rc

Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

here = fso.GetParentFolderName(WScript.ScriptFullName)
supervisor = here & "\Start-MediaForge.ps1"
host = "C:\Program Files\PowerShell\7\pwsh.exe"
If Not fso.FileExists(host) Then host = "powershell.exe"

shell.CurrentDirectory = fso.GetParentFolderName(here)
rc = shell.Run("""" & host & """ -NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & supervisor & """", 0, True)
WScript.Quit rc
