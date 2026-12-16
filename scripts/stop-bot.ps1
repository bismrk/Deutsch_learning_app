$ErrorActionPreference = "Continue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

Write-Host "==================================================" -ForegroundColor Cyan
Write-Host "  Тренажер німецької мови — зупинка стеку" -ForegroundColor Cyan
Write-Host "==================================================" -ForegroundColor Cyan
Write-Host ""

$null = docker info --format '{{.ServerVersion}}' 2>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "[INFO] Docker зараз не запущено — контейнери вже зупинені." -ForegroundColor Yellow
    exit 0
}

Write-Host "[1/2] Зупиняю Cloudflare-тунель (якщо запущений)..." -ForegroundColor Yellow
$null = docker rm -f deutsch_bot-tunnel 2>$null

Write-Host "[2/2] Зупиняю контейнери Docker Compose (база даних зберігається)..." -ForegroundColor Yellow
docker compose -f docker-compose.yml -f docker-compose.dev.yml down
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ПОМИЛКА] Не вдалося коректно зупинити Docker Compose." -ForegroundColor Red
    exit 1
}

Write-Host ""
Write-Host "[OK] Усі сервіси зупинено. Дані PostgreSQL збережено." -ForegroundColor Green
exit 0
