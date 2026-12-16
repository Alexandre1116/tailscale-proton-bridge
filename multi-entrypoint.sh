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
#
# One node can serve several tailnets through its single VPN tunnel. Every
# tailnet is its own tailscaled (state, socket, interface and UDP port of its
# own) and has its own switch. Tailnet "primary" is the one a node always had,
# so installs from before this existed keep the same identity and hostname.
# Extra tailnets live in <node>/tailnets/<id>/tailnet.env (NAME, TS_HOSTNAME,
# TS_EXTRA_ARGS, ENABLED) with their auth key in ts_authkey next to it. The
# primary tailnet's name and switch are in <node>/tailnet-primary.env. Tailnets cannot reach each other: forwarding is
# only ever allowed between one tailnet interface and the VPN.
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
# Tailnets per exit node, the primary one included.
MAX_TAILNETS="${MAX_TAILNETS:-6}"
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
# Every slot gets its own port (TS_PORT + slot); the highest slot must still fit.
if [ "$((TS_PORT + MAX_SLOTS * MAX_TAILNETS))" -gt 65535 ]; then
    echo "Error: TS_PORT=$TS_PORT leaves no room for $((MAX_SLOTS * MAX_TAILNETS)) tailnet ports; use $((65535 - MAX_SLOTS * MAX_TAILNETS)) or lower." >&2
    exit 1
fi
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
declare -a VPN_INTERFACES=() VPN_PIDS=()
declare -a PROFILE_STATES=() PROFILE_AUTH_URLS=() PROFILE_FAILURES=() PROFILE_NAT=()
declare -a PROFILE_PROBE_IPS=()
declare -a PROFILE_RETRY_AT=() PROFILE_VPN_UP=()
# Tailnet slot k = node slot * MAX_TAILNETS + j (j = 0 is the primary tailnet).
declare -A TN_OF=()
declare -a TN_IDS=() TN_NODES=() TN_NAMES=() TN_HOSTS=() TN_EXTRAS=() TN_ENABLED=()
declare -a TN_DIRS=() TN_SIGS=() TN_STATES=() TN_AUTH_URLS=() TN_ERRORS=() TN_IPS=() TN_PIDS=()
declare -a TN_STATEF=() TN_UP_PIDS=() TN_FIREWALL=() TN_RETRY_AT=() TN_IFS=() TN_SOCKS=() TN_TABLES=() TN_PORTS=()
TELEMETRY_PID=""
TN_K=0
TN_IP_OUT=""
NODE_IP_OUT=""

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
    local tmp="$SLOTS_FILE.tmp.$$" i j k
    : > "$tmp"
    for i in "${!PROFILE_IDS[@]}"; do
        printf 'N %s %s\n' "${PROFILE_IDS[$i]}" "${VPN_INTERFACES[$i]}" >> "$tmp"
        for ((j = 0; j < MAX_TAILNETS; j++)); do
            tn_slot "$i" "$j"; k=$TN_K
            [ -n "${TN_IDS[$k]+x}" ] || continue
            printf 'T %s %s %s\n' "${PROFILE_IDS[$i]}" "${TN_IDS[$k]}" "${TN_IFS[$k]}" >> "$tmp"
        done
    done
    mv -f "$tmp" "$SLOTS_FILE"
}

# Slot of tailnet j of node i. The primary tailnet (j = 0) keeps the slot its
# node always had, so ts<i>, UDP port TS_PORT+i and table 100+i do not change
# for existing installs. Extra tailnets come after all the node slots.
tn_slot() {
    if [ "$2" -eq 0 ]; then
        TN_K="$1"
    else
        TN_K=$((MAX_SLOTS + $1 * (MAX_TAILNETS - 1) + $2 - 1))
    fi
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
# One pair of files per tailnet: <node>__<tailnet>.recent.tsv and .usage.tsv.
TN_STATS_DIR="$STATUS_DIR/tn"
RECENT_SAMPLES="${RECENT_SAMPLES:-150}"
USAGE_KEEP_DAYS="${USAGE_KEEP_DAYS:-400}"
USAGE_FLUSH_SECONDS="${USAGE_FLUSH_SECONDS:-20}"

flush_usage() {
    local day="$1" rx="$2" tx="$3" file="${4:-$USAGE_FILE}" tmp cutoff
    tmp="$file.tmp.$$"
    cutoff=$(date -u -d "@$(( $(date +%s) - USAGE_KEEP_DAYS * 86400 ))" +%Y-%m-%d)
    {
        if [ -f "$file" ]; then
            awk -v d="$day" -v c="$cutoff" 'NF == 3 && $1 != d && $1 >= c' "$file"
        fi
        printf '%s %s %s\n' "$day" "$rx" "$tx"
    } > "$tmp"
    chmod 0644 "$tmp"
    mv -f "$tmp" "$file"
}

# One sample per tick: write traffic.json, and add the bytes moved since the
# last sample to the live chart and to today's total.
telemetry_writer() {
    local -A prev_rx=() prev_tx=() tprev_rx=() tprev_tx=() tday_rx=() tday_tx=() tday_of=() tstep_rx=() tstep_tx=()
    local day="" day_rx=0 day_tx=0 last_flush=$SECONDS trimmed=0
    local kind id vpn_if ts_if tid key v_rx v_tx v_rxp v_txp t_rx t_tx t_rxp t_txp
    local vrx vtx vrxp vtxp trx ttx trxp ttxp nodes sep d_rx d_tx step_rx step_tx
    local stamp now_ms exit_node_clients today line tmp tkeys
    mkdir -p "$TN_STATS_DIR"
    chmod 0755 "$TN_STATS_DIR"

    while true; do
        vrx=0; vtx=0; vrxp=0; vtxp=0; trx=0; ttx=0; trxp=0; ttxp=0
        nodes=""; sep=""; step_rx=0; step_tx=0; tkeys=""
        if [ -r "$SLOTS_FILE" ]; then
            while read -r kind id vpn_if ts_if; do
                case "$kind" in
                N)
                    v_rx=$(interface_stat "$vpn_if" rx_bytes)
                    v_tx=$(interface_stat "$vpn_if" tx_bytes)
                    v_rxp=$(interface_stat "$vpn_if" rx_packets)
                    v_txp=$(interface_stat "$vpn_if" tx_packets)
                    vrx=$((vrx + v_rx)); vtx=$((vtx + v_tx)); vrxp=$((vrxp + v_rxp)); vtxp=$((vtxp + v_txp))
                    nodes="${nodes}${sep}\"${id}\": {\"vpn_rx\": \"${v_rx}\", \"vpn_tx\": \"${v_tx}\"}"
                    sep=", "
                    # A node that restarted has a fresh interface: its counters start
                    # again from zero, so the whole current value is new traffic.
                    key="${id}:${vpn_if}"
                    d_rx=$((v_rx - ${prev_rx[$key]:-0})); [ "$d_rx" -ge 0 ] || d_rx=$v_rx
                    d_tx=$((v_tx - ${prev_tx[$key]:-0})); [ "$d_tx" -ge 0 ] || d_tx=$v_tx
                    prev_rx[$key]=$v_rx; prev_tx[$key]=$v_tx
                    step_rx=$((step_rx + d_rx)); step_tx=$((step_tx + d_tx))
                    ;;
                T)
                    # Here id is the node, vpn_if holds the tailnet id.
                    tid="$vpn_if"
                    t_rx=$(interface_stat "$ts_if" rx_bytes)
                    t_tx=$(interface_stat "$ts_if" tx_bytes)
                    t_rxp=$(interface_stat "$ts_if" rx_packets)
                    t_txp=$(interface_stat "$ts_if" tx_packets)
                    trx=$((trx + t_rx)); ttx=$((ttx + t_tx)); trxp=$((trxp + t_rxp)); ttxp=$((ttxp + t_txp))
                    # What a tailnet downloads leaves the bridge through its ts
                    # interface (tx); what it uploads arrives there (rx).
                    key="${id}__${tid}"
                    d_rx=$((t_tx - ${tprev_rx[$key]:-0})); [ "$d_rx" -ge 0 ] || d_rx=$t_tx
                    d_tx=$((t_rx - ${tprev_tx[$key]:-0})); [ "$d_tx" -ge 0 ] || d_tx=$t_rx
                    tprev_rx[$key]=$t_tx; tprev_tx[$key]=$t_rx
                    tstep_rx[$key]=$d_rx; tstep_tx[$key]=$d_tx
                    tkeys="${tkeys}${key} "
                    ;;
                esac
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
        for key in $tkeys; do
            printf '%s %s %s\n' "$now_ms" "${tstep_rx[$key]}" "${tstep_tx[$key]}" >> "$TN_STATS_DIR/$key.recent.tsv"
            chmod 0644 "$TN_STATS_DIR/$key.recent.tsv" 2>/dev/null || true
        done
        trimmed=$((trimmed + 1))
        if [ "$trimmed" -ge 50 ]; then
            trimmed=0
            tmp="$RECENT_FILE.tmp.$$"
            tail -n "$RECENT_SAMPLES" "$RECENT_FILE" > "$tmp" && chmod 0644 "$tmp" && mv -f "$tmp" "$RECENT_FILE"
            for key in $tkeys; do
                tmp="$TN_STATS_DIR/$key.recent.tsv.tmp.$$"
                tail -n "$RECENT_SAMPLES" "$TN_STATS_DIR/$key.recent.tsv" > "$tmp" && chmod 0644 "$tmp" && mv -f "$tmp" "$TN_STATS_DIR/$key.recent.tsv"
            done
        fi

        # Daily totals, for the bridge and for every tailnet. After a container
        # restart, continue today's number.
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
        # A tailnet that just left the slots file (removed, or its node
        # stopped) must not take its unsaved bytes with it.
        for key in "${!tday_of[@]}"; do
            case " $tkeys " in
            *" $key "*) ;;
            *)
                flush_usage "${tday_of[$key]}" "${tday_rx[$key]}" "${tday_tx[$key]}" "$TN_STATS_DIR/$key.usage.tsv"
                unset "tday_of[$key]" "tday_rx[$key]" "tday_tx[$key]"
                ;;
            esac
        done
        for key in $tkeys; do
            if [ "${tday_of[$key]:-}" != "$today" ]; then
                if [ -n "${tday_of[$key]:-}" ]; then
                    flush_usage "${tday_of[$key]}" "${tday_rx[$key]}" "${tday_tx[$key]}" "$TN_STATS_DIR/$key.usage.tsv"
                fi
                tday_of[$key]="$today"; tday_rx[$key]=0; tday_tx[$key]=0
                if [ -f "$TN_STATS_DIR/$key.usage.tsv" ]; then
                    line=$(awk -v d="$today" '$1 == d {print $2, $3; exit}' "$TN_STATS_DIR/$key.usage.tsv")
                    if [ -n "$line" ]; then
                        tday_rx[$key]=${line%% *}; tday_tx[$key]=${line##* }
                    fi
                fi
            fi
            tday_rx[$key]=$((${tday_rx[$key]} + ${tstep_rx[$key]}))
            tday_tx[$key]=$((${tday_tx[$key]} + ${tstep_tx[$key]}))
        done
        if [ $((SECONDS - last_flush)) -ge "$USAGE_FLUSH_SECONDS" ]; then
            flush_usage "$day" "$day_rx" "$day_tx"
            for key in $tkeys; do
                flush_usage "$today" "${tday_rx[$key]}" "${tday_tx[$key]}" "$TN_STATS_DIR/$key.usage.tsv"
            done
            last_flush=$SECONDS
        fi
        sleep "$STATUS_UPDATE_INTERVAL"
    done
}

# Sets TN_IP_OUT. Not run in a subshell, so the address is remembered.
tn_ip() {
    local k="$1"
    if [ -z "${TN_IPS[$k]:-}" ]; then
        TN_IPS[$k]=$(tailscale --socket="${TN_SOCKS[$k]}" ip -4 2>/dev/null | head -n1 || true)
    fi
    TN_IP_OUT="${TN_IPS[$k]}"
}

# Sets NODE_IP_OUT: the address of the first tailnet of the node that is up.
node_ip() {
    local j k
    NODE_IP_OUT=""
    for ((j = 0; j < MAX_TAILNETS; j++)); do
        tn_slot "$1" "$j"; k=$TN_K
        [ -n "${TN_IDS[$k]+x}" ] || continue
        if [ "${TN_STATES[$k]}" = connected ]; then
            tn_ip "$k"; NODE_IP_OUT="$TN_IP_OUT"
            return 0
        fi
    done
    return 0
}

# While the VPN is up the node state, sign-in link and error follow its
# tailnets, so everything that reads the node keeps working as before.
refresh_node_state() {
    local i j k derived auth err
    for i in "${!PROFILE_IDS[@]}"; do
        [ "${PROFILE_VPN_UP[$i]:-0}" = 1 ] || continue
        [ "${PROFILE_STATES[$i]}" = degraded ] && continue
        derived=starting; auth=""; err=""
        for ((j = 0; j < MAX_TAILNETS; j++)); do
            tn_slot "$i" "$j"; k=$TN_K
            [ -n "${TN_IDS[$k]+x}" ] || continue
            [ "${TN_ENABLED[$k]}" = 1 ] || continue
            case "${TN_STATES[$k]}" in
                connected) derived=connected ;;
                pending)
                    [ "$derived" = connected ] || derived=pending
                    [ -n "$auth" ] || auth="${TN_AUTH_URLS[$k]}"
                    ;;
                error)
                    [ -n "$err" ] || err="${TN_ERRORS[$k]}"
                    [ "$derived" = starting ] && derived=error
                    ;;
            esac
        done
        PROFILE_STATES[$i]="$derived"
        PROFILE_AUTH_URLS[$i]="$auth"
        PROFILE_ERRORS[$i]="$err"
    done
}

# A node only keeps its tunnel up while at least one of its tailnets is on.
node_has_enabled_tailnet() {
    local i="$1" j k
    for ((j = 0; j < MAX_TAILNETS; j++)); do
        tn_slot "$i" "$j"; k=$TN_K
        [ -n "${TN_IDS[$k]+x}" ] || continue
        [ "${TN_ENABLED[$k]}" = 1 ] && return 0
    done
    return 1
}

node_wanted() {
    local i="$1"
    [ "${PROFILE_ENABLED[$i]}" = 1 ] && node_has_enabled_tailnet "$i"
}

write_status() {
    local now connected=false ok=true i j k first=1 tfirst ip state name host auth err
    local primary_ip="" primary_host="" primary_vpn_interface="" primary_auth_url=""
    local status_tmp="${STATUS_FILE}.tmp.$$" wanted tstate tip tup ton
    local status_ids=("${!PROFILE_IDS[@]}")

    refresh_node_state

    for i in "${status_ids[@]}"; do
        state="${PROFILE_STATES[$i]}"
        if [ "$state" = "connected" ]; then
            connected=true
            if [ -z "$primary_host" ]; then
                node_ip "$i"; primary_ip="$NODE_IP_OUT"
                primary_host="${PROFILE_HOSTNAMES[$i]}"
                primary_vpn_interface="${VPN_INTERFACES[$i]}"
            fi
        elif [ -z "$primary_auth_url" ] && [ -n "${PROFILE_AUTH_URLS[$i]}" ]; then
            primary_auth_url="${PROFILE_AUTH_URLS[$i]}"
        fi
        if node_wanted "$i" && { [ "$state" = degraded ] || [ "$state" = error ]; }; then
            ok=false
        fi
    done

    {
        now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
        printf '{"mode":"multi","vpn_mode":"multi","vpn_interface":"%s","connected":%s,"ok":%s,"tailscale_ip":"%s","hostname":"%s","auth_url":"%s","profiles":[' \
            "$primary_vpn_interface" "$connected" "$ok" "$primary_ip" "$(json_escape "$primary_host")" "$(json_escape "$primary_auth_url")"
        for i in "${status_ids[@]}"; do
            [ "$first" = 1 ] || printf ','
            first=0
            state="${PROFILE_STATES[$i]}"
            ip=""
            [ "$state" = "connected" ] && { node_ip "$i"; ip="$NODE_IP_OUT"; }
            name=$(json_escape "${PROFILE_NAMES[$i]}")
            host=$(json_escape "${PROFILE_HOSTNAMES[$i]}")
            auth=$(json_escape "${PROFILE_AUTH_URLS[$i]}")
            err=$(json_escape "${PROFILE_ERRORS[$i]}")
            wanted=false
            node_wanted "$i" && wanted=true
            # "enabled" is true only while something is meant to be running, so the
            # container health check does not fail for a node with every tailnet off.
            printf '{"id":"%s","name":"%s","vpn_mode":"%s","vpn_interface":"%s","tailscale_interface":"%s","connected":%s,"enabled":%s,"legacy":%s,"tailscale_ip":"%s","hostname":"%s","auth_url":"%s","error":"%s","state":"%s","tailnets":[' \
                "${PROFILE_IDS[$i]}" "$name" "${PROFILE_TYPES[$i]}" "${VPN_INTERFACES[$i]}" "${TN_IFS[$i]:-}" \
                "$([ "$state" = connected ] && echo true || echo false)" \
                "$wanted" \
                "$([ "${PROFILE_LEGACY[$i]}" = 1 ] && echo true || echo false)" \
                "$ip" "$host" "$auth" "$err" "$state"
            tfirst=1
            for ((j = 0; j < MAX_TAILNETS; j++)); do
                tn_slot "$i" "$j"; k=$TN_K
                [ -n "${TN_IDS[$k]+x}" ] || continue
                [ "$tfirst" = 1 ] || printf ','
                tfirst=0
                ton=false
                [ "${TN_ENABLED[$k]}" = 1 ] && ton=true
                tstate="${TN_STATES[$k]}"
                [ "$ton" = true ] && [ "${PROFILE_ENABLED[$i]}" = 1 ] || tstate="stopped"
                tip=""
                tup=false
                if [ "$tstate" = connected ]; then
                    tup=true
                    tn_ip "$k"; tip="$TN_IP_OUT"
                fi
                printf '{"id":"%s","name":"%s","hostname":"%s","interface":"%s","primary":%s,"on":%s,"up":%s,"ip":"%s","auth_url":"%s","error":"%s","state":"%s"}' \
                    "${TN_IDS[$k]}" "$(json_escape "${TN_NAMES[$k]}")" "$(json_escape "${TN_HOSTS[$k]}")" "${TN_IFS[$k]}" \
                    "$([ "$j" = 0 ] && echo true || echo false)" "$ton" "$tup" "$tip" \
                    "$(json_escape "${TN_AUTH_URLS[$k]}")" "$(json_escape "${TN_ERRORS[$k]}")" "$tstate"
            done
            printf ']}'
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
            # Tailnet files restart only their own tailnet, never the tunnel.
            case "${file##*/}" in ts_authkey|tailnet-primary.env) continue ;; esac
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
    PROFILE_STATES[$i]="new"
    PROFILE_AUTH_URLS[$i]=""
    PROFILE_ERRORS[$i]=""
    PROFILE_FAILURES[$i]=0
    PROFILE_RETRY_AT[$i]=0
    PROFILE_PROBE_IPS[$i]=""
    PROFILE_VPN_UP[$i]=0
    PROFILE_NAT[$i]=0
    VPN_PIDS[$i]=""
    load_profile "$i"
    echo "Profile $id added (slot $i)"
    sync_tailnets "$i"
    write_slots_file
    return 0
}

remove_profile() {
    local id="$1" i="${SLOT_OF[$1]}" j k
    echo "Profile $id removed"
    stop_profile "$i"
    for ((j = 0; j < MAX_TAILNETS; j++)); do
        tn_slot "$i" "$j"; k=$TN_K
        [ -n "${TN_IDS[$k]+x}" ] && forget_tailnet "$k"
    done
    # A removed node does not keep its Tailscale identities if the name comes back.
    if [ "${PROFILE_LEGACY[$i]}" != 1 ]; then
        rm -rf "${STATE_ROOT:?}/profiles/$id"
    else
        rm -rf "${STATE_ROOT:?}/profiles/$id/tailnets"
    fi
    unset "SLOT_OF[$id]"
    unset "PROFILE_IDS[$i]" "PROFILE_NAMES[$i]" "PROFILE_TYPES[$i]" "PROFILE_HOSTNAMES[$i]" "PROFILE_EXTRAS[$i]"
    unset "PROFILE_ENABLED[$i]" "PROFILE_LEGACY[$i]" "PROFILE_SIGS[$i]" "PROFILE_DIRS[$i]" "PROFILE_ERRORS[$i]"
    unset "VPN_INTERFACES[$i]" "VPN_PIDS[$i]" "PROFILE_VPN_UP[$i]" "PROFILE_NAT[$i]"
    unset "PROFILE_STATES[$i]" "PROFILE_AUTH_URLS[$i]" "PROFILE_FAILURES[$i]" "PROFILE_PROBE_IPS[$i]"
    unset "PROFILE_RETRY_AT[$i]"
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
        # The primary tailnet takes its hostname and extra arguments from the node.
        load_tailnet "$i"
        PROFILE_STATES[$i]="new"
        PROFILE_ERRORS[$i]=""
        PROFILE_AUTH_URLS[$i]=""
        PROFILE_RETRY_AT[$i]=0
        write_status
    fi
    sync_tailnets "$i"
}

# --- tailnets ---------------------------------------------------------------

# Tailnet j of node i. j = 0 is the primary tailnet, the one every node has.
sync_tailnets() {
    local i="$1" j k tid meta seen=" primary " dir
    dir="${PROFILE_DIRS[$i]}"
    sync_one_tailnet "$i" primary "$dir"
    for meta in "$dir"/tailnets/*/tailnet.env; do
        [ -f "$meta" ] || continue
        tid=$(basename "$(dirname "$meta")")
        case "$tid" in
            ''|primary|*[!a-z0-9-]*) continue ;;
        esac
        seen="${seen}${tid} "
        sync_one_tailnet "$i" "$tid" "$(dirname "$meta")"
    done
    for ((j = 1; j < MAX_TAILNETS; j++)); do
        tn_slot "$i" "$j"; k=$TN_K
        [ -n "${TN_IDS[$k]+x}" ] || continue
        case "$seen" in
            *" ${TN_IDS[$k]} "*) ;;
            *) remove_tailnet "$k" ;;
        esac
    done
}

tailnet_signature() {
    local i="$1" tid="$2" dir="$3" file
    {
        if [ "$tid" = primary ]; then
            for file in "$dir/ts_authkey" "$dir/tailnet-primary.env"; do
                [ -f "$file" ] && stat -c '%n %Y %s' "$file"
            done
        else
            for file in "$dir"/*; do
                [ -f "$file" ] && stat -c '%n %Y %s' "$file"
            done
        fi
    } 2>/dev/null | cksum | cut -d' ' -f1
}

sync_one_tailnet() {
    local i="$1" tid="$2" dir="$3" j k sig
    sig=$(tailnet_signature "$i" "$tid" "$dir")
    if [ -n "${TN_OF[$i/$tid]+x}" ]; then
        k="${TN_OF[$i/$tid]}"
        if [ "$sig" != "${TN_SIGS[$k]}" ]; then
            echo "Tailnet $tid of ${PROFILE_IDS[$i]} changed; restarting only this tailnet"
            stop_tailnet "$k"
            TN_SIGS[$k]="$sig"
            load_tailnet "$k"
            TN_STATES[$k]="new"
            TN_ERRORS[$k]=""
            TN_AUTH_URLS[$k]=""
            TN_RETRY_AT[$k]=0
            write_status
        fi
        return 0
    fi
    j=0
    if [ "$tid" != primary ]; then
        for ((j = 1; j < MAX_TAILNETS; j++)); do
            tn_slot "$i" "$j"; k=$TN_K
            [ -z "${TN_IDS[$k]+x}" ] && break
        done
        if [ "$j" -ge "$MAX_TAILNETS" ]; then
            echo "Tailnet $tid of ${PROFILE_IDS[$i]} ignored: at most $MAX_TAILNETS tailnets per exit node" >&2
            return 0
        fi
    fi
    tn_slot "$i" "$j"; k=$TN_K
    if [ $((100 + k)) -ge 250 ]; then
        echo "Tailnet $tid of ${PROFILE_IDS[$i]} ignored: no routing table left" >&2
        return 0
    fi
    TN_IDS[$k]="$tid"
    TN_NODES[$k]="$i"
    TN_OF[$i/$tid]="$k"
    TN_DIRS[$k]="$dir"
    TN_SIGS[$k]="$sig"
    TN_IFS[$k]="ts${k}"
    TN_TABLES[$k]="$((100 + k))"
    TN_PORTS[$k]="$((TS_PORT + k))"
    if [ "$tid" = primary ]; then
        TN_SOCKS[$k]="$SOCKET_DIR/${PROFILE_IDS[$i]}.sock"
    else
        TN_SOCKS[$k]="$SOCKET_DIR/${PROFILE_IDS[$i]}__${tid}.sock"
    fi
    TN_STATES[$k]="new"
    TN_AUTH_URLS[$k]=""
    TN_ERRORS[$k]=""
    TN_IPS[$k]=""
    TN_PIDS[$k]=""
    TN_UP_PIDS[$k]=""
    TN_FIREWALL[$k]=0
    TN_RETRY_AT[$k]=0
    load_tailnet "$k"
    echo "Tailnet $tid added to ${PROFILE_IDS[$i]} (slot $k)"
    write_slots_file
}

load_tailnet() {
    local k="$1" i tid dir meta
    # Called with a node slot, it reloads that node's primary tailnet.
    i="${TN_NODES[$k]:-}"
    [ -n "$i" ] || return 0
    tid="${TN_IDS[$k]}"
    dir="${TN_DIRS[$k]}"
    if [ "$tid" = primary ]; then
        meta="${PROFILE_DIRS[$i]}/tailnet-primary.env"
        TN_NAMES[$k]="$(metadata_value "$meta" NAME)"
        [ -n "${TN_NAMES[$k]}" ] || TN_NAMES[$k]="Main"
        TN_HOSTS[$k]="${PROFILE_HOSTNAMES[$i]}"
        TN_EXTRAS[$k]="${PROFILE_EXTRAS[$i]}"
        if [ "${PROFILE_LEGACY[$i]}" = 1 ]; then
            TN_STATEF[$k]="$STATE_ROOT/tailscaled.state"
        else
            TN_STATEF[$k]="$STATE_ROOT/profiles/${PROFILE_IDS[$i]}/tailscaled.state"
        fi
    else
        meta="$dir/tailnet.env"
        TN_NAMES[$k]="$(metadata_value "$meta" NAME)"
        [ -n "${TN_NAMES[$k]}" ] || TN_NAMES[$k]="$tid"
        TN_HOSTS[$k]="$(metadata_value "$meta" TS_HOSTNAME)"
        [ -n "${TN_HOSTS[$k]}" ] || TN_HOSTS[$k]="${PROFILE_HOSTNAMES[$i]}"
        TN_EXTRAS[$k]="$(metadata_value "$meta" TS_EXTRA_ARGS)"
        TN_STATEF[$k]="$STATE_ROOT/profiles/${PROFILE_IDS[$i]}/tailnets/$tid/tailscaled.state"
    fi
    TN_ENABLED[$k]=1
    [ "$(metadata_value "$meta" ENABLED)" = 0 ] && TN_ENABLED[$k]=0
    return 0
}

forget_tailnet() {
    local k="$1" i="${TN_NODES[$1]}"
    unset "TN_OF[$i/${TN_IDS[$k]}]"
    unset "TN_IDS[$k]" "TN_NODES[$k]" "TN_NAMES[$k]" "TN_HOSTS[$k]" "TN_EXTRAS[$k]" "TN_ENABLED[$k]"
    unset "TN_DIRS[$k]" "TN_SIGS[$k]" "TN_STATES[$k]" "TN_AUTH_URLS[$k]" "TN_ERRORS[$k]" "TN_IPS[$k]"
    unset "TN_PIDS[$k]" "TN_UP_PIDS[$k]" "TN_FIREWALL[$k]" "TN_RETRY_AT[$k]" "TN_IFS[$k]" "TN_SOCKS[$k]"
    unset "TN_TABLES[$k]" "TN_PORTS[$k]" "TN_STATEF[$k]"
}

remove_tailnet() {
    local k="$1" i="${TN_NODES[$1]}" tid="${TN_IDS[$1]}"
    echo "Tailnet $tid of ${PROFILE_IDS[$i]} removed"
    stop_tailnet "$k"
    rm -rf "${STATE_ROOT:?}/profiles/${PROFILE_IDS[$i]}/tailnets/$tid"
    forget_tailnet "$k"
    write_slots_file
    write_status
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

# k is the tailnet slot: every tailnet has its own fixed UDP port (TS_PORT + k).
underlay_rule() {
    local action="$1" k="$2"
    [ "$UNDERLAY_READY" = 1 ] || return 0
    ip rule "$action" priority "$((UNDERLAY_RULE_PRIORITY + k))" ipproto udp \
        sport "$((TS_PORT + k))" lookup "$UNDERLAY_TABLE" 2>/dev/null || true
}

# One tailnet may only talk to the VPN of its node, never to another tailnet:
# FORWARD is DROP by default and nothing here ever accepts ts<a> -> ts<b>.
firewall_rules() {
    local action="$1" k="$2" i="${TN_NODES[$2]}"
    local ts_if="${TN_IFS[$k]}" vpn_if="${VPN_INTERFACES[$i]}" mark="${TN_TABLES[$k]}"
    local mangle_action="$action"
    # The mark must be set before the shared restore-mark rule runs.
    [ "$action" = "-A" ] && mangle_action="-I"
    iptables -t mangle "$mangle_action" PREROUTING -i "$ts_if" -m conntrack --ctstate NEW -j CONNMARK --set-mark "$mark" 2>/dev/null
    iptables "$action" FORWARD -i "$ts_if" -o "$vpn_if" -j ACCEPT 2>/dev/null
    iptables "$action" FORWARD -i "$vpn_if" -o "$ts_if" -m conntrack --ctstate RELATED,ESTABLISHED -j ACCEPT 2>/dev/null
}

# NAT belongs to the tunnel, so it is set up once however many tailnets use it.
node_nat() {
    local action="$1" i="$2"
    iptables -t nat "$action" POSTROUTING -o "${VPN_INTERFACES[$i]}" -j MASQUERADE 2>/dev/null
}

activate_tailnet() {
    local k="$1" i="${TN_NODES[$1]}"
    local ts_if="${TN_IFS[$k]}" vpn_if="${VPN_INTERFACES[$i]}" table="${TN_TABLES[$k]}"

    ip route replace "100.64.0.0/10" dev "$ts_if" table "$table"
    ip route replace default dev "$vpn_if" table "$table"
    ip rule add iif "$ts_if" table "$table" pref "$((1000 + k))" 2>/dev/null || true
    ip rule add fwmark "$table" table "$table" pref "$((2000 + k))" 2>/dev/null || true
    underlay_rule add "$k"
    TN_STATES[$k]="connected"
    TN_AUTH_URLS[$k]=""
    TN_ERRORS[$k]=""
    TN_IPS[$k]=""
}

configure_tailnet_firewall() {
    local k="$1"
    [ "${TN_FIREWALL[$k]:-0}" = 1 ] && return 0
    [ "${TN_STATES[$k]}" = connected ] || return 0
    firewall_rules -A "$k"
    TN_FIREWALL[$k]=1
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

# Undo everything start_tailnet and activate_tailnet set up for one tailnet.
# The tunnel and the other tailnets of the node are left alone.
stop_tailnet() {
    local k="$1" table="${TN_TABLES[$1]:-}"
    [ -n "$table" ] || return 0
    if [ "${TN_FIREWALL[$k]:-0}" = 1 ]; then
        firewall_rules -D "$k"
        TN_FIREWALL[$k]=0
    fi
    while ip rule del pref "$((1000 + k))" 2>/dev/null; do :; done
    while ip rule del pref "$((2000 + k))" 2>/dev/null; do :; done
    while ip rule del priority "$((UNDERLAY_RULE_PRIORITY + k))" 2>/dev/null; do :; done
    if [ "${TN_IDS[$k]}" = primary ]; then
        # Its table is also the one the node's own health probe uses.
        ip route del "100.64.0.0/10" table "$table" 2>/dev/null || true
    else
        ip route flush table "$table" 2>/dev/null || true
    fi
    terminate_pid "${TN_UP_PIDS[$k]:-}"
    TN_UP_PIDS[$k]=""
    terminate_pid "${TN_PIDS[$k]:-}"
    TN_PIDS[$k]=""
    rm -f "${TN_SOCKS[$k]}"
    ip link delete "${TN_IFS[$k]}" >/dev/null 2>&1 || true
    TN_IPS[$k]=""
    TN_STATES[$k]="new"
}

# Undo everything start_profile set up for one node: its tailnets and its tunnel.
stop_profile() {
    local i="$1" vpn_if="${VPN_INTERFACES[$1]:-}" j k
    [ -n "$vpn_if" ] || return 0

    for ((j = 0; j < MAX_TAILNETS; j++)); do
        tn_slot "$i" "$j"; k=$TN_K
        [ -n "${TN_IDS[$k]+x}" ] && stop_tailnet "$k"
    done
    if [ "${PROFILE_NAT[$i]:-0}" = 1 ]; then
        node_nat -D "$i"
        PROFILE_NAT[$i]=0
    fi
    while ip rule del pref "$((3000 + i))" 2>/dev/null; do :; done
    ip route flush table "$((100 + i))" 2>/dev/null || true

    if [ "${PROFILE_TYPES[$i]:-}" = wireguard ]; then
        wg-quick down "$RUN_DIR/${vpn_if}.conf" >/dev/null 2>&1 || true
    fi
    terminate_pid "${VPN_PIDS[$i]:-}"
    VPN_PIDS[$i]=""
    ip link delete "$vpn_if" >/dev/null 2>&1 || true
    rm -f "$RUN_DIR/${vpn_if}.conf" "$RUN_DIR/${PROFILE_IDS[$i]}.ovpn" "$RUN_DIR/${PROFILE_IDS[$i]}.credentials"
    PROFILE_PROBE_IPS[$i]=""
    PROFILE_VPN_UP[$i]=0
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

fail_tailnet() {
    local k="$1" message="$2" i="${TN_NODES[$1]}"
    echo "Profile ${PROFILE_IDS[$i]}, tailnet ${TN_IDS[$k]}: $message" >&2
    stop_tailnet "$k"
    TN_STATES[$k]="error"
    TN_ERRORS[$k]="$message"
    TN_AUTH_URLS[$k]=""
    TN_RETRY_AT[$k]=$((SECONDS + RETRY_DELAY))
    write_status
}

# Brings the VPN tunnel of a node up. The tailnets come after, one by one.
start_profile() {
    local i="$1"
    local profile_id="${PROFILE_IDS[$i]}" directory="${PROFILE_DIRS[$i]}" mode="${PROFILE_TYPES[$i]}"
    local vpn_if="${VPN_INTERFACES[$i]}"
    local source running credentials wait_count probe_ip
    local vpn_user vpn_password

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

    # The node's own table sends everything out of its tunnel. Every tailnet
    # table does the same, so tailnets share this one tunnel.
    ip route replace default dev "$vpn_if" table "$((100 + i))"
    node_nat -A "$i"
    PROFILE_NAT[$i]=1

    # Give the container's own probe a route through this tunnel.
    # Some providers repeat the same tunnel address (Proton: 10.2.0.2) for every profile, so
    # a source-address rule cannot tell profiles apart. The probe binds its
    # source address AND the device (curl IP%iface), and an oif-keyed rule
    # matches exactly the flows pinned to that interface.
    local table="$((100 + i))"
    probe_ip=$(ip -4 -o addr show dev "$vpn_if" 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | head -n1)
    PROFILE_PROBE_IPS[$i]=""
    if [ -z "$probe_ip" ]; then
        echo "Profile ${PROFILE_IDS[$i]}: no tunnel address found; the HTTP probe is disabled for this profile" >&2
    elif ! ip rule add oif "$vpn_if" table "$table" pref "$((3000 + i))"; then
        echo "Profile ${PROFILE_IDS[$i]}: could not install the probe route; the HTTP probe is disabled for this profile" >&2
    else
        PROFILE_PROBE_IPS[$i]="$probe_ip"
    fi
    PROFILE_VPN_UP[$i]=1
    PROFILE_FAILURES[$i]=0
    PROFILE_STATES[$i]="starting"
    write_status
}

# Starts one tailnet on a node whose tunnel is up.
start_tailnet() {
    local k="$1" i="${TN_NODES[$1]}"
    local profile_id="${PROFILE_IDS[$i]}" tid="${TN_IDS[$k]}" ts_if="${TN_IFS[$k]}"
    local label="${profile_id}-${tid}"
    local wait_count state_file authkey up_log up_pid auth_url
    local extra_args=()

    TN_STATES[$k]="starting"
    TN_ERRORS[$k]=""
    TN_AUTH_URLS[$k]=""
    write_status
    echo "Starting tailnet $tid of $profile_id"

    # The node from before profiles existed keeps the Tailscale identity it had.
    state_file="${TN_STATEF[$k]}"
    mkdir -p "$(dirname "$state_file")"
    rm -f "${TN_SOCKS[$k]}"
    tailscaled --state="$state_file" --socket="${TN_SOCKS[$k]}" \
        --statedir="$(dirname "$state_file")" --tun="$ts_if" --port="${TN_PORTS[$k]}" \
        >"$RUN_DIR/bridge-${label}-tailscale.log" 2>&1 &
    TN_PIDS[$k]=$!
    wait_count=0
    while [ "$wait_count" -lt 30 ]; do
        [ -S "${TN_SOCKS[$k]}" ] && break
        wait_count=$((wait_count + 1))
        sleep 1
    done
    if [ ! -S "${TN_SOCKS[$k]}" ]; then
        fail_tailnet "$k" "tailscaled did not start."
        return 0
    fi

    if [ "$tid" = primary ] && [ "${PROFILE_LEGACY[$i]}" = 1 ]; then
        authkey="${TS_AUTHKEY:-}"
        [ -n "$authkey" ] || authkey=$(read_secret "${TS_AUTHKEY_FILE:-}")
    else
        authkey=$(read_secret "${TN_DIRS[$k]}/ts_authkey")
    fi
    if [ -n "${TN_EXTRAS[$k]}" ]; then read -r -a extra_args <<< "${TN_EXTRAS[$k]}"; fi
    up_log="$RUN_DIR/bridge-${label}-up.log"
    rm -f "$up_log"
    tailscale --socket="${TN_SOCKS[$k]}" up --authkey="$authkey" \
        --hostname="${TN_HOSTS[$k]}" --advertise-exit-node \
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
        TN_UP_PIDS[$k]="$up_pid"
        TN_AUTH_URLS[$k]="$auth_url"
        TN_STATES[$k]="pending"
        echo "Profile $profile_id, tailnet $tid: waiting for Tailscale sign-in; the others keep running" >&2
        write_status
        return 0
    fi
    if ! wait "$up_pid"; then
        fail_tailnet "$k" "Tailscale sign-in failed. Check the auth key."
        return 0
    fi

    activate_tailnet "$k"
    configure_tailnet_firewall "$k"
    write_status
}

process_pending_tailnets() {
    local k up_pid
    for k in "${!TN_IDS[@]}"; do
        [ "${TN_STATES[$k]}" = pending ] || continue
        up_pid="${TN_UP_PIDS[$k]:-}"
        [ -n "$up_pid" ] || continue
        TN_AUTH_URLS[$k]=$(grep -oE "https://login\.tailscale\.com/a/[A-Za-z0-9]+" "$RUN_DIR/bridge-${PROFILE_IDS[${TN_NODES[$k]}]}-${TN_IDS[$k]}-up.log" 2>/dev/null | head -n1 || true)
        if kill -0 "$up_pid" 2>/dev/null; then
            continue
        fi
        if wait "$up_pid"; then
            TN_UP_PIDS[$k]=""
            activate_tailnet "$k"
            configure_tailnet_firewall "$k"
            echo "Profile ${PROFILE_IDS[${TN_NODES[$k]}]}, tailnet ${TN_IDS[$k]} authenticated and is now connected"
        else
            TN_UP_PIDS[$k]=""
            fail_tailnet "$k" "Tailscale sign-in failed or expired. Try again."
        fi
    done
}

# Start nodes that should run, stop the ones switched off, retry failed ones.
# A node runs while it is on and at least one of its tailnets is on.
reconcile_profiles() {
    local i j k
    for i in "${!PROFILE_IDS[@]}"; do
        if ! node_wanted "$i"; then
            if [ "${PROFILE_STATES[$i]}" != stopped ] || [ "${PROFILE_VPN_UP[$i]:-0}" = 1 ]; then
                stop_profile "$i"
                PROFILE_STATES[$i]="stopped"
                PROFILE_AUTH_URLS[$i]=""
                PROFILE_ERRORS[$i]=""
                echo "Profile ${PROFILE_IDS[$i]} switched off"
                write_status
            fi
            continue
        fi
        if [ "${PROFILE_VPN_UP[$i]:-0}" != 1 ]; then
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
        fi
        [ "${PROFILE_VPN_UP[$i]:-0}" = 1 ] || continue
        for ((j = 0; j < MAX_TAILNETS; j++)); do
            tn_slot "$i" "$j"; k=$TN_K
            [ -n "${TN_IDS[$k]+x}" ] || continue
            if [ "${TN_ENABLED[$k]}" != 1 ]; then
                if [ "${TN_STATES[$k]}" != stopped ]; then
                    stop_tailnet "$k"
                    TN_STATES[$k]="stopped"
                    TN_AUTH_URLS[$k]=""
                    TN_ERRORS[$k]=""
                    echo "Profile ${PROFILE_IDS[$i]}, tailnet ${TN_IDS[$k]} switched off"
                    write_status
                fi
                continue
            fi
            case "${TN_STATES[$k]}" in
                new|stopped)
                    start_tailnet "$k"
                    ;;
                error)
                    if [ "$SECONDS" -ge "${TN_RETRY_AT[$k]:-0}" ]; then
                        echo "Profile ${PROFILE_IDS[$i]}, tailnet ${TN_IDS[$k]}: trying again"
                        start_tailnet "$k"
                    fi
                    ;;
            esac
        done
    done
}

check_profiles_health() {
    local i k
    for i in "${!PROFILE_IDS[@]}"; do
        [ "${PROFILE_STATES[$i]}" = connected ] || [ "${PROFILE_STATES[$i]}" = degraded ] || continue
        if { [ "${PROFILE_TYPES[$i]}" = openvpn ] && ! kill -0 "${VPN_PIDS[$i]}" 2>/dev/null; } || \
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
    # A tailnet whose tailscaled died restarts alone, with the tunnel untouched.
    for k in "${!TN_IDS[@]}"; do
        [ "${TN_STATES[$k]}" = connected ] || continue
        if ! kill -0 "${TN_PIDS[$k]}" 2>/dev/null; then
            fail_tailnet "$k" "tailscaled stopped; restarting this tailnet."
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
    process_pending_tailnets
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
