Set-Location $PSScriptRoot
docker compose --profile tunnel logs -f --tail 150
