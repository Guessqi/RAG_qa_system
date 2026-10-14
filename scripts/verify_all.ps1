# One-shot offline verification for the whole project.
#
#   powershell -ExecutionPolicy Bypass -File scripts\verify_all.ps1
#
# No fastapi / redis / external service needed.
#
# NOTE: this file is intentionally ASCII-ONLY.
# Windows PowerShell 5.1 reads a BOM-less .ps1 as ANSI, so any non-ASCII text
# here turns into mojibake and breaks parsing ("Missing closing ')'").
# Editing tools may strip the UTF-8 BOM, so ASCII-only is the robust choice.
# Human-readable (Chinese) output is produced by the Python scripts instead.
#
# Also: the DSH exec sandbox rejects piping a native program's output into
# Select-Object, so run python without a pipe.

$ErrorActionPreference = 'Continue'
$env:PYTHONIOENCODING = 'utf-8'

$root = Split-Path -Parent $PSScriptRoot
$python = 'D:\CompilePackage\conda\python.exe'
if (-not (Test-Path $python)) { $python = 'python' }

$contracts = Join-Path $root 'packages\ingest_contracts\src'
$results = @()

# ---- 0. compile every .py (includes the verbatim-copied parse service) ----
Write-Host ''
Write-Host ('=' * 72)
Write-Host '== [0] compileall (all .py)'
Write-Host ('=' * 72)
& $python -m compileall -q (Join-Path $root 'packages') (Join-Path $root 'services') (Join-Path $root 'scripts') (Join-Path $root 'tests')
$compileCode = $LASTEXITCODE
if ($compileCode -eq 0) {
    Write-Host 'OK: all .py compiled'
    $results += [pscustomobject]@{ Check = 'compileall'; Result = 'PASS' }
} else {
    Write-Host "FAIL: compileall exit=$compileCode"
    $results += [pscustomobject]@{ Check = 'compileall'; Result = "FAIL(exit=$compileCode)" }
}
Get-ChildItem $root -Recurse -Directory -Filter '__pycache__' -Force -ErrorAction SilentlyContinue |
    Where-Object { $_.FullName -notmatch '\\\.venv\\' } |
    Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

# ---- 1. per-service selfcheck ----
$targets = @(
    @{ Name = 'orchestrator';   Path = 'services\orchestrator' },
    @{ Name = 'filter-service'; Path = 'services\filter-service' },
    @{ Name = 'chunk-service';  Path = 'services\chunk-service' },
    @{ Name = 'embed-service';  Path = 'services\embed-service' }
)

foreach ($t in $targets) {
    $svcDir = Join-Path $root $t.Path
    $check = Join-Path $svcDir 'tests\selfcheck.py'
    Write-Host ''
    Write-Host ('=' * 72)
    Write-Host ("== [1] {0} selfcheck" -f $t.Name)
    Write-Host ('=' * 72)

    if (-not (Test-Path $check)) {
        Write-Host 'SKIP: tests\selfcheck.py not found'
        $results += [pscustomobject]@{ Check = $t.Name; Result = 'SKIP' }
        continue
    }

    $env:PYTHONPATH = "$contracts;$svcDir"
    Push-Location $svcDir
    & $python -m tests.selfcheck
    $code = $LASTEXITCODE
    Pop-Location

    if ($code -eq 0) {
        $results += [pscustomobject]@{ Check = $t.Name; Result = 'PASS' }
    } else {
        $results += [pscustomobject]@{ Check = $t.Name; Result = "FAIL(exit=$code)" }
    }
}

# ---- 2. shared contracts ----
$contractTest = Join-Path $root 'tests\test_contracts.py'
if (Test-Path $contractTest) {
    Write-Host ''
    Write-Host ('=' * 72)
    Write-Host '== [2] ingest-contracts'
    Write-Host ('=' * 72)
    $env:PYTHONPATH = $contracts
    Push-Location $root
    & $python tests\test_contracts.py
    $code = $LASTEXITCODE
    Pop-Location
    if ($code -eq 0) { $results += [pscustomobject]@{ Check = 'ingest-contracts'; Result = 'PASS' } }
    else { $results += [pscustomobject]@{ Check = 'ingest-contracts'; Result = "FAIL(exit=$code)" } }
}

# ---- 3. real-socket smoke against stdlib stage stubs ----
$stub = Join-Path $root 'scripts\dev_stub_services.py'
if (Test-Path $stub) {
    Write-Host ''
    Write-Host ('=' * 72)
    Write-Host '== [3] smoke test (real sockets, fake stage logic)'
    Write-Host ('=' * 72)
    $env:PYTHONPATH = "$contracts;$(Join-Path $root 'services\orchestrator')"
    Push-Location $root
    & $python scripts\dev_stub_services.py --smoke
    $code = $LASTEXITCODE
    Pop-Location
    if ($code -eq 0) { $results += [pscustomobject]@{ Check = 'smoke(fake logic)'; Result = 'PASS' } }
    else { $results += [pscustomobject]@{ Check = 'smoke(fake logic)'; Result = "FAIL(exit=$code)" } }
}

# ---- 4. chunk_identity differential check vs the source repo ----
$parity = Join-Path $root 'scripts\check_identity_parity.py'
$chunkSvc = Join-Path $root 'services\chunk-service'
if ((Test-Path $parity) -and (Test-Path (Join-Path $chunkSvc 'app\domain\identity.py'))) {
    Write-Host ''
    Write-Host ('=' * 72)
    Write-Host '== [4] chunk_identity differential (vs source repo)'
    Write-Host ('=' * 72)
    $env:PYTHONPATH = "$contracts;$chunkSvc"
    Push-Location $root
    & $python scripts\check_identity_parity.py
    $code = $LASTEXITCODE
    Pop-Location
    if ($code -eq 0) { $results += [pscustomobject]@{ Check = 'chunk_identity diff'; Result = 'PASS' } }
    else { $results += [pscustomobject]@{ Check = 'chunk_identity diff'; Result = "FAIL(exit=$code)" } }
} else {
    Write-Host ''
    Write-Host 'SKIP: chunk_identity differential (chunk-service not ready)'
    $results += [pscustomobject]@{ Check = 'chunk_identity diff'; Result = 'SKIP' }
}

# ---- 5. chunk-service behavior cross-check ----
$behavior = Join-Path $root 'scripts\check_chunk_behavior.py'
if ((Test-Path $behavior) -and (Test-Path (Join-Path $chunkSvc 'app\domain\service.py'))) {
    Write-Host ''
    Write-Host ('=' * 72)
    Write-Host '== [5] chunk-service behavior cross-check'
    Write-Host ('=' * 72)
    $env:PYTHONPATH = "$contracts;$chunkSvc"
    Push-Location $root
    & $python scripts\check_chunk_behavior.py
    $code = $LASTEXITCODE
    Pop-Location
    if ($code -eq 0) { $results += [pscustomobject]@{ Check = 'chunk behavior'; Result = 'PASS' } }
    else { $results += [pscustomobject]@{ Check = 'chunk behavior'; Result = "FAIL(exit=$code)" } }
}

# ---- 6. .env.example variable-name check ----
$envCheck = Join-Path $root 'scripts\check_env_example.py'
if (Test-Path $envCheck) {
    Write-Host ''
    Write-Host ('=' * 72)
    Write-Host '== [6] .env.example variable-name check'
    Write-Host ('=' * 72)
    Push-Location $root
    & $python scripts\check_env_example.py
    $code = $LASTEXITCODE
    Pop-Location
    if ($code -eq 0) { $results += [pscustomobject]@{ Check = '.env.example'; Result = 'PASS' } }
    else { $results += [pscustomobject]@{ Check = '.env.example'; Result = "FAIL(exit=$code)" } }
}

# ---- 7. source-repo drift (INFORMATIONAL: not counted as a failure) ----
# The snapshot under services/parse-service was copied at a point in time; the
# live source repo keeps moving. Drift explains why the differential-vs-source
# checks (filter-service G-group, chunk-service reference comparison) turn red.
$snapshot = Join-Path $root 'scripts\check_source_snapshot.py'
if (Test-Path $snapshot) {
    Write-Host ''
    Write-Host ('=' * 72)
    Write-Host '== [7] source-repo drift (informational only)'
    Write-Host ('=' * 72)
    $env:PYTHONPATH = $contracts
    Push-Location $root
    & $python scripts\check_source_snapshot.py
    Pop-Location
    Write-Host 'NOTE: drift here is expected if the source repo was edited after the'
    Write-Host '      snapshot was taken; it is NOT a failure of this project.'
    $results += [pscustomobject]@{ Check = 'source drift (info)'; Result = 'INFO' }
}

# ---- summary ----
Write-Host ''
Write-Host ('=' * 72)
Write-Host '== SUMMARY'
Write-Host ('=' * 72)
$results | Format-Table -AutoSize

$failed = @($results | Where-Object { $_.Result -notlike 'PASS*' -and $_.Result -ne 'SKIP' -and $_.Result -ne 'INFO' })
if ($failed.Count -gt 0) {
    Write-Host ("{0} check(s) FAILED" -f $failed.Count)
    exit 1
}
Write-Host 'ALL PASS'
Write-Host ''
Write-Host 'For the full-pipeline e2e against the four REAL services:'
Write-Host '  powershell -ExecutionPolicy Bypass -File scripts\run_e2e.ps1'
exit 0
