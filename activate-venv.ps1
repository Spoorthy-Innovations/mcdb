# Prepend this project's venv so `python` uses myenv (no execution-policy Activate.ps1 needed).
$venvScripts = Join-Path $PSScriptRoot "myenv\Scripts"
if (-not (Test-Path (Join-Path $venvScripts "python.exe"))) {
    Write-Error "venv not found at $venvScripts. Create it with: python -m venv myenv"
    return
}
$env:VIRTUAL_ENV = Join-Path $PSScriptRoot "myenv"
$env:Path = "$venvScripts;" + $env:Path
Write-Host "venv active: python -> $((Get-Command python).Source)"
