$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $false
$failed = @()
$first = $true

"## Performance against $env:BASE_SHA" >> $env:GITHUB_STEP_SUMMARY
"Ratios are PR time divided by base time. Lower is faster. Backend changes and ratios above 1.15 fail." >> $env:GITHUB_STEP_SUMMARY

foreach ($gate in 'routing_check', 'regression_gate') {
    foreach ($regime in 'cold', 'steady') {
        if (!$first) { Start-Sleep -Seconds 60 }
        $first = $false
        $name = "$gate ($regime)"
        $arguments = @("tests/benchmarks/$gate.py", '--regime', $regime)
        if ($gate -eq 'routing_check') {
            $arguments += @('--reps', '7')
        } else {
            $arguments += @('--baseline', $env:BASE_SHA, '--pairs', '2', '--reps', '2')
        }
        Write-Host "::group::$name"
        python -B -u @arguments | Tee-Object -Variable lines | Out-Host
        $code = $LASTEXITCODE
        Write-Host '::endgroup::'
        $status = switch ($code) {
            0 { 'Passed' }
            2 { 'Inconclusive' }
            default { 'Failed' }
        }
        "### $name - $status" >> $env:GITHUB_STEP_SUMMARY
        if ($code) { $failed += $name }
        if ($code -eq 2 -or $lines -match 'UNUSABLE RUN') {
            "Discard this run. See the log for measurement quality details." >> $env:GITHUB_STEP_SUMMARY
        } else {
            $lines | Where-Object { $_ -match '^\|' } | Add-Content -LiteralPath $env:GITHUB_STEP_SUMMARY
        }
        "" >> $env:GITHUB_STEP_SUMMARY
    }
}

if ($failed.Count) { throw "Performance checks did not pass: $($failed -join ', ')" }
