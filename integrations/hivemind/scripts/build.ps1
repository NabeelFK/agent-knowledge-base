param(
    [string]$Configuration = 'Release',
    [string]$OutputDir = '',
    [string]$HiveMindExe = ''
)
$ErrorActionPreference = 'Stop'

if ($env:OS -ne 'Windows_NT') {
    throw 'Build the HiveMind integration on Windows. It uses the Windows Desktop SDK.'
}

$ProjectDir = Join-Path (Split-Path -Parent $PSScriptRoot) 'AKB'
$Project = Join-Path $ProjectDir 'HiveMind.AKB.csproj'
if (-not (Test-Path -LiteralPath $Project -PathType Leaf)) {
    throw "HiveMind project not found: $Project. Run this script from a complete AKB checkout."
}

$SdkHelp = 'Install the .NET 10 SDK from https://dotnet.microsoft.com/download/dotnet/10.0 and retry. The desktop runtime alone cannot build the project.'
$Dotnet = Get-Command dotnet -CommandType Application -ErrorAction SilentlyContinue |
    Select-Object -First 1
if (-not $Dotnet) {
    throw "dotnet was not found on PATH. $SdkHelp"
}

if ($OutputDir) {
    $OutputDir = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDir)
} else {
    $OutputDir = Join-Path $ProjectDir 'out'
}

if ($HiveMindExe) {
    if (-not (Test-Path -LiteralPath $HiveMindExe -PathType Leaf)) {
        throw "HiveMind executable not found: $HiveMindExe"
    }
    $HiveMindExe = (Get-Item -LiteralPath $HiveMindExe).FullName
}

# Start the SDK resolver in the project so it does not pick up the caller's global.json.
Push-Location -LiteralPath $ProjectDir
try {
    $SdkVersion = & $Dotnet.Source --version
    $SdkExitCode = $LASTEXITCODE
    $SdkMajor = [regex]::Match([string]($SdkVersion | Select-Object -Last 1), '^(\d+)\.')
    if ($SdkExitCode -ne 0 -or -not $SdkMajor.Success -or [int]$SdkMajor.Groups[1].Value -lt 10) {
        throw "A .NET SDK that targets .NET 10 is required. $SdkHelp"
    }

    & $Dotnet.Source publish $Project -c $Configuration -o $OutputDir
    if ($LASTEXITCODE -ne 0) {
        throw "dotnet publish failed with exit code $LASTEXITCODE."
    }
} finally {
    Pop-Location
}

if ($HiveMindExe) {
    # Keep '| Out-Host' because HiveMind.exe is a windowed executable (APP_SPEC.md).
    & $HiveMindExe --validate $OutputDir | Out-Host
    if ($LASTEXITCODE -ne 0) {
        throw "HiveMind validation failed with exit code $LASTEXITCODE."
    }
    Write-Output 'HiveMind ABI v1 validation passed (exit code 0).'
}
Write-Output "Published HiveMind ABI v1 package to: $OutputDir"
Write-Output 'To install, open HiveMind Store > Install from folder and select the package directory.'
