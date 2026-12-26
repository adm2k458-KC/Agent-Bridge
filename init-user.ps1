<#
.SYNOPSIS
    Initialize per-user Agent Bridge startup configuration, writable state directory,
    CurrentUser DPAPI credential, Orca CLI discovery/manual selection, and portable launcher.

.DESCRIPTION
    Works under standard Windows PowerShell 5.1 (powershell.exe) or PowerShell 7 (pwsh.exe).
    Does NOT modify existing Windows accounts, scheduled tasks, live production deployments,
    or historical receipts. Supports running from a read-only program directory and starting
    setup before picking a project.
#>
[CmdletBinding()]
param(
    [string]$UserRoot = '',
    [string]$StateDir = '',
    [string]$ConfigPath = '',
    [string]$OrcaExe = '',
    [int]$Port = 18765,
    [string]$Project = 'orca-pilot',
    [string]$PythonExe = '',
    [string]$MigrateFromStateDir = '',
    [string]$MigrateMockDb = '',
    [switch]$RotateToken,
    [switch]$Guided,
    [switch]$Console
)

$ErrorActionPreference = 'Stop'
$programRoot = $PSScriptRoot
Remove-Item Env:PYTHONPATH, Env:PYTHONSAFEPATH -ErrorAction SilentlyContinue

function Resolve-PythonInterpreter {
    param([string]$Requested, [string]$ProgramDir, [string]$TargetUserRoot)
    if ($Requested -and $Requested.Trim()) {
        if (-not (Test-Path -LiteralPath $Requested)) {
            throw "Requested Python interpreter does not exist: $Requested"
        }
        return (Resolve-Path -LiteralPath $Requested).Path
    }
    $candidates = @()
    if ($TargetUserRoot -and $TargetUserRoot.Trim()) {
        $candidates += (Join-Path $TargetUserRoot '.venv\Scripts\python.exe')
    }
    if ($env:LOCALAPPDATA) {
        $candidates += (Join-Path $env:LOCALAPPDATA 'AgentBridge\.venv\Scripts\python.exe')
    }
    $candidates += (Join-Path $ProgramDir '.venv\Scripts\python.exe')
    foreach ($cand in $candidates) {
        if (Test-Path -LiteralPath $cand) {
            return $cand
        }
    }
    $cmd = Get-Command python.exe -ErrorAction SilentlyContinue
    if ($cmd -and $cmd.Source) {
        return $cmd.Source
    }
    throw "No usable python.exe found. Install Python 3.12+ for this user, create a per-user .venv with requirements.txt, and pass -PythonExe."
}

$resolvedPy = Resolve-PythonInterpreter -Requested $PythonExe -ProgramDir $programRoot -TargetUserRoot $UserRoot
$userConfigPy = Join-Path $programRoot 'user_config.py'
if (-not (Test-Path -LiteralPath $userConfigPy)) {
    throw "Missing required runtime module: $userConfigPy"
}

$initArgs = @('-B', '-P', $userConfigPy, 'init', '--python-exe', $resolvedPy)
if ($UserRoot -and $UserRoot.Trim()) { $initArgs += @('--user-root', $UserRoot.Trim()) }
if ($StateDir -and $StateDir.Trim()) { $initArgs += @('--state-dir', $StateDir.Trim()) }
if ($ConfigPath -and $ConfigPath.Trim()) { $initArgs += @('--config', $ConfigPath.Trim()) }
if ($OrcaExe -and $OrcaExe.Trim()) { $initArgs += @('--orca-exe', $OrcaExe.Trim()) }
if ($PSBoundParameters.ContainsKey('Port')) { $initArgs += @('--port', "$Port") }
if ($PSBoundParameters.ContainsKey('Project')) { $initArgs += @('--project', $Project) }
if ($RotateToken) { $initArgs += '--rotate-token' }

$initJson = & $resolvedPy @initArgs
$initExit = $LASTEXITCODE
if ($initExit -ne 0) {
    Write-Output $initJson
    exit $initExit
}

$parsed = $initJson | ConvertFrom-Json
$finalExit = 0
if ($Guided) {
    $onboardArgs = @('-B', '-P', $userConfigPy, 'onboard-orca', '--config', $parsed.user_config_path)
    if ($Console) { $onboardArgs += '--console' }
    $onboardJson = & $resolvedPy @onboardArgs
    $onboardExit = $LASTEXITCODE
    if ($onboardJson) {
        try {
            $onboardParsed = $onboardJson | ConvertFrom-Json
            $parsed | Add-Member -NotePropertyName 'orca_guided_onboarding' -NotePropertyValue $onboardParsed -Force
            if ($onboardParsed.orca_exe) {
                $parsed.config.orca_exe = $onboardParsed.orca_exe
                $parsed.config.orca_selection_mode = $onboardParsed.orca_selection_mode
            }
        } catch {}
    }
    if ($onboardExit -ne 0) {
        $finalExit = $onboardExit
    }
}

if ($MigrateFromStateDir -and $MigrateFromStateDir.Trim()) {
    $migArgs = @('-B', '-P', $userConfigPy, 'migrate-state', '--from-state-dir', $MigrateFromStateDir.Trim(), '--config', $parsed.user_config_path)
    if ($MigrateMockDb -and $MigrateMockDb.Trim()) {
        $migArgs += @('--from-mock-db', $MigrateMockDb.Trim())
    }
    $migJson = & $resolvedPy @migArgs
    $migExit = $LASTEXITCODE
    if ($migExit -ne 0) {
        Write-Output $migJson
        exit $migExit
    }
    $migParsed = $migJson | ConvertFrom-Json
    $parsed | Add-Member -NotePropertyName 'migration' -NotePropertyValue $migParsed -Force
}

$parsed | ConvertTo-Json -Depth 10
exit $finalExit
