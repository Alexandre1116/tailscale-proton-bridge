# Contributing

Thanks for wanting to help. Bug reports, questions, docs fixes and code are all welcome.

## Before you start

- **Question or not sure it is a bug?** Ask in [Discussions](https://github.com/Alexandre1116/tailscale-vpn-bridge/discussions) first.
- **Bug?** Open an [issue](https://github.com/Alexandre1116/tailscale-vpn-bridge/issues/new/choose) with the bug template. Read [Troubleshooting](README.md#troubleshooting) first, it covers the usual first-start problems.
- **Big change or new feature?** Open an issue before you write code, so we can agree on the idea. A small fix does not need one.

**Never paste auth keys, passwords, your `.env` or your VPN file** into an issue, a pull request or a log. Remove them first.

## What is where

| Path | What it is |
|---|---|
| `multi-entrypoint.sh` | The bridge supervisor. Runs one VPN tunnel and one `tailscaled` per exit node. |
| `entrypoint.sh`, `healthcheck.sh`, `lib/` | Single-node mode, health checks and VPN file helpers. |
| `webui/` | The Flask Web UI: `app.py`, `templates/`, `static/`. |
| `updater/` | The updater service. The only one with Docker socket access. |
| `webui-tailnet/` | Puts the Web UI on your tailnet. |
| `site/` | The website on GitHub Pages. Plain HTML and CSS, no build step. |
| `tests/` | The test suite. |

## Set up

You need Python 3.12 and, for shell changes, [ShellCheck](https://www.shellcheck.net/).

```bash
git clone https://github.com/Alexandre1116/tailscale-vpn-bridge.git
cd tailscale-vpn-bridge
python -m venv .venv && . .venv/bin/activate
python -m pip install -r webui/requirements-dev.txt pip-audit
```

## Check your change

These are the Python and shell checks CI runs. CI also builds the images for amd64 and arm64 and scans them with Trivy, which you do not need to run locally (`docker compose build` is enough to catch a broken Dockerfile). Run the checks below before you push.

```bash
pytest -q
shellcheck entrypoint.sh multi-entrypoint.sh healthcheck.sh lib/vpn-files.sh webui/entrypoint.sh webui/healthcheck.sh
pip-audit -r webui/requirements.txt
```

`pytest` does not need Docker or a Tailscale account. The tests under `tests/integration/` do, and they are skipped unless you set `TS_CLIENT_CONTAINER` and `TS_EXIT_NODE`.

If you change the Web UI JavaScript, run `node --check webui/static/app.js` too.

## Rules the tests enforce

- **No green in the stylesheet.** The Web UI uses warm grays and one blue accent, like the Tailscale console.
- **No VPN provider names in templates or CSS.** The UI works with any provider.
- **Keep old installs working.** `protonvpn.conf`, `PROTONVPN_USER` and `PROTONVPN_PASSWORD`, the `tailscale-bridge-data` and `tailscale-bridge-status` volumes, and the original `main` node must keep working after an update.

## The Web UI

- Anything that runs in the background, such as a button that starts a job, must say so at once: change its label, disable it, show a toast, and show a second toast with the result. Give up after about 30 seconds.
- Display units (speed, data) are saved per browser, in `localStorage`.
- Check your change in a browser at about 1440 px and 390 px wide, in light and dark mode.

## Pull requests

1. Fork the repo and branch from `main`.
2. Keep each pull request to one change.
3. Add or update a test when you fix a bug or add behaviour.
4. Run the checks above.
5. Explain **what** changed and **why**, and how you tested it. For anything that touches the network or the Docker setup, say which host and Docker version you used.

CI must pass before a merge. The `main` branch is released by tag: the updater installs the latest published release, so a merge alone does not reach anyone's install.

Do not edit `docker-compose.yml` for local needs. Local edits block the updater. Use `.env` settings instead, such as `BRIDGE_SECURITY_OPT`.

## Security

Do not report a vulnerability in a public issue. Use [private vulnerability reporting](https://github.com/Alexandre1116/tailscale-vpn-bridge/security/advisories/new) on GitHub.

## Code of conduct

Everyone taking part follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## License

By contributing you agree that your work is released under the [MIT License](LICENSE).
