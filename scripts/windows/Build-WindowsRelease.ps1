<#
  Builds the Flutter Windows release and assembles a portable ZIP:
    dist\ClairSec-Windows-<version>\{app\, backend\, demo\, Start-ClairSec.*, README-WINDOWS.txt}
    dist\ClairSec-Windows-<version>.zip
  Run from the repository root:  powershell -ExecutionPolicy Bypass -File scripts\windows\Build-WindowsRelease.ps1
#>
param([string]$Version = '1.0.0')
$ErrorActionPreference = 'Stop'
$repo = Resolve-Path (Join-Path $PSScriptRoot '..\..')
Push-Location (Join-Path $repo 'desktop')
try {
  flutter pub get
  flutter build windows --release
  if ($LASTEXITCODE -ne 0) { throw "flutter build windows failed" }
} finally { Pop-Location }

$release = Join-Path $repo 'desktop\build\windows\x64\runner\Release'
if (-not (Test-Path $release)) { throw "Release output not found: $release" }
$name = "ClairSec-Windows-$Version"
$out  = Join-Path $repo "dist\$name"
if (Test-Path $out) { Remove-Item -Recurse -Force $out }
New-Item -ItemType Directory -Force -Path "$out\app", "$out\backend", "$out\demo" | Out-Null

Copy-Item -Recurse -Force "$release\*" "$out\app"
# Backend: source, pinned requirements, and the trusted demo fixtures (no tests, no caches).
robocopy (Join-Path $repo 'backend\app') "$out\backend\app" /E /XD __pycache__ /XF *.pyc /NFL /NDL /NJH /NJS | Out-Null
Copy-Item (Join-Path $repo 'backend\requirements.txt') "$out\backend\"
Copy-Item (Join-Path $repo 'backend\.python-version') "$out\backend\" -ErrorAction SilentlyContinue
robocopy (Join-Path $repo 'backend\tests\fixtures') "$out\backend\tests\fixtures" /E /XD __pycache__ .pytest_cache /XF *.pyc /NFL /NDL /NJH /NJS | Out-Null
robocopy (Join-Path $repo 'demo') "$out\demo" /E /NFL /NDL /NJH /NJS | Out-Null
Copy-Item "$PSScriptRoot\Start-ClairSec.ps1", "$PSScriptRoot\Start-ClairSec.bat", "$PSScriptRoot\README-WINDOWS.txt" $out

$zip = Join-Path $repo "dist\$name.zip"
if (Test-Path $zip) { Remove-Item -Force $zip }
Compress-Archive -Path $out -DestinationPath $zip
Write-Host "Built $zip" -ForegroundColor Green
Get-FileHash $zip -Algorithm SHA256 | ForEach-Object { Write-Host "SHA256 $($_.Hash)" }
