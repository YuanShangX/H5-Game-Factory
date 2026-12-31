#Requires -Version 5.1
# 已完成初始化的本机工作台。启动前检查本项目的服务，重复执行不会累加 Worker。
[CmdletBinding()]
param(
    [ValidateRange(1, 65535)]
    [int] $Port = 8175,
    [switch] $ApiOnly,
    [switch] $StatusOnly
)

$ErrorActionPreference = 'Stop'
$backend = Join-Path $PSScriptRoot 'backend'
$python = Join-Path $backend '.venv\Scripts\python.exe'
$index = Join-Path $PSScriptRoot 'frontend\dist\index.html'
$logs = Join-Path $PSScriptRoot 'data\logs'
$origin = "http://127.0.0.1:$Port"
if (!(Test-Path -LiteralPath $python -PathType Leaf) -or !(Test-Path -LiteralPath $index -PathType Leaf)) {
    throw '未找到后端环境或前端构建，请先按 README.md 完成初始化。'
}

function Get-FactoryInstance([string] $Module) {
    $exe = $python.Replace('\', '\\').Replace("'", "\'")
    Get-CimInstance -ClassName Win32_Process -Filter "ExecutablePath='$exe'" |
        Where-Object { $_.CommandLine -match ('\s-m\s+' + [regex]::Escape($Module) + '(\s|$)') }
}

function Assert-FactoryPortFree {
    $socket = [System.Net.Sockets.TcpListener]::new([System.Net.IPAddress]::Loopback, $Port)
    try {
        $socket.ExclusiveAddressUse = $true
        $socket.Start()
    } catch {
        throw "本机端口 $Port 已被占用或不可用。请核对服务或用 -Port 指定空闲端口。"
    } finally {
        $socket.Stop()
    }
}

function Start-FactoryProcess([string] $Name, [string[]] $Arguments) {
    $null = New-Item -ItemType Directory -Path $logs -Force
    $prefix = Join-Path $logs ("{0}-{1}" -f $Name, (Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
    $process = Start-Process -FilePath $python -ArgumentList $Arguments -WorkingDirectory $backend `
        -WindowStyle Hidden -RedirectStandardOutput "$prefix.out.log" `
        -RedirectStandardError "$prefix.err.log" -PassThru
    Write-Host "已启动 $Name 进程 $($process.Id)，日志目录 $logs"
    return $process
}

function Get-FactoryResponse([string] $Route) {
    $response = $http.GetAsync("$origin/$Route").GetAwaiter().GetResult()
    try {
        if (!$response.IsSuccessStatusCode) {
            throw "本地请求 $Route 返回 $([int] $response.StatusCode)，请检查服务与端口。"
        }
        return $response.Content.ReadAsStringAsync().GetAwaiter().GetResult()
    } finally {
        $response.Dispose()
    }
}

function Wait-FactoryReady($Process, [switch] $Worker) {
    $deadline = (Get-Date).AddSeconds(45)
    do {
        if ($Process -and $Process.HasExited) {
            throw "服务启动失败，请检查 $logs 中的最新日志。"
        }
        try {
            if ($Worker) {
                $info = Get-FactoryResponse 'api/batches?limit=1' | ConvertFrom-Json
                if ($info.capacity -gt 0) { return $info }
            } else {
                $info = Get-FactoryResponse 'api/system/health' | ConvertFrom-Json
                if ($info.status -eq 'ready' -and $info.database.status -eq 'ready') { return $info }
            }
        } catch {
            if (!$Process) { throw "无法确认 $origin/ 的服务状态。请核对启动端口。$($_.Exception.Message)" }
        }
        Start-Sleep -Milliseconds 400
    } while ((Get-Date) -lt $deadline)
    throw "服务未就绪，请核对 PostgreSQL、迁移版本与 $logs 中的日志。"
}

Add-Type -AssemblyName System.Net.Http
$handler = [System.Net.Http.HttpClientHandler]::new()
$handler.UseProxy = $false
$handler.AllowAutoRedirect = $false
$http = [System.Net.Http.HttpClient]::new($handler)
$http.Timeout = [TimeSpan]::FromSeconds(6)
$mutex = [System.Threading.Mutex]::new($false, 'Local\H5GameFactoryStartup')
$owned = $false
$oldPort = $env:H5_SERVER_PORT
$oldHost = $env:H5_SERVER_HOST
try {
    try { $owned = $mutex.WaitOne(0) }
    catch [System.Threading.AbandonedMutexException] { $owned = $true }
    if (!$owned) { throw '已有工作台启动程序正在运行。' }
    $env:H5_SERVER_PORT = "$Port"
    $env:H5_SERVER_HOST = '127.0.0.1'
    $api = $null
    $worker = $null
    $existing = Get-FactoryInstance 'app.server'
    if (!$existing -and !$StatusOnly) {
        Assert-FactoryPortFree
        $api = Start-FactoryProcess 'api' @('-m', 'app.server')
    }
    $health = Wait-FactoryReady $api
    if ((Get-FactoryResponse '') -cne [System.IO.File]::ReadAllText($index)) {
        throw '此端口的页面与当前项目构建不一致，未启动后台任务。'
    }
    $pool = Get-FactoryResponse 'api/batches?limit=1' | ConvertFrom-Json
    if (!$StatusOnly -and !$ApiOnly) {
        $running = Get-FactoryInstance 'app.workflow serve'
        if (!$running -and $pool.capacity -gt 0) {
            # Worker 异常退出后心跳保留至多 15 秒。也可能有另一环境启动的 Worker。
            $expires = (Get-Date).AddSeconds(16)
            while ($pool.capacity -gt 0 -and (Get-Date) -lt $expires) {
                Start-Sleep -Milliseconds 500
                $pool = Get-FactoryResponse 'api/batches?limit=1' | ConvertFrom-Json
            }
        }
        if ($pool.capacity -eq 0 -and !(Get-FactoryInstance 'app.workflow serve')) {
            $worker = Start-FactoryProcess 'worker' @('-m', 'app.workflow', 'serve')
        }
        if ($pool.capacity -eq 0) { $pool = Wait-FactoryReady $worker -Worker }
    }
    Write-Host "工作台 $origin/    数据库版本 $($health.database.migration)    在线并发数 $($pool.capacity)（最近 15 秒心跳）"
    if ($pool.capacity -eq 0) { Write-Warning '后台未连接，开发任务将等待 Worker。' }
} finally {
    $env:H5_SERVER_PORT = $oldPort
    $env:H5_SERVER_HOST = $oldHost
    if ($owned) { $mutex.ReleaseMutex() }
    $mutex.Dispose()
    $http.Dispose()
}
