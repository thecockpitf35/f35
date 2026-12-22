# Windows PowerShell entry point for Phase 1B (read-only empirical evidence suite)
# Usage:
#   .\research\phase1b\run_phase1b.ps1
#   .\research\phase1b\run_phase1b.ps1 -DbPath "aviator_data.db"
#   .\research\phase1b\run_phase1b.ps1 -JsonlPath "round_data\all_rounds.jsonl"
#   .\research\phase1b\run_phase1b.ps1 -Seed 20261222

param(
    [string]$DbPath = "",
    [string]$JsonlPath = "",
    [string]$OutDir = "research\phase1b\output",
    [int]$Seed = 20261222,
    [switch]$RunTests
)

$ErrorActionPreference = "Stop"

$Py = if (Test-Path ".\.venv\Scripts\python.exe") { ".\.venv\Scripts\python.exe" } else { "python" }

if ($RunTests) {
    Write-Host "[Phase 1B] Running unit tests..."
    & $Py -m unittest research.phase1b.test_phase1b -v
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

$ArgsList = @("research\phase1b\run_phase1b.py", "--out-dir", $OutDir, "--seed", "$Seed")
if ($DbPath -ne "") { $ArgsList += @("--db", $DbPath) }
if ($JsonlPath -ne "") { $ArgsList += @("--jsonl", $JsonlPath) }

Write-Host "[Phase 1B] Running: $Py $($ArgsList -join ' ')"
& $Py @ArgsList
exit $LASTEXITCODE
