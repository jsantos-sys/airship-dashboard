param(
    [Parameter(Mandatory = $true)]
    [string]$BagDirectory,
    [double]$SampleHz = 4.0,
    [double]$BatteryCapacityWh = 480.0,
    [string]$RosStore = "latest",
    [int]$Port = 8000
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root

python -m airship_dashboard.main `
    --source rosbag `
    --bag-dir $BagDirectory `
    --sample-hz $SampleHz `
    --battery-capacity-wh $BatteryCapacityWh `
    --ros-store $RosStore `
    --host 127.0.0.1 `
    --port $Port
