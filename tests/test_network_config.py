from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_forwarding_is_configured_before_tailscaled_starts():
    entrypoint = (PROJECT_ROOT / "entrypoint.sh").read_text(encoding="utf-8")

    assert entrypoint.index("configure_forwarding") < entrypoint.index("tailscaled --")
    assert "net.ipv4.ip_forward=1" in entrypoint
    assert "net.ipv6.conf.all.forwarding=1" in entrypoint
    assert "net.ipv6.conf.all.forwarding=0" not in entrypoint


def test_tailscale_underlay_bypasses_vpn_only_for_its_udp_port():
    entrypoint = (PROJECT_ROOT / "entrypoint.sh").read_text(encoding="utf-8")

    # The original route must be captured before the VPN replaces it.
    assert entrypoint.index("UNDERLAY_ROUTE=$(ip route show default") < entrypoint.index("wg-quick up")
    assert '--port="$TS_PORT"' in entrypoint
    assert 'ipproto udp sport "$TS_PORT" lookup "$UNDERLAY_TABLE"' in entrypoint
    assert entrypoint.index("configure_tailscale_underlay\n") < entrypoint.index("tailscale up")
    # Under set -e a failing rule must not abort before 'tailscale up'.
    assert '! ip rule add priority "$UNDERLAY_RULE_PRIORITY"' in entrypoint


def test_compose_does_not_force_an_apparmor_profile_by_default():
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert "${BRIDGE_SECURITY_OPT:-no-new-privileges:true}" in compose
    assert "apparmor=${" not in compose


def test_read_only_updater_has_a_writable_docker_config():
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    updater = compose[compose.index("\n  updater:"):compose.index("\nvolumes:")]

    assert "read_only: true" in updater
    assert "tmpfs:\n      - /tmp" in updater
    assert "DOCKER_CONFIG=/tmp/.docker" in updater


def test_compose_exposes_both_forwarding_sysctls():
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert "net.ipv4.ip_forward=1" in compose
    assert "net.ipv6.conf.all.forwarding=1" in compose
    assert "net.ipv6.conf.default.forwarding=1" in compose


def test_compose_enables_multi_profile_mode_by_default():
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert "MULTI_PROFILE_ENABLED=${MULTI_PROFILE_ENABLED:-1}" in compose


def test_the_supervisor_runs_by_default_and_can_be_turned_off():
    entrypoint = (PROJECT_ROOT / "entrypoint.sh").read_text(encoding="utf-8")

    assert 'if [ "${MULTI_PROFILE_ENABLED:-1}" != "0" ]; then\n    exec /multi-entrypoint.sh' in entrypoint
    assert '"exit_node_clients": ${exit_node_clients}' in entrypoint


def test_exit_nodes_are_watched_and_started_one_at_a_time():
    supervisor = (PROJECT_ROOT / "multi-entrypoint.sh").read_text(encoding="utf-8")

    # A sign-in that is waiting on a person must not block the other nodes.
    assert 'TN_UP_PIDS[$k]="$up_pid"' in supervisor
    assert "process_pending_tailnets" in supervisor
    assert 'kill -TERM "$up_pid"' not in supervisor
    # The folder is re-read all the time, so nodes can come and go.
    assert "scan_profiles" in supervisor and "reconcile_profiles" in supervisor
    # A failing node restarts alone; the container must not exit for it.
    assert "restarting the container" not in supervisor.replace("telemetry writer stopped unexpectedly; restarting the container", "")


def test_multi_profile_kill_switch_precedes_exit_node_advertisement():
    supervisor = (PROJECT_ROOT / "multi-entrypoint.sh").read_text(encoding="utf-8")
    # Functions are only definitions. What runs first is decided by the main
    # loop, which must come after both FORWARD chains are set to DROP.
    main_loop = supervisor.index("\n    scan_profiles\n")

    assert supervisor.index("\niptables -P FORWARD DROP") < main_loop
    assert supervisor.index("ip6tables -P FORWARD DROP") < main_loop
    assert 'tailscale --socket="${TN_SOCKS[$k]}" up --authkey=' in supervisor[:main_loop]


def test_tailscaled_is_not_given_a_flag_it_rejects():
    # tailscaled has no --netfilter-mode (only `tailscale up` does). Passing it
    # made every exit node fail to start.
    supervisor = (PROJECT_ROOT / "multi-entrypoint.sh").read_text(encoding="utf-8")
    daemon = supervisor[supervisor.index("tailscaled --state="):supervisor.index("TN_PIDS[$k]=$!")]

    assert "netfilter-mode" not in daemon
    assert "netfilter-mode=off" in supervisor[supervisor.index('"${TN_SOCKS[$k]}" up --authkey='):]


def test_the_node_from_env_keeps_its_name_files_and_identity():
    supervisor = (PROJECT_ROOT / "multi-entrypoint.sh").read_text(encoding="utf-8")

    assert 'PROFILE_HOSTNAMES[$i]="${TS_HOSTNAME:-protonvpn-bridge}"' in supervisor
    assert 'TN_STATEF[$k]="$STATE_ROOT/tailscaled.state"' in supervisor
    assert "find_vpn_file \"$LEGACY_WG_DIR\" conf vpn.conf protonvpn.conf" in supervisor
    assert "sync_profile main" in supervisor


def test_tailscale_underlay_is_kept_for_every_node():
    supervisor = (PROJECT_ROOT / "multi-entrypoint.sh").read_text(encoding="utf-8")

    assert 'sport "$((TS_PORT + k))"' in supervisor
    assert 'tailscaled --state="$state_file"' in supervisor and '--port="${TN_PORTS[$k]}"' in supervisor
    assert 'TN_PORTS[$k]="$((TS_PORT + k))"' in supervisor


def test_usage_history_lives_in_the_status_volume():
    supervisor = (PROJECT_ROOT / "multi-entrypoint.sh").read_text(encoding="utf-8")

    assert 'USAGE_FILE="$STATUS_DIR/usage.tsv"' in supervisor
    # cleanup() removes status.json and traffic.json, never the history.
    cleanup = supervisor[supervisor.index("cleanup() {"):supervisor.index("trap cleanup")]
    assert "usage.tsv" not in cleanup and "USAGE_FILE" not in cleanup


def test_bridge_can_read_nodes_written_by_the_web_ui():
    compose = (PROJECT_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    bridge = compose[compose.index("\n  vpn-tailscale-bridge:"):compose.index("\n  webui:")]

    assert "- DAC_READ_SEARCH" in bridge
    assert "./vpn/profiles:/etc/bridge-profiles:ro" in bridge


def test_container_dns_has_fallback_resolvers_and_short_timeouts():
    entrypoint = (PROJECT_ROOT / "entrypoint.sh").read_text(encoding="utf-8")

    assert 'DNS_FALLBACK_SERVERS="${DNS_FALLBACK_SERVERS-1.1.1.1 9.9.9.9}"' in entrypoint
    assert '"options timeout:2 attempts:2"' in entrypoint
    assert "for dns in $1 $DNS_FALLBACK_SERVERS" in entrypoint
    # IPv6 resolvers (tunnel or fallback) would hang when IPv6 is disabled.
    assert 'if [ "$IPV6_DISABLED" != "1" ] || [ "${dns#*:}" = "$dns" ]' in entrypoint
    # musl and c-ares ignore anything past the third nameserver.
    assert 'if [ "$resolver_count" -ge 3 ]; then' in entrypoint
    assert 'write_resolv_conf "$DNS_SERVERS"' in entrypoint


def test_openvpn_mode_also_gets_dns_fallback_resolvers():
    entrypoint = (PROJECT_ROOT / "entrypoint.sh").read_text(encoding="utf-8")

    # A frozen pushed resolver or Docker's embedded DNS would crash-loop the
    # OpenVPN bridge exactly like the WireGuard one; append fallbacks.
    assert "current_servers=$(awk '/^[[:space:]]*nameserver/ {print $2}' /etc/resolv.conf" in entrypoint
    assert 'write_resolv_conf "$current_servers"' in entrypoint
    # Keep the resolvers already configured, fallbacks go last.
    assert entrypoint.index('current_servers=$(awk') < entrypoint.index('write_resolv_conf "$current_servers"')


def test_monitor_probes_split_the_budget_across_urls():
    entrypoint = (PROJECT_ROOT / "entrypoint.sh").read_text(encoding="utf-8")
    supervisor = (PROJECT_ROOT / "multi-entrypoint.sh").read_text(encoding="utf-8")

    for script in (entrypoint, supervisor):
        assert 'probe_budget=${HEALTHCHECK_BUDGET_SECONDS:-18}' in script
        assert 'probe_max_time=$((probe_budget / probe_url_count))' in script
        assert '--max-time "$probe_max_time"' in script


def test_vpn_health_probes_try_several_urls_in_both_entrypoints():
    entrypoint = (PROJECT_ROOT / "entrypoint.sh").read_text(encoding="utf-8")
    supervisor = (PROJECT_ROOT / "multi-entrypoint.sh").read_text(encoding="utf-8")
    healthcheck = (PROJECT_ROOT / "healthcheck.sh").read_text(encoding="utf-8")

    for script in (entrypoint, supervisor, healthcheck):
        assert "VPN_HEALTHCHECK_URLS" in script
        assert "checkip.amazonaws.com" in script
    for script in (entrypoint, supervisor):
        assert "for healthcheck_url in $VPN_HEALTHCHECK_URLS" in script or "for url in $VPN_HEALTHCHECK_URLS" in script


def test_multi_profile_local_probes_are_pinned_to_their_tunnel():
    supervisor = (PROJECT_ROOT / "multi-entrypoint.sh").read_text(encoding="utf-8")

    # IP%iface binds the source address and pins the device, so a probe can
    # only succeed over the profile's own tunnel.
    assert 'curl --interface "ifhost!${iface}!${ip}"' in supervisor
    # "ip%iface" is not curl syntax (the % is for IPv6 scopes): it fails to bind
    assert '${ip}%${iface}' not in supervisor
    # Verified on the shipped image (Alpine 3.23, curl 8.22.0/musl):
    # --interface <IPv4>%<iface> binds address+device and returns rc=0,
    # while a device-only --interface %<iface> fails with curl (45).
    assert 'vpn_probe "${PROFILE_PROBE_IPS[$i]}" "${VPN_INTERFACES[$i]}"' in supervisor
    # Proton repeats the same tunnel address for every profile, so the probe
    # route is keyed by output interface, not by source address.
    assert 'ip rule add oif "$vpn_if" table "$table" pref "$((3000 + i))"' in supervisor
    assert 'ip rule add from' not in supervisor
    # The probe route install is verified, and the rule is removed on cleanup.
    assert "could not install the probe route" in supervisor
    assert 'ip rule del pref "$((3000 + i))"' in supervisor
    assert '{ [ -n "${PROFILE_PROBE_IPS[$i]:-}" ] && ! vpn_probe' in supervisor
