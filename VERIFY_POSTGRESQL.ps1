$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
if (-not (Test-Path '.env')) {
    throw 'Create .env from .env.example and set the two different passwords first.'
}
Set-Location (Join-Path $PSScriptRoot 'app')
$python = '.\.venv\Scripts\python.exe'
if (-not (Test-Path $python)) {
    py -3 -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Could not create Python venv' }
}
& $python -m pip install -r requirements.txt -r requirements-dev.txt 'psycopg[binary]'
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed' }
& $python setup_postgresql.py --install --check --acceptance
if ($LASTEXITCODE -ne 0) { throw 'PostgreSQL setup or acceptance failed; check .env and server availability' }
$oldFlag = $env:BCHKV_LIVE_PG_TEST
try {
    $env:BCHKV_LIVE_PG_TEST = '1'
    & $python -m pytest -v -s ../tests 2>&1 | Tee-Object -FilePath postgresql_acceptance.log
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) { throw 'Regression or PostgreSQL checks failed. See app/postgresql_acceptance.log' }
    Write-Host 'PASS: regression and PostgreSQL live checks. Log: app/postgresql_acceptance.log'
} finally {
    if ($null -eq $oldFlag) { Remove-Item Env:BCHKV_LIVE_PG_TEST -ErrorAction SilentlyContinue }
    else { $env:BCHKV_LIVE_PG_TEST = $oldFlag }
}
