[CmdletBinding()]
param(
    [ValidateSet("local-win", "simulator")]
    [string]$Mode = "local-win",
    [string]$HostAddress = "127.0.0.1",
    [int]$Port = 18084,
    [switch]$Check
)

$ErrorActionPreference = "Stop"

if (-not $IsWindows -and $env:OS -ne "Windows_NT") {
    throw "This helper is intended for Windows."
}

$RootDir = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$DataDir = if ($env:CODEX_CLUSTER_DATA_DIR) { $env:CODEX_CLUSTER_DATA_DIR } else { Join-Path $env:LOCALAPPDATA "k8scodex\data" }
$WorkspaceDir = if ($env:CODEX_WORKSPACE_ROOT) { $env:CODEX_WORKSPACE_ROOT } else { Join-Path $HOME "CodexWorkspaces\k8scodex" }
$PythonBin = if ($env:PYTHON_BIN) { $env:PYTHON_BIN } else { "python" }

New-Item -ItemType Directory -Force -Path $DataDir | Out-Null
New-Item -ItemType Directory -Force -Path $WorkspaceDir | Out-Null

if (-not (Get-Command $PythonBin -ErrorAction SilentlyContinue)) {
    throw "Python 3 is required. Install it from python.org or winget."
}
if ($Mode -eq "local-win" -and -not (Get-Command "codex" -ErrorAction SilentlyContinue)) {
    throw "Codex CLI is required. Install @openai/codex and run codex login."
}

Write-Host "k8s-codex Windows native profile"
Write-Host "  root:       $RootDir"
Write-Host "  mode:       $Mode"
Write-Host "  bind:       http://${HostAddress}:$Port"
Write-Host "  data:       $DataDir"
Write-Host "  workspace:  $WorkspaceDir"
Write-Host "  isolation:  disabled (current Windows user permissions)"
Write-Host "  recovery:   Beast mode"

if ($Check) {
    & $PythonBin -m py_compile (Join-Path $RootDir "app\server.py") (Join-Path $RootDir "app\runner.py") (Join-Path $RootDir "app\session_policy.py")
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    if (Get-Command "codex" -ErrorAction SilentlyContinue) { & codex --version }
    Write-Host "check ok"
    exit 0
}

$env:CODEX_CLUSTER_MODE = $Mode
$env:CODEX_CLUSTER_HOST = $HostAddress
$env:CODEX_CLUSTER_PORT = [string]$Port
$env:CODEX_CLUSTER_DATA_DIR = $DataDir
$env:CODEX_WORKSPACE_ROOT = $WorkspaceDir
$env:CODEX_DOCKER_MODE_ENABLED = "false"
$env:CODEX_DEFAULT_COMMAND = if ($env:CODEX_DEFAULT_COMMAND) { $env:CODEX_DEFAULT_COMMAND } else { "codex exec --sandbox danger-full-access --skip-git-repo-check" }
$env:CODEX_AUTO_RESTART_ENABLED = "true"
$env:CODEX_THROUGHPUT_SCHEDULER = "true"
$env:CODEX_THROUGHPUT_BEAST_MODE = "true"
$env:CODEX_LOCAL_KEEP_ONE_RUNNING = "true"
$env:CODEX_SESSION_STALL_TIMEOUT_SECONDS = if ($env:CODEX_SESSION_STALL_TIMEOUT_SECONDS) { $env:CODEX_SESSION_STALL_TIMEOUT_SECONDS } else { "300" }
$env:CODEX_SESSION_HEALTH_INTERVAL_SECONDS = if ($env:CODEX_SESSION_HEALTH_INTERVAL_SECONDS) { $env:CODEX_SESSION_HEALTH_INTERVAL_SECONDS } else { "5" }

Set-Location $RootDir
& $PythonBin run.py
exit $LASTEXITCODE
