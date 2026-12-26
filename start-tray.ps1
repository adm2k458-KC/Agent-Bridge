<#
.SYNOPSIS
    Portable per-user Agent Bridge Windows Tray Status UI launcher (Windows PowerShell 5.1+ / pwsh).

.DESCRIPTION
    Launches `tray_status_ui.py` using `pythonw.exe` by default (no stray console window, no second
    job scheduler, and no plaintext bearer token in environment variables or command-line arguments).
    Safe to run from a read-only program directory and alongside an active `server.py --production`
    instance; minimizing or closing the Tray UI never stops background MCP/Orca jobs.
#>
[CmdletBinding()]
param(
    [string]$UserConfig = '',
    [string]$StateDir = '',
    [string]$ProgramRoot = '',
    [string]$PythonExe = '',
    [switch]$StartMinimized,
    [switch]$NoActivate,
    [switch]$SnapshotJson,
    [switch]$Console,
    [switch]$GuidedOrcaSetup,
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$ExtraArgs
)

$ErrorActionPreference = 'Stop'
Remove-Item Env:PYTHONPATH, Env:PYTHONSAFEPATH, Env:ORCA_MCP_BEARER_TOKEN -ErrorAction SilentlyContinue

$progDir = if ($ProgramRoot -and $ProgramRoot.Trim()) { $ProgramRoot.Trim() } else { $PSScriptRoot }
$cfgPath = if ($UserConfig -and $UserConfig.Trim()) {
    $UserConfig.Trim()
} elseif ($env:BRIDGE_USER_CONFIG -and $env:BRIDGE_USER_CONFIG.Trim()) {
    $env:BRIDGE_USER_CONFIG.Trim()
} elseif ($env:LOCALAPPDATA) {
    $candidate = Join-Path $env:LOCALAPPDATA 'AgentBridge\user-config.json'
    if (Test-Path -LiteralPath $candidate) { $candidate } else { '' }
} else {
    ''
}

$pyPath = if ($PythonExe -and $PythonExe.Trim()) {
    $PythonExe.Trim()
} else {
    $exeNames = if ($Console -or $SnapshotJson -or ($ExtraArgs -contains '--snapshot-json')) { @('python.exe') } else { @('pythonw.exe', 'python.exe') }
    $resolved = ''
    $venvRoots = @()
    if ($cfgPath) {
        $venvRoots += (Split-Path -Parent $cfgPath)
    }
    if ($env:LOCALAPPDATA) {
        $venvRoots += (Join-Path $env:LOCALAPPDATA 'AgentBridge')
    }
    $venvRoots += $progDir
    foreach ($vRoot in $venvRoots) {
        foreach ($name in $exeNames) {
            $cand = Join-Path $vRoot (".venv\Scripts\$name")
            if (Test-Path -LiteralPath $cand) { $resolved = $cand; break }
        }
        if ($resolved) { break }
    }
    if (-not $resolved) {
        [Console]::Error.WriteLine("No Python virtual environment found under user config directory, '%LOCALAPPDATA%\AgentBridge\.venv', or '$progDir\.venv'. Create a venv, install requirements.txt, and pass -PythonExe.")
        exit 2
    }
    $resolved
}

$trayPy = Join-Path $progDir 'tray_status_ui.py'
if (-not (Test-Path -LiteralPath $trayPy)) {
    throw "Missing tray_status_ui.py in program directory '$progDir'."
}

$launchArgs = @('-B', '-P', $trayPy)
if ($cfgPath) {
    $launchArgs += @('--user-config', $cfgPath)
}
if ($StateDir -and $StateDir.Trim()) {
    $launchArgs += @('--state-dir', $StateDir.Trim())
}
if ($StartMinimized) {
    $launchArgs += '--start-minimized'
}
if ($NoActivate) {
    $launchArgs += '--no-activate'
}
if ($SnapshotJson) {
    $launchArgs += '--snapshot-json'
}
if ($GuidedOrcaSetup) {
    $launchArgs += '--guided-orca-setup'
}
if ($ExtraArgs) {
    $launchArgs += $ExtraArgs
}

& $pyPath @launchArgs
exit $LASTEXITCODE
