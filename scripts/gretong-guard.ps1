# gretong-guard.ps1 -- keep the local gateway (:20218) and token-protected
# LAN relay (:30201, Workers-first) running.  Run at logon and every 5 min.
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

function Test-LocalPort([int]$Port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $pending = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
        if ($pending.AsyncWaitHandle.WaitOne(800, $false)) {
            $client.EndConnect($pending)
            return $true
        }
    } catch {
    } finally {
        $client.Close()
    }
    return $false
}

if (-not (Test-LocalPort 20218)) {
    Write-GuardLog 'gateway :20218 down -> starting'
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

if (-not (Test-LocalPort 30201)) {
    if (Test-Path -LiteralPath $TokenFile) {
        $token = (Get-Content -LiteralPath $TokenFile -Raw).Trim()
        if ($token) {
            Write-GuardLog 'LAN relay :30201 down -> starting'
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
