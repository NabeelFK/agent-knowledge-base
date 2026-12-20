param(
    [string]$Python = 'python',
    [switch]$Dev,
    [string[]]$Extra = @(),
    [switch]$SkipOnboarding,
    [switch]$NonInteractive
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Venv = Join-Path $Root '.venv'
$VenvPython = Join-Path $Venv 'Scripts\python.exe'

$ExistingVenv = Get-Item -LiteralPath $Venv -Force -ErrorAction SilentlyContinue
if ($ExistingVenv -and ($ExistingVenv.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'The project virtual environment must not be a symbolic link or junction.'
}

$VenvReady = Test-Path -LiteralPath $VenvPython -PathType Leaf
if ($VenvReady) {
    & $VenvPython -I -c 'import pathlib, sys; sys.exit(sys.version_info < (3, 11) or sys.prefix == sys.base_prefix or pathlib.Path(sys.prefix).resolve() != pathlib.Path(sys.argv[1]).resolve())' $Venv 2>$null
    if ($LASTEXITCODE -ne 0) {
        $VenvReady = $false
    }
}

if (-not $VenvReady) {
    & $Python -c 'import sys; sys.exit(sys.version_info < (3, 11))'
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 or later is required.' }
    if (Test-Path -LiteralPath $Venv) {
        Write-Output 'Recovering incomplete project virtual environment...'
        & $Python -m venv --clear $Venv
    } else {
        & $Python -m venv $Venv
    }
    if ($LASTEXITCODE -ne 0) { throw 'Virtual environment creation failed.' }
}

& $VenvPython -I -c 'import pathlib, sys; sys.exit(sys.version_info < (3, 11) or sys.prefix == sys.base_prefix or pathlib.Path(sys.prefix).resolve() != pathlib.Path(sys.argv[1]).resolve())' $Venv
if ($LASTEXITCODE -ne 0) { throw 'The project virtual environment is invalid or uses an unsupported Python.' }

& $VenvPython -I -m pip --version 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Output 'Virtual environment is missing pip; bootstrapping pip...'
    & $VenvPython -I -m ensurepip --upgrade
    if ($LASTEXITCODE -ne 0) {
        Write-Output 'ensurepip failed; recreating project virtual environment...'
        & $Python -c 'import sys; sys.exit(sys.version_info < (3, 11))'
        if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 or later is required.' }
        & $Python -m venv --clear $Venv
        if ($LASTEXITCODE -ne 0) { throw 'Virtual environment recovery failed.' }
    }
    & $VenvPython -I -m pip --version 2>$null | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'pip is unavailable in the project virtual environment after recovery.' }
}

$AllowedExtras = @('dev', 'mcp', 'telegram', 'tray', 'onboarding')
$SelectedExtras = New-Object System.Collections.Generic.List[string]
$OfferOnboarding = -not ($SkipOnboarding -or $NonInteractive -or
    [Console]::IsInputRedirected -or [Console]::IsOutputRedirected -or
    ([Environment]::GetCommandLineArgs() -contains '-NonInteractive'))
if ($OfferOnboarding) { $SelectedExtras.Add('onboarding') }
if ($Dev) { $SelectedExtras.Add('dev') }
foreach ($Item in $Extra) {
    foreach ($Part in ($Item -split ',')) {
        $Clean = $Part.Trim().ToLowerInvariant()
        if (-not $Clean) { continue }
        if ($AllowedExtras -notcontains $Clean) {
            throw "Unsupported extra '$Clean'. Allowed extras: $($AllowedExtras -join ', ')."
        }
        if (-not $SelectedExtras.Contains($Clean)) { $SelectedExtras.Add($Clean) }
    }
}

Push-Location -LiteralPath $Root
try {
    $InstallTarget = if ($SelectedExtras.Count -gt 0) { ".[$($SelectedExtras -join ',')]" } else { '.' }
    & $VenvPython -I -m pip install --no-input --no-user --editable $InstallTarget
    if ($LASTEXITCODE -ne 0) { throw 'AKB installation failed.' }
    & $VenvPython -m akb doctor
    if ($LASTEXITCODE -ne 0) { throw 'AKB doctor failed.' }
} finally {
    Pop-Location
}
if ($OfferOnboarding) {
    $Reply = Read-Host 'Open AKB setup now? [Y/n]'
    if ($Reply -match '^(y(es)?)?$') {
        Push-Location -LiteralPath $Root
        try {
            & $VenvPython -m akb setup
            if ($LASTEXITCODE -ne 0) { Write-Warning 'AKB is installed. Setup did not finish.' }
        } finally {
            Pop-Location
        }
    }
}
Write-Output 'Run .\.venv\Scripts\akb.exe setup for guided onboarding, or .\.venv\Scripts\akb.exe --help.'
