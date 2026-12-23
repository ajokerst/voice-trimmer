Set-Location $PSScriptRoot
docker compose --profile tunnel ps
Write-Host ''
docker compose --profile tunnel logs --tail 60
