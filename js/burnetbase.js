import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const NODE = "BurnetBaseLoadVideo";
const CSS = `
.bb{display:flex;flex-direction:column;gap:6px;width:100%;height:100%;box-sizing:border-box;padding:4px 10px;font:12px sans-serif;color:#ccc}
.bb video{flex:1 1 0;min-height:0;width:100%;object-fit:contain;background:#000;border-radius:4px;cursor:pointer}
.bb-bar{position:relative;flex:none;height:22px;background:#111;border-radius:4px;cursor:pointer;touch-action:none}
.bb-cut{position:absolute;top:0;bottom:0;background:#2f6fb5;opacity:.65}
.bb-handle{position:absolute;top:0;bottom:0;width:8px;margin-left:-4px;background:#8cc4ff;border-radius:3px;cursor:ew-resize;touch-action:none}
.bb-head{position:absolute;top:0;bottom:0;width:2px;margin-left:-1px;background:#fff;pointer-events:none}
.bb-row{flex:none;display:flex;gap:8px;align-items:center;min-height:22px}
.bb-row button{background:#333;color:#eee;border:0;border-radius:4px;padding:3px 10px;cursor:pointer}`;

const el = (tag, className, parent) => {
  const e = document.createElement(tag);
  if (className) e.className = className;
  parent?.append(e);
  return e;
};
const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
const round3 = (v) => Math.round(v * 1000) / 1000;

function setup(node) {
  const w = (name) => node.widgets.find((x) => x.name === name);
  if (!w("time_unit")) return;
  // The player below replaces ComfyUI's own preview, which can only show the whole file.
  node.hideOutputImages = true;
  // It would still fetch the full original in the background, but skips nodes that are "loading".
  Object.defineProperty(node, "isLoading", { get: () => true, set() {}, configurable: true });
  const addDOMWidget = node.addDOMWidget;
  node.addDOMWidget = function (name, ...args) {
    return name === "video-preview" ? {} : addDOMWidget.call(this, name, ...args);
  };

  const root = el("div", "bb");
  const video = el("video", "", root);
  video.playsInline = true;
  video.preload = "auto";
  const bar = el("div", "bb-bar", root);
  const cutEl = el("div", "bb-cut", bar);
  const startEl = el("div", "bb-handle", bar);
  const endEl = el("div", "bb-handle", bar);
  const head = el("div", "bb-head", bar);
  const row = el("div", "bb-row", root);
  const play = el("button", "", row);
  play.textContent = "Play cut";
  const text = el("span", "", row);

  let nativeRate = 0;
  let duration = 0;
  let progress = null; // of the small preview copy, while it is being made
  let source = null;
  let unit = w("time_unit").value;

  const seconds = () => w("time_unit").value === "seconds";
  const nth = () => Math.max(1, w("select_every_nth").value);
  const rate = () => w("force_rate").value || nativeRate || 24;
  const total = () => (Number.isFinite(video.duration) ? video.duration : duration);

  // Start and length of the cut in seconds. Length 0 = to the end.
  const read = (inSeconds) =>
    inSeconds
      ? [w("start_seconds").value, w("length_seconds").value]
      : [w("skip_first_frames").value / rate(), (w("frame_load_cap").value * nth()) / rate()];
  const write = (inSeconds, start, length) => {
    if (inSeconds) {
      w("start_seconds").value = round3(start);
      w("length_seconds").value = round3(length);
    } else {
      w("skip_first_frames").value = Math.round(start * rate());
      w("frame_load_cap").value = length > 0 ? Math.max(1, Math.round((length * rate()) / nth())) : 0;
    }
  };
  const cut = () => {
    const [start, length] = read(seconds());
    const end = length > 0 ? start + length : total();
    return [Math.min(start, total()), Math.min(end, total())];
  };

  const showUnit = () => {
    const s = seconds();
    for (const n of ["start_seconds", "length_seconds"]) w(n).hidden = !s;
    for (const n of ["skip_first_frames", "frame_load_cap"]) w(n).hidden = s;
    node.setDirtyCanvas?.(true, true);
  };

  const refresh = () => {
    const [start, end] = cut();
    const pct = (t) => `${total() ? (t / total()) * 100 : 0}%`;
    startEl.style.left = cutEl.style.left = pct(start);
    endEl.style.left = pct(end);
    cutEl.style.width = pct(Math.max(0, end - start));
    head.style.left = pct(video.currentTime || 0);
    if (!source) text.textContent = "No video selected";
    else if (progress !== null) text.textContent = `Making a light preview... ${Math.round(progress * 100)}%`;
    else if (video.error) text.textContent = "This video can't be previewed here, but it can still load.";
    else if (!total()) text.textContent = "Loading...";
    else if (end <= start) text.textContent = "The cut starts after the video ends";
    else {
      const frames = Math.max(1, Math.round(((end - start) * rate()) / nth()));
      text.textContent = `${start.toFixed(2)}s to ${end.toFixed(2)}s  |  ${(end - start).toFixed(2)}s, about ${frames} frames`;
    }
  };
  // One seek at a time: while one is running, only the newest request is remembered.
  let nextSeek = null;
  const seek = (t) => {
    if (!video.readyState) return;
    if (video.seeking) nextSeek = t;
    else video.currentTime = t;
  };
  const seekToStart = () => {
    if (total()) seek(Math.min(cut()[0], Math.max(0, total() - 0.01)));
  };
  const changed = () => {
    refresh();
    if (video.paused) seekToStart();
  };

  const load = async () => {
    const value = w("video").value;
    if (value === source) return;
    source = value;
    video.pause();
    video.removeAttribute("src");
    video.load();
    nativeRate = duration = 0;
    progress = null;
    nextSeek = null;
    refresh();
    if (!value) return;

    const [, path, type] = String(value).match(/^(.*?)(?: \[(input|output|temp)\])?$/);
    const slash = path.lastIndexOf("/");
    let file = { filename: path.slice(slash + 1), subfolder: slash < 0 ? "" : path.slice(0, slash), type: type ?? "input" };
    try {
      for (;;) {
        const response = await api.fetchApi(`/burnetbase/preview?${new URLSearchParams({ video: value })}`);
        if (source !== value) return;
        if (!response.ok) break;
        const info = await response.json();
        nativeRate = info.fps;
        duration = info.duration;
        if (info.status === "ready") file = { filename: info.filename, subfolder: info.subfolder, type: "temp" };
        if (info.status !== "working") break;
        progress = info.progress;
        refresh();
        await new Promise((resolve) => setTimeout(resolve, 700));
        if (source !== value) return;
      }
    } catch (e) {
      console.warn("[BurnetBase] could not get the preview", e);
    }
    if (source !== value) return;
    progress = null;
    video.src = api.apiURL(`/view?${new URLSearchParams(file)}`);
    refresh();
  };

  const listen = (name, fn) => {
    const widget = w(name);
    const original = widget.callback;
    widget.callback = function (...args) {
      const result = original?.apply(this, args);
      fn();
      return result;
    };
  };
  listen("video", load);
  listen("time_unit", () => {
    const now = w("time_unit").value;
    if (now !== unit) {
      const [start, length] = read(unit === "seconds");
      unit = now;
      write(seconds(), start, length);
    }
    showUnit();
    changed();
  });
  for (const n of ["force_rate", "select_every_nth", "skip_first_frames", "frame_load_cap", "start_seconds", "length_seconds"]) listen(n, changed);

  // Player: only ever plays the cut, looping it.
  const toggle = () => {
    if (!video.paused) return video.pause();
    const [start, end] = cut();
    if (video.currentTime < start - 0.05 || video.currentTime >= end - 0.05) seekToStart();
    video.play().catch(() => {});
  };
  play.onclick = video.onclick = toggle;
  video.onplay = video.onpause = () => (play.textContent = video.paused ? "Play cut" : "Pause");
  video.onloadedmetadata = changed;
  video.onerror = refresh;
  video.onseeked = () => {
    const t = nextSeek;
    nextSeek = null;
    if (t !== null) seek(t);
    refresh();
  };
  video.onended = () => {
    seekToStart();
    video.play().catch(() => {});
  };
  let ticking = 0;
  const tick = () => {
    if (!video.paused) {
      const [start, end] = cut();
      if (end > start && end < total() && video.currentTime >= end) seek(start);
      head.style.left = `${(video.currentTime / total()) * 100}%`;
    }
    ticking = requestAnimationFrame(tick);
  };
  tick();

  // Timeline: drag a handle to move that end of the cut, or drag elsewhere to scrub.
  bar.onpointerdown = (e) => {
    if (!total()) return;
    e.preventDefault();
    e.stopPropagation();
    const target = e.target;
    bar.setPointerCapture(e.pointerId);
    video.pause();
    const move = (ev) => {
      const box = bar.getBoundingClientRect();
      const t = clamp((ev.clientX - box.left) / box.width, 0, 1) * total();
      const [start, end] = cut();
      const step = nth() / rate();
      let show = t;
      if (target === startEl) {
        show = clamp(t, 0, Math.max(0, end - step));
        write(seconds(), show, read(seconds())[1] > 0 ? end - show : 0);
      } else if (target === endEl) {
        show = clamp(t, Math.min(start + step, total()), total());
        write(seconds(), start, show >= total() - 0.001 ? 0 : show - start);
      }
      seek(Math.min(show, total() - 0.01));
      refresh();
    };
    move(e);
    bar.onpointermove = move;
    bar.onpointerup = bar.onpointercancel = () => {
      bar.onpointermove = bar.onpointerup = bar.onpointercancel = null;
      app.graph.setDirtyCanvas(true, true);
      app.extensionManager?.workflow?.activeWorkflow?.changeTracker?.captureCanvasState?.();
    };
  };

  const player = node.addDOMWidget("burnet_preview", "burnet_preview", root, { serialize: false, hideOnZoom: false, getMinHeight: () => 230 });
  player.serialize = false;

  const restore = () => {
    unit = w("time_unit").value;
    showUnit();
    load();
    changed();
  };
  const onConfigure = node.onConfigure;
  node.onConfigure = function (...args) {
    onConfigure?.apply(this, args);
    restore();
  };
  const onRemoved = node.onRemoved;
  node.onRemoved = function (...args) {
    cancelAnimationFrame(ticking);
    source = null;
    video.pause();
    video.removeAttribute("src");
    video.load();
    onRemoved?.apply(this, args);
  };
  node.setSize([Math.max(node.size[0], 360), Math.max(node.size[1], node.computeSize()[1])]);
  restore();
}

app.registerExtension({
  name: "BurnetBase.LoadVideo",
  setup() {
    el("style", "", document.head).textContent = CSS;
  },
  nodeCreated(node) {
    if (node.constructor.comfyClass === NODE) setup(node);
  },
});
