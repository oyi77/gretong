# Shared helpers for gretong's local exit route scripts.
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}
Add-Type -AssemblyName System.Numerics

function Get-WarpField {
  param([string]$Path, [string]$Key)
  if (-not (Test-Path -LiteralPath $Path)) { return '' }
  foreach ($line in Get-Content -LiteralPath $Path) {
    $i = $line.IndexOf('=')
    if ($i -gt 0 -and $line.Substring(0, $i) -eq $Key) { return $line.Substring($i + 1) }
  }
  return ''
}

function Get-WarpConfPort {
  param([string]$Path)
  if (-not (Test-Path -LiteralPath $Path)) { return 0 }
  foreach ($line in Get-Content -LiteralPath $Path) {
    if ($line -match '^\s*BindAddress\s*=\s*127\.0\.0\.1:(\d+)') { return [int]$Matches[1] }
  }
  return 0
}

function Test-WarpPortOpen {
  param([int]$Port)
  if ($Port -le 0) { return $false }
  $client = New-Object System.Net.Sockets.TcpClient
  try {
    $ar = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
    if ($ar.AsyncWaitHandle.WaitOne(150)) {
      $client.EndConnect($ar)
      return $true
    }
    return $false
  } catch {
    return $false
  } finally {
    $client.Close()
  }
}

function Get-WarpFreePort {
  $rng = New-Object System.Security.Cryptography.RNGCryptoServiceProvider
  try {
    for ($i = 0; $i -lt 60; $i++) {
      $b = New-Object -TypeName byte[] -ArgumentList 4
      $rng.GetBytes($b)
      $n = [int]([BitConverter]::ToUInt32($b, 0) % 20000) + 40000
      if (-not (Test-WarpPortOpen $n)) { return $n }
    }
  } finally {
    $rng.Dispose()
  }
  return 0
}

function Get-WarpModValue {
  param([System.Numerics.BigInteger]$Value, [System.Numerics.BigInteger]$Modulus)
  $r = [System.Numerics.BigInteger]::Remainder($Value, $Modulus)
  if ($r.Sign -lt 0) { $r = $r + $Modulus }
  return $r
}

function ConvertFrom-WarpLittleEndian {
  param([byte[]]$Bytes)
  $buf = New-Object -TypeName byte[] -ArgumentList ($Bytes.Length + 1)
  [Array]::Copy($Bytes, $buf, $Bytes.Length)
  return [System.Numerics.BigInteger]::new([byte[]]$buf)
}

function ConvertTo-WarpLittleEndian {
  param([System.Numerics.BigInteger]$Value, [int]$Length)
  $raw = $Value.ToByteArray()
  $out = New-Object -TypeName byte[] -ArgumentList $Length
  $n = [Math]::Min($Length, $raw.Length)
  [Array]::Copy($raw, $out, $n)
  return ,$out
}

function Invoke-WarpX25519 {
  param([byte[]]$Scalar, [byte[]]$Point)
  Add-Type -AssemblyName System.Numerics
  $p = [System.Numerics.BigInteger]::Pow([System.Numerics.BigInteger]2, [System.Numerics.BigInteger]255) - 19
  $a24 = [System.Numerics.BigInteger]121665
  $x1 = Get-WarpModValue (ConvertFrom-WarpLittleEndian $Point) $p
  $x2 = [System.Numerics.BigInteger]1
  $z2 = [System.Numerics.BigInteger]0
  $x3 = $x1
  $z3 = [System.Numerics.BigInteger]1
  $swap = 0
  for ($t = 254; $t -ge 0; $t--) {
    $kt = ((($Scalar[$t -shr 3]) -shr ($t -band 7)) -band 1)
    $swap = $swap -bxor $kt
    if ($swap -ne 0) {
      $tmp = $x2; $x2 = $x3; $x3 = $tmp
      $tmp = $z2; $z2 = $z3; $z3 = $tmp
    }
    $swap = $kt
    $a = Get-WarpModValue ($x2 + $z2) $p
    $aa = Get-WarpModValue ($a * $a) $p
    $b = Get-WarpModValue ($x2 - $z2) $p
    $bb = Get-WarpModValue ($b * $b) $p
    $e = Get-WarpModValue ($aa - $bb) $p
    $c = Get-WarpModValue ($x3 + $z3) $p
    $d = Get-WarpModValue ($x3 - $z3) $p
    $da = Get-WarpModValue ($d * $a) $p
    $cb = Get-WarpModValue ($c * $b) $p
    $sum = Get-WarpModValue ($da + $cb) $p
    $x3 = Get-WarpModValue ($sum * $sum) $p
    $diff = Get-WarpModValue ($da - $cb) $p
    $diff2 = Get-WarpModValue ($diff * $diff) $p
    $z3 = Get-WarpModValue ($x1 * $diff2) $p
    $x2 = Get-WarpModValue ($aa * $bb) $p
    $inner = Get-WarpModValue ($aa + ($a24 * $e)) $p
    $z2 = Get-WarpModValue ($e * $inner) $p
  }
  if ($swap -ne 0) {
    $tmp = $x2; $x2 = $x3; $x3 = $tmp
    $tmp = $z2; $z2 = $z3; $z3 = $tmp
  }
  $inv = [System.Numerics.BigInteger]::ModPow($z2, ($p - 2), $p)
  $res = Get-WarpModValue ($x2 * $inv) $p
  $bytes = ConvertTo-WarpLittleEndian -Value $res -Length 32
  return ,$bytes
}

function New-WarpKeyPair {
  $rng = New-Object System.Security.Cryptography.RNGCryptoServiceProvider
  $priv = New-Object -TypeName byte[] -ArgumentList 32
  try { $rng.GetBytes($priv) } finally { $rng.Dispose() }
  $priv[0] = [byte]($priv[0] -band 248)
  $priv[31] = [byte]($priv[31] -band 127)
  $priv[31] = [byte]($priv[31] -bor 64)
  $base = New-Object -TypeName byte[] -ArgumentList 32
  $base[0] = 9
  $pub = Invoke-WarpX25519 -Scalar $priv -Point $base
  return [pscustomobject]@{
    Private = [Convert]::ToBase64String($priv)
    Public = [Convert]::ToBase64String($pub)
  }
}

function Resolve-WarpEdgeIps {
  param([string]$HostName)
  if (-not $HostName) { return '' }
  $list = @()
  try {
    foreach ($addr in [System.Net.Dns]::GetHostAddresses($HostName)) {
      if ($addr.AddressFamily -eq [System.Net.Sockets.AddressFamily]::InterNetwork) {
        $list += $addr.IPAddressToString
      }
    }
  } catch {}
  return (($list | Select-Object -First 8) -join ',')
}

function Get-WarpEndpoint {
  param([string]$DevFile)
  $hostName = Get-WarpField $DevFile 'endpointHost'
  $ips = Get-WarpField $DevFile 'endpointIps'
  $ports = Get-WarpField $DevFile 'endpointPorts'
  if (-not $hostName) { $hostName = 'engage.cloudflareclient.com:2408' }
  $colon = $hostName.LastIndexOf(':')
  if ($colon -gt 0) { $hostName = $hostName.Substring(0, $colon) }
  $ip = ''
  if ($ips) {
    $arr = @($ips.Split(',') | Where-Object { $_ })
    if ($arr.Count -gt 0) { $ip = $arr[(Get-Random -Minimum 0 -Maximum $arr.Count)] }
  }
  if (-not $ip) { $ip = $hostName }
  $port = ''
  if ($ports) {
    $arr = @($ports.Split(',') | Where-Object { $_ -match '^\d+$' })
    if ($arr.Count -gt 0) { $port = $arr[(Get-Random -Minimum 0 -Maximum $arr.Count)] }
  }
  if ($port -notmatch '^\d+$') { $port = '2408' }
  return ($ip + ':' + $port)
}

function Write-WarpDeviceFile {
  param([string]$Path, [hashtable]$Fields)
  $lines = @()
  foreach ($key in @('priv','peer','v4','v6','deviceId','token','accountId','endpointHost','endpointIps','endpointPorts')) {
    $lines += ($key + '=' + [string]$Fields[$key])
  }
  $text = (($lines -join ([string][char]10)) + [string][char]10)
  $tmp = $Path + '.tmp.' + $PID
  [IO.File]::WriteAllText($tmp, $text, (New-Object System.Text.UTF8Encoding($false)))
  Move-Item -Force -LiteralPath $tmp -Destination $Path
}

function Write-WarpConfFile {
  param([string]$Conf, [string]$DevFile, [int]$Port)
  $priv = Get-WarpField $DevFile 'priv'
  $peer = Get-WarpField $DevFile 'peer'
  $v4 = Get-WarpField $DevFile 'v4'
  $v6 = Get-WarpField $DevFile 'v6'
  if (-not $priv -or -not $peer -or -not $v4) { return $false }
  $endpoint = Get-WarpEndpoint $DevFile
  $address = $v4 + '/32'
  if ($v6) { $address = $address + ', ' + $v6 + '/128' }
  $lines = @(
    '[Interface]',
    ('PrivateKey = ' + $priv),
    ('Address = ' + $address),
    'DNS = 1.1.1.1',
    '',
    '[Peer]',
    ('PublicKey = ' + $peer),
    'AllowedIPs = 0.0.0.0/0, ::/0',
    ('Endpoint = ' + $endpoint),
    'PersistentKeepalive = 25',
    '',
    '[Socks5]',
    ('BindAddress = 127.0.0.1:' + $Port)
  )
  $text = (($lines -join ([string][char]10)) + [string][char]10)
  $tmp = $Conf + '.tmp.' + $PID
  try {
    [IO.File]::WriteAllText($tmp, $text, (New-Object System.Text.UTF8Encoding($false)))
    Move-Item -Force -LiteralPath $tmp -Destination $Conf
    return $true
  } catch {
    Remove-Item -LiteralPath $tmp -Force -ErrorAction SilentlyContinue
    return $false
  }
}

function Save-WarpWireproxy {
  # Best-effort download of the official wireproxy release for fresh installs.
  param([string]$Path)
  if (Test-Path -LiteralPath $Path) { return $true }
  $arch = 'amd64'
  try {
    if ($env:PROCESSOR_ARCHITECTURE -and ($env:PROCESSOR_ARCHITECTURE -notmatch '64')) { $arch = '386' }
  } catch {}
  $url = 'https://github.com/windtf/wireproxy/releases/download/v1.1.3/wireproxy_windows_' + $arch + '.tar.gz'
  $dir = Split-Path -Parent $Path
  if (-not (Test-Path -LiteralPath $dir)) {
    try { New-Item -ItemType Directory -Force -Path $dir -ErrorAction Stop | Out-Null } catch { return $false }
  }
  $tar = Join-Path $dir ('wireproxy-download.' + $PID + '.tar.gz')
  $outDir = Join-Path $dir ('wireproxy-unpack.' + $PID)
  try {
    Invoke-WebRequest -UseBasicParsing -Uri $url -OutFile $tar -TimeoutSec 120 -ErrorAction Stop
    New-Item -ItemType Directory -Force -Path $outDir -ErrorAction Stop | Out-Null
    $tarExe = Join-Path $env:SystemRoot 'System32\tar.exe'
    if (-not (Test-Path -LiteralPath $tarExe)) { $tarExe = 'tar.exe' }
    & $tarExe -xzf $tar -C $outDir 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) { return $false }
    $exe = Get-ChildItem -LiteralPath $outDir -Filter 'wireproxy.exe' -Recurse -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $exe) { return $false }
    Copy-Item -LiteralPath $exe.FullName -Destination $Path -Force -ErrorAction Stop
    return (Test-Path -LiteralPath $Path)
  } catch {
    return $false
  } finally {
    Remove-Item -LiteralPath $tar -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $outDir -Recurse -Force -ErrorAction SilentlyContinue
  }
}

function Read-WarpRegFields {
  param([string]$Raw)
  if (-not $Raw) { return $null }
  $obj = $null
  try { $obj = $Raw | ConvertFrom-Json } catch { return $null }
  $f = @{ Peer = ''; V4 = ''; V6 = ''; Key = ''; Id = ''; Token = ''; AccountId = ''; Host = 'engage.cloudflareclient.com'; Ports = '' }
  try { $f.Peer = [string]$obj.config.peers[0].public_key } catch {}
  try { $f.V4 = [string]$obj.config.interface.addresses.v4 } catch {}
  try { $f.V6 = [string]$obj.config.interface.addresses.v6 } catch {}
  try { $f.Key = [string]$obj.key } catch {}
  try { $f.Id = [string]$obj.id } catch {}
  try { $f.Token = [string]$obj.token } catch {}
  try { $f.AccountId = [string]$obj.account.id } catch {}
  try {
    $ep = $obj.config.peers[0].endpoint
    if ($ep) {
      if ($ep.host) { $f.Host = [string]$ep.host }
      if ($ep.ports) { $f.Ports = (@($ep.ports) -join ',') }
    }
  } catch {}
  $colon = $f.Host.LastIndexOf(':')
  if ($colon -gt 0) { $f.Host = $f.Host.Substring(0, $colon) }
  if (-not $f.Host) { $f.Host = 'engage.cloudflareclient.com' }
  if ($f.Ports -notmatch '^\d+(,\d+)*$') { $f.Ports = '' }
  return [pscustomobject]$f
}