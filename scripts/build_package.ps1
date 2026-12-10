$ErrorActionPreference = "Stop"
$projectRoot = Split-Path -Parent $PSScriptRoot
$uvCommand = Get-Command uv.exe -ErrorAction SilentlyContinue
if ($uvCommand) {
    $uvPath = $uvCommand.Source
} else {
    $uvPath = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
}
if (-not (Test-Path -LiteralPath $uvPath)) {
    throw "未找到 uv.exe：$uvPath"
}

Push-Location $projectRoot
try {
    & $uvPath run --locked pyinstaller --clean --noconfirm scripts/package.spec
    if ($LASTEXITCODE -ne 0) {
        exit $LASTEXITCODE
    }
} finally {
    Pop-Location
}
