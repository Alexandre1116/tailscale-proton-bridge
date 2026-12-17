"""Several tailnets through one exit node: API, per-tailnet traffic, backward compatibility."""
import json
import re
from datetime import date, timedelta

import pytest

import webui.app as webapp
from tests.test_exit_nodes import KEY, WG, create, csrf, put_status, ui  # noqa: F401
from tests.conftest import PROJECT_ROOT

JSON = {"content_type": "application/json"}


def post(ui, url, body=None, method="post"):
    return getattr(ui, method)(url, data=json.dumps(body or {}), headers={"X-CSRF-Token": csrf(ui)}, **JSON)


def node_dir(tmp_path, node="portugal"):
    return tmp_path / "profiles" / node


# ------------------------------------------------------------------- adding

def test_a_node_starts_with_one_tailnet_and_nothing_is_written_for_it(ui, tmp_path):
    create(ui)
    nodes = webapp.all_nodes()
    assert [t["id"] for t in nodes[0]["tailnets"]] == ["primary"]
    assert nodes[0]["tailnets"][0]["name"] == "Main"
    assert not (node_dir(tmp_path) / "tailnets").exists()
    assert not (node_dir(tmp_path) / "tailnet-primary.env").exists()


def test_another_tailnet_is_saved_privately_and_env_comes_last(ui, tmp_path, monkeypatch):
    create(ui)
    order = []
    original = webapp.save_private_file
    monkeypatch.setattr(webapp, "save_private_file", lambda path, content: (order.append(path.rsplit("/", 1)[-1]), original(path, content))[1])

    response = post(ui, "/api/nodes/portugal/tailnets", {"name": "Friends", "authkey": KEY})

    assert response.status_code == 201
    assert response.get_json()["id"] == "friends"
    folder = node_dir(tmp_path) / "tailnets" / "friends"
    assert (folder / "ts_authkey").read_text().strip() == KEY
    assert (folder / "tailnet.env").read_text() == "NAME=Friends\nTS_HOSTNAME=vpn-portugal\nENABLED=1\n"
    assert order == ["ts_authkey", "tailnet.env"]
    assert oct((folder / "ts_authkey").stat().st_mode & 0o777) == "0o600"


def test_two_tailnets_with_the_same_name_do_not_overwrite_each_other(ui, tmp_path):
    create(ui)
    first = post(ui, "/api/nodes/portugal/tailnets", {"name": "Friends"}).get_json()["id"]
    second = post(ui, "/api/nodes/portugal/tailnets", {"name": "Friends"}).get_json()["id"]
    assert first != second
    assert len(webapp.all_nodes()[0]["tailnets"]) == 3


def test_adding_a_tailnet_checks_the_node_the_name_the_key_and_the_token(ui):
    create(ui)
    assert post(ui, "/api/nodes/nowhere/tailnets", {"name": "Friends"}).status_code == 404
    assert post(ui, "/api/nodes/portugal/tailnets", {"name": ""}).status_code == 400
    assert post(ui, "/api/nodes/portugal/tailnets", {"name": "Friends", "authkey": "junk"}).status_code == 400
    refused = ui.post("/api/nodes/portugal/tailnets", data=json.dumps({"name": "Friends"}), headers={"X-CSRF-Token": "x"}, **JSON)
    assert refused.status_code == 400


def test_a_node_serves_a_limited_number_of_tailnets(ui):
    create(ui)
    for n in range(webapp.MAX_TAILNETS - 1):
        assert post(ui, "/api/nodes/portugal/tailnets", {"name": f"Net {n}"}).status_code == 201
    assert post(ui, "/api/nodes/portugal/tailnets", {"name": "One more"}).status_code == 400


def test_the_node_from_env_can_get_more_tailnets_too(ui, tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "files_present_state", lambda: {"wireguard": True, "openvpn_conf": False, "openvpn": False, "openvpn_creds": False})
    response = post(ui, "/api/nodes/main/tailnets", {"name": "Friends"})
    assert response.status_code == 201
    assert (tmp_path / "profiles" / "main" / "tailnets" / "friends" / "tailnet.env").is_file()


# ------------------------------------------------------------------ switches

def test_each_tailnet_has_its_own_switch(ui, tmp_path):
    create(ui)
    post(ui, "/api/nodes/portugal/tailnets", {"name": "Friends"})
    env = node_dir(tmp_path) / "tailnets" / "friends" / "tailnet.env"

    assert post(ui, "/api/nodes/portugal/tailnets/friends/enabled", {"enabled": False}).status_code == 200
    assert "ENABLED=0" in env.read_text() and env.read_text().count("ENABLED") == 1
    assert "NAME=Friends" in env.read_text()
    assert [t["enabled"] for t in webapp.all_nodes()[0]["tailnets"]] == [True, False]

    post(ui, "/api/nodes/portugal/tailnets/friends/enabled", {"enabled": True})
    assert "ENABLED=1" in env.read_text()


def test_the_first_tailnet_is_switched_without_touching_the_node(ui, tmp_path):
    create(ui)
    profile_env = (node_dir(tmp_path) / "profile.env").read_text()

    assert post(ui, "/api/nodes/portugal/tailnets/primary/enabled", {"enabled": False}).status_code == 200

    assert (node_dir(tmp_path) / "profile.env").read_text() == profile_env
    assert (node_dir(tmp_path) / "tailnet-primary.env").read_text() == "ENABLED=0\n"
    assert webapp.all_nodes()[0]["enabled"] is True
    assert webapp.all_nodes()[0]["tailnets"][0]["enabled"] is False


def test_switching_needs_a_real_boolean_and_a_known_tailnet(ui):
    create(ui)
    assert post(ui, "/api/nodes/portugal/tailnets/primary/enabled", {"enabled": "yes"}).status_code == 400
    assert post(ui, "/api/nodes/portugal/tailnets/ghost/enabled", {"enabled": True}).status_code == 404
    assert post(ui, "/api/nodes/portugal/tailnets/..%2f..%2fx/enabled", {"enabled": True}).status_code == 404


def test_rename_keeps_everything_else(ui, tmp_path):
    create(ui)
    post(ui, "/api/nodes/portugal/tailnets", {"name": "Friends"})
    assert post(ui, "/api/nodes/portugal/tailnets/friends/rename", {"name": "Family"}).status_code == 200
    assert "NAME=Family" in (node_dir(tmp_path) / "tailnets" / "friends" / "tailnet.env").read_text()
    assert post(ui, "/api/nodes/portugal/tailnets/primary/rename", {"name": "Mine"}).status_code == 200
    assert webapp.all_nodes()[0]["tailnets"][0]["name"] == "Mine"
    assert post(ui, "/api/nodes/portugal/tailnets/friends/rename", {"name": "<script>"}).status_code == 400


def test_removing_a_tailnet_deletes_it_and_its_history_but_never_the_first(ui, tmp_path):
    create(ui)
    post(ui, "/api/nodes/portugal/tailnets", {"name": "Friends", "authkey": KEY})
    stats = tmp_path / "tn"
    stats.mkdir()
    (stats / "portugal__friends.usage.tsv").write_text("2026-01-01 1 1\n")
    (stats / "portugal__friends.recent.tsv").write_text("1 1 1\n")
    webapp.TN_STATS_DIR = str(stats)

    assert post(ui, "/api/nodes/portugal/tailnets/primary", method="delete").status_code == 400
    assert post(ui, "/api/nodes/portugal/tailnets/friends", method="delete").status_code == 200

    assert not (node_dir(tmp_path) / "tailnets" / "friends").exists()
    assert not list(stats.iterdir())
    assert [t["id"] for t in webapp.all_nodes()[0]["tailnets"]] == ["primary"]


def test_a_tailnet_key_can_be_replaced_and_secrets_never_come_back(ui, tmp_path):
    create(ui)
    post(ui, "/api/nodes/portugal/tailnets", {"name": "Friends", "authkey": KEY})
    other = "tskey-auth-zzzzzzzzzzzz9999"
    assert post(ui, "/api/nodes/portugal/tailnets/friends/authkey", {"authkey": other}).status_code == 200
    assert (node_dir(tmp_path) / "tailnets" / "friends" / "ts_authkey").read_text().strip() == other
    assert post(ui, "/api/nodes/portugal/tailnets/friends/authkey", {"authkey": "nope"}).status_code == 400
    for page in ("/?skip_wizard=1", "/api/status", "/api/traffic"):
        assert other not in ui.get(page).get_data(as_text=True)
        assert KEY not in ui.get(page).get_data(as_text=True)


def test_the_node_from_env_signs_its_first_tailnet_in_through_settings(ui, monkeypatch):
    monkeypatch.setattr(webapp, "files_present_state", lambda: {"wireguard": True, "openvpn_conf": False, "openvpn": False, "openvpn_creds": False})
    assert post(ui, "/api/nodes/main/tailnets/primary/authkey", {"authkey": KEY}).status_code == 400


# ----------------------------------------------------------------- the status

def test_status_of_each_tailnet_reaches_the_page(ui, tmp_path):
    create(ui)
    post(ui, "/api/nodes/portugal/tailnets", {"name": "Friends"})
    put_status(tmp_path, [{
        "id": "portugal", "state": "connected", "connected": True, "enabled": True, "tailscale_ip": "100.1.1.1",
        "tailnets": [
            {"id": "primary", "state": "connected", "up": True, "on": True, "ip": "100.1.1.1"},
            {"id": "friends", "state": "pending", "up": False, "on": True, "ip": "", "auth_url": "https://login.tailscale.com/a/abc123"},
        ],
    }])
    tailnets = {t["id"]: t for t in webapp.all_nodes()[0]["tailnets"]}
    assert tailnets["primary"]["status"]["ip"] == "100.1.1.1"
    assert tailnets["friends"]["status"]["auth_url"].endswith("abc123")

    page = ui.get("/?skip_wizard=1").get_data(as_text=True)
    assert 'data-tailnet-id="friends"' in page and "100.1.1.1" in page


def test_a_bridge_from_before_tailnets_still_shows_its_node(ui, tmp_path):
    """An older bridge writes no tailnets; the node's own state is the first tailnet."""
    create(ui)
    put_status(tmp_path, [{"id": "portugal", "state": "connected", "connected": True, "enabled": True, "tailscale_ip": "100.2.2.2"}])
    primary = webapp.all_nodes()[0]["tailnets"][0]
    assert primary["status"]["ip"] == "100.2.2.2" and primary["status"]["up"] is True


def test_the_qr_code_is_only_made_for_the_tailnet_that_waits(ui, tmp_path):
    create(ui)
    post(ui, "/api/nodes/portugal/tailnets", {"name": "Friends"})
    put_status(tmp_path, [{
        "id": "portugal", "state": "pending", "connected": False, "enabled": True,
        "tailnets": [{"id": "friends", "state": "pending", "auth_url": "https://login.tailscale.com/a/abc123"}],
    }])
    if webapp.segno is None:
        pytest.skip("segno is not installed")
    assert ui.get("/api/nodes/portugal/tailnets/friends/qr.svg").status_code == 200
    assert ui.get("/api/nodes/portugal/tailnets/primary/qr.svg").status_code == 404


# ---------------------------------------------------------------- the traffic

def write_usage(path, rx, tx, day=None):
    day = day or date.today()
    path.write_text(f"{day.isoformat()} {rx} {tx}\n{(day - timedelta(days=45)).isoformat()} {rx} {tx}\n", encoding="utf-8")


def test_every_tailnet_has_its_own_chart_and_its_own_totals(ui, tmp_path, monkeypatch):
    create(ui)
    post(ui, "/api/nodes/portugal/tailnets", {"name": "Friends"})
    stats = tmp_path / "tn"
    stats.mkdir()
    monkeypatch.setattr(webapp, "TN_STATS_DIR", str(stats))
    write_usage(stats / "portugal__primary.usage.tsv", 10_000_000_000, 0)
    write_usage(stats / "portugal__friends.usage.tsv", 30_000_000_000, 1_000_000_000)
    (stats / "portugal__friends.recent.tsv").write_text("1000 0 0\n3000 2000 1000\n")

    data = ui.get("/api/traffic").get_json()
    by_name = {t["name"]: t for t in data["tailnets"]}

    assert by_name["Main"]["usage"]["windows"]["30"]["total"] == 10_000_000_000
    assert by_name["Friends"]["usage"]["windows"]["30"]["total"] == 31_000_000_000
    assert by_name["Friends"]["usage"]["windows"]["60"]["total"] == 62_000_000_000
    assert by_name["Friends"]["recent"] == [[3000, 1000, 500]]
    assert by_name["Main"]["recent"] == []


def test_the_same_tailnet_on_two_exit_nodes_is_counted_together(ui, tmp_path, monkeypatch):
    create(ui, "Portugal")
    create(ui, "Germany", filename="de.conf")
    post(ui, "/api/nodes/portugal/tailnets", {"name": "Friends"})
    post(ui, "/api/nodes/germany/tailnets", {"name": "Friends"})
    stats = tmp_path / "tn"
    stats.mkdir()
    monkeypatch.setattr(webapp, "TN_STATS_DIR", str(stats))
    write_usage(stats / "portugal__friends.usage.tsv", 1_000, 0)
    write_usage(stats / "germany__friends.usage.tsv", 2_000, 0)

    data = ui.get("/api/traffic").get_json()
    friends = [t for t in data["tailnets"] if t["name"] == "Friends"]

    assert len(friends) == 1 and friends[0]["nodes"] == ["Germany", "Portugal"]
    assert friends[0]["usage"]["windows"]["30"]["total"] == 3_000


def test_the_totals_above_do_not_change(ui, tmp_path):
    """The bridge-wide chart and totals are unchanged and still come from the same files."""
    (tmp_path / "usage.tsv").write_text(f"{date.today().isoformat()} 5 7\n")
    data = ui.get("/api/traffic").get_json()
    assert data["usage"]["windows"]["30"] == {"rx": 5, "tx": 7, "total": 12}
    assert data["tailnets"] == []


def test_a_switched_off_tailnet_is_marked_off(ui, tmp_path, monkeypatch):
    create(ui)
    post(ui, "/api/nodes/portugal/tailnets", {"name": "Friends"})
    post(ui, "/api/nodes/portugal/tailnets/friends/enabled", {"enabled": False})
    monkeypatch.setattr(webapp, "TN_STATS_DIR", str(tmp_path / "tn"))
    data = ui.get("/api/traffic").get_json()
    assert {t["name"]: t["on"] for t in data["tailnets"]} == {"Main": True, "Friends": False}


# --------------------------------------------------------------------- the page

def test_the_page_offers_to_add_a_tailnet_next_to_done_and_on_each_node(ui):
    create(ui)
    page = ui.get("/?skip_wizard=1").get_data(as_text=True)
    assert 'id="add-another"' in page
    # Same row of buttons, right after Done.
    done = page.index('id="add-finish"')
    assert page[done:page.index('</div>', done)].count('</button>') == 2
    assert page.index('id="add-another"') > done
    assert 'data-add-tailnet="portugal"' in page
    assert 'class="switch"' in page and "tn-toggle" in page


def test_tailnet_buttons_show_that_they_are_working():
    script = (PROJECT_ROOT / "webui" / "static" / "app.js").read_text(encoding="utf-8")
    assert 'tnContinue.textContent = "Adding' in script
    assert '"Removing' in script
    assert "30000" in script[script.index("function initTailnetSwitches"):]


def test_the_page_and_stylesheet_name_no_vpn_provider(ui):
    sheet = (PROJECT_ROOT / "webui" / "static" / "style.css").read_text(encoding="utf-8").lower()
    script = (PROJECT_ROOT / "webui" / "static" / "app.js").read_text(encoding="utf-8").lower()
    assert "proton" not in sheet and "proton" not in script
    assert "proton" not in ui.get("/?skip_wizard=1").get_data(as_text=True).lower()


# --------------------------------------------------------- supervisor, by reading

@pytest.fixture(scope="module")
def supervisor():
    return (PROJECT_ROOT / "multi-entrypoint.sh").read_text(encoding="utf-8")


def test_tailnets_share_the_tunnel_and_never_reach_each_other(supervisor):
    rules = supervisor[supervisor.index("firewall_rules() {"):supervisor.index("node_nat() {")]
    # Forwarding is only ever tailnet <-> its own VPN, never ts -> ts.
    assert '-i "$ts_if" -o "$vpn_if" -j ACCEPT' in rules
    assert '-i "$vpn_if" -o "$ts_if"' in rules
    assert not re.search(r'-i "\$ts_if" -o "\$ts_', rules)
    assert supervisor.index("\niptables -P FORWARD DROP") < supervisor.index("\n    scan_profiles\n")


def test_masquerade_is_set_once_per_tunnel_not_once_per_tailnet(supervisor):
    assert "MASQUERADE" not in supervisor[supervisor.index("firewall_rules() {"):supervisor.index("node_nat() {")]
    assert "node_nat -A" in supervisor and "node_nat -D" in supervisor


def test_every_tailnet_has_its_own_daemon_state_socket_port_and_interface(supervisor):
    assert 'TN_IFS[$k]="ts${k}"' in supervisor
    assert 'TN_PORTS[$k]="$((TS_PORT + k))"' in supervisor
    assert 'TN_STATEF[$k]="$STATE_ROOT/profiles/${PROFILE_IDS[$i]}/tailnets/$tid/tailscaled.state"' in supervisor
    assert 'TN_SOCKS[$k]="$SOCKET_DIR/${PROFILE_IDS[$i]}__${tid}.sock"' in supervisor


def test_the_first_tailnet_keeps_the_slot_interface_port_state_and_socket_it_always_had(supervisor):
    # Slot k of the first tailnet is the node's own slot: ts<i>, UDP port TS_PORT+i, table 100+i.
    assert 'if [ "$2" -eq 0 ]; then\n        TN_K="$1"' in supervisor
    assert 'TN_SOCKS[$k]="$SOCKET_DIR/${PROFILE_IDS[$i]}.sock"' in supervisor
    assert 'TN_STATEF[$k]="$STATE_ROOT/tailscaled.state"' in supervisor  # the node from .env
    assert 'TN_STATEF[$k]="$STATE_ROOT/profiles/${PROFILE_IDS[$i]}/tailscaled.state"' in supervisor


def test_the_tunnel_stays_up_only_while_a_tailnet_is_on(supervisor):
    assert "node_wanted() {" in supervisor and "node_has_enabled_tailnet() {" in supervisor
    # Switching one tailnet off stops that tailnet alone.
    block = supervisor[supervisor.index("reconcile_profiles() {"):supervisor.index("check_profiles_health() {")]
    assert "stop_tailnet \"$k\"" in block and "stop_profile \"$i\"" in block


def test_per_tailnet_traffic_is_written_next_to_the_totals(supervisor):
    assert 'TN_STATS_DIR="$STATUS_DIR/tn"' in supervisor
    assert '"$TN_STATS_DIR/$key.usage.tsv"' in supervisor and '"$TN_STATS_DIR/$key.recent.tsv"' in supervisor
    # The history is not removed on shutdown, like usage.tsv.
    cleanup = supervisor[supervisor.index("cleanup() {"):supervisor.index("trap cleanup")]
    assert "TN_STATS_DIR" not in cleanup


def test_the_container_health_check_ignores_a_node_with_every_tailnet_off():
    healthcheck = (PROJECT_ROOT / "healthcheck.sh").read_text(encoding="utf-8")
    assert "'\"enabled\":true'" in healthcheck


def test_settings_has_no_vpn_or_tailscale_form_on_a_fresh_install(ui, tmp_path):
    (tmp_path / ".env").write_text("SETUP_COMPLETE=1\n")
    html = ui.get("/?skip_wizard=1").get_data(as_text=True)
    assert 'name="webui_username"' in html and 'id="unit-speed"' in html
    for gone in ('name="vpn_type"', 'name="wg_conf"', 'name="ts_authkey"', "Run setup wizard again"):
        assert gone not in html


def test_settings_keeps_the_original_node_form_when_it_exists(ui, tmp_path):
    (tmp_path / ".env").write_text("SETUP_COMPLETE=1\nTS_HOSTNAME=old-node\nVPN_USER=old\n")
    html = ui.get("/?skip_wizard=1").get_data(as_text=True)
    assert 'name="vpn_type"' in html and 'name="ts_authkey"' in html


def test_saving_web_ui_settings_leaves_the_original_node_values_alone(ui, tmp_path):
    env = tmp_path / ".env"
    env.write_text("SETUP_COMPLETE=1\nVPN_TYPE=wireguard\nVPN_USER=keep\nTS_EXTRA_ARGS=--x\nTS_HOSTNAME=old-node\n")
    page = ui.get("/?skip_wizard=1").get_data(as_text=True)
    token = page.split('name="csrf_token" value="')[1].split('"')[0]
    ui.post("/save", data={"csrf_token": token, "webui_username": "me", "webui_protocol": "http",
                           "webui_access_mode": "all", "webui_bind_address": "0.0.0.0"})
    saved = env.read_text()
    assert "WEBUI_USERNAME=me" in saved
    assert "VPN_TYPE=wireguard" in saved and "VPN_USER=keep" in saved
    assert "TS_EXTRA_ARGS=--x" in saved and "TS_HOSTNAME=old-node" in saved


def test_cancel_never_removes_an_exit_node_the_wizard_did_not_create():
    js = open("webui/static/app.js", encoding="utf-8").read()
    # Cancel on "Add another tailnet" has a node id but no tailnet yet.
    assert "created: false" in js and "addState.created = true;" in js
    assert "else if (id && created)" in js
    assert "else if (id) {" not in js.split("data-add-cancel")[1].split("signin-authkey-send")[0]
