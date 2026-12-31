<#
.SYNOPSIS
  Mở HTTP/SOCKS5 proxy có mật khẩu trên máy Lenovo (127.0.0.1:8888) để Colab & GitHub Actions đi qua Cloudflare Tunnel TCP.
.EXAMPLE
  powershell -ExecutionPolicy Bypass -File tools\start_lenovo_proxy.ps1 -User bigo -Pass MatKhauManh123
#>
param(
    [string]$User = "bigo",
    [string]$Pass = "",
    [int]$Port = 8888,
    [string]$Dir = "C:\bigo-proxy"
)

$ErrorActionPreference = "Stop"
if (-not $Pass) {
    $Pass = -join ((48..57) + (65..90) + (97..122) | Get-Random -Count 16 | ForEach-Object { [char]$_ })
}

New-Item -ItemType Directory -Force -Path $Dir | Out-Null
$gost = Join-Path $Dir "gost.exe"

if (-not (Test-Path $gost)) {
    Write-Host "Đang tải gost (Windows amd64)..."
    $rel = Invoke-RestMethod -Uri "https://api.github.com/repos/go-gost/gost/releases/latest"
    $asset = $rel.assets | Where-Object { $_.name -match "windows_amd64\.zip$" } | Select-Object -First 1
    if (-not $asset) { throw "Không tìm thấy bản gost windows_amd64.zip" }
    $zip = Join-Path $Dir "gost.zip"
    Invoke-WebRequest -Uri $asset.browser_download_url -OutFile $zip -UseBasicParsing
    Expand-Archive -Path $zip -DestinationPath $Dir -Force
    Remove-Item $zip -Force
}

Write-Host ""
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  PROXY DANG CHAY TAI: 127.0.0.1:$Port" -ForegroundColor Green
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "1. Tren Cloudflare Zero Trust -> Tunnels -> (tunnel lenovo) -> Public Hostname:"
Write-Host "   - Subdomain: proxy   | Domain: tamanhluxury.com"
Write-Host "   - Service:   TCP     | URL:    localhost:$Port"
Write-Host ""
Write-Host "2. Gia tri dan vao GitHub Secrets / Colab Secrets:"
Write-Host "   CF_PROXY_HOST = proxy.tamanhluxury.com"
Write-Host "   PROXY_URL     = http://${User}:${Pass}@127.0.0.1:${Port}"
Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "Giu cua so nay mo (hoac tao Task Scheduler chay khi khoi dong Windows). Bam Ctrl+C de dung."
Write-Host ""

& $gost -L "http://${User}:${Pass}@127.0.0.1:${Port}"
