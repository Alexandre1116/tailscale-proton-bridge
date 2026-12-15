// Tailscale VPN Bridge - Web UI
// Tabs, live status, traffic path, uploads, setup wizard and update controls.

(function () {
  "use strict";

  var previousTraffic = null;
  var lastAnnouncedConnection = null;
  var statusRequestInFlight = false;

  function setText(id, value) {
    var el = document.getElementById(id);
    if (el) el.textContent = value;
  }

  function counterValue(value) {
    try {
      var parsed = BigInt(String(value));
      return parsed >= 0n ? parsed : 0n;
    } catch (error) {
      return 0n;
    }
  }

  function formatBytes(value) {
    if (value < 1024) return Math.round(value) + " B/s";
    if (value < 1024 * 1024) return (value / 1024).toFixed(1) + " KB/s";
    if (value < 1024 * 1024 * 1024) return (value / (1024 * 1024)).toFixed(1) + " MB/s";
    return (value / (1024 * 1024 * 1024)).toFixed(1) + " GB/s";
  }

  function formatPackets(value) {
    return new Intl.NumberFormat().format(value) + " packets";
  }

  function formatClientCount(value) {
    var count = Number(value);
    if (!Number.isSafeInteger(count) || count < 0) return "--";
    return new Intl.NumberFormat().format(count);
  }

  function resetClientCount(connected) {
    setText("exit-node-client-count", connected ? "--" : "0");
    setText("exit-node-client-detail", connected ? "Waiting for bridge telemetry" : "No active exit-node sessions");
  }

  function resetTraffic() {
    ["tailnet-rx-rate", "vpn-tx-rate", "vpn-rx-rate", "tailnet-tx-rate"].forEach(function (id) {
      setText(id, "--");
    });
    ["tailnet-rx-packets", "vpn-tx-packets", "vpn-rx-packets", "tailnet-tx-packets"].forEach(function (id) {
      setText(id, "-- packets");
    });
  }

  function updateTraffic(data, panel) {
    if (!data.connected || !data.traffic_updated) {
      previousTraffic = null;
      panel.classList.remove("flow-ingress", "flow-egress", "flow-return");
      resetTraffic();
      return;
    }
    var sampleTime = Date.parse(data.traffic_updated);
    if (!Number.isFinite(sampleTime)) {
      previousTraffic = null;
      panel.classList.remove("flow-ingress", "flow-egress", "flow-return");
      resetTraffic();
      return;
    }
    if (previousTraffic && sampleTime < previousTraffic.sampleTime) return;
    var hasNewSample = !previousTraffic || sampleTime > previousTraffic.sampleTime;
    var current = {
      tailscale_rx_bytes: counterValue(data.tailscale_rx_bytes),
      tailscale_tx_bytes: counterValue(data.tailscale_tx_bytes),
      tailscale_rx_packets: counterValue(data.tailscale_rx_packets),
      tailscale_tx_packets: counterValue(data.tailscale_tx_packets),
      vpn_rx_bytes: counterValue(data.vpn_rx_bytes),
      vpn_tx_bytes: counterValue(data.vpn_tx_bytes),
      vpn_rx_packets: counterValue(data.vpn_rx_packets),
      vpn_tx_packets: counterValue(data.vpn_tx_packets)
    };

    if (previousTraffic && !hasNewSample) {
      panel.classList.remove("flow-ingress", "flow-egress", "flow-return");
      var intervalSeconds = Number(panel.dataset.pollInterval) || 2;
      if (Date.now() - sampleTime > Math.max(intervalSeconds * 1000 + 2000, 2500)) {
        previousTraffic = null;
        resetTraffic();
      }
      return;
    }

    if (!previousTraffic) {
      previousTraffic = { sampleTime: sampleTime, values: current };
      resetTraffic();
      return;
    }

    var counterReset = Object.keys(current).some(function (key) {
      return current[key] < previousTraffic.values[key];
    });
    if (counterReset) {
      previousTraffic = { sampleTime: sampleTime, values: current };
      panel.classList.remove("flow-ingress", "flow-egress", "flow-return");
      resetTraffic();
      return;
    }

    var elapsed = Math.max((sampleTime - previousTraffic.sampleTime) / 1000, 0.25);

    function delta(key) {
      if (!hasNewSample) return 0n;
      return current[key] - previousTraffic.values[key];
    }

    setText("tailnet-rx-rate", formatBytes(Number(delta("tailscale_rx_bytes")) / elapsed));
    setText("tailnet-rx-packets", formatPackets(current.tailscale_rx_packets));
    setText("vpn-tx-rate", formatBytes(Number(delta("vpn_tx_bytes")) / elapsed));
    setText("vpn-tx-packets", formatPackets(current.vpn_tx_packets));
    setText("vpn-rx-rate", formatBytes(Number(delta("vpn_rx_bytes")) / elapsed));
    setText("vpn-rx-packets", formatPackets(current.vpn_rx_packets));
    setText("tailnet-tx-rate", formatBytes(Number(delta("tailscale_tx_bytes")) / elapsed));
    setText("tailnet-tx-packets", formatPackets(current.tailscale_tx_packets));

    panel.classList.remove("flow-ingress", "flow-egress", "flow-return");
    if (delta("tailscale_rx_packets") > 0n) panel.classList.add("flow-ingress");
    if (delta("vpn_tx_packets") > 0n) panel.classList.add("flow-egress");
    if (delta("vpn_rx_packets") > 0n || delta("tailscale_tx_packets") > 0n) panel.classList.add("flow-return");
    previousTraffic = { sampleTime: sampleTime, values: current };
  }

  function setPill(kind) {
    var pill = document.getElementById("status-pill");
    if (!pill) return;
    pill.classList.remove("ok", "pending", "off");
    pill.classList.add(kind);
  }

  function applyStatus(data) {
    var connected = !!data.connected;
    var panel = document.getElementById("schematic-panel");
    if (panel) panel.classList.toggle("connected", connected);
    if (panel) panel.classList.remove("stale");

    var stateEl = document.getElementById("tb-state");
    var protoEl = document.getElementById("tb-proto");
    if (stateEl) {
      stateEl.textContent = connected ? "Connected" : (data.auth_url ? "Needs approval" : "Disconnected");
    }
    setPill(connected ? "ok" : (data.auth_url ? "pending" : "off"));
    if (protoEl) protoEl.textContent = (data.vpn_mode || "-").toUpperCase();

    var connectionLabel = connected ? "Connected" : (data.auth_url ? "Waiting" : "Disconnected");
    setText("traffic-live-label", connectionLabel);
    if (connectionLabel !== lastAnnouncedConnection) {
      setText("connection-announcement", "Connection status: " + connectionLabel);
      lastAnnouncedConnection = connectionLabel;
    }

    var nodeIp = connected && data.tailscale_ip ? data.tailscale_ip : "not connected";
    setText("node-ip", nodeIp);
    setText("node-ip-mobile", nodeIp);

    setText("status-detail-text",
      data.last_updated ? ("Last checked: " + data.last_updated) : "No status data yet.");

    var hasClientCount = data.exit_node_clients !== null && data.exit_node_clients !== undefined;
    if (connected && hasClientCount && Number.isSafeInteger(Number(data.exit_node_clients)) && Number(data.exit_node_clients) >= 0) {
      setText("exit-node-client-count", formatClientCount(data.exit_node_clients));
      setText("exit-node-client-detail", "Active sessions observed by the bridge");
    } else {
      resetClientCount(connected);
    }

    var strip = document.getElementById("action-strip");
    var link = document.getElementById("action-strip-link");
    if (strip && link) {
      if (!connected && data.auth_url) {
        link.href = data.auth_url;
        strip.hidden = false;
      } else {
        strip.hidden = true;
      }
    }
    if (panel) updateTraffic(data, panel);
    applyProfileStatus(data);
  }

  function applyProfileStatus(data) {
    var rows = document.querySelectorAll("[data-profile-id]");
    if (!rows.length || !Array.isArray(data.profiles)) return;
    var byId = {};
    data.profiles.forEach(function (profile) { byId[profile.id] = profile; });
    rows.forEach(function (row) {
      var profile = byId[row.dataset.profileId];
      if (!profile) return;
      var state = row.querySelector(".runtime-state");
      var ip = row.querySelector(".runtime-ip");
      if (state) {
        state.textContent = profile.connected ? "Connected" : (profile.state || "Waiting");
        state.className = "runtime-state " + (profile.connected ? "state-ok" : "state-off");
      }
      if (ip) ip.textContent = profile.tailscale_ip || "not connected";
    });
  }

  function refreshStatus() {
    var el = document.getElementById("schematic-panel");
    if (!el) return;
    if (statusRequestInFlight) return;
    statusRequestInFlight = true;
    var controller = typeof AbortController === "function" ? new AbortController() : null;
    var timeoutId = setTimeout(function () {
      if (controller) controller.abort();
    }, 10000);
    var fetchOptions = { credentials: "same-origin" };
    if (controller) fetchOptions.signal = controller.signal;
    fetch(el.dataset.statusUrl, fetchOptions)
      .then(function (res) {
        if (!res.ok) throw new Error("status request failed");
        return res.json();
      })
      .then(applyStatus)
      .catch(function () {
        el.classList.remove("connected", "flow-ingress", "flow-egress", "flow-return");
        previousTraffic = null;
        setText("tb-state", "Unavailable");
        setText("traffic-live-label", "Unavailable");
        setText("node-ip", "not connected");
        setText("node-ip-mobile", "not connected");
        setText("status-detail-text", "Unable to read bridge status.");
        resetClientCount(true);
        setText("connection-announcement", "Connection status: unavailable");
        lastAnnouncedConnection = "Unavailable";
        resetTraffic();
        setPill("off");
        el.classList.add("stale");
        var strip = document.getElementById("action-strip");
        if (strip) strip.hidden = true;
      })
      .then(function () {
        clearTimeout(timeoutId);
        statusRequestInFlight = false;
      });
  }

  function initStatusPolling() {
    var panel = document.getElementById("schematic-panel");
    if (!panel) return;
    refreshStatus();
    var interval = Number(panel.dataset.pollInterval);
    if (!Number.isSafeInteger(interval) || interval < 1 || interval > 2147483) interval = 2;
    setInterval(refreshStatus, interval * 1000);
  }

  function initTabs() {
    var panels = document.querySelectorAll("[data-panel]");
    var links = document.querySelectorAll("#main-tabs a[data-tab]");
    if (!panels.length || !links.length) return;
    var names = Array.prototype.map.call(panels, function (p) { return p.dataset.panel; });
    function show(name) {
      if (names.indexOf(name) === -1) name = names[0];
      panels.forEach(function (p) { p.hidden = p.dataset.panel !== name; });
      links.forEach(function (a) { a.classList.toggle("active", a.dataset.tab === name); });
    }
    function fromHash() { show((window.location.hash || "").replace("#", "")); }
    window.addEventListener("hashchange", fromHash);
    fromHash();
  }

  function initVpnTypeToggle() {
    var radios = document.querySelectorAll('input[name="vpn_type"]');
    if (!radios.length) return;
    function apply() {
      var selected = document.querySelector('input[name="vpn_type"]:checked').value;
      document.querySelectorAll(".vpn-block").forEach(function (block) {
        var show = selected === "auto" || block.dataset.vpn === selected;
        block.classList.toggle("active", show);
      });
    }
    radios.forEach(function (r) { r.addEventListener("change", apply); });
    apply();
  }

  function initDropzones() {
    document.querySelectorAll(".dropzone").forEach(function (zone) {
      var input = zone.querySelector('input[type="file"]');
      var label = zone.querySelector(".dz-label");
      if (!input) return;

      function announce() {
        if (input.files && input.files.length) {
          label.textContent = "Selected: ";
          var filename = document.createElement("span");
          filename.className = "filename";
          filename.textContent = input.files[0].name;
          label.appendChild(filename);
        }
      }

      zone.addEventListener("click", function () { input.click(); });
      input.addEventListener("change", announce);

      ["dragenter", "dragover"].forEach(function (evt) {
        zone.addEventListener(evt, function (e) {
          e.preventDefault();
          zone.classList.add("dragover");
        });
      });
      ["dragleave", "drop"].forEach(function (evt) {
        zone.addEventListener(evt, function (e) {
          e.preventDefault();
          zone.classList.remove("dragover");
        });
      });
      zone.addEventListener("drop", function (e) {
        if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) {
          input.files = e.dataTransfer.files;
          announce();
        }
      });
    });
  }

  function initConfirmations() {
    document.querySelectorAll("[data-confirm]").forEach(function (form) {
      form.addEventListener("submit", function (event) {
        if (!window.confirm(form.dataset.confirm)) event.preventDefault();
      });
    });
  }

  function initMethodCards() {
    document.querySelectorAll(".method-card").forEach(function (card) {
      var input = card.querySelector("input");
      if (!input) return;
      function sync() {
        var group = card.closest("fieldset") || document;
        group.querySelectorAll(".method-card").forEach(function (c) { c.classList.remove("selected"); });
        if (input.checked) card.classList.add("selected");
      }
      card.addEventListener("click", function (e) {
        if (e.target !== input) input.checked = true;
        sync();
        input.dispatchEvent(new Event("change"));
      });
      input.addEventListener("change", sync);
      sync();
    });
  }

  function initWizard() {
    var wizard = document.getElementById("wizard");
    if (!wizard) return;

    var steps = Array.prototype.slice.call(wizard.querySelectorAll(".step-card"));
    var segs = Array.prototype.slice.call(wizard.querySelectorAll(".wizard-rail .seg"));
    var current = 0;

    function show(index) {
      steps.forEach(function (s, i) { s.classList.toggle("active", i === index); });
      segs.forEach(function (s, i) { s.classList.toggle("done", i <= index); });
      current = index;
      wizard.scrollIntoView({ block: "start", behavior: "smooth" });
    }

    wizard.querySelectorAll("[data-next]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        if (btn.dataset.validate) {
          var target = wizard.querySelector(btn.dataset.validate);
          if (target && !target.checkValidity()) {
            target.reportValidity();
            return;
          }
        }
        show(Math.min(current + 1, steps.length - 1));
      });
    });
    wizard.querySelectorAll("[data-prev]").forEach(function (btn) {
      btn.addEventListener("click", function () { show(Math.max(current - 1, 0)); });
    });

    // Switch between a Tailscale auth key and a login link.
    var methodRadios = wizard.querySelectorAll('input[name="ts_method"]');
    var authKeyBlock = wizard.querySelector('[data-ts-block="authkey"]');
    var authKeyInput = authKeyBlock ? authKeyBlock.querySelector('input[name="ts_authkey"]') : null;
    function syncMethod() {
      var val = wizard.querySelector('input[name="ts_method"]:checked');
      var isAuthKey = !!(val && val.value === "authkey");
      if (authKeyBlock) authKeyBlock.classList.toggle("active", isAuthKey);
      if (authKeyInput) authKeyInput.required = isAuthKey;
    }
    methodRadios.forEach(function (r) { r.addEventListener("change", syncMethod); });
    syncMethod();

    show(0);
  }

  function initUpdater() {
    var panel = document.getElementById("update-panel");
    var banner = document.getElementById("update-banner");
    var source = panel || banner;
    if (!source || !source.dataset.updateUrl) return;
    // The banner lives in the shared layout and is rendered before the page
    // builds its CSRF token on some pages, so take the token from whichever
    // element has one.
    var csrf = (panel && panel.dataset.csrfToken) || (banner && banner.dataset.csrfToken) || "";

    var requestInFlight = false;
    var currentTag = null;

    function setUpdateText(id, value) {
      var el = document.getElementById(id);
      if (el) el.textContent = value || "Not checked yet";
    }

    function render(data) {
      currentTag = data.latest_version || null;
      // Never offer an install without a known release tag (stale or unreadable state).
      var available = !!data.update_available && !!data.latest_version && data.status !== "error";
      var busy = data.status === "checking" || data.status === "installing" || data.status === "queued";
      var status = available ? "Update available" :
        data.status === "up_to_date" ? "Up to date" :
        data.status === "installing" ? "Installing" :
        data.status === "checking" ? "Checking" :
        data.status === "updated" ? "Updated" :
        data.status === "error" ? "Unavailable" : "Waiting";
      setUpdateText("update-current-version", data.current_version);
      setUpdateText("update-latest-version", data.latest_version);
      setUpdateText("update-last-checked", data.last_checked);
      setUpdateText("update-banner-version", data.latest_version);
      var badge = document.getElementById("update-status-badge");
      if (badge) {
        badge.textContent = status;
        badge.className = "chip " + (available ? "available" : (data.status === "error" ? "error" : ""));
      }
      var message = document.getElementById("update-message");
      if (message) {
        message.textContent = data.error || (available ? "A new release is ready to install." :
          data.status === "up_to_date" ? "You are on the latest release." :
          data.status === "installing" ? "Installing. The page reconnects when the new containers are up." :
          "The updater is " + status.toLowerCase() + ".");
      }
      // The install button exists only while a newer release exists.
      var install = document.getElementById("install-update");
      if (install) {
        install.hidden = !available && !busy;
        install.disabled = busy;
        install.textContent = data.status === "installing" ? "Installing..." : "Install available update";
      }
      var banner = document.getElementById("update-banner");
      var bannerInstall = document.getElementById("update-banner-install");
      if (banner) banner.hidden = !available;
      if (bannerInstall) bannerInstall.disabled = busy;
      var dot = document.getElementById("tab-update-dot");
      if (dot) dot.hidden = !available;
      var notes = document.getElementById("release-notes");
      if (notes) {
        notes.hidden = !data.release_url;
        if (data.release_url) notes.href = data.release_url;
      }
    }

    function refresh() {
      return fetch(source.dataset.updateUrl, { credentials: "same-origin" })
        .then(function (res) { if (!res.ok) throw new Error("update status request failed"); return res.json(); })
        .then(render)
        .catch(function () {
          var badge = document.getElementById("update-status-badge");
          if (badge) { badge.textContent = "Unavailable"; badge.className = "chip error"; }
        });
    }

    function queue(url, extra) {
      if (requestInFlight) return;
      requestInFlight = true;
      var body = new URLSearchParams();
      body.set("csrf_token", csrf);
      if (extra) Object.keys(extra).forEach(function (key) { body.set(key, extra[key]); });
      fetch(url, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/x-www-form-urlencoded" }, body: body.toString() })
        .then(function (res) {
          if (res.ok) return;
          return res.json().catch(function () { return {}; }).then(function (data) {
            var error = new Error("update request failed");
            error.updaterMessage = data.error;
            throw error;
          });
        })
        .then(refresh)
        .then(function () {
          window.setTimeout(refresh, 1000);
          window.setTimeout(refresh, 3000);
          window.setTimeout(refresh, 6000);
        })
        .catch(function (error) {
          var message = document.getElementById("update-message");
          if (message) message.textContent = (error && error.updaterMessage) || "Could not contact the updater.";
        })
        .then(function () { requestInFlight = false; });
    }

    var check = document.getElementById("check-updates");
    if (check) check.addEventListener("click", function () { queue(source.dataset.checkUrl); });
    var install = document.getElementById("install-update");
    if (install) install.addEventListener("click", function () { queue(source.dataset.installUrl, { tag: currentTag || "" }); });
    var bannerInstall = document.getElementById("update-banner-install");
    if (bannerInstall) bannerInstall.addEventListener("click", function () { queue(source.dataset.installUrl, { tag: currentTag || "" }); });
    refresh();
    window.setInterval(refresh, 300000);
  }

  document.addEventListener("DOMContentLoaded", function () {
    initTabs();
    initStatusPolling();
    initVpnTypeToggle();
    initDropzones();
    initConfirmations();
    initMethodCards();
    initWizard();
    initUpdater();
  });
})();
