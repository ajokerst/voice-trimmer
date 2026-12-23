# Benchmark Whisper models on YOUR hardware against YOUR audio.
#
#   .\run-bench.ps1                                # newest upload, 5 min sample
#   .\run-bench.ps1 -File 3f9a2b....ogg            # a specific upload
#   .\run-bench.ps1 -SliceSeconds 600              # longer sample, steadier numbers
#   .\run-bench.ps1 -Models "large-v3-turbo,small.en"
#   .\run-bench.ps1 -ComputeType int8_float16      # if a small card runs out of VRAM
#   .\run-bench.ps1 -Denoise                       # test whether the cleanup chain helps
#   .\run-bench.ps1 -Cpu                           # force CPU, for comparison
#
# First run downloads model weights (~8 GB for the full list). They are kept in
# a Docker volume, so later runs start immediately.

param(
    [string]$File = "",
    [double]$SliceSeconds = 300,
    [string]$Models = "large-v3,large-v3-turbo,distil-large-v3.5,medium.en,small.en",
    [string]$ComputeType = "",
    [double]$FullSeconds = 0,
    [switch]$Denoise,
    [switch]$NoPrompt,
    [switch]$Cpu
)

$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

# --- where the app keeps its data ------------------------------------------
$envPath = Join-Path (Split-Path $PSScriptRoot -Parent) '.env'
$repoRoot = Split-Path $PSScriptRoot -Parent
$dataDir = './data'     # the docker-compose.yml default
if (Test-Path $envPath) {
    $match = Select-String -Path $envPath -Pattern '^\s*VOICE_DATA_DIR\s*=\s*(.+)$' |
             Select-Object -First 1
    if ($match) { $dataDir = $match.Matches.Groups[1].Value.Trim().Trim('"').Trim("'") }
}
# docker -v needs an absolute path; a relative one is relative to the repo folder.
if (-not [System.IO.Path]::IsPathRooted($dataDir)) { $dataDir = Join-Path $repoRoot $dataDir }
if (-not (Test-Path $dataDir)) {
    Write-Host "VOICE_DATA_DIR points at $dataDir which does not exist." -ForegroundColor Red
    exit 1
}
Write-Host "Data directory: $dataDir" -ForegroundColor Cyan

# --- pick the file ----------------------------------------------------------
$uploads = Join-Path $dataDir 'uploads'
if (-not $File) {
    $newest = Get-ChildItem -Path $uploads -File -ErrorAction SilentlyContinue |
              Where-Object { $_.Length -gt 100000 } |
              Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if (-not $newest) {
        Write-Host "No uploads found in $uploads. Pass -File explicitly." -ForegroundColor Red
        exit 1
    }
    $File = $newest.Name
    Write-Host ("Using newest upload: {0} ({1:N1} MB)" -f $File, ($newest.Length / 1MB)) -ForegroundColor Cyan
}
if (-not (Test-Path (Join-Path $uploads $File))) {
    Write-Host "No such file: $(Join-Path $uploads $File)" -ForegroundColor Red
    Write-Host "Available:" -ForegroundColor Yellow
    Get-ChildItem -Path $uploads -File | Select-Object Name, Length, LastWriteTime | Format-Table
    exit 1
}

# --- docker sanity ----------------------------------------------------------
$ErrorActionPreference = 'Continue'    # native stderr must not abort (PowerShell 5.1)
docker info 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Docker is not running." -ForegroundColor Red
    exit 1
}

Write-Host "Building the benchmark image..." -ForegroundColor Cyan
docker build -q -t voice-trimmer-bench .
if ($LASTEXITCODE -ne 0) { throw "Image build failed." }

docker volume create voice-trimmer-whisper-models 2>&1 | Out-Null

# --- assemble the run -------------------------------------------------------
$dockerArgs = @('run', '--rm',
    '-v', "$($dataDir):/media",
    '-v', 'voice-trimmer-whisper-models:/models')
if (-not $Cpu) { $dockerArgs += @('--gpus', 'all') }
$dockerArgs += 'voice-trimmer-bench'

$benchArgs = @("/media/uploads/$File",
    '--slice-seconds', $SliceSeconds,
    '--models', $Models,
    '--out-dir', '/media/work/bench')
if ($ComputeType) { $benchArgs += @('--compute-type', $ComputeType) }
if ($FullSeconds -gt 0) { $benchArgs += @('--full-seconds', $FullSeconds) }
if ($Denoise) { $benchArgs += '--denoise' }
if (-not $NoPrompt) { $benchArgs += @('--prompt-file', '/bench/vocab.txt') }

Write-Host ""
docker @dockerArgs @benchArgs
$code = $LASTEXITCODE

Write-Host ""
if ($code -eq 0) {
    Write-Host "Done. Transcripts and results.json are in:" -ForegroundColor Green
    Write-Host "  $(Join-Path $dataDir 'work\bench')" -ForegroundColor Green
    Write-Host "Read two transcripts side by side to judge the accuracy difference yourself." -ForegroundColor Cyan
} else {
    Write-Host "Benchmark exited with code $code. See the output above." -ForegroundColor Red
    if (-not $Cpu) {
        Write-Host ""
        Write-Host "If the error mentioned --gpus, nvidia, or CUDA, Docker cannot reach the" -ForegroundColor Yellow
        Write-Host "GPU. Update the NVIDIA driver on Windows and confirm Docker Desktop is on" -ForegroundColor Yellow
        Write-Host "the WSL2 backend, then retry. To get numbers meanwhile:" -ForegroundColor Yellow
        Write-Host "  .\run-bench.ps1 -Cpu -Models `"small.en,medium.en`"" -ForegroundColor Yellow
    }
}
exit $code
