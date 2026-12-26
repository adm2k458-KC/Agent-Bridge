<#
.SYNOPSIS
    Portable per-user Agent Bridge MCP production launcher (Windows PowerShell 5.1+ / pwsh).

.DESCRIPTION
    Launches `server.py --production --user-config <path>` with PYTHONPATH/PYTHONSAFEPATH cleared
    and per-user CurrentUser DPAPI credentials decrypted in-process (never placed in environment
    variables or command-line arguments). Safe to run when the program directory is read-only.
#>
[CmdletBinding()]
param(
    [string]$UserConfig = '',
    [string]$ProgramRoot = '',
    [string]$PythonExe = '',
    [switch]$Guided,
    [switch]$Console,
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
    Join-Path $env:LOCALAPPDATA 'AgentBridge\user-config.json'
} else {
    throw "Specify -UserConfig or set BRIDGE_USER_CONFIG (LOCALAPPDATA is unset)."
}

$pyPath = if ($PythonExe -and $PythonExe.Trim()) {
    $PythonExe.Trim()
} else {
    $cfgDir = Split-Path -Parent $cfgPath
    $candidates = @(
        (Join-Path $cfgDir '.venv\Scripts\python.exe')
    )
    if ($env:LOCALAPPDATA) {
        $candidates += (Join-Path $env:LOCALAPPDATA 'AgentBridge\.venv\Scripts\python.exe')
    }
    $candidates += (Join-Path $progDir '.venv\Scripts\python.exe')
    $foundPy = ''
    foreach ($cand in $candidates) {
        if (Test-Path -LiteralPath $cand) {
            $foundPy = $cand
            break
        }
    }
    if ($foundPy) {
        $foundPy
    } else {
        throw "No Python virtual environment found under '$cfgDir', '%LOCALAPPDATA%\AgentBridge\.venv', or '$progDir\.venv'. Create a venv with requirements.txt and pass -PythonExe."
    }
}

$userConfigPy = Join-Path $progDir 'user_config.py'
if (-not (Test-Path -LiteralPath $cfgPath)) {
    if ($Guided -and (Test-Path -LiteralPath $userConfigPy)) {
        & $pyPath -B -P $userConfigPy init --config $cfgPath --python-exe $pyPath | Out-Null
        if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    } else {
        [Console]::Error.WriteLine("Per-user configuration not found at '$cfgPath'. Run 'init-user.ps1', 'start-tray.ps1', or 'start-user.ps1 -Guided' to initialize per-user state and configure Orca.")
        exit 2
    }
}

if ($Guided) {
    if (-not (Test-Path -LiteralPath $userConfigPy)) {
        throw "Missing user_config.py in program directory '$progDir'."
    }
    $onboardArgs = @('-B', '-P', $userConfigPy, 'onboard-orca', '--config', $cfgPath)
    if ($Console) { $onboardArgs += '--console' }
    & $pyPath @onboardArgs | Out-Null
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
}

$serverPy = Join-Path $progDir 'server.py'
if (-not (Test-Path -LiteralPath $serverPy)) {
    throw "Missing server.py in program directory '$progDir'."
}

$launchArgs = @('-B', '-P', $serverPy, '--production', '--user-config', $cfgPath)
if ($ExtraArgs) {
    $launchArgs += $ExtraArgs
}

& $pyPath @launchArgs
exit $LASTEXITCODE
