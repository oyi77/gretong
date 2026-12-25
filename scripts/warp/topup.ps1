# Retries local exit routes Cloudflare rate limited at install time.
$ErrorActionPreference = 'Continue'
. (Join-Path $PSScriptRoot 'warp-common.ps1')
$Dir = $PSScriptRoot
$Bin = Join-Path $Dir 'wireproxy.exe'
$Proxies = Join-Path (Split-Path -Parent $Dir) 'proxies.txt'
$Slots = 4
$Mark = '# gretong installer: exit routes (auto-provisioned)'
$Lock = Join-Path $Dir 'topup.lock'
$Log = Join-Path $Dir 'topup.log'
$script:RateLimited = $false

function Write-TopupLog {
  param([string]$Text)
  $stamp = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
  try { Add-Content -LiteralPath $Log -Value ($stamp + ' ' + $Text) -Encoding UTF8 } catch {}
}

function Test-LiveSlot {
  # A port held by a stale/unrelated listener (e.g. an elevated leftover
  # wireproxy that cannot be stopped) is not a live route; topup must move
  # the slot to a fresh port rather than trusting the open TCP socket.
  param([int]$Slot)
  $conf = Join-Path $Dir ('proxy-' + $Slot + '.conf')
  if (-not (Test-Path -LiteralPath $conf)) { return $false }
  $p = Get-WarpConfPort $conf
  if ($p -le 0 -or -not (Test-WarpPortOpen $p)) { return $false }
  $owner = 0
  try {
    $conn = Get-NetTCPConnection -State Listen -LocalPort $p -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($conn) { $owner = [int]$conn.OwningProcess }
  } catch {}
  if ($owner -le 0) { return $false }
  $pidVal = 0
  $pidFile = Join-Path $Dir ('proxy-' + $Slot + '.pid')
  if (Test-Path -LiteralPath $pidFile) {
    try {
      $text = [string](Get-Content -LiteralPath $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1)
      if ($text -match '^\d+$') { $pidVal = [int]$text }
    } catch {}
  }
  if ($pidVal -le 0 -or $pidVal -ne $owner) { return $false }
  if (-not (Get-Process -Id $owner -ErrorAction SilentlyContinue)) { return $false }
  return $true
}

function Register-Once {
  param([int]$Slot)
  $script:RateLimited = $false
  $kp = New-WarpKeyPair
  $tos = [DateTime]::UtcNow.ToString("yyyy-MM-dd'T'HH:mm:ss.fff'Z'")
  $payload = '{"key":"' + $kp.Public + '","install_id":"","fcm_token":"","tos":"' + $tos + '","model":"PC","serial_number":"","locale":"en_US"}'
  $status = 0
  $raw = ''
  try {
    $response = Invoke-WebRequest -UseBasicParsing -Method Post -Uri 'https://api.cloudflareclient.com/v0a2158/reg' -Headers @{ 'CF-Client-Version' = 'a-6.11-2223' } -UserAgent 'okhttp/3.12.1' -ContentType 'application/json' -Body $payload -TimeoutSec 25 -ErrorAction Stop
    $status = [int]$response.StatusCode
    $raw = [string]$response.Content
  } catch {
    try { if ($_.Exception.Response) { $status = [int]$_.Exception.Response.StatusCode } } catch {}
  }
  if ($status -eq 429) { $script:RateLimited = $true }
  if ($status -lt 200 -or $status -ge 300) { return $false }
  $f = Read-WarpRegFields $raw
  if (-not $f) { return $false }
  if ($f.Key -and $f.Key -ne $kp.Public) { return $false }
  if (-not $f.Peer -or -not $f.V4) { return $false }
  $ips = Resolve-WarpEdgeIps $f.Host
  $fields = @{
    priv = $kp.Private
    peer = $f.Peer
    v4 = $f.V4
    v6 = $f.V6
    deviceId = $f.Id
    token = $f.Token
    accountId = $f.AccountId
    endpointHost = $f.Host
    endpointIps = $ips
    endpointPorts = $f.Ports
  }
  try { Write-WarpDeviceFile -Path (Join-Path $Dir ('device-' + $Slot + '.txt')) -Fields $fields } catch { return $false }
  return $true
}

function Start-TopupSlot {
  param([int]$Slot)
  if (Test-LiveSlot $Slot) { return $true }
  $dev = Join-Path $Dir ('device-' + $Slot + '.txt')
  $priv = Get-WarpField $dev 'priv'
  $peer = Get-WarpField $dev 'peer'
  $v4 = Get-WarpField $dev 'v4'
  if (-not $priv -or -not $peer -or -not $v4) { return $false }
  $port = Get-WarpFreePort
  if ($port -le 0) { return $false }
  $conf = Join-Path $Dir ('proxy-' + $Slot + '.conf')
  if (-not (Write-WarpConfFile -Conf $conf -DevFile $dev -Port $port)) { return $false }
  $log = Join-Path $Dir ('proxy-' + $Slot + '.log')
  $errLog = Join-Path $Dir ('proxy-' + $Slot + '.err.log')
  $proc = $null
  try {
    $proc = Start-Process -FilePath $Bin -ArgumentList @('-c', $conf, '-s') -WindowStyle Hidden -PassThru -RedirectStandardOutput $log -RedirectStandardError $errLog -ErrorAction Stop
  } catch {
    Remove-Item -LiteralPath $conf -Force -ErrorAction SilentlyContinue
    return $false
  }
  try { [IO.File]::WriteAllText((Join-Path $Dir ('proxy-' + $Slot + '.pid')), ([string]$proc.Id + [string][char]10), (New-Object System.Text.UTF8Encoding($false))) } catch {}
  for ($i = 0; $i -lt 40; $i++) {
    if ($proc.HasExited) { break }
    if (Test-WarpPortOpen $port) { return $true }
    Start-Sleep -Milliseconds 200
  }
  try { if (-not $proc.HasExited) { $proc.Kill() } } catch {}
  Remove-Item -LiteralPath $conf -Force -ErrorAction SilentlyContinue
  return $false
}

function Write-TopupProxies {
  if (Test-Path -LiteralPath $Proxies) {
    $len = 0
    try { $len = (Get-Item -LiteralPath $Proxies).Length } catch {}
    if ($len -gt 0) {
      $first = ''
      try { $first = [string](Get-Content -LiteralPath $Proxies -TotalCount 1) } catch {}
      if ($first -ne $Mark) { return $true }
    }
  }
  $out = New-Object System.Collections.Generic.List[string]
  $out.Add($Mark)
  for ($slot = 1; $slot -le $Slots; $slot++) {
    $conf = Join-Path $Dir ('proxy-' + $slot + '.conf')
    if (Test-Path -LiteralPath $conf) {
      $p = Get-WarpConfPort $conf
      if ($p -gt 0 -and (Test-WarpPortOpen $p)) { $out.Add('socks5h://127.0.0.1:' + $p) }
    }
  }
  if ($out.Count -le 1) { return $false }
  $tmp = $Proxies + '.tmp.' + $PID
  try {
    [IO.File]::WriteAllText($tmp, (($out -join ([string][char]10)) + [string][char]10), (New-Object System.Text.UTF8Encoding($false)))
    Move-Item -Force -LiteralPath $tmp -Destination $Proxies
    return $true
  } catch {
    Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
    return $false
  }
}

function Get-MissingCount {
  $m = 0
  for ($slot = 1; $slot -le $Slots; $slot++) {
    if (-not (Test-LiveSlot $slot)) { $m++ }
  }
  return $m
}

function Get-Backoff {
  param([int]$Step)
  $table = @(30, 60, 120, 300, 600, 900)
  if ($Step -lt 0) { $Step = 0 }
  if ($Step -ge $table.Count) { $Step = $table.Count - 1 }
  return $table[$Step]
}

if (-not (Test-Path -LiteralPath $Bin)) { [void](Save-WarpWireproxy -Path $Bin) }
if (-not (Test-Path -LiteralPath $Bin)) { exit 0 }
if (Test-Path -LiteralPath $Lock) {
  $old = ''
  try { $old = [string](Get-Content -LiteralPath (Join-Path $Lock 'pid') -ErrorAction SilentlyContinue | Select-Object -First 1) } catch {}
  if (($old -match '^\d+$') -and (Get-Process -Id ([int]$old) -ErrorAction SilentlyContinue)) { exit 0 }
  Remove-Item -Recurse -Force -LiteralPath $Lock -ErrorAction SilentlyContinue
}
try { New-Item -ItemType Directory -Force -Path $Lock -ErrorAction Stop | Out-Null } catch { exit 0 }
try { Set-Content -LiteralPath (Join-Path $Lock 'pid') -Value ([string]$PID) -Encoding ASCII -ErrorAction SilentlyContinue } catch {}

try {
  Write-TopupLog 'watching for missing exit routes'
  $step = 0
  while ($true) {
    $left = Get-MissingCount
    if ($left -eq 0) { break }
    $brought = $false
    $rate = $false
    for ($slot = 1; $slot -le $Slots; $slot++) {
      if (Test-LiveSlot $slot) { continue }
      if (Start-TopupSlot $slot) {
        $brought = $true
        Write-TopupProxies | Out-Null
        Write-TopupLog ('route ' + $slot + '/' + $Slots + ' up on 127.0.0.1:' + (Get-WarpConfPort (Join-Path $Dir ('proxy-' + $slot + '.conf'))))
      } elseif (-not $rate) {
        if (Register-Once $slot) {
          if (Start-TopupSlot $slot) {
            $brought = $true
            Write-TopupProxies | Out-Null
            Write-TopupLog ('route ' + $slot + '/' + $Slots + ' registered and up on 127.0.0.1:' + (Get-WarpConfPort (Join-Path $Dir ('proxy-' + $slot + '.conf'))))
          }
        } elseif ($script:RateLimited) {
          $rate = $true
        }
      }
    }
    $left = Get-MissingCount
    if ($left -eq 0) { break }
    if ($rate) {
      $wait = 15
    } else {
      if ($brought) { $step = 0 }
      $wait = Get-Backoff $step
      if ($step -lt 5) { $step++ }
    }
    Write-TopupLog ([string]$left + ' route(s) still down; retrying in ' + [string]$wait + 's')
    Start-Sleep -Seconds $wait
  }
  Write-TopupProxies | Out-Null
  Write-TopupLog ('all ' + [string]$Slots + ' exit routes are up')
} finally {
  Remove-Item -Recurse -Force -LiteralPath $Lock -ErrorAction SilentlyContinue
}