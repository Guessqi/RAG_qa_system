# One-shot full-pipeline e2e: start the four services, run the orchestrator,
# then clean up.
#
#   powershell -ExecutionPolicy Bypass -File scripts\run_e2e.ps1
#
# Each stage runs in its own process with its own PYTHONPATH (so the `app`
# package name does not clash), over real HTTP sockets.
# Only the parse stage is a stub: the real parse service needs Python >= 3.14
# plus the `unstructured` stack plus remote OCR/VLM, none of which are
# available on this machine. The stub's response is field-for-field identical
# to the real service's.
#
# NOTE: ASCII-ONLY on purpose. Windows PowerShell 5.1 reads a BOM-less .ps1 as
# ANSI, and editing tools may strip the UTF-8 BOM, so non-ASCII here is fragile.

$ErrorActionPreference = 'Stop'
$env:PYTHONIOENCODING = 'utf-8'

$root = Split-Path -Parent $PSScriptRoot
$python = 'D:\CompilePackage\conda\python.exe'
if (-not (Test-Path $python)) { $python = 'python' }
$contracts = Join-Path $root 'packages\ingest_contracts\src'
$logDir = Join-Path $root '.e2e-logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$stages = @(
    @{ Name = 'parse-stub'; Port = 18998; Path = $contracts; Env = @{} },
    @{ Name = 'filter';     Port = 18002; Path = "$contracts;$(Join-Path $root 'services\filter-service')"; Env = @{} },
    @{ Name = 'chunk';      Port = 18003; Path = "$contracts;$(Join-Path $root 'services\chunk-service')";  Env = @{} },
    @{ Name = 'embed';      Port = 18004; Path = "$contracts;$(Join-Path $root 'services\embed-service')";  Env = @{ INGEST_EMBED_BACKEND = 'stub' } }
)

$procs = @()
$code = 1
try {
    Write-Host ('=' * 72)
    Write-Host 'Starting the four service processes'
    Write-Host ('=' * 72)
    foreach ($s in $stages) {
        $env:PYTHONPATH = $s.Path
        foreach ($k in $s.Env.Keys) { Set-Item -Path "env:$k" -Value $s.Env[$k] }
        $log = Join-Path $logDir ("{0}.log" -f $s.Name)
        $proc = Start-Process -FilePath $python `
            -ArgumentList @('scripts\serve_stage.py', '--stage', $s.Name, '--port', "$($s.Port)") `
            -WorkingDirectory $root -PassThru -NoNewWindow `
            -RedirectStandardOutput $log -RedirectStandardError (Join-Path $logDir ("{0}.err.log" -f $s.Name))
        $procs += $proc
        Write-Host ("  {0,-11} pid={1,-7} http://127.0.0.1:{2}" -f $s.Name, $proc.Id, $s.Port)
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
            Get-Content $_.FullName -Tail 15
        }
        exit 1
    }
    Write-Host 'All four services are ready.'
    Write-Host ''

    $env:PYTHONPATH = "$contracts;$(Join-Path $root 'services\orchestrator')"
    Push-Location $root
    & $python scripts\e2e_pipeline.py
    $code = $LASTEXITCODE
    Pop-Location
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
    Write-Host 'E2E FAILED. stderr logs:'
    Get-ChildItem $logDir -Filter '*.err.log' | ForEach-Object {
        Write-Host "--- $($_.Name) ---"
        Get-Content $_.FullName -Tail 30
    }
    exit 1
}
Write-Host 'E2E PASSED'
exit 0
