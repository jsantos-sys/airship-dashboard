param(
    [int]$Port = 8000
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

python -m airship_dashboard.main --source demo --host 127.0.0.1 --port $Port
