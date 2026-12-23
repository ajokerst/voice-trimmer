# Builds and starts Voice Trimmer.
#   .\deploy.ps1            uses the GPU when nvidia-smi is found
#   .\deploy.ps1 -Cpu       never asks for a GPU
#   .\deploy.ps1 -NoCache   rebuilds the image from scratch
param(
    [switch]$Cpu,
    [switch]$NoCache
)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

if (-not (Test-Path '.env')) {
    Copy-Item '.env.example' '.env'
    Write-Host 'Created .env from .env.example. Edit it if you want other settings.' -ForegroundColor Yellow
}

# Windows PowerShell 5.1 turns native stderr into errors under 'Stop'.
$ErrorActionPreference = 'Continue'
docker info 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host 'Docker is not running. Start Docker Desktop, wait for "Engine running", then retry.' -ForegroundColor Red
    exit 1
}

$compose = @('compose', '-f', 'docker-compose.yml')
if (-not $Cpu -and (Get-Command nvidia-smi -ErrorAction SilentlyContinue)) {
    $compose += @('-f', 'docker-compose.gpu.yml')
    Write-Host 'NVIDIA GPU tools found: enabling GPU passthrough.'
}
if (Select-String -Path '.env' -Pattern '^\s*CLOUDFLARED_TUNNEL_TOKEN\s*=\s*\S' -Quiet) {
    $compose += @('--profile', 'tunnel')
    Write-Host 'Tunnel token found: starting the tunnel too. The app has no login of its own.' -ForegroundColor Yellow
}

$build = $compose + @('build')
if ($NoCache) { $build += '--no-cache' }
docker @build voice-trimmer
if ($LASTEXITCODE -ne 0) { Write-Host 'Build failed. See the errors above.' -ForegroundColor Red; exit 1 }
$up = $compose + @('up', '-d')
docker @up
if ($LASTEXITCODE -ne 0) { Write-Host 'Start failed. See the errors above.' -ForegroundColor Red; exit 1 }

$port = '8000'
$m = Select-String -Path '.env' -Pattern '^\s*VOICE_PORT\s*=\s*(\d+)' | Select-Object -First 1
if ($m) { $port = $m.Matches.Groups[1].Value }
Write-Host ''
Write-Host "Voice Trimmer started: http://127.0.0.1:$port" -ForegroundColor Green
Write-Host 'Other commands: .\status.ps1  .\logs.ps1  .\stop.ps1'
