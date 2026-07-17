#Requires -Version 5.1
# Grok Build Auth one-click start (UTF-8 safe)
param(
    [string]$HostAddress = "127.0.0.1",
    [int]$Port = 8787,
    [switch]$NoBrowser,
    [switch]$SkipInstall
)

$ErrorActionPreference = "Stop"
try {
    chcp 65001 | Out-Null
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
    $OutputEncoding = [System.Text.Encoding]::UTF8
} catch {}

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

function Write-Info($m) { Write-Host $m -ForegroundColor Cyan }
function Write-Ok($m)   { Write-Host $m -ForegroundColor Green }
function Write-Warn($m) { Write-Host $m -ForegroundColor Yellow }
function Write-Err($m)  { Write-Host $m -ForegroundColor Red }

Write-Host ""
Write-Host " ========================================" -ForegroundColor DarkCyan
Write-Host "  Grok Build Auth  One-Click Start" -ForegroundColor White
Write-Host " ========================================" -ForegroundColor DarkCyan
Write-Host ""

$pyLauncher = $null
if (Get-Command py -ErrorAction SilentlyContinue) {
    try {
        & py -3.12 -c "import sys" 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) { $pyLauncher = @("py", "-3.12") }
    } catch {}
}
if (-not $pyLauncher) {
    if (Get-Command python -ErrorAction SilentlyContinue) {
        $pyLauncher = @("python")
    }
}
if (-not $pyLauncher) {
    Write-Err "[ERROR] Python not found. Install Python 3.12+"
    exit 1
}

$venvPy  = Join-Path $Root ".venv\Scripts\python.exe"
$venvPip = Join-Path $Root ".venv\Scripts\pip.exe"

Write-Info "[1/4] Checking venv ..."
if (-not (Test-Path $venvPy)) {
    Write-Host "      Creating .venv ..."
    if ($pyLauncher.Count -gt 1) {
        & $pyLauncher[0] $pyLauncher[1] -m venv .venv
    } else {
        & $pyLauncher[0] -m venv .venv
    }
    if (-not (Test-Path $venvPy)) {
        Write-Err "[ERROR] Failed to create venv"
        exit 1
    }
    Write-Ok "      OK"
} else {
    Write-Ok "      OK"
}

Write-Info "[2/4] Checking dependencies ..."
if (-not $SkipInstall) {
    & $venvPy -c "import flask, curl_cffi, dotenv, requests" 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) {
        Write-Host "      pip install -r requirements.txt ..."
        & $venvPip install -r requirements.txt
        if ($LASTEXITCODE -ne 0) {
            Write-Err "[ERROR] pip install failed"
            exit 1
        }
    }
    Write-Ok "      OK"
}

Write-Info "[3/4] Checking .env ..."
$envFile = Join-Path $Root ".env"
if (-not (Test-Path $envFile)) {
    $example = Join-Path $Root ".env.example"
    if (Test-Path $example) {
        Copy-Item $example $envFile
    } else {
        New-Item -ItemType File -Path $envFile | Out-Null
    }
    Write-Warn "      Created .env - fill API keys in Web UI"
} else {
    Write-Ok "      OK"
}

$env:WEB_GUI_HOST = $HostAddress
$env:WEB_GUI_PORT = "$Port"
$url = "http://${HostAddress}:${Port}"

$inUse = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if ($inUse) {
    Write-Warn "[INFO] Port $Port already in use. Opening browser..."
    if (-not $NoBrowser) { Start-Process $url }
    Write-Host "Run .\stop.ps1 then start again if needed."
    exit 0
}

Write-Info "[4/4] Starting Web GUI ..."
Write-Host ""
Write-Host " --------------------------------------" -ForegroundColor DarkGray
Write-Host "  Open: $url" -ForegroundColor Green
Write-Host "  Close window or Ctrl+C to stop" -ForegroundColor DarkGray
Write-Host " --------------------------------------" -ForegroundColor DarkGray
Write-Host ""

if (-not $NoBrowser) {
    Start-Job -ScriptBlock {
        param($u)
        Start-Sleep -Seconds 2
        Start-Process $u
    } -ArgumentList $url | Out-Null
}

try {
    & $venvPy (Join-Path $Root "web_gui.py")
} finally {
    Write-Host ""
    Write-Host "Server stopped."
}
