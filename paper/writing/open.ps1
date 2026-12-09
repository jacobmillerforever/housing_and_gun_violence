$ErrorActionPreference = 'Stop'
$url = 'http://127.0.0.1:4322'
$paper = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
function Test-PaperEditor {
    try {
        $health = Invoke-RestMethod -Uri "$url/api/health" -TimeoutSec 2
        return ($health.app -eq 'vacant-lots-paper-editor' -and $health.paper -eq $paper)
    } catch { return $false }
}
if (-not (Test-PaperEditor)) {
    $python = Join-Path $PSScriptRoot '../../.venv/Scripts/python.exe'
    if (-not (Test-Path -LiteralPath $python)) {
        $python = (Get-Command python -ErrorAction Stop).Source
    }
    $logs = (New-Item -ItemType Directory -Force -Path (Join-Path $PSScriptRoot '../build/writing')).FullName
    $server = Join-Path $PSScriptRoot 'server.py'
    $process = Start-Process -FilePath $python -ArgumentList @('-u', ('"{0}"' -f $server)) -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru -RedirectStandardError (Join-Path $logs 'server.err') -RedirectStandardOutput (Join-Path $logs 'server.log')
    for ($attempt = 0; $attempt -lt 25; $attempt++) {
        if (Test-PaperEditor) { break }
        if ($process.HasExited) { throw "Could not start the paper editor. See $logs/server.err." }
        Start-Sleep -Milliseconds 300
    }
    if (-not (Test-PaperEditor)) { throw "The paper editor did not start. See $logs/server.err." }
}
Start-Process $url
