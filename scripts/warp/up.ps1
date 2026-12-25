# Starts the local exit routes gretong's installer provisioned.
$ErrorActionPreference = 'SilentlyContinue'
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $dir 'warp-common.ps1')
$bin = Join-Path $dir 'wireproxy.exe'
if (-not (Test-Path -LiteralPath $bin)) {
  if (-not (Save-WarpWireproxy -Path $bin)) { exit 0 }
}
$topup = Join-Path $dir 'topup.ps1'
if (Test-Path -LiteralPath $topup) {
  $ps = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
  if (-not (Test-Path -LiteralPath $ps)) { $ps = 'powershell.exe' }
  try {
    Start-Process -FilePath $ps -ArgumentList @('-NoProfile','-ExecutionPolicy','Bypass','-File',$topup) -WindowStyle Hidden -RedirectStandardOutput (Join-Path $dir 'topup.out.log') -RedirectStandardError (Join-Path $dir 'topup.err.log') | Out-Null
  } catch {}
}
# topup.ps1 is the single provisioner; racing it for the same port leaves
# orphaned/stale listeners behind, so this script only waits for the routes.
$deadline = (Get-Date).AddSeconds(15)
while ((Get-Date) -lt $deadline) {
  $missing = $false
  foreach ($conf in Get-ChildItem -Path $dir -Filter 'proxy-*.conf' -ErrorAction SilentlyContinue) {
    $port = Get-WarpConfPort $conf.FullName
    if ($port -le 0 -or -not (Test-WarpPortOpen $port)) { $missing = $true }
  }
  if (-not $missing) { break }
  Start-Sleep -Milliseconds 400
}
exit 0
