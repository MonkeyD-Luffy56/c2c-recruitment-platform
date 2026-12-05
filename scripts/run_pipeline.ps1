# Runs the pipeline unattended (for Windows Task Scheduler) and appends the output to logs\pipeline_runs.log.
#
#   Drafts only (default):          powershell -NoProfile -ExecutionPolicy Bypass -File scripts\run_pipeline.ps1
#   Also send APPROVED emails:      ... -File scripts\run_pipeline.ps1 -SendApproved
#
# Nothing is ever approved automatically. -SendApproved only sends emails and follow-ups that you
# approved yourself with `outreach review` / `followups review`.
param([switch]$SendApproved)

$project = Split-Path -Parent $PSScriptRoot
Set-Location -Path $project
$env:PYTHONIOENCODING = "utf-8"
New-Item -ItemType Directory -Force -Path "logs" | Out-Null
$log = Join-Path $project "logs\pipeline_runs.log"

$cmd = @("main.py", "pipeline", "run")
if ($SendApproved) { $cmd += @("--send-approved", "--yes") }

"===== $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss') :: python $($cmd -join ' ') =====" | Out-File $log -Append -Encoding utf8
$output = & "$project\.venv\Scripts\python.exe" @cmd 2>&1 | ForEach-Object { "$_" }
$code = $LASTEXITCODE
$output | Out-File $log -Append -Encoding utf8
"exit code: $code`n" | Out-File $log -Append -Encoding utf8
exit $code
