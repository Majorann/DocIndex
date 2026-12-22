[CmdletBinding()]
param(
    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]] $DocIndexArgs
)

$ErrorActionPreference = 'Stop'
$scriptPath = Join-Path $PSScriptRoot 'doc_index.py'
$candidates = @()

if ($env:DOC_INDEX_PYTHON) {
    $candidates += $env:DOC_INDEX_PYTHON
}

if ($env:USERPROFILE) {
    $candidates += (Join-Path $env:USERPROFILE '.doc-index-runtime\Scripts\python.exe')
}

$pythonCommand = Get-Command python -ErrorAction SilentlyContinue
if ($pythonCommand) {
    $candidates += $pythonCommand.Source
}

$python = $candidates | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
if (-not $python) {
    throw 'No Python runtime found. Set DOC_INDEX_PYTHON to a Python 3.12+ executable.'
}

& $python $scriptPath @DocIndexArgs
exit $LASTEXITCODE
