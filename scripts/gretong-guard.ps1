# gretong-guard.ps1 -- keep the local gateway (:20218) and token-protected
# LAN relay (:30201, Workers-first) running.  Run at logon and every 5 min.
#
# Liveness is an HTTP /health check, not just "is the port open": a hung
# process that still owns its listening socket gets restarted too.
$ErrorActionPreference = 'SilentlyContinue'

$Python = 'C:\Users\USER\AppData\Local\Programs\Python\Python312\python.exe'
$Src = 'C:\Users\USER\Documents\Default Project\gretong\src'
$HomeDir = 'C:\Users\USER\.gretong'
$LogDir = 'C:\opencode\logs'
$TokenFile = Join-Path $HomeDir 'store\relay-lan.token'
$Log = Join-Path $LogDir 'guard.log'

New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$env:PYTHONPATH = $Src
$env:GRETONG_HOME = $HomeDir

function Write-GuardLog([string]$Message) {
    try {
        Add-Content -Path $Log -Value ("{0} {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message)
    } catch {}
}

function Test-ServiceOk {
    param([string]$Url, [int]$TimeoutMs = 12000)
    $resp = $null
    try {
        $req = [System.Net.HttpWebRequest]::Create($Url)
        $req.Method = 'GET'
        $req.Timeout = $TimeoutMs
        $req.ReadWriteTimeout = $TimeoutMs
        $req.Proxy = $null
        $req.KeepAlive = $false
        $resp = [System.Net.HttpWebResponse]$req.GetResponse()
        $code = [int]$resp.StatusCode
        $body = ''
        try {
            $reader = New-Object System.IO.StreamReader($resp.GetResponseStream())
            $body = $reader.ReadToEnd()
            $reader.Close()
        } catch {}
        if ($code -ne 200) { return $false }
        try {
            $obj = $body | ConvertFrom-Json
            if ($obj.status -eq 'ok') { return $true }
            if ($obj.ok -eq $true) { return $true }
        } catch {}
        return $false
    } catch {
        return $false
    } finally {
        if ($resp) { try { $resp.Close() } catch {} }
    }
}

function Stop-GuardProcess {
    # Only stop the process that actually owns the port and looks like the
    # gretong service we started; never touch an unrelated listener.
    param([int]$Port, [string]$Pattern)
    $owner = 0
    try {
        $conn = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($conn) { $owner = [int]$conn.OwningProcess }
    } catch {}
    if ($owner -le 0 -or $owner -eq $PID) { return }
    try {
        $info = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $owner) -ErrorAction SilentlyContinue
        if ($info -and $info.CommandLine -and ($info.CommandLine -match $Pattern)) {
            Stop-Process -Id $owner -Force -ErrorAction SilentlyContinue
            Start-Sleep -Milliseconds 700
        }
    } catch {}
}

function Test-GuardStale {
    # Restart when the running process predates the newest gretong source file
    # so code updates (including egress supervisor fixes) apply automatically.
    param([int]$Port, [string]$Pattern)
    $owner = 0
    try {
        $conn = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($conn) { $owner = [int]$conn.OwningProcess }
    } catch {}
    if ($owner -le 0 -or $owner -eq $PID) { return $false }
    try {
        $info = Get-CimInstance Win32_Process -Filter ("ProcessId=" + $owner) -ErrorAction SilentlyContinue
        if (-not $info -or -not $info.CommandLine -or ($info.CommandLine -notmatch $Pattern)) { return $false }
        $proc = Get-Process -Id $owner -ErrorAction Stop
        $newest = Get-ChildItem -LiteralPath (Join-Path $Src 'gretong') -Filter '*.py' -File -ErrorAction SilentlyContinue |
            Sort-Object LastWriteTime -Descending | Select-Object -First 1
        if ($newest -and ($newest.LastWriteTime -gt $proc.StartTime.AddSeconds(1))) { return $true }
    } catch {}
    return $false
}

function Test-GuardHttp([string]$Url) {
    if (Test-ServiceOk $Url) { return $true }
    Start-Sleep -Milliseconds 1500
    return (Test-ServiceOk $Url)
}

# ---- gateway (:20218) ----
$gwStale = Test-GuardStale -Port 20218 -Pattern 'gretong.*serve'
if ($gwStale -or -not (Test-GuardHttp 'http://127.0.0.1:20218/health')) {
    if ($gwStale) { Write-GuardLog 'gateway :20218 stale source -> restarting' }
    else { Write-GuardLog 'gateway :20218 unhealthy -> restarting' }
    Stop-GuardProcess -Port 20218 -Pattern 'gretong.*serve'
    try {
        Start-Process -FilePath $Python `
            -ArgumentList @('-m', 'gretong', 'serve', '--port', '20218') `
            -WorkingDirectory 'C:\opencode' `
            -WindowStyle Hidden `
            -RedirectStandardOutput (Join-Path $LogDir 'serve.out') `
            -RedirectStandardError (Join-Path $LogDir 'serve.err') | Out-Null
    } catch {
        Write-GuardLog ("gateway start failed: " + $_.Exception.Message)
    }
}

# ---- LAN relay (:30201, Workers-first) ----
$lanStale = Test-GuardStale -Port 30201 -Pattern 'gretong.*relay'
if ($lanStale -or -not (Test-GuardHttp 'http://127.0.0.1:30201/health')) {
    if (Test-Path -LiteralPath $TokenFile) {
        $token = (Get-Content -LiteralPath $TokenFile -Raw).Trim()
        if ($token) {
            if ($lanStale) { Write-GuardLog 'LAN relay :30201 stale source -> restarting' }
            else { Write-GuardLog 'LAN relay :30201 unhealthy -> restarting' }
            Stop-GuardProcess -Port 30201 -Pattern 'gretong.*relay'
            $env:III_RELAY_TOKEN = $token
            $env:III_FALLBACK_FIRST = '1'
            $env:III_RELAY_HOST = '0.0.0.0'
            try {
                Start-Process -FilePath $Python `
                    -ArgumentList @('-m', 'gretong', 'relay', '--port', '30201', '--host', '0.0.0.0') `
                    -WorkingDirectory 'C:\opencode' `
                    -WindowStyle Hidden `
                    -RedirectStandardOutput (Join-Path $LogDir 'relay-lan.out') `
                    -RedirectStandardError (Join-Path $LogDir 'relay-lan.err') | Out-Null
            } catch {
                Write-GuardLog ("LAN relay start failed: " + $_.Exception.Message)
            }
        } else {
            Write-GuardLog 'LAN relay token file is empty'
        }
    } else {
        Write-GuardLog "LAN relay token file missing: $TokenFile"
    }
}
