[CmdletBinding()]
param(
    [string] $RuntimePath = (Join-Path $env:USERPROFILE '.doc-index-runtime'),
    [switch] $WithMcp
)

$ErrorActionPreference = 'Stop'
$requirements = Join-Path (Split-Path $PSScriptRoot -Parent) 'requirements.txt'
$runtimePython = Join-Path $RuntimePath 'Scripts\python.exe'

if (-not (Test-Path -LiteralPath $runtimePython)) {
    $python = Get-Command py -ErrorAction SilentlyContinue
    if ($python) {
        & $python.Source -3.12 -m venv $RuntimePath
        if ($LASTEXITCODE -ne 0) { throw "Creating runtime failed (exit $LASTEXITCODE)." }
    }
    else {
        $python = Get-Command python -ErrorAction Stop
        & $python.Source -m venv $RuntimePath
        if ($LASTEXITCODE -ne 0) { throw "Creating runtime failed (exit $LASTEXITCODE)." }
    }
}

& $runtimePython -m pip install --disable-pip-version-check -r $requirements
if ($LASTEXITCODE -ne 0) { throw "Installing dependencies failed (exit $LASTEXITCODE)." }
if ($WithMcp) {
    $mcpRequirements = Join-Path (Split-Path $PSScriptRoot -Parent) 'requirements-mcp.txt'
    & $runtimePython -m pip install --disable-pip-version-check -r $mcpRequirements
    if ($LASTEXITCODE -ne 0) { throw "Installing MCP failed (exit $LASTEXITCODE)." }
}
$doclingTools = Join-Path $RuntimePath 'Scripts\docling-tools.exe'
$modelRoot = Join-Path $RuntimePath 'models'
& $doclingTools models download layout tableformer rapidocr `
    --rapidocr-backend-lang onnxruntime:cyrillic --output-dir $modelRoot
if ($LASTEXITCODE -ne 0) { throw "Downloading document models failed (exit $LASTEXITCODE)." }

$embeddingCache = Join-Path $modelRoot 'embeddings'
$previousPrefetchCache = $env:DOC_INDEX_PREFETCH_CACHE
try {
    $env:DOC_INDEX_PREFETCH_CACHE = $embeddingCache
    $prefetch = "import os; from sentence_transformers import SentenceTransformer; SentenceTransformer('intfloat/multilingual-e5-small', cache_folder=os.environ['DOC_INDEX_PREFETCH_CACHE'], device='cpu')"
    & $runtimePython -c $prefetch
    if ($LASTEXITCODE -ne 0) { throw "Downloading embedding model failed (exit $LASTEXITCODE)." }
}
finally {
    $env:DOC_INDEX_PREFETCH_CACHE = $previousPrefetchCache
}
& $runtimePython -m pip check
if ($LASTEXITCODE -ne 0) { throw "Runtime dependency verification failed (exit $LASTEXITCODE)." }

Write-Output "DocIndex runtime ready: $runtimePython"
