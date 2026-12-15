param(
    [Parameter(Mandatory = $true)][string]$Vault,
    [string]$Config
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw 'Run scripts\setup.ps1 first.'
}
$VaultArgs = @()
if ($Config) { $VaultArgs += @('--config', $Config) }
$VaultArgs += @('init', '--vault', $Vault)
& $Python -m akb @VaultArgs
exit $LASTEXITCODE
