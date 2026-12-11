// Живое видео облачных камер Imou прямо из облака, как по ссылке облака: браузер сам берёт HLS,
// без пересборки потока на сервере, поэтому видео стартует быстрее. Нужен браузер, умеющий H.265:
// Chrome/Edge с аппаратным H.265 и Safari (через hls.js или свой HLS). Если браузер не умеет,
// облако не дало адрес, случилась ошибка или видео не пошло за START_TIMEOUT_MS — играет обычный
// плеер сервера (go2rtc), как раньше.
const HEVC = 'video/mp4; codecs="hvc1.1.6.L120.90"';
const START_TIMEOUT_MS = 12000;
const HLS_CONFIG = {
  liveSyncDurationCount: 2,   // старт за два сегмента (~8 с) до живого края: сегменты уже лежат в облаке
  maxBufferLength: 10,
  backBufferLength: 10,
  startFragPrefetch: true,
  enableWorker: true,
};

let hlsScript = null;
function loadHls() {
  if (window.Hls) return Promise.resolve(window.Hls);
  hlsScript ||= new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = "/static/hls.min.js";
    s.onload = () => resolve(window.Hls);
    s.onerror = () => { hlsScript = null; reject(new Error("hls.js")); };
    document.head.append(s);
  });
  return hlsScript;
}

function mseHevc() {
  const MS = window.ManagedMediaSource || window.MediaSource;
  try { return Boolean(MS?.isTypeSupported?.(HEVC)); } catch { return false; }
}

function nativeHls() {
  return Boolean(document.createElement("video").canPlayType("application/vnd.apple.mpegurl"));
}

// Стоит ли пробовать облако напрямую в этом браузере.
export function cloudPlayable() {
  return mseHevc() || nativeHls();
}

class CloudStream extends HTMLElement {
  constructor() {
    super();
    this.own = document.createElement("video");
    this.own.muted = true;
    this.own.playsInline = true;
    this.own.autoplay = true;
    this.own.controls = false;
    this.hls = null;
    this.inner = null;      // плеер сервера после перехода
    this.liveUrl = "";      // адрес /api/live/… (задаёт сайт)
    this.fallback = null;   // () => элемент плеера сервера
    this.stopped = false;
    this.timer = null;
  }

  // кнопки звука и «во весь экран» работают с тем <video>, что играет сейчас
  get video() {
    return this.inner ? this.inner.video : this.own;
  }

  connectedCallback() {
    clearTimeout(this.leaveTimer);
    if (this.started) return;
    this.started = true;
    const poster = this.getAttribute("poster");
    if (poster) this.own.poster = poster;
    this.append(this.own);
    this.start();
  }

  async start() {
    try {
      const r = await fetch(this.liveUrl, { cache: "no-store" });
      if (!r.ok) throw new Error(`live ${r.status}`);
      const { hls: url } = await r.json();
      if (!url) throw new Error("no url");
      if (this.stopped) return;
      this.timer = setTimeout(() => this.fail(), START_TIMEOUT_MS);
      this.own.addEventListener("playing", () => clearTimeout(this.timer), { once: true });
      if (mseHevc()) {
        const Hls = await loadHls();
        if (this.stopped) return;
        if (!Hls?.isSupported()) throw new Error("hls.js unsupported");
        const hls = this.hls = new Hls(HLS_CONFIG);
        hls.on(Hls.Events.ERROR, (_, data) => { if (data.fatal) this.fail(); });
        hls.loadSource(url);
        hls.attachMedia(this.own);
      } else {
        this.own.addEventListener("error", () => this.fail(), { once: true });
        this.own.src = url;
      }
      this.own.play().catch(() => {});
    } catch (e) {
      this.fail();
    }
  }

  dropOwn() {
    clearTimeout(this.timer);
    if (this.hls) { this.hls.destroy(); this.hls = null; }
    this.own.pause();
    this.own.removeAttribute("src");
    this.own.load?.();
  }

  fail() {
    if (this.stopped || this.inner) return;
    const muted = this.own.muted;
    const volume = this.own.volume;
    this.dropOwn();
    this.own.remove();
    this.inner = this.fallback?.() || null;
    if (this.inner) {
      this.append(this.inner);
      const keep = () => { if (this.inner?.video) { this.inner.video.muted = muted; this.inner.video.volume = volume; } };
      keep();
      requestAnimationFrame(keep);
    }
  }

  ondisconnect() {
    this.stopped = true;
    this.dropOwn();
    this.inner?.ondisconnect?.();
  }

  // убрали со страницы (не просто переставили) — останавливаем, чтобы не качать платный трафик зря
  disconnectedCallback() {
    this.leaveTimer = setTimeout(() => { if (!this.isConnected) this.ondisconnect(); }, 3000);
  }
}

if (!customElements.get("cloud-stream")) customElements.define("cloud-stream", CloudStream);
