"""Exit nodes in the Web UI: adding, switching, sign-in options, traffic history."""
import io
import json
import re
from datetime import date

import pytest

import webui.app as webapp
from tests.test_webui import auth_header

WG = b"[Interface]\nPrivateKey = secret\nAddress = 10.2.0.2/32\n[Peer]\nPublicKey = abc\nAllowedIPs = 0.0.0.0/0\nEndpoint = 1.2.3.4:51820\n"
OVPN = b"client\ndev tun\nremote vpn.example.net 1194\n"
KEY = "tskey-auth-kAbCdEfGhIjK1234567890"


@pytest.fixture
def ui(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "ENV_PATH", str(tmp_path / ".env"))
    monkeypatch.setattr(webapp, "WEBUI_USERNAME", "admin")
    monkeypatch.setattr(webapp, "WEBUI_PASSWORD", "test-password")
    monkeypatch.setattr(webapp, "ALLOWED_NETWORKS", ())
    monkeypatch.setattr(webapp, "UPDATE_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(webapp, "PROFILES_DIR", str(tmp_path / "profiles"))
    monkeypatch.setattr(webapp, "WG_DIR", str(tmp_path / "wg"))
    monkeypatch.setattr(webapp, "OVPN_DIR", str(tmp_path / "ovpn"))
    monkeypatch.setattr(webapp, "STATUS_FILE", str(tmp_path / "status.json"))
    monkeypatch.setattr(webapp, "TRAFFIC_FILE", str(tmp_path / "traffic.json"))
    monkeypatch.setattr(webapp, "USAGE_FILE", str(tmp_path / "usage.tsv"))
    monkeypatch.setattr(webapp, "RECENT_FILE", str(tmp_path / "recent.tsv"))
    webapp._login_failures.clear()
    client = webapp.app.test_client()
    client.post("/login", data={"username": "admin", "password": "test-password", "csrf_token": _csrf(client, "/login")})
    return client


def _csrf(client, path):
    page = client.get(path).get_data(as_text=True)
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', page).group(1)


def csrf(client):
    page = client.get("/?skip_wizard=1").get_data(as_text=True)
    return re.search(r'data-csrf-token="([0-9a-f]+)"', page).group(1)


def create(ui, name="Portugal", data=WG, filename="portugal.conf", **extra):
    form = {"name": name, "vpn_file": (io.BytesIO(data), filename), **extra}
    return ui.post("/api/nodes", data=form, content_type="multipart/form-data", headers={"X-CSRF-Token": csrf(ui)})


def put_status(tmp_path, profiles):
    (tmp_path / "status.json").write_text(json.dumps({"mode": "multi", "connected": True, "profiles": profiles}), encoding="utf-8")


# ----------------------------------------------------------------- adding a node

def test_adding_a_node_saves_files_privately_and_picks_a_safe_id(ui, tmp_path):
    response = create(ui)

    assert response.status_code == 201
    node = response.get_json()
    assert node == {"id": "portugal", "name": "Portugal", "vpn_type": "wireguard", "hostname": "vpn-portugal"}
    directory = tmp_path / "profiles" / "portugal"
    assert (directory / "wireguard.conf").read_bytes() == WG
    assert oct((directory / "wireguard.conf").stat().st_mode & 0o777) == "0o600"
    assert oct(directory.stat().st_mode & 0o777) == "0o700"
    env = (directory / "profile.env").read_text(encoding="utf-8")
    assert "VPN_TYPE=wireguard" in env and "TS_HOSTNAME=vpn-portugal" in env


def test_the_type_comes_from_the_file_content_not_its_name(ui):
    response = create(ui, name="Home", data=OVPN, filename="whatever.conf")

    assert response.get_json()["vpn_type"] == "openvpn"


def test_two_nodes_with_the_same_name_do_not_overwrite_each_other(ui, tmp_path):
    first = create(ui).get_json()["id"]
    second = create(ui).get_json()["id"]

    assert first == "portugal" and second == "portugal-2"
    assert (tmp_path / "profiles" / "portugal-2" / "wireguard.conf").exists()


def test_a_node_can_never_be_called_main(ui):
    # "main" is the node configured through .env.
    assert create(ui, name="Main").get_json()["id"] == "node"


def test_profile_env_is_written_last_so_the_bridge_never_sees_half_a_node(ui, tmp_path, monkeypatch):
    order = []
    original = webapp.save_private_file
    monkeypatch.setattr(webapp, "save_private_file", lambda path, content: (order.append(path.rsplit("/", 1)[-1]), original(path, content)))

    create(ui, ts_authkey=KEY)

    assert order[-1] == "profile.env"
    assert "ts_authkey" in order


@pytest.mark.parametrize("data,filename,message", [
    (b"just some text", "x.conf", "not a WireGuard"),
    (b"\x00\x01binary", "x.conf", "not a text"),
])
def test_files_that_are_not_vpn_configs_are_refused(ui, tmp_path, data, filename, message):
    response = create(ui, data=data, filename=filename)

    assert response.status_code == 400
    assert message in response.get_json()["error"]
    assert not (tmp_path / "profiles").exists() or not list((tmp_path / "profiles").iterdir())


def test_adding_needs_a_valid_name_and_the_csrf_token(ui):
    assert create(ui, name="").status_code == 400
    assert create(ui, name="../etc").status_code == 400
    response = ui.post("/api/nodes", data={"name": "x", "vpn_file": (io.BytesIO(WG), "a.conf")}, content_type="multipart/form-data")
    assert response.status_code == 400


def test_a_bad_auth_key_is_refused_before_anything_is_saved(ui, tmp_path):
    response = create(ui, ts_authkey="not-a-key")

    assert response.status_code == 400
    assert "tskey-" in response.get_json()["error"]
    assert not (tmp_path / "profiles").exists() or not list((tmp_path / "profiles").iterdir())


def test_openvpn_username_and_password_come_as_a_pair(ui):
    response = create(ui, data=OVPN, filename="a.ovpn", vpn_user="me")

    assert response.status_code == 400


def test_secrets_never_come_back_in_the_page_or_the_api(ui):
    create(ui, ts_authkey=KEY, data=OVPN, filename="a.ovpn", vpn_user="user-1", vpn_password="pw-9")

    page = ui.get("/?skip_wizard=1").get_data(as_text=True)
    status = ui.get("/api/status").get_data(as_text=True)
    for text in (page, status):
        assert KEY not in text and "pw-9" not in text and "user-1" not in text


def test_the_api_needs_a_login(tmp_path):
    client = webapp.app.test_client()

    assert client.post("/api/nodes").status_code in (401, 303)
    assert client.post("/api/nodes/x/enabled", json={"enabled": False}).status_code in (401, 303)
    assert client.get("/api/traffic").status_code == 401
    assert client.get("/api/nodes/x/qr.svg").status_code == 401


# ------------------------------------------------------------ switch on and off

def switch(ui, node_id, enabled):
    return ui.post(f"/api/nodes/{node_id}/enabled", json={"enabled": enabled}, headers={"X-CSRF-Token": csrf(ui)})


def test_switching_a_node_off_and_on_keeps_its_files(ui, tmp_path):
    create(ui)
    directory = tmp_path / "profiles" / "portugal"

    assert switch(ui, "portugal", False).get_json() == {"id": "portugal", "enabled": False}
    assert "ENABLED=0" in (directory / "profile.env").read_text(encoding="utf-8")
    assert (directory / "wireguard.conf").read_bytes() == WG
    assert switch(ui, "portugal", True).status_code == 200
    text = (directory / "profile.env").read_text(encoding="utf-8")
    assert "ENABLED=1" in text and text.count("ENABLED=") == 1
    assert "TS_HOSTNAME=vpn-portugal" in text


def test_saving_a_node_does_not_switch_it_back_on(ui, tmp_path):
    create(ui)
    switch(ui, "portugal", False)

    ui.post("/profile/save", data={
        "csrf_token": csrf(ui), "profile_id": "portugal", "profile_name": "Portugal 2",
        "profile_vpn_type": "wireguard", "profile_hostname": "vpn-portugal", "profile_ts_extra_args": "",
    })

    assert "ENABLED=0" in (tmp_path / "profiles" / "portugal" / "profile.env").read_text(encoding="utf-8")


def test_switching_needs_a_real_boolean_and_a_known_node(ui):
    create(ui)

    assert ui.post("/api/nodes/portugal/enabled", json={"enabled": "no"}, headers={"X-CSRF-Token": csrf(ui)}).status_code == 400
    assert switch(ui, "nope", False).status_code == 404
    assert switch(ui, "..", False).status_code == 404
    assert ui.post("/api/nodes/portugal/enabled", json={"enabled": False}).status_code == 400


def test_the_node_from_env_can_be_switched_off_without_losing_its_setup(ui, tmp_path):
    (tmp_path / "wg").mkdir()
    (tmp_path / "wg" / "protonvpn.conf").write_bytes(WG)
    (tmp_path / ".env").write_text("TS_HOSTNAME=my-bridge\nVPN_TYPE=auto\n", encoding="utf-8")

    page = ui.get("/?skip_wizard=1").get_data(as_text=True)
    assert 'data-node-id="main"' in page and "my-bridge" in page

    assert switch(ui, "main", False).status_code == 200
    env = (tmp_path / "profiles" / "main" / "profile.env").read_text(encoding="utf-8")
    assert "LEGACY=1" in env and "ENABLED=0" in env
    assert (tmp_path / "wg" / "protonvpn.conf").read_bytes() == WG
    assert (tmp_path / ".env").read_text(encoding="utf-8").startswith("TS_HOSTNAME=my-bridge")
    # It is still listed once, not twice, and cannot be deleted from the list.
    assert ui.get("/?skip_wizard=1").get_data(as_text=True).count('data-node-id="main"') == 1
    response = ui.post("/profile/delete", data={"csrf_token": csrf(ui), "profile_id": "main"})
    assert (tmp_path / "profiles" / "main" / "profile.env").exists()
    assert response.status_code == 302


def test_no_main_node_is_invented_when_nothing_is_configured(ui):
    page = ui.get("/?skip_wizard=1").get_data(as_text=True)

    assert 'data-node-id="main"' not in page
    assert "No exit nodes yet" in page
    assert switch(ui, "main", False).status_code == 404


# ----------------------------------------------------------------- sign-in options

def test_auth_key_option_saves_the_key_privately(ui, tmp_path):
    create(ui)

    response = ui.post("/api/nodes/portugal/authkey", json={"authkey": KEY}, headers={"X-CSRF-Token": csrf(ui)})

    assert response.status_code == 200
    key_file = tmp_path / "profiles" / "portugal" / "ts_authkey"
    assert key_file.read_text(encoding="utf-8").strip() == KEY
    assert oct(key_file.stat().st_mode & 0o777) == "0o600"


def test_auth_key_option_rejects_junk_and_unknown_nodes(ui):
    create(ui)
    headers = {"X-CSRF-Token": csrf(ui)}

    assert ui.post("/api/nodes/portugal/authkey", json={"authkey": "hello"}, headers=headers).status_code == 400
    assert ui.post("/api/nodes/ghost/authkey", json={"authkey": KEY}, headers=headers).status_code == 404


def test_qr_code_is_only_made_for_a_tailscale_sign_in_link(ui, tmp_path):
    create(ui)
    put_status(tmp_path, [{"id": "portugal", "auth_url": "https://login.tailscale.com/a/abc123def456"}])

    response = ui.get("/api/nodes/portugal/qr.svg")

    assert response.status_code == 200
    assert response.mimetype == "image/svg+xml"
    assert response.get_data(as_text=True).lstrip().startswith("<svg")
    assert response.headers["Cache-Control"] == "no-store"

    # Anything that is not a Tailscale sign-in link must never be encoded.
    for bad in ("https://evil.example/a/abc", "javascript:alert(1)", "https://login.tailscale.com/a/x?next=//evil", ""):
        put_status(tmp_path, [{"id": "portugal", "auth_url": bad}])
        assert ui.get("/api/nodes/portugal/qr.svg").status_code == 404
    assert ui.get("/api/nodes/unknown/qr.svg").status_code == 404


# ------------------------------------------------------------ usage and live traffic

def test_usage_adds_up_the_last_30_60_and_90_days(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "USAGE_FILE", str(tmp_path / "usage.tsv"))
    today = date(2026, 12, 15)
    rows = [
        ("2026-12-15", 1_000_000_000, 100_000_000),      # today: in all windows
        ("2026-11-16", 2_000_000_000, 0),                 # day 30 back: last day of the 30-day window
        ("2026-11-15", 3_000_000_000, 0),                 # day 31 back: 60 and 90 only
        ("2026-10-17", 4_000_000_000, 0),                 # day 60 back: last day of the 60-day window
        ("2026-10-16", 5_000_000_000, 0),                 # day 61 back: 90 only
        ("2026-09-17", 6_000_000_000, 0),                 # day 89 back: last day of the 90-day window
        ("2026-09-16", 7_000_000_000, 0),                 # day 90 back: outside everything
        ("2027-01-01", 9_000_000_000, 0),                 # future: ignored
    ]
    (tmp_path / "usage.tsv").write_text("".join(f"{d} {rx} {tx}\n" for d, rx, tx in rows) + "garbage line\nbad-date 1 2\n", encoding="utf-8")

    windows = webapp.read_usage(today)["windows"]

    assert windows["30"] == {"rx": 3_000_000_000, "tx": 100_000_000, "total": 3_100_000_000}
    assert windows["60"]["rx"] == 3_000_000_000 + 3_000_000_000 + 4_000_000_000
    assert windows["90"]["rx"] == 3_000_000_000 + 3_000_000_000 + 4_000_000_000 + 5_000_000_000 + 6_000_000_000
    assert webapp.read_usage(today)["since"] == "2026-09-16"


def test_usage_is_zero_without_a_history_file(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "USAGE_FILE", str(tmp_path / "missing.tsv"))

    result = webapp.read_usage(date(2026, 12, 15))

    assert result["since"] is None
    assert result["windows"]["90"] == {"rx": 0, "tx": 0, "total": 0}


def test_live_rates_are_bytes_per_second_from_the_samples(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "RECENT_FILE", str(tmp_path / "recent.tsv"))
    # Samples hold bytes moved since the previous one: 4000 bytes in 2 s = 2000 B/s.
    (tmp_path / "recent.tsv").write_text("1000 0 0\n3000 4000 1000\n5000 0 0\nnonsense\n6000 500 -5\n", encoding="utf-8")

    samples = webapp.read_recent()

    assert samples == [[3000, 2000, 500], [5000, 0, 0], [6000, 500, 0]]


def test_traffic_endpoint_returns_chart_and_usage_together(ui, tmp_path):
    (tmp_path / "recent.tsv").write_text("1000 0 0\n2000 1000 500\n", encoding="utf-8")
    (tmp_path / "usage.tsv").write_text(f"{date.today().isoformat()} 10 20\n", encoding="utf-8")

    data = ui.get("/api/traffic").get_json()

    assert data["recent"] == [[2000, 1000, 500]]
    assert data["usage"]["windows"]["30"]["total"] == 30
    assert data["interval"] == webapp.STATUS_UPDATE_INTERVAL


# ------------------------------------------------------------------- the page

def test_overview_shows_the_chart_and_the_three_usage_windows(ui):
    page = ui.get("/?skip_wizard=1").get_data(as_text=True)

    assert 'id="traffic-chart"' in page
    for days in (30, 60, 90):
        assert f"Last {days} days" in page and f'id="usage-{days}-total"' in page
    assert "Packet path" not in page


def test_exit_nodes_page_offers_the_three_sign_in_options_in_order(ui):
    page = ui.get("/?skip_wizard=1").get_data(as_text=True)

    link, qr, key = page.index('id="signin-link"'), page.index('id="signin-qr"'), page.index('id="signin-authkey"')
    assert link < qr < key
    assert "VPN file" in page and "Sign in to Tailscale" in page


def test_every_node_has_its_own_switch(ui):
    create(ui)
    create(ui, name="Germany")

    page = ui.get("/?skip_wizard=1").get_data(as_text=True)

    assert page.count('class="node-toggle"') == 2
    assert 'data-node-id="portugal"' in page and 'data-node-id="germany"' in page


def test_the_page_names_no_vpn_provider(ui):
    # The GitHub repository keeps its old name, so its link is the one allowed hit.
    page = ui.get("/?skip_wizard=1").get_data(as_text=True).lower().replace("tailscale-proton-bridge", "")

    assert "proton" not in page


def test_settings_save_when_env_is_a_single_file_in_a_read_only_folder(tmp_path, monkeypatch):
    # Docker bind-mounts ./.env as one file under a read-only /data.
    env = tmp_path / ".env"
    env.write_text("# keep\nA=1\nTS_HOSTNAME=old\n", encoding="utf-8")
    monkeypatch.setattr(webapp, "ENV_PATH", str(env))

    def refuse(*args, **kwargs):
        raise OSError(30, "Read-only file system")

    monkeypatch.setattr(webapp.tempfile, "mkstemp", refuse)
    webapp.save_env({"TS_HOSTNAME": "new", "AUTO_UPDATE_ENABLED": "true"})

    assert env.read_text(encoding="utf-8") == "# keep\nA=1\nTS_HOSTNAME=new\nAUTO_UPDATE_ENABLED=true\n"


def test_toast_area_and_update_progress_fields_are_there(ui):
    page = ui.get("/?skip_wizard=1").get_data(as_text=True)

    assert 'id="toasts"' in page and 'aria-live="polite"' in page
    state = ui.get("/api/updates").get_json()
    assert {"progress", "stage", "target_version"} <= set(state)


def test_update_progress_from_the_updater_reaches_the_page(ui, tmp_path):
    (tmp_path / "state.json").write_text(json.dumps({
        "status": "installing", "progress": 42, "stage": "Building images", "target_version": "v9.9.9",
        "latest_version": "v9.9.9", "request_id": "abc"}), encoding="utf-8")

    data = ui.get("/api/updates").get_json()

    assert (data["status"], data["progress"], data["stage"], data["request_id"]) == ("installing", 42, "Building images", "abc")


def test_node_details_are_split_into_boxes(ui):
    create(ui)
    page = ui.get("/?skip_wizard=1").get_data(as_text=True)

    for title in ("Identity", "VPN", "Tailscale", "Remove this exit node"):
        assert f"<h3>{title}</h3>" in page
    assert page.count('class="box') >= 4
    # Same field names as before, so saving keeps working.
    for name in ("profile_name", "profile_hostname", "profile_vpn_type", "profile_wg_conf", "profile_ts_authkey"):
        assert f'name="{name}"' in page


def test_the_web_ui_has_its_own_tailnet_device(tmp_path, monkeypatch):
    compose = open("docker-compose.yml", encoding="utf-8").read()
    assert "webui-tailscale:" in compose
    assert "TS_USERSPACE" not in compose  # userspace is chosen by the script, not by env
    block = compose.split("webui-tailscale:")[1].split("\n  webui:")[0]
    assert "cap_drop" in block and "- ALL" in block
    assert "network_mode" not in block  # its own address, not the bridge's
    assert "webui-tailscale-run:/run/webui-ts:ro" in compose  # the UI only reads it


def test_status_reports_the_tailnet_address_of_the_web_ui(ui, monkeypatch):
    monkeypatch.setattr(webapp, "read_webui_tailnet", lambda: {"available": True, "state": "connected", "ip": "100.64.1.2", "hostname": "ui", "auth_url": "", "url": "http://100.64.1.2"})
    data = ui.get("/api/status").get_json()
    assert data["webui_tailnet"]["ip"] == "100.64.1.2"


def test_tailnet_state_is_unavailable_without_the_socket(monkeypatch, tmp_path):
    monkeypatch.setattr(webapp, "WEBUI_TS_SOCKET", str(tmp_path / "none.sock"))
    assert webapp.read_webui_tailnet()["available"] is False


def test_settings_page_shows_the_tailnet_card(ui, tmp_path):
    (tmp_path / ".env").write_text("VPN_TYPE=wireguard\nSETUP_COMPLETE=1\n")
    html = ui.get("/").get_data(as_text=True)
    assert 'id="webui-tailnet-card"' in html and "wt-login-link" in html


def test_settings_offers_display_units_and_the_script_applies_them(ui, tmp_path):
    (tmp_path / ".env").write_text("VPN_TYPE=wireguard\nSETUP_COMPLETE=1\n")
    html = ui.get("/").get_data(as_text=True)
    assert 'id="unit-speed"' in html and 'value="bits"' in html and 'value="gb"' in html
    js = open("webui/static/app.js", encoding="utf-8").read()
    assert "localStorage" in js and "Mbps" in js and "units.data" in js


def test_chart_scale_follows_the_traffic_instead_of_a_fixed_ceiling():
    js = open("webui/static/app.js", encoding="utf-8").read()
    body = js.split("function niceMax(value)")[1].split("function draw()")[0]
    assert "10 * 1024" not in body and "10485760" not in body
    assert "units.speed" in body  # the axis follows the unit shown


def test_check_now_says_what_it_is_doing():
    js = open("webui/static/app.js", encoding="utf-8").read()
    body = js.split("function startCheck()")[1].split("check.addEventListener")[0]
    assert "Checking for updates" in js and "Checking\\u2026" in body  # shown while it runs
    assert "check.disabled = true" in body                              # no double clicks
    assert "You are up to date" in js and "Could not check for updates" in js  # and what it found
