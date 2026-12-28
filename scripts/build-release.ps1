# Build release artifacts into dist/: wheel, sdist and standalone Windows exe.
# Requires Python 3.10+ (defaults to ``py -3.12``) and internet access for pip.
param(
    [string]$Python = "py",
    [string[]]$PythonArgs = @("-3.12")
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
$Venv = Join-Path $Root "build\release-venv"
$VenvPy = Join-Path $Venv "Scripts\python.exe"
$Dist = Join-Path $Root "dist"
$PyWork = Join-Path $Root "build\pyinstaller"

New-Item -ItemType Directory -Force -Path (Join-Path $Root "build"), $Dist | Out-Null
if (-not (Test-Path -LiteralPath $VenvPy)) {
    & $Python @PythonArgs -m venv $Venv
    if ($LASTEXITCODE -ne 0) { throw "failed to create build venv" }
}
& $VenvPy -m pip install --upgrade pip build pyinstaller
if ($LASTEXITCODE -ne 0) { throw "failed to install build tools" }
& $VenvPy -m pip install -e $Root
if ($LASTEXITCODE -ne 0) { throw "failed to install project dependencies" }

& $VenvPy -m build --outdir $Dist $Root
if ($LASTEXITCODE -ne 0) { throw "python -m build failed" }

& $VenvPy -m PyInstaller `
    --noconfirm --clean --onefile `
    --name gretong-windows-x64 `
    --distpath $Dist `
    --workpath $PyWork `
    --specpath $PyWork `
    --paths (Join-Path $Root "src") `
    --collect-all aiohttp_socks `
    --collect-all python_socks `
    (Join-Path $Root "scripts\gretong_entry.py")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

Write-Host ""
Write-Host "Release artifacts in $Dist :"
Get-ChildItem -LiteralPath $Dist -File | Select-Object Name, Length | Format-Table -AutoSize
