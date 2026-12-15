#!/usr/bin/env python3
"""GitHub release watcher and controlled compose updater.

The service is deliberately separate from the Web UI. The UI can only place a
signed-in request in the shared state directory; this process owns the Docker
socket and performs updates only after validating the release tag and checking
for a clean Git worktree.
"""
import json
import os
import math
import re
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


WORKSPACE = os.environ.get("UPDATE_WORKSPACE", "/workspace")
STATE_PATH = os.environ.get("UPDATE_STATE_PATH", "/state/state.json")
REQUEST_PATH = os.environ.get("UPDATE_REQUEST_PATH", "/state/request.json")
REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "Alexandre1116/tailscale-vpn-bridge")
POLL_INTERVAL = max(int(os.environ.get("UPDATE_POLL_INTERVAL", "5")), 5)
# The Web UI runs unprivileged; it must read state.json and write request.json.
STATE_UID = int(os.environ.get("UPDATE_STATE_UID", "100"))
STATE_GID = int(os.environ.get("UPDATE_STATE_GID", "101"))
# The name predates the rename to Tailscale VPN Bridge. Keep it: an update is
# started by the OLD updater and collected by the NEW one, and they must agree
# on the helper container's name or the result of the update is never recorded.
UPDATE_HELPER = os.environ.get("UPDATE_HELPER_NAME", "protonvpn-tailscale-update-helper")
TAG_RE = re.compile(r"^v?[0-9]+(?:\.[0-9]+){2}(?:[-.][0-9A-Za-z.-]+)?$")
VERSION_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:-([0-9A-Za-z.-]+))?$")


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def read_dotenv():
    values = {}
    path = os.path.join(WORKSPACE, ".env")
    try:
        with open(path, "r", encoding="utf-8") as stream:
            for line in stream:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, value = line.split("=", 1)
                values[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        pass
    return values


def version_key(value):
    match = VERSION_RE.fullmatch(value or "")
    if not match:
        return None
    major, minor, patch, prerelease = match.groups()
    # A stable release is newer than any prerelease of the same version.
    pre_key = (1, "") if not prerelease else (0, prerelease)
    return (int(major), int(minor or 0), int(patch or 0), pre_key)


def fetch_latest_release():
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", REPOSITORY):
        raise RuntimeError("GITHUB_REPOSITORY must have the owner/name format")
    request = Request(
        f"https://api.github.com/repos/{REPOSITORY}/releases/latest",
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "tailscale-vpn-bridge-updater",
        },
    )
    try:
        with urlopen(request, timeout=15) as response:
            release = json.load(response)
    except (HTTPError, URLError, TimeoutError, json.JSONDecodeError, OSError) as exc:
        raise RuntimeError(f"GitHub check failed: {exc}") from exc
    tag = release.get("tag_name") if isinstance(release, dict) else None
    if not tag or not TAG_RE.fullmatch(tag):
        raise RuntimeError("GitHub returned an invalid release tag")
    return {
        "latest_version": tag,
        "latest_name": release.get("name") or tag,
        "release_url": release.get("html_url"),
        "published_at": release.get("published_at"),
    }


def default_state():
    env = read_dotenv()
    return {
        "current_version": env.get("APP_VERSION", os.environ.get("APP_VERSION", "v1.1.0")),
        "latest_version": None,
        "latest_name": None,
        "release_url": None,
        "published_at": None,
        "last_checked": None,
        "last_auto_check": None,
        "update_available": False,
        "status": "starting",
        "error": None,
        "last_update": None,
        "request_id": None,
        "progress": None,
        "stage": None,
        "target_version": None,
    }


def read_state():
    state = default_state()
    installed = state["current_version"]
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as stream:
            saved = json.load(stream)
        if isinstance(saved, dict):
            state.update(saved)
    except (OSError, json.JSONDecodeError, TypeError):
        pass
    # APP_VERSION is the installed release; a saved value goes stale after a
    # manual or partially failed update and would re-offer the same release.
    state["current_version"] = installed
    latest = version_key(state.get("latest_version"))
    current = version_key(installed)
    if latest is not None and current is not None:
        state["update_available"] = latest > current
        if state.get("status") in ("update_available", "up_to_date"):
            state["status"] = "update_available" if state["update_available"] else "up_to_date"
    return state


def prepare_state_dir():
    state_dir = os.path.dirname(STATE_PATH) or "."
    os.makedirs(state_dir, exist_ok=True)
    try:
        os.chown(state_dir, STATE_UID, STATE_GID)
        os.chmod(state_dir, 0o770)
    except (AttributeError, OSError) as exc:
        print(f"Warning: could not share {state_dir} with the Web UI: {exc}", flush=True)


def prepare_profiles_dir():
    """Let the Web UI user write what the setup wizard and Exit nodes tab save.

    Docker creates the bind-mounted folders as root, and a fresh clone has a
    root-owned .env. The Web UI runs unprivileged, so on a first run it could
    not save the VPN file or the settings. This service runs as root and has
    the project mounted, so it hands those paths over.
    """
    for parts, mode in ((("vpn", "profiles"), 0o755), (("vpn", "wireguard"), 0o755), (("vpn", "openvpn"), 0o755)):
        directory = os.path.join(WORKSPACE, *parts)
        if not os.path.isdir(directory):
            continue
        try:
            os.chown(directory, STATE_UID, STATE_GID)
            os.chmod(directory, mode)
        except (AttributeError, OSError) as exc:
            print(f"Warning: could not share {directory} with the Web UI: {exc}", flush=True)
    env_file = os.path.join(WORKSPACE, ".env")
    if os.path.isfile(env_file):
        try:
            os.chown(env_file, STATE_UID, STATE_GID)
            os.chmod(env_file, 0o600)
        except (AttributeError, OSError) as exc:
            print(f"Warning: could not share {env_file} with the Web UI: {exc}", flush=True)


def write_state(state):
    state_dir = os.path.dirname(STATE_PATH) or "."
    os.makedirs(state_dir, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".state.", dir=state_dir, text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(state, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        # mkstemp creates 0600 files, which the unprivileged Web UI cannot read.
        os.chmod(temp_path, 0o644)
        os.replace(temp_path, STATE_PATH)
    finally:
        if os.path.exists(temp_path):
            os.unlink(temp_path)


def check_release(state, auto_check=False):
    state["status"] = "checking"
    state["error"] = None
    write_state(state)
    try:
        release = fetch_latest_release()
        current = version_key(state.get("current_version"))
        latest = version_key(release["latest_version"])
        if current is None or latest is None:
            raise RuntimeError("Cannot compare the installed and released versions")
        state.update(release)
        state["last_checked"] = now_iso()
        state["update_available"] = latest > current
        state["status"] = "update_available" if state["update_available"] else "up_to_date"
        if auto_check:
            state["last_auto_check"] = datetime.now().astimezone().strftime("%Y-%m-%d")
        state["error"] = None
        write_state(state)
    except RuntimeError as exc:
        state["status"] = "error"
        state["error"] = str(exc)[:500]
        state["last_checked"] = now_iso()
        write_state(state)


def run(command):
    return subprocess.run(command, cwd=WORKSPACE, text=True, capture_output=True, timeout=1800)


def update_env_version(tag):
    path = os.path.join(WORKSPACE, ".env")
    try:
        with open(path, "r", encoding="utf-8") as stream:
            lines = stream.readlines()
    except OSError:
        lines = []
    replaced = False
    output = []
    for line in lines:
        if line.strip().startswith("APP_VERSION="):
            output.append(f"APP_VERSION={tag}\n")
            replaced = True
        else:
            output.append(line)
    if not replaced:
        output.append(f"APP_VERSION={tag}\n")
    with open(path, "w", encoding="utf-8") as stream:
        stream.writelines(output)


def install_release(state, requested_tag=None):
    tag = requested_tag or state.get("latest_version")
    if not tag or not TAG_RE.fullmatch(tag):
        raise RuntimeError("No valid release is available to install")
    latest = state.get("latest_version")
    if requested_tag and latest and requested_tag != latest:
        raise RuntimeError("The requested release is no longer the latest release")

    # Compose runs against the host Docker daemon, so bind mounts and build
    # contexts only resolve when the workspace path is the real host path.
    host_path = read_dotenv().get("UPDATE_HOST_PROJECT_PATH", "")
    if not host_path or host_path != WORKSPACE:
        raise RuntimeError(
            "Update blocked: set UPDATE_HOST_PROJECT_PATH in .env to the absolute "
            "project path on the Docker host, then recreate the updater"
        )

    if collect_update(state) == "running":
        raise RuntimeError("An update is already running")

    state["status"] = "installing"
    state["error"] = None
    state["progress"], state["stage"] = 5, "Downloading the release"
    state["target_version"] = tag
    write_state(state)
    status = run(["git", "status", "--porcelain"])
    if status.returncode != 0:
        raise RuntimeError(status.stderr.strip() or "Could not inspect the Git worktree")
    if status.stdout.strip():
        raise RuntimeError("Update blocked: the Git worktree contains local changes")

    for command in (
        ["git", "fetch", "--tags", "origin"],
        ["git", "rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}"],
        ["git", "checkout", "--force", f"tags/{tag}"],
    ):
        result = run(command)
        if result.returncode != 0:
            raise RuntimeError(result.stderr.strip() or f"Command failed: {' '.join(command)}")

    update_env_version(tag)
    state["progress"], state["stage"] = 20, "Building images"
    write_state(state)
    compose = [
        "docker", "compose", "--project-directory", WORKSPACE,
        "--env-file", os.path.join(WORKSPACE, ".env"),
        "-f", os.path.join(WORKSPACE, "docker-compose.yml"),
        "up", "-d", "--build", "vpn-tailscale-bridge", "webui-tailscale", "webui", "updater",
    ]
    # Compose recreates this container, which would kill a Compose process
    # running inside it and leave the stack stopped. Run it in a detached
    # helper outside the project; the next updater collects its result.
    helper = [
        "docker", "run", "--detach", "--name", UPDATE_HELPER,
        "--read-only", "--tmpfs", "/tmp", "--env", "DOCKER_CONFIG=/tmp/.docker",
        "--security-opt", "no-new-privileges:true",
        "--volume", f"{WORKSPACE}:{WORKSPACE}",
        "--volume", "/var/run/docker.sock:/var/run/docker.sock",
        "--workdir", WORKSPACE, own_image(),
    ] + compose
    result = run(helper)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or "Could not start the update helper")


def own_image():
    result = run(["docker", "inspect", "--format", "{{.Image}}", os.environ.get("HOSTNAME", "")])
    image = result.stdout.strip() if result.returncode == 0 else ""
    if not image:
        raise RuntimeError("Could not find the updater image to run the update helper")
    return image


def helper_progress(log_text):
    """Turn the update helper's Compose output into (percent, stage).

    The build has no known length, so its share (20 to 70 percent) is an
    estimate that slows down as steps finish. Restarting the three services is
    exact: each one reports Recreated and Started.
    """
    events = len(re.findall(r"^\s*Container \S+\s+(?:Recreated|Started)\s*$", log_text, re.M))
    if events or re.search(r"^\s*Container \S+\s+Recreate\s*$", log_text, re.M):
        return min(99, 70 + round(29 * min(events, 6) / 6)), "Restarting services"
    steps = len(re.findall(r"^#\d+ DONE", log_text, re.M))
    return 20 + round(50 * (1 - math.exp(-steps / 25))), "Building images"


def update_progress(state):
    """Refresh progress while the helper runs. Returns True if it changed."""
    result = run(["docker", "logs", UPDATE_HELPER])
    percent, stage = helper_progress((result.stdout or "") + (result.stderr or ""))
    # Never move backwards: logs are read in full each time.
    percent = max(percent, int(state.get("progress") or 0))
    if percent == state.get("progress") and stage == state.get("stage"):
        return False
    state["progress"], state["stage"] = percent, stage
    write_state(state)
    return True


def helper_state():
    """Return None without a helper container, else (running, exit_code)."""
    result = run(["docker", "inspect", "--format", "{{.State.Running}} {{.State.ExitCode}}", UPDATE_HELPER])
    if result.returncode != 0:
        return None
    running, _, code = result.stdout.strip().partition(" ")
    try:
        return running == "true", int(code)
    except ValueError:
        return running == "true", 1


def collect_update(state):
    """Record a finished helper's result.

    Returns None without a helper, "running" while it runs, else "collected".
    """
    helper = helper_state()
    if helper is None:
        return None
    running, exit_code = helper
    if running:
        return "running"
    if exit_code == 0:
        state["update_available"] = False
        state["status"] = "updated"
        state["last_update"] = now_iso()
        state["error"] = None
        state["progress"], state["stage"] = 100, "Done"
    else:
        logs = run(["docker", "logs", "--tail", "20", UPDATE_HELPER])
        output = (logs.stdout + logs.stderr).strip()
        state["status"] = "error"
        state["error"] = (output or f"Docker Compose update failed with exit code {exit_code}")[-500:]
        state["stage"] = "Failed"
    write_state(state)
    run(["docker", "rm", "--force", UPDATE_HELPER])
    return "collected"


def handle_request(state, request_data):
    request_id = request_data.get("request_id")
    if not request_id or request_id == state.get("request_id"):
        return
    action = request_data.get("action")
    state["request_id"] = request_id
    try:
        if action == "check":
            check_release(state)
        elif action == "install":
            if not state.get("latest_version"):
                check_release(state)
            install_release(state, request_data.get("tag"))
        else:
            raise RuntimeError("Unsupported updater request")
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        state["status"] = "error"
        state["error"] = str(exc)[:500]
        write_state(state)


def scheduled_check_due(state, env):
    if env.get("AUTO_UPDATE_ENABLED") != "1":
        return False
    hour = env.get("AUTO_UPDATE_HOUR", "03:00")
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", hour):
        return False
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    return datetime.now().astimezone().strftime("%H:%M") == hour and state.get("last_auto_check") != today


def main():
    prepare_state_dir()
    prepare_profiles_dir()
    state = read_state()
    write_state(state)
    # Populate the banner soon after startup; subsequent automatic checks are
    # daily. Skip it after an install so its updated/error result stays visible.
    if collect_update(state) is None:
        check_release(state)
    while True:
        state = read_state()
        if collect_update(state) == "running":
            state = read_state()
            update_progress(state)
            # Short sleep so the progress in the Web UI keeps moving.
            time.sleep(2)
            continue
        state = read_state()
        try:
            with open(REQUEST_PATH, "r", encoding="utf-8") as stream:
                request_data = json.load(stream)
            if isinstance(request_data, dict):
                handle_request(state, request_data)
        except (OSError, json.JSONDecodeError, TypeError):
            pass

        state = read_state()
        if scheduled_check_due(state, read_dotenv()):
            check_release(state, auto_check=True)
            state = read_state()
            if state.get("update_available"):
                try:
                    install_release(state)
                except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
                    state["status"] = "error"
                    state["error"] = str(exc)[:500]
                    write_state(state)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
