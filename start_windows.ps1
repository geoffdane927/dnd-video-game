$ErrorActionPreference = "Stop"

if (-not (Get-Command python -ErrorAction SilentlyContinue)) {
    Write-Error "Python was not found. Install Python 3.10-3.12 and activate your project virtual environment first."
}

$token = ([guid]::NewGuid().ToString("N") + [guid]::NewGuid().ToString("N"))
$env:DND_DM_TOKEN = $token
$env:DND_SERVER_URL = "ws://127.0.0.1:8765"
$env:DND_HOST = "0.0.0.0"
$env:DND_PORT = "8765"

Start-Process -FilePath "python" -ArgumentList "server.py" -WorkingDirectory (Get-Location)
Start-Sleep -Seconds 2
Write-Host "Starting Dungeon Master Studio. A temporary DM token was generated for this session."
python main.py
