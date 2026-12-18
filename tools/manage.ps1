param(
  [Parameter(Mandatory=$true)]
  [ValidateSet('up','mock-up','health','seed','test','eval','load','down','clean','chat')]
  [string]$Action,
  [string]$Config = 'baseline',
  [int]$Concurrency = 4,
  [int]$Runs = 2,
  [string]$Split = 'eval'
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Push-Location $Root
try {
  switch ($Action) {
    'up' { docker compose up --build -d }
    'mock-up' { docker compose -f docker-compose.yml -f docker-compose.mock.yml up --build -d }
    'health' {
      $AppAddress = docker compose port app 8000
      if (-not $AppAddress) { throw 'Could not resolve the published app port. Is the app container running?' }
      Invoke-RestMethod "http://$AppAddress/health" | ConvertTo-Json -Depth 8
    }
    'seed' { docker compose run --rm app python tools/seed.py }
    'test' {
      docker compose run --rm `
        -v "${Root}\src:/app/src:ro" `
        -v "${Root}\data:/app/data:ro" `
        -v "${Root}\configs:/app/configs:ro" `
        -v "${Root}\tools:/app/tools:ro" `
        -v "${Root}\tests:/app/tests:ro" `
        app python -m pytest -q
    }
    'eval' {
      docker compose run --rm `
        -v "${Root}\data:/app/data:ro" `
        -v "${Root}\tools:/app/tools:ro" `
        -e "CONFIG_NAME=$Config" app python tools/eval.py `
        --split $Split --runs $Runs --configs $Config
    }
    'load' { docker compose run --rm -e "CONFIG_NAME=$Config" app python tools/load.py --concurrency $Concurrency --requests 30 }
    'down' { docker compose down }
    'clean' {
      Write-Warning 'This removes only NimbusDesk project volumes (Postgres, Qdrant and domain API data).'
      $confirm = Read-Host 'Type CLEAN to continue'
      if ($confirm -ceq 'CLEAN') { docker compose down -v }
    }
    'chat' { docker compose run --rm app python tools/chat.py }
  }
} finally {
  Pop-Location
}
