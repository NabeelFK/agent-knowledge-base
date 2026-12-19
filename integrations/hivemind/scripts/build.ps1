param(
    [string]$Configuration = 'Release',
    [string]$OutputDir = '',
    [string]$HiveMindExe = ''
)
$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $PSScriptRoot
$Project = Join-Path $Root 'AKB\HiveMind.AKB.csproj'
if (-not $OutputDir) {
    $OutputDir = Join-Path $Root 'AKB\out'
}

$Sdks = & dotnet --list-sdks 2>$null
if ($LASTEXITCODE -ne 0 -or -not ($Sdks | Where-Object { $_ -match '^10\.' })) {
    throw 'The .NET 10 SDK is required to publish HiveMind.AKB (net10.0-windows). Install it from https://dotnet.microsoft.com/download/dotnet/10.0 and retry.'
}

& dotnet publish $Project -c $Configuration -o $OutputDir
if ($LASTEXITCODE -ne 0) {
    throw 'dotnet publish failed.'
}

Write-Output "Published HiveMind ABI v1 package to: $OutputDir"

if ($HiveMindExe) {
    if (-not (Test-Path -LiteralPath $HiveMindExe -PathType Leaf)) {
        throw "HiveMind executable not found: $HiveMindExe"
    }
    # Keep '| Out-Host' because HiveMind.exe is a windowed executable (APP_SPEC.md).
    & $HiveMindExe --validate $OutputDir | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw "HiveMind validation failed with exit code $LASTEXITCODE."
    }
    Write-Output 'HiveMind ABI v1 validation passed (exit code 0).'
} else {
    Write-Output ("Run: & `"C:\path\to\HiveMind.exe`" --validate `"$OutputDir`" | Out-Host")
    Write-Output 'Then install via HiveMind Store -> Install from folder...'
}
