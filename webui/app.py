#!/usr/bin/env python3
"""Configuration Web UI for the Tailscale VPN Bridge.

Lets users edit the project's .env file and upload VPN configuration files
(WireGuard/OpenVPN, from any provider) without SSH access to the host. Update
requests are handed to the isolated updater service through a shared state
directory.
"""
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import ipaddress
import shutil
import tempfile
import time
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import Flask, Response, abort, flash, jsonify, redirect, render_template, request, session, url_for

try:
    import segno
except ImportError:  # the QR code is a convenience, never a requirement
    segno = None

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024  # 1 MB é mais do que suficiente para .conf/.ovpn

ENV_PATH = os.environ.get("ENV_PATH", "/data/.env")
VPN_DIR = os.environ.get("VPN_DIR", "/data/vpn")
WG_DIR = os.path.join(VPN_DIR, "wireguard")
OVPN_DIR = os.path.join(VPN_DIR, "openvpn")
PROFILES_DIR = os.path.join(VPN_DIR, "profiles")
STATUS_FILE = os.environ.get("STATUS_FILE", "/var/run/bridge-status/status.json")
TRAFFIC_FILE = os.environ.get("TRAFFIC_FILE", "/var/run/bridge-status/traffic.json")
USAGE_FILE = os.environ.get("USAGE_FILE", os.path.join(os.path.dirname(TRAFFIC_FILE) or ".", "usage.tsv"))
RECENT_FILE = os.environ.get("RECENT_FILE", os.path.join(os.path.dirname(TRAFFIC_FILE) or ".", "recent.tsv"))
MAX_EXIT_NODES = 24
# Tailnets per exit node, the one it always had included.
MAX_TAILNETS = 6
TN_STATS_DIR = os.environ.get("TN_STATS_DIR", os.path.join(os.path.dirname(TRAFFIC_FILE) or ".", "tn"))
AUTH_URL_RE = re.compile(r"^https://login\.tailscale\.com/a/[A-Za-z0-9]+$")
AUTHKEY_RE = re.compile(r"^tskey-[A-Za-z0-9_-]{10,200}$")
UPDATE_STATE_PATH = os.environ.get("UPDATE_STATE_PATH", "/data/update-state/state.json")
UPDATE_REQUEST_PATH = os.environ.get("UPDATE_REQUEST_PATH", "/data/update-state/request.json")
APP_VERSION = os.environ.get("APP_VERSION", "v1.1.0")
GITHUB_REPOSITORY = os.environ.get(
    "GITHUB_REPOSITORY", "Alexandre1116/tailscale-vpn-bridge"
)

WEBUI_USERNAME = os.environ.get("WEBUI_USERNAME", "admin")
WEBUI_PASSWORD = os.environ.get("WEBUI_PASSWORD", "")
WEBUI_PASSWORD_FILE = os.environ.get("WEBUI_PASSWORD_FILE", "")
WEBUI_PROTOCOL = os.environ.get("WEBUI_PROTOCOL", "http").lower()
WEBUI_ACCESS_MODE = os.environ.get("WEBUI_ACCESS_MODE", "all").lower()
WEBUI_BIND_ADDRESS = os.environ.get("WEBUI_BIND_ADDRESS", "0.0.0.0")
WEBUI_ALLOWED_CIDRS = os.environ.get("WEBUI_ALLOWED_CIDRS", "").strip()
try:
    STATUS_UPDATE_INTERVAL_VALUE = os.environ.get("STATUS_UPDATE_INTERVAL", "2")
    if not re.fullmatch(r"[1-9][0-9]*", STATUS_UPDATE_INTERVAL_VALUE):
        raise ValueError
    STATUS_UPDATE_INTERVAL = int(STATUS_UPDATE_INTERVAL_VALUE)
    if STATUS_UPDATE_INTERVAL > 2147483:
        raise ValueError
except ValueError as exc:
    raise RuntimeError("STATUS_UPDATE_INTERVAL must be a positive integer no greater than 2147483") from exc
if WEBUI_ACCESS_MODE == "tailnet" and not WEBUI_ALLOWED_CIDRS:
    WEBUI_ALLOWED_CIDRS = "100.64.0.0/10,fd7a:115c:a1e0::/48"

try:
    ALLOWED_NETWORKS = tuple(
        ipaddress.ip_network(value.strip())
        for value in WEBUI_ALLOWED_CIDRS.split(",")
        if value.strip()
    )
except ValueError as exc:
    raise RuntimeError("WEBUI_ALLOWED_CIDRS contains an invalid network") from exc

if WEBUI_PROTOCOL not in ("http", "https"):
    raise RuntimeError("WEBUI_PROTOCOL must be http or https")
if WEBUI_ACCESS_MODE not in ("all", "tailnet"):
    raise RuntimeError("WEBUI_ACCESS_MODE must be all or tailnet")
if WEBUI_ACCESS_MODE == "tailnet" and WEBUI_BIND_ADDRESS in ("0.0.0.0", "::"):
    raise RuntimeError("WEBUI_BIND_ADDRESS must be the host Tailscale IP in tailnet mode")

SESSION_KEY_PATH = os.environ.get(
    "SESSION_KEY_PATH", os.path.join(os.path.dirname(UPDATE_STATE_PATH) or ".", "session-key.json")
)
SESSION_LIFETIME = timedelta(hours=12)


def read_session_key():
    with open(SESSION_KEY_PATH, "r", encoding="utf-8") as f:
        value = str(json.load(f).get("key", "")).strip()
    if len(value) < 32:
        raise ValueError("invalid session key")
    return value


def load_session_key():
    """Return a signing key that survives restarts and is shared by workers.

    A random per-process key would log everybody out on every restart and make
    sessions fail across gunicorn workers. The key is random (never derived from
    the password) and lives next to the updater state, a git-ignored bind mount.
    It is written to a temporary file and hard-linked into place, so a worker can
    never read a half-written key and only one worker's key ever wins. If the
    directory is not writable, fall back to a per-process key.
    """
    configured = os.environ.get("WEBUI_SECRET_KEY", "").strip()
    if configured:
        return configured
    directory = os.path.dirname(SESSION_KEY_PATH) or "."
    try:
        os.makedirs(directory, exist_ok=True)
        try:
            return read_session_key()
        except (OSError, ValueError):
            pass
        fd, temp_path = tempfile.mkstemp(prefix=".session-key.", dir=directory, text=True)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"key": secrets.token_hex(32)}, f)
                f.write("\n")
            os.chmod(temp_path, 0o600)
            try:
                os.link(temp_path, SESSION_KEY_PATH)
            except FileExistsError:
                pass
        finally:
            os.unlink(temp_path)
        return read_session_key()
    except (OSError, ValueError):
        return secrets.token_hex(32)


app.secret_key = load_session_key()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=WEBUI_PROTOCOL == "https",
    SESSION_COOKIE_NAME="tvb_session",
    PERMANENT_SESSION_LIFETIME=SESSION_LIFETIME,
)


@app.after_request
def add_security_headers(response):
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'",
    )
    if WEBUI_PROTOCOL == "https":
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
    # Browsers otherwise cache app.js heuristically and keep running an old
    # release's update logic after an upgrade.
    response.headers.setdefault("Cache-Control", "no-cache")
    return response


@app.context_processor
def inject_asset_version():
    # Changes the static asset URLs on every release, bypassing old caches.
    return {"asset_version": APP_VERSION}

SECRET_ENV_KEYS = {"TS_AUTHKEY", "VPN_PASSWORD", "PROTONVPN_PASSWORD", "WEBUI_PASSWORD"}
ENV_FIELDS = [
    "APP_VERSION",
    "VPN_TYPE",
    "TS_AUTHKEY",
    "TS_HOSTNAME",
    "TS_EXTRA_ARGS",
    "VPN_USER",
    "VPN_PASSWORD",
    "PROTONVPN_USER",
    "PROTONVPN_PASSWORD",
    "WEBUI_USERNAME",
    "WEBUI_PASSWORD",
    "WEBUI_PORT",
    "WEBUI_PROTOCOL",
    "WEBUI_ACCESS_MODE",
    "WEBUI_BIND_ADDRESS",
    "SETUP_COMPLETE",
    "AUTO_UPDATE_ENABLED",
    "AUTO_UPDATE_HOUR",
]

HOSTNAME_RE = re.compile(r"^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$")
PROFILE_ID_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?$")
PROFILE_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9 _.-]{0,62}$")
UPDATE_HOUR_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
# Same ordering as updater/update_service.py (separate image, so not imported).
VERSION_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?$")


def version_key(value):
    match = VERSION_RE.fullmatch(value or "")
    if not match:
        return None
    major, minor, patch, prerelease = match.groups()
    pre_key = (1, "") if not prerelease else (0, prerelease)
    return (int(major), int(minor or 0), int(patch or 0), pre_key)


def update_state_defaults():
    return {
        "current_version": APP_VERSION,
        "latest_version": None,
        "latest_name": None,
        "release_url": None,
        "published_at": None,
        "last_checked": None,
        "last_auto_check": None,
        "update_available": False,
        "status": "waiting",
        "error": None,
        "last_update": None,
        "request_id": None,
        "progress": None,
        "stage": None,
        "target_version": None,
    }


def read_update_state():
    state = update_state_defaults()
    if os.path.isfile(UPDATE_STATE_PATH):
        try:
            with open(UPDATE_STATE_PATH, "r", encoding="utf-8") as f:
                stored = json.load(f)
            if isinstance(stored, dict):
                state.update(stored)
        except (json.JSONDecodeError, OSError, TypeError):
            state["status"] = "error"
            state["error"] = "Could not read updater state. Restart the updater so it can fix the permissions of updater/state."
    # The running release is authoritative; the saved value can be stale.
    state["current_version"] = APP_VERSION
    latest = version_key(state.get("latest_version"))
    current = version_key(APP_VERSION)
    if latest is not None and current is not None:
        state["update_available"] = latest > current
        if state.get("status") in ("update_available", "up_to_date"):
            state["status"] = "update_available" if state["update_available"] else "up_to_date"
    return state


def write_update_request(action, tag=None):
    if action not in ("check", "install"):
        raise ValueError("Unsupported update action")
    request_data = {
        "request_id": secrets.token_hex(16),
        "action": action,
        "tag": tag,
        "requested_at": datetime.now(timezone.utc).isoformat(),
    }
    request_dir = os.path.dirname(UPDATE_REQUEST_PATH) or "."
    os.makedirs(request_dir, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".update-request.", dir=request_dir, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(request_data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_path, UPDATE_REQUEST_PATH)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)
    return request_data


LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 60
_login_failures = {}


def secure_equals(left, right):
    """Constant-time string comparison that also accepts non-ASCII text."""
    return hmac.compare_digest((left or "").encode("utf-8"), (right or "").encode("utf-8"))


def client_network_denied():
    """Return a 403 response when the client is outside the allowed networks."""
    if not ALLOWED_NETWORKS:
        return None
    try:
        remote_ip = ipaddress.ip_address(request.remote_addr or "")
    except ValueError:
        return "Access denied.", 403
    if not any(remote_ip in network for network in ALLOWED_NETWORKS):
        return "Access denied.", 403
    return None


def basic_auth_valid():
    auth = request.authorization
    return (
        auth is not None
        and secure_equals(auth.username, WEBUI_USERNAME)
        and secure_equals(auth.password, WEBUI_PASSWORD)
    )


def login_wait_seconds(remote):
    """Seconds a client must wait after too many failed logins (0 = allowed)."""
    now = time.monotonic()
    recent = [t for t in _login_failures.get(remote, []) if now - t < LOGIN_WINDOW_SECONDS]
    if recent:
        _login_failures[remote] = recent
    else:
        _login_failures.pop(remote, None)
    if len(recent) < LOGIN_MAX_FAILURES:
        return 0
    return max(1, int(LOGIN_WINDOW_SECONDS - (now - recent[0])) + 1)


def safe_next_url(value):
    """Only allow same-site absolute paths as a post-login redirect."""
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return url_for("index")


def csrf_valid():
    token = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
    return bool(token) and secure_equals(token, session.get("csrf", ""))


def require_auth(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not WEBUI_PASSWORD:
            return "Web UI disabled: set WEBUI_PASSWORD.", 503

        denied = client_network_denied()
        if denied:
            return denied

        # Scripts and API clients may still send HTTP Basic credentials.
        if basic_auth_valid():
            return view(*args, **kwargs)
        if session.get("auth") is True:
            return view(*args, **kwargs)

        # No WWW-Authenticate header: browsers must never show their own prompt.
        if request.authorization is not None or request.path.startswith("/api/"):
            return jsonify({"error": "Authentication required."}), 401
        if request.method != "GET":
            return redirect(url_for("login"), code=303)
        target = request.full_path.rstrip("?") if request.query_string else request.path
        return redirect(url_for("login", next=target))

    return wrapped


def load_env():
    values = {}
    if os.path.isdir(ENV_PATH):
        print(
            f"WARNING: {ENV_PATH} is a directory. Create the .env file on the host before mounting it.",
            flush=True,
        )
        return values
    if os.path.isfile(ENV_PATH):
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                values[key.strip()] = value.strip()
    return values


def save_env(updates):
    """Update or add the keys in updates, preserving comments and other lines."""
    if os.path.isdir(ENV_PATH):
        raise RuntimeError(
            f"{ENV_PATH} is a directory in the container. Make sure the .env file exists on the host."
        )

    lines = []
    if os.path.isfile(ENV_PATH):
        with open(ENV_PATH, "r", encoding="utf-8") as f:
            lines = f.readlines()

    seen = set()
    new_lines = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key = stripped.split("=", 1)[0].strip()
            if key in updates:
                new_lines.append(f"{key}={updates[key]}\n")
                seen.add(key)
                continue
        new_lines.append(line)

    for key, value in updates.items():
        if key not in seen:
            new_lines.append(f"{key}={value}\n")

    env_dir = os.path.dirname(ENV_PATH) or "."
    os.makedirs(env_dir, exist_ok=True)
    try:
        fd, temp_path = tempfile.mkstemp(prefix=".env.", dir=env_dir, text=True)
    except OSError:
        # In the container .env is a single file bind-mounted into a read-only
        # folder: no temporary file can be created next to it and it cannot be
        # replaced either. Rewrite it in place instead.
        with open(ENV_PATH, "a+", encoding="utf-8") as f:
            f.seek(0)
            f.truncate()
            f.writelines(new_lines)
            f.flush()
            os.fsync(f.fileno())
        return
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.writelines(new_lines)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, ENV_PATH)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


WEBUI_TS_SOCKET = os.environ.get("WEBUI_TS_SOCKET", "/run/webui-ts/tailscaled.sock")


def read_webui_tailnet():
    """State of the Tailscale device that gives the Web UI its own tailnet IP."""
    result = {"available": False, "state": "unavailable", "ip": "", "hostname": "", "auth_url": "", "url": ""}
    if not os.path.exists(WEBUI_TS_SOCKET):
        return result
    import http.client
    import socket

    class UnixConnection(http.client.HTTPConnection):
        def connect(self):
            self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.sock.settimeout(3)
            self.sock.connect(WEBUI_TS_SOCKET)

    try:
        conn = UnixConnection("local-tailscaled.sock")
        conn.request("GET", "/localapi/v0/status", headers={"Host": "local-tailscaled.sock"})
        response = conn.getresponse()
        data = json.loads(response.read() or b"{}")
        conn.close()
    except (OSError, ValueError, http.client.HTTPException):
        return result
    me = data.get("Self") or {}
    ips = [ip for ip in (me.get("TailscaleIPs") or data.get("TailscaleIPs") or []) if "." in ip]
    backend = data.get("BackendState") or "Unknown"
    state = {"Running": "connected", "NeedsLogin": "needs-login", "Starting": "starting", "Stopped": "stopped"}.get(backend, backend.lower())
    result.update(available=True, state=state, ip=ips[0] if ips else "", hostname=(me.get("HostName") or "").strip(),
                  auth_url=data.get("AuthURL") or "" if state == "needs-login" else "")
    if result["ip"]:
        scheme = "https" if WEBUI_PROTOCOL == "https" else "http"
        result["url"] = f"{scheme}://{result['ip']}"
    return result


def read_status():
    default = {
        "mode": "legacy",
        "vpn_mode": None,
        "vpn_interface": None,
        "connected": False,
        "tailscale_ip": "",
        "hostname": "",
        "tailscale_rx_bytes": "0",
        "tailscale_tx_bytes": "0",
        "tailscale_rx_packets": "0",
        "tailscale_tx_packets": "0",
        "vpn_rx_bytes": "0",
        "vpn_tx_bytes": "0",
        "vpn_rx_packets": "0",
        "vpn_tx_packets": "0",
        "exit_node_clients": None,
        "traffic_updated": None,
        "auth_url": "",
        "last_updated": None,
        "profiles": [],
    }
    if os.path.isfile(STATUS_FILE):
        try:
            with open(STATUS_FILE, "r", encoding="utf-8") as f:
                stored = json.load(f)
            if isinstance(stored, dict):
                default.update(stored)
        except (json.JSONDecodeError, OSError):
            default["error"] = "could not read status"

    traffic_keys = {
        "tailscale_rx_bytes",
        "tailscale_tx_bytes",
        "tailscale_rx_packets",
        "tailscale_tx_packets",
        "vpn_rx_bytes",
        "vpn_tx_bytes",
        "vpn_rx_packets",
        "vpn_tx_packets",
        "exit_node_clients",
        "traffic_updated",
    }
    for key in traffic_keys:
        if key in default and key != "traffic_updated":
            if key == "exit_node_clients":
                if default[key] is None:
                    continue
                try:
                    default[key] = max(0, int(default[key]))
                except (TypeError, ValueError):
                    default[key] = None
            else:
                default[key] = str(default[key])
    if default["connected"] and os.path.isfile(TRAFFIC_FILE):
        try:
            with open(TRAFFIC_FILE, "r", encoding="utf-8") as f:
                traffic = json.load(f)
            if not isinstance(traffic, dict):
                raise ValueError("traffic status must be a JSON object")
            for key in traffic_keys:
                if key in traffic:
                    if key == "traffic_updated":
                        default[key] = traffic[key]
                    elif key == "exit_node_clients":
                        try:
                            default[key] = max(0, int(traffic[key]))
                        except (TypeError, ValueError):
                            default[key] = None
                    else:
                        default[key] = str(traffic[key])
        except (json.JSONDecodeError, OSError, TypeError, ValueError):
            default["error"] = "could not read traffic status"

    return default


def _profile_value(path, key, default=""):
    if not os.path.isfile(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\r\n")
                if line.startswith(f"{key}="):
                    return line.partition("=")[2]
    except OSError:
        return default
    return default


def read_tailnets(profile_id, profile_dir, runtime_item, primary_name_hint="", node_enabled=True):
    """The tailnets of one exit node: the primary one it always had, then the extra ones.

    The names, switches and keys are on disk; what is running comes from the
    status the bridge writes. An older bridge writes no tailnets, then the
    primary one is shown with the state of the node.
    """
    running = {}
    for item in (runtime_item or {}).get("tailnets", []) or []:
        if isinstance(item, dict) and item.get("id"):
            running[item["id"]] = item
    primary_env = os.path.join(profile_dir, "tailnet-primary.env")
    primary_status = running.get("primary")
    if primary_status is None and runtime_item:
        primary_status = {
            "state": runtime_item.get("state", ""), "ip": runtime_item.get("tailscale_ip", ""),
            "auth_url": runtime_item.get("auth_url", ""), "error": runtime_item.get("error", ""),
            "up": bool(runtime_item.get("connected")),
        }
    tailnets = [{
        "id": "primary",
        "name": _profile_value(primary_env, "NAME", "") or "Main",
        "primary": True,
        "enabled": _profile_value(primary_env, "ENABLED", "1") != "0",
        "authkey_set": os.path.isfile(os.path.join(profile_dir, "ts_authkey")),
        "hostname": primary_name_hint,
        "status": primary_status or {},
    }]
    extras_dir = os.path.join(profile_dir, "tailnets")
    try:
        names = sorted(os.listdir(extras_dir))
    except OSError:
        names = []
    for tid in names:
        meta = os.path.join(extras_dir, tid, "tailnet.env")
        if not PROFILE_ID_RE.fullmatch(tid) or tid == "primary" or not os.path.isfile(meta):
            continue
        tailnets.append({
            "id": tid,
            "name": _profile_value(meta, "NAME", tid) or tid,
            "primary": False,
            "enabled": _profile_value(meta, "ENABLED", "1") != "0",
            "authkey_set": os.path.isfile(os.path.join(extras_dir, tid, "ts_authkey")),
            "hostname": _profile_value(meta, "TS_HOSTNAME", primary_name_hint),
            "status": running.get(tid, {}),
        })
    return tailnets


def list_profiles():
    """Return profile metadata without ever returning credential contents."""
    profiles = []
    if not os.path.isdir(PROFILES_DIR):
        return profiles

    stored_runtime = read_status().get("profiles", [])
    if not isinstance(stored_runtime, list):
        stored_runtime = []
    runtime = {
        item.get("id"): item
        for item in stored_runtime
        if isinstance(item, dict) and item.get("id")
    }
    try:
        entries = sorted(os.listdir(PROFILES_DIR))
    except OSError:
        return profiles

    for profile_id in entries:
        if not PROFILE_ID_RE.fullmatch(profile_id):
            continue
        profile_dir = os.path.join(PROFILES_DIR, profile_id)
        metadata_path = os.path.join(profile_dir, "profile.env")
        if not os.path.isdir(profile_dir) or not os.path.isfile(metadata_path):
            continue
        item = {
            "id": profile_id,
            "name": _profile_value(metadata_path, "NAME", profile_id),
            "vpn_type": _profile_value(metadata_path, "VPN_TYPE", "auto"),
            "ts_hostname": _profile_value(metadata_path, "TS_HOSTNAME", profile_id),
            "ts_extra_args": _profile_value(metadata_path, "TS_EXTRA_ARGS"),
            "wireguard": os.path.isfile(os.path.join(profile_dir, "wireguard.conf")),
            "openvpn": os.path.isfile(os.path.join(profile_dir, "openvpn.ovpn")),
            "credentials": os.path.isfile(os.path.join(profile_dir, "credentials.txt")),
            "ts_authkey_set": os.path.isfile(os.path.join(profile_dir, "ts_authkey")),
            "vpn_user_set": any(
                os.path.isfile(os.path.join(profile_dir, name)) for name in ("vpn_user", "protonvpn_user")
            ),
            "vpn_password_set": any(
                os.path.isfile(os.path.join(profile_dir, name)) for name in ("vpn_password", "protonvpn_password")
            ),
        }
        item["enabled"] = _profile_value(metadata_path, "ENABLED", "1") != "0"
        item["legacy"] = _profile_value(metadata_path, "LEGACY", "0") == "1"
        item["status"] = runtime.get(profile_id, {})
        item["tailnets"] = read_tailnets(profile_id, profile_dir, item["status"], item["ts_hostname"])
        profiles.append(item)
    return profiles


def legacy_node(profiles, env_values, files_present):
    """The exit node configured through .env, as it is shown next to the others.

    Installs from before exit nodes existed keep running that node. It has no
    directory of its own until somebody switches it off, so it is described
    from .env and from the status the bridge reports.
    """
    if any(item["id"] == "main" for item in profiles):
        return None
    if not (files_present["wireguard"] or files_present["openvpn_conf"]):
        return None
    runtime = {}
    for item in read_status().get("profiles", []):
        if isinstance(item, dict) and item.get("id") == "main":
            runtime = item
    main_dir = os.path.join(PROFILES_DIR, "main")
    hostname = env_values.get("TS_HOSTNAME", "")
    return {
        "id": "main",
        "name": env_values.get("TS_HOSTNAME") or "Main exit node",
        "vpn_type": env_values.get("VPN_TYPE", "auto"),
        "ts_hostname": hostname,
        "legacy": True,
        "enabled": True,
        "status": runtime,
        "tailnets": read_tailnets("main", main_dir, runtime, hostname),
    }


def all_nodes(env_values=None, files_present=None):
    profiles = list_profiles()
    env_values = load_env() if env_values is None else env_values
    files_present = files_present_state() if files_present is None else files_present
    main = legacy_node(profiles, env_values, files_present)
    return ([main] if main else []) + profiles


def save_upload(file_storage, dest_dir, dest_name):
    os.makedirs(dest_dir, exist_ok=True)
    # Ignoramos por completo o nome original do ficheiro (evita path traversal);
    # usamos sempre o nome fixo esperado pelo entrypoint.sh.
    dest_path = os.path.join(dest_dir, dest_name)
    file_storage.save(dest_path)
    try:
        os.chmod(dest_path, 0o600)
    except OSError:
        pass


def save_private_file(path, content):
    parent = os.path.dirname(path)
    os.makedirs(parent, mode=0o700, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".profile.", dir=parent, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            if not content.endswith("\n"):
                f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, path)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def profile_path(profile_id):
    if not PROFILE_ID_RE.fullmatch(profile_id):
        abort(400, "Invalid profile id.")
    return os.path.join(PROFILES_DIR, profile_id)


def find_vpn_file(directory, extension, *preferred):
    """Name of the VPN file the bridge will use, mirroring lib/vpn-files.sh."""
    for name in preferred:
        if os.path.isfile(os.path.join(directory, name)):
            return name
    try:
        entries = sorted(os.listdir(directory))
    except OSError:
        return ""
    for name in entries:
        if name.startswith(".") or not name.endswith("." + extension):
            continue
        if os.path.isfile(os.path.join(directory, name)):
            return name
    return ""


def files_present_state():
    wireguard = find_vpn_file(WG_DIR, "conf", "vpn.conf", "protonvpn.conf")
    openvpn = find_vpn_file(OVPN_DIR, "ovpn", "vpn.ovpn", "protonvpn.ovpn")
    return {
        "wireguard": bool(wireguard),
        "wireguard_name": wireguard,
        "openvpn_conf": bool(openvpn),
        "openvpn_name": openvpn,
        "openvpn_creds": os.path.isfile(os.path.join(OVPN_DIR, "credentials.txt")),
    }


def validate_vpn_upload(file_storage, kind):
    """Cheap sanity check so a wrong file is rejected before it breaks the bridge."""
    head = file_storage.stream.read(1024 * 1024)
    file_storage.stream.seek(0)
    if b"\x00" in head:
        return "The file is not a text configuration."
    text = head.decode("utf-8", errors="replace")
    if kind == "wireguard" and "[Interface]" not in text:
        return "This does not look like a WireGuard configuration (no [Interface] section)."
    if kind == "openvpn":
        lowered = text.lower()
        if "remote " not in lowered and "\nclient" not in "\n" + lowered:
            return "This does not look like an OpenVPN configuration (no remote or client line)."
    return None


def build_context(env_values, files_present):
    csrf_token = secrets.token_hex(16)
    session["csrf"] = csrf_token

    display_values = {}
    for key in ENV_FIELDS:
        if key in SECRET_ENV_KEYS:
            display_values[key] = ""  # nunca reenviar segredos para o browser
        else:
            display_values[key] = env_values.get(key, "")

    secrets_set = {key: bool(env_values.get(key)) for key in SECRET_ENV_KEYS}
    # PROTONVPN_* are the names used before the bridge became provider-neutral.
    display_values["VPN_USER"] = env_values.get("VPN_USER") or env_values.get("PROTONVPN_USER", "")
    secrets_set["VPN_PASSWORD"] = bool(env_values.get("VPN_PASSWORD") or env_values.get("PROTONVPN_PASSWORD"))

    return {
        "env": display_values,
        "secrets_set": secrets_set,
        "files_present": files_present,
        "profiles": all_nodes(env_values, files_present),
        "csrf_token": csrf_token,
        "app_version": APP_VERSION,
        "vpn_type": env_values.get("VPN_TYPE", "auto"),
        "ts_hostname": env_values.get("TS_HOSTNAME", ""),
        "status_update_interval": STATUS_UPDATE_INTERVAL,
        "update_state": read_update_state(),
        "github_repository": GITHUB_REPOSITORY,
    }


def is_first_run(env_values, files_present):
    if env_values.get("SETUP_COMPLETE") == "1":
        return False
    has_vpn_config = files_present["wireguard"] or files_present["openvpn_conf"]
    has_tailscale_setup = bool(env_values.get("TS_AUTHKEY"))
    return not (has_vpn_config or has_tailscale_setup or bool(list_profiles()))


@app.route("/login", methods=["GET", "POST"])
def login():
    if not WEBUI_PASSWORD:
        return "Web UI disabled: set WEBUI_PASSWORD.", 503
    denied = client_network_denied()
    if denied:
        return denied
    if request.method == "GET" and session.get("auth") is True:
        return redirect(safe_next_url(request.args.get("next")))

    remote = request.remote_addr or "unknown"
    error = None
    status = 200
    if request.method == "POST":
        wait = login_wait_seconds(remote)
        if wait:
            error = f"Too many failed attempts. Try again in {wait} seconds."
            status = 429
        elif not csrf_valid():
            error = "Your session expired. Try again."
            status = 400
        else:
            username = request.form.get("username", "")
            password = request.form.get("password", "")
            if (
                secure_equals(username, WEBUI_USERNAME)
                and secure_equals(password, WEBUI_PASSWORD)
            ):
                _login_failures.pop(remote, None)
                session.clear()
                session.permanent = True
                session["auth"] = True
                return redirect(safe_next_url(request.form.get("next")))
            _login_failures.setdefault(remote, []).append(time.monotonic())
            error = "Incorrect username or password."
            status = 401
    csrf_token = secrets.token_hex(16)
    session["csrf"] = csrf_token
    return render_template(
        "login.html",
        csrf_token=csrf_token,
        error=error,
        next_url=request.values.get("next", ""),
        app_version=APP_VERSION,
    ), status


@app.route("/logout", methods=["POST"])
def logout():
    if not csrf_valid():
        abort(400, "Invalid CSRF token. Reload the page and try again.")
    session.clear()
    return redirect(url_for("login"))


@app.route("/healthz", methods=["GET"])
def healthz():
    """Unauthenticated health check endpoint."""
    return jsonify({"status": "healthy"}), 200


@app.route("/", methods=["GET"])
@require_auth
def index():
    env_values = load_env()
    files_present = files_present_state()

    if is_first_run(env_values, files_present) and not request.args.get("skip_wizard"):
        return redirect(url_for("wizard"))

    return render_template("index.html", **build_context(env_values, files_present))


@app.route("/wizard", methods=["GET"])
@require_auth
def wizard():
    env_values = load_env()
    files_present = files_present_state()
    return render_template("wizard.html", **build_context(env_values, files_present))


@app.route("/save", methods=["POST"])
@require_auth
def save():
    is_wizard = request.form.get("setup_complete") == "1"
    error_target = "wizard" if is_wizard else "index"

    token = request.form.get("csrf_token", "")
    if not token or not hmac.compare_digest(token, session.get("csrf", "")):
        abort(400, "Invalid CSRF token. Reload the page and try again.")

    vpn_type = request.form.get("vpn_type", "auto").strip().lower()
    if vpn_type not in ("auto", "wireguard", "openvpn"):
        vpn_type = "auto"

    # A blank name keeps whatever is already configured. Installs that never set
    # TS_HOSTNAME run as the legacy default, and renaming them would change their
    # MagicDNS name. Only the first-run wizard picks the new default.
    ts_hostname = request.form.get("ts_hostname", "").strip()
    if not ts_hostname and is_wizard:
        ts_hostname = "tailscale-vpn-bridge"
    if ts_hostname and not HOSTNAME_RE.match(ts_hostname):
        flash("Invalid device name (TS_HOSTNAME). Use only letters, numbers, and hyphens.", "error")
        return redirect(url_for(error_target))

    updates = {
        "WEBUI_USERNAME": request.form.get("webui_username", "").strip() or "admin",
        "WEBUI_PROTOCOL": request.form.get("webui_protocol", "http").strip().lower(),
        "WEBUI_ACCESS_MODE": request.form.get("webui_access_mode", "all").strip().lower(),
        "WEBUI_BIND_ADDRESS": request.form.get("webui_bind_address", "0.0.0.0").strip(),
    }
    # Settings no longer carries the original node's fields unless that node
    # exists, so a missing field must keep what is saved, not blank it.
    if is_wizard or "vpn_type" in request.form:
        updates["VPN_TYPE"] = vpn_type
    if is_wizard or "ts_extra_args" in request.form:
        updates["TS_EXTRA_ARGS"] = request.form.get("ts_extra_args", "").strip()
    if is_wizard or any(k in request.form for k in ("vpn_user", "protonvpn_user")):
        updates["VPN_USER"] = (request.form.get("vpn_user") or request.form.get("protonvpn_user") or "").strip()
    # The updates tab has its own form. Only touch the schedule here when an
    # older form still submits it, so saving the configuration never disables it.
    if ts_hostname:
        updates["TS_HOSTNAME"] = ts_hostname
    if "auto_update_hour" in request.form:
        updates["AUTO_UPDATE_ENABLED"] = "1" if request.form.get("auto_update_enabled") == "1" else "0"
        updates["AUTO_UPDATE_HOUR"] = request.form.get("auto_update_hour", "03:00").strip()

    if updates["WEBUI_PROTOCOL"] not in ("http", "https"):
        flash("WEBUI_PROTOCOL must be http or https.", "error")
        return redirect(url_for(error_target))
    if updates["WEBUI_ACCESS_MODE"] not in ("all", "tailnet"):
        flash("WEBUI_ACCESS_MODE must be all or tailnet.", "error")
        return redirect(url_for(error_target))
    if updates["WEBUI_ACCESS_MODE"] == "tailnet" and updates["WEBUI_BIND_ADDRESS"] == "0.0.0.0":
        flash("In tailnet mode, set WEBUI_BIND_ADDRESS to the host's Tailscale IP.", "error")
        return redirect(url_for(error_target))
    if "AUTO_UPDATE_HOUR" in updates and not UPDATE_HOUR_RE.fullmatch(updates["AUTO_UPDATE_HOUR"]):
        flash("AUTO_UPDATE_HOUR must use the HH:MM format.", "error")
        return redirect(url_for(error_target))

    for key, value in updates.items():
        if "\n" in value or "\r" in value:
            flash(f"Invalid value for {key}.", "error")
            return redirect(url_for(error_target))

    if is_wizard:
        updates["SETUP_COMPLETE"] = "1"

    # Campos sensíveis: só substituímos o valor gravado se o utilizador escreveu algo novo.
    ts_authkey = request.form.get("ts_authkey", "").strip()
    if ts_authkey:
        updates["TS_AUTHKEY"] = ts_authkey

    vpn_password = (request.form.get("vpn_password") or request.form.get("protonvpn_password") or "").strip()
    if vpn_password:
        updates["VPN_PASSWORD"] = vpn_password

    # Keep the legacy names in step when an older .env still defines them, so
    # the value saved here is never shadowed by a stale PROTONVPN_* entry.
    current_env = load_env()
    if "PROTONVPN_USER" in current_env and "VPN_USER" in updates:
        updates["PROTONVPN_USER"] = updates["VPN_USER"]
    if "PROTONVPN_PASSWORD" in current_env and vpn_password:
        updates["PROTONVPN_PASSWORD"] = vpn_password

    webui_password = request.form.get("webui_password", "").strip()
    if webui_password:
        if WEBUI_PASSWORD_FILE:
            flash("The Web UI password comes from WEBUI_PASSWORD_FILE. Change that file on the host.", "error")
            return redirect(url_for(error_target))
        updates["WEBUI_PASSWORD"] = webui_password

    for key, value in updates.items():
        if "\n" in value or "\r" in value:
            flash(f"Invalid value for {key}.", "error")
            return redirect(url_for(error_target))

    # Uploads de ficheiros de configuração
    wg_conf = request.files.get("wg_conf")
    if wg_conf and wg_conf.filename:
        problem = validate_vpn_upload(wg_conf, "wireguard")
        if problem:
            flash(problem, "error")
            return redirect(url_for(error_target))
        save_upload(wg_conf, WG_DIR, "vpn.conf")
        flash("WireGuard configuration uploaded.", "success")

    ovpn_conf = request.files.get("ovpn_conf")
    if ovpn_conf and ovpn_conf.filename:
        problem = validate_vpn_upload(ovpn_conf, "openvpn")
        if problem:
            flash(problem, "error")
            return redirect(url_for(error_target))
        save_upload(ovpn_conf, OVPN_DIR, "vpn.ovpn")
        flash("OpenVPN configuration uploaded.", "success")

    ovpn_creds = request.files.get("ovpn_creds")
    if ovpn_creds and ovpn_creds.filename:
        save_upload(ovpn_creds, OVPN_DIR, "credentials.txt")
        flash("OpenVPN credentials file uploaded.", "success")

    save_env(updates)
    if is_wizard:
        flash("Initial setup is complete. Run 'docker compose up -d --build' to apply it.", "success")
    else:
        flash("Configuration saved. Restart both containers to apply the changes "
              "(docker compose up -d --build vpn-tailscale-bridge webui).", "success")
    return redirect(url_for("index", skip_wizard=1, _anchor="settings"))


@app.route("/settings/updates", methods=["POST"])
@require_auth
def save_update_settings():
    if not csrf_valid():
        abort(400, "Invalid CSRF token. Reload the page and try again.")
    hour = request.form.get("auto_update_hour", "03:00").strip()
    if not UPDATE_HOUR_RE.fullmatch(hour):
        flash("The daily check time must use the HH:MM format.", "error")
        return redirect(url_for("index", skip_wizard=1, _anchor="updates"))
    save_env({
        "AUTO_UPDATE_ENABLED": "1" if request.form.get("auto_update_enabled") == "1" else "0",
        "AUTO_UPDATE_HOUR": hour,
    })
    flash("Update settings saved. The updater reads them within a minute.", "success")
    return redirect(url_for("index", skip_wizard=1, _anchor="updates"))


@app.route("/profile/save", methods=["POST"])
@require_auth
def save_profile():
    token = request.form.get("csrf_token", "")
    if not token or not hmac.compare_digest(token, session.get("csrf", "")):
        abort(400, "Invalid CSRF token. Reload the page and try again.")

    profile_id = request.form.get("profile_id", "").strip().lower()
    if not PROFILE_ID_RE.fullmatch(profile_id):
        flash("Invalid profile id. Use lowercase letters, numbers, and hyphens.", "error")
        return redirect(url_for("index", skip_wizard=1, _anchor="exit-nodes"))

    name = request.form.get("profile_name", "").strip()
    hostname = request.form.get("profile_hostname", "").strip() or f"vpn-bridge-{profile_id}"
    vpn_type = request.form.get("profile_vpn_type", "auto").strip().lower()
    if not name:
        name = profile_id
    if not PROFILE_NAME_RE.fullmatch(name):
        flash("Invalid profile name. Use letters, numbers, spaces, dots, underscores, or hyphens.", "error")
        return redirect(url_for("index", skip_wizard=1, _anchor="exit-nodes"))
    if not HOSTNAME_RE.fullmatch(hostname):
        flash("Invalid Tailscale hostname for this profile.", "error")
        return redirect(url_for("index", skip_wizard=1, _anchor="exit-nodes"))
    if vpn_type not in ("auto", "wireguard", "openvpn"):
        flash("Invalid VPN type for this profile.", "error")
        return redirect(url_for("index", skip_wizard=1, _anchor="exit-nodes"))

    values = {
        "ID": profile_id,
        "NAME": name,
        "VPN_TYPE": vpn_type,
        "TS_HOSTNAME": hostname,
        "TS_EXTRA_ARGS": request.form.get("profile_ts_extra_args", "").strip(),
    }
    for value in values.values():
        if "\n" in value or "\r" in value:
            abort(400, "Invalid profile value.")

    directory = profile_path(profile_id)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    metadata_path = os.path.join(directory, "profile.env")
    # Saving a node must not switch it back on, or turn it into another kind.
    for kept in ("ENABLED", "LEGACY"):
        previous = _profile_value(metadata_path, kept)
        if previous:
            values[kept] = previous
    save_private_file(
        metadata_path,
        "".join(f"{key}={value}\n" for key, value in values.items()),
    )

    uploads = (
        ("profile_wg_conf", "wireguard.conf", "wireguard"),
        ("profile_ovpn_conf", "openvpn.ovpn", "openvpn"),
        ("profile_ovpn_creds", "credentials.txt", None),
    )
    for field, filename, kind in uploads:
        uploaded = request.files.get(field)
        if uploaded and uploaded.filename:
            problem = validate_vpn_upload(uploaded, kind) if kind else None
            if problem:
                flash(problem, "error")
                return redirect(url_for("index", skip_wizard=1, _anchor="exit-nodes"))
            save_upload(uploaded, directory, filename)

    secrets_to_save = (
        (("profile_ts_authkey",), "ts_authkey"),
        (("profile_vpn_user", "profile_protonvpn_user"), "vpn_user"),
        (("profile_vpn_password", "profile_protonvpn_password"), "vpn_password"),
    )
    for fields, filename in secrets_to_save:
        value = next((request.form.get(f, "").strip() for f in fields if request.form.get(f, "").strip()), "")
        if value:
            if "\n" in value or "\r" in value:
                abort(400, "Invalid profile secret.")
            save_private_file(os.path.join(directory, filename), value)

    flash(f"Profile '{name}' saved. Restart the bridge to create or update its exit node.", "success")
    return redirect(url_for("index", skip_wizard=1, _anchor="exit-nodes"))


@app.route("/profile/delete", methods=["POST"])
@require_auth
def delete_profile():
    token = request.form.get("csrf_token", "")
    if not token or not hmac.compare_digest(token, session.get("csrf", "")):
        abort(400, "Invalid CSRF token. Reload the page and try again.")
    profile_id = request.form.get("profile_id", "").strip().lower()
    if profile_id == "main":
        flash("The main exit node comes from Settings. Switch it off instead of removing it.", "error")
        return redirect(url_for("index", skip_wizard=1, _anchor="exit-nodes"))
    directory = profile_path(profile_id)
    if not os.path.isdir(directory):
        flash("Profile not found.", "error")
        return redirect(url_for("index", skip_wizard=1, _anchor="exit-nodes"))
    shutil.rmtree(directory)
    flash(f"Profile '{profile_id}' removed. Restart the bridge to remove its exit node.", "success")
    return redirect(url_for("index", skip_wizard=1, _anchor="exit-nodes"))


@app.route("/api/status", methods=["GET"])
@require_auth
def api_status():
    payload = read_status()
    payload["webui_tailnet"] = read_webui_tailnet()
    return jsonify(payload)


# --- traffic history -----------------------------------------------------------

def usage_days(paths):
    """Bytes per day from one or more usage files: {date: (rx, tx)}, summed."""
    days = {}
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as f:
                for line in f:
                    parts = line.split()
                    if len(parts) != 3:
                        continue
                    try:
                        day = datetime.strptime(parts[0], "%Y-%m-%d").date()
                        rx, tx = max(0, int(parts[1])), max(0, int(parts[2]))
                    except ValueError:
                        continue
                    old = days.get(day, (0, 0))
                    days[day] = (old[0] + rx, old[1] + tx)
        except OSError:
            continue
    return days


def usage_summary(days, today=None):
    today = today or datetime.now(timezone.utc).date()
    windows = {}
    for window in (30, 60, 90):
        start = today - timedelta(days=window - 1)
        rx = sum(v[0] for d, v in days.items() if start <= d <= today)
        tx = sum(v[1] for d, v in days.items() if start <= d <= today)
        windows[str(window)] = {"rx": rx, "tx": tx, "total": rx + tx}
    return {"windows": windows, "since": min(days).isoformat() if days else None}


def read_usage(today=None, path=None):
    """Bytes moved through the VPN over the last 30, 60 and 90 days.

    usage.tsv has one "YYYY-MM-DD rx tx" line per day and is written by the
    bridge. rx is data downloaded through the VPN, tx is data uploaded.
    """
    return usage_summary(usage_days([path or USAGE_FILE]), today)


def read_recent(limit=150, path=None, paths=None):
    """Recent transfer rates in bytes per second: [[epoch_ms, rx, tx], ...].

    With several files (one tailnet on several exit nodes) the bytes of every
    sample taken at the same moment are added before the rate is worked out.
    """
    merged = {}
    for source in (paths or [path or RECENT_FILE]):
        try:
            with open(source, "r", encoding="utf-8") as f:
                lines = f.readlines()[-(limit + 1):]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) != 3:
                continue
            try:
                stamp, rx, tx = int(parts[0]), max(0, int(parts[1])), max(0, int(parts[2]))
            except ValueError:
                continue
            old = merged.get(stamp, (0, 0))
            merged[stamp] = (old[0] + rx, old[1] + tx)
    samples = []
    previous = None
    for stamp in sorted(merged):
        rx, tx = merged[stamp]
        if previous is not None and stamp > previous:
            seconds = (stamp - previous) / 1000.0
            samples.append([stamp, round(rx / seconds), round(tx / seconds)])
        previous = stamp
    return samples[-limit:]


def tailnet_stats_path(node_id, tailnet_id, kind):
    return os.path.join(TN_STATS_DIR, f"{node_id}__{tailnet_id}.{kind}.tsv")


def read_tailnet_traffic():
    """Chart samples and 30/60/90-day totals for every tailnet, each on its own.

    A tailnet is a network of your Tailscale account, so the same one can be
    served by several exit nodes. Tailnets with the same name are counted
    together. The numbers are what the devices of that tailnet moved through
    the bridge, measured on the Tailscale interface of the tailnet itself.
    """
    groups = {}
    for node in all_nodes():
        for tailnet in node.get("tailnets", []):
            key = slugify(tailnet["name"]) or tailnet["id"]
            group = groups.setdefault(key, {"key": key, "name": tailnet["name"], "nodes": [], "on": False, "usage": [], "recent": []})
            group["nodes"].append(node["name"])
            group["on"] = group["on"] or (bool(tailnet["enabled"]) and bool(node.get("enabled", True)))
            group["usage"].append(tailnet_stats_path(node["id"], tailnet["id"], "usage"))
            group["recent"].append(tailnet_stats_path(node["id"], tailnet["id"], "recent"))
    result = []
    for group in groups.values():
        result.append({
            "key": group["key"],
            "name": group["name"],
            "nodes": group["nodes"],
            "on": group["on"],
            "recent": read_recent(paths=group["recent"]),
            "usage": usage_summary(usage_days(group["usage"])),
        })
    return result


@app.route("/api/traffic", methods=["GET"])
@require_auth
def api_traffic():
    return jsonify({
        "recent": read_recent(),
        "usage": read_usage(),
        "tailnets": read_tailnet_traffic(),
        "interval": STATUS_UPDATE_INTERVAL,
        "server_time": int(time.time() * 1000),
    })


# --- exit nodes: add, switch on and off, sign in -----------------------------------

def slugify(value):
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug[:30].strip("-")


def unique_node_id(base):
    base = base or "node"
    if base == "main":
        base = "node"
    candidate, n = base, 2
    while os.path.exists(os.path.join(PROFILES_DIR, candidate)):
        suffix = f"-{n}"
        candidate = base[: 31 - len(suffix)].rstrip("-") + suffix
        n += 1
    return candidate


def detect_vpn_kind(file_storage):
    """wireguard or openvpn, judged by what is inside the file, not its name."""
    head = file_storage.stream.read(1024 * 1024)
    file_storage.stream.seek(0)
    if b"\x00" in head:
        return None, "The file is not a text configuration."
    text = head.decode("utf-8", errors="replace")
    lowered = text.lower()
    if "[interface]" in lowered and "[peer]" in lowered:
        return "wireguard", None
    if "remote " in lowered or "\nclient" in "\n" + lowered:
        return "openvpn", None
    return None, "This is not a WireGuard (.conf) or OpenVPN (.ovpn) configuration file."


def json_error(message, status=400):
    return jsonify({"error": message}), status


@app.route("/api/nodes", methods=["POST"])
@require_auth
def api_create_node():
    if not csrf_valid():
        return json_error("Your session expired. Reload the page and try again.")
    name = request.form.get("name", "").strip()
    uploaded = request.files.get("vpn_file")
    if not PROFILE_NAME_RE.fullmatch(name):
        return json_error("Give the exit node a short name (letters, numbers, spaces, dots, hyphens).")
    if not uploaded or not uploaded.filename:
        return json_error("Choose the WireGuard or OpenVPN file from your VPN provider.")
    if len(list_profiles()) >= MAX_EXIT_NODES - 1:
        return json_error("This bridge supports up to 23 additional exit nodes.")
    kind, problem = detect_vpn_kind(uploaded)
    if problem:
        return json_error(problem)

    vpn_user = request.form.get("vpn_user", "").strip()
    vpn_password = request.form.get("vpn_password", "").strip()
    authkey = request.form.get("ts_authkey", "").strip()
    for value in (vpn_user, vpn_password, authkey):
        if "\n" in value or "\r" in value:
            return json_error("Invalid value.")
    if authkey and not AUTHKEY_RE.fullmatch(authkey):
        return json_error("That does not look like a Tailscale auth key (it starts with tskey-).")
    if kind == "openvpn" and bool(vpn_user) != bool(vpn_password):
        return json_error("Enter both the OpenVPN username and password, or leave both empty.")

    profile_id = unique_node_id(slugify(name))
    hostname = f"vpn-{profile_id}"[:63].rstrip("-")
    directory = profile_path(profile_id)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass
    try:
        save_upload(uploaded, directory, "wireguard.conf" if kind == "wireguard" else "openvpn.ovpn")
        if vpn_user and vpn_password:
            save_private_file(os.path.join(directory, "vpn_user"), vpn_user)
            save_private_file(os.path.join(directory, "vpn_password"), vpn_password)
        if authkey:
            save_private_file(os.path.join(directory, "ts_authkey"), authkey)
        # profile.env goes last: the bridge starts a node as soon as it appears.
        save_private_file(
            os.path.join(directory, "profile.env"),
            f"ID={profile_id}\nNAME={name}\nVPN_TYPE={kind}\nTS_HOSTNAME={hostname}\nTS_EXTRA_ARGS=\n",
        )
    except OSError as exc:
        shutil.rmtree(directory, ignore_errors=True)
        return json_error(f"Could not save the exit node: {exc.strerror or exc}", 500)
    return jsonify({"id": profile_id, "name": name, "vpn_type": kind, "hostname": hostname}), 201


def set_node_enabled(profile_id, enabled):
    """Write ENABLED into profile.env. Returns False when the node does not exist."""
    directory = profile_path(profile_id)
    metadata_path = os.path.join(directory, "profile.env")
    lines = []
    if os.path.isfile(metadata_path):
        with open(metadata_path, "r", encoding="utf-8") as f:
            lines = [line for line in f.read().splitlines() if not line.startswith("ENABLED=")]
    elif profile_id == "main" and (files_present_state()["wireguard"] or files_present_state()["openvpn_conf"]):
        # The node configured through .env gets a profile.env only to remember
        # that it is switched off. It keeps its files, name and identity.
        lines = ["ID=main", "NAME=Main exit node", "LEGACY=1"]
    else:
        return False
    lines.append(f"ENABLED={'1' if enabled else '0'}")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    save_private_file(metadata_path, "\n".join(lines) + "\n")
    return True


@app.route("/api/nodes/<profile_id>/enabled", methods=["POST"])
@require_auth
def api_node_enabled(profile_id):
    if not csrf_valid():
        return json_error("Your session expired. Reload the page and try again.")
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get("enabled"), bool):
        return json_error("Send {\"enabled\": true} or {\"enabled\": false}.")
    if not PROFILE_ID_RE.fullmatch(profile_id):
        return json_error("Unknown exit node.", 404)
    try:
        found = set_node_enabled(profile_id, data["enabled"])
    except OSError as exc:
        return json_error(f"Could not save: {exc.strerror or exc}", 500)
    if not found:
        return json_error("Unknown exit node.", 404)
    return jsonify({"id": profile_id, "enabled": data["enabled"]})


@app.route("/api/nodes/<profile_id>/authkey", methods=["POST"])
@require_auth
def api_node_authkey(profile_id):
    if not csrf_valid():
        return json_error("Your session expired. Reload the page and try again.")
    if not PROFILE_ID_RE.fullmatch(profile_id):
        return json_error("Unknown exit node.", 404)
    directory = profile_path(profile_id)
    metadata_path = os.path.join(directory, "profile.env")
    if not os.path.isfile(metadata_path):
        return json_error("Unknown exit node.", 404)
    if _profile_value(metadata_path, "LEGACY") == "1":
        return json_error("This node signs in with TS_AUTHKEY in Settings.")
    authkey = ((request.get_json(silent=True) or {}).get("authkey") or "").strip()
    if not AUTHKEY_RE.fullmatch(authkey):
        return json_error("That does not look like a Tailscale auth key (it starts with tskey-).")
    save_private_file(os.path.join(directory, "ts_authkey"), authkey)
    return jsonify({"id": profile_id})


@app.route("/api/nodes/<profile_id>/qr.svg", methods=["GET"])
@require_auth
def api_node_qr(profile_id):
    """QR code of the sign-in link this node is waiting on, so a phone can open it."""
    if segno is None:
        abort(404)
    auth_url = ""
    for item in read_status().get("profiles", []):
        if isinstance(item, dict) and item.get("id") == profile_id:
            auth_url = str(item.get("auth_url") or "")
    # Only Tailscale sign-in links are ever encoded, never arbitrary text.
    if not AUTH_URL_RE.fullmatch(auth_url):
        abort(404)
    buffer = io.BytesIO()
    segno.make(auth_url, error="m").save(buffer, kind="svg", scale=6, border=2, dark="#1f1e1e", light="#ffffff", xmldecl=False)
    response = Response(buffer.getvalue(), mimetype="image/svg+xml")
    response.headers["Cache-Control"] = "no-store"
    return response


# --- tailnets of an exit node ---------------------------------------------------

def tailnet_dir(profile_id, tailnet_id=None):
    base = profile_path(profile_id)
    return base if tailnet_id in (None, "primary") else os.path.join(base, "tailnets", tailnet_id)


def node_exists(profile_id):
    if not PROFILE_ID_RE.fullmatch(profile_id):
        return False
    if os.path.isfile(os.path.join(profile_path(profile_id), "profile.env")):
        return True
    files = files_present_state()
    return profile_id == "main" and bool(files["wireguard"] or files["openvpn_conf"])


def tailnet_exists(profile_id, tailnet_id):
    if not node_exists(profile_id) or not PROFILE_ID_RE.fullmatch(tailnet_id):
        return False
    if tailnet_id == "primary":
        return True
    return os.path.isfile(os.path.join(tailnet_dir(profile_id, tailnet_id), "tailnet.env"))


def write_env_lines(path, updates):
    """Change KEY=value lines in a small env file and keep the others."""
    lines = []
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as f:
            lines = [line for line in f.read().splitlines() if line.partition("=")[0] not in updates]
    lines += [f"{key}={value}" for key, value in updates.items()]
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    save_private_file(path, "\n".join(lines) + "\n")


def unique_tailnet_id(profile_id, base):
    base = base or "tailnet"
    if base == "primary":
        base = "tailnet"
    candidate, n = base, 2
    while os.path.exists(os.path.join(profile_path(profile_id), "tailnets", candidate)):
        suffix = f"-{n}"
        candidate = base[: 31 - len(suffix)].rstrip("-") + suffix
        n += 1
    return candidate


@app.route("/api/nodes/<profile_id>/tailnets", methods=["POST"])
@require_auth
def api_create_tailnet(profile_id):
    """Add another tailnet to an exit node. It shares the node's VPN tunnel."""
    if not csrf_valid():
        return json_error("Your session expired. Reload the page and try again.")
    if not node_exists(profile_id):
        return json_error("Unknown exit node.", 404)
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    authkey = str(data.get("authkey") or "").strip()
    if not PROFILE_NAME_RE.fullmatch(name):
        return json_error("Give the tailnet a short name (letters, numbers, spaces, dots, hyphens).")
    if authkey and not AUTHKEY_RE.fullmatch(authkey):
        return json_error("That does not look like a Tailscale auth key (it starts with tskey-).")
    node = next((item for item in all_nodes() if item["id"] == profile_id), None)
    if node and len(node.get("tailnets", [])) >= MAX_TAILNETS:
        return json_error(f"An exit node can serve up to {MAX_TAILNETS} tailnets.")
    tailnet_id = unique_tailnet_id(profile_id, slugify(name))
    directory = tailnet_dir(profile_id, tailnet_id)
    hostname = (node or {}).get("ts_hostname") or f"vpn-{profile_id}"
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        if authkey:
            save_private_file(os.path.join(directory, "ts_authkey"), authkey)
        # tailnet.env goes last: the bridge starts a tailnet as soon as it appears.
        save_private_file(os.path.join(directory, "tailnet.env"), f"NAME={name}\nTS_HOSTNAME={hostname}\nENABLED=1\n")
    except OSError as exc:
        shutil.rmtree(directory, ignore_errors=True)
        return json_error(f"Could not save the tailnet: {exc.strerror or exc}", 500)
    return jsonify({"node": profile_id, "id": tailnet_id, "name": name, "hostname": hostname}), 201


@app.route("/api/nodes/<profile_id>/tailnets/<tailnet_id>/enabled", methods=["POST"])
@require_auth
def api_tailnet_enabled(profile_id, tailnet_id):
    if not csrf_valid():
        return json_error("Your session expired. Reload the page and try again.")
    data = request.get_json(silent=True) or {}
    if not isinstance(data.get("enabled"), bool):
        return json_error("Send {\"enabled\": true} or {\"enabled\": false}.")
    if not tailnet_exists(profile_id, tailnet_id):
        return json_error("Unknown tailnet.", 404)
    path = os.path.join(tailnet_dir(profile_id, tailnet_id), "tailnet-primary.env" if tailnet_id == "primary" else "tailnet.env")
    try:
        write_env_lines(path, {"ENABLED": "1" if data["enabled"] else "0"})
    except OSError as exc:
        return json_error(f"Could not save: {exc.strerror or exc}", 500)
    return jsonify({"node": profile_id, "id": tailnet_id, "enabled": data["enabled"]})


@app.route("/api/nodes/<profile_id>/tailnets/<tailnet_id>/authkey", methods=["POST"])
@require_auth
def api_tailnet_authkey(profile_id, tailnet_id):
    if not csrf_valid():
        return json_error("Your session expired. Reload the page and try again.")
    if not tailnet_exists(profile_id, tailnet_id):
        return json_error("Unknown tailnet.", 404)
    if tailnet_id == "primary" and (
        profile_id == "main"
        or _profile_value(os.path.join(profile_path(profile_id), "profile.env"), "LEGACY") == "1"
    ):
        return json_error("This node signs in with TS_AUTHKEY in Settings.")
    authkey = ((request.get_json(silent=True) or {}).get("authkey") or "").strip()
    if not AUTHKEY_RE.fullmatch(authkey):
        return json_error("That does not look like a Tailscale auth key (it starts with tskey-).")
    save_private_file(os.path.join(tailnet_dir(profile_id, tailnet_id), "ts_authkey"), authkey)
    return jsonify({"node": profile_id, "id": tailnet_id})


@app.route("/api/nodes/<profile_id>/tailnets/<tailnet_id>/rename", methods=["POST"])
@require_auth
def api_tailnet_rename(profile_id, tailnet_id):
    if not csrf_valid():
        return json_error("Your session expired. Reload the page and try again.")
    if not tailnet_exists(profile_id, tailnet_id):
        return json_error("Unknown tailnet.", 404)
    name = str((request.get_json(silent=True) or {}).get("name") or "").strip()
    if not PROFILE_NAME_RE.fullmatch(name):
        return json_error("Give the tailnet a short name (letters, numbers, spaces, dots, hyphens).")
    path = os.path.join(tailnet_dir(profile_id, tailnet_id), "tailnet-primary.env" if tailnet_id == "primary" else "tailnet.env")
    try:
        write_env_lines(path, {"NAME": name})
    except OSError as exc:
        return json_error(f"Could not save: {exc.strerror or exc}", 500)
    return jsonify({"node": profile_id, "id": tailnet_id, "name": name})


@app.route("/api/nodes/<profile_id>/tailnets/<tailnet_id>", methods=["DELETE"])
@require_auth
def api_tailnet_delete(profile_id, tailnet_id):
    """Remove an extra tailnet. The first one goes away with the exit node."""
    if not csrf_valid():
        return json_error("Your session expired. Reload the page and try again.")
    if tailnet_id == "primary":
        return json_error("The first tailnet goes away with the exit node. Switch it off instead.")
    if not tailnet_exists(profile_id, tailnet_id):
        return json_error("Unknown tailnet.", 404)
    shutil.rmtree(tailnet_dir(profile_id, tailnet_id), ignore_errors=True)
    for kind in ("usage", "recent"):
        try:
            os.remove(tailnet_stats_path(profile_id, tailnet_id, kind))
        except OSError:
            pass
    return jsonify({"node": profile_id, "id": tailnet_id})


@app.route("/api/nodes/<profile_id>/tailnets/<tailnet_id>/qr.svg", methods=["GET"])
@require_auth
def api_tailnet_qr(profile_id, tailnet_id):
    if segno is None or not tailnet_exists(profile_id, tailnet_id):
        abort(404)
    auth_url = ""
    for item in read_status().get("profiles", []):
        if isinstance(item, dict) and item.get("id") == profile_id:
            for tailnet in item.get("tailnets", []) or []:
                if isinstance(tailnet, dict) and tailnet.get("id") == tailnet_id:
                    auth_url = str(tailnet.get("auth_url") or "")
    if not AUTH_URL_RE.fullmatch(auth_url):
        abort(404)
    buffer = io.BytesIO()
    segno.make(auth_url, error="m").save(buffer, kind="svg", scale=6, border=2, dark="#1f1e1e", light="#ffffff", xmldecl=False)
    response = Response(buffer.getvalue(), mimetype="image/svg+xml")
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/updates", methods=["GET"])
@require_auth
def api_updates():
    return jsonify(read_update_state())


@app.route("/api/updates/check", methods=["POST"])
@require_auth
def api_updates_check():
    token = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
    if not token or not hmac.compare_digest(token, session.get("csrf", "")):
        abort(400, "Invalid CSRF token. Reload the page and try again.")
    try:
        request_data = write_update_request("check")
    except OSError:
        return jsonify({"error": "The Web UI cannot write to updater/state. Restart the updater so it can fix the directory permissions."}), 503
    return jsonify({"queued": True, "request_id": request_data["request_id"]}), 202


@app.route("/api/updates/install", methods=["POST"])
@require_auth
def api_updates_install():
    token = request.form.get("csrf_token", "") or request.headers.get("X-CSRF-Token", "")
    if not token or not hmac.compare_digest(token, session.get("csrf", "")):
        abort(400, "Invalid CSRF token. Reload the page and try again.")
    tag = request.form.get("tag", "").strip() or None
    if tag and not re.fullmatch(r"v?[0-9]+(?:\.[0-9]+){2}(?:[-.][0-9A-Za-z.-]+)?", tag):
        abort(400, "Invalid release tag.")
    try:
        request_data = write_update_request("install", tag=tag)
    except OSError:
        return jsonify({"error": "The Web UI cannot write to updater/state. Restart the updater so it can fix the directory permissions."}), 503
    return jsonify({"queued": True, "request_id": request_data["request_id"]}), 202


if __name__ == "__main__":
    port = int(os.environ.get("WEBUI_INTERNAL_PORT", "8080"))
    from waitress import serve

    serve(app, host="0.0.0.0", port=port)
