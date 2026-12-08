# SPDX-License-Identifier: GPL-3.0-only
# Copyright (c) 2026 Gennady
param(
    [string]$Python = (Join-Path $PSScriptRoot '.venv/Scripts/python.exe'),
    [string]$Output = (Join-Path $PSScriptRoot ('build-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff')))
)

$ErrorActionPreference = 'Stop'
$Python = (Resolve-Path -LiteralPath $Python).ProviderPath
$Output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Output)
if (Test-Path -LiteralPath $Output) { throw "Choose a new build folder: $Output" }
New-Item -ItemType Directory -Path $Output | Out-Null
$pythonHome = & $Python -I -c 'import sys; print(sys.base_prefix)'
if ($LASTEXITCODE) { throw 'Cannot determine Python installation path' }
$oldTcl = $env:TCL_LIBRARY
$oldTk = $env:TK_LIBRARY
$oldCache = $env:PYINSTALLER_CONFIG_DIR
try {
    $env:TCL_LIBRARY = "\\?\$pythonHome\tcl\tcl8.6"
    $env:TK_LIBRARY = "\\?\$pythonHome\tcl\tk8.6"
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $Output 'cache'
    & $Python -m pip check
    if ($LASTEXITCODE) { throw 'Dependency check failed' }
    & $Python -B -c "import pathlib,platform,struct,sys; assert sys.version_info[:2]==(3,12) and platform.machine()=='AMD64' and struct.calcsize('P')==8; [compile(p.read_bytes(),str(p),'exec') for p in pathlib.Path(sys.argv[1]).glob('*.py')]" $PSScriptRoot
    if ($LASTEXITCODE) { throw 'Compilation failed' }
    $source = Join-Path $PSScriptRoot 'app.py'
    $example = Join-Path $PSScriptRoot 'examples/selection-fill.perfstudio.json'
    & $Python -B $source --smoke-test $example
    if ($LASTEXITCODE) { throw 'Source launch failed' }
    $process = Start-Process -FilePath $Python -ArgumentList @(
        '-m','PyInstaller','--onefile','--windowed','--noupx','--name','PerforationStudio',
        '--specpath',('"' + "$Output\spec" + '"'),
        '--workpath',('"' + "$Output\work" + '"'),
        '--distpath',('"' + "$Output\release" + '"'),('"' + $source + '"')
    ) -WindowStyle Hidden -Wait -PassThru -RedirectStandardError "$Output\pyinstaller.log"
    if ($process.ExitCode) { throw "PyInstaller failed. See $Output\pyinstaller.log" }
    $exe = Join-Path $Output 'release\PerforationStudio.exe'
    $run = Start-Process -FilePath $exe -ArgumentList @('--smoke-test', ('"' + $example + '"')) -WindowStyle Hidden -Wait -PassThru
    if ($run.ExitCode) { throw "Packaged launch failed: $($run.ExitCode)" }
    Get-Item -LiteralPath $exe
}
finally {
    $env:TCL_LIBRARY = $oldTcl
    $env:TK_LIBRARY = $oldTk
    $env:PYINSTALLER_CONFIG_DIR = $oldCache
}
