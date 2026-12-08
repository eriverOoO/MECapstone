# Run this standalone camera tool using a local venv or the existing PC runtime.
$localPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
$bundledPython = Join-Path $env:USERPROFILE '.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe'
$workspaceRoot = Split-Path $PSScriptRoot -Parent
$opencvDependencies = Join-Path $workspaceRoot '.deps-opencv4'
$localDependencies = Join-Path $workspaceRoot '.deps'
$previousPythonPath = $env:PYTHONPATH
try {
    if (Test-Path -LiteralPath $localPython) {
        & $localPython (Join-Path $PSScriptRoot 'capture.py') @args
    } elseif ((Test-Path -LiteralPath $bundledPython) -and (Test-Path -LiteralPath $opencvDependencies)) {
        $env:PYTHONPATH = "$opencvDependencies;$localDependencies"
        & $bundledPython (Join-Path $PSScriptRoot 'capture.py') @args
    } else {
        & python (Join-Path $PSScriptRoot 'capture.py') @args
    }
    $resultCode = $LASTEXITCODE
} finally {
    $env:PYTHONPATH = $previousPythonPath
}
exit $resultCode
