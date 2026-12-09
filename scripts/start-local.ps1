$ErrorActionPreference = 'Stop'

$project = Split-Path -Parent $PSScriptRoot
$python = Join-Path $project '.venv\Scripts\python.exe'
$logs = Join-Path $project '.run'

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Create the project .venv and install the Python dependencies first. See INSTALL.md.'
}

if (-not (Test-Path -LiteralPath (Join-Path $project 'frontend\dist\index.html') -PathType Leaf)) {
    throw 'Build the frontend first with npm --prefix frontend ci and npm --prefix frontend run build. See INSTALL.md.'
}

$probe = @'
import http.client
import json
import os
import ssl
import sys
from pathlib import Path
from urllib.parse import urlsplit

url = urlsplit(sys.argv[1])
data_home = os.environ.get("XDG_DATA_HOME")
caddy_data = Path(data_home) / "caddy" if data_home else Path(os.environ["APPDATA"]) / "Caddy"
try:
    ca = caddy_data / "pki" / "authorities" / "local" / "root.crt"
    context = ssl.create_default_context(cafile=str(ca))
    connection = http.client.HTTPSConnection(url.hostname, url.port, timeout=2, context=context)
    try:
        connection.request("GET", "/health/status")
        response = connection.getresponse()
        if response.status == 200:
            payload = json.loads(response.read(4096))
            if isinstance(payload, dict) and payload.get("serviceId") == "openalgo":
                sys.exit(0)
    finally:
        connection.close()
except (OSError, http.client.HTTPException, ValueError):
    pass
sys.exit(1)
'@

$startupLock = [System.Threading.Mutex]::new($false, 'Local\OpenAlgo-start-openalgo.local')
$ownsStartupLock = $false
Push-Location -LiteralPath $project
try {
    # Validate the same settings app.py will read without printing .env values.
    $checkConfig = @'
import os
import re
from dotenv import dotenv_values

config = {**os.environ, **dotenv_values(".env")}
host_server = config.get("HOST_SERVER") or ""
match = re.fullmatch(r"https://openalgo\.local(?::([1-9][0-9]{0,4}))?", host_server)
if not match or (match[1] and not 1024 <= int(match[1]) <= 65535 and match[1] != "443"):
    raise SystemExit("Set HOST_SERVER to https://openalgo.local or use an HTTPS port from 1024 to 65535. See INSTALL.md.")

expected = {
    "FLASK_HOST_IP": "127.0.0.1",
    "FLASK_PORT": "5000",
    "FLASK_DEBUG": "false",
    "WEBSOCKET_HOST": "127.0.0.1",
    "WEBSOCKET_PORT": "8765",
    "WEBSOCKET_URL": f"wss://{host_server.removeprefix('https://')}/ws",
    "NGROK_ALLOW": "false",
}
incorrect = [name for name, value in expected.items() if (config.get(name) or "").lower() != value]
if incorrect:
    raise SystemExit("Update these local settings in .env as shown in INSTALL.md: " + ", ".join(incorrect))
print(host_server)
'@
    $url = $checkConfig | & $python -
    if ($LASTEXITCODE -ne 0) {
        throw 'Local configuration check failed.'
    }

    $uri = [uri]$url
    $httpsPort = $uri.Port
    if ($httpsPort -in 5000, 8765) {
        throw 'Choose a different HTTPS port. OpenAlgo uses 5000 for Flask and 8765 for WebSocket.'
    }
    $addresses = [System.Net.Dns]::GetHostAddresses($uri.Host)
    if (-not ($addresses -contains [System.Net.IPAddress]::Loopback) -or
        ($addresses | Where-Object { -not [System.Net.IPAddress]::IsLoopback($_) })) {
        throw 'Set openalgo.local to 127.0.0.1 in the Windows hosts file. See INSTALL.md.'
    }

    # Give a launch in another terminal time to finish before checking its ports.
    try {
        $ownsStartupLock = $startupLock.WaitOne([TimeSpan]::FromSeconds(130))
    } catch [System.Threading.AbandonedMutexException] {
        $ownsStartupLock = $true
    }
    if (-not $ownsStartupLock) {
        throw 'Timed out waiting for another OpenAlgo launch. Check .run for process logs.'
    }

    foreach ($port in $httpsPort, 5000, 8765) {
        $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $port)
        try {
            $listener.Start()
        } catch {
            if ($port -eq $httpsPort) {
                $probe | & $python - $url
                if ($LASTEXITCODE -eq 0) {
                    Write-Output "OpenAlgo is already running at $url"
                    return
                }
                throw "Cannot bind HTTPS port $port for OpenAlgo. Choose an available port in .env as shown in INSTALL.md."
            }
            throw "Cannot bind loopback port $port. Stop any existing instance and retry."
        } finally {
            $listener.Stop()
        }
    }

    $caddy = (Get-Command caddy.exe -CommandType Application).Source
    $caddyFile = Get-Item -LiteralPath $caddy
    if ($caddyFile.LinkType -eq 'SymbolicLink') {
        $caddy = $caddyFile.Target[0]
    }

    $env:OPENALGO_HTTPS_ADDRESS = $uri.Authority
    New-Item -ItemType Directory -Path $logs -Force | Out-Null
    $proxy = Start-Process -FilePath $caddy -ArgumentList 'run', '--config', '.\Caddyfile' `
        -WorkingDirectory $project -NoNewWindow -PassThru `
        -RedirectStandardOutput "$logs\caddy.out.log" -RedirectStandardError "$logs\caddy.err.log"
    $app = Start-Process -FilePath $python -ArgumentList '-u', 'app.py' `
        -WorkingDirectory $project -NoNewWindow -PassThru `
        -RedirectStandardOutput "$logs\openalgo.out.log" -RedirectStandardError "$logs\openalgo.err.log"

    $deadline = [DateTime]::UtcNow.AddSeconds(120)
    while (-not $proxy.HasExited -and -not $app.HasExited) {
        $probe | & $python - $url
        if ($LASTEXITCODE -eq 0) {
            Write-Output $url
            $startupLock.ReleaseMutex()
            $ownsStartupLock = $false
            break
        }
        if ([DateTime]::UtcNow -ge $deadline) {
            throw 'OpenAlgo did not become ready. Check .run logs and Caddy certificate trust.'
        }
        Start-Sleep -Seconds 1
    }

    while (-not $app.HasExited -and -not $proxy.HasExited) {
        Start-Sleep -Milliseconds 500
    }
    throw 'OpenAlgo or Caddy stopped. Check .run for process logs.'
} finally {
    try {
        foreach ($process in $app, $proxy) {
            if ($process -and -not $process.HasExited) {
                try {
                    & taskkill.exe /PID $process.Id /T /F 2>$null | Out-Null
                    if ($LASTEXITCODE -ne 0 -and -not $process.HasExited) {
                        Write-Warning "Could not stop process $($process.Id)."
                    }
                } catch {
                    if (-not $process.HasExited) {
                        Write-Warning "Could not stop process $($process.Id)."
                    }
                }
            }
        }
    } finally {
        if ($ownsStartupLock) {
            $startupLock.ReleaseMutex()
        }
        $startupLock.Dispose()
        Pop-Location
    }
}
