# Install gretong from this checkout, a local file, or a remote one-liner:
#   irm https://raw.githubusercontent.com/oyi77/gretong/main/install.ps1 | iex
$ErrorActionPreference = "Stop"

$RepoUrl = "https://github.com/oyi77/gretong.git"
$ScriptDir = $null
try {
    if ($MyInvocation.MyCommand.Path) {
        $ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
    } elseif ($PSScriptRoot) {
        $ScriptDir = $PSScriptRoot
    }
} catch {
    $ScriptDir = $null
}
$Py = $env:PYTHON
if (-not $Py) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $Py = $cmd.Source } else {
        $cmd = Get-Command py -ErrorAction SilentlyContinue
        if ($cmd) { $Py = $cmd.Source } else { throw "Python 3.10+ was not found in PATH." }
    }
}

$Src = "git+$RepoUrl"
if ($ScriptDir) {
    $LocalProject = Join-Path $ScriptDir "pyproject.toml"
    if (Test-Path -LiteralPath $LocalProject) { $Src = $ScriptDir }
}

Write-Host "Installing gretong from: $Src"
# pip legitimately writes progress/warnings to stderr; under PowerShell 5.1 a
# native stderr line can become a terminating error when ErrorActionPreference
# is Stop, so rely on pip's exit code for this call instead.
$SavedEap = $ErrorActionPreference
$ErrorActionPreference = "Continue"
& $Py -m pip install --user --upgrade $Src
$PipExit = $LASTEXITCODE
$ErrorActionPreference = $SavedEap
if ($PipExit -ne 0) { throw "pip install failed (exit $PipExit)" }
Write-Host ""
& $Py -m gretong --version
if ($LASTEXITCODE -ne 0) { throw "gretong did not start after install (exit $LASTEXITCODE)" }

# Refresh the optional local WARP exit-route scripts (provision/rotate/topup).
# They are plain PowerShell helpers next to wireproxy's proxy-*.conf slots and
# are only used when local WARP exits are wanted.
$GretongHome = $env:GRETONG_HOME
if (-not $GretongHome) { $GretongHome = Join-Path $HOME ".gretong" }
$WarpDir = Join-Path $GretongHome "warp"
$WarpFiles = @("warp-common.ps1", "rotate.ps1", "topup.ps1", "up.ps1")
$WarpSrc = $null
if ($ScriptDir) { $WarpSrc = Join-Path $ScriptDir "scripts\warp" }
try {
    New-Item -ItemType Directory -Force -Path $WarpDir | Out-Null
    try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}
    foreach ($Name in $WarpFiles) {
        $Dest = Join-Path $WarpDir $Name
        $Local = $null
        if ($WarpSrc) { $Local = Join-Path $WarpSrc $Name }
        if ($Local -and (Test-Path -LiteralPath $Local)) {
            Copy-Item -LiteralPath $Local -Destination $Dest -Force
        } else {
            $Url = "https://raw.githubusercontent.com/oyi77/gretong/main/scripts/warp/$Name"
            Invoke-WebRequest -UseBasicParsing -Uri $Url -OutFile $Dest -TimeoutSec 30 -ErrorAction Stop
        }
    }
    Write-Host "WARP exit-route scripts installed in: $WarpDir"
    Write-Host "  (optional) provision local WARP exits with: powershell -NoProfile -ExecutionPolicy Bypass -File `"$WarpDir\up.ps1`""
} catch {
    Write-Warning ("Optional WARP exit-route scripts were not installed: " + $_.Exception.Message)
}
Write-Host "Installed. Start with: gretong start   (or: $Py -m gretong start)"
