import base64
import io
import ipaddress
import json
import os

import pytest

import webui.app as webapp


def auth_header(username="admin", password="test-password"):
    value = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {value}"}


@pytest.fixture
def client(tmp_path, monkeypatch):
    env_path = tmp_path / ".env"
    monkeypatch.setattr(webapp, "ENV_PATH", str(env_path))
    monkeypatch.setattr(webapp, "WEBUI_USERNAME", "admin")
    monkeypatch.setattr(webapp, "WEBUI_PASSWORD", "test-password")
    monkeypatch.setattr(webapp, "ALLOWED_NETWORKS", ())
    return webapp.app.test_client()


def test_authentication_required(client):
    response = client.get("/api/status")
    assert response.status_code == 401

    response = client.get("/api/status", headers=auth_header())
    assert response.status_code == 200
    assert response.get_json()["connected"] is False


def test_assets_are_not_served_from_a_stale_browser_cache(client, monkeypatch):
    monkeypatch.setattr(webapp, "APP_VERSION", "v9.9.9")

    page = client.get("/", headers=auth_header(), follow_redirects=True)
    script = client.get("/static/app.js")

    assert "app.js?v=v9.9.9" in page.get_data(as_text=True)
    assert "style.css?v=v9.9.9" in page.get_data(as_text=True)
    assert script.headers["Cache-Control"] == "no-cache"
    assert client.get("/api/updates", headers=auth_header()).headers["Cache-Control"] == "no-cache"


def test_hidden_attribute_beats_class_display_rules(client):
    # .update-banner sets display: flex, which would keep a hidden banner visible.
    css = client.get("/static/style.css").get_data(as_text=True)

    assert "[hidden] { display: none !important; }" in css


def test_invalid_credentials_are_rejected(client):
    response = client.get("/api/status", headers=auth_header(password="wrong"))
    assert response.status_code == 401


def test_status_ignores_stale_traffic_when_health_is_disconnected(client, tmp_path, monkeypatch):
    status_path = tmp_path / "status.json"
    traffic_path = tmp_path / "traffic.json"
    status_path.write_text(json.dumps({"connected": False, "last_updated": "health-time"}), encoding="utf-8")
    traffic_path.write_text(
        json.dumps({"vpn_tx_bytes": 1234, "traffic_updated": "traffic-time"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(webapp, "STATUS_FILE", str(status_path))
    monkeypatch.setattr(webapp, "TRAFFIC_FILE", str(traffic_path))

    response = client.get("/api/status", headers=auth_header())

    assert response.status_code == 200
    data = response.get_json()
    assert data["connected"] is False
    assert data["vpn_tx_bytes"] == "0"
    assert data["traffic_updated"] is None


def test_status_keeps_health_state_when_live_traffic_updates_separately(client, tmp_path, monkeypatch):
    status_path = tmp_path / "status.json"
    traffic_path = tmp_path / "traffic.json"
    status_path.write_text(json.dumps({"connected": True, "last_updated": "health-time"}), encoding="utf-8")
    traffic_path.write_text(
        json.dumps({"vpn_tx_bytes": 1234, "exit_node_clients": 3, "traffic_updated": "traffic-time"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(webapp, "STATUS_FILE", str(status_path))
    monkeypatch.setattr(webapp, "TRAFFIC_FILE", str(traffic_path))

    response = client.get("/api/status", headers=auth_header())

    assert response.status_code == 200
    data = response.get_json()
    assert data["connected"] is True
    assert data["vpn_tx_bytes"] == "1234"
    assert data["exit_node_clients"] == 3
    assert data["traffic_updated"] == "traffic-time"


def test_status_handles_non_object_traffic_json(client, tmp_path, monkeypatch):
    status_path = tmp_path / "status.json"
    traffic_path = tmp_path / "traffic.json"
    status_path.write_text(json.dumps({"connected": True}), encoding="utf-8")
    traffic_path.write_text("null", encoding="utf-8")
    monkeypatch.setattr(webapp, "STATUS_FILE", str(status_path))
    monkeypatch.setattr(webapp, "TRAFFIC_FILE", str(traffic_path))

    response = client.get("/api/status", headers=auth_header())

    assert response.status_code == 200
    assert response.get_json()["error"] == "could not read traffic status"


def test_tailnet_access_mode_rejects_non_tailnet_clients(client, monkeypatch):
    monkeypatch.setattr(webapp, "ALLOWED_NETWORKS", (ipaddress.ip_network("100.64.0.0/10"),))

    response = client.get("/api/status", headers=auth_header(), environ_base={"REMOTE_ADDR": "192.168.1.20"})
    assert response.status_code == 403

    response = client.get("/api/status", headers=auth_header(), environ_base={"REMOTE_ADDR": "100.64.0.20"})
    assert response.status_code == 200


def test_save_env_preserves_comments_and_unrelated_values(client, tmp_path):
    env_path = tmp_path / ".env"
    env_path.write_text("# keep this comment\nKEEP_ME=yes\nTS_HOSTNAME=old-name\n", encoding="utf-8")

    with client.session_transaction() as session:
        session["csrf"] = "known-token"

    response = client.post(
        "/save",
        headers=auth_header(),
        data={
            "csrf_token": "known-token",
            "vpn_type": "wireguard",
            "ts_hostname": "new-name",
            "ts_extra_args": "",
            "vpn_user": "",
            "webui_username": "admin",
            "webui_protocol": "http",
            "webui_access_mode": "all",
            "webui_bind_address": "0.0.0.0",
        },
    )

    assert response.status_code == 302
    saved = env_path.read_text(encoding="utf-8")
    assert "# keep this comment\n" in saved
    assert "KEEP_ME=yes\n" in saved
    assert "TS_HOSTNAME=new-name\n" in saved
    if os.name != "nt":
        assert oct(env_path.stat().st_mode & 0o777) == "0o600"


def test_save_rejects_invalid_csrf(client):
    response = client.post(
        "/save",
        headers=auth_header(),
        data={"csrf_token": "wrong", "ts_hostname": "bridge"},
    )
    assert response.status_code == 400


def test_update_status_reads_shared_state(client, tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({
            "current_version": "v0.1.0",
            "latest_version": "v0.2.0",
            "update_available": True,
            "status": "update_available",
            "release_url": "https://github.com/Alexandre1116/tailscale-proton-bridge/releases/tag/v0.2.0",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(webapp, "UPDATE_STATE_PATH", str(state_path))
    monkeypatch.setattr(webapp, "APP_VERSION", "v0.1.0")

    response = client.get("/api/updates", headers=auth_header())

    assert response.status_code == 200
    assert response.get_json()["update_available"] is True
    assert response.get_json()["latest_version"] == "v0.2.0"


def test_update_status_ignores_stale_installed_version(client, tmp_path, monkeypatch):
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({
            "current_version": "v0.1.3",
            "latest_version": "v0.1.4",
            "update_available": True,
            "status": "update_available",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(webapp, "UPDATE_STATE_PATH", str(state_path))
    monkeypatch.setattr(webapp, "APP_VERSION", "v0.1.4")

    data = client.get("/api/updates", headers=auth_header()).get_json()

    assert data["current_version"] == "v0.1.4"
    assert data["update_available"] is False
    assert data["status"] == "up_to_date"


@pytest.mark.parametrize("latest", ["v0.1.4", "0.1.4", "v0.1.3"])
def test_update_status_compares_versions_not_strings(client, tmp_path, monkeypatch, latest):
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({"latest_version": latest, "update_available": True, "status": "update_available"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(webapp, "UPDATE_STATE_PATH", str(state_path))
    monkeypatch.setattr(webapp, "APP_VERSION", "v0.1.5")

    data = client.get("/api/updates", headers=auth_header()).get_json()

    assert data["update_available"] is False
    assert data["status"] == "up_to_date"


def test_update_check_requires_csrf_and_queues_request(client, tmp_path, monkeypatch):
    request_path = tmp_path / "request.json"
    monkeypatch.setattr(webapp, "UPDATE_REQUEST_PATH", str(request_path))
    with client.session_transaction() as session:
        session["csrf"] = "known-token"

    rejected = client.post("/api/updates/check", headers=auth_header())
    assert rejected.status_code == 400

    response = client.post(
        "/api/updates/check",
        headers=auth_header(),
        data={"csrf_token": "known-token"},
    )

    assert response.status_code == 202
    assert json.loads(request_path.read_text(encoding="utf-8"))["action"] == "check"


def test_update_install_rejects_invalid_tag(client, tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "UPDATE_REQUEST_PATH", str(tmp_path / "request.json"))
    with client.session_transaction() as session:
        session["csrf"] = "known-token"

    response = client.post(
        "/api/updates/install",
        headers=auth_header(),
        data={"csrf_token": "known-token", "tag": "main; rm -rf /"},
    )

    assert response.status_code == 400


def test_save_profile_writes_metadata_configs_and_private_secrets(client, tmp_path, monkeypatch):
    profiles_dir = tmp_path / "profiles"
    monkeypatch.setattr(webapp, "PROFILES_DIR", str(profiles_dir))
    with client.session_transaction() as session:
        session["csrf"] = "known-token"

    response = client.post(
        "/profile/save",
        headers=auth_header(),
        data={
            "csrf_token": "known-token",
            "profile_id": "pt-lisbon",
            "profile_name": "Portugal",
            "profile_vpn_type": "wireguard",
            "profile_hostname": "vpn-bridge-portugal",
            "profile_ts_extra_args": "",
            "profile_ts_authkey": "tskey-auth-example",
            "profile_vpn_user": "",
            "profile_vpn_password": "",
            "profile_wg_conf": (io.BytesIO(b"[Interface]\nPrivateKey = secret\n"), "portugal.conf"),
        },
        content_type="multipart/form-data",
    )

    assert response.status_code == 302
    profile_dir = profiles_dir / "pt-lisbon"
    assert (profile_dir / "profile.env").read_text(encoding="utf-8") == (
        "ID=pt-lisbon\nNAME=Portugal\nVPN_TYPE=wireguard\n"
        "TS_HOSTNAME=vpn-bridge-portugal\nTS_EXTRA_ARGS=\n"
    )
    assert (profile_dir / "wireguard.conf").read_bytes() == b"[Interface]\nPrivateKey = secret\n"
    assert (profile_dir / "ts_authkey").read_text(encoding="utf-8") == "tskey-auth-example\n"


def test_list_profiles_hides_secret_contents(client, tmp_path, monkeypatch):
    profiles_dir = tmp_path / "profiles" / "pt"
    profiles_dir.mkdir(parents=True)
    (profiles_dir / "profile.env").write_text(
        "ID=pt\nNAME=Portugal\nVPN_TYPE=wireguard\nTS_HOSTNAME=protonvpn-pt\n",
        encoding="utf-8",
    )
    (profiles_dir / "ts_authkey").write_text("secret-key", encoding="utf-8")
    monkeypatch.setattr(webapp, "PROFILES_DIR", str(profiles_dir.parent))
    monkeypatch.setattr(webapp, "STATUS_FILE", str(tmp_path / "missing-status.json"))

    profiles = webapp.list_profiles()

    assert profiles[0]["name"] == "Portugal"
    assert profiles[0]["ts_authkey_set"] is True
    assert "secret-key" not in json.dumps(profiles)


def test_index_renders_multi_profile_status(client, tmp_path, monkeypatch):
    profiles_dir = tmp_path / "profiles" / "pt"
    profiles_dir.mkdir(parents=True)
    (profiles_dir / "profile.env").write_text(
        "ID=pt\nNAME=Portugal\nVPN_TYPE=wireguard\nTS_HOSTNAME=protonvpn-pt\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(webapp, "PROFILES_DIR", str(profiles_dir.parent))
    monkeypatch.setattr(webapp, "STATUS_FILE", str(tmp_path / "missing-status.json"))

    response = client.get("/?skip_wizard=1", headers=auth_header())

    assert response.status_code == 200
    assert b"Portugal" in response.data
    assert b"Exit nodes" in response.data
    assert b"Devices using this exit node" in response.data


# ---------------------------------------------------------------- login page

@pytest.fixture
def browser(tmp_path, monkeypatch):
    """A client that sends no Authorization header, like a real browser."""
    monkeypatch.setattr(webapp, "ENV_PATH", str(tmp_path / ".env"))
    monkeypatch.setattr(webapp, "WEBUI_USERNAME", "admin")
    monkeypatch.setattr(webapp, "WEBUI_PASSWORD", "test-password")
    monkeypatch.setattr(webapp, "ALLOWED_NETWORKS", ())
    monkeypatch.setattr(webapp, "UPDATE_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(webapp, "STATUS_FILE", str(tmp_path / "missing-status.json"))
    monkeypatch.setattr(webapp, "PROFILES_DIR", str(tmp_path / "profiles"))
    monkeypatch.setattr(webapp, "WG_DIR", str(tmp_path / "wg"))
    monkeypatch.setattr(webapp, "OVPN_DIR", str(tmp_path / "ovpn"))
    webapp._login_failures.clear()
    return webapp.app.test_client()


def login(browser, password="test-password", username="admin", next_url=""):
    page = browser.get("/login")
    token = page.get_data(as_text=True).split('name="csrf_token" value="')[1].split('"')[0]
    return browser.post(
        "/login",
        data={"csrf_token": token, "username": username, "password": password, "next": next_url},
    )


def test_browser_is_redirected_to_the_login_page_without_a_basic_auth_prompt(browser):
    response = browser.get("/")

    assert response.status_code == 302
    assert "/login" in response.headers["Location"]
    assert "WWW-Authenticate" not in response.headers


def test_login_page_renders_a_form(browser):
    response = browser.get("/login")
    text = response.get_data(as_text=True)

    assert response.status_code == 200
    assert 'name="username"' in text and 'name="password"' in text
    assert "WWW-Authenticate" not in response.headers


def test_login_opens_a_session_and_logout_closes_it(browser):
    response = login(browser, next_url="/?skip_wizard=1")
    assert response.status_code == 302
    assert response.headers["Location"].endswith("/?skip_wizard=1")

    page = browser.get("/?skip_wizard=1")
    assert page.status_code == 200
    assert "Sign out" in page.get_data(as_text=True)

    token = page.get_data(as_text=True).split('name="csrf_token" value="')[1].split('"')[0]
    assert browser.post("/logout", data={"csrf_token": token}).status_code == 302
    assert browser.get("/").status_code == 302


def test_wrong_password_is_rejected_and_shows_an_error(browser):
    response = login(browser, password="nope")

    assert response.status_code == 401
    assert "Incorrect username or password" in response.get_data(as_text=True)
    assert browser.get("/").status_code == 302


def test_login_is_rate_limited_after_repeated_failures(browser):
    for _ in range(webapp.LOGIN_MAX_FAILURES):
        assert login(browser, password="nope").status_code == 401

    blocked = login(browser, password="test-password")
    assert blocked.status_code == 429
    assert browser.get("/").status_code == 302


def test_login_rejects_an_invalid_csrf_token(browser):
    browser.get("/login")
    response = browser.post("/login", data={"csrf_token": "bad", "username": "admin", "password": "test-password"})

    assert response.status_code == 400
    assert browser.get("/").status_code == 302


@pytest.mark.parametrize("target", ["https://evil.example/", "//evil.example/", "/\\evil.example"])
def test_login_does_not_redirect_to_other_sites(browser, target):
    response = login(browser, next_url=target)

    assert response.status_code == 302
    assert "evil.example" not in response.headers["Location"]


def test_api_returns_json_401_instead_of_a_redirect_for_scripts(browser):
    response = browser.get("/api/status")

    assert response.status_code == 401
    assert response.get_json()["error"]
    assert "WWW-Authenticate" not in response.headers


def test_basic_auth_still_works_for_scripts(browser):
    assert browser.get("/api/status", headers=auth_header()).status_code == 200


def test_non_ascii_password_does_not_crash_the_login(browser, monkeypatch):
    monkeypatch.setattr(webapp, "WEBUI_PASSWORD", "pässwörd-é")

    assert login(browser, password="pässwörd-é").status_code == 302
    assert login(webapp.app.test_client(), password="outra-é").status_code == 401


def test_session_key_survives_a_restart(tmp_path, monkeypatch):
    path = tmp_path / "state" / "session-key.json"
    monkeypatch.setattr(webapp, "SESSION_KEY_PATH", str(path))
    monkeypatch.delenv("WEBUI_SECRET_KEY", raising=False)

    first = webapp.load_session_key()
    second = webapp.load_session_key()

    assert first == second and len(first) >= 32
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    assert not [p for p in path.parent.iterdir() if p.name.startswith(".session-key.")]


def test_session_key_falls_back_when_the_directory_is_not_writable(monkeypatch):
    monkeypatch.setattr(webapp, "SESSION_KEY_PATH", "/proc/nope/session-key.json")
    monkeypatch.delenv("WEBUI_SECRET_KEY", raising=False)

    assert len(webapp.load_session_key()) >= 32


# --------------------------------------------------- update button visibility

def test_install_button_is_hidden_when_no_update_exists(browser, tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "APP_VERSION", "v0.3.0")
    (tmp_path / "state.json").write_text(
        json.dumps({"latest_version": "v0.3.0", "status": "up_to_date"}), encoding="utf-8"
    )
    login(browser)

    text = browser.get("/?skip_wizard=1").get_data(as_text=True)
    install = text.split('id="install-update"')[1].split(">")[0]

    assert "hidden" in install


def test_install_button_is_shown_when_an_update_exists(browser, tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "APP_VERSION", "v0.3.0")
    (tmp_path / "state.json").write_text(
        json.dumps({"latest_version": "v0.4.0", "status": "update_available"}), encoding="utf-8"
    )
    login(browser)

    text = browser.get("/?skip_wizard=1").get_data(as_text=True)
    install = text.split('id="install-update"')[1].split(">")[0]

    assert "hidden" not in install


def test_script_only_shows_install_for_a_real_update():
    script = (webapp.app.root_path + "/static/app.js")
    text = open(script, encoding="utf-8").read()

    assert "install.hidden = !available && !busy;" in text


# ------------------------------------------- upgrading existing installations

def test_legacy_protonvpn_files_are_still_recognised(browser, tmp_path):
    (tmp_path / "wg").mkdir()
    (tmp_path / "wg" / "protonvpn.conf").write_text("[Interface]\n", encoding="utf-8")
    (tmp_path / "ovpn").mkdir()
    (tmp_path / "ovpn" / "protonvpn.ovpn").write_text("client\nremote x 1194\n", encoding="utf-8")

    state = webapp.files_present_state()

    assert state["wireguard"] and state["wireguard_name"] == "protonvpn.conf"
    assert state["openvpn_conf"] and state["openvpn_name"] == "protonvpn.ovpn"


def test_any_conf_or_ovpn_name_is_recognised(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "WG_DIR", str(tmp_path / "wg"))
    monkeypatch.setattr(webapp, "OVPN_DIR", str(tmp_path / "ovpn"))
    (tmp_path / "wg").mkdir()
    (tmp_path / "wg" / "mullvad-se.conf").write_text("[Interface]\n", encoding="utf-8")
    (tmp_path / "ovpn").mkdir()
    (tmp_path / "ovpn" / "nord-pt.ovpn").write_text("client\n", encoding="utf-8")

    state = webapp.files_present_state()

    assert state["wireguard_name"] == "mullvad-se.conf"
    assert state["openvpn_name"] == "nord-pt.ovpn"


def test_new_name_wins_over_the_legacy_one(tmp_path, monkeypatch):
    monkeypatch.setattr(webapp, "WG_DIR", str(tmp_path))
    (tmp_path / "protonvpn.conf").write_text("[Interface]\n", encoding="utf-8")
    (tmp_path / "vpn.conf").write_text("[Interface]\n", encoding="utf-8")

    assert webapp.files_present_state()["wireguard_name"] == "vpn.conf"


def test_legacy_env_credentials_are_shown_and_kept_in_step(browser, tmp_path):
    env = tmp_path / ".env"
    env.write_text("PROTONVPN_USER=old-user\nPROTONVPN_PASSWORD=old-pass\nTS_HOSTNAME=keep-me\n", encoding="utf-8")
    login(browser)

    page = browser.get("/?skip_wizard=1").get_data(as_text=True)
    assert 'value="old-user"' in page

    token = page.split('name="csrf_token" value="')[1].split('"')[0]
    browser.post(
        "/save",
        data={"csrf_token": token, "vpn_type": "openvpn", "vpn_user": "new-user", "vpn_password": "new-pass",
              "ts_hostname": "", "webui_protocol": "http", "webui_access_mode": "all", "webui_bind_address": "0.0.0.0"},
    )

    saved = env.read_text(encoding="utf-8")
    assert "VPN_USER=new-user" in saved and "PROTONVPN_USER=new-user" in saved
    assert "VPN_PASSWORD=new-pass" in saved and "PROTONVPN_PASSWORD=new-pass" in saved


def test_saving_with_a_blank_device_name_keeps_the_existing_one(browser, tmp_path):
    env = tmp_path / ".env"
    env.write_text("TS_HOSTNAME=ct1017-alv-s-ts-proton-bridge\n", encoding="utf-8")
    login(browser)
    page = browser.get("/?skip_wizard=1").get_data(as_text=True)
    token = page.split('name="csrf_token" value="')[1].split('"')[0]

    browser.post("/save", data={"csrf_token": token, "vpn_type": "auto", "ts_hostname": "",
                                "webui_protocol": "http", "webui_access_mode": "all", "webui_bind_address": "0.0.0.0"})

    assert "TS_HOSTNAME=ct1017-alv-s-ts-proton-bridge" in env.read_text(encoding="utf-8")


def test_saving_the_configuration_does_not_change_the_auto_update_schedule(browser, tmp_path):
    env = tmp_path / ".env"
    env.write_text("AUTO_UPDATE_ENABLED=1\nAUTO_UPDATE_HOUR=04:15\n", encoding="utf-8")
    login(browser)
    page = browser.get("/?skip_wizard=1").get_data(as_text=True)
    token = page.split('name="csrf_token" value="')[1].split('"')[0]

    browser.post("/save", data={"csrf_token": token, "vpn_type": "auto", "ts_hostname": "x",
                                "webui_protocol": "http", "webui_access_mode": "all", "webui_bind_address": "0.0.0.0"})

    saved = env.read_text(encoding="utf-8")
    assert "AUTO_UPDATE_ENABLED=1" in saved and "AUTO_UPDATE_HOUR=04:15" in saved


def test_update_settings_form_saves_the_schedule(browser, tmp_path):
    env = tmp_path / ".env"
    login(browser)
    page = browser.get("/?skip_wizard=1").get_data(as_text=True)
    token = page.split('name="csrf_token" value="')[1].split('"')[0]

    response = browser.post("/settings/updates", data={"csrf_token": token, "auto_update_enabled": "1", "auto_update_hour": "05:30"})

    assert response.status_code == 302
    saved = env.read_text(encoding="utf-8")
    assert "AUTO_UPDATE_ENABLED=1" in saved and "AUTO_UPDATE_HOUR=05:30" in saved


def test_legacy_profile_credentials_still_count_as_set(tmp_path, monkeypatch):
    profile = tmp_path / "profiles" / "pt"
    profile.mkdir(parents=True)
    (profile / "profile.env").write_text("ID=pt\nNAME=Portugal\nVPN_TYPE=openvpn\nTS_HOSTNAME=protonvpn-pt\n", encoding="utf-8")
    (profile / "protonvpn_user").write_text("u\n", encoding="utf-8")
    (profile / "protonvpn_password").write_text("p\n", encoding="utf-8")
    monkeypatch.setattr(webapp, "PROFILES_DIR", str(tmp_path / "profiles"))
    monkeypatch.setattr(webapp, "STATUS_FILE", str(tmp_path / "missing.json"))

    item = webapp.list_profiles()[0]

    assert item["vpn_user_set"] and item["vpn_password_set"]


def test_upload_that_is_not_a_vpn_config_is_rejected(browser, tmp_path):
    login(browser)
    page = browser.get("/?skip_wizard=1").get_data(as_text=True)
    token = page.split('name="csrf_token" value="')[1].split('"')[0]

    response = browser.post(
        "/save",
        data={"csrf_token": token, "vpn_type": "wireguard", "ts_hostname": "x", "webui_protocol": "http",
              "webui_access_mode": "all", "webui_bind_address": "0.0.0.0",
              "wg_conf": (io.BytesIO(b"hello world"), "x.conf")},
        content_type="multipart/form-data",
    )

    assert response.status_code == 302
    assert not (tmp_path / "wg" / "vpn.conf").exists()


def test_webui_files_do_not_name_a_specific_provider():
    root = webapp.app.root_path
    for name in ("templates/base.html", "templates/index.html", "templates/wizard.html", "templates/login.html", "static/style.css"):
        text = open(f"{root}/{name}", encoding="utf-8").read().lower()
        assert "proton" not in text, name


def test_stylesheet_has_no_green():
    css = open(webapp.app.root_path + "/static/style.css", encoding="utf-8").read().lower()
    import re as regex
    for match in regex.finditer(r"#([0-9a-f]{6})\b", css):
        red, green, blue = (int(match.group(1)[i:i + 2], 16) for i in (0, 2, 4))
        assert not (green > red + 20 and green > blue + 20), f"green-ish colour #{match.group(1)}"
