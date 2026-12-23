Set-Location $PSScriptRoot
docker compose --profile tunnel down
Write-Host 'Stopped. Your data folder was not removed.' -ForegroundColor Yellow
