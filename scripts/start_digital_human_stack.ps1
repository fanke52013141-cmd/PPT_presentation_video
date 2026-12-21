param(
    [string]$LatentSyncRoot = $env:PPT_DIGITAL_HUMAN_LATENTSYNC_REPO,
    [string]$MuseTalkRoot = $env:PPT_DIGITAL_HUMAN_MUSETALK_REPO
)

$ErrorActionPreference = 'Stop'
$repoRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$servicePython = Join-Path $repoRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $servicePython)) {
    throw "PPT Studio Python environment is missing: $servicePython"
}
if ($LatentSyncRoot) {
    $env:PPT_DIGITAL_HUMAN_LATENTSYNC_REPO = [IO.Path]::GetFullPath($LatentSyncRoot)
}
if ($MuseTalkRoot) {
    $env:PPT_DIGITAL_HUMAN_MUSETALK_REPO = [IO.Path]::GetFullPath($MuseTalkRoot)
}
$port = if ($env:PPT_DIGITAL_HUMAN_PORT) { [int]$env:PPT_DIGITAL_HUMAN_PORT } else { 9001 }
$logs = Join-Path $repoRoot 'logs'
New-Item -ItemType Directory -Path $logs -Force | Out-Null
if (-not (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue)) {
    Start-Process -FilePath $servicePython -ArgumentList 'digital_human_service.py' `
        -WorkingDirectory $repoRoot -WindowStyle Hidden `
        -RedirectStandardOutput (Join-Path $logs 'digital_human_stdout.log') `
        -RedirectStandardError (Join-Path $logs 'digital_human_stderr.log')
}
$deadline = [DateTime]::UtcNow.AddSeconds(30)
do {
    try {
        $health = Invoke-RestMethod "http://127.0.0.1:$port/api/digital-human/health" -TimeoutSec 2
        if ($health.service -eq 'digital_human') { break }
    } catch {
        Start-Sleep -Milliseconds 500
    }
} while ([DateTime]::UtcNow -lt $deadline)
if (-not $health -or $health.service -ne 'digital_human') {
    throw "Digital-human worker startup failed. See $logs."
}
if (-not $health.model_ready) {
    throw ("No lip-sync engine is ready. LatentSync missing: " + ($health.missing_runtime_files -join ', ') + " | MuseTalk missing: " + ($health.missing_musetalk_files -join ', '))
}
$engines = @()
if ($health.musetalk_ready) { $engines += 'MuseTalk 1.5' }
if ($health.latentsync_ready) { $engines += 'LatentSync 1.6' }
Write-Output ("Digital-human worker is ready on port $port (" + ($engines -join ' + ') + ").")
