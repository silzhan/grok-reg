#Requires -Version 5.1
param([int]$Port = 8787)

Write-Host ""
Write-Host "正在停止端口 $Port 上的 Web GUI ..." -ForegroundColor Cyan

$conns = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
if (-not $conns) {
    Write-Host "未发现监听 $Port 的进程（可能已停止）" -ForegroundColor Yellow
    exit 0
}

$pids = $conns | Select-Object -ExpandProperty OwningProcess -Unique
foreach ($procId in $pids) {
    try {
        $p = Get-Process -Id $procId -ErrorAction Stop
        Write-Host "结束进程 PID=$procId ($($p.ProcessName))" -ForegroundColor Yellow
        Stop-Process -Id $procId -Force -ErrorAction Stop
    } catch {
        Write-Host "无法结束 PID=$procId : $_" -ForegroundColor Red
    }
}

Write-Host "完成。" -ForegroundColor Green
