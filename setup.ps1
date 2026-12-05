# One-time setup for Windows (PowerShell). Run from the project folder:
#   powershell -ExecutionPolicy Bypass -File .\setup.ps1
# Safe to run again: existing .venv, .env and data are kept.
$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

function Find-Python {
    foreach ($v in @("3.14", "3.13", "3.12", "3.11")) {
        try { & py "-$v" -c "import sys" 2>$null; if ($LASTEXITCODE -eq 0) { return @("py", "-$v") } } catch {}
    }
    try {
        $ver = & python -c "import sys; print(sys.version_info[:2] >= (3, 11))" 2>$null
        if ($ver -eq "True") { return @("python") }
    } catch {}
    throw "Python 3.11 or newer was not found. Install it from https://www.python.org/downloads/ and re-run."
}

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    $py = Find-Python
    Write-Host "Creating virtual environment with $($py -join ' ')..."
    if ($py.Count -gt 1) { & $py[0] $py[1] -m venv .venv } else { & $py[0] -m venv .venv }
}
$venvPy = ".\.venv\Scripts\python.exe"

Write-Host "Installing packages (this can take a few minutes)..."
& $venvPy -m pip install --upgrade pip --quiet
& $venvPy -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "pip install failed" }

Write-Host "Installing the Chromium build used by Playwright (for --render page fetches)..."
& $venvPy -m playwright install chromium

if (-not (Test-Path ".env")) {
    Copy-Item ".env.example" ".env"
    Write-Host "Created .env from .env.example - edit it before drafting emails."
}

& $venvPy main.py init
& $venvPy main.py config-check

Write-Host ""
Write-Host "Setup complete. Next steps:"
Write-Host "  .\.venv\Scripts\Activate.ps1"
Write-Host "  python main.py seed            # optional: sample candidates, resumes and jobs"
Write-Host "  python main.py                 # interactive menu"
