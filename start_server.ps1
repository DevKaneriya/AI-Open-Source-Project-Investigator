[CmdletBinding()]
param(
    [switch]$Reload,
    [ValidateRange(1, 65535)][int]$Port = 8000
)

$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw 'Create the project virtual environment and install requirements first.'
}
if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) {
    throw "Port $Port is in use. Stop the existing server or choose another -Port."
}

Push-Location $PSScriptRoot
try {
    # Never delete a live Qdrant lock or terminate unrelated processes.
    $serverArgs = @('-m', 'uvicorn', 'backend.app.main:app', '--host', '127.0.0.1', '--port', $Port)
    if ($Reload) { $serverArgs += @('--reload', '--reload-dir', 'backend') }
    & $python @serverArgs
    if ($LASTEXITCODE -ne 0) { throw "Uvicorn exited with code $LASTEXITCODE." }
} finally {
    Pop-Location
}
