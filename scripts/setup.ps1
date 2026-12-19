param(
    [string]$Python = 'python',
    [switch]$Dev,
    [string[]]$Extra = @()
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Venv = Join-Path $Root '.venv'
$VenvPython = Join-Path $Venv 'Scripts\python.exe'

$ExistingVenv = Get-Item -LiteralPath $Venv -Force -ErrorAction SilentlyContinue
if ($ExistingVenv -and ($ExistingVenv.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
    throw 'The project virtual environment must not be a symbolic link or junction.'
}

if (-not (Test-Path -LiteralPath $VenvPython -PathType Leaf)) {
    & $Python -c 'import sys; sys.exit(sys.version_info < (3, 11))'
    if ($LASTEXITCODE -ne 0) { throw 'Python 3.11 or later is required.' }
    & $Python -m venv $Venv
    if ($LASTEXITCODE -ne 0) { throw 'Virtual environment creation failed.' }
}

& $VenvPython -I -c 'import pathlib, sys; sys.exit(sys.version_info < (3, 11) or sys.prefix == sys.base_prefix or pathlib.Path(sys.prefix).resolve() != pathlib.Path(sys.argv[1]).resolve())' $Venv
if ($LASTEXITCODE -ne 0) { throw 'The project virtual environment is invalid or uses an unsupported Python.' }

$AllowedExtras = @('dev', 'mcp', 'telegram', 'tray')
$SelectedExtras = New-Object System.Collections.Generic.List[string]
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
    & $VenvPython -I -m pip install --no-user --editable $InstallTarget
    if ($LASTEXITCODE -ne 0) { throw 'AKB installation failed.' }
    & $VenvPython -m akb doctor
    if ($LASTEXITCODE -ne 0) { throw 'AKB doctor failed.' }
} finally {
    Pop-Location
}
Write-Output 'Run .\.venv\Scripts\akb.exe setup for guided onboarding, or .\.venv\Scripts\akb.exe --help.'
