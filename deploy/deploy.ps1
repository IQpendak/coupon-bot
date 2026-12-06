# Деплой Coupon Bot з Windows на сервер: git archive -> scp -> sudo coupon-bot-update.
# Потрібні: SSH-ключ на сервері в authorized_keys і sudoers-правило NOPASSWD
# на /usr/local/bin/coupon-bot-update (див. deploy/update.sh і DEPLOY.md).
#
# Запуск:
#   .\deploy\deploy.ps1                                  # оновлення 192.168.0.103/green128
#   .\deploy\deploy.ps1 -FirstInstall                    # перше встановлення (setup_server.sh)
#   .\deploy\deploy.ps1 -ServerIp 1.2.3.4 -User deploy   # інший сервер
#   .\deploy\deploy.ps1 -WithEnv                         # разом з локальним .env (секрети!)
param(
    [string]$ServerIp = '192.168.0.103',
    [string]$User = 'green128',
    [int]$Port = 22,
    [string]$KeyPath = "$env:USERPROFILE\.ssh\discount_bot_deploy",
    [string]$Updater = '/usr/local/bin/coupon-bot-update',
    [switch]$FirstInstall,
    [switch]$WithEnv
)

$ErrorActionPreference = 'Stop'
$git = 'C:\Program Files\Git\cmd\git.exe'
$ssh = 'C:\Windows\System32\OpenSSH\ssh.exe'
$scp = 'C:\Windows\System32\OpenSSH\scp.exe'
$root = Split-Path -Parent $PSScriptRoot
$tar = Join-Path $env:TEMP 'coupon-bot.tar'
$localEnv = Join-Path $root '.env'
# ssh використовує -p для порту, scp — -P
$sshCommon = @('-i', $KeyPath, '-o', 'BatchMode=yes', '-p', "$Port")
$scpCommon = @('-i', $KeyPath, '-o', 'BatchMode=yes', '-P', "$Port")
$dest = "$User@$ServerIp"

if (-not (Test-Path $KeyPath)) { throw "Немає ключа: $KeyPath" }
if ($WithEnv -and -not (Test-Path $localEnv)) { throw "-WithEnv: локальний .env не знайдено ($localEnv)" }

Write-Host '==> Архівую поточний HEAD (git archive)' -ForegroundColor Cyan
Push-Location $root
try {
    $head = (& $git rev-parse --short HEAD).Trim()
    & $git archive --format=tar -o $tar HEAD
}
finally { Pop-Location }
if (-not (Test-Path $tar)) { throw 'git archive не створив архів' }
Write-Host "    HEAD=$head, archive=$tar"

if ($WithEnv) {
    Write-Host '==> Копіюю .env з секретами (у git його немає)' -ForegroundColor Yellow
    & $scp @scpCommon $localEnv "${dest}:coupon-bot.env.new"
    if ($LASTEXITCODE -ne 0) { throw 'scp .env не вдався' }
}

Write-Host '==> Копіюю архів на сервер' -ForegroundColor Cyan
& $scp @scpCommon $tar "${dest}:"
if ($LASTEXITCODE -ne 0) { throw 'scp архіву не вдався' }

if ($FirstInstall) {
    Write-Host '==> Перше встановлення: setup_server.sh' -ForegroundColor Green
    & $scp @scpCommon (Join-Path $root 'deploy\setup_server.sh') "${dest}:"
    if ($LASTEXITCODE -ne 0) { throw 'scp setup_server.sh не вдався' }
    & $ssh @sshCommon -t $dest "sudo bash /home/$User/setup_server.sh /home/$User/coupon-bot.tar"
    if ($LASTEXITCODE -ne 0) { throw 'setup_server.sh завершився з помилкою' }
}
else {
    Write-Host "==> Оновлення: sudo $Updater" -ForegroundColor Green
    & $ssh @sshCommon -t $dest "sudo $Updater /home/$User/coupon-bot.tar"
    if ($LASTEXITCODE -ne 0) { throw "$Updater завершився з помилкою" }
}

if ($WithEnv) {
    Write-Host '==> Кладаю .env на місце і перезапускаю сервіс' -ForegroundColor Yellow
    & $ssh @sshCommon -t $dest "sudo install -o couponbot -g couponbot -m 600 /home/$User/coupon-bot.env.new /opt/coupon-bot/.env && rm -f /home/$User/coupon-bot.env.new && sudo systemctl restart coupon-bot"
    if ($LASTEXITCODE -ne 0) { throw 'не вдалося оновити .env на сервері' }
}

Write-Host '==> Стан сервісу' -ForegroundColor Cyan
& $ssh @sshCommon $dest "systemctl is-active coupon-bot; systemctl show coupon-bot -p ActiveEnterTimestamp; test -f /opt/coupon-bot/.env && grep -c . /opt/coupon-bot/.env"
Write-Host "Готово. Логи: ssh -i `"$KeyPath`" -p $Port $dest `"journalctl -u coupon-bot -n 100 --no-pager`"" -ForegroundColor Green
