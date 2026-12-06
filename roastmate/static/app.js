// Roast me / Toast me: camera, in-browser person detection, overlay and buttons.

import { PersonTracker } from "./tracker.js";

const $ = (id) => document.getElementById(id);
const el = {
  view: document.querySelector(".view"),
  stage: $("stage"),
  video: $("video"),
  frame: $("frame"),
  overlay: $("overlay"),
  notice: $("notice"),
  source: $("source"),
  sourceLabel: $("source-label"),
  stats: $("stats"),
  status: $("status"),
  caption: $("caption"),
  stateChip: $("state-chip"),
  micChip: $("mic-chip"),
  buttons: { roast: $("roast"), toast: $("toast") },
};

const COLOURS = { lock: "#3dff8f", hold: "#ffc24a", other: "#ffffff", roast: "#ff5a36", toast: "#ffd24a" };
const MIN_BOX_AREA = 0.004; // ignore specks: under 0.4 % of the frame
const SERVER_CAMERA = "server";
const STORE_KEY = "roastmate.source";

const config = await (await fetch("/api/config")).json();

// ── Camera source ─────────────────────────────────────────────────────────
// `media` is whatever the detector reads: the <video> for a browser camera, or
// the <canvas> that the server's MJPEG relay is painted onto.

const camera = { kind: null, media: null, width: 0, height: 0, stream: null, mjpeg: null, lastTime: -1 };
const frameCtx = el.frame.getContext("2d", { willReadFrequently: true });

function showNotice(html) {
  el.notice.innerHTML = html;
  el.notice.hidden = !html;
}

function stopCamera() {
  camera.stream?.getTracks().forEach((track) => track.stop());
  camera.stream = null;
  if (camera.mjpeg) camera.mjpeg.src = "";
  camera.mjpeg = null;
  camera.media = null;
  camera.kind = null;
  el.video.srcObject = null;
}

async function openBrowserCamera(deviceId) {
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: false,
    video: {
      ...(deviceId ? { deviceId: { exact: deviceId } } : {}),
      width: { ideal: 1280 },
      height: { ideal: 720 },
      frameRate: { ideal: 30 },
    },
  });
  stopCamera();
  camera.stream = stream;
  camera.kind = "browser";
  camera.media = el.video;
  el.video.hidden = false;
  el.frame.hidden = true;
  el.video.srcObject = stream;
  await el.video.play().catch(() => {});
  const track = stream.getVideoTracks()[0];
  el.sourceLabel.textContent = track.label || "Camera";
  return track.getSettings().deviceId;
}

function openServerCamera() {
  stopCamera();
  const img = new Image();
  img.src = `${config.serverCamera.url}?t=${Date.now()}`;
  camera.mjpeg = img;
  camera.kind = SERVER_CAMERA;
  camera.media = el.frame;
  el.video.hidden = true;
  el.frame.hidden = false;
  el.sourceLabel.textContent = config.serverCamera.label;
}

async function listCameras() {
  if (!navigator.mediaDevices?.enumerateDevices) return [];
  const devices = await navigator.mediaDevices.enumerateDevices();
  return devices.filter((d) => d.kind === "videoinput" && d.deviceId);
}

const isReachy = (device) => /reachy/i.test(device.label);

async function refreshPicker(activeId) {
  const cameras = await listCameras();
  el.source.replaceChildren();
  if (config.serverCamera) el.source.add(new Option(config.serverCamera.label, SERVER_CAMERA));
  cameras.forEach((d, i) => el.source.add(new Option(d.label || `Camera ${i + 1}`, d.deviceId)));
  if (activeId) el.source.value = activeId;
  el.source.parentElement.hidden = el.source.options.length < 2;
  return cameras;
}

async function startCamera(choice) {
  showNotice("");
  tracker.release();
  try {
    if (choice === SERVER_CAMERA && config.serverCamera) {
      openServerCamera();
      await refreshPicker(SERVER_CAMERA);
      return;
    }
    let active = await openBrowserCamera(choice || undefined);
    let cameras = await refreshPicker(active);
    // Labels are only readable once permission is granted, so the hunt for
    // Reachy's own camera happens after the first open.
    if (!choice) {
      const reachy = cameras.find(isReachy);
      if (reachy && reachy.deviceId !== active) {
        active = await openBrowserCamera(reachy.deviceId);
        cameras = await refreshPicker(active);
      }
    }
  } catch (error) {
    console.warn("Camera failed", error);
    if (choice !== SERVER_CAMERA && config.serverCamera && camera.kind !== SERVER_CAMERA) {
      openServerCamera();
      await refreshPicker(SERVER_CAMERA);
      return;
    }
    const denied = error?.name === "NotAllowedError";
    showNotice(
      denied
        ? "Camera access was blocked.<small>Allow the camera for this page in the address bar, then reload.</small>"
        : "No camera found.<small>Plug in Reachy Mini (or any webcam) and reload. " +
            "For a wireless Reachy start the server with <code>--camera reachy</code>.</small>",
    );
    el.sourceLabel.textContent = "No camera";
  }
}

el.source.addEventListener("change", () => {
  localStorage.setItem(STORE_KEY, el.source.value);
  startCamera(el.source.value);
});
navigator.mediaDevices?.addEventListener?.("devicechange", () => refreshPicker(el.source.value));

/** Pull the newest frame into `camera.media`. Returns true when there is a new one. */
function grabFrame(now) {
  if (camera.kind === "browser") {
    const v = el.video;
    if (v.readyState < 2 || !v.videoWidth) return false;
    camera.width = v.videoWidth;
    camera.height = v.videoHeight;
    if (v.currentTime === camera.lastTime) return false;
    camera.lastTime = v.currentTime;
    return true;
  }
  if (camera.kind === SERVER_CAMERA) {
    const img = camera.mjpeg;
    if (!img?.naturalWidth) return false;
    if (now - camera.lastTime < 30) return false; // the relay tops out near 30 fps
    camera.lastTime = now;
    if (el.frame.width !== img.naturalWidth || el.frame.height !== img.naturalHeight) {
      el.frame.width = img.naturalWidth;
      el.frame.height = img.naturalHeight;
    }
    camera.width = el.frame.width;
    camera.height = el.frame.height;
    frameCtx.drawImage(img, 0, 0);
    return true;
  }
  return false;
}

// ── Appearance signature (what the target is wearing) ─────────────────────

const probe = document.createElement("canvas");
probe.width = probe.height = 12;
const probeCtx = probe.getContext("2d", { willReadFrequently: true });

function sampleAppearance(box) {
  if (!camera.media || !camera.width) return null;
  // Torso: the middle half of the box, between 20 % and 60 % of its height.
  const sx = (box.x + box.w * 0.25) * camera.width;
  const sy = (box.y + box.h * 0.2) * camera.height;
  const sw = box.w * 0.5 * camera.width;
  const sh = box.h * 0.4 * camera.height;
  if (sw < 2 || sh < 2) return null;
  probeCtx.drawImage(camera.media, sx, sy, sw, sh, 0, 0, probe.width, probe.height);
  const { data } = probeCtx.getImageData(0, 0, probe.width, probe.height);
  const hist = new Float32Array(64);
  const step = 1 / (data.length / 4);
  for (let i = 0; i < data.length; i += 4) {
    hist[(data[i] >> 6) * 16 + (data[i + 1] >> 6) * 4 + (data[i + 2] >> 6)] += step;
  }
  return hist;
}

const tracker = new PersonTracker({ sampler: sampleAppearance });
let snapshot = tracker.snapshot();

// ── Detector ──────────────────────────────────────────────────────────────

let detector = null;
let detectorNote = "loading detector";
let createDetector = null; // (delegate) => Promise<ObjectDetector>
const SLOW_MS = 70; // a "GPU" slower than this is usually software rendering
const trial = { delegate: null, samples: [], results: {}, switching: false, settled: false };

async function useDelegate(delegate) {
  const next = await createDetector(delegate);
  detector?.close();
  detector = next;
  detectorNote = delegate;
  trial.delegate = delegate;
  trial.samples = [];
}

async function loadDetector() {
  const urls = config.detector;
  const forced = new URLSearchParams(location.search).get("delegate")?.toUpperCase();
  try {
    const { FilesetResolver, ObjectDetector } = await import(urls.bundle);
    const fileset = await FilesetResolver.forVisionTasks(urls.wasm);
    createDetector = (delegate) =>
      ObjectDetector.createFromOptions(fileset, {
        baseOptions: { modelAssetPath: urls.model, delegate },
        runningMode: "VIDEO",
        categoryAllowlist: ["person"],
        scoreThreshold: 0.35,
        maxResults: 12,
      });
    if (forced === "CPU" || forced === "GPU") {
      await useDelegate(forced);
      trial.settled = true;
      return;
    }
    try {
      await useDelegate("GPU");
    } catch (gpuError) {
      console.warn("GPU detector unavailable, using CPU", gpuError);
      await useDelegate("CPU");
      trial.settled = true;
    }
  } catch (error) {
    console.error("Detector failed to load", error);
    detectorNote = "detector unavailable";
    showNotice(
      "Person detection could not load.<small>Run <code>python -m roastmate.assets</code> once while online, " +
        "then reload.</small>",
    );
  }
}

/** Time the first detections and move to the CPU if the GPU path turns out slower. */
function judgeDelegate(ms) {
  if (trial.settled || trial.switching) return;
  trial.samples.push(ms);
  if (trial.samples.length < 8) return;
  const steady = trial.samples.slice(3); // the first runs include shader / graph warm-up
  const mean = steady.reduce((a, b) => a + b, 0) / steady.length;
  trial.results[trial.delegate] = mean;
  let next = null;
  if (trial.delegate === "GPU" && mean > SLOW_MS) next = "CPU";
  else if (trial.delegate === "CPU" && trial.results.GPU < mean) next = "GPU";
  if (!next || (next === "GPU" && trial.delegate === "CPU" && trial.results.CPU === undefined)) {
    trial.settled = true;
    return;
  }
  trial.switching = true;
  const final = next === "GPU"; // going back to the GPU is the last move
  useDelegate(next)
    .catch((error) => console.warn(`Could not switch detector to ${next}`, error))
    .finally(() => {
      trial.switching = false;
      trial.settled = final || trial.delegate !== next;
    });
}

function detect(now) {
  const result = detector.detectForVideo(camera.media, now);
  const people = [];
  for (const d of result.detections) {
    const b = d.boundingBox;
    if (!b) continue;
    const x = Math.max(0, b.originX / camera.width);
    const y = Math.max(0, b.originY / camera.height);
    const w = Math.min(1 - x, b.width / camera.width);
    const h = Math.min(1 - y, b.height / camera.height);
    if (w * h < MIN_BOX_AREA) continue;
    people.push({ x, y, w, h, score: d.categories?.[0]?.score ?? 0 });
  }
  return people;
}

// ── Overlay ───────────────────────────────────────────────────────────────

const ctx = el.overlay.getContext("2d");
const drawn = new Map(); // track id → eased box + opacity
let flash = null; // { mode, until }

function fitStage() {
  const ratio = camera.width && camera.height ? camera.width / camera.height : 16 / 9;
  const bounds = el.view.getBoundingClientRect();
  let width = bounds.width;
  let height = width / ratio;
  if (height > bounds.height) {
    height = bounds.height;
    width = height * ratio;
  }
  el.stage.style.width = `${Math.round(width)}px`;
  el.stage.style.height = `${Math.round(height)}px`;
  el.stage.style.aspectRatio = "auto";
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  const w = Math.round(width * dpr);
  const h = Math.round(height * dpr);
  if (el.overlay.width !== w || el.overlay.height !== h) {
    el.overlay.width = w;
    el.overlay.height = h;
  }
}
new ResizeObserver(fitStage).observe(el.view);

function brackets(x, y, w, h, corner, lineWidth, colour, alpha) {
  ctx.save();
  ctx.globalAlpha = alpha;
  ctx.lineWidth = lineWidth;
  ctx.lineCap = "round";
  ctx.lineJoin = "round";
  ctx.shadowColor = "rgb(0 0 0 / 0.55)";
  ctx.shadowBlur = lineWidth * 2;
  ctx.strokeStyle = colour;
  ctx.beginPath();
  for (const [px, py, dx, dy] of [
    [x, y, 1, 1],
    [x + w, y, -1, 1],
    [x + w, y + h, -1, -1],
    [x, y + h, 1, -1],
  ]) {
    ctx.moveTo(px + dx * corner, py);
    ctx.lineTo(px, py);
    ctx.lineTo(px, py + dy * corner);
  }
  ctx.stroke();
  ctx.restore();
}

function pill(text, x, y, colour, scale) {
  ctx.save();
  ctx.font = `800 ${13 * scale}px ui-rounded, "SF Pro Rounded", system-ui, sans-serif`;
  const padX = 9 * scale;
  const height = 22 * scale;
  const width = ctx.measureText(text).width + padX * 2;
  const left = Math.max(4 * scale, Math.min(el.overlay.width - width - 4 * scale, x));
  const top = Math.max(4 * scale, y - height - 8 * scale);
  ctx.fillStyle = colour;
  ctx.beginPath();
  ctx.roundRect(left, top, width, height, height / 2);
  ctx.fill();
  ctx.fillStyle = "#08080c";
  ctx.textBaseline = "middle";
  ctx.fillText(text, left + padX, top + height / 2 + scale);
  ctx.restore();
}

function render(now, dt) {
  const W = el.overlay.width;
  const H = el.overlay.height;
  const scale = W / Math.max(1, el.stage.clientWidth);
  ctx.clearRect(0, 0, W, H);

  // Ease every drawn box toward its track so brackets glide between detections.
  const ease = 1 - Math.exp(-dt / 45);
  const fade = dt / 140;
  const live = new Set();
  for (const track of snapshot.tracks) {
    live.add(track.id);
    let d = drawn.get(track.id);
    if (!d) {
      d = { ...track.box, alpha: 0 };
      drawn.set(track.id, d);
    }
    for (const k of ["x", "y", "w", "h"]) d[k] += (track.box[k] - d[k]) * ease;
    d.alpha = Math.min(1, d.alpha + fade);
    d.track = track;
  }
  for (const [id, d] of drawn) {
    if (live.has(id)) continue;
    d.alpha -= fade;
    if (d.alpha <= 0) drawn.delete(id);
  }

  const showMode = show.active ? show.mode : null;
  const flashing = showMode ? { mode: showMode, until: now + 700 } : flash && now < flash.until ? flash : null;
  const ordered = [...drawn.values()].sort((a, b) => Number(a.track.isTarget) - Number(b.track.isTarget));
  for (const d of ordered) {
    const { track } = d;
    const x = d.x * W;
    const y = d.y * H;
    const w = d.w * W;
    const h = d.h * H;
    const isTarget = track.isTarget && live.has(track.id);
    const corner = Math.max(10 * scale, Math.min(46 * scale, Math.min(w, h) * 0.2));

    if (!isTarget) {
      brackets(x, y, w, h, corner * 0.8, 2.5 * scale, COLOURS.other, d.alpha * (track.lost ? 0.35 : 0.85));
      continue;
    }

    const colour = flashing ? COLOURS[flashing.mode] : track.lost ? COLOURS.hold : COLOURS.lock;
    const breathe = track.lost ? 0.55 + 0.45 * Math.sin(now / 120) : 1;
    ctx.save();
    ctx.globalAlpha = d.alpha * (flashing ? 0.22 : 0.08) * breathe;
    ctx.fillStyle = colour;
    ctx.fillRect(x, y, w, h);
    ctx.restore();
    const pop = flashing ? 1 + 0.04 * Math.sin((now / 1400) * Math.PI * 2) : 1;
    const gx = x - (w * (pop - 1)) / 2;
    const gy = y - (h * (pop - 1)) / 2;
    brackets(gx, gy, w * pop, h * pop, corner, 5 * scale, colour, d.alpha * breathe);

    const label = flashing
      ? show.state === "locking"
        ? "SIZING YOU UP"
        : flashing.mode === "roast"
          ? "ROASTING"
          : "TOASTING"
      : track.lost
        ? `HOLDING ${((track.hold * tracker.opts.holdMs) / 1000).toFixed(1)}s`
        : snapshot.pinned
          ? "LOCKED · PINNED"
          : "LOCKED";
    pill(label, x, y, colour, scale);
  }
}

// Click a person to pin the lock on them; click empty space to go back to auto.
el.overlay.addEventListener("click", (event) => {
  const rect = el.overlay.getBoundingClientRect();
  const px = (event.clientX - rect.left) / rect.width;
  const py = (event.clientY - rect.top) / rect.height;
  const hit = snapshot.tracks
    .filter((t) => px >= t.box.x && px <= t.box.x + t.box.w && py >= t.box.y && py <= t.box.y + t.box.h)
    .sort((a, b) => a.box.w * a.box.h - b.box.w * b.box.h)[0];
  if (hit) tracker.select(hit.id);
  else tracker.release();
  snapshot = tracker.snapshot();
});

// ── Server link ───────────────────────────────────────────────────────────

let socket = null;
let lastSent = 0;

function connectSocket() {
  socket = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/tracking`);
  socket.addEventListener("close", () => setTimeout(connectSocket, 1000));
  socket.addEventListener("error", () => socket.close());
}

function currentTarget() {
  const t = snapshot.tracks.find((track) => track.isTarget);
  return t ? { id: t.id, box: t.box, lost: t.lost, pinned: snapshot.pinned } : null;
}

function publish(now) {
  if (now - lastSent < 66 || socket?.readyState !== WebSocket.OPEN) return;
  lastSent = now;
  socket.send(
    JSON.stringify({
      people: snapshot.tracks.length,
      target: currentTarget(),
      tracks: snapshot.tracks.map((t) => ({ box: t.box, lost: t.lost })),
    }),
  );
}

// ── Buttons ───────────────────────────────────────────────────────────────

let statusUntil = 0;

function setStatus(text, className = "", holdMs = 0) {
  el.status.textContent = text;
  el.status.className = `status ${className}`.trim();
  statusUntil = holdMs ? performance.now() + holdMs : 0;
}

async function fire(mode) {
  const button = el.buttons[mode];
  button.classList.remove("fired");
  void button.offsetWidth; // restart the animation
  button.classList.add("fired");

  if (show.active) {
    setStatus("Reachy is mid-performance. One at a time!", "nudge", 2000);
    return;
  }
  const target = currentTarget();
  if (!target) {
    setStatus("Nobody in view yet. Step in front of Reachy first.", "nudge", 2500);
    return;
  }
  // Hold the lock on this person for the whole performance.
  tracker.select(target.id);
  const image = config.brain ? cropTarget(target.box) : null;
  flash = { mode, until: performance.now() + 1400 };
  try {
    const response = await fetch("/api/action", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mode, target, people: snapshot.tracks.length, image }),
    });
    const body = await response.json();
    if (!body.ok) {
      flash = null;
      tracker.unpin();
      setStatus(body.message || "Reachy could not do that.", "nudge", 3500);
    } else if (!config.brain) {
      setStatus(`${body.message}. Start Roastmate with --brain to hear it.`, mode, 4000);
      setTimeout(() => tracker.unpin(), 1500);
    } else {
      // Optimistic: the brain's state event follows within a few ms.
      setShow({ state: "locking", mode });
    }
  } catch {
    flash = null;
    tracker.unpin();
    setStatus("Could not reach the Roastmate server.", "nudge", 3000);
  }
}

/** JPEG of the target: head and torso, a little wider than the box, longest side 768 px. */
function cropTarget(box) {
  if (!camera.media || !camera.width) return null;
  const padX = box.w * 0.15;
  const x0 = Math.max(0, box.x - padX);
  const x1 = Math.min(1, box.x + box.w + padX);
  const y0 = Math.max(0, box.y - box.h * 0.05);
  const y1 = Math.min(1, box.y + box.h * 0.7);
  const sw = (x1 - x0) * camera.width;
  const sh = (y1 - y0) * camera.height;
  if (sw < 8 || sh < 8) return null;
  const scale = Math.min(1, 768 / Math.max(sw, sh));
  const canvas = document.createElement("canvas");
  canvas.width = Math.round(sw * scale);
  canvas.height = Math.round(sh * scale);
  canvas.getContext("2d").drawImage(camera.media, x0 * camera.width, y0 * camera.height, sw, sh, 0, 0, canvas.width, canvas.height);
  return canvas.toDataURL("image/jpeg", 0.85).split(",")[1];
}

// ── Brain link: state, captions, frames, microphone ──────────────────────

const show = { state: config.brain ? "offline" : "standalone", mode: null, active: false, listening: "name", talking: false };
let captionTimer = null;

function setShow(update) {
  const wasActive = show.active;
  Object.assign(show, update);
  show.active = ["locking", "performing", "cooldown"].includes(show.state);
  document.body.dataset.show = show.state;
  document.body.dataset.mode = show.mode || "";
  for (const [mode, button] of Object.entries(el.buttons)) {
    button.disabled = show.active || show.state === "offline";
    button.classList.toggle("live", show.active && show.mode === mode);
  }
  el.stateChip.textContent = STATE_LABELS[show.state] || show.state;
  el.stateChip.dataset.state = show.state;
  el.micChip.hidden = !config.brain;
  el.micChip.textContent = MIC_LABELS[show.listening] + (show.listening === "push" && show.talking ? " · talking" : "");
  el.micChip.dataset.mode = show.listening;
  if (wasActive && !show.active) {
    tracker.unpin();
    flash = null;
  }
  if (show.state === "locking") showCaption("", true);
}

const STATE_LABELS = {
  standalone: "Preview (no voice)",
  offline: "Reachy offline",
  idle: "Idle",
  locking: "Looking at you",
  performing: "Speaking",
  cooldown: "Bowing",
};
const MIC_LABELS = { name: "🎙 Say “Reachy…”", push: "🎙 Hold Space to talk", off: "🎙 Mic off" };

function showCaption(text, reset = false) {
  clearTimeout(captionTimer);
  if (reset) el.caption.textContent = "";
  if (text) el.caption.textContent = text;
  el.caption.hidden = !el.caption.textContent;
}

function hideCaptionSoon(ms = 4000) {
  clearTimeout(captionTimer);
  captionTimer = setTimeout(() => {
    el.caption.hidden = true;
  }, ms);
}

function onBrainEvent(event) {
  if (event.type === "caption") {
    showCaption(event.caption);
    return;
  }
  if (event.type === "error" && event.error) {
    showCaption(event.error);
    hideCaptionSoon(5000);
  }
  if (event.state) {
    const previousState = show.state;
    setShow({
      state: event.state,
      mode: event.mode ?? (["idle", "offline"].includes(event.state) ? null : show.mode),
      listening: event.listening ?? show.listening,
      talking: event.talking ?? false,
    });
    if (event.state === "cooldown" || (event.state === "idle" && previousState !== "idle")) hideCaptionSoon();
    if (event.state === "offline") setStatus("Reachy's voice app is offline. Retrying…", "nudge", 3000);
  }
}

function connectStateSocket() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws/state`);
  ws.addEventListener("message", (message) => {
    try {
      onBrainEvent(JSON.parse(message.data));
    } catch (error) {
      console.warn("Bad state event", error);
    }
  });
  ws.addEventListener("close", () => {
    if (config.brain) setShow({ state: "offline" });
    setTimeout(connectStateSocket, 1000);
  });
  ws.addEventListener("error", () => ws.close());
}

async function postJson(url, body) {
  try {
    const response = await fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    return await response.json();
  } catch {
    return { ok: false };
  }
}

function setListening(mode, talking) {
  setShow({ listening: mode, talking: Boolean(talking) });
  postJson("/api/listening", { mode, talking: talking ?? null });
}

// A modest frame (640 px, twice a second) for "Reachy, what do you see?".
const frameCanvas = document.createElement("canvas");
let lastFrameSent = 0;
let frameInFlight = false;

function sendFrame(now) {
  if (!config.brain || frameInFlight || now - lastFrameSent < 500 || !camera.media || !camera.width) return;
  if (show.state === "offline") return;
  lastFrameSent = now;
  const scale = Math.min(1, 640 / camera.width);
  frameCanvas.width = Math.round(camera.width * scale);
  frameCanvas.height = Math.round(camera.height * scale);
  frameCanvas.getContext("2d").drawImage(camera.media, 0, 0, frameCanvas.width, frameCanvas.height);
  const image = frameCanvas.toDataURL("image/jpeg", 0.75).split(",")[1];
  frameInFlight = true;
  postJson("/api/frame", { image, label: el.sourceLabel.textContent }).finally(() => {
    frameInFlight = false;
  });
}

for (const [mode, button] of Object.entries(el.buttons)) button.addEventListener("click", () => fire(mode));

window.addEventListener("keydown", (event) => {
  if (event.metaKey || event.ctrlKey || event.altKey || event.target === el.source) return;
  const key = event.key.toLowerCase();
  if (key === " " && show.listening === "push") {
    event.preventDefault();
    if (!event.repeat && !show.talking) setListening("push", true);
    return;
  }
  if (event.repeat) return;
  if (key === "r") fire("roast");
  else if (key === "t") fire("toast");
  else if (key === "escape") {
    if (!show.active) tracker.release();
  } else if (key === "x") postJson("/api/cancel", {});
  else if (key === "m" && config.brain) {
    const order = ["name", "push", "off"];
    setListening(order[(order.indexOf(show.listening) + 1) % order.length], false);
  } else if (key === "f") document.fullscreenElement ? document.exitFullscreen() : document.documentElement.requestFullscreen();
});

window.addEventListener("keyup", (event) => {
  if (event.key === " " && show.listening === "push" && show.talking) setListening("push", false);
});

function idleStatus(now) {
  if (now < statusUntil) return;
  const target = snapshot.tracks.find((t) => t.isTarget);
  if (show.active) {
    const word = show.mode === "roast" ? "Roasting" : "Toasting";
    if (show.state === "locking") setStatus(`Reachy is sizing you up…`, show.mode);
    else if (show.state === "performing") setStatus(`${word} in progress. Brace yourself.`, show.mode);
    else setStatus(show.mode === "roast" ? "Too soon? Never." : "You heard it here first.", show.mode);
  } else if (show.state === "offline") setStatus("Reachy's voice app is offline. Retrying…", "nudge");
  else if (!detector) setStatus("Warming up Reachy's eyes");
  else if (!target) setStatus(snapshot.tracks.length ? "Finding the bravest person" : "Step in front of Reachy");
  else if (target.lost) setStatus("Lost sight of you. Holding your spot.", "ready");
  else setStatus("Locked on. Pick your fate.", "ready");
}

// ── Main loop ─────────────────────────────────────────────────────────────

const perf = { frames: 0, detectMs: 0, since: performance.now(), fps: 0, ms: 0 };
let previous = performance.now();

function tick(now) {
  const dt = Math.min(100, now - previous);
  previous = now;

  if (grabFrame(now)) {
    if (el.stage.dataset.size !== `${camera.width}x${camera.height}`) {
      el.stage.dataset.size = `${camera.width}x${camera.height}`;
      fitStage();
    }
    if (detector && !trial.switching) {
      const started = performance.now();
      try {
        snapshot = tracker.update(detect(now), now);
      } catch (error) {
        console.warn("Detection failed on this frame", error);
      }
      const took = performance.now() - started;
      perf.detectMs += took;
      perf.frames += 1;
      judgeDelegate(took);
    }
  }

  if (now - perf.since >= 1000) {
    perf.fps = Math.round((perf.frames * 1000) / (now - perf.since));
    perf.ms = perf.frames ? Math.round(perf.detectMs / perf.frames) : 0;
    perf.frames = 0;
    perf.detectMs = 0;
    perf.since = now;
    const people = snapshot.tracks.filter((t) => !t.lost).length;
    el.stats.textContent = detector
      ? `${people} ${people === 1 ? "person" : "people"} · ${perf.fps} fps · ${perf.ms} ms · ${detectorNote}`
      : detectorNote;
  }

  render(now, dt);
  publish(now);
  sendFrame(now);
  idleStatus(now);
  requestAnimationFrame(tick);
}

// Expose state for debugging and automated checks.
window.roastmate = { tracker, camera, get snapshot() { return snapshot; }, get perf() { return perf; } };

fitStage();
connectSocket();
connectStateSocket();
setShow({});
requestAnimationFrame(tick);
const saved = localStorage.getItem(STORE_KEY);
await Promise.all([loadDetector(), startCamera(config.serverCamera ? saved || SERVER_CAMERA : saved)]);
