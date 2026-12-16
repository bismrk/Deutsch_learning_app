param(
    [switch]$Rebuild,
    [switch]$NoTunnel
)

$ErrorActionPreference = "Continue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8

# Support CLI flag "--rebuild" / "--no-tunnel" passed from .bat
foreach ($a in $args) {
    if ($a -eq "--rebuild") { $Rebuild = $true }
    if ($a -eq "--no-tunnel") { $NoTunnel = $true }
}

$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $RepoRoot

Write-Host "==================================================" -ForegroundColor Cyan
Write-Host "  Тренажер німецької мови — запуск стеку" -ForegroundColor Cyan
Write-Host "==================================================" -ForegroundColor Cyan
Write-Host ""

function Find-DockerDesktopExe {
    $candidates = @(
        (Join-Path $env:LocalAppData "Programs\DockerDesktop\Docker Desktop.exe"),
        (Join-Path $env:ProgramFiles "Docker\Docker\Docker Desktop.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "Docker\Docker\Docker Desktop.exe"),
        (Join-Path $env:LocalAppData "Docker\Docker Desktop.exe")
    )

    $dockerCmd = Get-Command docker -ErrorAction SilentlyContinue
    if ($dockerCmd -and $dockerCmd.Source) {
        $binDir = Split-Path -Parent $dockerCmd.Source
        $resDir = Split-Path -Parent $binDir
        $rootDir = Split-Path -Parent $resDir
        $candidates = @((Join-Path $rootDir "Docker Desktop.exe")) + $candidates
    }

    foreach ($path in $candidates) {
        if ($path -and (Test-Path $path)) {
            return $path
        }
    }
    return $null
}

function Test-DockerReady {
    $null = docker info --format '{{.ServerVersion}}' 2>$null
    return ($LASTEXITCODE -eq 0)
}

function Set-EnvVar {
    param(
        [string]$EnvPath,
        [string]$Key,
        [string]$Value
    )
    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    $lines = [System.IO.File]::ReadAllLines($EnvPath, $utf8NoBom)
    $updated = New-Object System.Collections.Generic.List[string]
    $found = $false
    foreach ($line in $lines) {
        if ($line -match ("^" + [regex]::Escape($Key) + "=")) {
            $updated.Add("$Key=$Value")
            $found = $true
        } else {
            $updated.Add($line)
        }
    }
    if (-not $found) {
        $updated.Add("$Key=$Value")
    }
    [System.IO.File]::WriteAllText($EnvPath, ($updated -join "`n") + "`n", $utf8NoBom)
}

# 1. Check .env
$envPath = Join-Path $RepoRoot ".env"
if (-not (Test-Path $envPath)) {
    Write-Host "[ПОМИЛКА] Файл .env не знайдено у корені проєкту." -ForegroundColor Red
    Write-Host "Скопіюйте .env.example у .env і заповніть BOT_TOKEN та LLM_API_KEY." -ForegroundColor Yellow
    exit 1
}

# 2. Check / auto-start Docker Desktop
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Host "[ПОМИЛКА] Команду 'docker' не знайдено в PATH. Встановіть Docker Desktop." -ForegroundColor Red
    exit 1
}

if (-not (Test-DockerReady)) {
    $dockerExe = Find-DockerDesktopExe
    if (-not $dockerExe) {
        Write-Host "[ПОМИЛКА] Docker не запущено і не вдалося знайти 'Docker Desktop.exe'." -ForegroundColor Red
        Write-Host "Запустіть Docker Desktop вручну й повторіть спробу." -ForegroundColor Yellow
        exit 1
    }

    $running = Get-Process -Name "Docker Desktop" -ErrorAction SilentlyContinue
    if (-not $running) {
        Write-Host "[1/5] Запускаю Docker Desktop..." -ForegroundColor Yellow
        Start-Process -FilePath "explorer.exe" -ArgumentList "`"$dockerExe`"" | Out-Null
    } else {
        Write-Host "[1/5] Docker Desktop уже запускається, чекаю готовності..." -ForegroundColor Yellow
    }

    $maxWaitSec = 150
    $elapsed = 0
    while (-not (Test-DockerReady)) {
        if ($elapsed -ge $maxWaitSec) {
            Write-Host ""
            Write-Host "[ПОМИЛКА] Docker не запустився за $maxWaitSec секунд. Перевірте вікно Docker Desktop." -ForegroundColor Red
            exit 1
        }
        Write-Host -NoNewline "."
        Start-Sleep -Seconds 2
        $elapsed += 2
    }
    Write-Host ""
    Write-Host "[OK] Docker Desktop готовий!" -ForegroundColor Green
} else {
    Write-Host "[1/5] Docker Desktop уже працює." -ForegroundColor Green
}

# 3. Start core services (postgres, backend, scheduler, caddy)
$composeArgs = @("compose", "-f", "docker-compose.yml", "-f", "docker-compose.dev.yml")
$upArgs = $composeArgs + @("up", "-d", "--wait")
if ($Rebuild) {
    $upArgs += "--build"
    Write-Host "[2/5] Перезбираю та запускаю основні сервіси (postgres, backend, scheduler, caddy)..." -ForegroundColor Yellow
} else {
    Write-Host "[2/5] Запускаю основні сервіси (postgres, backend, scheduler, caddy)..." -ForegroundColor Yellow
}
$upArgs += @("postgres", "backend", "scheduler", "caddy")

& docker @upArgs
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ПОМИЛКА] Не вдалося запустити контейнери Docker Compose." -ForegroundColor Red
    exit 1
}

# 4. Start Cloudflare HTTPS tunnel for Telegram Mini App
$tunnelUrl = $null
if (-not $NoTunnel) {
    Write-Host "[3/5] Піднімаю HTTPS-тунель Cloudflare для Telegram Mini App..." -ForegroundColor Yellow
    $caddyId = (& docker @composeArgs ps -q caddy 2>$null | Select-Object -First 1)
    $networkName = "deutsch_bot_default"
    if ($caddyId) {
        $detectedNet = (& docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}}{{end}}' $caddyId 2>$null).Trim()
        if ($detectedNet) {
            $networkName = $detectedNet
        }
    }

    $null = docker rm -f deutsch_bot-tunnel 2>$null
    $null = docker run -d --name deutsch_bot-tunnel --network $networkName cloudflare/cloudflared:latest tunnel --no-autoupdate --url http://caddy:80 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[ПОПЕРЕДЖЕННЯ] Не вдалося підняти Cloudflare-тунель. Бот запуститься без оновлення MINIAPP_URL." -ForegroundColor Yellow
    } else {
        for ($i = 0; $i -lt 30; $i++) {
            $logs = (docker logs deutsch_bot-tunnel 2>&1) -join "`n"
            if ($logs -match "https://[a-z0-9-]+\.trycloudflare\.com") {
                $tunnelUrl = $Matches[0]
                break
            }
            Start-Sleep -Seconds 1
        }
        if ($tunnelUrl) {
            Set-EnvVar -EnvPath $envPath -Key "MINIAPP_URL" -Value $tunnelUrl
            Write-Host "[OK] HTTPS-тунель готовий: $tunnelUrl" -ForegroundColor Green
        } else {
            Write-Host "[ПОПЕРЕДЖЕННЯ] Не вдалося отримати URL тунелю за 30 секунд." -ForegroundColor Yellow
        }
    }
} else {
    Write-Host "[3/5] Пропускаю тунель (--no-tunnel)." -ForegroundColor DarkGray
}

# 5. Start/recreate bot with fresh MINIAPP_URL
Write-Host "[4/5] Запускаю Telegram-бота..." -ForegroundColor Yellow
$botArgs = $composeArgs + @("up", "-d", "--no-deps", "--force-recreate")
if ($Rebuild) {
    $botArgs += "--build"
}
$botArgs += "bot"
& docker @botArgs
if ($LASTEXITCODE -ne 0) {
    Write-Host "[ПОМИЛКА] Не вдалося запустити контейнер bot." -ForegroundColor Red
    exit 1
}

# 6. Quick health check
Write-Host "[5/5] Перевіряю готовність API та бота..." -ForegroundColor Yellow
Start-Sleep -Seconds 3
$healthOk = $false
try {
    $resp = Invoke-WebRequest -UseBasicParsing "http://127.0.0.1:8080/api/health" -TimeoutSec 5
    if ($resp.StatusCode -eq 200) {
        $healthOk = $true
    }
} catch {
    $healthOk = $false
}

$botHandle = ""
for ($j = 0; $j -lt 5; $j++) {
    $botLogs = (& docker @composeArgs logs --tail=15 bot 2>&1) -join "`n"
    if ($botLogs -match "Run polling for bot (@\S+)") {
        $botHandle = $Matches[1]
        break
    }
    Start-Sleep -Seconds 1
}

Write-Host ""
Write-Host "==================================================" -ForegroundColor Green
Write-Host "  УСЕ ГОТОВО! Бот працює у фоні." -ForegroundColor Green
Write-Host "==================================================" -ForegroundColor Green
if ($botHandle) {
    Write-Host "  Telegram-бот:  $botHandle (https://t.me/$($botHandle.TrimStart('@')))"
}
if ($tunnelUrl) {
    Write-Host "  Mini App URL:  $tunnelUrl"
}
if ($healthOk) {
    Write-Host "  API Health:    OK (http://127.0.0.1:8080/api/health)" -ForegroundColor Green
} else {
    Write-Host "  API Health:    перевірте логи (docker compose logs backend)" -ForegroundColor Yellow
}
Write-Host ""
Write-Host "  Це вікно можна закрити — бот продовжить працювати." -ForegroundColor Cyan
Write-Host "  Для зупинки двічі натисніть stop-bot.bat." -ForegroundColor Cyan
exit 0
