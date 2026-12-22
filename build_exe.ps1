[CmdletBinding()]
param(
    [switch]$KeepBuildFiles
)

$ErrorActionPreference = "Stop"
Set-StrictMode -Version Latest

$projectRoot = Split-Path -Parent $PSCommandPath
$specFile = Join-Path $projectRoot "3D_STEP & 2D_Viewer.spec"
$outputFile = Join-Path $projectRoot "dist\3D_STEP & 2D_Viewer.exe"

if (-not (Test-Path -LiteralPath $specFile -PathType Leaf)) {
    throw "Packaging specification was not found: $specFile"
}

# The Python launcher selects the same supported interpreter used to create
# this project build. Install the build tool once with:
#   py -3.13 -m pip install --user pyinstaller
& py -3.13 -m PyInstaller --version | Out-Null

Push-Location $projectRoot
try {
    $arguments = @("-3.13", "-m", "PyInstaller", "--noconfirm", "--clean", $specFile)
    if ($KeepBuildFiles) {
        $arguments = @("-3.13", "-m", "PyInstaller", "--noconfirm", $specFile)
    }
    & py @arguments
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE. Close any running 3D_STEP & 2D_Viewer.exe processes and run the build again."
    }
}
finally {
    Pop-Location
}

if (-not (Test-Path -LiteralPath $outputFile -PathType Leaf)) {
    throw "PyInstaller finished without creating $outputFile"
}

if (-not $KeepBuildFiles) {
    $temporaryBuildDir = Join-Path $projectRoot "build"
    if (Test-Path -LiteralPath $temporaryBuildDir -PathType Container) {
        Remove-Item -LiteralPath $temporaryBuildDir -Recurse -Force
    }
}

$sizeMb = [math]::Round((Get-Item -LiteralPath $outputFile).Length / 1MB, 1)
Write-Host "Build completed: $outputFile ($sizeMb MB)"
