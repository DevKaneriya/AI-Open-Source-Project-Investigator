[CmdletBinding()]
param([ValidateRange(1, 65535)][int]$Port = 8000)

& (Join-Path $PSScriptRoot 'start_server.ps1') -Reload -Port $Port
