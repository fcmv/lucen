param([switch]$BenchmarksOnly, [string]$Baseline = 'origin/main')

$ErrorActionPreference = 'Stop'
$repoPath = Split-Path -Parent $PSScriptRoot
$pythonPath = (Get-Command python -ErrorAction Stop).Source
$logDirectory = Join-Path ([System.IO.Path]::GetTempPath()) (
    'parallax-checks-' + (Get-Date -Format 'yyyyMMdd-HHmmss')
)
New-Item -ItemType Directory -Path $logDirectory | Out-Null
$pasteFile = Join-Path $logDirectory 'paste-results.txt'
$results = [ordered]@{}
$oldPythonPath = $env:PYTHONPATH
$oldBytecodeSetting = $env:PYTHONDONTWRITEBYTECODE

function Invoke-Check {
    param([string]$Name, [string[]]$Arguments)

    $logFile = Join-Path $logDirectory ($Name + '.log')
    $heading = "`n=== $Name ==="
    Write-Host $heading
    Add-Content -LiteralPath $pasteFile -Value $heading
    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $pythonPath -B -u @Arguments 2>&1 |
            ForEach-Object { $_.ToString() } |
            Tee-Object -FilePath $logFile |
            Where-Object { $_ -notmatch '^lucen fallback:' } |
            ForEach-Object {
                Write-Host $_
                Add-Content -LiteralPath $pasteFile -Value $_
            }
        $code = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previousPreference
    }
    $results[$Name] = $code
    Write-Host "exit=$code"
    Add-Content -LiteralPath $pasteFile -Value "exit=$code"
}

function Wait-ForCoolMachine {
    Read-Host 'Let the machine cool and leave other work idle. Press Enter for the next benchmark' |
        Out-Null
}

Push-Location -LiteralPath $repoPath
try {
    $env:PYTHONPATH = $repoPath
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $branch = git --no-optional-locks branch --show-current
    if ($LASTEXITCODE -ne 0 -or $branch -ne 'measured-thread-scaling') {
        throw 'Run this from the measured-thread-scaling checkout.'
    }
    git --no-optional-locks merge-base --is-ancestor 8466163 HEAD
    if ($LASTEXITCODE -ne 0) {
        throw 'This checkout does not contain the benchmark isolation commit 8466163.'
    }
    $baselineCommit = git --no-optional-locks rev-parse --verify $Baseline
    if ($LASTEXITCODE -ne 0) {
        throw "The local baseline reference is unavailable: $Baseline"
    }
    @(
        'Parallax benchmark and quality checks'
        "Started: $(Get-Date -Format o)"
        "Repository: $repoPath"
        "Baseline: $baselineCommit"
        (git --no-optional-locks log -1 --format='%h %s')
        (git --no-optional-locks status --short)
    ) | Tee-Object -FilePath $pasteFile | ForEach-Object { Write-Host $_ }

    $preflight = @'
import sys
from pathlib import Path
import lucen
from lucen.execution import _accel
assert Path(lucen.__file__).resolve() == Path('lucen/__init__.py').resolve()
print('Python:', sys.version.split()[0])
print('Lucen:', lucen.__file__)
print('Native accelerator:', _accel.ACCELERATED)
'@
    Invoke-Check 'preflight' @('-c', $preflight)
    if ($results['preflight'] -ne 0) {
        throw 'Python preflight failed.'
    }

    Invoke-Check 'routing-cold' @(
        'tests/benchmarks/routing_check.py', '--regime', 'cold', '--reps', '7'
    )
    Wait-ForCoolMachine
    Invoke-Check 'routing-steady' @(
        'tests/benchmarks/routing_check.py', '--regime', 'steady', '--reps', '7'
    )
    Wait-ForCoolMachine
    Invoke-Check 'regression-cold' @(
        'tests/benchmarks/regression_gate.py', '--baseline', $baselineCommit,
        '--regime', 'cold', '--pairs', '2', '--reps', '2'
    )
    Wait-ForCoolMachine
    Invoke-Check 'regression-steady' @(
        'tests/benchmarks/regression_gate.py', '--baseline', $baselineCommit,
        '--regime', 'steady', '--pairs', '2', '--reps', '2'
    )

    if (-not $BenchmarksOnly) {
        Invoke-Check 'tests-and-coverage' @(
            '-m', 'pytest', '-q', '-m', 'not perf', '--cov=lucen', '--cov-report=term',
            ('--cov-report=json:' + (Join-Path $logDirectory 'coverage.json'))
        )
        Invoke-Check 'lint' @('-m', 'ruff', 'check', 'lucen', 'tests')
        Invoke-Check 'format' @('-m', 'ruff', 'format', '--check', 'lucen', 'tests')
        Invoke-Check 'types' @('-m', 'mypy')
    }

    $summary = @("`n=== Exit codes ===") + @(
        $results.GetEnumerator() | ForEach-Object { "$($_.Key): $($_.Value)" }
    )
    $summary | ForEach-Object { Write-Host $_ }
    Add-Content -LiteralPath $pasteFile -Value $summary
    Write-Host "`nPaste the contents of: $pasteFile"
    Write-Host "Full logs: $logDirectory"
}
finally {
    $env:PYTHONPATH = $oldPythonPath
    $env:PYTHONDONTWRITEBYTECODE = $oldBytecodeSetting
    Pop-Location
}
