[CmdletBinding(SupportsShouldProcess)]
param([ValidateRange(1, 65535)][int]$Port = 8000)

$ErrorActionPreference = 'Stop'
$listeners = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction SilentlyContinue
if (-not $listeners) {
    Write-Host "No listener on port $Port."
    return
}
foreach ($serverId in ($listeners.OwningProcess | Sort-Object -Unique)) {
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $serverId"
    if ($process.CommandLine -notmatch 'uvicorn\s+backend\.app\.main:app(\s|$)' -or
        $process.CommandLine -notmatch "--port\s+$Port(\s|$)") {
        Write-Warning "Process $serverId is not a recognized Investigator server. Leaving it running."
        continue
    }
    if ($PSCmdlet.ShouldProcess("Investigator process $serverId", 'Stop server')) {
        Stop-Process -Id $serverId
    }
}
