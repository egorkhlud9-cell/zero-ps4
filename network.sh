#!/bin/bash
# Optional web access for the existing ZERO PS4 Hub LAN. No boot changes.
set -Eeuo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
unit=zero-ps4-web
state=/run/zero-ps4-web
table=zero_ps4
[[ $EUID == 0 ]] || { echo "sudo bash network.sh on|off|status"; exit 1; }

restore() {
    [[ -s "$state/before.nft" ]] || return 0
    local failed=0
    for dev in eth0 wlan0; do
        if [[ -e /proc/sys/net/ipv4/conf/$dev/forwarding ]]; then
            sysctl -q -w "net.ipv4.conf.$dev.forwarding=$(cat "$state/$dev")" || failed=1
        fi
    done
    {
        if nft list table inet "$table" >/dev/null 2>&1; then
            echo "delete table inet $table"
        fi
        cat "$state/before.nft"
    } | nft -f - || failed=1
    if ((failed)); then
        echo "Ошибка восстановления сети. Проверь sudo nft list table inet zero_ps4" >&2
        return 1
    fi
    rm -f "$state/before.nft"
    echo "Восстановлены исходные правила"
}

rules() {
    cat <<'NFT'
delete table inet zero_ps4
table inet zero_ps4 {
    set web_ok {
        type ipv4_addr
        flags timeout
        timeout 45s
    }
    chain dns {
        type nat hook prerouting priority -105; policy accept;
        iifname "eth0" ip saddr 10.77.0.2 udp dport 53 redirect to :1053
        iifname "eth0" ip saddr 10.77.0.2 tcp dport 53 redirect to :1053
    }
    chain input {
        type filter hook input priority -10; policy accept;
        iifname != { "eth0", "lo" } ip daddr 10.77.0.1 meta l4proto { tcp, udp } th dport 1053 drop
        iifname "eth0" meta l4proto { tcp, udp } th dport 53 drop
        iifname "eth0" ct state established,related accept
        iifname "eth0" udp dport 67 accept
        iifname "eth0" ip saddr 10.77.0.2 ip daddr 10.77.0.1 tcp dport { 1053, 8777 } accept
        iifname "eth0" ip saddr 10.77.0.2 ip daddr 10.77.0.1 udp dport 1053 accept
        iifname "eth0" ip protocol icmp accept
        iifname "eth0" counter drop
    }
    chain forward {
        type filter hook forward priority -100; policy accept;
        iifname "eth0" ip daddr { 0.0.0.0/8, 10.0.0.0/8, 100.64.0.0/10, 127.0.0.0/8, 169.254.0.0/16, 172.16.0.0/12, 192.168.0.0/16, 224.0.0.0/3 } drop
        iifname "eth0" oifname "wlan0" ip saddr @web_ok tcp dport { 80, 443 } ct state new,established counter accept
        iifname "wlan0" oifname "eth0" ip daddr @web_ok ct state established,related counter accept
        iifname "eth0" counter drop
        oifname "eth0" counter drop
NFT
    if [[ $(cat "$state/wlan0") == 0 ]]; then
        echo '        iifname "wlan0" counter drop'
    fi
    cat <<'NFT'
    }
    chain post {
        type nat hook postrouting priority 100; policy accept;
        iifname "eth0" oifname "wlan0" ip saddr 10.77.0.2 masquerade
    }
}
NFT
}

check_dns() {
    python3 -I - "$@" <<'PY'
import os, socket, struct, sys
def query(domain):
    ident = os.urandom(2)
    question = b"".join(bytes([len(s)]) + s.encode() for s in domain.split("."))
    packet = ident + struct.pack("!5H", 256, 1, 0, 0, 0) + question + bytes.fromhex("0000010001")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(4)
        sock.connect(("10.77.0.1", 1053))
        sock.send(packet)
        data = sock.recv(4096)
    if len(data) < 12 or data[:2] != ident or not data[2] & 128:
        raise SystemExit("Некорректный ответ DNS")
    return data[3] & 15, int.from_bytes(data[6:8], "big")
for domain in ("playstation.com", "update.playstation.net", "sony.com"):
    if query(domain) != (3, 0):
        raise SystemExit("Проверка DNS-фильтра не прошла")
if len(sys.argv) > 1:
    code, answers = query("example.org")
    if code or not answers:
        raise SystemExit("Нет внешнего DNS через wlan0")
PY
}

run_web() {
    umask 077
    ip -4 -o addr show dev eth0 | grep -q ' 10.77.0.1/24 '
    ip -4 route get 1.1.1.1 | grep -q 'dev wlan0'
    nft -y list table inet "$table" > "$state/snapshot"
    python3 -I - "$state/snapshot" <<'PY'
import re, sys
with open(sys.argv[1]) as f:
    rules = " ".join(f.read().split())
rules = re.sub(r"counter packets [0-9]+ bytes [0-9]+ ", "", rules)
if rules != ('table inet zero_ps4 { chain forward { type filter hook forward priority -100; policy accept; '
             'iifname "eth0" drop oifname "eth0" drop } }'):
    raise SystemExit("Правила отличаются от штатных. Оставляю сеть без изменений.")
PY
    for dev in eth0 wlan0; do
        sysctl -n "net.ipv4.conf.$dev.forwarding" > "$state/$dev"
    done
    rules > "$state/web.nft"
    nft -c -f "$state/web.nft"
    local args=(--conf-file=/dev/null --keep-in-foreground --pid-file=
        --port=1053 --bind-interfaces --listen-address=10.77.0.1
        --no-hosts --no-resolv --server=1.1.1.1 --server=9.9.9.9
        --stop-dns-rebind --filter-AAAA --cache-size=256)
    for domain in playstation.net playstation.com playstation.org playstationnetwork.com sony.com sony.net sonyentertainmentnetwork.com sonyinteractive.com sie.com scei.co.jp; do
        args+=("--address=/$domain/")
    done
    dnsmasq "${args[@]}" &
    local dns=$!
    sleep 1
    kill -0 "$dns"
    check_dns external
    mv "$state/snapshot" "$state/before.nft"
    nft -f "$state/web.nft"
    sysctl -q -w net.ipv4.conf.eth0.forwarding=1 net.ipv4.conf.wlan0.forwarding=1
    while kill -0 "$dns"; do
        check_dns
        nft -f - <<'NFT'
flush set inet zero_ps4 web_ok
add element inet zero_ps4 web_ok { 10.77.0.2 }
NFT
        touch "$state/ready"
        sleep 15
    done
    exit 1
}

case ${1:-status} in
    on)
        if systemctl is-active --quiet "$unit"; then
            echo "Режим уже запущен"
            exit 0
        fi
        install -d -m 700 "$state"
        [[ ! -e "$state/before.nft" ]] || { echo "Сначала запусти off"; exit 1; }
        rm -f "$state/ready"
        if [[ ! "$0" -ef "$state/network.sh" ]]; then install -m 700 "$0" "$state/network.sh"; fi
        systemd-run --collect --unit="$unit" --property=Type=exec \
            --property=BindsTo=zero-ps4-firewall.service \
            --property=After=zero-ps4-firewall.service \
            --property="ExecStopPost=/bin/bash $state/network.sh restore" \
            /bin/bash "$state/network.sh" run
        for i in {1..25}; do
            sleep 1
            systemctl is-active --quiet "$unit" || break
            if [[ -f "$state/ready" ]]; then
                echo "DNS проверен. Включён веб-доступ PS4 до перезагрузки"
                exit 0
            fi
        done
        systemctl stop "$unit" || true
        journalctl -u "$unit" -n 15 --no-pager
        exit 1
        ;;
    off)
        if systemctl is-active --quiet "$unit"; then systemctl stop "$unit"; fi
        restore
        nft list table inet "$table"
        ;;
    status)
        systemctl is-active "$unit" || true
        nft list table inet "$table"
        ;;
    run) run_web ;;
    restore) restore ;;
    *) echo "on | off | status"; exit 2 ;;
esac
