#!/bin/bash
set -Eeuo pipefail
cd "$(dirname "$0")"
[[ $EUID = 0 ]] || { echo "sudo bash install.sh"; exit 1; }
exec 9>/run/zero-ps4-install.lock
flock -n 9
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
/usr/bin/python3 -B -m unittest -q test_hub
if ! id zero-ps4 >/dev/null 2>&1; then
    useradd --system --user-group --no-create-home --shell /usr/sbin/nologin zero-ps4
fi
install -d -m 750 -o zero-ps4 -g zero-ps4 "$packages"
mkdir -p /etc/zero-ps4
if [[ ! -e "$token" ]]; then
    (umask 077; /usr/bin/python3 -c 'import secrets; print(secrets.token_hex(8))' > "$token")
fi
chown root:zero-ps4 "$token"
chmod 640 "$token"
stage=$(mktemp -d /opt/zero-stage.XXXXXX)
chmod 755 "$stage"
install -m 644 server.py index.html jobs.py download.py display.py "$stage/"
runuser -u zero-ps4 -- /usr/bin/python3 -B -I -c '
import sys
sys.path.insert(0,sys.argv[1])
import server
assert server.ROOT.is_dir() and server.os.access(server.ROOT,server.os.W_OK)
' "$stage"
backup=$(mktemp -d "$backups/release.XXXXXX")
if [[ -f "$service" ]]; then cp -a "$service" "$backup/unit"; fi
if [[ -d "$app" ]]; then cp -a "$app" "$backup/app"; fi
if systemctl is-active --quiet "$unit"; then touch "$backup/running"; fi
if systemctl is-enabled --quiet "$unit"; then touch "$backup/enabled"; fi
touch "$backup/complete"
trap 'trap - ERR; echo "Ошибка обновления, возврат к предыдущей версии"; restore "$backup"; exit 1' ERR
if [[ -f "$backup/running" ]]; then systemctl stop "$unit"; fi
if [[ -d "$app" ]]; then mv "$app" "$(mktemp -d /opt/zero-saved.XXXXXX)/app"; fi
mv "$stage" "$app"
install -m 644 "$unit" "$service"
if systemctl cat zero-ps4-firewall.service >/dev/null 2>&1; then
    sed -i '/^After=/a Requires=zero-ps4-firewall.service' "$service"
fi
systemctl daemon-reload
systemctl enable --now "$unit"
/usr/bin/python3 - <<'PY'
import json, time, urllib.request
for _ in range(15):
    try:
        with urllib.request.urlopen("http://127.0.0.1:8777/api/status", timeout=5) as r:
            if json.load(r).get("version") == "1.0":
                break
    except (OSError,ValueError):
        pass
    time.sleep(1)
else:
    raise SystemExit("Ошибка проверки API")
PY
systemctl is-active --quiet "$unit"
ln -sfnT "$backup" "$backups/previous"
trap - ERR
echo "ZERO PS4 Hub готов. PIN управления можно посмотреть командой sudo cat /etc/zero-ps4/token"
