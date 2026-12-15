import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
HELPER = ROOT / "lib" / "vpn-files.sh"


def find(directory, ext, *names):
    result = subprocess.run(
        ["/bin/sh", "-c", f'. "{HELPER}"; find_vpn_file "$@"', "sh", str(directory), ext, *names],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def test_new_name_is_preferred(tmp_path):
    (tmp_path / "protonvpn.conf").write_text("x")
    (tmp_path / "vpn.conf").write_text("x")
    assert find(tmp_path, "conf", "vpn.conf", "protonvpn.conf") == str(tmp_path / "vpn.conf")


def test_legacy_name_is_found_for_existing_installs(tmp_path):
    (tmp_path / "protonvpn.conf").write_text("x")
    assert find(tmp_path, "conf", "vpn.conf", "protonvpn.conf") == str(tmp_path / "protonvpn.conf")


def test_any_file_with_the_extension_is_used(tmp_path):
    (tmp_path / "mullvad-se.conf").write_text("x")
    (tmp_path / "notes.txt").write_text("x")
    assert find(tmp_path, "conf", "vpn.conf", "protonvpn.conf") == str(tmp_path / "mullvad-se.conf")


def test_hidden_files_and_other_extensions_are_ignored(tmp_path):
    (tmp_path / ".gitkeep").write_text("")
    (tmp_path / ".hidden.conf").write_text("x")
    (tmp_path / "readme.txt").write_text("x")
    assert find(tmp_path, "conf", "vpn.conf") == ""


def test_missing_directory_returns_empty_without_failing(tmp_path):
    assert find(tmp_path / "nope", "ovpn", "vpn.ovpn") == ""


def test_entrypoints_use_the_shared_helper_and_new_variables():
    entry = (ROOT / "entrypoint.sh").read_text(encoding="utf-8")
    assert "find_vpn_file /etc/wireguard conf vpn.conf protonvpn.conf" in entry
    assert "find_vpn_file /etc/openvpn ovpn vpn.ovpn protonvpn.ovpn" in entry
    assert "VPN_USER:-${PROTONVPN_USER:-}" in entry
    assert "VPN_PASSWORD:-${PROTONVPN_PASSWORD:-}" in entry
    multi = (ROOT / "multi-entrypoint.sh").read_text(encoding="utf-8")
    assert 'read_secret "$directory/protonvpn_user"' in multi
    assert 'read_secret "$directory/vpn_user"' in multi


def test_compose_keeps_the_names_an_upgrade_depends_on():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    # Same Docker volumes: the Tailscale identity and status live there.
    assert "name: tailscale-bridge-data" in compose
    assert "name: tailscale-bridge-status" in compose
    # Existing .env files without TS_HOSTNAME must not rename the device.
    assert "TS_HOSTNAME=${TS_HOSTNAME:-protonvpn-bridge}" in compose
    # Legacy credential variables are still passed through.
    for name in ("PROTONVPN_USER", "PROTONVPN_PASSWORD", "PROTONVPN_USER_FILE", "PROTONVPN_PASSWORD_FILE"):
        assert f"- {name}=" in compose
    # Compose service names are what the updater rebuilds.
    for service in ("vpn-tailscale-bridge:", "webui:", "updater:"):
        assert f"\n  {service}" in compose


def test_updater_helper_name_is_unchanged_so_old_and_new_updaters_agree():
    text = (ROOT / "updater" / "update_service.py").read_text(encoding="utf-8")
    assert '"protonvpn-tailscale-update-helper"' in text
