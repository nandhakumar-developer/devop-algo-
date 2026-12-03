$ErrorActionPreference = 'Stop'

$project = Split-Path -Parent $PSScriptRoot
$python = Join-Path $project '.venv\Scripts\python.exe'
$url = 'https://openalgo.local'
$logs = Join-Path $project '.run'

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Create the project .venv and install the Python dependencies first. See INSTALL.md.'
}

$caddy = (Get-Command caddy.exe -CommandType Application).Source
$caddyFile = Get-Item -LiteralPath $caddy
if ($caddyFile.LinkType -eq 'SymbolicLink') {
    $caddy = $caddyFile.Target[0]
}

Push-Location -LiteralPath $project
try {
    # Validate the same settings app.py will read without printing .env values.
    $checkConfig = @'
import os
from dotenv import dotenv_values

config = {**os.environ, **dotenv_values(".env")}
expected = {
    "HOST_SERVER": "https://openalgo.local",
    "FLASK_HOST_IP": "127.0.0.1",
    "FLASK_PORT": "5000",
    "FLASK_DEBUG": "false",
    "WEBSOCKET_HOST": "127.0.0.1",
    "WEBSOCKET_PORT": "8765",
    "WEBSOCKET_URL": "wss://openalgo.local/ws",
    "NGROK_ALLOW": "false",
}
incorrect = [name for name, value in expected.items() if (config.get(name) or "").lower() != value]
if incorrect:
    raise SystemExit("Update these local settings in .env as shown in INSTALL.md: " + ", ".join(incorrect))
'@
    $checkConfig | & $python -
    if ($LASTEXITCODE -ne 0) {
        throw 'Local configuration check failed.'
    }

    $addresses = [System.Net.Dns]::GetHostAddresses(([uri]$url).Host)
    if (-not ($addresses -contains [System.Net.IPAddress]::Loopback) -or
        ($addresses | Where-Object { -not [System.Net.IPAddress]::IsLoopback($_) })) {
        throw 'Set openalgo.local to 127.0.0.1 in the Windows hosts file. See INSTALL.md.'
    }

    foreach ($port in 443, 5000, 8765) {
        $listener = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $port)
        try {
            $listener.Start()
        } catch {
            throw "Cannot bind loopback port $port. Stop any existing instance and retry."
        } finally {
            $listener.Stop()
        }
    }

    New-Item -ItemType Directory -Path $logs -Force | Out-Null
    $proxy = Start-Process -FilePath $caddy -ArgumentList 'run', '--config', '.\Caddyfile' `
        -WorkingDirectory $project -NoNewWindow -PassThru `
        -RedirectStandardOutput "$logs\caddy.out.log" -RedirectStandardError "$logs\caddy.err.log"
    $app = Start-Process -FilePath $python -ArgumentList '-u', 'app.py' `
        -WorkingDirectory $project -NoNewWindow -PassThru `
        -RedirectStandardOutput "$logs\openalgo.out.log" -RedirectStandardError "$logs\openalgo.err.log"

    $probe = @'
import os
import ssl
import sys
import urllib.request
from pathlib import Path

data_home = os.environ.get("XDG_DATA_HOME")
caddy_data = Path(data_home) / "caddy" if data_home else Path(os.environ["APPDATA"]) / "Caddy"
try:
    ca = caddy_data / "pki" / "authorities" / "local" / "root.crt"
    context = ssl.create_default_context(cafile=str(ca))
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
    )
    with opener.open(sys.argv[1], timeout=2) as response:
        sys.exit(0 if response.status == 200 else 1)
except OSError:
    sys.exit(1)
'@
    $deadline = [DateTime]::UtcNow.AddSeconds(120)
    while (-not $proxy.HasExited -and -not $app.HasExited) {
        $probe | & $python - "$url/health/status"
        if ($LASTEXITCODE -eq 0) {
            Write-Output $url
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
    foreach ($process in $app, $proxy) {
        if ($process -and -not $process.HasExited) {
            & taskkill.exe /PID $process.Id /T /F 2>$null | Out-Null
        }
    }
    Pop-Location
}
