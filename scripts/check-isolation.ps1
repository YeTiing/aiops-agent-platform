#!/usr/bin/env pwsh
<#
.SYNOPSIS
    Docker 隔离自查：确认本项目与同机另一项目的资源没有交叉。

.DESCRIPTION
    只报告，不自动清理 —— 避免误杀对方的容器/卷。
    退出码：0 全部正常；1 发现冲突。
#>
$ErrorActionPreference = 'SilentlyContinue'
$Project = 'zephyr-aiops'

# 本项目独占的端口（1xxxx 段）
$Ports = [ordered]@{
    'PostgreSQL'     = 15432
    'Redis'          = 16379
    'Prometheus'     = 19090
    'Alertmanager'   = 19093
    'Blackbox'       = 19115
    'Grafana'        = 13000
    'Backend'        = 18000
    'Frontend'       = 18080
    'node-exporter'  = 19100
    'cAdvisor'       = 18081
    'newapi-exporter'= 19101
}

$conflicts = 0

Write-Host "`n=== 1. 容器（只关心 $Project-* ） ===" -ForegroundColor Cyan
$containers = docker ps -a --format '{{.Names}}|{{.Image}}|{{.Status}}' 2>$null
if ($containers) {
    $mine = $containers | Where-Object { $_ -like "$Project-*" }
    $others = $containers | Where-Object { $_ -notlike "$Project-*" }
    if ($mine) { $mine | ForEach-Object { $p = $_ -split '\|'; Write-Host ("  [本] " + $p[0].PadRight(34) + $p[2]) -ForegroundColor Green } }
    else { Write-Host '  （无）' -ForegroundColor DarkGray }
    if ($others) {
        Write-Host "  同机其它容器（不要动）:" -ForegroundColor DarkGray
        $others | ForEach-Object { $p = $_ -split '\|'; Write-Host ("  [他] " + $p[0].PadRight(34) + $p[2]) -ForegroundColor DarkYellow }
    }
} else {
    Write-Host '  （docker daemon 未运行或没有容器）' -ForegroundColor DarkGray
}

Write-Host "`n=== 2. Compose 项目 ===" -ForegroundColor Cyan
$projects = docker compose ls -a --format '{{.Name}}|{{.Status}}' 2>$null
if ($projects) {
    $projects | ForEach-Object {
        $p = $_ -split '\|'
        if ($p[0] -eq $Project) { Write-Host ("  [本] " + $_) -ForegroundColor Green }
        else { Write-Host ("  [他] " + $_) -ForegroundColor DarkYellow }
    }
} else { Write-Host '  （无）' -ForegroundColor DarkGray }

Write-Host "`n=== 3. 卷 ===" -ForegroundColor Cyan
$vols = docker volume ls --format '{{.Name}}' 2>$null
if ($vols) {
    $vols | Where-Object { $_ -like "$Project*" } | ForEach-Object { Write-Host "  [本] $_" -ForegroundColor Green }
    $otherVols = $vols | Where-Object { $_ -notlike "$Project*" }
    if ($otherVols) { Write-Host "  [他] $($otherVols.Count) 个（略）" -ForegroundColor DarkGray }
} else { Write-Host '  （无）' -ForegroundColor DarkGray }

Write-Host "`n=== 4. 网络 ===" -ForegroundColor Cyan
$nets = docker network ls --format '{{.Name}}' 2>$null
if ($nets) {
    $nets | Where-Object { $_ -like "$Project*" } | ForEach-Object { Write-Host "  [本] $_" -ForegroundColor Green }
} else { Write-Host '  （无）' -ForegroundColor DarkGray }

Write-Host "`n=== 5. 端口占用（本项目 1xxxx 段） ===" -ForegroundColor Cyan
foreach ($kv in $Ports.GetEnumerator()) {
    $c = Get-NetTCPConnection -State Listen -LocalPort $kv.Value -ErrorAction SilentlyContinue
    if ($c) {
        $procId = ($c | Select-Object -First 1).OwningProcess
        $proc = Get-Process -Id $procId -ErrorAction SilentlyContinue
        $name = if ($proc) { $proc.ProcessName } else { "pid=$procId" }
        # 判断归属：容器映射的端口在 Windows 上由 com.docker.backend 持有
        $owner = if ($name -match 'docker|vpnkit|wslrelay|com.docker') { 'docker' } else { $name }
        Write-Host ("  {0,-18} {1,6}  占用者={2}" -f $kv.Key, $kv.Value, $owner) -ForegroundColor Yellow
        Write-Host "      ^ 若本项目尚未启动 docker compose，说明被别的进程占了" -ForegroundColor DarkYellow
        $conflicts++
    } else {
        Write-Host ("  {0,-18} {1,6}  空闲" -f $kv.Key, $kv.Value) -ForegroundColor Green
    }
}

Write-Host "`n=== 结论 ===" -ForegroundColor Cyan
if ($conflicts -eq 0) {
    Write-Host '  端口段干净，未发现冲突。' -ForegroundColor Green
    exit 0
} else {
    Write-Host "  发现 $conflicts 个端口已被占用，请确认是否为本项目容器。" -ForegroundColor Yellow
    Write-Host '  提示：只对 zephyr-aiops 做 docker compose down，不要用 prune。' -ForegroundColor Yellow
    exit 1
}
