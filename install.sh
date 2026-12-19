#!/bin/bash
set -Eeuo pipefail
cd "$(dirname "$0")"
[[ $EUID = 0 ]] || { echo "sudo bash install.sh"; exit 1; }
exec 9>/run/zero-ps4-install.lock
flock -n 9 || { echo "Установка уже запущена"; exit 1; }
step="Подготовка"
trap 'echo "Сбой до замены сервиса. Этап $step, строка $LINENO" >&2' ERR
unit=zero-ps4-hub.service
service=/etc/systemd/system/$unit
app=/opt/zero-ps4
packages=/srv/zero-ps4/packages
token=/etc/zero-ps4/token
backups=/var/backups/zero-ps4
install -d -m 700 "$backups"

restore() {
    local src=$1
    test -f "$src/complete"
    systemctl stop "$unit" || true
    if [[ -d "$app" ]]; then
        mv "$app" "$(mktemp -d /opt/zero-saved.XXXXXX)/app"
    fi
    if [[ -d "$src/app" ]]; then cp -a "$src/app" "$app"; fi
    if [[ -f "$src/unit" ]]; then
        cp -a "$src/unit" "$service"
    else
        systemctl disable "$unit" || true
        rm -f "$service"
    fi
    systemctl daemon-reload
    if [[ -f "$src/enabled" ]]; then
        systemctl enable "$unit"
    elif [[ -f "$src/unit" ]]; then
        systemctl disable "$unit"
    fi
    if [[ -f "$src/running" ]]; then systemctl start "$unit"; fi
}
if [[ ${1:-} = rollback ]]; then
    restore "$backups/previous"
    exit
fi
step="Проверка Python"
echo "ZERO PS4 Hub 1.0.1 · $step"
/usr/bin/python3 -I -c 'import sys; assert sys.version_info >= (3, 10), sys.version'
step="Права службы"
if ! id zero-ps4 >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin zero-ps4
fi
if ! getent group zero-ps4 >/dev/null; then
    groupadd --system zero-ps4
    usermod -aG zero-ps4 zero-ps4
fi
install -d -m 750 -o zero-ps4 -g zero-ps4 "$packages"
mkdir -p /etc/zero-ps4
if [[ ! -e "$token" ]]; then
    (umask 077; /usr/bin/python3 -c 'import secrets; print(secrets.token_hex(8))' > "$token")
fi
chown root:zero-ps4 "$token"
chmod 640 "$token"
step="Проверка сборки под пользователем службы"
echo "$step"
source_dir=$PWD
stage=$(mktemp -d /opt/zero-stage.XXXXXX)
chmod 755 "$stage"
install -m 644 server.py index.html jobs.py download.py display.py test_hub.py "$stage/"
(
    cd "$stage"
    runuser -u zero-ps4 -- /usr/bin/python3 -B -m unittest -q test_hub
)
cd "$stage"

runuser -u zero-ps4 -- /usr/bin/python3 -B -I -c '
import sys
sys.path.insert(0,sys.argv[1])
import server
assert server.ROOT.is_dir() and server.os.access(server.ROOT,server.os.W_OK)
' "$stage"
cd "$source_dir"
step="Резервная копия"
backup=$(mktemp -d "$backups/release.XXXXXX")
if [[ -f "$service" ]]; then cp -a "$service" "$backup/unit"; fi
if [[ -d "$app" ]]; then cp -a "$app" "$backup/app"; fi
if systemctl is-active --quiet "$unit"; then touch "$backup/running"; fi
if systemctl is-enabled --quiet "$unit"; then touch "$backup/enabled"; fi
touch "$backup/complete"
failed() {
    trap - ERR
    echo "Сбой на этапе $step, строка $1. Возвращаю предыдущую версию" >&2
    journalctl -u "$unit" -n 12 --no-pager >&2 || true
    restore "$backup"
    exit 1
}
trap 'failed "$LINENO"' ERR
step="Замена службы"
echo "$step"
if [[ -f "$backup/running" ]]; then systemctl stop "$unit"; fi
if [[ -d "$app" ]]; then mv "$app" "$(mktemp -d /opt/zero-saved.XXXXXX)/app"; fi
mv "$stage" "$app"
if [[ ${1:-} = --rotate-pin ]]; then
    step="Замена PIN"
    fresh=$(mktemp "$token.XXXXXXXX")
    /usr/bin/python3 -I -c 'import secrets; print(secrets.token_hex(8))' > "$fresh"
    chown root:zero-ps4 "$fresh"
    chmod 640 "$fresh"
    mv -f "$fresh" "$token"
    echo "PIN заменён"
fi
install -m 644 "$unit" "$service"
if systemctl cat zero-ps4-firewall.service >/dev/null 2>&1; then
    sed -i '/^After=/a Requires=zero-ps4-firewall.service' "$service"
fi
systemctl daemon-reload
step="Запуск systemd"
systemctl enable "$unit"
systemctl reset-failed "$unit" || true
systemctl restart "$unit"
step="Проверка версии на порту 8777"
/usr/bin/python3 - <<'PY'
import json, time, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
last = "нет ответа"
for _ in range(10):
    try:
        with opener.open("http://127.0.0.1:8777/api/status", timeout=5) as r:
            info = json.load(r)
            last = info.get("version", "старый API")
            if last == "1.0.1" and {"jobs","catalog","packages"} <= info.keys():
                print("OK · Hub 1.0.1 · пакетов",len(info["packages"]))
                break
    except (OSError,ValueError) as error:
        last = str(error)
    time.sleep(1)
else:
    raise SystemExit(f"Ошибка проверки API, последний ответ {last}")
PY
systemctl is-active --quiet "$unit"
ln -sfnT "$backup" "$backups/previous"
trap - ERR
echo "ZERO PS4 Hub готов. PIN управления можно посмотреть командой sudo cat /etc/zero-ps4/token"
