# Rotates one local exit route to a fresh egress network when a provider cap is reached.
param([string]$PortArg = '', [string]$BurnedArg = '')
$ErrorActionPreference = 'Continue'
. (Join-Path $PSScriptRoot 'warp-common.ps1')

$Dir = $PSScriptRoot
$Bin = Join-Path $Dir 'wireproxy.exe'
$Log = Join-Path $Dir 'rotate.log'
$Burn = Join-Path $Dir 'warp-burned.json'
$Blocked = Join-Path $Dir 'warp-reg-blocked-until'
$Lock = Join-Path $Dir 'warp-register.lock'
$RotateLock = Join-Path $Dir 'warp-rotate.lock'
$WarpHopsMax = 3
$BurnTtl = 1800000
$BurnKeep = 500
$script:LockHeld = $false
$script:RotateLockHeld = $false
$Port = 0
$Slot = ''
$DevFile = ''

function Write-RotateLog {
  param([string]$Text)
  $stamp = [DateTime]::UtcNow.ToString('yyyy-MM-ddTHH:mm:ssZ')
  try { Add-Content -LiteralPath $Log -Value ($stamp + ' ' + $Text) -Encoding UTF8 } catch {}
}

function Get-NowMs {
  return [long]([DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds())
}

function Get-RotateRand {
  param([int]$Max)
  if ($Max -le 0) { $Max = 1 }
  return (Get-Random -Minimum 0 -Maximum $Max)
}

function Get-RegBlockedUntil {
  $val = 0L
  if (Test-Path -LiteralPath $Blocked) {
    $text = ''
    try { $text = [string](Get-Content -LiteralPath $Blocked -ErrorAction SilentlyContinue | Select-Object -First 1) } catch {}
    if ($text -match '^\d+$') { $val = [long]$text }
  }
  return $val
}

function Test-DeviceValid {
  if (-not (Test-Path -LiteralPath $DevFile)) { return $false }
  $priv = Get-WarpField $DevFile 'priv'
  $peer = Get-WarpField $DevFile 'peer'
  $v4 = Get-WarpField $DevFile 'v4'
  return ($priv -and $peer -and $v4)
}

function Get-NetKey {
  param([string]$Ip)
  if (-not $Ip) { return '' }
  if ($Ip -notmatch ':') { return $Ip }
  $head = @()
  $tail = @()
  if ($Ip -match '::') {
    $halves = $Ip -split '::'
    if ($halves.Count -gt 0 -and $halves[0]) { $head = @($halves[0].Split(':')) }
    if ($halves.Count -gt 1 -and $halves[1]) { $tail = @($halves[1].Split(':')) }
    $z = 8 - $head.Count - $tail.Count
    if ($z -lt 0) { $z = 0 }
    $zeros = @()
    for ($i = 0; $i -lt $z; $i++) { $zeros += '0' }
    $full = @($head) + @($zeros) + @($tail)
  } else {
    $full = @($Ip.Split(':'))
  }
  $out = @()
  $limit = [Math]::Min(4, $full.Count)
  for ($i = 0; $i -lt $limit; $i++) {
    $x = [string]($full[$i]).ToLowerInvariant() -replace '^0+', ''
    if (-not $x) { $x = '0' }
    $out += $x
  }
  return ($out -join ':')
}

function Read-Burned {
  $map = @{}
  if (-not (Test-Path -LiteralPath $Burn)) { return $map }
  try {
    $obj = (Get-Content -LiteralPath $Burn -Raw) | ConvertFrom-Json
    if ($obj.keys) {
      foreach ($p in $obj.keys.PSObject.Properties) {
        $val = 0L
        try { $val = [long]$p.Value } catch { $val = 0L }
        if ($val -gt 0) { $map[$p.Name] = $val }
      }
    }
  } catch {}
  return $map
}

function Test-Burned {
  param([string]$Key)
  if (-not $Key) { return $false }
  if (-not (Test-Path -LiteralPath $Burn)) { return $false }
  $map = Read-Burned
  if (-not $map.ContainsKey($Key)) { return $false }
  return (((Get-NowMs) - $map[$Key]) -lt $BurnTtl)
}

function Add-Burned {
  param([string]$Key)
  if (-not $Key) { return }
  $now = Get-NowMs
  $map = Read-Burned
  $kept = @{}
  foreach ($k in $map.Keys) {
    if (($now - $map[$k]) -lt $BurnTtl) { $kept[$k] = $map[$k] }
  }
  if (-not $kept.ContainsKey($Key)) { $kept[$Key] = $now }
  $entries = @($kept.GetEnumerator() | Sort-Object Value -Descending | Select-Object -First $BurnKeep)
  $pairs = @()
  foreach ($e in $entries) { $pairs += ('"' + [string]$e.Key + '":' + [string]$e.Value) }
  $text = '{"version":2,"keys":{' + ($pairs -join ',') + '}}'
  $tmp = $Burn + '.tmp.' + $PID
  try {
    [IO.File]::WriteAllText($tmp, $text, (New-Object System.Text.UTF8Encoding($false)))
    Move-Item -Force -LiteralPath $tmp -Destination $Burn
  } catch {
    Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
  }
}

function Find-Slot {
  foreach ($conf in Get-ChildItem -Path $Dir -Filter 'proxy-*.conf' -ErrorAction SilentlyContinue) {
    $p = Get-WarpConfPort $conf.FullName
    if ($p -eq $Port) { return ($conf.Name -replace '^proxy-', '' -replace '\.conf$', '') }
  }
  return ''
}

function Stop-Tunnel {
  # Returns $true only when the slot port is actually free afterwards.  A
  # listener left behind by an elevated/older process cannot be killed from
  # this session; Start-Tunnel then moves the slot to a new local port.
  $pidFile = Join-Path $Dir ('proxy-' + $Slot + '.pid')
  $pidVal = 0
  if (Test-Path -LiteralPath $pidFile) {
    $text = ''
    try { $text = [string](Get-Content -LiteralPath $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1) } catch {}
    if ($text -match '^\d+$') { $pidVal = [int]$text }
  }
  if ($pidVal -gt 0) {
    $proc = Get-Process -Id $pidVal -ErrorAction SilentlyContinue
    if ($proc) {
      $canKill = $true
      try {
        $cim = Get-CimInstance Win32_Process -Filter ('ProcessId = ' + $pidVal) -ErrorAction SilentlyContinue
        if ($cim -and $cim.CommandLine -and ($cim.CommandLine -notlike ('*proxy-' + $Slot + '.conf*'))) { $canKill = $false }
      } catch {}
      if ($canKill) { try { Stop-Process -Id $pidVal -Force -ErrorAction Stop } catch {} }
    }
  }
  try {
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.Name -like 'wireproxy*' -and $_.CommandLine -like ('*proxy-' + $Slot + '.conf*') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  } catch {}
  Remove-Item -LiteralPath $pidFile -Force -ErrorAction SilentlyContinue
  for ($i = 0; $i -lt 8; $i++) {
    if (-not (Test-WarpPortOpen $Port)) { return $true }
    Start-Sleep -Milliseconds 200
  }
  try {
    Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { $_.Name -like 'wireproxy*' -and $_.CommandLine -like ('*proxy-' + $Slot + '.conf*') } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  } catch {}
  for ($i = 0; $i -lt 8; $i++) {
    if (-not (Test-WarpPortOpen $Port)) { return $true }
    Start-Sleep -Milliseconds 200
  }
  return $false
}

function Start-Tunnel {
  if (-not (Test-Path -LiteralPath $Bin)) { Write-RotateLog ('tunnel client missing: ' + $Bin); return $false }
  $conf = Join-Path $Dir ('proxy-' + $Slot + '.conf')
  $pidf = Join-Path $Dir ('proxy-' + $Slot + '.pid')
  if (Test-WarpPortOpen $Port) {
    if (-not (Stop-Tunnel)) {
      $moved = Get-WarpFreePort
      if ($moved -le 0) { Write-RotateLog ('slot ' + $Slot + ' port ' + [string]$Port + ' is still held and no free port was found'); return $false }
      Write-RotateLog ('moving slot ' + $Slot + ' from 127.0.0.1:' + [string]$Port + ' to 127.0.0.1:' + [string]$moved + ' (old listener could not be stopped)')
      $script:Port = $moved
    }
  }
  if (-not (Write-WarpConfFile -Conf $conf -DevFile $DevFile -Port $Port)) { Write-RotateLog 'saved device is incomplete'; return $false }
  $log = Join-Path $Dir 'tunnel.log'
  $errLog = Join-Path $Dir 'tunnel.err.log'
  $proc = $null
  try {
    $proc = Start-Process -FilePath $Bin -ArgumentList @('-c', $conf, '-s') -WindowStyle Hidden -PassThru -RedirectStandardOutput $log -RedirectStandardError $errLog -ErrorAction Stop
  } catch {
    Write-RotateLog 'could not start the tunnel client'
    return $false
  }
  try { [IO.File]::WriteAllText($pidf, ([string]$proc.Id + [string][char]10), (New-Object System.Text.UTF8Encoding($false))) } catch {}
  $owned = $false
  for ($i = 0; $i -lt 40; $i++) {
    if ($proc.HasExited) { break }
    try {
      $listener = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue | Where-Object { [int]$_.OwningProcess -eq $proc.Id } | Select-Object -First 1
      if ($listener) { $owned = $true; break }
    } catch {}
    Start-Sleep -Milliseconds 250
  }
  if ($owned) { Write-RotateLog ('tunnel up on 127.0.0.1:' + [string]$Port); return $true }
  try { if (-not $proc.HasExited) { Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue } } catch {}
  Remove-Item -LiteralPath $pidf -Force -ErrorAction SilentlyContinue
  Write-RotateLog ('the tunnel did not come up on 127.0.0.1:' + [string]$Port + ' (see tunnel.err.log)')
  return $false
}

function Invoke-RegisterNetwork {
  $kp = New-WarpKeyPair
  $tos = [DateTime]::UtcNow.ToString("yyyy-MM-dd'T'HH:mm:ss.fff'Z'")
  $payload = '{"key":"' + $kp.Public + '","install_id":"","fcm_token":"","tos":"' + $tos + '","model":"PC","serial_number":"","locale":"en_US"}'
  $ok = $false
  $status = 0
  $lastFields = $null
  for ($attempt = 0; $attempt -lt 3 -and -not $ok; $attempt++) {
    $status = 0
    $raw = ''
    try {
      $response = Invoke-WebRequest -UseBasicParsing -Method Post -Uri 'https://api.cloudflareclient.com/v0a2158/reg' -Headers @{ 'CF-Client-Version' = 'a-6.11-2223' } -UserAgent 'okhttp/3.12.1' -ContentType 'application/json' -Body $payload -TimeoutSec 20 -ErrorAction Stop
      $status = [int]$response.StatusCode
      $raw = [string]$response.Content
    } catch {
      try { if ($_.Exception.Response) { $status = [int]$_.Exception.Response.StatusCode } } catch {}
    }
    if ($status -eq 429) {
      try { [IO.File]::WriteAllText($Blocked, [string]((Get-NowMs) + 60000), (New-Object System.Text.UTF8Encoding($false))) } catch {}
    }
    if ($status -ge 200 -and $status -lt 300) {
      $f = Read-WarpRegFields $raw
      if ($f) {
        if (-not $f.Key -or $f.Key -eq $kp.Public) {
          $ok = $true
          $lastFields = $f
          break
        } else {
          Write-RotateLog 'registration stored a different key'
        }
      }
    }
    if ($status -ne 0 -and $status -lt 500 -and $status -ne 429) { break }
    if ($status -eq 429) {
      $wait = 2500 * ($attempt + 1)
    } else {
      $wait = 1200 * ($attempt + 1)
    }
    if ($attempt -ge 2) { break }
    $wait += (Get-RotateRand 600)
    Start-Sleep -Milliseconds $wait
  }
  if (-not $ok -or -not $lastFields) {
    Write-RotateLog ('registration failed: HTTP ' + [string]$status)
    return $false
  }
  $hostName = $lastFields.Host
  $ports = $lastFields.Ports
  if (-not $ports) { $ports = '2408' }
  $ips = Resolve-WarpEdgeIps $hostName
  $fields = @{
    priv = $kp.Private
    peer = $lastFields.Peer
    v4 = $lastFields.V4
    v6 = $lastFields.V6
    deviceId = $lastFields.Id
    token = $lastFields.Token
    accountId = $lastFields.AccountId
    endpointHost = $hostName
    endpointIps = $ips
    endpointPorts = $ports
  }
  if (-not (Test-Path -LiteralPath (Split-Path -Parent $DevFile))) { return $false }
  try { Write-WarpDeviceFile -Path $DevFile -Fields $fields } catch { Write-RotateLog 'could not save the device'; return $false }
  Write-RotateLog ('registered ' + $lastFields.V4 + ' via ' + $hostName)
  return $true
}

function Invoke-RefreshKey {
  $id = Get-WarpField $DevFile 'deviceId'
  $token = Get-WarpField $DevFile 'token'
  if (-not $id -or -not $token) { return $false }
  $kp = New-WarpKeyPair
  $status = 0
  $raw = ''
  try {
    $response = Invoke-WebRequest -UseBasicParsing -Method Patch -Uri ('https://api.cloudflareclient.com/v0a2158/reg/' + $id) -Headers @{ 'CF-Client-Version' = 'a-6.11-2223'; 'Authorization' = ('Bearer ' + $token) } -UserAgent 'okhttp/3.12.1' -ContentType 'application/json' -Body ('{"key":"' + $kp.Public + '"}') -TimeoutSec 20 -ErrorAction Stop
    $status = [int]$response.StatusCode
    $raw = [string]$response.Content
  } catch {
    try { if ($_.Exception.Response) { $status = [int]$_.Exception.Response.StatusCode } } catch {}
  }
  if ($status -lt 200 -or $status -ge 300) {
    Write-RotateLog ('key rotation refused: HTTP ' + [string]$status)
    return $false
  }
  $f = Read-WarpRegFields $raw
  if (-not $f) { Write-RotateLog 'key rotation failed: incomplete response'; return $false }
  if ($f.Key -and $f.Key -ne $kp.Public) { Write-RotateLog 'key rotation stored a different key'; return $false }
  $newId = $f.Id
  if (-not $newId) { $newId = $id }
  $newToken = $f.Token
  if (-not $newToken) { $newToken = $token }
  $oldAcct = Get-WarpField $DevFile 'accountId'
  $newAcct = $f.AccountId
  if (-not $newAcct) { $newAcct = $oldAcct }
  $hostName = $f.Host
  $ports = $f.Ports
  if (-not $ports) { $ports = '2408' }
  $ips = Resolve-WarpEdgeIps $hostName
  $fields = @{
    priv = $kp.Private
    peer = $f.Peer
    v4 = $f.V4
    v6 = $f.V6
    deviceId = $newId
    token = $newToken
    accountId = $newAcct
    endpointHost = $hostName
    endpointIps = $ips
    endpointPorts = $ports
  }
  try { Write-WarpDeviceFile -Path $DevFile -Fields $fields } catch { Write-RotateLog 'could not save the device'; return $false }
  Write-RotateLog ('keys rotated ' + $f.V4 + ' via ' + $hostName)
  return $true
}

function Release-Lock {
  if ($script:LockHeld) {
    Remove-Item -LiteralPath $Lock -Force -ErrorAction SilentlyContinue
    $script:LockHeld = $false
  }
}

function Wait-RegisterTurn {
  $deadline = (Get-NowMs) + 45000
  while ($true) {
    if ((Get-NowMs) -ge $deadline) { return }
    try {
      $fs = [IO.File]::Open($Lock, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
      $bytes = [Text.Encoding]::ASCII.GetBytes(([string]$PID + [string][char]10))
      $fs.Write($bytes, 0, $bytes.Length)
      $fs.Close()
      $script:LockHeld = $true
      return
    } catch {}
    $holder = ''
    if (Test-Path -LiteralPath $Lock) {
      try { $holder = [string](Get-Content -LiteralPath $Lock -ErrorAction SilentlyContinue | Select-Object -First 1) } catch {}
    }
    if ($holder -notmatch '^\d+$') {
      Remove-Item -LiteralPath $Lock -Force -ErrorAction SilentlyContinue
      Start-Sleep -Milliseconds 100
      continue
    }
    if ([int]$holder -ne $PID) {
      if (-not (Get-Process -Id ([int]$holder) -ErrorAction SilentlyContinue)) {
        Remove-Item -LiteralPath $Lock -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 100
        continue
      }
    }
    Start-Sleep -Milliseconds (1000 + (Get-RotateRand 500))
  }
}

function Register-With-Lock {
  if (Test-DeviceValid) { return $true }
  Wait-RegisterTurn
  if (Test-DeviceValid) { Release-Lock; return $true }
  $ok = Invoke-RegisterNetwork
  Release-Lock
  return $ok
}

function Replace-Device {
  $backup = $null
  if (Test-Path -LiteralPath $DevFile) {
    try { $backup = [IO.File]::ReadAllText($DevFile) } catch {}
  }
  Remove-Item -LiteralPath $DevFile -Force -ErrorAction SilentlyContinue
  if (Register-With-Lock) { return $true }
  if ($backup) {
    try { [IO.File]::WriteAllText($DevFile, $backup, (New-Object System.Text.UTF8Encoding($false))) } catch {}
  }
  return $false
}

function Invoke-EgressOnce {
  $cmd = Get-Command curl.exe -ErrorAction SilentlyContinue
  if (-not $cmd) { return '' }
  foreach ($url in @('https://icanhazip.com', 'https://ifconfig.me/ip', 'https://checkip.amazonaws.com')) {
    $out = ''
    try { $out = [string](& curl.exe -s --max-time 5 --socks5-hostname ('127.0.0.1:' + [string]$Port) $url 2>$null) } catch {}
    $ip = ($out -replace '\s', '').ToLowerInvariant()
    if ($ip -and ($ip -match '^[0-9a-f:.]+$')) { return $ip }
  }
  return ''
}

function Invoke-Egress {
  $until = (Get-NowMs) + 12000
  while ($true) {
    $ip = Invoke-EgressOnce
    if ($ip) { return $ip }
    if ((Get-NowMs) -ge $until) { return '' }
    Start-Sleep -Milliseconds 1200
  }
}

function Acquire-RotateLock {
  # One rotation at a time across every gretong process sharing this home.
  $deadline = (Get-NowMs) + 25000
  while ($true) {
    try {
      $fs = [IO.File]::Open($RotateLock, [IO.FileMode]::CreateNew, [IO.FileAccess]::Write, [IO.FileShare]::None)
      $bytes = [Text.Encoding]::ASCII.GetBytes(([string]$PID + [string][char]10))
      $fs.Write($bytes, 0, $bytes.Length)
      $fs.Close()
      $script:RotateLockHeld = $true
      return $true
    } catch {}
    $holder = ''
    $fresh = $true
    if (Test-Path -LiteralPath $RotateLock) {
      try { $holder = [string](Get-Content -LiteralPath $RotateLock -ErrorAction SilentlyContinue | Select-Object -First 1) } catch {}
      try { $fresh = ((Get-Item -LiteralPath $RotateLock).LastWriteTimeUtc -gt [DateTime]::UtcNow.AddSeconds(-3)) } catch { $fresh = $true }
    }
    if ($holder -notmatch '^\d+$') {
      if (-not $fresh) {
        try { Remove-Item -LiteralPath $RotateLock -Force -ErrorAction SilentlyContinue } catch {}
      }
      if ((Get-NowMs) -ge $deadline) { return $false }
      Start-Sleep -Milliseconds 200
      continue
    }
    if (([int]$holder -ne $PID) -and (-not (Get-Process -Id ([int]$holder) -ErrorAction SilentlyContinue))) {
      try { Remove-Item -LiteralPath $RotateLock -Force -ErrorAction SilentlyContinue } catch {}
      Start-Sleep -Milliseconds 150
      continue
    }
    if ((Get-NowMs) -ge $deadline) { return $false }
    Start-Sleep -Milliseconds (250 + (Get-RotateRand 250))
  }
}

function Release-RotateLock {
  if ($script:RotateLockHeld) {
    Remove-Item -LiteralPath $RotateLock -Force -ErrorAction SilentlyContinue
    $script:RotateLockHeld = $false
  }
}

function Invoke-Hop {
  param([int]$Attempt, [int]$Reached)
  Stop-Tunnel
  $have = Test-DeviceValid
  $done = $false
  if ($Attempt -eq 2 -and $have) {
    $token = Get-WarpField $DevFile 'token'
    $devId = Get-WarpField $DevFile 'deviceId'
    if ($token -and $devId) {
      if (Invoke-RefreshKey) { $done = $true }
    }
    if (-not $done -and -not $token) {
      if ((Get-NowMs) -ge (Get-RegBlockedUntil)) {
        if (Replace-Device) { $done = $true } else { Write-RotateLog 'could not gain a device token; keeping the saved device' }
      }
    }
  }
  if (-not $done -and $Attempt -ge 3 -and $have) {
    # A fresh registration is the strongest WARP identity change; use it on
    # the last hop even when earlier hops kept the same egress network.
    if ((Get-NowMs) -lt (Get-RegBlockedUntil)) {
      Write-RotateLog 'registration is rate limited; keeping the saved device'
    } elseif (Replace-Device) { $done = $true } else { Write-RotateLog 'could not replace the device; keeping the saved device' }
  }
  if (-not $done) {
    if (-not (Test-DeviceValid)) {
      if (-not (Register-With-Lock)) { return $false }
    }
  }
  return (Start-Tunnel)
}

if ($PortArg -notmatch '^\d+$') {
  Write-RotateLog ('invalid port: ' + $PortArg)
  exit 1
}
$Port = [int]$PortArg
if (-not (Test-Path -LiteralPath $Bin)) {
  Write-RotateLog ('tunnel client missing: ' + $Bin)
  exit 1
}
$exitCode = 1
if (-not (Acquire-RotateLock)) {
  Write-RotateLog 'another rotation is still running; skipping'
  exit 1
}
try {
  $Slot = Find-Slot
  if (-not $Slot) {
    Write-RotateLog ('no tunnel slot listens on 127.0.0.1:' + [string]$Port)
  } elseif ($Slot -notmatch '^\d+$') {
    Write-RotateLog ('invalid slot for 127.0.0.1:' + [string]$Port)
  } else {
    $DevFile = Join-Path $Dir ('device-' + $Slot + '.txt')
    try {
      $before = Invoke-EgressOnce
      if (-not $before) { $before = $BurnedArg }
      if ($BurnedArg) { Add-Burned (Get-NetKey $BurnedArg) }
      $reached = 0
      $broken = 0
      $attempt = 1
      while ($attempt -le $WarpHopsMax) {
        if ($attempt -eq 1) { $how = 'new session' }
        elseif ($attempt -eq 2) { $how = 'rotated keys' }
        else { $how = 'restart/reg' }
        $beforeText = 'unknown'
        if ($before) { $beforeText = $before }
        Write-RotateLog ('hopping (' + $how + ', try ' + [string]$attempt + '/' + [string]$WarpHopsMax + ', egress was ' + $beforeText + ')')
        if (-not (Invoke-Hop -Attempt $attempt -Reached $reached)) { break }
        $after = Invoke-Egress
        if (-not $after) {
          $broken = 1
          Write-RotateLog 'the new connection did not come up'
          $attempt++
          continue
        }
        $reached = 1
        $broken = 0
        if ($after -eq $before) {
          Write-RotateLog 'the egress did not move'
          $attempt++
          continue
        }
        if ($attempt -lt $WarpHopsMax) {
          if ($BurnedArg -and $after -eq $BurnedArg) {
            Write-RotateLog 'landed on the burned network'
            $attempt++
            continue
          }
          $key = Get-NetKey $after
          if ($key -and (Test-Burned $key)) {
            Write-RotateLog ('landed on a network that is already out of quota (' + $key + '); hopping again')
            $attempt++
            continue
          }
        }
        Write-RotateLog ('rotated: ' + $beforeText + ' -> ' + $after + ' on 127.0.0.1:' + [string]$Port)
        $exitCode = 0
        break
      }
      if ($exitCode -ne 0 -and $broken -eq 1) {
        Stop-Tunnel
        Write-RotateLog 'the tunnel was closed again because it was not passing any traffic'
      }
    } finally {
      Release-Lock
    }
  }
} finally {
  Release-RotateLock
}
exit $exitCode