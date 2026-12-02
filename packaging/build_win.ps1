# One-click Windows build for InkPaper Studio.
#
# Usage:
#   powershell -ExecutionPolicy Bypass -File packaging\build_win.ps1
#   powershell -ExecutionPolicy Bypass -File packaging\build_win.ps1 -SkipFrontend -SkipTests
param(
    [switch]$SkipFrontend,
    [switch]$SkipTests
)

$ErrorActionPreference = "Stop"

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $RepoRoot

$Python = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$Pytest = Join-Path $RepoRoot ".venv\Scripts\pytest.exe"
$PyInstaller = Join-Path $RepoRoot ".venv\Scripts\pyinstaller.exe"
$IcoPath = Join-Path $RepoRoot "packaging\inkstudio.ico"
$DistPath = Join-Path $RepoRoot "dist"
$BundleDir = Join-Path $DistPath "InkPaperStudio"

function Stop-Build {
    param([string]$Message)
    Write-Host ""
    Write-Host "BUILD FAILED: $Message" -ForegroundColor Red
    exit 1
}

# ---------------------------------------------------------------------------
# 1. Frontend bundle
# ---------------------------------------------------------------------------
if (-not $SkipFrontend) {
    Write-Host "==> Building frontend ..." -ForegroundColor Cyan
    & npm --prefix frontend run build
    if ($LASTEXITCODE -ne 0) {
        Stop-Build "frontend build failed (npm exit code $LASTEXITCODE)."
    }
}
else {
    Write-Host "==> Skipping frontend build (-SkipFrontend)." -ForegroundColor Yellow
}

# ---------------------------------------------------------------------------
# 2. Test suite
# ---------------------------------------------------------------------------
if (-not $SkipTests) {
    if (-not (Test-Path -LiteralPath $Pytest)) {
        Stop-Build "pytest not found at $Pytest; create the .venv first."
    }
    Write-Host "==> Running tests ..." -ForegroundColor Cyan
    & $Pytest tests/ -q
    if ($LASTEXITCODE -ne 0) {
        Stop-Build "test suite failed (pytest exit code $LASTEXITCODE)."
    }
}
else {
    Write-Host "==> Skipping tests (-SkipTests)." -ForegroundColor Yellow
}

# ---------------------------------------------------------------------------
# 3. Tray icon
# ---------------------------------------------------------------------------
if (-not (Test-Path -LiteralPath $Python)) {
    Stop-Build "python not found at $Python; create the .venv first."
}

Write-Host "==> Generating tray icon ..." -ForegroundColor Cyan
$IconScript = @"
from desktop.tray import create_tray_icon_image

image = create_tray_icon_image(256)
image.save(
    r"$IcoPath",
    format="ICO",
    sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
)
"@
$IconScript | & $Python -
if ($LASTEXITCODE -ne 0) {
    Stop-Build "tray icon generation failed (python exit code $LASTEXITCODE)."
}
if (-not (Test-Path -LiteralPath $IcoPath)) {
    Stop-Build "tray icon was not created at $IcoPath."
}

# ---------------------------------------------------------------------------
# 4. PyInstaller bundle
# ---------------------------------------------------------------------------
if (-not (Test-Path -LiteralPath $PyInstaller)) {
    Stop-Build "PyInstaller not found at $PyInstaller; install the build dependencies first."
}

Write-Host "==> Building InkPaperStudio bundle ..." -ForegroundColor Cyan
& $PyInstaller --clean --noconfirm --distpath dist --workpath build packaging\inkstudio.spec
if ($LASTEXITCODE -ne 0) {
    Stop-Build "PyInstaller failed (exit code $LASTEXITCODE)."
}

# ---------------------------------------------------------------------------
# 5. Post-build asset audit
# ---------------------------------------------------------------------------
Write-Host "==> Auditing bundle contents ..." -ForegroundColor Cyan

$RequiredOutputs = @(
    (Join-Path $BundleDir "InkPaperStudio.exe"),
    (Join-Path $BundleDir "_internal\frontend\dist\index.html"),
    (Join-Path $BundleDir "_internal\frontend\dist\fonts\LXGWWenKai-Regular.ttf")
)
foreach ($required in $RequiredOutputs) {
    if (-not (Test-Path -LiteralPath $required)) {
        Stop-Build "missing expected build output: $required"
    }
}

$ForbiddenFiles = @(
    Get-ChildItem -LiteralPath $BundleDir -Recurse -File -Force | Where-Object {
        $name = $_.Name
        ($name -like "*ffmpeg*.exe") -or
        ($name -eq "breeze-server.exe") -or
        ($name -like "*.gguf") -or
        ($name -eq "config.yaml") -or
        ($name -eq "studio.db")
    }
)
if ($ForbiddenFiles.Count -gt 0) {
    Write-Host "Forbidden assets found in the bundle:" -ForegroundColor Red
    foreach ($file in $ForbiddenFiles) {
        Write-Host "  $($file.FullName)" -ForegroundColor Red
    }
    Stop-Build "$($ForbiddenFiles.Count) forbidden file(s) found under $BundleDir."
}

# ---------------------------------------------------------------------------
# 6. Summary
# ---------------------------------------------------------------------------
$ExePath = Join-Path $BundleDir "InkPaperStudio.exe"
$totalBytes = (
    Get-ChildItem -LiteralPath $BundleDir -Recurse -File -Force |
        Measure-Object -Property Length -Sum
).Sum
$totalMb = [math]::Round(($totalBytes / 1MB), 1)

Write-Host ""
Write-Host "==> Build complete." -ForegroundColor Green
Write-Host "    Executable: $ExePath"
Write-Host ("    Bundle size: {0:N1} MB" -f $totalMb)
