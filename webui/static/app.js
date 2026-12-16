// Tailscale VPN Bridge - Web UI
// Tabs, live status, traffic path, uploads, setup wizard and update controls.

(function () {
  "use strict";

  var lastAnnouncedConnection = null;
  var statusRequestInFlight = false;
  var chart = null;

  function setText(id, value) {
    var el = document.getElementById(id);
    if (el) el.textContent = value;
  }

  function csrfToken() {
    var el = document.querySelector("[data-csrf-token]");
    return el ? el.dataset.csrfToken : "";
  }

  // Speeds are in bytes per second, like the data totals, so the two compare.
  function axisRate(value) {
    var text = formatRate(value);
    return text.replace(".0 ", " ");
  }

  // Display units are a per-browser choice: speed in bytes or bits, totals in auto/MB/GB.
  var units = { speed: "bytes", data: "auto" };
  try {
    var savedUnits = JSON.parse(localStorage.getItem("display-units") || "{}");
    if (savedUnits.speed === "bits" || savedUnits.speed === "bytes") units.speed = savedUnits.speed;
    if (["auto", "mb", "gb"].indexOf(savedUnits.data) !== -1) units.data = savedUnits.data;
  } catch (e) { /* storage unavailable or damaged: keep the defaults */ }

  function formatRate(value) {
    if (!isFinite(value) || value < 0) value = 0;
    if (units.speed === "bits") {
      var bits = value * 8;
      if (bits < 1000) return Math.round(bits) + " bps";
      if (bits < 1e6) return (bits / 1e3).toFixed(1) + " Kbps";
      if (bits < 1e9) return (bits / 1e6).toFixed(1) + " Mbps";
      return (bits / 1e9).toFixed(2) + " Gbps";
    }
    if (value < 1024) return Math.round(value) + " B/s";
    if (value < 1024 * 1024) return (value / 1024).toFixed(1) + " KB/s";
    if (value < 1024 * 1024 * 1024) return (value / (1024 * 1024)).toFixed(1) + " MB/s";
    return (value / (1024 * 1024 * 1024)).toFixed(2) + " GB/s";
  }

  function formatData(value) {
    var n = Number(value);
    if (!isFinite(n) || n < 0) n = 0;
    if (units.data === "mb") return (n / 1e6).toFixed(n < 1e8 ? 1 : 0) + " MB";
    if (units.data === "gb") return (n / 1e9).toFixed(n < 1e10 ? 2 : 1) + " GB";
    if (n < 1000 * 1000) return (n / 1000).toFixed(0) + " KB";
    if (n < 1000 * 1000 * 1000) return (n / 1e6).toFixed(1) + " MB";
    if (n < 1000 * 1000 * 1000 * 1000) return (n / 1e9).toFixed(2) + " GB";
    return (n / 1e12).toFixed(2) + " TB";
  }

  function formatClientCount(value) {
    var count = Number(value);
    if (!Number.isSafeInteger(count) || count < 0) return "--";
    return new Intl.NumberFormat().format(count);
  }

  function resetClientCount(connected) {
    setText("exit-node-client-count", connected ? "--" : "0");
    setText("exit-node-client-detail", connected ? "Waiting for bridge telemetry" : "No active sessions");
  }

  // ---- live chart -----------------------------------------------------------
  // A small canvas line chart. No library: the page's CSP only allows its own
  // scripts, and a chart this simple is not worth a dependency.
  function cssVar(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }

  function createChart(canvas, tipId) {
    tipId = tipId || "chart-tip";
    var ctx = canvas.getContext("2d");
    var state = { samples: [], width: 0, height: 0, hover: null, windowMs: 5 * 60 * 1000 };

    function resize() {
      var ratio = window.devicePixelRatio || 1;
      var box = canvas.parentElement.getBoundingClientRect();
      state.width = Math.max(200, Math.floor(box.width));
      state.height = Math.max(160, Math.min(280, Math.floor(state.width * 0.28)));
      canvas.style.width = state.width + "px";
      canvas.style.height = state.height + "px";
      canvas.width = Math.floor(state.width * ratio);
      canvas.height = Math.floor(state.height * ratio);
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
      draw();
    }

    // The top of the axis follows the busiest sample in view: the next round
    // number above it, in the unit being shown (1024 steps for bytes, 1000 for bits).
    function niceMax(value) {
      var bits = units.speed === "bits";
      var base = bits ? 1000 : 1024;
      var v = value * (bits ? 8 : 1);
      if (!isFinite(v) || v <= 0) return bits ? 125 : 1024; // 1 Kbps or 1 KB/s when idle
      var exp = Math.pow(base, Math.floor(Math.log(v) / Math.log(base)));
      var scaled = v / exp; // 1 up to the base, in the unit being shown
      // Fine steps, so the top sits close to the peak. Each divides by 4 cleanly for the grid lines.
      var marks = [1, 1.2, 1.6, 2, 2.4, 3, 4, 5, 6, 8];
      var step = base;
      for (var decade = 1; decade <= 100 && step === base; decade *= 10) {
        for (var i = 0; i < marks.length; i++) {
          if (marks[i] * decade >= scaled) { step = marks[i] * decade; break; }
        }
      }
      if (step > base) step = base;
      return (step * exp) / (bits ? 8 : 1);
    }

    function draw() {
      var w = state.width, h = state.height;
      var padL = 76, padR = 12, padT = 10, padB = 24;
      var plotW = w - padL - padR, plotH = h - padT - padB;
      ctx.clearRect(0, 0, w, h);
      var now = state.samples.length ? state.samples[state.samples.length - 1][0] : Date.now();
      var from = now - state.windowMs;
      var visible = state.samples.filter(function (p) { return p[0] >= from; });
      var peak = 0;
      visible.forEach(function (p) { peak = Math.max(peak, p[1], p[2]); });
      var top = niceMax(peak * 1.1);

      var line = cssVar("--line-soft") || "#eeebea";
      var muted = cssVar("--muted") || "#706e6d";
      ctx.font = "11px " + (cssVar("--font-mono") || "monospace");
      ctx.textBaseline = "middle";
      ctx.lineWidth = 1;
      for (var g = 0; g <= 4; g++) {
        var y = padT + plotH - (plotH * g) / 4;
        ctx.strokeStyle = line;
        ctx.beginPath(); ctx.moveTo(padL, y + 0.5); ctx.lineTo(w - padR, y + 0.5); ctx.stroke();
        ctx.fillStyle = muted; ctx.textAlign = "right";
        ctx.fillText(axisRate((top * g) / 4), padL - 8, y);
      }
      ctx.textAlign = "center"; ctx.textBaseline = "top";
      [0, 0.5, 1].forEach(function (f) {
        var x = padL + plotW * f;
        var secs = Math.round((state.windowMs * (1 - f)) / 1000);
        ctx.fillStyle = muted;
        ctx.fillText(secs === 0 ? "now" : (secs >= 60 ? (Math.round(secs / 6) / 10) + " min ago" : secs + " s ago"), Math.min(Math.max(x, padL + 18), w - padR - 22), h - padB + 6);
      });

      function xOf(t) { return padL + plotW * ((t - from) / state.windowMs); }
      function yOf(v) { return padT + plotH - (plotH * Math.min(v, top)) / top; }

      function series(index, color, fill) {
        if (visible.length < 2) return;
        ctx.beginPath();
        visible.forEach(function (p, i) {
          var x = xOf(p[0]), y = yOf(p[index]);
          if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        });
        ctx.strokeStyle = color; ctx.lineWidth = 2; ctx.lineJoin = "round"; ctx.stroke();
        ctx.lineTo(xOf(visible[visible.length - 1][0]), padT + plotH);
        ctx.lineTo(xOf(visible[0][0]), padT + plotH);
        ctx.closePath(); ctx.fillStyle = fill; ctx.fill();
      }
      series(2, cssVar("--series-tx") || "#8a8785", cssVar("--series-tx-fill") || "rgba(138,135,133,0.12)");
      series(1, cssVar("--series-rx") || "#4b70cc", cssVar("--series-rx-fill") || "rgba(75,112,204,0.16)");

      if (state.hover !== null && visible.length) {
        var near = visible.reduce(function (best, p) {
          return Math.abs(xOf(p[0]) - state.hover) < Math.abs(xOf(best[0]) - state.hover) ? p : best;
        });
        ctx.strokeStyle = muted; ctx.lineWidth = 1;
        ctx.beginPath(); ctx.moveTo(xOf(near[0]) + 0.5, padT); ctx.lineTo(xOf(near[0]) + 0.5, padT + plotH); ctx.stroke();
        return near;
      }
      return null;
    }

    function setSamples(samples) { state.samples = samples; draw(); }
    canvas.addEventListener("mousemove", function (event) {
      var rect = canvas.getBoundingClientRect();
      state.hover = event.clientX - rect.left;
      var near = draw();
      var tip = document.getElementById(tipId);
      if (near && tip) {
        tip.hidden = false;
        tip.textContent = new Date(near[0]).toLocaleTimeString() + "  down " + formatRate(near[1]) + "  up " + formatRate(near[2]);
        tip.style.left = Math.min(Math.max(state.hover - 90, 4), state.width - 200) + "px";
      }
    });
    canvas.addEventListener("mouseleave", function () {
      state.hover = null; draw();
      var tip = document.getElementById(tipId);
      if (tip) tip.hidden = true;
    });
    window.addEventListener("resize", resize);
    if (window.matchMedia) {
      var scheme = window.matchMedia("(prefers-color-scheme: dark)");
      if (scheme.addEventListener) scheme.addEventListener("change", draw);
    }
    resize();
    return { setSamples: setSamples, redraw: draw, resize: resize };
  }

  function applyTraffic(data) {
    var samples = Array.isArray(data.recent) ? data.recent : [];
    if (chart) chart.setSamples(samples);
    var empty = document.getElementById("chart-empty");
    var any = samples.some(function (p) { return p[1] > 0 || p[2] > 0; });
    if (empty) empty.hidden = any;

    var last = samples.length ? samples[samples.length - 1] : null;
    // Average of the last few samples, so the number does not jump every tick.
    var recent = samples.slice(-3);
    var rx = recent.length ? recent.reduce(function (a, p) { return a + p[1]; }, 0) / recent.length : 0;
    var tx = recent.length ? recent.reduce(function (a, p) { return a + p[2]; }, 0) / recent.length : 0;
    setText("rate-rx-now", last ? formatRate(rx) : "--");
    setText("rate-tx-now", last ? formatRate(tx) : "--");

    var usage = data.usage && data.usage.windows ? data.usage.windows : {};
    ["30", "60", "90"].forEach(function (days) {
      var w = usage[days] || { rx: 0, tx: 0, total: 0 };
      setText("usage-" + days + "-total", formatData(w.total));
      setText("usage-" + days + "-rx", formatData(w.rx));
      setText("usage-" + days + "-tx", formatData(w.tx));
    });
    if (data.usage && data.usage.since) {
      setText("usage-since", "Counted through the VPN since " + data.usage.since);
    }
    applyTailnetTraffic(data.tailnets);
  }

  // ---- one panel per tailnet --------------------------------------------------
  // Shown only when the bridge serves more than one tailnet. With a single one
  // the total above already is that tailnet.
  var tailnetCharts = {};

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function buildTailnetPanel(group) {
    var panel = el("div", "tn-panel");
    panel.dataset.key = group.key;
    var head = el("div", "tn-panel-head");
    head.appendChild(el("h3", "", group.name));
    head.appendChild(el("span", "muted small tn-nodes"));
    head.appendChild(el("span", "tn-rates"));
    panel.appendChild(head);
    var wrap = el("div", "chart-wrap");
    var canvas = el("canvas");
    canvas.setAttribute("role", "img");
    canvas.setAttribute("aria-label", "Live download and upload speed of the tailnet " + group.name);
    var tip = el("div", "chart-tip");
    tip.id = "tn-tip-" + group.key;
    tip.hidden = true;
    var empty = el("div", "chart-empty", "No traffic yet on this tailnet.");
    wrap.appendChild(canvas);
    wrap.appendChild(empty);
    wrap.appendChild(tip);
    panel.appendChild(wrap);
    var grid = el("div", "usage-grid");
    [30, 60, 90].forEach(function (days) {
      var cell = el("div", "usage-cell");
      cell.appendChild(el("span", "stat-label", "Last " + days + " days"));
      cell.appendChild(el("strong", "usage-total tn-total-" + days, "--"));
      var small = el("small", "muted");
      small.appendChild(el("span", "tn-rx-" + days, "--"));
      small.appendChild(document.createTextNode(" down \u00b7 "));
      small.appendChild(el("span", "tn-tx-" + days, "--"));
      small.appendChild(document.createTextNode(" up"));
      cell.appendChild(small);
      grid.appendChild(cell);
    });
    panel.appendChild(grid);
    return panel;
  }

  function applyTailnetTraffic(groups) {
    var card = document.getElementById("tailnet-usage");
    var holder = document.getElementById("tailnet-panels");
    if (!card || !holder) return;
    groups = Array.isArray(groups) ? groups : [];
    card.hidden = groups.length < 2;
    var seen = {};
    groups.forEach(function (group) {
      seen[group.key] = true;
      var panel = holder.querySelector('[data-key="' + group.key + '"]');
      if (!panel) {
        panel = buildTailnetPanel(group);
        holder.appendChild(panel);
        tailnetCharts[group.key] = createChart(panel.querySelector("canvas"), "tn-tip-" + group.key);
      }
      panel.classList.toggle("off", !group.on);
      panel.querySelector(".tn-nodes").textContent = (group.on ? "" : "switched off \u00b7 ") + group.nodes.join(", ");
      var samples = group.recent || [];
      tailnetCharts[group.key].setSamples(samples);
      var empty = panel.querySelector(".chart-empty");
      empty.hidden = samples.some(function (p) { return p[1] > 0 || p[2] > 0; });
      var recent = samples.slice(-3);
      var rx = recent.length ? recent.reduce(function (a, p) { return a + p[1]; }, 0) / recent.length : 0;
      var tx = recent.length ? recent.reduce(function (a, p) { return a + p[2]; }, 0) / recent.length : 0;
      panel.querySelector(".tn-rates").textContent = recent.length ? "down " + formatRate(rx) + "  up " + formatRate(tx) : "";
      var windows = (group.usage && group.usage.windows) || {};
      [30, 60, 90].forEach(function (days) {
        var w = windows[String(days)] || { rx: 0, tx: 0, total: 0 };
        panel.querySelector(".tn-total-" + days).textContent = formatData(w.total);
        panel.querySelector(".tn-rx-" + days).textContent = formatData(w.rx);
        panel.querySelector(".tn-tx-" + days).textContent = formatData(w.tx);
      });
    });
    Array.prototype.slice.call(holder.children).forEach(function (panel) {
      if (!seen[panel.dataset.key]) { delete tailnetCharts[panel.dataset.key]; holder.removeChild(panel); }
    });
  }

  function setupUnitChoices() {
    var speed = document.getElementById("unit-speed");
    var data = document.getElementById("unit-data");
    if (!speed || !data) return;
    speed.value = units.speed;
    data.value = units.data;
    function changed() {
      units.speed = speed.value;
      units.data = data.value;
      try { localStorage.setItem("display-units", JSON.stringify(units)); } catch (e) { /* not saved, still applied now */ }
      refreshTraffic();
    }
    speed.addEventListener("change", changed);
    data.addEventListener("change", changed);
  }

  function refreshTraffic() {
    var panel = document.getElementById("traffic-panel");
    if (!panel) return;
    fetch(panel.dataset.trafficUrl, { credentials: "same-origin" })
      .then(function (res) { if (!res.ok) throw new Error("traffic request failed"); return res.json(); })
      .then(applyTraffic)
      .catch(function () { /* the chart keeps its last picture; status shows the problem */ });
  }

  function setPill(kind) {
    var pill = document.getElementById("status-pill");
    if (!pill) return;
    pill.classList.remove("ok", "pending", "off");
    pill.classList.add(kind);
  }

  function renderWebuiTailnet(t) {
    var card = document.getElementById("webui-tailnet-card");
    if (!card) return;
    t = t || {};
    var pill = document.getElementById("wt-pill");
    var labels = { connected: "Connected", "needs-login": "Needs sign-in", starting: "Starting", stopped: "Stopped" };
    var text = t.available ? (labels[t.state] || t.state) : "Not running";
    setText("wt-state", text);
    if (pill) pill.className = "status-pill " + (t.state === "connected" ? "ok" : (t.available ? "pending" : "off"));
    var connected = t.state === "connected" && t.ip;
    document.getElementById("wt-connected").hidden = !connected;
    document.getElementById("wt-login").hidden = !(t.state === "needs-login" && t.auth_url);
    document.getElementById("wt-off").hidden = !!t.available;
    if (connected) {
      var link = document.getElementById("wt-link");
      link.href = t.url; link.textContent = t.ip;
      setText("wt-host", t.hostname || "");
    }
    if (t.auth_url) document.getElementById("wt-login-link").href = t.auth_url;
  }

  function applyStatus(data) {
    renderWebuiTailnet(data.webui_tailnet);
    var profiles = Array.isArray(data.profiles) ? data.profiles : [];
    var active = profiles.filter(function (p) { return p.enabled !== false; });
    var online = active.filter(function (p) { return p.connected; }).length;
    var connected = !!data.connected;
    var panel = document.getElementById("traffic-panel");
    if (panel) panel.classList.toggle("connected", connected);

    var stateEl = document.getElementById("tb-state");
    var label;
    if (!active.length) label = profiles.length ? "All switched off" : "No exit nodes";
    else if (online === active.length) label = "Connected";
    else if (online > 0) label = online + " of " + active.length + " online";
    else if (data.auth_url) label = "Needs sign-in";
    else label = "Disconnected";
    if (stateEl) stateEl.textContent = label;
    setPill(online > 0 && online === active.length ? "ok" : (online > 0 || data.auth_url ? "pending" : "off"));

    setText("nodes-online", profiles.length ? online + " of " + active.length : "0");
    setText("nodes-online-detail", profiles.length
      ? (profiles.length - active.length ? (profiles.length - active.length) + " switched off" : "All switched on")
      : "Add one under Exit nodes");

    if (label !== lastAnnouncedConnection) {
      setText("connection-announcement", "Connection status: " + label);
      lastAnnouncedConnection = label;
    }
    setText("status-detail-text", data.last_updated ? ("Last checked: " + data.last_updated) : "No status data yet.");

    var hasClientCount = data.exit_node_clients !== null && data.exit_node_clients !== undefined;
    if (connected && hasClientCount && Number.isSafeInteger(Number(data.exit_node_clients)) && Number(data.exit_node_clients) >= 0) {
      setText("exit-node-client-count", formatClientCount(data.exit_node_clients));
      setText("exit-node-client-detail", "Active sessions seen by the bridge");
    } else {
      resetClientCount(connected);
    }

    var strip = document.getElementById("action-strip");
    var link = document.getElementById("action-strip-link");
    if (strip && link) {
      var waiting = profiles.filter(function (p) { return p.auth_url; })[0];
      if (waiting && !addFlowActive()) {
        link.href = waiting.auth_url;
        strip.hidden = false;
      } else {
        strip.hidden = true;
      }
    }
    applyProfileStatus(data);
  }

  var STATE_TEXT = {
    connected: "Connected", pending: "Waiting for sign-in", starting: "Starting", degraded: "Unstable",
    error: "Problem", stopped: "Off", incomplete: "Needs a VPN file", "new": "Starting"
  };

  function applyProfileStatus(data) {
    var rows = document.querySelectorAll("[data-profile-id]");
    if (!rows.length || !Array.isArray(data.profiles)) return;
    var byId = {};
    data.profiles.forEach(function (profile) { byId[profile.id] = profile; });
    rows.forEach(function (row) {
      var profile = byId[row.dataset.profileId];
      var enabled = row.dataset.enabled !== "0";
      var state = row.querySelector(".runtime-state");
      var ip = row.querySelector(".runtime-ip");
      var text = profile ? (STATE_TEXT[profile.state] || profile.state || "Waiting") : (enabled ? "Starting" : "Off");
      if (profile && profile.enabled === false) text = "Off";
      if (state) {
        state.textContent = text;
        state.className = "runtime-state " + (profile && profile.connected ? "state-ok" : (profile && (profile.state === "pending" || profile.state === "error") ? "state-wait" : "state-off"));
      }
      if (ip) ip.textContent = (profile && profile.tailscale_ip) || "not connected";

      // Cards on the Exit nodes tab.
      var chip = row.querySelector(".node-chip");
      if (chip) {
        chip.textContent = text;
        chip.className = "chip node-chip" + (profile && profile.connected ? " ok" : (profile && profile.state === "error" ? " error" : (profile && profile.state === "pending" ? " available" : "")));
      }
      var nodeIp = row.querySelector(".node-ip");
      if (nodeIp) nodeIp.textContent = (profile && profile.tailscale_ip) || "";
      var message = row.querySelector(".node-message");
      if (message) {
        var detail = profile && profile.error ? profile.error : "";
        message.textContent = detail;
        message.hidden = !detail;
      }
      applyTailnetRows(row, profile);
      var sign = row.querySelector(".node-signin");
      // A node with tailnet rows shows each sign-in link on its own row.
      if (sign && !row.querySelector(".tailnet-row")) {
        var url = profile && profile.auth_url;
        sign.hidden = !url;
        var a = sign.querySelector(".node-signin-link");
        if (a && url) a.href = url;
      }
    });
  }

  function applyTailnetRows(card, profile) {
    var byId = {};
    ((profile && profile.tailnets) || []).forEach(function (t) { byId[t.id] = t; });
    card.querySelectorAll(".tailnet-row").forEach(function (row) {
      var t = byId[row.dataset.tailnetId];
      var on = row.dataset.enabled !== "0";
      var text = t ? (STATE_TEXT[t.state] || t.state || "Starting") : (on ? "Starting" : "Off");
      if (t && !t.on) text = "Off";
      var chip = row.querySelector(".tn-chip");
      if (chip) {
        chip.textContent = text;
        chip.className = "chip tn-chip" + (t && t.up ? " ok" : (t && t.state === "error" ? " error" : (t && t.state === "pending" ? " available" : "")));
      }
      var ip = row.querySelector(".tn-ip");
      if (ip) ip.textContent = (t && t.ip) || "";
      var sign = row.querySelector(".tn-signin");
      if (sign) {
        var url = t && t.auth_url;
        sign.hidden = !url;
        if (url) sign.href = url;
      }
      var err = row.querySelector(".tn-error");
      if (err && !err.dataset.local) {
        err.textContent = (t && t.error) || "";
        err.hidden = !(t && t.error);
      }
    });
  }

  function refreshStatus() {
    var el = document.getElementById("traffic-panel");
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
        setText("tb-state", "Unavailable");
        setText("nodes-online", "--");
        setText("status-detail-text", "Unable to read bridge status.");
        resetClientCount(true);
        setText("connection-announcement", "Connection status: unavailable");
        lastAnnouncedConnection = "Unavailable";
        setPill("off");
        var strip = document.getElementById("action-strip");
        if (strip) strip.hidden = true;
      })
      .then(function () {
        clearTimeout(timeoutId);
        statusRequestInFlight = false;
      });
    refreshTraffic();
  }

  function initStatusPolling() {
    var panel = document.getElementById("traffic-panel");
    if (!panel) return;
    var canvas = document.getElementById("traffic-chart");
    if (canvas) chart = createChart(canvas);
    setupUnitChoices();
    refreshStatus();
    var interval = Number(panel.dataset.pollInterval);
    if (!Number.isSafeInteger(interval) || interval < 1 || interval > 2147483) interval = 2;
    setInterval(function () { if (!document.hidden) refreshStatus(); }, interval * 1000);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) refreshStatus(); });
    window.addEventListener("hashchange", function () {
      if (chart) setTimeout(chart.resize, 0);
      Object.keys(tailnetCharts).forEach(function (key) { setTimeout(tailnetCharts[key].resize, 0); });
    });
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

  // ---- toasts (top right) --------------------------------------------------------
  var toastState = {};

  function toast(key, opts) {
    var host = document.getElementById("toasts");
    if (!host) return null;
    var el = toastState[key];
    if (!el) {
      el = document.createElement("div");
      el.className = "toast";
      el.dataset.key = key;
      el.innerHTML = '<div class="toast-row"><div class="toast-body"><div class="toast-title-row"><p class="toast-title"></p><span class="toast-pct" hidden></span></div><p class="toast-text"></p></div>' +
        '<button type="button" class="toast-close" aria-label="Dismiss">\u00d7</button></div>' +
        '<div class="progress" hidden><span></span></div><div class="toast-actions" hidden></div>';
      el.querySelector(".toast-close").addEventListener("click", function () { dismissToast(key, true); if (key === "update-available" && el.dataset.version) { try { sessionStorage.setItem("toast-dismissed:update-available:" + el.dataset.version, "1"); } catch (e) { /* ignore */ } } });
      host.appendChild(el);
      toastState[key] = el;
    }
    if (opts.version) el.dataset.version = opts.version;
    el.className = "toast" + (opts.kind ? " " + opts.kind : "");
    if (opts.kind === "error") el.setAttribute("role", "alert");
    el.querySelector(".toast-title").textContent = opts.title || "";
    el.querySelector(".toast-text").textContent = opts.text || "";
    var bar = el.querySelector(".progress");
    var pctEl = el.querySelector(".toast-pct");
    bar.hidden = typeof opts.percent !== "number";
    pctEl.hidden = bar.hidden;
    if (!bar.hidden) pctEl.textContent = Math.round(Math.max(0, Math.min(100, opts.percent))) + "%";
    if (!bar.hidden) {
      bar.firstElementChild.style.width = Math.max(0, Math.min(100, opts.percent)) + "%";
      bar.setAttribute("role", "progressbar");
      bar.setAttribute("aria-valuenow", String(Math.round(opts.percent)));
      bar.setAttribute("aria-valuemin", "0");
      bar.setAttribute("aria-valuemax", "100");
    }
    var actions = el.querySelector(".toast-actions");
    actions.innerHTML = "";
    (opts.actions || []).forEach(function (a) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "btn small" + (a.primary ? " primary" : "");
      b.textContent = a.label;
      b.addEventListener("click", a.onClick);
      actions.appendChild(b);
    });
    actions.hidden = !(opts.actions && opts.actions.length);
    return el;
  }

  function dismissToast(key, remember) {
    var el = toastState[key];
    if (el && el.parentNode) el.parentNode.removeChild(el);
    delete toastState[key];
    if (remember) {
      try { sessionStorage.setItem("toast-dismissed:" + key, "1"); } catch (e) { /* private mode */ }
    }
  }

  function wasDismissed(key) {
    try { return sessionStorage.getItem("toast-dismissed:" + key) === "1"; } catch (e) { return false; }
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


    // The pending request is remembered per tab, so the toast survives the page
    // reloading when the Web UI container is recreated by the update.
    function pendingRequest() {
      try {
        var raw = sessionStorage.getItem("update-pending");
        return raw ? JSON.parse(raw) : null;
      } catch (e) { return null; }
    }
    function setPending(value) {
      try {
        if (value) sessionStorage.setItem("update-pending", JSON.stringify(value));
        else sessionStorage.removeItem("update-pending");
      } catch (e) { /* private mode */ }
    }

    function showResult(data) {
      if (data.status === "updated") {
        toast("update-result", {
          kind: "done",
          title: "Update installed",
          text: "Now running " + (data.current_version || "the new version") + ".",
          percent: 100,
          actions: [{ label: "Release notes", onClick: function () { if (data.release_url) window.open(data.release_url, "_blank", "noopener"); } }]
        });
      } else {
        toast("update-result", {
          kind: "error",
          title: "Update failed",
          text: data.error || "The update did not finish.",
          actions: [{ label: "Check again", primary: true, onClick: function () { dismissToast("update-result"); queue(source.dataset.checkUrl); } }]
        });
      }
    }

    function renderToasts(data, available) {
      var pending = pendingRequest();
      // An update started elsewhere (for example the 03:00 automatic one) shows up too.
      if (data.status === "installing" && (!pending || pending.rid !== data.request_id)) {
        pending = { rid: data.request_id, since: Date.now(), version: data.target_version || data.latest_version };
        setPending(pending);
      }

      if (data.status === "installing") {
        dismissToast("update-available");
        dismissToast("update-result");
        toast("update-progress", {
          title: "Installing " + (data.target_version || data.latest_version || ""),
          text: (data.stage || "Starting") + ". Keep this page open; it reconnects by itself.",
          percent: typeof data.progress === "number" ? data.progress : 0
        });
        return;
      }

      if (pending && data.request_id === pending.rid && (data.status === "updated" || data.status === "error")) {
        dismissToast("update-progress");
        dismissToast("update-available");
        showResult(data);
        setPending(null);
        return;
      }

      if (pending && data.request_id !== pending.rid) {
        var current = toastState["update-progress"];
        if (current && current.querySelector(".progress > span").style.width !== "0%") return; // keep the last known percentage
        // Sent, but the updater has not picked it up yet.
        if (Date.now() - pending.since > 120000) {
          dismissToast("update-progress");
          toast("update-result", { kind: "error", title: "Update did not start", text: "The updater did not answer. Check that the updater container is running." });
          setPending(null);
        } else {
          toast("update-progress", { title: "Installing " + (pending.version || ""), text: "Waiting for the updater to start", percent: 0 });
        }
        return;
      }

      if (available && !wasDismissed("update-available:" + data.latest_version) && !toastState["update-result"]) {
        toast("update-available", {
          title: "Update available",
          version: data.latest_version,
          text: data.latest_version + " is ready. You are on " + data.current_version + ".",
          actions: [
            { label: "Install", primary: true, onClick: function () { var b = document.getElementById("update-banner-install") || document.getElementById("install-update"); if (b) b.click(); } },
            { label: "Release notes", onClick: function () { if (data.release_url) window.open(data.release_url, "_blank", "noopener"); } }
          ]
        });
      } else {
        dismissToast("update-available");
      }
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
      renderToasts(data, available);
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

    function queue(url, extra, onQueued) {
      if (requestInFlight) return;
      requestInFlight = true;
      var body = new URLSearchParams();
      body.set("csrf_token", csrf);
      if (extra) Object.keys(extra).forEach(function (key) { body.set(key, extra[key]); });
      fetch(url, { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/x-www-form-urlencoded" }, body: body.toString() })
        .then(function (res) {
          if (res.ok) {
            return res.json().catch(function () { return {}; }).then(function (data) { if (onQueued) onQueued(data); });
          }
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
          if (toastState["update-progress"] && !pendingRequest()) {
            dismissToast("update-progress");
            toast("update-result", { kind: "error", title: "Update did not start", text: (error && error.updaterMessage) || "Could not contact the updater." });
          }
        })
        .then(function () { requestInFlight = false; });
    }

    function pollWhileInstalling() {
      // The Web UI is recreated during an update, so requests fail for a few
      // seconds. Keep asking: the toast stays on its last percentage meanwhile.
      var timer = window.setInterval(function () {
        fetch(source.dataset.updateUrl, { credentials: "same-origin" })
          .then(function (res) { if (!res.ok) throw new Error("status"); return res.json(); })
          .then(function (data) {
            render(data);
            if (!pendingRequest() && data.status !== "installing") window.clearInterval(timer);
          })
          .catch(function () {
            var el = toastState["update-progress"];
            if (el) el.querySelector(".toast-text").textContent = "Restarting services. Reconnecting…";
          });
      }, 2000);
    }

    // "Check now": say right away that something is happening, then report what was found.
    var check = document.getElementById("check-updates");
    var checking = false;

    function finishCheck(data, failed) {
      checking = false;
      if (check) { check.disabled = false; check.textContent = "Check now"; }
      dismissToast("update-check");
      var result;
      if (failed || data.status === "error") {
        result = { kind: "error", title: "Could not check for updates", text: (data && data.error) || "The updater did not answer. Check that the updater container is running." };
      } else if (data.update_available && data.latest_version) {
        // The regular "Update available" notice (with Install) is already on screen.
        try { sessionStorage.removeItem("toast-dismissed:update-available:" + data.latest_version); sessionStorage.removeItem("toast-dismissed:update-available"); } catch (e) { /* ignore */ }
        render(data);
        return;
      } else {
        result = { kind: "done", title: "You are up to date", text: "Running " + (data.current_version || data.latest_version || "the latest version") + ". Checked just now." };
      }
      toast("update-check-result", result);
      window.setTimeout(function () { dismissToast("update-check-result"); }, 7000);
    }

    function startCheck() {
      if (checking || requestInFlight) return;
      checking = true;
      dismissToast("update-check-result");
      if (check) { check.disabled = true; check.textContent = "Checking\u2026"; }
      toast("update-check", { title: "Checking for updates", text: "Asking GitHub for the latest release." });
      var shownAt = Date.now();
      var rid = null;
      var tries = 0;
      function poll() {
        tries++;
        fetch(source.dataset.updateUrl, { credentials: "same-origin" })
          .then(function (res) { if (!res.ok) throw new Error("status"); return res.json(); })
          .then(function (data) {
            var done = rid && data.request_id === rid && data.status !== "checking" && data.status !== "queued";
            if (done) {
              render(data);
              window.setTimeout(function () { finishCheck(data, false); }, Math.max(0, 900 - (Date.now() - shownAt)));
            } else if (tries > 40) {
              finishCheck({ error: "The updater did not answer in time. Check that the updater container is running." }, true);
            } else {
              window.setTimeout(poll, 750);
            }
          })
          .catch(function () {
            if (tries > 40) finishCheck({}, true); else window.setTimeout(poll, 1000);
          });
      }
      queue(source.dataset.checkUrl, null, function (data) { rid = data.request_id; poll(); });
      // queue() reports its own failure through the message line; mirror it here.
      window.setTimeout(function () {
        if (checking && !rid) finishCheck({ error: (document.getElementById("update-message") || {}).textContent || "" }, true);
      }, 5000);
    }
    if (check) check.addEventListener("click", startCheck);
    var install = document.getElementById("install-update");
    function startInstall() {
      if (requestInFlight) return;
      var version = currentTag || "";
      dismissToast("update-available");
      toast("update-progress", { title: "Installing " + version, text: "Waiting for the updater to start", percent: 0 });
      queue(source.dataset.installUrl, { tag: version }, function (data) {
        setPending({ rid: data.request_id, since: Date.now(), version: version });
        pollWhileInstalling();
      });
    }
    if (install) install.addEventListener("click", startInstall);
    var bannerInstall = document.getElementById("update-banner-install");
    if (bannerInstall) bannerInstall.addEventListener("click", startInstall);
    try {
      // A page opened or reloaded mid-update picks the progress back up.
      if (pendingRequest()) pollWhileInstalling();
    } catch (e) { /* ignore */ }
    refresh();
    window.setInterval(refresh, 300000);
  }

  // ---- exit nodes: switch on/off and the add flow -------------------------------
  var addState = { id: null, name: "", poll: null, cancelled: false, tailnet: null, created: false };

  function addFlowActive() { return !!addState.id; }

  function postJson(url, body) {
    return fetch(url, {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrfToken() },
      body: JSON.stringify(body)
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (data) {
        if (!res.ok) throw new Error(data.error || "Something went wrong.");
        return data;
      });
    });
  }

  function initNodeSwitches() {
    document.addEventListener("change", function (event) {
      var input = event.target;
      if (!input.classList || !input.classList.contains("node-toggle")) return;
      var card = input.closest("[data-node-id]");
      if (!card) return;
      var wanted = input.checked;
      input.disabled = true;
      postJson("/api/nodes/" + encodeURIComponent(card.dataset.nodeId) + "/enabled", { enabled: wanted })
        .then(function () {
          card.dataset.enabled = wanted ? "1" : "0";
          var chip = card.querySelector(".node-chip");
          if (chip) { chip.textContent = wanted ? "Starting" : "Switching off"; chip.className = "chip node-chip"; }
          setTimeout(refreshStatus, 1500);
        })
        .catch(function (error) {
          input.checked = !wanted;
          var message = card.querySelector(".node-message");
          if (message) { message.textContent = error.message; message.hidden = false; }
        })
        .then(function () { input.disabled = false; });
    });
  }

  function showAddStep(n) {
    var stepKey = String(n);
    document.querySelectorAll("[data-add-step]").forEach(function (el) { el.hidden = el.dataset.addStep !== stepKey; });
    document.querySelectorAll("[data-pill]").forEach(function (el) {
      var p = Number(el.dataset.pill);
      n = parseInt(n, 10);
      el.classList.toggle("active", p === n);
      el.classList.toggle("done", p < n);
    });
  }

  function stopAddPolling() {
    if (addState.poll) { clearInterval(addState.poll); addState.poll = null; }
  }

  function resetAddFlow() {
    stopAddPolling();
    addState = { id: null, name: "", poll: null, cancelled: false, tailnet: null, tailnetName: "", created: false };
    var panel = document.getElementById("add-node");
    if (panel) panel.hidden = true;
    ["new-node-name", "new-node-user", "new-node-pass", "signin-authkey", "new-tailnet-name", "new-tailnet-key"].forEach(function (id) {
      var el = document.getElementById(id); if (el) el.value = "";
    });
    var file = document.getElementById("new-node-file"); if (file) file.value = "";
    var label = document.querySelector("#new-node-drop .dz-label");
    if (label) label.textContent = "Drop a .conf or .ovpn file here, or click to choose one";
    var creds = document.getElementById("new-node-creds"); if (creds) creds.hidden = true;
    ["add-error", "signin-error", "add-tn-error"].forEach(function (id) { var el = document.getElementById(id); if (el) el.hidden = true; });
    var options = document.getElementById("signin-options"); if (options) options.hidden = true;
    var wait = document.getElementById("signin-wait"); if (wait) wait.hidden = false;
    setText("pill-1-label", "VPN file");
    setText("signin-cancel", "Cancel and remove this node");
    showAddStep(1);
  }

  function showError(id, message) {
    var el = document.getElementById(id);
    if (!el) return;
    el.textContent = message;
    el.hidden = !message;
  }

  // API path of whatever the add flow is working on: the node, or one of its tailnets.
  function nodeApi(suffix) {
    var base = "/api/nodes/" + encodeURIComponent(addState.id);
    if (addState.tailnet) base += "/tailnets/" + encodeURIComponent(addState.tailnet);
    return base + suffix;
  }

  function watchNode() {
    stopAddPolling();
    var started = Date.now();
    var shownUrl = "";
    addState.poll = setInterval(function () {
      fetch(document.getElementById("tab-exit-nodes").dataset.statusUrl, { credentials: "same-origin" })
        .then(function (res) { return res.json(); })
        .then(function (data) {
          var node = (data.profiles || []).filter(function (p) { return p.id === addState.id; })[0];
          if (node && addState.tailnet) {
            // Follow only the tailnet being added; the node and its other tailnets are already running.
            var tn = (node.tailnets || []).filter(function (t) { return t.id === addState.tailnet; })[0];
            node = tn ? {
              connected: !!tn.up, state: tn.state, error: tn.error, auth_url: tn.auth_url, tailscale_ip: tn.ip
            } : null;
          }
          if (!node) {
            if (Date.now() - started > 90000) showError("signin-error", "The bridge has not picked up this exit node. Check that the bridge container is running, then try again.");
            return;
          }
          if (node.connected) {
            stopAddPolling();
            setText("done-node-name", addState.tailnet ? addState.name + " (" + addState.tailnetName + ")" : addState.name);
            setText("done-node-ip", node.tailscale_ip || "");
            setText("done-title", addState.tailnet ? "Tailnet connected" : "Exit node connected");
            showAddStep(3);
            return;
          }
          if (node.state === "error") {
            setText("signin-wait-text", "That did not work.");
            showError("signin-error", node.error || "The exit node could not start.");
            return;
          }
          showError("signin-error", "");
          if (node.auth_url) {
            var options = document.getElementById("signin-options");
            var wait = document.getElementById("signin-wait");
            if (options && options.hidden) {
              options.hidden = false;
              if (wait) wait.hidden = true;
            }
            if (node.auth_url !== shownUrl) {
              shownUrl = node.auth_url;
              var link = document.getElementById("signin-link");
              if (link) link.href = node.auth_url;
              var qr = document.getElementById("signin-qr");
              if (qr) qr.src = nodeApi("/qr.svg") + "?u=" + Date.now();
            }
          } else if (node.state === "starting" || node.state === "new") {
            setText("signin-wait-text", "Connecting to the VPN\u2026");
          }
        })
        .catch(function () { /* try again on the next tick */ });
    }, 1500);
  }

  function removeNodeQuietly(id) {
    var body = new URLSearchParams();
    body.set("csrf_token", csrfToken());
    body.set("profile_id", id);
    return fetch("/profile/delete", { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/x-www-form-urlencoded" }, body: body.toString() });
  }

  function initAddNode() {
    var panel = document.getElementById("add-node");
    if (!panel) return;
    var openers = [document.getElementById("add-node-open")].concat(Array.prototype.slice.call(document.querySelectorAll("[data-add-open]")));
    openers.forEach(function (btn) {
      if (!btn) return;
      btn.addEventListener("click", function () {
        resetAddFlow();
        panel.hidden = false;
        var name = document.getElementById("new-node-name"); if (name) name.focus();
        panel.scrollIntoView({ behavior: "smooth", block: "start" });
      });
    });

    var fileInput = document.getElementById("new-node-file");
    var drop = document.getElementById("new-node-drop");
    function chosen() {
      var file = fileInput.files && fileInput.files[0];
      var label = drop.querySelector(".dz-label");
      if (!file) return;
      label.textContent = file.name;
      var creds = document.getElementById("new-node-creds");
      if (creds) creds.hidden = !/\.ovpn$/i.test(file.name);
      var name = document.getElementById("new-node-name");
      if (name && !name.value) name.value = file.name.replace(/\.(conf|ovpn)$/i, "").replace(/[_-]+/g, " ").slice(0, 40);
    }
    if (fileInput) fileInput.addEventListener("change", chosen);
    if (drop) {
      drop.addEventListener("click", function () { fileInput.click(); });
      ["dragenter", "dragover"].forEach(function (evt) {
        drop.addEventListener(evt, function (e) { e.preventDefault(); drop.classList.add("dragover"); });
      });
      ["dragleave", "drop"].forEach(function (evt) {
        drop.addEventListener(evt, function (e) { e.preventDefault(); drop.classList.remove("dragover"); });
      });
      drop.addEventListener("drop", function (e) {
        if (e.dataTransfer && e.dataTransfer.files.length) { fileInput.files = e.dataTransfer.files; chosen(); }
      });
    }

    var cont = document.getElementById("add-continue");
    if (cont) cont.addEventListener("click", function () {
      var name = document.getElementById("new-node-name").value.trim();
      var file = fileInput.files && fileInput.files[0];
      if (!name) { showError("add-error", "Give the exit node a name."); return; }
      if (!file) { showError("add-error", "Choose the VPN file first."); return; }
      showError("add-error", "");
      cont.disabled = true;
      var form = new FormData();
      form.set("name", name);
      form.set("vpn_file", file);
      form.set("vpn_user", document.getElementById("new-node-user").value);
      form.set("vpn_password", document.getElementById("new-node-pass").value);
      fetch(document.getElementById("tab-exit-nodes").dataset.nodesUrl, {
        method: "POST", credentials: "same-origin", headers: { "X-CSRF-Token": csrfToken() }, body: form
      }).then(function (res) {
        return res.json().catch(function () { return {}; }).then(function (data) {
          if (!res.ok) throw new Error(data.error || "Could not add the exit node.");
          return data;
        });
      }).then(function (node) {
        addState.id = node.id;
        addState.created = true;
        addState.name = node.name;
        setText("signin-node-name", node.name);
        setText("signin-wait-text", "Connecting to the VPN\u2026");
        showAddStep(2);
        watchNode();
      }).catch(function (error) {
        showError("add-error", error.message);
      }).then(function () { cont.disabled = false; });
    });

    document.querySelectorAll("[data-add-cancel]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var id = addState.id, tailnet = addState.tailnet, created = addState.created;
        resetAddFlow();
        if (id && tailnet) {
          // Only the tailnet that was being added goes; the node keeps running.
          fetch("/api/nodes/" + encodeURIComponent(id) + "/tailnets/" + encodeURIComponent(tailnet), {
            method: "DELETE", credentials: "same-origin", headers: { "X-CSRF-Token": csrfToken() }
          }).then(function () { window.location.reload(); });
        } else if (id && created) {
          // Only a node this wizard just created may be removed by Cancel.
          removeNodeQuietly(id).then(function () { window.location.reload(); });
        }
      });
    });

    var send = document.getElementById("signin-authkey-send");
    if (send) send.addEventListener("click", function () {
      var key = document.getElementById("signin-authkey").value.trim();
      if (!key) { showError("signin-error", "Paste an auth key first."); return; }
      send.disabled = true;
      // The key is saved with the node; that restarts only this node, which then
      // signs in by itself without any link.
      postJson(nodeApi("/authkey"), { authkey: key })
        .then(function () {
          showError("signin-error", "");
          var options = document.getElementById("signin-options"); if (options) options.hidden = true;
          var wait = document.getElementById("signin-wait"); if (wait) wait.hidden = false;
          setText("signin-wait-text", "Signing in with your key\u2026");
        })
        .catch(function (error) { showError("signin-error", error.message); })
        .then(function () { send.disabled = false; });
    });

    var finish = document.getElementById("add-finish");
    if (finish) finish.addEventListener("click", function () { window.location.reload(); });

    // ---- another tailnet on a node that already exists ---------------------------
    function openTailnetFlow(nodeId, nodeName) {
      resetAddFlow();
      addState.id = nodeId;
      addState.name = nodeName;
      addState.tailnet = null;
      setText("add-tn-node", nodeName);
      setText("pill-1-label", "Tailnet");
      panel.hidden = false;
      showAddStep("1t");
      var name = document.getElementById("new-tailnet-name"); if (name) name.focus();
      panel.scrollIntoView({ behavior: "smooth", block: "start" });
    }

    document.addEventListener("click", function (event) {
      var button = event.target.closest && event.target.closest("[data-add-tailnet]");
      if (button) openTailnetFlow(button.dataset.addTailnet, button.dataset.nodeName || button.dataset.addTailnet);
    });

    var another = document.getElementById("add-another");
    if (another) another.addEventListener("click", function () { openTailnetFlow(addState.id, addState.name); });

    var tnContinue = document.getElementById("add-tn-continue");
    if (tnContinue) tnContinue.addEventListener("click", function () {
      var name = document.getElementById("new-tailnet-name").value.trim();
      var key = document.getElementById("new-tailnet-key").value.trim();
      if (!name) { showError("add-tn-error", "Give the tailnet a name."); return; }
      showError("add-tn-error", "");
      tnContinue.disabled = true;
      var label = tnContinue.textContent;
      tnContinue.textContent = "Adding\u2026";
      postJson("/api/nodes/" + encodeURIComponent(addState.id) + "/tailnets", { name: name, authkey: key })
        .then(function (tailnet) {
          addState.tailnet = tailnet.id;
          addState.tailnetName = tailnet.name;
          setText("signin-node-name", addState.name + " on " + tailnet.name);
          setText("signin-wait-text", key ? "Signing in with your key\u2026" : "Starting the tailnet\u2026");
          setText("signin-cancel", "Cancel and remove this tailnet");
          showAddStep(2);
          watchNode();
        })
        .catch(function (error) { showError("add-tn-error", error.message); })
        .then(function () { tnContinue.disabled = false; tnContinue.textContent = label; });
    });
  }

  // ---- switches, rename and remove for each tailnet ---------------------------------
  function tailnetUrl(row, suffix) {
    var card = row.closest("[data-node-id]");
    return "/api/nodes/" + encodeURIComponent(card.dataset.nodeId) + "/tailnets/" + encodeURIComponent(row.dataset.tailnetId) + (suffix || "");
  }

  function tailnetError(row, text) {
    var box = row.querySelector(".tn-error");
    if (!box) return;
    box.textContent = text || "";
    box.hidden = !text;
    box.dataset.local = text ? "1" : "";
  }

  function initTailnetSwitches() {
    document.addEventListener("change", function (event) {
      var input = event.target;
      if (!input.classList || !input.classList.contains("tn-toggle")) return;
      var row = input.closest(".tailnet-row");
      if (!row) return;
      var wanted = input.checked;
      var name = row.querySelector(".tn-name").textContent;
      var chip = row.querySelector(".tn-chip");
      input.disabled = true;
      tailnetError(row, "");
      if (chip) { chip.textContent = wanted ? "Starting" : "Switching off"; chip.className = "chip tn-chip"; }
      var slow = setTimeout(function () {
        input.disabled = false;
        input.checked = !wanted;
        row.dataset.enabled = wanted ? "0" : "1";
        tailnetError(row, "The bridge did not answer. Try again.");
      }, 30000);
      postJson(tailnetUrl(row, "/enabled"), { enabled: wanted })
        .then(function () {
          clearTimeout(slow);
          row.dataset.enabled = wanted ? "1" : "0";
          toast("tn-" + row.dataset.tailnetId, {
            title: wanted ? "Switching on " + name : "Switching off " + name,
            text: wanted ? "It will be back in a few seconds." : "Its devices lose this exit node. The other tailnets are not touched."
          });
          setTimeout(function () { dismissToast("tn-" + row.dataset.tailnetId); }, 4000);
          setTimeout(refreshStatus, 1500);
        })
        .catch(function (error) {
          clearTimeout(slow);
          input.checked = !wanted;
          tailnetError(row, error.message);
        })
        .then(function () { input.disabled = false; });
    });

    document.addEventListener("click", function (event) {
      var rename = event.target.closest && event.target.closest(".tn-rename");
      var remove = event.target.closest && event.target.closest(".tn-remove");
      var row = event.target.closest && event.target.closest(".tailnet-row");
      if (!row) return;
      if (rename) {
        var current = row.querySelector(".tn-name").textContent;
        var value = window.prompt("Name of this tailnet", current);
        if (value === null || !value.trim() || value.trim() === current) return;
        rename.disabled = true;
        postJson(tailnetUrl(row, "/rename"), { name: value.trim() })
          .then(function () { row.querySelector(".tn-name").textContent = value.trim(); tailnetError(row, ""); refreshTraffic(); })
          .catch(function (error) { tailnetError(row, error.message); })
          .then(function () { rename.disabled = false; });
      }
      if (remove) {
        if (!window.confirm("Remove this tailnet? Its devices lose this exit node and its Tailscale sign-in on the bridge is deleted.")) return;
        remove.disabled = true;
        remove.textContent = "Removing\u2026";
        fetch(tailnetUrl(row), { method: "DELETE", credentials: "same-origin", headers: { "X-CSRF-Token": csrfToken() } })
          .then(function (res) { return res.json().catch(function () { return {}; }).then(function (data) { if (!res.ok) throw new Error(data.error || "Could not remove it."); }); })
          .then(function () { row.parentNode.removeChild(row); refreshTraffic(); })
          .catch(function (error) { remove.disabled = false; remove.textContent = "Remove"; tailnetError(row, error.message); });
      }
    });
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
    initNodeSwitches();
    initTailnetSwitches();
    initAddNode();
  });
})();
