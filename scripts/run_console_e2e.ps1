# One-shot end-to-end check for the ingest console:
#   start console-service -> run scripts\e2e_console.py -> stop it.
#
#   powershell -ExecutionPolicy Bypass -File scripts\run_console_e2e.ps1
#
# ASCII-ONLY on purpose (Windows PowerShell 5.1 reads BOM-less .ps1 as ANSI;
# non-ASCII bytes here turn into mojibake that breaks brace parsing).
# Do NOT pipe native output into Select-Object or use 2>&1 (sandbox denies it).

param(
    [int]$Port = 10010
)

$ErrorActionPreference = 'Stop'
$env:PYTHONIOENCODING = 'utf-8'

$root = Split-Path -Parent $PSScriptRoot
$python = 'D:\CompilePackage\conda\python.exe'
if (-not (Test-Path $python)) { $python = 'python' }
$contracts = Join-Path $root 'packages\ingest_contracts\src'
$logDir = Join-Path $root '.console\logs'
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

$consoleLog = Join-Path $logDir 'console-service.log'
$errLog = Join-Path $logDir 'console-service.err.log'
$proc = $null
$code = 1

try {
    Write-Host ('=' * 72)
    Write-Host "Starting console-service on port $Port"
    Write-Host ('=' * 72)
    $env:PYTHONPATH = "$contracts;$(Join-Path $root 'services\console-service')"
    $proc = Start-Process -FilePath $python `
        -ArgumentList @('-m', 'app.server', '--port', "$Port") `
        -WorkingDirectory (Join-Path $root 'services\console-service') -PassThru -NoNewWindow `
        -RedirectStandardOutput $consoleLog -RedirectStandardError $errLog
    Write-Host ("  pid={0}  http://127.0.0.1:{1}" -f $proc.Id, $Port)

    Write-Host 'Waiting for readiness (max 30s)...'
    $ready = $false
    for ($i = 0; $i -lt 60; $i++) {
        Start-Sleep -Milliseconds 500
        try {
            # /health probes four services; give it room (it is cached server-side,
            # so only the first call can be slow).
            $r = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/health" -TimeoutSec 15 -UseBasicParsing
            if ($r.StatusCode -eq 200) { $ready = $true; break }
        } catch { }
    }
    if (-not $ready) {
        Write-Host 'NOT READY. Log tail:'
        Get-Content $consoleLog -Tail 40 -Encoding UTF8 -ErrorAction SilentlyContinue
        Get-Content $errLog -Tail 40 -Encoding UTF8 -ErrorAction SilentlyContinue
        exit 1
    }
    Write-Host 'console-service is ready.'
    Write-Host ''

    $env:PYTHONPATH = $contracts
    Push-Location $root
    & $python scripts\e2e_console.py
    $code = $LASTEXITCODE
    Pop-Location

    Write-Host ''
    Write-Host '--- console-service log tail ---'
    Get-Content $consoleLog -Tail 15 -Encoding UTF8 -ErrorAction SilentlyContinue
}
finally {
    Write-Host ''
    Write-Host 'Stopping console-service...'
    if ($proc -and -not $proc.HasExited) { Stop-Process -Id $proc.Id -Force }
    # The console stops the services it spawned on exit; this is a safety net
    # for the case where it was killed before it could clean up.
    foreach ($p in @(10002, 10003, 10004)) {
        $conn = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue
        foreach ($c in $conn) {
            try {
                $owner = Get-Process -Id $c.OwningProcess -ErrorAction Stop
                if ($owner.ProcessName -like 'python*') {
                    Write-Host ("  cleanup: kill pid {0} on port {1}" -f $owner.Id, $p)
                    Stop-Process -Id $owner.Id -Force
                }
            } catch { }
        }
    }
}

if ($code -ne 0) {
    Write-Host 'CONSOLE E2E FAILED'
    exit 1
}
Write-Host 'CONSOLE E2E PASSED'
exit 0
