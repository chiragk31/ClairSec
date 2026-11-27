<#
  ClairSec launcher (Windows).
  First run: creates a Python 3.11 virtual environment in LocalAppData/ClairSec/venv and installs the pinned backend
  dependencies. Every run: starts the local backend on 127.0.0.1:8000, waits until it is
  healthy, opens the desktop app, and stops the backend when the app is closed.
  Layout (relative to this script):  app\  backend\  demo\  (logs\ is created)
#>
$ErrorActionPreference = 'Stop'
$root    = Split-Path -Parent $MyInvocation.MyCommand.Path
$backend = Join-Path $root 'backend'
# Short fixed path (not inside the unzip folder) avoids Windows 260-character path limits in pip.
$venv    = Join-Path $env:LOCALAPPDATA 'ClairSec\venv'
$logs    = Join-Path $root 'logs'
$appDir  = Join-Path $root 'app'
New-Item -ItemType Directory -Force -Path $logs | Out-Null

function Fail($msg) {
  Write-Host ""
  Write-Host "ClairSec could not start: $msg" -ForegroundColor Red
  Read-Host "Press Enter to close"
  exit 1
}

# --- 1. Find Python 3.11 ---------------------------------------------------------------
function Find-Python {
  $candidates = @(@('py', '-3.11'), @('python3.11'), @('python'))
  foreach ($c in $candidates) {
    try {
      $exe = $c[0]; $cargs = @(); if ($c.Length -gt 1) { $cargs = $c[1..($c.Length-1)] }
      $v = & $exe @cargs --version 2>&1
      if ($v -match 'Python 3\.11\.') { return ,$c }
    } catch { }
  }
  return $null
}

$venvPython = Join-Path $venv 'Scripts\python.exe'
if (-not (Test-Path $venvPython)) {
  $py = Find-Python
  if (-not $py) { Fail "Python 3.11 was not found. Install Python 3.11 from python.org (tick 'Add to PATH'), then run this again. Python 3.12+ is not supported." }
  Write-Host "First run: creating the Python environment (this takes a few minutes)..." -ForegroundColor Cyan
  $exe = $py[0]; $cargs = @(); if ($py.Length -gt 1) { $cargs = $py[1..($py.Length-1)] }
  & $exe @cargs -m venv $venv
  if ($LASTEXITCODE -ne 0) { Fail "Could not create the virtual environment." }
  & $venvPython -m pip install --upgrade pip 2>&1 | Out-Null
  & $venvPython -m pip install -r (Join-Path $backend 'requirements.txt')
  if ($LASTEXITCODE -ne 0) { Fail "Installing the backend dependencies failed. Check your internet connection and retry." }
}

# --- 2. Start the backend --------------------------------------------------------------
# Safe local defaults (only if not already set). No secrets are stored here: API keys are
# entered in the app (Settings -> AI provider) and never written to this script.
if (-not $env:MONGODB_URL)     { $env:MONGODB_URL = 'mongodb://localhost:27017' }   # falls back to in-memory if unreachable
if (-not $env:MONGODB_DB)      { $env:MONGODB_DB = 'clairsec' }
if (-not $env:WORKSPACE_ROOT)  { $env:WORKSPACE_ROOT = (Join-Path $env:USERPROFILE '.clairsec\workspaces') }
if (-not $env:LLM_PROVIDER)    { $env:LLM_PROVIDER = 'mock' }
New-Item -ItemType Directory -Force -Path $env:WORKSPACE_ROOT | Out-Null

$running = $false
try { $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8000/api/health' -TimeoutSec 2; $running = ($r.StatusCode -eq 200) } catch { }
$proc = $null
if (-not $running) {
  Write-Host "Starting the ClairSec backend..." -ForegroundColor Cyan
  $proc = Start-Process -FilePath $venvPython `
    -ArgumentList @('-m','uvicorn','app.main:app','--host','127.0.0.1','--port','8000') `
    -WorkingDirectory $backend -WindowStyle Hidden -PassThru `
    -RedirectStandardOutput (Join-Path $logs 'backend.log') -RedirectStandardError (Join-Path $logs 'backend.err.log')
  $deadline = (Get-Date).AddSeconds(60)
  while ((Get-Date) -lt $deadline) {
    Start-Sleep -Milliseconds 700
    if ($proc.HasExited) { Fail "The backend stopped immediately. See $logs\backend.err.log" }
    try { $r = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8000/api/health' -TimeoutSec 2; if ($r.StatusCode -eq 200) { $running = $true; break } } catch { }
  }
  if (-not $running) { Fail "The backend did not become healthy within 60 seconds. See $logs\backend.err.log" }
}

# --- 3. Open the app, then clean up ----------------------------------------------------
$exeFile = Get-ChildItem -Path $appDir -Filter '*.exe' | Where-Object { $_.Name -notmatch 'crashpad|unins' } | Select-Object -First 1
if (-not $exeFile) { Fail "The desktop app was not found in $appDir" }
Write-Host "Opening ClairSec..." -ForegroundColor Green
$app = Start-Process -FilePath $exeFile.FullName -WorkingDirectory $appDir -PassThru
$app.WaitForExit()
if ($proc -and -not $proc.HasExited) {
  Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
  Get-CimInstance Win32_Process -Filter "ParentProcessId=$($proc.Id)" -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}
