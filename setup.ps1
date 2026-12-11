<#
.SYNOPSIS
  One-command SideChat Studio setup & launcher for Windows laptops.
.EXAMPLE
  irm https://raw.githubusercontent.com/srinath200888-create/sidechat-widget/main/setup.ps1 | iex
#>
param(
    [string]$Dir = "sidechat-widget",
    [int]$Port = 8000,
    [switch]$NoLaunch
)

$ErrorActionPreference = "Stop"
$RepoUrl = "https://github.com/srinath200888-create/sidechat-widget.git"
$ZipUrl  = "https://github.com/srinath200888-create/sidechat-widget/archive/refs/heads/main.zip"

function Find-Python311 {
    $candidates = @(
        @("py", "-3.12"),
        @("py", "-3.11"),
        @("py", "-3"),
        @("python", $null),
        @("python3", $null)
    )
    foreach ($c in $candidates) {
        $cmd = $c[0]; $arg = $c[1]
        if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) { continue }
        try {
            $verArgs = if ($arg) { @($arg, "-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')") } else { @("-c", "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')") }
            $ver = (& $cmd @verArgs 2>$null | Select-Object -First 1).Trim()
            if ($ver -match "^(\d+)\.(\d+)$") {
                $maj = [int]$Matches[1]; $min = [int]$Matches[2]
                if ($maj -gt 3 -or ($maj -eq 3 -and $min -ge 11)) {
                    return $c
                }
            }
        } catch {}
    }
    throw "Python 3.11+ was not found. Install it first with: winget install Python.Python.3.12"
}

Write-Host "==> Checking Python 3.11+..." -ForegroundColor Cyan
$pyCmd = Find-Python311
$pyExe = $pyCmd[0]; $pyFlag = $pyCmd[1]

# 1. Obtain or update repository unless already inside sidechat-widget
if ((Test-Path "pyproject.toml") -and (Test-Path "src\sidechat\app.py")) {
    $targetDir = (Get-Location).Path
    Write-Host "==> Using existing repository at $targetDir" -ForegroundColor Cyan
} else {
    $targetDir = Join-Path (Get-Location).Path $Dir
    if (Test-Path (Join-Path $targetDir ".git")) {
        Write-Host "==> Updating existing repository at $targetDir..." -ForegroundColor Cyan
        git -C $targetDir pull --ff-only
    } elseif (Get-Command git -ErrorAction SilentlyContinue) {
        if (-not (Test-Path $targetDir)) {
            Write-Host "==> Cloning SideChat Studio into $targetDir..." -ForegroundColor Cyan
            git clone $RepoUrl $targetDir
        }
    } elseif (-not (Test-Path (Join-Path $targetDir "pyproject.toml"))) {
        Write-Host "==> Git not found; downloading release archive..." -ForegroundColor Yellow
        $tmpZip = Join-Path $env:TEMP "sidechat-widget-main.zip"
        $tmpExt = Join-Path $env:TEMP "sidechat-widget-extract"
        Invoke-WebRequest -Uri $ZipUrl -OutFile $tmpZip
        if (Test-Path $tmpExt) { Remove-Item -Recurse -Force $tmpExt }
        Expand-Archive -Path $tmpZip -DestinationPath $tmpExt -Force
        Move-Item -Path (Join-Path $tmpExt "sidechat-widget-main") -Destination $targetDir -Force
        Remove-Item -Force $tmpZip -ErrorAction SilentlyContinue
        Remove-Item -Recurse -Force $tmpExt -ErrorAction SilentlyContinue
    }
    Set-Location -LiteralPath $targetDir
}

# 2. Create virtual environment and install package
$venvDir = Join-Path (Get-Location).Path ".venv"
$venvPy  = Join-Path $venvDir "Scripts\python.exe"
if (-not (Test-Path $venvPy)) {
    Write-Host "==> Creating virtual environment (.venv)..." -ForegroundColor Cyan
    if ($pyFlag) { & $pyExe $pyFlag -m venv $venvDir } else { & $pyExe -m venv $venvDir }
}

Write-Host "==> Installing SideChat Studio dependencies..." -ForegroundColor Cyan
& $venvPy -m pip install --upgrade pip --quiet
& $venvPy -m pip install -e . --quiet

if ((Test-Path ".env.example") -and (-not (Test-Path ".env"))) {
    Copy-Item ".env.example" ".env"
    Write-Host "==> Created default .env from .env.example" -ForegroundColor Green
}

Write-Host "`nSetup complete!" -ForegroundColor Green
Write-Host "Next time, start SideChat anytime with:`n  cd `"$((Get-Location).Path)`"`n  .\.venv\Scripts\python.exe run.py`n"

if (-not $NoLaunch) {
    Write-Host "==> Starting SideChat Studio on http://127.0.0.1:$Port ..." -ForegroundColor Cyan
    & $venvPy run.py --port $Port
}
