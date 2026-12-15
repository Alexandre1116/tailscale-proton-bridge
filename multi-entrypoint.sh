#!/bin/bash
# shellcheck disable=SC2004
#
# Exit-node supervisor.
#
# Every directory under $PROFILE_ROOT with a profile.env is one exit node: its
# own VPN tunnel plus its own tailscaled identity. The supervisor re-reads that
# directory every few seconds, so the Web UI can add, change, switch off,
# switch on and remove nodes while the container keeps running and the other
# nodes keep carrying traffic.
#
# profile.env keys: ID, NAME, VPN_TYPE (auto|wireguard|openvpn), TS_HOSTNAME,
# TS_EXTRA_ARGS, ENABLED (0 = switched off), LEGACY (1 = the node that is
# configured through .env and ./vpn/wireguard|openvpn, as in v0.2.x).
# When those legacy files exist and no profile called "main" does, a "main"
# node is created in memory, so existing installs keep the same exit node,
# the same Tailscale identity and the same hostname.

set -u
umask 077

PROFILE_ROOT="${PROFILE_ROOT:-/etc/bridge-profiles}"
STATUS_DIR="${STATUS_DIR:-/var/run/bridge-status}"
STATUS_FILE="$STATUS_DIR/status.json"
TRAFFIC_FILE="$STATUS_DIR/traffic.json"
STATE_ROOT="${TS_STATE_ROOT:-/var/lib/tailscale}"
SOCKET_DIR="${TS_SOCKET_DIR:-/var/run/tailscale}"
RUN_DIR="${BRIDGE_RUN_DIR:-/tmp}"
SLOTS_FILE="$RUN_DIR/bridge-slots"
LEGACY_WG_DIR="${LEGACY_WG_DIR:-/etc/wireguard}"
LEGACY_OVPN_DIR="${LEGACY_OVPN_DIR:-/etc/openvpn}"
MAX_SLOTS="${MAX_SLOTS:-24}"
RETRY_DELAY="${PROFILE_RETRY_DELAY:-60}"
VPN_CHECK_INTERVAL="${VPN_CHECK_INTERVAL:-30}"
VPN_FAILURE_THRESHOLD="${VPN_FAILURE_THRESHOLD:-3}"
VPN_HEALTHCHECK_URL="${VPN_HEALTHCHECK_URL:-https://api.ipify.org}"
# Lista de URLs (separados por espaços) testada antes de declarar um perfil em falha.
VPN_HEALTHCHECK_URLS="${VPN_HEALTHCHECK_URLS:-${VPN_HEALTHCHECK_URL} https://checkip.amazonaws.com https://ifconfig.me/ip}"
# Orçamento repartido pelas URLs: com vários perfis, o ciclo de monitorização
# não pode ficar 10s por sonda x URLs x perfis.
probe_budget=${HEALTHCHECK_BUDGET_SECONDS:-18}
probe_url_count=0
for _probe_url in $VPN_HEALTHCHECK_URLS; do
    probe_url_count=$((probe_url_count + 1))
done
[ "$probe_url_count" -gt 0 ] || probe_url_count=1
probe_max_time=$((probe_budget / probe_url_count))
[ "$probe_max_time" -ge 2 ] || probe_max_time=2
STATUS_UPDATE_INTERVAL="${STATUS_UPDATE_INTERVAL:-2}"
TS_PORT="${TS_PORT:-41641}"
# Tailscale's own WireGuard UDP (the underlay) leaves through the local network
# instead of the VPN tunnel. The provider's NAT changes the mapping per
# destination, which forces every peer onto a DERP relay. Only each node's fixed
# UDP source port (TS_PORT + slot) is routed outside the tunnel; client traffic,
# DNS, control plane and DERP still use the VPN.
TS_DIRECT_UNDERLAY="${TS_DIRECT_UNDERLAY:-1}"
UNDERLAY_TABLE="51900"
UNDERLAY_RULE_PRIORITY="5200"
UNDERLAY_READY=0

# shellcheck source=lib/vpn-files.sh
. /usr/local/lib/vpn-files.sh

mkdir -p "$STATUS_DIR" "$STATE_ROOT" "$SOCKET_DIR" "$RUN_DIR"

# Slot i owns: interfaces vpn<i> and ts<i>, routing table 100+i and UDP port TS_PORT+i.
declare -A SLOT_OF=()
declare -a PROFILE_IDS=() PROFILE_NAMES=() PROFILE_TYPES=() PROFILE_HOSTNAMES=() PROFILE_EXTRAS=()
declare -a PROFILE_ENABLED=() PROFILE_LEGACY=() PROFILE_SIGS=() PROFILE_DIRS=() PROFILE_ERRORS=()
declare -a VPN_INTERFACES=() TS_INTERFACES=() TS_SOCKETS=() TS_PIDS=() VPN_PIDS=()
declare -a PROFILE_STATES=() PROFILE_AUTH_URLS=() PROFILE_FAILURES=() PROFILE_TABLES=()
declare -a PROFILE_UP_PIDS=() PROFILE_FIREWALL_CONFIGURED=() PROFILE_PROBE_IPS=()
declare -a PROFILE_RETRY_AT=() PROFILE_IPS=()
TELEMETRY_PID=""

json_escape() {
    printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'
}

metadata_value() {
    local file="$1" key="$2"
    [ -f "$file" ] || return 0
    sed -n "s/^${key}=//p" "$file" | head -n1
}

read_secret() {
    local path="$1"
    if [ -n "$path" ] && [ -r "$path" ]; then
        tr -d '\r\n' < "$path"
    fi
    return 0
}

# Reads with the shell's own `read`: this runs every couple of seconds for
# every node, and a fork per counter adds up.
interface_stat() {
    local interface="$1" stat="$2" value=0
    local path="/sys/class/net/${interface}/statistics/${stat}"
    if [ -n "$interface" ] && [ -r "$path" ]; then
        read -r value < "$path" 2>/dev/null || value=0
    fi
    printf '%s' "${value:-0}"
}

# The telemetry writer is a separate process and cannot see this shell's
# arrays. The slots file tells it which interfaces exist right now.
write_slots_file() {
    local tmp="$SLOTS_FILE.tmp.$$" i
    : > "$tmp"
    for i in "${!PROFILE_IDS[@]}"; do
        printf '%s %s %s\n' "${PROFILE_IDS[$i]}" "${VPN_INTERFACES[$i]}" "${TS_INTERFACES[$i]}" >> "$tmp"
    done
    mv -f "$tmp" "$SLOTS_FILE"
}

active_exit_node_clients() {
    # Count unique Tailscale source addresses in forwarded conntrack entries.
    # The count covers every exit node served by this container.
    if ! command -v conntrack >/dev/null 2>&1; then
        echo 0
        return
    fi

    conntrack -L -f ipv4 2>/dev/null | awk '
        function is_tailscale_ip(ip, parts, second_octet) {
            if (split(ip, parts, ".") != 4 || parts[1] != "100") return 0
            second_octet = parts[2] + 0
            return second_octet >= 64 && second_octet <= 127
        }
        {
            for (i = 1; i <= NF; i++) {
                if ($i ~ /^src=/) {
                    ip = substr($i, 5)
                    if (is_tailscale_ip(ip)) clients[ip] = 1
                    break
                }
            }
        }
        END {
            count = 0
            for (ip in clients) count++
            print count + 0
        }
    '
}

# --- telemetry ---------------------------------------------------------------
#
# traffic.json  live counters, rewritten every STATUS_UPDATE_INTERVAL seconds.
# recent.tsv    "<epoch ms> <rx bytes> <tx bytes>" per sample: bytes moved since
#               the previous sample. Feeds the live chart; the last
#               RECENT_SAMPLES lines are kept.
# usage.tsv     "<YYYY-MM-DD> <rx bytes> <tx bytes>" per day, kept for
#               USAGE_KEEP_DAYS days. Feeds the 30/60/90-day totals. It lives in
#               the status volume, so it survives container recreation and
#               updates. Bytes are counted on the VPN side: rx = downloaded
#               through the VPN, tx = uploaded.
USAGE_FILE="$STATUS_DIR/usage.tsv"
RECENT_FILE="$STATUS_DIR/recent.tsv"
RECENT_SAMPLES="${RECENT_SAMPLES:-150}"
USAGE_KEEP_DAYS="${USAGE_KEEP_DAYS:-400}"
USAGE_FLUSH_SECONDS="${USAGE_FLUSH_SECONDS:-20}"

flush_usage() {
    local day="$1" rx="$2" tx="$3" tmp="$USAGE_FILE.tmp.$$" cutoff
    cutoff=$(date -u -d "@$(( $(date +%s) - USAGE_KEEP_DAYS * 86400 ))" +%Y-%m-%d)
    {
        if [ -f "$USAGE_FILE" ]; then
            awk -v d="$day" -v c="$cutoff" 'NF == 3 && $1 != d && $1 >= c' "$USAGE_FILE"
        fi
        printf '%s %s %s\n' "$day" "$rx" "$tx"
    } > "$tmp"
    chmod 0644 "$tmp"
    mv -f "$tmp" "$USAGE_FILE"
}

# One sample per tick: write traffic.json, and add the bytes moved since the
# last sample to the live chart and to today's total.
telemetry_writer() {
    local -A prev_rx=() prev_tx=()
    local day="" day_rx=0 day_tx=0 last_flush=$SECONDS trimmed=0
    local id vpn_if ts_if v_rx v_tx v_rxp v_txp t_rx t_tx t_rxp t_txp key
    local vrx vtx vrxp vtxp trx ttx trxp ttxp nodes sep d_rx d_tx step_rx step_tx
    local stamp now_ms exit_node_clients today line tmp

    while true; do
        vrx=0; vtx=0; vrxp=0; vtxp=0; trx=0; ttx=0; trxp=0; ttxp=0
        nodes=""; sep=""; step_rx=0; step_tx=0
        if [ -r "$SLOTS_FILE" ]; then
            while read -r id vpn_if ts_if; do
                [ -n "$id" ] || continue
                v_rx=$(interface_stat "$vpn_if" rx_bytes)
                v_tx=$(interface_stat "$vpn_if" tx_bytes)
                v_rxp=$(interface_stat "$vpn_if" rx_packets)
                v_txp=$(interface_stat "$vpn_if" tx_packets)
                t_rx=$(interface_stat "$ts_if" rx_bytes)
                t_tx=$(interface_stat "$ts_if" tx_bytes)
                t_rxp=$(interface_stat "$ts_if" rx_packets)
                t_txp=$(interface_stat "$ts_if" tx_packets)
                vrx=$((vrx + v_rx)); vtx=$((vtx + v_tx)); vrxp=$((vrxp + v_rxp)); vtxp=$((vtxp + v_txp))
                trx=$((trx + t_rx)); ttx=$((ttx + t_tx)); trxp=$((trxp + t_rxp)); ttxp=$((ttxp + t_txp))
                nodes="${nodes}${sep}\"${id}\": {\"vpn_rx\": \"${v_rx}\", \"vpn_tx\": \"${v_tx}\"}"
                sep=", "
                # A node that restarted has a fresh interface: its counters start
                # again from zero, so the whole current value is new traffic.
                key="${id}:${vpn_if}"
                d_rx=$((v_rx - ${prev_rx[$key]:-0})); [ "$d_rx" -ge 0 ] || d_rx=$v_rx
                d_tx=$((v_tx - ${prev_tx[$key]:-0})); [ "$d_tx" -ge 0 ] || d_tx=$v_tx
                prev_rx[$key]=$v_rx; prev_tx[$key]=$v_tx
                step_rx=$((step_rx + d_rx)); step_tx=$((step_tx + d_tx))
            done < "$SLOTS_FILE"
        fi

        stamp=$(date -u +%Y-%m-%dT%H:%M:%SZ)
        exit_node_clients=$(active_exit_node_clients)
        tmp="${TRAFFIC_FILE}.tmp.$$"
        cat > "$tmp" <<JSON
{
  "tailscale_rx_bytes": "${trx}",
  "tailscale_tx_bytes": "${ttx}",
  "tailscale_rx_packets": "${trxp}",
  "tailscale_tx_packets": "${ttxp}",
  "vpn_rx_bytes": "${vrx}",
  "vpn_tx_bytes": "${vtx}",
  "vpn_rx_packets": "${vrxp}",
  "vpn_tx_packets": "${vtxp}",
  "nodes": {${nodes}},
  "exit_node_clients": ${exit_node_clients},
  "traffic_updated": "$stamp"
}
JSON
        chmod 0644 "$tmp"
        mv -f "$tmp" "$TRAFFIC_FILE"

        # Live chart: one line per sample, trimmed now and then.
        now_ms=${EPOCHREALTIME/./}
        now_ms=$((now_ms / 1000))
        printf '%s %s %s\n' "$now_ms" "$step_rx" "$step_tx" >> "$RECENT_FILE"
        trimmed=$((trimmed + 1))
        if [ "$trimmed" -ge 50 ]; then
            trimmed=0
            tmp="$RECENT_FILE.tmp.$$"
            tail -n "$RECENT_SAMPLES" "$RECENT_FILE" > "$tmp" && chmod 0644 "$tmp" && mv -f "$tmp" "$RECENT_FILE"
        fi

        # Daily total. After a container restart, continue today's number.
        today=$(date -u +%Y-%m-%d)
        if [ "$today" != "$day" ]; then
            if [ -n "$day" ]; then
                flush_usage "$day" "$day_rx" "$day_tx"
            fi
            day="$today"; day_rx=0; day_tx=0
            if [ -f "$USAGE_FILE" ]; then
                line=$(awk -v d="$day" '$1 == d {print $2, $3; exit}' "$USAGE_FILE")
                if [ -n "$line" ]; then
                    day_rx=${line%% *}; day_tx=${line##* }
                fi
            fi
        fi
        day_rx=$((day_rx + step_rx)); day_tx=$((day_tx + step_tx))
        if [ $((SECONDS - last_flush)) -ge "$USAGE_FLUSH_SECONDS" ]; then
            flush_usage "$day" "$day_rx" "$day_tx"
            last_flush=$SECONDS
        fi
        sleep "$STATUS_UPDATE_INTERVAL"
    done
}

node_ip() {
    local i="$1"
    if [ -z "${PROFILE_IPS[$i]:-}" ]; then
        PROFILE_IPS[$i]=$(tailscale --socket="${TS_SOCKETS[$i]}" ip -4 2>/dev/null | head -n1 || true)
    fi
    printf '%s' "${PROFILE_IPS[$i]}"
}

write_status() {
    local now connected=false ok=true i first=1 ip state name host auth err
    local primary_ip="" primary_host="" primary_vpn_interface="" primary_auth_url=""
    local status_tmp="${STATUS_FILE}.tmp.$$"

    for i in "${!PROFILE_IDS[@]}"; do
        state="${PROFILE_STATES[$i]}"
        if [ "$state" = "connected" ]; then
            connected=true
            if [ -z "$primary_host" ]; then
                primary_ip=$(node_ip "$i")
                primary_host="${PROFILE_HOSTNAMES[$i]}"
                primary_vpn_interface="${VPN_INTERFACES[$i]}"
            fi
        elif [ -z "$primary_auth_url" ] && [ -n "${PROFILE_AUTH_URLS[$i]}" ]; then
            primary_auth_url="${PROFILE_AUTH_URLS[$i]}"
        fi
        if [ "${PROFILE_ENABLED[$i]}" = 1 ] && { [ "$state" = degraded ] || [ "$state" = error ]; }; then
            ok=false
        fi
    done

    {
        now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
        printf '{"mode":"multi","vpn_mode":"multi","vpn_interface":"%s","connected":%s,"ok":%s,"tailscale_ip":"%s","hostname":"%s","auth_url":"%s","profiles":[' \
            "$primary_vpn_interface" "$connected" "$ok" "$primary_ip" "$(json_escape "$primary_host")" "$(json_escape "$primary_auth_url")"
        for i in "${!PROFILE_IDS[@]}"; do
            [ "$first" = 1 ] || printf ','
            first=0
            state="${PROFILE_STATES[$i]}"
            ip=""
            [ "$state" = "connected" ] && ip=$(node_ip "$i")
            name=$(json_escape "${PROFILE_NAMES[$i]}")
            host=$(json_escape "${PROFILE_HOSTNAMES[$i]}")
            auth=$(json_escape "${PROFILE_AUTH_URLS[$i]}")
            err=$(json_escape "${PROFILE_ERRORS[$i]}")
            printf '{"id":"%s","name":"%s","vpn_mode":"%s","vpn_interface":"%s","tailscale_interface":"%s","connected":%s,"enabled":%s,"legacy":%s,"tailscale_ip":"%s","hostname":"%s","auth_url":"%s","error":"%s","state":"%s"}' \
                "${PROFILE_IDS[$i]}" "$name" "${PROFILE_TYPES[$i]}" "${VPN_INTERFACES[$i]}" "${TS_INTERFACES[$i]}" \
                "$([ "$state" = connected ] && echo true || echo false)" \
                "$([ "${PROFILE_ENABLED[$i]}" = 1 ] && echo true || echo false)" \
                "$([ "${PROFILE_LEGACY[$i]}" = 1 ] && echo true || echo false)" \
                "$ip" "$host" "$auth" "$err" "$state"
        done
        printf '],"last_updated":"%s"}\n' "$now"
    } > "$status_tmp"
    chmod 0644 "$status_tmp"
    mv -f "$status_tmp" "$STATUS_FILE"
}

vpn_probe() {
    local ip="$1" iface="$2" url
    # ifhost!iface!ip binds the source address and pins the device, so the probe can
    # only succeed if this profile's tunnel actually forwards the traffic.
    for url in $VPN_HEALTHCHECK_URLS; do
        if curl --interface "ifhost!${iface}!${ip}" --fail --silent --show-error \
            --max-time "$probe_max_time" "$url" >/dev/null 2>&1; then
            return 0
        fi
    done
    return 1
}

# Mode of a node: the requested one if its file exists, otherwise the first
# file found. Empty when nothing usable has been uploaded yet.
profile_mode() {
    local value="$1" directory="$2" wg_file="${3:-}" ovpn_file="${4:-}"
    value=$(printf '%s' "$value" | tr '[:upper:]' '[:lower:]')
    [ -n "$wg_file" ] || wg_file="$directory/wireguard.conf"
    [ -n "$ovpn_file" ] || ovpn_file="$directory/openvpn.ovpn"
    if [ -z "$value" ] || [ "$value" = auto ]; then
        if [ -f "$wg_file" ]; then
            echo wireguard
        elif [ -f "$ovpn_file" ]; then
            echo openvpn
        else
            echo ""
        fi
    elif [ "$value" = wireguard ] && [ -f "$wg_file" ]; then
        echo wireguard
    elif [ "$value" = openvpn ] && [ -f "$ovpn_file" ]; then
        echo openvpn
    else
        echo ""
    fi
}

# One checksum per node. Any change (switch, new file, new key) makes the
# supervisor restart only that node.
profile_signature() {
    local directory="$1" legacy="${2:-0}" file
    {
        for file in "$directory"/*; do
            [ -f "$file" ] && stat -c '%n %Y %s' "$file"
        done
        if [ "$legacy" = 1 ]; then
            for file in "$LEGACY_WG_DIR"/* "$LEGACY_OVPN_DIR"/*; do
                [ -f "$file" ] && stat -c '%n %Y %s' "$file"
            done
        fi
    } 2>/dev/null | cksum | cut -d' ' -f1
}

legacy_files_exist() {
    [ -n "$(find_vpn_file "$LEGACY_WG_DIR" conf vpn.conf protonvpn.conf)" ] || \
        [ -n "$(find_vpn_file "$LEGACY_OVPN_DIR" ovpn vpn.ovpn protonvpn.ovpn)" ]
}

load_profile() {
    local i="$1" directory id metadata
    directory="${PROFILE_DIRS[$i]}"
    id="${PROFILE_IDS[$i]}"
    metadata="$directory/profile.env"
    PROFILE_NAMES[$i]="$(metadata_value "$metadata" NAME)"
    PROFILE_ENABLED[$i]=1
    [ "$(metadata_value "$metadata" ENABLED)" = 0 ] && PROFILE_ENABLED[$i]=0
    PROFILE_LEGACY[$i]=0
    if [ "$(metadata_value "$metadata" LEGACY)" = 1 ] || { [ "$id" = main ] && [ ! -f "$metadata" ]; }; then
        PROFILE_LEGACY[$i]=1
    fi

    if [ "${PROFILE_LEGACY[$i]}" = 1 ]; then
        # The node configured through .env: same files, same name, same identity.
        PROFILE_HOSTNAMES[$i]="${TS_HOSTNAME:-protonvpn-bridge}"
        PROFILE_EXTRAS[$i]="${TS_EXTRA_ARGS:-}"
        PROFILE_TYPES[$i]="$(profile_mode "${VPN_TYPE:-}" "$directory" \
            "$(find_vpn_file "$LEGACY_WG_DIR" conf vpn.conf protonvpn.conf)" \
            "$(find_vpn_file "$LEGACY_OVPN_DIR" ovpn vpn.ovpn protonvpn.ovpn)")"
    else
        PROFILE_HOSTNAMES[$i]="$(metadata_value "$metadata" TS_HOSTNAME)"
        [ -n "${PROFILE_HOSTNAMES[$i]}" ] || PROFILE_HOSTNAMES[$i]="vpn-bridge-$id"
        PROFILE_EXTRAS[$i]="$(metadata_value "$metadata" TS_EXTRA_ARGS)"
        PROFILE_TYPES[$i]="$(profile_mode "$(metadata_value "$metadata" VPN_TYPE)" "$directory")"
    fi
    [ -n "${PROFILE_NAMES[$i]}" ] || PROFILE_NAMES[$i]="${PROFILE_HOSTNAMES[$i]}"
}

add_profile() {
    local id="$1" directory="$2" sig="$3" i
    for ((i = 0; i < MAX_SLOTS; i++)); do
        [ -z "${PROFILE_IDS[$i]+x}" ] && break
    done
    if [ "$i" -ge "$MAX_SLOTS" ]; then
        echo "Profile $id ignored: at most $MAX_SLOTS exit nodes are supported" >&2
        return 1
    fi
    PROFILE_IDS[$i]="$id"
    PROFILE_DIRS[$i]="$directory"
    PROFILE_SIGS[$i]="$sig"
    SLOT_OF[$id]="$i"
    VPN_INTERFACES[$i]="vpn${i}"
    TS_INTERFACES[$i]="ts${i}"
    TS_SOCKETS[$i]="$SOCKET_DIR/${id}.sock"
    PROFILE_TABLES[$i]="$((100 + i))"
    PROFILE_STATES[$i]="new"
    PROFILE_AUTH_URLS[$i]=""
    PROFILE_ERRORS[$i]=""
    PROFILE_FAILURES[$i]=0
    PROFILE_RETRY_AT[$i]=0
    PROFILE_IPS[$i]=""
    PROFILE_PROBE_IPS[$i]=""
    TS_PIDS[$i]=""
    VPN_PIDS[$i]=""
    PROFILE_UP_PIDS[$i]=""
    PROFILE_FIREWALL_CONFIGURED[$i]=0
    load_profile "$i"
    echo "Profile $id added (slot $i)"
    write_slots_file
    return 0
}

remove_profile() {
    local id="$1" i="${SLOT_OF[$1]}"
    echo "Profile $id removed"
    stop_profile "$i"
    # A removed node does not keep its Tailscale identity if the name comes back.
    if [ "${PROFILE_LEGACY[$i]}" != 1 ]; then
        rm -rf "${STATE_ROOT:?}/profiles/$id"
    fi
    unset "SLOT_OF[$id]"
    unset "PROFILE_IDS[$i]" "PROFILE_NAMES[$i]" "PROFILE_TYPES[$i]" "PROFILE_HOSTNAMES[$i]" "PROFILE_EXTRAS[$i]"
    unset "PROFILE_ENABLED[$i]" "PROFILE_LEGACY[$i]" "PROFILE_SIGS[$i]" "PROFILE_DIRS[$i]" "PROFILE_ERRORS[$i]"
    unset "VPN_INTERFACES[$i]" "TS_INTERFACES[$i]" "TS_SOCKETS[$i]" "TS_PIDS[$i]" "VPN_PIDS[$i]"
    unset "PROFILE_STATES[$i]" "PROFILE_AUTH_URLS[$i]" "PROFILE_FAILURES[$i]" "PROFILE_TABLES[$i]"
    unset "PROFILE_UP_PIDS[$i]" "PROFILE_FIREWALL_CONFIGURED[$i]" "PROFILE_PROBE_IPS[$i]"
    unset "PROFILE_RETRY_AT[$i]" "PROFILE_IPS[$i]"
    write_slots_file
    write_status
}

# Add, change or remove nodes to match what is on disk right now.
scan_profiles() {
    local metadata directory id i sig seen=" " legacy
    for metadata in "$PROFILE_ROOT"/*/profile.env; do
        [ -f "$metadata" ] || continue
        directory=$(dirname "$metadata")
        id=$(basename "$directory")
        case "$id" in
            ''|*[!a-z0-9-]*) continue ;;
        esac
        seen="${seen}${id} "
        legacy=0
        [ "$(metadata_value "$metadata" LEGACY)" = 1 ] && legacy=1
        sync_profile "$id" "$directory" "$legacy"
    done
    # Installs from before nodes existed: the .env node shows up as "main".
    case "$seen" in
        *" main "*) ;;
        *)
            if legacy_files_exist; then
                seen="${seen}main "
                sync_profile main "$PROFILE_ROOT/main" 1
            fi
            ;;
    esac
    for id in "${!SLOT_OF[@]}"; do
        case "$seen" in
            *" $id "*) ;;
            *) remove_profile "$id" ;;
        esac
    done
}

sync_profile() {
    local id="$1" directory="$2" legacy="$3" sig i
    sig=$(profile_signature "$directory" "$legacy")
    if [ -z "${SLOT_OF[$id]+x}" ]; then
        add_profile "$id" "$directory" "$sig" || true
        return 0
    fi
    i="${SLOT_OF[$id]}"
    if [ "$sig" != "${PROFILE_SIGS[$i]}" ]; then
        echo "Profile $id changed; restarting only this exit node"
        stop_profile "$i"
        PROFILE_SIGS[$i]="$sig"
        load_profile "$i"
        PROFILE_STATES[$i]="new"
        PROFILE_ERRORS[$i]=""
        PROFILE_AUTH_URLS[$i]=""
        PROFILE_RETRY_AT[$i]=0
        write_status
    fi
}

# --- data plane -------------------------------------------------------------

init_underlay() {
    local route gateway device
    [ "$TS_DIRECT_UNDERLAY" = "1" ] || return 0
    route=$(ip route show default | awk '$1 == "default" && $2 == "via" {print $3, $5; exit}')
    gateway=${route%% *}
    device=${route#* }
    if [ -z "$route" ] || [ -z "$gateway" ] || [ -z "$device" ]; then
        echo "Aviso: rota local original desconhecida; o Tailscale vai usar relays DERP." >&2
        return 0
    fi
    # Uma falha aqui não pode derrubar o exit node: sem a regra, o Tailscale
    # continua a funcionar através da VPN e dos relays DERP.
    if ip route replace default via "$gateway" dev "$device" table "$UNDERLAY_TABLE"; then
        UNDERLAY_READY=1
    else
        echo "Aviso: não foi possível preparar a rota direta do Tailscale; vai usar relays DERP." >&2
    fi
}

underlay_rule() {
    local action="$1" i="$2"
    [ "$UNDERLAY_READY" = 1 ] || return 0
    ip rule "$action" priority "$((UNDERLAY_RULE_PRIORITY + i))" ipproto udp \
        sport "$((TS_PORT + i))" lookup "$UNDERLAY_TABLE" 2>/dev/null || true
}

firewall_rules() {
    local action="$1" i="$2"
    local ts_if="${TS_INTERFACES[$i]}" vpn_if="${VPN_INTERFACES[$i]}" mark="${PROFILE_TABLES[$i]}"
    local mangle_action="$action"
    # The mark must be set before the shared restore-mark rule runs.
    [ "$action" = "-A" ] && mangle_action="-I"
    iptables -t mangle "$mangle_action" PREROUTING -i "$ts_if" -m conntrack --ctstate NEW -j CONNMARK --set-mark "$mark" 2>/dev/null
    iptables "$action" FORWARD -i "$ts_if" -o "$vpn_if" -j ACCEPT 2>/dev/null
    iptables "$action" FORWARD -i "$vpn_if" -o "$ts_if" -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null
    iptables -t nat "$action" POSTROUTING -o "$vpn_if" -j MASQUERADE 2>/dev/null
}

activate_profile() {
    local i="$1"
    local ts_if="${TS_INTERFACES[$i]}"
    local vpn_if="${VPN_INTERFACES[$i]}"
    local table="${PROFILE_TABLES[$i]}"

    ip route replace "100.64.0.0/10" dev "$ts_if" table "$table"
    ip route replace default dev "$vpn_if" table "$table"
    ip rule add iif "$ts_if" table "$table" pref "$((1000 + i))" 2>/dev/null || true
    ip rule add fwmark "$table" table "$table" pref "$((2000 + i))" 2>/dev/null || true
    underlay_rule add "$i"
    PROFILE_STATES[$i]="connected"
    PROFILE_AUTH_URLS[$i]=""
    PROFILE_ERRORS[$i]=""
    PROFILE_FAILURES[$i]=0
    PROFILE_IPS[$i]=""

    # Give the container's own probe a route through this profile's table.
    # Some providers repeat the same tunnel address (Proton: 10.2.0.2) for every profile, so
    # a source-address rule cannot tell profiles apart. The probe binds its
    # source address AND the device (curl IP%iface), and an oif-keyed rule
    # matches exactly the flows pinned to that interface.
    local probe_ip=""
    probe_ip=$(ip -4 -o addr show dev "$vpn_if" 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1)
    PROFILE_PROBE_IPS[$i]=""
    if [ -z "$probe_ip" ]; then
        echo "Profile ${PROFILE_IDS[$i]}: no tunnel address found; the HTTP probe is disabled for this profile" >&2
    elif ! ip rule add oif "$vpn_if" table "$table" pref "$((3000 + i))"; then
        echo "Profile ${PROFILE_IDS[$i]}: could not install the probe route; the HTTP probe is disabled for this profile" >&2
    else
        PROFILE_PROBE_IPS[$i]="$probe_ip"
    fi
}

configure_profile_firewall() {
    local i="$1"
    [ "${PROFILE_FIREWALL_CONFIGURED[$i]:-0}" = 1 ] && return 0
    [ "${PROFILE_STATES[$i]}" = connected ] || return 0
    firewall_rules -A "$i"
    PROFILE_FIREWALL_CONFIGURED[$i]=1
}

# Stop a process and wait for it, without hanging if it ignores SIGTERM.
terminate_pid() {
    local pid="${1:-}" tries=0
    [ -n "$pid" ] || return 0
    kill -TERM "$pid" 2>/dev/null || return 0
    while kill -0 "$pid" 2>/dev/null && [ "$tries" -lt 20 ]; do
        tries=$((tries + 1))
        sleep 0.25
    done
    if kill -0 "$pid" 2>/dev/null; then
        kill -KILL "$pid" 2>/dev/null || true
    fi
    wait "$pid" 2>/dev/null || true
}

# Undo everything start_profile and activate_profile set up for one node.
stop_profile() {
    local i="$1" vpn_if="${VPN_INTERFACES[$1]:-}"
    [ -n "$vpn_if" ] || return 0

    if [ "${PROFILE_FIREWALL_CONFIGURED[$i]:-0}" = 1 ]; then
        firewall_rules -D "$i"
        PROFILE_FIREWALL_CONFIGURED[$i]=0
    fi
    while ip rule del pref "$((1000 + i))" 2>/dev/null; do :; done
    while ip rule del pref "$((2000 + i))" 2>/dev/null; do :; done
    while ip rule del pref "$((3000 + i))" 2>/dev/null; do :; done
    while ip rule del priority "$((UNDERLAY_RULE_PRIORITY + i))" 2>/dev/null; do :; done
    ip route flush table "${PROFILE_TABLES[$i]}" 2>/dev/null || true

    terminate_pid "${PROFILE_UP_PIDS[$i]:-}"
    PROFILE_UP_PIDS[$i]=""
    terminate_pid "${TS_PIDS[$i]:-}"
    TS_PIDS[$i]=""
    rm -f "${TS_SOCKETS[$i]}"
    if [ "${PROFILE_TYPES[$i]:-}" = wireguard ]; then
        wg-quick down "$RUN_DIR/${vpn_if}.conf" >/dev/null 2>&1 || true
    fi
    terminate_pid "${VPN_PIDS[$i]:-}"
    VPN_PIDS[$i]=""
    ip link delete "$vpn_if" >/dev/null 2>&1 || true
    rm -f "$RUN_DIR/${vpn_if}.conf" "$RUN_DIR/${PROFILE_IDS[$i]}.ovpn" "$RUN_DIR/${PROFILE_IDS[$i]}.credentials"
    PROFILE_PROBE_IPS[$i]=""
    PROFILE_IPS[$i]=""
}

fail_profile() {
    local i="$1" message="$2"
    echo "Profile ${PROFILE_IDS[$i]}: $message" >&2
    stop_profile "$i"
    PROFILE_STATES[$i]="error"
    PROFILE_ERRORS[$i]="$message"
    PROFILE_AUTH_URLS[$i]=""
    PROFILE_RETRY_AT[$i]=$((SECONDS + RETRY_DELAY))
    write_status
}

start_profile() {
    local i="$1"
    local profile_id="${PROFILE_IDS[$i]}" directory="${PROFILE_DIRS[$i]}" mode="${PROFILE_TYPES[$i]}"
    local vpn_if="${VPN_INTERFACES[$i]}" ts_if="${TS_INTERFACES[$i]}"
    local source running credentials wait_count state_file authkey up_log up_pid auth_url
    local vpn_user vpn_password
    local extra_args=()

    if [ -z "$mode" ]; then
        PROFILE_STATES[$i]="incomplete"
        PROFILE_ERRORS[$i]="No WireGuard or OpenVPN file uploaded yet."
        write_status
        return 0
    fi

    PROFILE_STATES[$i]="starting"
    PROFILE_ERRORS[$i]=""
    PROFILE_AUTH_URLS[$i]=""
    write_status
    echo "Starting profile $profile_id ($mode)"

    if [ "$mode" = wireguard ]; then
        if [ "${PROFILE_LEGACY[$i]}" = 1 ]; then
            source="$(find_vpn_file "$LEGACY_WG_DIR" conf vpn.conf protonvpn.conf)"
        else
            source="$directory/wireguard.conf"
        fi
        running="$RUN_DIR/${vpn_if}.conf"
        sed -E \
            -e 's/^([[:space:]]*Address[[:space:]]*=[^,]+),.*/\1/' \
            -e 's/^([[:space:]]*AllowedIPs[[:space:]]*=[^,]+),.*/\1/' \
            -e 's/^([[:space:]]*DNS[[:space:]]*=)/# \1/gI' \
            -e '/^[[:space:]]*Table[[:space:]]*=/d' "$source" | \
            sed '/^\[Interface\]$/a Table = off' > "$running"
        if ! ip link add dev wg-test-link type wireguard >/dev/null 2>&1; then
            echo "Kernel WireGuard module not detected. Using wireguard-go for $profile_id."
            export WG_QUICK_USERSPACE_IMPLEMENTATION=wireguard-go
        else
            ip link delete wg-test-link
        fi
        if ! wg-quick up "$running" >"$RUN_DIR/bridge-${profile_id}.log" 2>&1; then
            fail_profile "$i" "WireGuard failed to start. Check the configuration file."
            return 0
        fi
    else
        if [ "${PROFILE_LEGACY[$i]}" = 1 ]; then
            source="$(find_vpn_file "$LEGACY_OVPN_DIR" ovpn vpn.ovpn protonvpn.ovpn)"
        else
            source="$directory/openvpn.ovpn"
        fi
        running="$RUN_DIR/${profile_id}.ovpn"
        credentials="$RUN_DIR/${profile_id}.credentials"
        if [ "${PROFILE_LEGACY[$i]}" = 1 ] && [ -f "$LEGACY_OVPN_DIR/credentials.txt" ]; then
            cp "$LEGACY_OVPN_DIR/credentials.txt" "$credentials"
        elif [ "${PROFILE_LEGACY[$i]}" != 1 ] && [ -f "$directory/credentials.txt" ]; then
            cp "$directory/credentials.txt" "$credentials"
        else
            if [ "${PROFILE_LEGACY[$i]}" = 1 ]; then
                vpn_user="${VPN_USER:-${PROTONVPN_USER:-}}"
                [ -n "$vpn_user" ] || vpn_user=$(read_secret "${VPN_USER_FILE:-${PROTONVPN_USER_FILE:-}}")
                vpn_password="${VPN_PASSWORD:-${PROTONVPN_PASSWORD:-}}"
                [ -n "$vpn_password" ] || vpn_password=$(read_secret "${VPN_PASSWORD_FILE:-${PROTONVPN_PASSWORD_FILE:-}}")
            else
                # vpn_user/vpn_password are the current names; protonvpn_* are the
                # legacy ones written by older releases.
                vpn_user=$(read_secret "$directory/vpn_user")
                [ -n "$vpn_user" ] || vpn_user=$(read_secret "$directory/protonvpn_user")
                vpn_password=$(read_secret "$directory/vpn_password")
                [ -n "$vpn_password" ] || vpn_password=$(read_secret "$directory/protonvpn_password")
            fi
            if [ -z "$vpn_user" ] || [ -z "$vpn_password" ]; then
                fail_profile "$i" "OpenVPN username and password are missing."
                return 0
            fi
            printf '%s\n' "$vpn_user" > "$credentials"
            printf '%s\n' "$vpn_password" >> "$credentials"
        fi
        chmod 600 "$credentials"
        sed -E \
            -e '/^[[:space:]]*dev([[:space:]]|$)/d' \
            -e '/^[[:space:]]*dev-type([[:space:]]|$)/d' \
            -e '/^[[:space:]]*route(-ipv6)?([[:space:]]|$)/d' "$source" > "$running"
        printf '\nroute-nopull\ndev-type tun\ndev %s\n' "$vpn_if" >> "$running"
        openvpn --config "$running" --auth-user-pass "$credentials" --auth-nocache \
            >"$RUN_DIR/bridge-${profile_id}.log" 2>&1 &
        VPN_PIDS[$i]=$!
    fi

    wait_count=0
    while [ "$wait_count" -lt 30 ]; do
        if ip addr show dev "$vpn_if" 2>/dev/null | grep -q 'inet '; then break; fi
        wait_count=$((wait_count + 1))
        sleep 1
    done
    if ! ip addr show dev "$vpn_if" 2>/dev/null | grep -q 'inet '; then
        fail_profile "$i" "The VPN did not receive an IPv4 address."
        return 0
    fi

    # The node from before profiles existed keeps the Tailscale identity it had.
    if [ "${PROFILE_LEGACY[$i]}" = 1 ]; then
        state_file="$STATE_ROOT/tailscaled.state"
    else
        state_file="$STATE_ROOT/profiles/$profile_id/tailscaled.state"
    fi
    mkdir -p "$(dirname "$state_file")"
    rm -f "${TS_SOCKETS[$i]}"
    tailscaled --state="$state_file" --socket="${TS_SOCKETS[$i]}" \
        --statedir="$(dirname "$state_file")" --tun="$ts_if" --port="$((TS_PORT + i))" \
        >"$RUN_DIR/bridge-${profile_id}-tailscale.log" 2>&1 &
    TS_PIDS[$i]=$!
    wait_count=0
    while [ "$wait_count" -lt 30 ]; do
        [ -S "${TS_SOCKETS[$i]}" ] && break
        wait_count=$((wait_count + 1))
        sleep 1
    done
    if [ ! -S "${TS_SOCKETS[$i]}" ]; then
        fail_profile "$i" "tailscaled did not start."
        return 0
    fi

    if [ "${PROFILE_LEGACY[$i]}" = 1 ]; then
        authkey="${TS_AUTHKEY:-}"
        [ -n "$authkey" ] || authkey=$(read_secret "${TS_AUTHKEY_FILE:-}")
    else
        authkey=$(read_secret "$directory/ts_authkey")
    fi
    if [ -n "${PROFILE_EXTRAS[$i]}" ]; then read -r -a extra_args <<< "${PROFILE_EXTRAS[$i]}"; fi
    up_log="$RUN_DIR/bridge-${profile_id}-up.log"
    rm -f "$up_log"
    tailscale --socket="${TS_SOCKETS[$i]}" up --authkey="$authkey" \
        --hostname="${PROFILE_HOSTNAMES[$i]}" --advertise-exit-node \
        --accept-routes=false --accept-dns=false --netfilter-mode=off \
        "${extra_args[@]}" >"$up_log" 2>&1 &
    up_pid=$!
    wait_count=0
    auth_url=""
    while kill -0 "$up_pid" 2>/dev/null && [ "$wait_count" -lt 60 ]; do
        auth_url=$(grep -oE 'https://login\.tailscale\.com/a/[A-Za-z0-9]+' "$up_log" 2>/dev/null | head -n1 || true)
        # A sign-in link means the person has to act; stop blocking the supervisor.
        [ -n "$auth_url" ] && break
        wait_count=$((wait_count + 1))
        sleep 1
    done
    if kill -0 "$up_pid" 2>/dev/null; then
        PROFILE_UP_PIDS[$i]="$up_pid"
        PROFILE_AUTH_URLS[$i]="$auth_url"
        PROFILE_STATES[$i]="pending"
        echo "Profile $profile_id: waiting for Tailscale sign-in; the other exit nodes keep running" >&2
        write_status
        return 0
    fi
    if ! wait "$up_pid"; then
        fail_profile "$i" "Tailscale sign-in failed. Check the auth key."
        return 0
    fi

    activate_profile "$i"
    configure_profile_firewall "$i"
    write_status
}

process_pending_profiles() {
    local i up_pid
    for i in "${!PROFILE_IDS[@]}"; do
        [ "${PROFILE_STATES[$i]}" = pending ] || continue
        up_pid="${PROFILE_UP_PIDS[$i]:-}"
        [ -n "$up_pid" ] || continue
        PROFILE_AUTH_URLS[$i]=$(grep -oE "https://login\.tailscale\.com/a/[A-Za-z0-9]+" "$RUN_DIR/bridge-${PROFILE_IDS[$i]}-up.log" 2>/dev/null | head -n1 || true)
        if kill -0 "$up_pid" 2>/dev/null; then
            continue
        fi
        if wait "$up_pid"; then
            PROFILE_UP_PIDS[$i]=""
            activate_profile "$i"
            configure_profile_firewall "$i"
            echo "Profile ${PROFILE_IDS[$i]} authenticated and is now connected"
        else
            PROFILE_UP_PIDS[$i]=""
            fail_profile "$i" "Tailscale sign-in failed or expired. Try again."
        fi
    done
}

# Start nodes that should run, stop the ones switched off, retry failed ones.
reconcile_profiles() {
    local i
    for i in "${!PROFILE_IDS[@]}"; do
        if [ "${PROFILE_ENABLED[$i]}" != 1 ]; then
            if [ "${PROFILE_STATES[$i]}" != stopped ]; then
                stop_profile "$i"
                PROFILE_STATES[$i]="stopped"
                PROFILE_AUTH_URLS[$i]=""
                PROFILE_ERRORS[$i]=""
                echo "Profile ${PROFILE_IDS[$i]} switched off"
                write_status
            fi
            continue
        fi
        case "${PROFILE_STATES[$i]}" in
            new|stopped)
                start_profile "$i"
                ;;
            error)
                if [ "$SECONDS" -ge "${PROFILE_RETRY_AT[$i]:-0}" ]; then
                    echo "Profile ${PROFILE_IDS[$i]}: trying again"
                    start_profile "$i"
                fi
                ;;
        esac
    done
}

check_profiles_health() {
    local i
    for i in "${!PROFILE_IDS[@]}"; do
        [ "${PROFILE_STATES[$i]}" = connected ] || [ "${PROFILE_STATES[$i]}" = degraded ] || continue
        if ! kill -0 "${TS_PIDS[$i]}" 2>/dev/null || \
           { [ "${PROFILE_TYPES[$i]}" = openvpn ] && ! kill -0 "${VPN_PIDS[$i]}" 2>/dev/null; } || \
           ! ip addr show dev "${VPN_INTERFACES[$i]}" 2>/dev/null | grep -q 'inet ' || \
           { [ -n "${PROFILE_PROBE_IPS[$i]:-}" ] && ! vpn_probe "${PROFILE_PROBE_IPS[$i]}" "${VPN_INTERFACES[$i]}"; }; then
            PROFILE_FAILURES[$i]=$((PROFILE_FAILURES[$i] + 1))
            PROFILE_STATES[$i]="degraded"
            if [ "${PROFILE_FAILURES[$i]}" -ge "$VPN_FAILURE_THRESHOLD" ]; then
                # Only this node restarts; the others keep their sessions.
                fail_profile "$i" "The VPN stopped responding; restarting this exit node."
            fi
        else
            PROFILE_FAILURES[$i]=0
            PROFILE_STATES[$i]="connected"
        fi
    done
}

cleanup() {
    local i
    trap - TERM INT EXIT
    [ -n "$TELEMETRY_PID" ] && kill -TERM "$TELEMETRY_PID" 2>/dev/null || true
    for i in "${!PROFILE_IDS[@]}"; do
        stop_profile "$i"
    done
    iptables -F FORWARD 2>/dev/null || true
    iptables -t nat -F POSTROUTING 2>/dev/null || true
    iptables -t mangle -F PREROUTING 2>/dev/null || true
    iptables -t mangle -F OUTPUT 2>/dev/null || true
    rm -f "$TRAFFIC_FILE" "$STATUS_FILE" "$SLOTS_FILE"
    exit 0
}
trap cleanup TERM INT EXIT

if [ ! -d "$PROFILE_ROOT" ]; then
    echo "No profile directory found at $PROFILE_ROOT" >&2
    exit 1
fi

rm -f "$STATUS_FILE" "$TRAFFIC_FILE"
write_slots_file
write_status

if ! sysctl -w net.ipv4.ip_forward=1 >/dev/null 2>&1; then
    [ "$(sysctl -n net.ipv4.ip_forward 2>/dev/null || echo 0)" = 1 ] || exit 1
fi
sysctl -w net.ipv6.conf.all.disable_ipv6=1 >/dev/null 2>&1 || true
sysctl -w net.ipv6.conf.default.disable_ipv6=1 >/dev/null 2>&1 || true
if [ "$(sysctl -n net.ipv6.conf.all.disable_ipv6 2>/dev/null || echo 0)" != "1" ] || \
   [ "$(sysctl -n net.ipv6.conf.default.disable_ipv6 2>/dev/null || echo 0)" != "1" ]; then
    echo "IPv6 could not be disabled; refusing to start the multi-profile dataplane" >&2
    exit 1
fi
iptables -F FORWARD || true
iptables -P FORWARD DROP
iptables -t nat -F POSTROUTING || true
iptables -t mangle -F PREROUTING || true
iptables -t mangle -F OUTPUT || true
if ! ip6tables -F FORWARD || ! ip6tables -P FORWARD DROP; then
    echo "Could not install the IPv6 forwarding kill switch" >&2
    exit 1
fi
# One restore-mark rule for all nodes; each node inserts its own set-mark rule above it.
iptables -t mangle -A PREROUTING -j CONNMARK --restore-mark
iptables -t mangle -A OUTPUT -j CONNMARK --restore-mark
init_underlay

telemetry_writer &
TELEMETRY_PID=$!

last_health=$SECONDS
while true; do
    scan_profiles
    reconcile_profiles
    process_pending_profiles
    if [ $((SECONDS - last_health)) -ge "$VPN_CHECK_INTERVAL" ]; then
        check_profiles_health
        last_health=$SECONDS
    fi
    write_status
    if ! kill -0 "$TELEMETRY_PID" 2>/dev/null; then
        echo "The telemetry writer stopped unexpectedly; restarting the container" >&2
        exit 1
    fi
    # Sleep in the background so a SIGTERM from `docker stop` is handled at once.
    sleep "$STATUS_UPDATE_INTERVAL" &
    wait $! 2>/dev/null || true
done
