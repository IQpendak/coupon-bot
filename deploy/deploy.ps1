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
$script:SudoPassword = $null

if (-not (Test-Path $KeyPath)) { throw "Немає ключа: $KeyPath" }
if ($WithEnv -and -not (Test-Path $localEnv)) { throw "-WithEnv: локальний .env не знайдено ($localEnv)" }

# Виконує команду на сервері. -Sudo: через sudo; якщо NOPASSWD немає, використовуємо
# один раз запитаний пароль і передаємо його в stdin (sudo -S), не зберігаючи на диск.
# -Shell: тіло виконується як скрипт через `bash -s` (багаторядкові блоки, щоб sudo
# діяв на весь блок, а не лише на першу команду).
function Invoke-Remote {
    param([string]$Command, [switch]$Sudo, [switch]$Shell)
    if ($Shell) {
        $Command = $Command.Replace("`r`n", "`n")
        if ($Sudo -and $script:SudoPassword) {
            $payload = $script:SudoPassword + "`n" + $Command
            return ($payload | & $ssh @sshCommon $dest "sudo -S -p '' bash -s")
        }
        $prefix = if ($Sudo) { 'sudo -n bash -s' } else { 'bash -s' }
        return ($Command | & $ssh @sshCommon $dest $prefix)
    }
    if ($Sudo -and $script:SudoPassword) {
        # -t не використовуємо, бо stdin зайнятий паролем
        return ($script:SudoPassword | & $ssh @sshCommon $dest "sudo -S -p '' $Command")
    }
    if ($Sudo) {
        return (& $ssh @sshCommon $dest "sudo -n $Command")
    }
    return (& $ssh @sshCommon $dest $Command)
}

Write-Host "==> Перевіряю доступність ${ServerIp}:$Port" -ForegroundColor Cyan
$tcp = Test-NetConnection -ComputerName $ServerIp -Port $Port -WarningAction SilentlyContinue
if (-not $tcp.TcpTestSucceeded) {
    throw "Сервер ${ServerIp}:$Port не відповідає. Перевір живлення/мережу і повтори запуск."
}

Write-Host '==> Перевіряю sudo на сервері' -ForegroundColor Cyan
$previousErrorActionPreference = $ErrorActionPreference
try {
    # ssh returns a non-zero exit code (and writes stderr) when sudo needs a password.
    $ErrorActionPreference = 'Continue'
    & $ssh @sshCommon $dest 'sudo -n true' 2>$null | Out-Null
    $sudoCheckExitCode = $LASTEXITCODE
}
finally {
    $ErrorActionPreference = $previousErrorActionPreference
}

if ($sudoCheckExitCode -ne 0) {
    Write-Host '    sudo потребує пароля — введи пароль користувача сервера (запит один раз).' -ForegroundColor Yellow
    $secure = Read-Host '    sudo password' -AsSecureString
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToGlobalAllocUnicode($secure)
    $script:SudoPassword = [Runtime.InteropServices.Marshal]::PtrToStringUni($ptr)
    [Runtime.InteropServices.Marshal]::ZeroFreeGlobalAllocUnicode($ptr)
}
else {
    Write-Host '    sudo NOPASSWD — OK'
}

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
    Invoke-Remote -Command "bash /home/$User/setup_server.sh /home/$User/coupon-bot.tar" -Sudo
    if ($LASTEXITCODE -ne 0) { throw 'setup_server.sh завершився з помилкою' }
}
else {
    Write-Host "==> Оновлення: sudo $Updater" -ForegroundColor Green
    Invoke-Remote -Command "$Updater /home/$User/coupon-bot.tar" -Sudo
    if ($LASTEXITCODE -ne 0) { throw "$Updater завершився з помилкою" }
}

Write-Host '==> Дозвіл на оновлювач (sudoers, якщо ще немає)' -ForegroundColor Cyan
Invoke-Remote -Sudo -Shell -Command @"
set -e
install -o root -g root -m 755 /opt/coupon-bot/deploy/update.sh /usr/local/bin/coupon-bot-update
echo '$User ALL=(ALL) NOPASSWD: $Updater' > /tmp/coupon-bot-deploy.sudoers
visudo -cf /tmp/coupon-bot-deploy.sudoers
install -o root -g root -m 440 /tmp/coupon-bot-deploy.sudoers /etc/sudoers.d/coupon-bot-deploy
rm -f /tmp/coupon-bot-deploy.sudoers
echo '    sudoers: OK'
if [ -f /opt/coupon-bot/.env ] && python3 - /opt/coupon-bot/.env <<'PY'
from pathlib import Path
import sys

env_file = Path(sys.argv[1])
lines = env_file.read_text(encoding="utf-8").splitlines()
changed = False
found = False
for index, line in enumerate(lines):
    key, separator, value = line.partition("=")
    if separator and key.strip() == "ADMITAD_FALLBACK_COUPONS_PATH":
        found = True
        if value.strip().strip("\"'") != "":
            lines[index] = f"{key}="
            changed = True
if not found:
    lines.append("ADMITAD_FALLBACK_COUPONS_PATH=")
    changed = True
if not changed:
    raise SystemExit(1)
env_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
then
  echo '    fallback Admitad очищено в серверному .env'
  systemctl restart coupon-bot
fi
"@

if ($WithEnv) {
    Write-Host '==> Кладаю .env на місце і перезапускаю сервіс' -ForegroundColor Yellow
    Invoke-Remote -Sudo -Shell -Command @"
set -e
install -o couponbot -g couponbot -m 600 /home/$User/coupon-bot.env.new /opt/coupon-bot/.env
rm -f /home/$User/coupon-bot.env.new
systemctl restart coupon-bot
"@
    if ($LASTEXITCODE -ne 0) { throw 'не вдалося оновити .env на сервері' }
}

Write-Host '==> Стан сервісу' -ForegroundColor Cyan
Invoke-Remote -Command 'systemctl is-active coupon-bot; systemctl show coupon-bot -p ActiveEnterTimestamp'
Write-Host "Готово. Логи: ssh -i `"$KeyPath`" -p $Port $dest `"journalctl -u coupon-bot -n 100 --no-pager`"" -ForegroundColor Green
