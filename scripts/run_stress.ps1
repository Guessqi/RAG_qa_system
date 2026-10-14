# One-shot LONG-DOCUMENT STRESS test: start filter-service and chunk-service,
# push oversized inputs through them, report truncation/loss/memory, clean up.
# Vectorization is not involved.
#
#   powershell -ExecutionPolicy Bypass -File scripts\run_stress.ps1
#   powershell -ExecutionPolicy Bypass -File scripts\run_stress.ps1 -MaxMdBytes 1200000
#   powershell -ExecutionPolicy Bypass -File scripts\run_stress.ps1 -ScaleMb 10
#       ^ extreme-scale sweep (1..10 MB) for the time/memory inflection point
#
# NOTE: parameters are INT only -- with `powershell -File script.ps1`, array or
# path arguments are not passed as separate tokens and mis-bind.
# ASCII-ONLY on purpose (Windows PowerShell 5.1 reads BOM-less .ps1 as ANSI).
# Do NOT pipe python output into Select-Object or use 2>&1.

param(
    [int]$MaxMdBytes = 600000,
    [int]$ScaleMb = 0
)

$ErrorActionPreference = 'Stop'
$env:PYTHONIOENCODING = 'utf-8'

$root = Split-Path -Parent $PSScriptRoot
$python = 'D:\CompilePackage\conda\python.exe'
if (-not (Test-Path $python)) { $python = 'python' }
$contracts = Join-Path $root 'packages\ingest_contracts\src'
$logDir = Join-Path $root '.fidelity-logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$stages = @(
    @{ Name = 'filter'; Port = 18002; Path = "$contracts;$(Join-Path $root 'services\filter-service')" },
    @{ Name = 'chunk';  Port = 18003; Path = "$contracts;$(Join-Path $root 'services\chunk-service')" }
)

$procs = @()
$code = 1
try {
    Write-Host ('=' * 72)
    Write-Host 'Starting filter-service and chunk-service'
    Write-Host ('=' * 72)
    foreach ($s in $stages) {
        $env:PYTHONPATH = $s.Path
        $log = Join-Path $logDir ("{0}.log" -f $s.Name)
        $proc = Start-Process -FilePath $python `
            -ArgumentList @('scripts\serve_stage.py', '--stage', $s.Name, '--port', "$($s.Port)") `
            -WorkingDirectory $root -PassThru -NoNewWindow `
            -RedirectStandardOutput $log -RedirectStandardError (Join-Path $logDir ("{0}.err.log" -f $s.Name))
        $procs += $proc
        Write-Host ("  {0,-8} pid={1,-7} http://127.0.0.1:{2}" -f $s.Name, $proc.Id, $s.Port)
    }

    Write-Host ''
    Write-Host 'Waiting for readiness (max 20s)...'
    $ready = $false
    for ($i = 0; $i -lt 40; $i++) {
        Start-Sleep -Milliseconds 500
        $ok = 0
        foreach ($s in $stages) {
            try {
                $r = Invoke-WebRequest -Uri "http://127.0.0.1:$($s.Port)/health" -TimeoutSec 2 -UseBasicParsing
                if ($r.StatusCode -eq 200) { $ok++ }
            } catch { }
        }
        if ($ok -eq $stages.Count) { $ready = $true; break }
    }
    if (-not $ready) {
        Write-Host 'NOT READY. Service logs:'
        Get-ChildItem $logDir -Filter '*.log' | ForEach-Object {
            Write-Host "--- $($_.Name) ---"
            Get-Content $_.FullName -Tail 20 -Encoding UTF8
        }
        exit 1
    }
    Write-Host 'Both services are ready.'
    Write-Host ''

    Write-Host ''
    Write-Host 'Service process working sets BEFORE the run:'
    foreach ($p in $procs) {
        try {
            $live = Get-Process -Id $p.Id -ErrorAction Stop
            Write-Host ("  pid={0,-7} workingSet={1,9:N1} MB  private={2,9:N1} MB" -f `
                $live.Id, ($live.WorkingSet64 / 1MB), ($live.PrivateMemorySize64 / 1MB))
        } catch { }
    }
    Write-Host ''

    $env:PYTHONPATH = $contracts
    if ($ScaleMb -gt 0) {
        $checkerArgs = @('scripts\check_extreme_scale.py', '--max-mb', "$ScaleMb")
    } else {
        $checkerArgs = @('scripts\check_long_document_stress.py', '--max-md-bytes', "$MaxMdBytes")
    }
    # Expose the service PIDs so the checker can read their peak working set.
    if ($procs.Count -ge 2) {
        $env:STRESS_FILTER_PID = "$($procs[0].Id)"
        $env:STRESS_CHUNK_PID = "$($procs[1].Id)"
    }

    Push-Location $root
    Write-Host ("Running: {0} {1}" -f $python, ($checkerArgs -join ' '))
    & $python @checkerArgs
    $code = $LASTEXITCODE
    Pop-Location

    Write-Host ''
    Write-Host 'Service process working sets AFTER the run:'
    foreach ($p in $procs) {
        try {
            $live = Get-Process -Id $p.Id -ErrorAction Stop
            Write-Host ("  pid={0,-7} workingSet={1,9:N1} MB  private={2,9:N1} MB" -f `
                $live.Id, ($live.WorkingSet64 / 1MB), ($live.PrivateMemorySize64 / 1MB))
        } catch { }
    }
}
finally {
    Write-Host ''
    Write-Host 'Stopping service processes...'
    foreach ($p in $procs) {
        try { if (-not $p.HasExited) { Stop-Process -Id $p.Id -Force } } catch { }
    }
    Write-Host ("Log directory: {0}" -f $logDir)
}

if ($code -ne 0) {
    Write-Host 'STRESS TEST found rejections or truncation (see output above).'
    Write-Host 'stderr logs (tail):'
    Get-ChildItem $logDir -Filter '*.err.log' | ForEach-Object {
        Write-Host "--- $($_.Name) ---"
        Get-Content $_.FullName -Tail 15 -Encoding UTF8
    }
    exit 1
}
Write-Host 'STRESS TEST PASSED'
exit 0
