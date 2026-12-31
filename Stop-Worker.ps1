#Requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateRange(1, 2147483647)]
    [int] $TimeoutSeconds = 300
)

$ErrorActionPreference = 'Stop'
$backend = Join-Path $PSScriptRoot 'backend'
$python = Join-Path $backend '.venv\Scripts\python.exe'
Push-Location -LiteralPath $backend
try {
    & $python -m app.workflow drain --timeout $TimeoutSeconds
    if ($LASTEXITCODE -ne 0) { throw '未确认后台平稳停机，请检查命令输出和 Worker 日志。' }
} finally {
    Pop-Location
}
