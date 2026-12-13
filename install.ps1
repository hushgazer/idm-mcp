param([string]$Python = 'python')
$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT') { throw 'IDM MCP requires Windows.' }
$projectDirectory = $PSScriptRoot
& $Python -m venv (Join-Path $projectDirectory '.venv')
if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 or newer is required.' }
$runtime = Join-Path $projectDirectory '.venv\Scripts\python.exe'
& $runtime -m pip install -r (Join-Path $projectDirectory 'requirements.txt')
if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
Push-Location $projectDirectory
try {
    & $runtime -c 'from engine import find_idm; find_idm()'
    if ($LASTEXITCODE -ne 0) { throw 'Install Internet Download Manager first, or set IDM_EXE.' }
} finally { Pop-Location }
$claudeCommand = Get-Command claude -ErrorAction Stop
& $claudeCommand.Source mcp add --scope user idm -- $runtime (Join-Path $projectDirectory 'server.py')
if ($LASTEXITCODE -ne 0) { throw 'Could not register the MCP. Check whether an idm entry already exists.' }
Write-Host 'IDM MCP installed. No downloads were started.'
