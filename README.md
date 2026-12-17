<div align="center">

<img src="docs/media/logo.svg" alt="Tailscale VPN Bridge" width="112" height="112">

# Tailscale VPN Bridge

**Route your private Tailscale traffic through any WireGuard or OpenVPN provider, using one Docker container per exit node.**

<a href="https://alexandre1116.github.io/tailscale-vpn-bridge/">Website</a> &middot; <a href="https://github.com/Alexandre1116/tailscale-vpn-bridge/releases/latest">Releases</a> &middot; <a href="#quick-start-cli-wizard">Quick start</a> &middot; <a href="#web-ui-dashboard">Web UI</a> &middot; <a href="README.pt.md">Português</a>

<a href="https://buymeacoffee.com/alexandre1116"><img src="https://img.shields.io/badge/Buy%20Me%20a%20Coffee-ffdd00?style=for-the-badge&logo=buy-me-a-coffee&logoColor=black" alt="Buy Me a Coffee"></a>

[![Docker Build](https://img.shields.io/badge/docker-ready-blue.svg?logo=docker)](https://www.docker.com/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Tailscale](https://img.shields.io/badge/Tailscale-Exit_Node-informational?logo=tailscale)](https://tailscale.com)
[![VPN](https://img.shields.io/badge/VPN-WireGuard_%2F_OpenVPN-informational)](#)
[![Multi-Arch](https://img.shields.io/badge/arch-amd64%20%7C%20arm64-brightgreen)](#)

</div>

Tailscale VPN Bridge turns a WireGuard <code>.conf</code> or an OpenVPN <code>.ovpn</code> file into a Tailscale exit node. You add nodes from a Web UI with a guided setup, switch each one on or off, and watch live traffic. Any device on your tailnet can then use the node, and its internet traffic leaves through your VPN provider.

Each exit node is its own Tailscale device with its own IP, and so is the Web UI. Works with Proton VPN, Mullvad, NordVPN, IVPN, Windscribe or your own server.

Current release: [`v1.1.0`](https://github.com/Alexandre1116/tailscale-vpn-bridge/releases/tag/v1.1.0)

```mermaid
graph LR
    subgraph Tailnet ["Your Tailscale Network (Tailnet)"]
        A[📱 Phone] -->|Encrypted Tailscale Mesh| C[🐳 Docker Bridge Exit Node]
        B[💻 Laptop] -->|Encrypted Tailscale Mesh| C
    end

    subgraph DockerBridge ["Container Security Layer"]
        C -->|iptables NAT & Kill Switch| D[🔒 WireGuard / OpenVPN]
    end

    subgraph VPNNetwork ["VPN provider"]
        D -->|Encrypted Tunnel| E[🌍 VPN server]
    end

        E -->|Public IP of the VPN| F[🌐 Public Internet]
```

---

## See it before you install it

A 2-minute tour of the first setup on a clean install: sign in, the four-step wizard, your first exit node, adding a second one with a QR code, and the Settings. It plays right here. Click a picture to open the full-quality video.

<table>
  <tr>
    <td align="center"><a href="docs/media/first-setup-light.mp4"><img src="docs/media/first-setup-light.gif" alt="Light mode: first setup" width="440"></a><br><sub>Light mode</sub></td>
    <td align="center"><a href="docs/media/first-setup-dark.mp4"><img src="docs/media/first-setup-dark.gif" alt="Dark mode: first setup" width="440"></a><br><sub>Dark mode</sub></td>
  </tr>
</table>

The Web UI follows your system's light or dark setting.

---

## Upgrading from v0.2.x (formerly "Tailscale Proton Bridge")

v1.0.0 renamed the project to **Tailscale VPN Bridge** and added a sign-in page and a new Web UI. Existing installs upgrade in place, by the Web UI updater or by hand, and keep working with no manual steps:

- Your `.env`, VPN files, credentials, profiles and Tailscale identity (the `tailscale-bridge-data` volume) are not touched.
- `protonvpn.conf`, `protonvpn.ovpn`, `PROTONVPN_USER` and `PROTONVPN_PASSWORD` (and the `*_FILE` variants) still work. New installs use `vpn.conf`, `vpn.ovpn`, `VPN_USER` and `VPN_PASSWORD`. Any other `*.conf` or `*.ovpn` file in the VPN folders is picked up too.
- A device without `TS_HOSTNAME` in `.env` keeps its current tailnet name.
- The browser login prompt is replaced by a sign-in page. Credentials are the same `WEBUI_USERNAME` and `WEBUI_PASSWORD`. Scripts can still use HTTP Basic auth against the `/api/` endpoints.
- Container names change to `tailscale-vpn-bridge`, `tailscale-vpn-webui` and `tailscale-vpn-updater`. If you reference the old names (monitoring, scripts), update them.
- If you use the Web UI to save settings, the daily-update schedule now has its own form on the Updates tab.


## How it differs from Gluetun

[Gluetun](https://github.com/qdm12/gluetun) is an excellent VPN client container with built-in support for many providers, and the usual way to put other containers behind a VPN. Tailscale VPN Bridge solves a different problem: it makes the VPN show up as a **Tailscale exit node**, so your phone or laptop can pick it from the Tailscale app.

| | Tailscale VPN Bridge | Gluetun |
|---|---|---|
| Main use | Exit nodes for your tailnet | Put containers behind a VPN |
| Tailscale | Built in, one device per node | You add and wire it yourself |
| VPN config | Upload your own `.conf` or `.ovpn` | Pick a provider and server from a list |
| Several nodes | Yes, each with its own switch | One container per tunnel |
| Web UI | Setup, live traffic, updates | Control server (API) |

Use Gluetun if you want to route containers through a provider on the same host. Use this project if you want to choose a country from the Tailscale app on any device.

---

## Features

- **WireGuard & OpenVPN Support**: Optimized for WireGuard (faster speed, minimal CPU usage) with full OpenVPN fallback.
- **Any provider**: any WireGuard `.conf` or OpenVPN `.ovpn` file works. Proton VPN Free is still supported.
- **Forwarding kill switch**: Drops forwarded traffic unless it uses the VPN interface. Validate DNS and IPv6 behaviour on the client you use.
- **Non-Privileged Container**: Operates without `privileged: true`, using only minimum Linux capabilities (`NET_ADMIN`, `NET_RAW`).
- **Interactive Web UI**: Modern web dashboard with drag-and-drop file upload, setup wizard, and real-time status monitoring.
- **Interactive Setup CLI**: Guided terminal wizard (`python setup.py`) to configure your environment in seconds.
- **Multi-Architecture**: Out-of-the-box support for `amd64` (x86_64 PCs & servers) and `arm64` (Raspberry Pi 4/5, Synology NAS, Apple Silicon).
- **Native Healthchecks**: Docker health checks monitoring Tailscale daemon and VPN interface connectivity.

This beta is intended for validation on the compatibility targets below. Test
the VPN-down fail-closed behaviour before using the bridge for production
traffic.

---

## Prerequisites

1. **A VPN account** that gives you a WireGuard or OpenVPN configuration file.
2. **Tailscale Account** with access to the Tailscale admin console.
3. **Docker & Docker Compose** installed on your host (Linux PC, Server, Synology/QNAP NAS, or Raspberry Pi).

---

## Quick Start (CLI Wizard)

An interactive Python setup script is included to automatically create directories, configure `.env`, and start the containers:

```bash
python setup.py
```

Follow the prompts on your terminal. If you prefer manual setup, follow the guide below.

---

## Manual Step-by-Step Setup

### Step 1: Clone Repository & Prepare Directories

```bash
git clone https://github.com/Alexandre1116/tailscale-vpn-bridge.git
cd tailscale-vpn-bridge
```

The directories `./vpn/wireguard` and `./vpn/openvpn` are pre-tracked in Git.

---

### Step 2: Download your VPN configuration

#### Option A: WireGuard (Recommended)
1. Sign in to [account.protonvpn.com](https://account.protonvpn.com).
2. Go to **Downloads** -> **WireGuard configuration**.
3. Choose a configuration name, select platform **Linux**, enable **VPN Accelerator**, and pick a server (e.g. Free server).
4. Click **Create** and **Download** the `.conf` file.
5. Save or rename the downloaded file to:
   ```
   ./vpn/wireguard/vpn.conf
   ```

#### Option B: OpenVPN (Alternative)
1. In [account.protonvpn.com](https://account.protonvpn.com), go to **Downloads** -> **OpenVPN configuration files**.
2. Select **Linux**, **UDP**, and download a server profile.
3. Save or rename it to:
   ```
   ./vpn/openvpn/vpn.ovpn
   ```
4. On the same downloads page, copy your **OpenVPN / IKEv2 username and password** (these are different from your regular login credentials). Either:
   - Put them in `.env` (`VPN_USER` and `VPN_PASSWORD`), **OR**
   - Save them to `./vpn/openvpn/credentials.txt` (username on line 1, password on line 2).

---

### Step 3: Configure `.env`

Copy the template file:
```bash
cp .env.example .env
```

Edit `.env` with your settings:
- **`TS_AUTHKEY`**: Generated in Tailscale Admin Console (**Settings -> Keys -> Generate Auth Key**). For a long-lived bridge, use a reusable, pre-authorized key. Leave blank to authenticate via the login URL shown in the logs and Web UI.
- **`VPN_TYPE`**: `wireguard`, `openvpn`, or `auto` (auto-detects configuration file).
- **`TS_HOSTNAME`**: Name for your device on your Tailnet (default: `tailscale-vpn-bridge`).
- **`WEBUI_USERNAME`** & **`WEBUI_PASSWORD`**: Required credentials for the Web UI. The Web UI refuses to start with an empty password.

---

### Step 4: Launch the containers

```bash
docker compose up -d
```

This downloads the prebuilt images (amd64 and arm64) from GitHub Container Registry, so nothing is compiled on your machine. To build them from the source instead, for example after editing the code, use `docker compose up -d --build`.

View live container logs:
```bash
docker compose logs -f
```

---

### Step 5: Approve Exit Node in Tailscale

Tailscale requires manual admin approval for nodes advertising as exit nodes:

1. Open your [Tailscale Admin Console](https://login.tailscale.com/admin/machines).
2. Find your node (e.g., `tailscale-vpn-bridge`).
3. Click the **three dots (...)** next to the machine and choose **Edit route settings**.
4. Check **Use as exit node** and click **Save**.

Your VPN exit node is now live!

---

## Web UI Dashboard

A lightweight web dashboard is available at the configured bind address and
port, for example `http://<host-ip>:8080`:

1. **Authentication**: Uses HTTP Basic Auth (`WEBUI_USERNAME` and `WEBUI_PASSWORD`). `WEBUI_PASSWORD` must be set before starting the Web UI.
2. **First Run Wizard**: Automatically launches a 4-step wizard with drag-and-drop file upload for `.conf` or `.ovpn` files.
3. **Manual Login Link**: If no `TS_AUTHKEY` is provided, a clickable login link appears dynamically in the header.
4. **Apply Changes**: Because the Web UI does not access the Docker socket for security reasons, apply saved modifications by recreating both services:
   ```bash
   docker compose up -d --build vpn-tailscale-bridge webui
   ```

### Multiple exit nodes and locations

The Web UI can create multiple VPN profiles in the same bridge. Each profile has its own VPN file, Tailscale identity, hostname, VPN interface, and routing table. After restarting the bridge, the profiles appear in Tailscale as separate exit nodes. Users select the desired location in their Tailscale client.

Use **Add profile**, upload the WireGuard or OpenVPN file, and provide a reusable Tailscale auth key. Apply the change with:

```bash
docker compose up -d --build vpn-tailscale-bridge webui
```

Profiles are stored under `./vpn/profiles/<id>/`. Each profile is a separate Tailscale device and counts toward the tailnet device limit. Multi-profile mode is enabled by default. Set `MULTI_PROFILE_ENABLED=0` to keep using the legacy single-profile configuration.

When at least one valid profile exists, the legacy files under `./vpn/wireguard`, `./vpn/openvpn`, and the legacy VPN values in `.env` are ignored by the bridge.
The dashboard also shows the number of devices with active forwarded sessions through the exit node. This count comes from the bridge's connection tracking table, so it represents devices observed recently by the data plane, not every device that has selected the exit node while idle.
5. **Updates**: The dashboard reads the latest stable GitHub release, shows an alert when one is available, and offers one-click installation. Enable automatic updates and choose a local host time for the daily check. The updater installs the release and rebuilds the application services.

### Updater setup

The updater runs as a separate service. Only it has access to the Docker socket,
while the Web UI communicates through `./updater/state`. On Linux or Synology,
set the absolute project path in `.env` so Docker Compose can resolve build and
bind-mount paths from the updater container:

```dotenv
APP_VERSION=v1.1.0
GITHUB_REPOSITORY=Alexandre1116/tailscale-vpn-bridge
AUTO_UPDATE_ENABLED=0
AUTO_UPDATE_HOUR=03:00
UPDATE_HOST_PROJECT_PATH=/volume1/docker/tailscale-vpn-bridge
```

Start all services with `docker compose up -d --build`. With automatic updates
disabled, use **Check now** and **Install available update** in the dashboard.
The updater refuses to install over local Git changes, and refuses to run when
`UPDATE_HOST_PROJECT_PATH` is empty or differs from the mounted path.

### Docker inside an LXC container (Proxmox)

If the bridge fails to start under Docker-in-LXC because of AppArmor, set
`BRIDGE_SECURITY_OPT=apparmor=unconfined` in `.env` instead of editing
`docker-compose.yml`. Local edits block the updater.

Inside an LXC, `/proc/sys` is read-only for containers and some kernel
resources are restricted, so tailscaled logs warnings that need no action:
`failed to enable src_valid_mark` (Compose's `sysctls:` already set the value),
`failed to force-set UDP ... buffer size` (affects throughput only), and
`peerapi ... bind: cannot assign requested address` (IPv6 is disabled by
design). They are not tunnel failures.

### DNS and health probe resilience

In single-profile mode the bridge writes the VPN tunnel's DNS servers and
fallback resolvers (`DNS_FALLBACK_SERVERS`, default `1.1.1.1 9.9.9.9`, an
empty value disables them) into the container's `/etc/resolv.conf` (max
three nameservers; musl and c-ares ignore more). In OpenVPN mode the
fallbacks are appended to the resolvers already configured. Alpine's musl
resolver queries all listed servers in parallel, so a fallback answers as
soon as the tunnel's resolver stops replying. Those fallbacks only ever
carry the bridge's own lookups (health checks, tailscale's control-plane
names) and still leave through the VPN tunnel; Cloudflare and Quad9 do see
those lookups, so set `DNS_FALLBACK_SERVERS` to your own resolvers or an
empty value to opt out. Your Tailnet devices use whichever resolver they
configure. The fallbacks exist because a VPN DNS outage would otherwise
fail the bridge's own probes and restart the container in a loop. Health
probes try every URL in `VPN_HEALTHCHECK_URLS` (your `VPN_HEALTHCHECK_URL`
plus `checkip.amazonaws.com` and `ifconfig.me` by default; setting the list
replaces it entirely) before counting one failure, splitting
`HEALTHCHECK_BUDGET_SECONDS` (default 18s) across the URLs so neither the
monitor loop nor the Docker healthcheck (20s timeout) stalls on dead
endpoints. In multi-profile mode each profile's tunnel is verified instead
by probing through the profile's own interface.

### Direct Tailscale connections

By default (`TS_DIRECT_UNDERLAY=1`), only tailscaled's own WireGuard UDP port
(`TS_PORT`, default `41641`) leaves through the local network. Exit node
traffic, DNS, the control plane and DERP still go through the VPN. Without
this, the provider's NAT forces every peer onto a DERP relay. Peers can see your
real public IP as a Tailscale endpoint; set `TS_DIRECT_UNDERLAY=0` if you
prefer to keep everything inside the tunnel.

---

## How to Use on Your Devices

1. Open the **Tailscale** client on your smartphone, tablet, or laptop.
2. Connect to your Tailnet.
3. Select **Exit Node** and choose `tailscale-vpn-bridge`.
4. Check [ipinfo.io](https://ipinfo.io) or [dnsleaktest.com](https://dnsleaktest.com) to confirm your public IP and DNS reflect your chosen VPN server.

---

## Troubleshooting

Start with `docker compose ps` and `docker compose logs --tail 80 <service>`. Never paste auth keys, passwords or your `.env` when asking for help.

| What you see | Why, and what to do |
|---|---|
| The Web UI container keeps restarting with `WEBUI_PASSWORD must be set` | The Web UI refuses to start without a password. Set `WEBUI_PASSWORD` in `.env`, then run `docker compose up -d`. |
| The bridge fails to start in a Proxmox LXC | Set `BRIDGE_SECURITY_OPT=apparmor=unconfined` in `.env`, then `docker compose up -d`. Do not edit `docker-compose.yml`, the updater refuses to install over local changes. The LXC also needs `/dev/net/tun` ([details](#docker-inside-an-lxc-container-proxmox)). |
| `tailscaled` logs `src_valid_mark`, `UDP buffer size` or `peerapi ... bind` warnings inside an LXC | They need no action. They are limits of the container, not tunnel failures. |
| A node shows "Needs sign-in" | Open the sign-in link next to the node. For a long-lived node use a reusable, pre-authorized auth key. |
| Update blocked: "the Git worktree contains local changes" | You edited a tracked file or the project folder has changes. Put your settings in `.env` and `vpn/`, or run `git status` and undo the change. |
| The updater says `UPDATE_HOST_PROJECT_PATH` is empty or wrong | Set it to the absolute path of the project on the host, the same path that is mounted into the updater. |
| The Web UI is not reachable from another device | Check `WEBUI_PORT`, `WEBUI_ACCESS_MODE` and `WEBUI_ALLOWED_CIDRS` in `.env`. The Web UI changes your VPN files, so do not publish its port to the Internet. Use its own tailnet address instead. |
| Traffic stops when the VPN drops | That is the kill switch working. Forwarded traffic only leaves through the VPN interface. |
| Docker Desktop on Windows or macOS | The exit node needs the TUN device and Linux host networking. Use a Linux host or VM. |

Still stuck? [Open a discussion](https://github.com/Alexandre1116/tailscale-vpn-bridge/discussions) for help, or an [issue](https://github.com/Alexandre1116/tailscale-vpn-bridge/issues/new/choose) for a bug.

---

## Security & Architecture Details

- **Minimal Privileges**: Runs with specific Linux capabilities (`NET_ADMIN` and `NET_RAW`) and `/dev/net/tun` rather than full `privileged: true`.
- **Forwarding kill switch**:
  - `iptables -P FORWARD DROP`: Default policy drops all routed packets. Packets are forwarded strictly through the VPN interface (`wgvpn` / `tun0`).
  - Container-level IPv6 disabling and `ip6tables -P FORWARD DROP` protect forwarded traffic. Validate DNS and IPv6 behaviour on the client you use.
- **Docker DNS Compatibility**: Transparently manages `/etc/resolv.conf` to avoid `openresolv` bind-mount collisions common in Docker environments.
- **Auto-Healing**: Monitors Tailscale, the VPN interface, and a real HTTPS request through the VPN. After consecutive failures, the container exits and Docker restarts it (`restart: unless-stopped`).
- **Image Scanning**: CI scans both images with Trivy. Critical findings fail the build; high-severity findings from upstream images remain visible in the scan output for review.

---

### Web UI transport and access

Configure these variables in `.env` before starting the containers:

```dotenv
WEBUI_USERNAME=admin
WEBUI_PASSWORD=choose-a-strong-password
WEBUI_PROTOCOL=http
WEBUI_ACCESS_MODE=all
WEBUI_BIND_ADDRESS=0.0.0.0
```

For HTTPS, put the certificate and key at `webui/certs/fullchain.pem` and
`webui/certs/privkey.pem`, then set `WEBUI_PROTOCOL=https`. The certificate
must match the hostname or IP used by the browser. A self-signed certificate
will show a browser warning and is not suitable for a public deployment.
The mounted certificate files must be readable by the Web UI container user (UID 1000).

To restrict the published port to the Tailnet, set `WEBUI_ACCESS_MODE=tailnet`
and use the host's Tailscale IPv4 address:

```dotenv
WEBUI_ACCESS_MODE=tailnet
WEBUI_BIND_ADDRESS=100.101.102.103
```

For bridge credentials, create files under `secrets/` with permissions that
allow only the container user that needs them to read them, and use the file
variables instead of putting values in `.env`:

```dotenv
TS_AUTHKEY_FILE=/run/secrets/ts_authkey
VPN_USER_FILE=/run/secrets/vpn_user
VPN_PASSWORD_FILE=/run/secrets/vpn_password
WEBUI_PASSWORD_FILE=/run/secrets/webui_password
```

The bridge runs as root inside its container and can read its mounted secret
files. The Web UI runs as UID 1000, so `webui_password` must be readable by
that UID. Never commit the `secrets/` directory contents.

The `tailnet` mode also allows the usual Tailscale IPv4 and IPv6 ranges. Binding
to a specific Tailscale IP is the stronger restriction. The Web UI writes VPN
credentials and `.env`, so do not publish this port directly to the Internet.

### Compatibility matrix

| Platform | Status | Notes |
|---|---|---|
| Debian/Ubuntu Linux with Docker Engine | Supported | Requires `/dev/net/tun`, IPv4/IPv6 forwarding, and network permissions. |
| Synology DSM 7.x with Container Manager | Supported with validation | Confirm `/dev/net/tun`, the available iptables backend, and the NAS architecture. |
| Raspberry Pi 4/5, 64-bit Raspberry Pi OS | Supported | CI covers `arm64`; test OpenVPN performance on the target model. |
| Docker Desktop on Windows/macOS | Bridge not supported | The UI may build, but the exit node needs the TUN device and Linux host networking. |

The integration test needs a second container running Tailscale. See
`tests/integration/test_exit_node.py` and set `TS_CLIENT_CONTAINER` and
`TS_EXIT_NODE` before running it.

The local checks are:

```bash
python -m pip install -r webui/requirements-dev.txt pip-audit
pytest -q
shellcheck entrypoint.sh healthcheck.sh webui/entrypoint.sh webui/healthcheck.sh
pip-audit -r webui/requirements.txt
```

## License

This project is open-source software licensed under the [MIT License](LICENSE).
