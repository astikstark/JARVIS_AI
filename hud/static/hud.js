/**
 * Jarvis 4K 3D HUD Controller
 * Bridges live WebSocket telemetry & Jarvis daemon state to the WebGL2 core,
 * SVG arc gauges, 4K dual-channel oscilloscope, and tactical controls.
 */

(function () {
  "use strict";

  const ARC_CIRC = 301.59; // 2 * PI * 48
  const el = (id) => document.getElementById(id);

  const glCanvas = el("gl-canvas");
  const holo = new window.JarvisHologram3D(glCanvas);

  const scopeCanvas = el("scope-canvas");
  const scopeCtx = scopeCanvas.getContext("2d");
  const netCanvas = el("net-sparkline");
  const netCtx = netCanvas.getContext("2d");

  const netHistory = new Array(48).fill(0);
  const scopeHistory = new Array(120).fill(0.02);
  let liveStateMode = "standby";
  let liveAudioEnergy = 0.04;
  let liveCpuLoad = 0.1;
  let liveGpuLoad = 0.1;
  let ws = null;
  let sliderDragging = false;

  function setArc(id, pct) {
    const node = el(id);
    if (!node) return;
    const clamped = Math.max(0, Math.min(100, Number(pct) || 0));
    node.style.strokeDashoffset = String(ARC_CIRC * (1 - clamped / 100));
  }

  function formatUptime(sec) {
    const h = String(Math.floor(sec / 3600)).padStart(2, "0");
    const m = String(Math.floor((sec % 3600) / 60)).padStart(2, "0");
    const s = String(sec % 60).padStart(2, "0");
    return `UP ${h}:${m}:${s}`;
  }

  function appendFeed(kind, tag, text) {
    const feed = el("neural-feed");
    const item = document.createElement("div");
    item.className = `feed-item ${kind}`;
    const span = document.createElement("span");
    span.className = "tag";
    span.textContent = tag;
    item.appendChild(span);
    item.appendChild(document.createTextNode(text));
    feed.appendChild(item);
    while (feed.children.length > 40) {
      feed.removeChild(feed.firstChild);
    }
    feed.scrollTop = feed.scrollHeight;
  }

  function setDaemonState(mode) {
    liveStateMode = (mode || "standby").toLowerCase();
    document.body.className = `state-${liveStateMode}`;
    const label = liveStateMode.toUpperCase().replace("_", " ");
    el("daemon-state-pill").textContent = label;
    el("core-state-tag").textContent = label;
    if (liveStateMode === "speaking") {
      liveAudioEnergy = Math.max(liveAudioEnergy, 0.42);
    } else if (liveStateMode === "listening") {
      liveAudioEnergy = Math.max(liveAudioEnergy, 0.26);
    } else if (liveStateMode === "thinking") {
      liveAudioEnergy = Math.max(liveAudioEnergy, 0.30);
    }
  }

  function updateCpuCores(perCore) {
    const container = el("cpu-cores");
    if (!perCore || !perCore.length) return;
    if (container.children.length !== perCore.length) {
      container.innerHTML = "";
      perCore.forEach(() => {
        const col = document.createElement("div");
        col.className = "core-col";
        const bar = document.createElement("div");
        col.appendChild(bar);
        container.appendChild(col);
      });
    }
    for (let i = 0; i < perCore.length; i++) {
      const pct = Math.max(4, Math.min(100, perCore[i]));
      container.children[i].firstChild.style.height = `${pct}%`;
    }
  }

  function drawNetworkSparkline() {
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(100, Math.round(netCanvas.clientWidth * dpr));
    const h = Math.max(24, Math.round(netCanvas.clientHeight * dpr));
    if (netCanvas.width !== w || netCanvas.height !== h) {
      netCanvas.width = w;
      netCanvas.height = h;
    }
    netCtx.clearRect(0, 0, w, h);
    const maxVal = Math.max(10, ...netHistory);
    netCtx.beginPath();
    netCtx.strokeStyle = "#00e5ff";
    netCtx.lineWidth = Math.max(1.5, dpr * 1.4);
    netHistory.forEach((v, idx) => {
      const x = (idx / (netHistory.length - 1)) * w;
      const y = h - (v / maxVal) * (h - 6) - 3;
      if (idx === 0) netCtx.moveTo(x, y);
      else netCtx.lineTo(x, y);
    });
    netCtx.stroke();
  }

  function drawOscilloscope(nowMs) {
    const dpr = window.devicePixelRatio || 1;
    const w = Math.max(180, Math.round(scopeCanvas.clientWidth * dpr));
    const h = Math.max(50, Math.round(scopeCanvas.clientHeight * dpr));
    if (scopeCanvas.width !== w || scopeCanvas.height !== h) {
      scopeCanvas.width = w;
      scopeCanvas.height = h;
    }
    scopeCtx.clearRect(0, 0, w, h);

    // Center baseline
    scopeCtx.strokeStyle = "rgba(0, 229, 255, 0.18)";
    scopeCtx.lineWidth = 1;
    scopeCtx.beginPath();
    scopeCtx.moveTo(0, h / 2);
    scopeCtx.lineTo(w, h / 2);
    scopeCtx.stroke();

    const t = nowMs * 0.008;
    const color =
      liveStateMode === "listening" ? "#ffb300" :
      liveStateMode === "speaking" ? "#00ffc8" :
      liveStateMode === "confirm_required" ? "#ff2a55" : "#00e5ff";

    scopeCtx.strokeStyle = color;
    scopeCtx.lineWidth = Math.max(1.6, dpr * 1.5);
    scopeCtx.beginPath();
    const amp = (h * 0.38) * Math.max(0.08, liveAudioEnergy);
    for (let i = 0; i < scopeHistory.length; i++) {
      const x = (i / (scopeHistory.length - 1)) * w;
      const carrier = Math.sin(i * 0.35 + t) * 0.65 + Math.cos(i * 0.85 - t * 1.4) * 0.35;
      const env = scopeHistory[i];
      const y = h / 2 + carrier * amp * (0.4 + env * 1.6);
      if (i === 0) scopeCtx.moveTo(x, y);
      else scopeCtx.lineTo(x, y);
    }
    scopeCtx.stroke();
  }

  function applyTelemetry(data, state) {
    if (!data) return;
    if (data.host) el("host-os").textContent = `${data.host} // ${data.os}`;
    if (typeof data.uptime_s === "number") el("hud-uptime").textContent = formatUptime(data.uptime_s);

    if (data.cpu) {
      liveCpuLoad = (data.cpu.percent || 0) / 100.0;
      el("cpu-pct").textContent = `${Math.round(data.cpu.percent)}%`;
      el("cpu-freq").textContent = `${data.cpu.freq_mhz || "--"} MHz`;
      setArc("arc-cpu", data.cpu.percent);
      updateCpuCores(data.cpu.per_core);
    }

    if (data.gpu && data.gpu.ok) {
      liveGpuLoad = (data.gpu.gpu_util_percent || 0) / 100.0;
      el("gpu-name").textContent = (data.gpu.name || "NVIDIA GPU").replace("NVIDIA GeForce ", "");
      el("gpu-pct").textContent = `${data.gpu.gpu_util_percent}%`;
      el("gpu-clock").textContent = `${data.gpu.clock_mhz || "--"} MHz`;
      el("gpu-vram").textContent = `${data.gpu.vram_used_mb} / ${data.gpu.vram_total_mb} MB`;
      el("gpu-thermal").textContent = `${data.gpu.temperature_c}°C / ${data.gpu.power_watts}W`;
      setArc("arc-gpu", data.gpu.gpu_util_percent);
      el("bar-vram").style.width = `${(data.gpu.vram_used_mb / Math.max(1, data.gpu.vram_total_mb)) * 100}%`;
      el("bar-temp").style.width = `${Math.min(100, (data.gpu.temperature_c / 95) * 100)}%`;
    }

    if (data.memory) {
      el("ram-text").textContent = `${data.memory.used_gb} / ${data.memory.total_gb} GB (${data.memory.percent}%)`;
      el("bar-ram").style.width = `${data.memory.percent}%`;
    }

    if (data.disk) {
      el("disk-text").textContent = `${data.disk.free_gb} GB FREE (${data.disk.percent}%)`;
      el("bar-disk").style.width = `${data.disk.percent}%`;
    }

    if (data.network) {
      el("net-rx").textContent = data.network.rx_kbps;
      el("net-tx").textContent = data.network.tx_kbps;
      netHistory.push(data.network.rx_kbps + data.network.tx_kbps);
      if (netHistory.length > 48) netHistory.shift();
      drawNetworkSparkline();
    }

    if (data.battery) {
      if (data.battery.present) {
        el("bat-pct").textContent = `${data.battery.percent}%`;
        setArc("arc-bat", data.battery.percent);
        el("bat-state").textContent = data.battery.plugged_in ? "AC CHARGING" : "BATTERY";
        el("bat-rem").textContent = data.battery.minutes_remaining != null ? `${data.battery.minutes_remaining} min` : "AC";
      } else {
        el("bat-pct").textContent = "AC";
        setArc("arc-bat", 100);
        el("bat-state").textContent = "AC POWER";
      }
    }

    if (data.brightness != null && !sliderDragging) {
      el("bright-val").textContent = `${data.brightness}%`;
      el("slider-brightness").value = data.brightness;
    }

    if (data.audio && data.audio.ok && !sliderDragging) {
      el("vol-val").textContent = data.audio.muted ? "MUTED" : `${data.audio.volume}%`;
      el("slider-volume").value = data.audio.volume;
      el("btn-mute").textContent = data.audio.muted ? "UNMUTE" : "MUTE";
    }

    if (data.active_window) {
      el("active-win").textContent = data.active_window;
    }

    if (Array.isArray(data.processes)) {
      const plist = el("proc-list");
      plist.innerHTML = "";
      data.processes.slice(0, 5).forEach((p) => {
        const row = document.createElement("div");
        row.className = "proc-row";
        row.innerHTML = `<span class="truncate">${p.name}</span><strong>${p.memory_mb} MB</strong>`;
        plist.appendChild(row);
      });
    }

    if (state) {
      if (state.mode) setDaemonState(state.mode);
      if (state.stt_device) el("lat-stt").textContent = String(state.stt_device).toUpperCase();
    }
  }

  function handleDaemonEvent(evName, payload) {
    if (evName === "daemon_state" && payload.mode) {
      setDaemonState(payload.mode);
    } else if (evName === "mic_frame") {
      const rms = Number(payload.rms || 0);
      const vad = Number(payload.vad_prob || 0);
      liveAudioEnergy = Math.max(0.03, Math.min(1.0, rms * 10.0 + vad * 0.4));
      scopeHistory.push(liveAudioEnergy);
      if (scopeHistory.length > 120) scopeHistory.shift();
      el("mic-metrics").textContent = `${rms.toFixed(3)} / ${vad.toFixed(2)}`;
      el("bar-vad").style.width = `${Math.min(100, vad * 100)}%`;
    } else if (evName === "transcript") {
      const role = payload.role === "user" ? "user" : "jarvis";
      const tag = role === "user" ? "YOU" : `JARVIS${payload.path ? " • " + payload.path.toUpperCase() : ""}`;
      appendFeed(role, tag, payload.text || "");
      if (typeof payload.elapsed_ms === "number") {
        el("lat-route").textContent = `${payload.elapsed_ms} ms`;
      }
    } else if (evName === "tool_call") {
      appendFeed("tool", "TOOL", `${payload.name} (${payload.ok ? "OK" : "ERR"})`);
    } else if (evName === "barge_in") {
      appendFeed("tool", "BARGE-IN", `Output flushed in ${payload.flush_ms} ms`);
      liveAudioEnergy = 0.05;
    } else if (evName === "confirm_prompt") {
      if (payload.active) {
        el("confirm-msg").textContent = payload.prompt || "Confirm irreversible action?";
        el("confirm-banner").classList.remove("hidden");
      } else {
        el("confirm-banner").classList.add("hidden");
      }
    }
  }

  function sendWs(obj) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify(obj));
    } else {
      fetch("/api/command", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(obj),
      }).catch(() => {});
    }
  }

  function connectWebSocket() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws`);
    ws.onopen = () => {
      el("ws-status").textContent = "LIVE LINK";
    };
    ws.onmessage = (evt) => {
      try {
        const msg = JSON.parse(evt.data);
        if (msg.type === "telemetry") applyTelemetry(msg.data, msg.state);
        else if (msg.type === "event") handleDaemonEvent(msg.event, msg.data || {});
      } catch (e) {
        console.error("WS parse error:", e);
      }
    };
    ws.onclose = () => {
      el("ws-status").textContent = "RECONNECTING";
      setTimeout(connectWebSocket, 1200);
    };
  }

  // Interactive HUD controls
  el("slider-volume").addEventListener("input", (e) => {
    sliderDragging = true;
    el("vol-val").textContent = `${e.target.value}%`;
  });
  el("slider-volume").addEventListener("change", (e) => {
    sliderDragging = false;
    sendWs({ type: "action", action: "set_volume", value: Number(e.target.value) });
  });

  el("slider-brightness").addEventListener("input", (e) => {
    sliderDragging = true;
    el("bright-val").textContent = `${e.target.value}%`;
  });
  el("slider-brightness").addEventListener("change", (e) => {
    sliderDragging = false;
    sendWs({ type: "action", action: "set_brightness", value: Number(e.target.value) });
  });

  el("btn-mute").addEventListener("click", () => sendWs({ type: "action", action: "toggle_mute" }));
  el("btn-cam-reset").addEventListener("click", () => holo.resetCamera());
  el("btn-fullscreen").addEventListener("click", () => {
    if (!document.fullscreenElement) document.documentElement.requestFullscreen().catch(() => {});
    else document.exitFullscreen().catch(() => {});
  });

  el("btn-4k").addEventListener("click", () => {
    const next = !holo.ultra4k;
    holo.setUltra4k(next);
    el("btn-4k").classList.toggle("active", next);
  });

  // Enable 4K supersampling button toggle state initially
  holo.setUltra4k(true);

  document.querySelectorAll("[data-action]").forEach((btn) => {
    btn.addEventListener("click", () => {
      const action = btn.dataset.action;
      sendWs({
        type: "action",
        action,
        position: btn.dataset.pos,
        command: btn.dataset.cmd,
        app: btn.dataset.app,
      });
    });
  });

  el("btn-confirm-yes").addEventListener("click", () => {
    sendWs({ type: "action", action: "confirm_decision", approved: true });
    el("confirm-banner").classList.add("hidden");
  });
  el("btn-confirm-no").addEventListener("click", () => {
    sendWs({ type: "action", action: "confirm_decision", approved: false });
    el("confirm-banner").classList.add("hidden");
  });

  el("cmd-form").addEventListener("submit", (e) => {
    e.preventDefault();
    const input = el("cmd-input");
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    sendWs({ type: "command", text });
  });

  // Main 60fps Animation Loop
  function tick(nowMs) {
    if (liveStateMode === "speaking") {
      liveAudioEnergy = 0.35 + 0.35 * Math.abs(Math.sin(nowMs * 0.014));
    } else {
      liveAudioEnergy *= 0.94;
      if (liveAudioEnergy < 0.04) liveAudioEnergy = 0.04;
    }
    scopeHistory.push(liveAudioEnergy);
    if (scopeHistory.length > 120) scopeHistory.shift();

    holo.setTelemetry({
      stateMode: liveStateMode,
      audioEnergy: liveAudioEnergy,
      cpuLoad: liveCpuLoad,
      gpuLoad: liveGpuLoad,
    });
    holo.render(nowMs);
    drawOscilloscope(nowMs);

    el("hud-clock").textContent = new Date().toLocaleTimeString("en-GB", { hour12: false });
    el("hud-fps").textContent = String(holo.fps);
    el("render-res").textContent = `${glCanvas.width}×${glCanvas.height}`;

    requestAnimationFrame(tick);
  }

  connectWebSocket();
  requestAnimationFrame(tick);
})();
