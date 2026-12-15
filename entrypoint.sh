#!/bin/bash

# Terminar imediatamente em caso de erro não tratado
set -e
umask 077

echo "============================================="
echo "     Tailscale VPN Bridge - Exit Node        "
echo "============================================="

WG_RUNNING_CONF="/tmp/wgvpn.conf"
STATUS_WRITER_PID=""
STATUS_UPDATE_INTERVAL="${STATUS_UPDATE_INTERVAL:-2}"
# Resolvidores usados quando o DNS do túnel não responde. Continuam a sair
# pelo túnel VPN; servem apenas para os pedidos do próprio container bridge.
# Padrão apenas quando a variável está ausente: uma lista vazia desativa.
DNS_FALLBACK_SERVERS="${DNS_FALLBACK_SERVERS-1.1.1.1 9.9.9.9}"

# Validate this before starting VPN or Tailscale services. The upper bound
# keeps the value safe for browser timers (which use signed 32-bit delays).
case "$STATUS_UPDATE_INTERVAL" in
    ''|*[!0-9]*|0*)
        echo "Error: STATUS_UPDATE_INTERVAL must be a positive integer." >&2
        exit 1
        ;;
esac
if [ "${#STATUS_UPDATE_INTERVAL}" -gt 7 ] || {
    [ "${#STATUS_UPDATE_INTERVAL}" -eq 7 ] &&
    [ "$STATUS_UPDATE_INTERVAL" -gt 2147483 ]
}; then
    echo "Error: STATUS_UPDATE_INTERVAL must not exceed 2147483 seconds." >&2
    exit 1
fi

# Tailscale's own WireGuard UDP (the underlay) leaves through the local network
# instead of the VPN tunnel. The VPN provider's NAT changes the mapping per
# destination, which forces every peer onto a DERP relay. Only this fixed UDP
# source port is routed outside the tunnel; client traffic, DNS, control plane
# and DERP still use the VPN.
TS_PORT="${TS_PORT:-41641}"
TS_DIRECT_UNDERLAY="${TS_DIRECT_UNDERLAY:-1}"
UNDERLAY_TABLE="51900"
UNDERLAY_RULE_PRIORITY="5200"
case "$TS_PORT" in
    ''|*[!0-9]*|0*)
        echo "Error: TS_PORT must be an integer between 1 and 65535." >&2
        exit 1
        ;;
esac
if [ "${#TS_PORT}" -gt 5 ] || [ "$TS_PORT" -gt 65535 ]; then
    echo "Error: TS_PORT must be an integer between 1 and 65535." >&2
    exit 1
fi

configure_forwarding() {
    echo "Configuring IP forwarding before starting Tailscale..."

    if ! sysctl -w net.ipv4.ip_forward=1 2>/dev/null; then
        if [ "$(sysctl -n net.ipv4.ip_forward 2>/dev/null || echo 0)" != "1" ]; then
            echo "Error: could not enable net.ipv4.ip_forward." >&2
            exit 1
        fi
    fi

    # Tailscale checks IPv6 forwarding too. IPv6 itself stays disabled and the
    # IPv6 FORWARD chain is dropped, so this does not create an unprotected path.
    if ! sysctl -w net.ipv6.conf.all.forwarding=1 2>/dev/null; then
        if [ "$(sysctl -n net.ipv6.conf.all.forwarding 2>/dev/null || echo 0)" != "1" ]; then
            echo "Warning: could not enable net.ipv6.conf.all.forwarding; the console may show a warning." >&2
        fi
    fi
    sysctl -w net.ipv6.conf.default.forwarding=1 2>/dev/null || true

    sysctl -w net.ipv6.conf.all.disable_ipv6=1 2>/dev/null || true
    sysctl -w net.ipv6.conf.default.disable_ipv6=1 2>/dev/null || true
}

configure_forwarding

IPV6_DISABLED=$(sysctl -n net.ipv6.conf.all.disable_ipv6 2>/dev/null || echo "0")

# Escreve /etc/resolv.conf com os resolvidores primários dados seguidos dos
# de reserva: sem duplicados, com IPv6 filtrado quando desativado e no
# máximo três (musl e c-ares ignoram um quarto silenciosamente).
write_resolv_conf() {
    local resolver_count=0 declared="" dns
    {
        echo "options timeout:2 attempts:2"
        for dns in $1 $DNS_FALLBACK_SERVERS; do
            dns=$(echo "$dns" | tr -d ' ')
            [ -n "$dns" ] || continue
            case " $declared " in
                *" $dns "*) continue ;;
            esac
            if [ "$IPV6_DISABLED" != "1" ] || [ "${dns#*:}" = "$dns" ]; then
                echo "nameserver $dns"
                declared="$declared $dns"
                resolver_count=$((resolver_count + 1))
                if [ "$resolver_count" -ge 3 ]; then
                    break
                fi
            fi
        done
    } > /etc/resolv.conf 2>/dev/null || true
}

profile_has_vpn_config() {
    local metadata="$1"
    local directory
    local mode
    directory=$(dirname "$metadata")
    mode=$(sed -n 's/^VPN_TYPE=//p' "$metadata" | head -n1 | tr '[:upper:]' '[:lower:]')
    case "$mode" in
        wireguard)
            [ -f "$directory/wireguard.conf" ]
            ;;
        openvpn)
            [ -f "$directory/openvpn.ovpn" ]
            ;;
        ''|auto)
            [ -f "$directory/wireguard.conf" ] || [ -f "$directory/openvpn.ovpn" ]
            ;;
        *)
            return 1
            ;;
    esac
}

# When the Web UI has created profiles, run the multi-exit-node supervisor.
# Without profiles, keep the legacy single-profile mode.
if [ "${MULTI_PROFILE_ENABLED:-1}" != "0" ]; then
    for profile_metadata in /etc/bridge-profiles/*/profile.env; do
        if [ -f "$profile_metadata" ] && profile_has_vpn_config "$profile_metadata"; then
            exec /multi-entrypoint.sh
        fi
    done
fi

# Função de limpeza para encerramento gracioso
cleanup() {
    echo "Sinal de paragem recebido. A encerrar serviços..."
    if [ -n "$STATUS_WRITER_PID" ]; then
        kill -TERM "$STATUS_WRITER_PID" 2>/dev/null || true
    fi
    write_status "false" 2>/dev/null || true
    rm -f "$TRAFFIC_FILE" 2>/dev/null || true
    if [ "$VPN_MODE" = "wireguard" ]; then
        echo "A desligar interface WireGuard..."
        wg-quick down "$WG_RUNNING_CONF" 2>/dev/null || wg-quick down wgvpn 2>/dev/null || true
    elif [ "$VPN_MODE" = "openvpn" ]; then
        echo "A parar o OpenVPN..."
        if [ -n "$OPENVPN_PID" ]; then
            kill -TERM "$OPENVPN_PID" 2>/dev/null || true
        fi
    fi
    echo "A parar o Tailscale daemon..."
    if [ -n "$TAILSCALED_PID" ]; then
        kill -TERM "$TAILSCALED_PID" 2>/dev/null || true
    fi
    exit 0
}

# Capturar sinais de encerramento do Docker (SIGTERM e SIGINT)
trap cleanup SIGTERM SIGINT

# 0. Estado partilhado (lido pela Web UI através de um volume Docker)
STATUS_DIR="/var/run/bridge-status"
STATUS_FILE="$STATUS_DIR/status.json"
TRAFFIC_FILE="$STATUS_DIR/traffic.json"
mkdir -p "$STATUS_DIR"
read_secret_file() {
    if [ -z "${1:-}" ] || [ ! -r "$1" ]; then
        echo "Erro: secret file ausente ou ilegível: ${1:-}" >&2
        exit 1
    fi
    tr -d '\r\n' < "$1"
}

if [ -n "${TS_AUTHKEY_FILE:-}" ]; then
    TS_AUTHKEY="$(read_secret_file "$TS_AUTHKEY_FILE")"
fi
# VPN_USER/VPN_PASSWORD replace PROTONVPN_USER/PROTONVPN_PASSWORD. The old
# names keep working so existing .env files do not need changes.
if [ -n "${VPN_USER_FILE:-${PROTONVPN_USER_FILE:-}}" ]; then
    VPN_USER="$(read_secret_file "${VPN_USER_FILE:-${PROTONVPN_USER_FILE:-}}")"
fi
if [ -n "${VPN_PASSWORD_FILE:-${PROTONVPN_PASSWORD_FILE:-}}" ]; then
    VPN_PASSWORD="$(read_secret_file "${VPN_PASSWORD_FILE:-${PROTONVPN_PASSWORD_FILE:-}}")"
fi
VPN_USER="${VPN_USER:-${PROTONVPN_USER:-}}"
VPN_PASSWORD="${VPN_PASSWORD:-${PROTONVPN_PASSWORD:-}}"

write_status() {
    local connected="$1"
    local auth_url="${2:-}"
    local ts_ip=""
    if [ "$connected" = "true" ]; then
        ts_ip=$(tailscale ip -4 2>/dev/null | head -n1)
    fi
    local status_tmp="${STATUS_FILE}.tmp.${BASHPID:-$$}"
    cat > "$status_tmp" <<EOF
{
  "vpn_mode": "${VPN_MODE:-}",
  "vpn_interface": "${VPN_INTERFACE:-}",
  "connected": ${connected},
  "tailscale_ip": "${ts_ip}",
  "hostname": "${HOSTNAME:-}",
  "auth_url": "${auth_url}",
  "last_updated": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
EOF
    # A Web UI runs as an unprivileged user in another container and only needs
    # to read this status file. It never contains VPN credentials.
    chmod 0644 "$status_tmp"
    mv -f "$status_tmp" "$STATUS_FILE"
}

interface_stat() {
    local interface="$1"
    local stat="$2"
    local path="/sys/class/net/${interface}/statistics/${stat}"
    if [ -n "$interface" ] && [ -r "$path" ]; then
        cat "$path"
    else
        echo 0
    fi
}

active_exit_node_clients() {
    # Count unique Tailscale source addresses in forwarded conntrack entries.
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

write_traffic() {
    local ts_rx_bytes
    local ts_tx_bytes
    local ts_rx_packets
    local ts_tx_packets
    local vpn_rx_bytes
    local vpn_tx_bytes
    local vpn_rx_packets
    local vpn_tx_packets
    local exit_node_clients
    ts_rx_bytes=$(interface_stat "tailscale0" "rx_bytes")
    ts_tx_bytes=$(interface_stat "tailscale0" "tx_bytes")
    ts_rx_packets=$(interface_stat "tailscale0" "rx_packets")
    ts_tx_packets=$(interface_stat "tailscale0" "tx_packets")
    vpn_rx_bytes=$(interface_stat "${VPN_INTERFACE:-}" "rx_bytes")
    vpn_tx_bytes=$(interface_stat "${VPN_INTERFACE:-}" "tx_bytes")
    vpn_rx_packets=$(interface_stat "${VPN_INTERFACE:-}" "rx_packets")
    vpn_tx_packets=$(interface_stat "${VPN_INTERFACE:-}" "tx_packets")
    exit_node_clients=$(active_exit_node_clients)
    local traffic_tmp="${TRAFFIC_FILE}.tmp.${BASHPID:-$$}"
    cat > "$traffic_tmp" <<EOF
{
  "tailscale_rx_bytes": "${ts_rx_bytes}",
  "tailscale_tx_bytes": "${ts_tx_bytes}",
  "tailscale_rx_packets": "${ts_rx_packets}",
  "tailscale_tx_packets": "${ts_tx_packets}",
  "vpn_rx_bytes": "${vpn_rx_bytes}",
  "vpn_tx_bytes": "${vpn_tx_bytes}",
  "vpn_rx_packets": "${vpn_rx_packets}",
  "vpn_tx_packets": "${vpn_tx_packets}",
  "exit_node_clients": ${exit_node_clients},
  "traffic_updated": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
EOF
    chmod 0644 "$traffic_tmp"
    mv -f "$traffic_tmp" "$TRAFFIC_FILE"
}

# Do not expose counters from a previous container run while the bridge is
# booting or waiting for Tailscale/VPN authentication.
rm -f "$TRAFFIC_FILE"
write_status "false"

# 1. Definir e Validar o Modo de VPN
# shellcheck source=lib/vpn-files.sh
. /usr/local/lib/vpn-files.sh
# Any WireGuard .conf or OpenVPN .ovpn works. vpn.conf/vpn.ovpn win, then the
# legacy protonvpn.* names, then the first matching file.
WG_CONF="$(find_vpn_file /etc/wireguard conf vpn.conf protonvpn.conf)"
OVPN_CONF="$(find_vpn_file /etc/openvpn ovpn vpn.ovpn protonvpn.ovpn)"
OVPN_CREDS="/tmp/vpn-credentials.txt"
VPN_MODE=""

# Converter VPN_TYPE para minúsculas se existir
if [ -n "$VPN_TYPE" ]; then
    VPN_TYPE=$(echo "$VPN_TYPE" | tr '[:upper:]' '[:lower:]')
fi

if [ -z "$VPN_TYPE" ] || [ "$VPN_TYPE" = "auto" ]; then
    echo "Detecção automática de protocolo ativada..."
    if [ -f "$WG_CONF" ]; then
        VPN_MODE="wireguard"
    elif [ -f "$OVPN_CONF" ]; then
        VPN_MODE="openvpn"
    else
        echo "Erro: Não foi encontrado nenhum ficheiro de configuração VPN!"
        echo "Coloque um ficheiro .conf (WireGuard) em /etc/wireguard/ ou um .ovpn (OpenVPN) em /etc/openvpn/."
        exit 1
    fi
elif [ "$VPN_TYPE" = "wireguard" ]; then
    VPN_MODE="wireguard"
elif [ "$VPN_TYPE" = "openvpn" ]; then
    VPN_MODE="openvpn"
else
    echo "Erro: VPN_TYPE inválido ($VPN_TYPE). Escolha 'wireguard' ou 'openvpn'."
    exit 1
fi

echo "Modo de VPN selecionado: $VPN_MODE"

# Validar ficheiros para o modo selecionado
if [ "$VPN_MODE" = "wireguard" ]; then
    if [ ! -f "$WG_CONF" ]; then
        echo "Erro: Não existe nenhum ficheiro .conf WireGuard em /etc/wireguard/"
        exit 1
    fi
elif [ "$VPN_MODE" = "openvpn" ]; then
    if [ ! -f "$OVPN_CONF" ]; then
        echo "Erro: Não existe nenhum ficheiro .ovpn OpenVPN em /etc/openvpn/"
        exit 1
    fi
    
    # Gerir credenciais do OpenVPN
    if [ -f "/etc/openvpn/credentials.txt" ]; then
        echo "A utilizar o ficheiro de credenciais montado em /etc/openvpn/credentials.txt..."
        cp /etc/openvpn/credentials.txt "$OVPN_CREDS"
        chmod 600 "$OVPN_CREDS"
    elif [ ! -f "$OVPN_CREDS" ]; then
        if [ -n "$VPN_USER" ] && [ -n "$VPN_PASSWORD" ]; then
            echo "A criar o ficheiro de credenciais OpenVPN..."
            echo "$VPN_USER" > "$OVPN_CREDS"
            echo "$VPN_PASSWORD" >> "$OVPN_CREDS"
            chmod 600 "$OVPN_CREDS"
        else
            echo "Erro: Configuração OpenVPN encontrada, mas falta o ficheiro de credenciais"
            echo "ou as variáveis VPN_USER e VPN_PASSWORD no ficheiro .env."
            exit 1
        fi
    fi
fi

# 2. Iniciar o Daemon do Tailscale (tailscaled)
echo "A iniciar o daemon do Tailscale (tailscaled)..."
mkdir -p /var/lib/tailscale /var/run/tailscale

# Se o socket antigo ainda existir devido a um crash anterior, limpá-lo
rm -f /var/run/tailscale/tailscaled.sock

# Guardar a rota local original antes de a VPN substituir a rota por defeito.
UNDERLAY_ROUTE=$(ip route show default | awk '$1 == "default" && $2 == "via" {print $3, $5; exit}')
UNDERLAY_GATEWAY=${UNDERLAY_ROUTE%% *}
UNDERLAY_DEVICE=${UNDERLAY_ROUTE#* }

tailscaled --state=/var/lib/tailscale/tailscaled.state --socket=/var/run/tailscale/tailscaled.sock --port="$TS_PORT" &
TAILSCALED_PID=$!

# Aguardar que o socket do tailscaled fique ativo
echo "A aguardar pelo socket do Tailscale..."
socket_wait=0
while [ "$socket_wait" -lt 30 ]; do
    socket_wait=$((socket_wait + 1))
    if [ -S /var/run/tailscale/tailscaled.sock ]; then
        break
    fi
    sleep 0.5
done

if [ ! -S /var/run/tailscale/tailscaled.sock ]; then
    echo "Erro: O daemon tailscaled não iniciou corretamente."
    exit 1
fi
echo "Tailscale daemon está ativo!"

# 3. Estabelecer a Conexão VPN
VPN_INTERFACE=""

if [ "$VPN_MODE" = "wireguard" ]; then
    echo "A ligar à VPN via WireGuard..."
    
    # Prevenir conflitos do resolvconf com Docker bind-mounts em /etc/resolv.conf
    # Cria uma cópia funcional do ficheiro sem a diretiva DNS do wg-quick
    if [ "$IPV6_DISABLED" = "1" ]; then
        sed -E \
            -e 's/^([[:space:]]*Address[[:space:]]*=[^,]+),.*/\1/' \
            -e 's/^([[:space:]]*AllowedIPs[[:space:]]*=[^,]+),.*/\1/' \
            -e 's/^([[:space:]]*DNS[[:space:]]*=)/# \1/gI' \
            "$WG_CONF" > "$WG_RUNNING_CONF"
    else
        sed 's/^\([[:space:]]*DNS[[:space:]]*=\)/# \1/gI' "$WG_CONF" > "$WG_RUNNING_CONF"
    fi
    DNS_SERVERS=$(grep -i "^[[:space:]]*DNS" "$WG_CONF" | head -n1 | cut -d'=' -f2 | tr ',' ' ')

    # Verificar se o módulo de kernel WireGuard está disponível na máquina hospedeira.
    # Caso contrário, forçar o wg-quick a usar a implementação em userspace (wireguard-go)
    if ! ip link add dev wg-test-link type wireguard >/dev/null 2>&1; then
        echo "Módulo de kernel do WireGuard não detectado. A usar wireguard-go (userspace)..."
        export WG_QUICK_USERSPACE_IMPLEMENTATION=wireguard-go
    else
        ip link delete dev wg-test-link
    fi
    
    # Em Docker-in-LXC, o namespace pode impedir a escrita de
    # net.ipv4.conf.all.src_valid_mark. Nesse caso, o routing automático do
    # wg-quick falha; usamos Table=off e instalamos as rotas equivalentes.
    # Não testamos aqui se o valor já vem a 1 dos sysctls do compose: o modo
    # manual é o caminho validado em LXC e evitar o routing automático do
    # wg-quick (regras fwmark + suppress_prefixlength, regras nft raw) mantém
    # o arranque no percurso que conhecemos.
    WG_MANUAL_ROUTING="0"
    if ! sysctl -q net.ipv4.conf.all.src_valid_mark=1 2>/dev/null; then
        WG_ENDPOINT=$(awk -F= '/^[[:space:]]*Endpoint[[:space:]]*=/{gsub(/[[:space:]]/, "", $2); print $2; exit}' "$WG_RUNNING_CONF")
        WG_ENDPOINT_IP="${WG_ENDPOINT%:*}"
        WG_DEFAULT_ROUTE=$(ip route show default | awk '$1 == "default" {print $3, $5; exit}')
        WG_DEFAULT_GATEWAY=${WG_DEFAULT_ROUTE%% *}
        WG_DEFAULT_DEVICE=${WG_DEFAULT_ROUTE#* }
        if [ -z "$WG_ENDPOINT_IP" ] || [ -z "$WG_DEFAULT_GATEWAY" ] || [ -z "$WG_DEFAULT_DEVICE" ]; then
            echo "Erro: não foi possível determinar a rota original para o endpoint WireGuard."
            exit 1
        fi
        sed '/^\[Interface\]$/a Table = off' "$WG_RUNNING_CONF" > /tmp/wgvpn.tmp.conf
        mv -f /tmp/wgvpn.tmp.conf /tmp/wgvpn.conf
        WG_RUNNING_CONF="/tmp/wgvpn.conf"
        WG_MANUAL_ROUTING="1"
        echo "Aviso: a usar routing WireGuard manual (ambiente Docker-in-LXC)."
    fi

    # Iniciar WireGuard
    wg-quick up "$WG_RUNNING_CONF"
    VPN_INTERFACE="wgvpn"

    if [ "$WG_MANUAL_ROUTING" = "1" ]; then
        ip route replace "${WG_ENDPOINT_IP}/32" via "$WG_DEFAULT_GATEWAY" dev "$WG_DEFAULT_DEVICE"
        ip route replace default dev "$VPN_INTERFACE"
    fi

    # Aplicar DNS do túnel VPN diretamente a /etc/resolv.conf sem quebrar o bind mount.
    # A Alpine usa musl, que consulta os nameservers em paralelo; os servidores de
    # reserva respondem assim que o DNS do túnel deixa de responder, evitando que o
    # curl dos testes de saúde esgote o tempo limite e reinicie o container em loop.
    if [ -n "$DNS_SERVERS" ] || [ -n "$DNS_FALLBACK_SERVERS" ]; then
        echo "A configurar DNS do túnel VPN..."
        write_resolv_conf "$DNS_SERVERS"
    fi

elif [ "$VPN_MODE" = "openvpn" ]; then
    echo "A ligar à VPN via OpenVPN..."
    
    # Garantir que o dispositivo de túnel TUN/TAP existe no container
    mkdir -p /dev/net
    if [ ! -c /dev/net/tun ]; then
        mknod /dev/net/tun c 10 200
    fi
    
    # Iniciar OpenVPN em segundo plano
    openvpn --config "$OVPN_CONF" --auth-user-pass "$OVPN_CREDS" --dev tun0 --auth-nocache &
    OPENVPN_PID=$!
    unset VPN_PASSWORD PROTONVPN_PASSWORD
    VPN_INTERFACE="tun0"
    
    # Aguardar até que a interface tun0 esteja criada e tenha um IP
    echo "A aguardar pela interface tun0 do OpenVPN..."
    vpn_wait=0
    while [ "$vpn_wait" -lt 30 ]; do
        vpn_wait=$((vpn_wait + 1))
        if ip addr show dev tun0 2>/dev/null | grep -q "inet "; then
            break
        fi
        sleep 1
    done

    # O DNS empurrado pelo OpenVPN (ou o DNS embutido do Docker) pode gelar
    # como o resolvidor do túnel WireGuard. Mantemos os resolvidores já
    # configurados e acrescentamos os de reserva para as sondas não falharem.
    if [ -n "$DNS_FALLBACK_SERVERS" ] && [ -r /etc/resolv.conf ]; then
        echo "A configurar DNS de reserva do túnel VPN..."
        current_servers=$(awk '/^[[:space:]]*nameserver/ {print $2}' /etc/resolv.conf | tr '\n' ' ')
        write_resolv_conf "$current_servers"
    fi
fi

# Validar se a interface VPN obteve IP com sucesso
if ! ip addr show dev "$VPN_INTERFACE" 2>/dev/null | grep -q "inet "; then
    echo "Erro: A interface VPN ($VPN_INTERFACE) não obteve um endereço IP."
    exit 1
fi
echo "Conexão VPN estabelecida com sucesso na interface $VPN_INTERFACE!"

configure_tailscale_underlay() {
    if [ "$TS_DIRECT_UNDERLAY" != "1" ]; then
        echo "TS_DIRECT_UNDERLAY desativado: o Tailscale comunica com os peers através da VPN."
        return 0
    fi
    if [ -z "$UNDERLAY_GATEWAY" ] || [ -z "$UNDERLAY_DEVICE" ]; then
        echo "Aviso: rota local original desconhecida; o Tailscale vai usar relays DERP." >&2
        return 0
    fi
    echo "A encaminhar o UDP do Tailscale (porta $TS_PORT) pela rede local para ligações diretas..."
    while ip rule del priority "$UNDERLAY_RULE_PRIORITY" 2>/dev/null; do :; done
    # Uma falha aqui não pode derrubar o exit node: sem a regra, o Tailscale
    # continua a funcionar através da VPN e dos relays DERP.
    if ! ip route replace default via "$UNDERLAY_GATEWAY" dev "$UNDERLAY_DEVICE" table "$UNDERLAY_TABLE" ||
        ! ip rule add priority "$UNDERLAY_RULE_PRIORITY" ipproto udp sport "$TS_PORT" lookup "$UNDERLAY_TABLE"; then
        echo "Aviso: não foi possível configurar a rota direta do Tailscale; vai usar relays DERP." >&2
        ip rule del priority "$UNDERLAY_RULE_PRIORITY" 2>/dev/null || true
        ip route flush table "$UNDERLAY_TABLE" 2>/dev/null || true
    fi
}

configure_tailscale_underlay

# 4. Configurar Regras do Firewall (iptables NAT). O forwarding foi ativado
# antes do tailscaled para que o Tailscale veja o estado correto desde o arranque.
echo "A aplicar regras de iptables para o encaminhamento..."
# Resetar regras de encaminhamento
iptables -F FORWARD || true
iptables -P FORWARD DROP

# Permitir tráfego vindo do Tailscale com destino à VPN
iptables -A FORWARD -i tailscale0 -o "$VPN_INTERFACE" -j ACCEPT
# Permitir tráfego de resposta voltando da VPN para o Tailscale
iptables -A FORWARD -i "$VPN_INTERFACE" -o tailscale0 -m state --state RELATED,ESTABLISHED -j ACCEPT

# Aplicar NAT/Masquerade na saída da VPN para mascarar o IP das máquinas da Tailnet
iptables -t nat -A POSTROUTING -o "$VPN_INTERFACE" -j MASQUERADE

# Defesa adicional: bloquear por completo o encaminhamento IPv6
if command -v ip6tables >/dev/null 2>&1; then
    ip6tables -P FORWARD DROP 2>/dev/null || true
fi

echo "Regras de rede configuradas com sucesso."

# 5. Ligar à Tailnet e Anunciar Exit Node
HOSTNAME="${TS_HOSTNAME:-protonvpn-bridge}"
echo "A registar dispositivo no Tailscale com o hostname '$HOSTNAME'..."

# Configurar argumentos adicionais
EXTRA_ARGS_ARRAY=()
if [ -n "$TS_EXTRA_ARGS" ]; then
    read -r -a EXTRA_ARGS_ARRAY <<< "$TS_EXTRA_ARGS"
fi

TS_UP_LOG="/tmp/tailscale-up.log"
rm -f "$TS_UP_LOG"

# Correr 'tailscale up' em segundo plano para podermos capturar o link de
# autenticação (quando não há TS_AUTHKEY) e publicá-lo no ficheiro de estado
# lido pela Web UI, sem bloquear a escrita de estado enquanto se aguarda login.
tailscale up \
    --authkey="${TS_AUTHKEY}" \
    --hostname="${HOSTNAME}" \
    --advertise-exit-node \
    --accept-routes=false \
    --accept-dns=false \
    "${EXTRA_ARGS_ARRAY[@]}" > "$TS_UP_LOG" 2>&1 &
TS_UP_PID=$!

if [ -z "$TS_AUTHKEY" ]; then
    echo "Aviso: TS_AUTHKEY não foi definida. A aguardar link de autenticação manual..."
    auth_wait=0
    while [ "$auth_wait" -lt 60 ]; do
        auth_wait=$((auth_wait + 1))
        TS_LOGIN_URL=$(grep -oE 'https://login\.tailscale\.com/a/[A-Za-z0-9]+' "$TS_UP_LOG" 2>/dev/null | head -n1)
        if [ -n "$TS_LOGIN_URL" ]; then
            echo "Link de autenticação: $TS_LOGIN_URL"
            echo "Abra este link num browser para aprovar o dispositivo (também disponível na Web UI)."
            write_status "false" "$TS_LOGIN_URL"
            break
        fi
        if ! kill -0 "$TS_UP_PID" 2>/dev/null; then
            break
        fi
        sleep 1
    done
fi

# Aguardar que o 'tailscale up' termine (sucesso = autenticado e configurado)
if ! wait "$TS_UP_PID"; then
    echo "Erro: 'tailscale up' falhou. Consulte os logs acima."
    write_status "false"
    exit 1
fi
unset TS_AUTHKEY

echo "=========================================================="
echo "  A Tailscale VPN Bridge (Exit Node) está ATIVA! "
echo "=========================================================="
echo "IMPORTANTE: Lembre-se de ir ao painel do Tailscale (Tailscale Admin Console)"
echo "e aprovar este dispositivo como um Exit Node!"
echo "=========================================================="

VPN_CHECK_INTERVAL="${VPN_CHECK_INTERVAL:-30}"
VPN_FAILURE_THRESHOLD="${VPN_FAILURE_THRESHOLD:-3}"
VPN_HEALTHCHECK_URL="${VPN_HEALTHCHECK_URL:-https://api.ipify.org}"
# Lista de URLs (separados por espaços) testada antes de declarar a VPN em falha.
# Um único endpoint pode falhar por sobrecarga sem que a VPN esteja em baixo.
VPN_HEALTHCHECK_URLS="${VPN_HEALTHCHECK_URLS:-${VPN_HEALTHCHECK_URL} https://checkip.amazonaws.com https://ifconfig.me/ip}"
# Orçamento repartido pelas URLs para que o ciclo de monitorização nunca
# fique bloqueado mais tempo do que o VPN_CHECK_INTERVAL em sondas paradas.
probe_budget=${HEALTHCHECK_BUDGET_SECONDS:-18}
probe_url_count=0
for _probe_url in $VPN_HEALTHCHECK_URLS; do
    probe_url_count=$((probe_url_count + 1))
done
[ "$probe_url_count" -gt 0 ] || probe_url_count=1
probe_max_time=$((probe_budget / probe_url_count))
[ "$probe_max_time" -ge 2 ] || probe_max_time=2
write_status "true"
vpn_failures=0

status_writer() {
    while true; do
        write_traffic
        sleep "$STATUS_UPDATE_INTERVAL"
    done
}

status_writer &
STATUS_WRITER_PID=$!

check_vpn_connectivity() {
    tailscale status >/dev/null 2>&1 || return 1
    ip addr show dev "$VPN_INTERFACE" 2>/dev/null | grep -q "inet " || return 1
    local healthcheck_url
    for healthcheck_url in $VPN_HEALTHCHECK_URLS; do
        if curl --interface "$VPN_INTERFACE" --fail --silent --show-error \
            --max-time "$probe_max_time" "$healthcheck_url" >/dev/null; then
            return 0
        fi
    done
    return 1
}

while true; do
    if ! kill -0 "$STATUS_WRITER_PID" 2>/dev/null; then
        echo "Erro: o escritor de telemetria parou inesperadamente. A reiniciar o container..." >&2
        write_status "false"
        exit 1
    fi

    # Verificar se o daemon do Tailscale continua a correr
    if ! kill -0 "$TAILSCALED_PID" 2>/dev/null; then
        echo "Erro: O daemon do Tailscale (tailscaled) parou de responder. A reiniciar container..."
        write_status "false"
        exit 1
    fi

    # Se estiver no modo OpenVPN, monitorizar o processo openvpn
    if [ "$VPN_MODE" = "openvpn" ]; then
        if ! kill -0 "$OPENVPN_PID" 2>/dev/null; then
            echo "Erro: O processo OpenVPN caiu. A reiniciar container..."
            write_status "false"
            exit 1
        fi
    fi

    if check_vpn_connectivity; then
        vpn_failures=0
        write_status "true"
    else
        vpn_failures=$((vpn_failures + 1))
        echo "Aviso: teste de conectividade VPN falhou ($vpn_failures/$VPN_FAILURE_THRESHOLD)."
        write_status "false"
        if [ "$vpn_failures" -ge "$VPN_FAILURE_THRESHOLD" ]; then
            echo "Erro: a VPN não recuperou. A reiniciar o container..."
            exit 1
        fi
    fi
    sleep "$VPN_CHECK_INTERVAL"
done
