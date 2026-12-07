param(
    [ValidateRange(1024, 65535)][int]$Port = 4321,
    [switch]$NoBrowser,
    [switch]$OpenEditor,
    [switch]$RenderPdf
)

$ErrorActionPreference = 'Stop'
$source = Join-Path $PSScriptRoot 'paper.qmd'
$url = "http://127.0.0.1:$Port/paper.html"
$quarto = (Get-Command quarto -ErrorAction SilentlyContinue | Select-Object -First 1).Source
if (-not $quarto) {
    $quarto = Join-Path $env:ProgramFiles 'RStudio/resources/app/bin/quarto/bin/quarto.exe'
    if (-not (Test-Path -LiteralPath $quarto)) { throw 'Install Quarto or add its executable to PATH.' }
}
if ($RenderPdf) {
    & $quarto render $source --to typst
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    $pdfDirectory = Join-Path $PSScriptRoot 'build'
    $null = New-Item -ItemType Directory -Force -Path $pdfDirectory
    $attachment = Join-Path $pdfDirectory 'Paper.pdf'
    Move-Item -LiteralPath (Join-Path $PSScriptRoot 'paper.pdf') -Destination $attachment -Force
    Write-Host "Created $attachment"
    exit 0
}
if ($OpenEditor) {
    $editor = Get-Command code -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($editor) { & $editor.Source --reuse-window $source }
}
$page = $null
try { $page = Invoke-WebRequest -UseBasicParsing -Uri $url -TimeoutSec 2 } catch {}
if ($page -and $page.Content.Contains('chicago-infill-paper')) {
    Write-Host "Preview already running at $url"
    if (-not $NoBrowser) { Start-Process $url }
    return
}
$savedTemp = $env:TEMP
$savedTmp = $env:TMP
$savedTmpDir = $env:TMPDIR
Push-Location $PSScriptRoot
try {
    # The preview can outlive the temporary directory of the session that launched it.
    $previewTemp = Join-Path $PSScriptRoot '../tmp/paper-preview/runtime'
    $previewTemp = (New-Item -ItemType Directory -Force -Path $previewTemp).FullName
    $env:TEMP = $previewTemp
    $env:TMP = $previewTemp
    $env:TMPDIR = $previewTemp
    $argsList = @('preview', $source, '--to', 'html', '--host', '127.0.0.1', '--port', "$Port", '--watch-inputs')
    if ($NoBrowser) { $argsList += '--no-browser' }
    & $quarto @argsList
    exit $LASTEXITCODE
} finally {
    $env:TEMP = $savedTemp
    $env:TMP = $savedTmp
    $env:TMPDIR = $savedTmpDir
    Pop-Location
}
