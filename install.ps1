# Install gretong from this checkout (or from GitHub when run standalone).
$ErrorActionPreference = "Stop"

$RepoUrl = "https://github.com/oyi77/gretong.git"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$Py = $env:PYTHON
if (-not $Py) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $Py = $cmd.Source } else {
        $cmd = Get-Command py -ErrorAction SilentlyContinue
        if ($cmd) { $Py = $cmd.Source } else { throw "Python 3.10+ was not found in PATH." }
    }
}

if (Test-Path (Join-Path $ScriptDir "pyproject.toml")) {
    $Src = $ScriptDir
} else {
    $Src = "git+$RepoUrl"
}

Write-Host "Installing gretong from: $Src"
& $Py -m pip install --user --upgrade $Src
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
Write-Host ""
& $Py -m gretong --version
Write-Host "Installed. Start with: gretong start   (or: $Py -m gretong start)"
