import "/static/player.js";

const $ = (sel) => document.querySelector(sel);
const tg = window.Telegram?.WebApp;
let token = null;
let info = null;
let currentCams = [];
// Перекодирование в H.264 (compat=1) из интерфейса убрано по просьбе пользователя; сервер его по-прежнему умеет.
const compat = false;

function store(key, value) {
  try { sessionStorage.setItem(key, value); } catch {}
}
function load(key) {
  try { return sessionStorage.getItem(key); } catch { return null; }
}

// go2rtc закрывает WebSocket video-stream'а только через 5с после отсоединения
// от DOM (DISCONNECT_TIMEOUT), а сам video-rtc переподключается через 15с.
// Если сразу открыть новую камеру, старое соединение ещё живо и может упереться
// в лимит max_streams_per_user. Поэтому перед заменой #viewer явно отключаем
// все текущие плееры.
function stopPlayers() {
  for (const el of document.querySelectorAll("#viewer video-stream, #cams video-stream")) {
    el.ondisconnect?.();
  }
}

function stopPlayersIn(root) {
  for (const el of root.querySelectorAll("video-stream")) el.ondisconnect?.();
}

// VideoRTC creates its internal <video> element when it is connected to the
// document; that can happen a tick after we set .src, so try immediately and
// again on the next frame.
function muteWhenReady(el) {
  const apply = () => { if (el.video) el.video.muted = true; };
  apply();
  requestAnimationFrame(apply);
}

function showMessage(text) {
  stopPlayers();
  hideArchive();
  $("#message").textContent = text;
  $("#message").hidden = false;
  $("#cams").hidden = true;
  $("#viewer").hidden = true;
  $("#viewer").replaceChildren();
  $("#back").hidden = true;
  $("#grid").hidden = true;
  $("#mode-archive").hidden = true;
}

async function api(path, options = {}) {
  const headers = { "Content-Type": "application/json", ...(options.headers || {}) };
  if (token) headers.Authorization = `Bearer ${token}`;
  return fetch(path, { ...options, headers });
}

async function login() {
  const params = new URLSearchParams(location.search);
  let r;
  if (tg && tg.initData) {
    tg.ready();
    tg.expand();
    r = await api("/api/tg/session", { method: "POST", body: JSON.stringify({ init_data: tg.initData }) });
  } else if (params.get("t")) {
    r = await api("/api/link/redeem", { method: "POST", body: JSON.stringify({ t: params.get("t") }) });
    history.replaceState(null, "", location.pathname + location.hash);
  } else {
    token = load("sc_token");
    // открыли в обычном браузере без ссылки — там есть сайт со входом через Telegram
    if (!token) location.replace("/web");
    return Boolean(token);
  }
  const data = await r.json().catch(() => ({}));
  if (r.ok) {
    token = data.token;
    store("sc_token", token);
    return true;
  }
  if (r.status === 403) {
    showMessage(`Нет доступа. Ваш ID: ${data.user_id}. Передайте его администратору.`);
  } else {
    showMessage("Ссылка недействительна или устарела. Запросите новую командой /cams.");
  }
  return false;
}

async function refresh() {
  const r = await api("/api/cameras");
  if (r.status === 401 || r.status === 403) {
    token = null;
    store("sc_token", "");
    showMessage(r.status === 403 ? "Доступ отозван." : "Сессия истекла. Запросите новую ссылку командой /cams.");
    return false;
  }
  if (!r.ok) return true;
  try {
    info = await r.json();
  } catch {
    return true;
  }
  return true;
}

function snapshotUrl(id) {
  return `/api/snapshot/${encodeURIComponent(id)}?s=${encodeURIComponent(token)}&_=${Date.now()}`;
}

function streamUrl(id) {
  const extra = compat ? "&compat=1" : "";
  return `${location.origin}/api/ws?src=${encodeURIComponent(id)}&s=${encodeURIComponent(token)}${extra}`;
}

function statusText(online) {
  return online === true ? "онлайн" : online === false ? "офлайн" : "проверяется";
}

function cardSnapshotImg(cam) {
  const img = document.createElement("img");
  img.alt = cam.name;
  img.src = snapshotUrl(cam.id);
  img.onerror = () => { img.removeAttribute("src"); };
  return img;
}

// Останавливает inline-плеер карточки и возвращает снимок вместо видео.
function stopInlineCard(li, cam) {
  const video = li.querySelector("video-stream");
  if (video) {
    video.ondisconnect?.();
    video.replaceWith(cardSnapshotImg(cam));
  }
  li.querySelector(".card-bar")?.remove();
}

function inlineCardBar(li, cam, video) {
  const bar = document.createElement("div");
  bar.className = "card-bar";
  const stop = document.createElement("button");
  stop.textContent = "⏹";
  stop.title = "Остановить";
  stop.onclick = (ev) => { ev.stopPropagation(); stopInlineCard(li, cam); };
  const mute = document.createElement("button");
  mute.textContent = "🔇";
  mute.title = "Звук";
  mute.onclick = (ev) => {
    ev.stopPropagation();
    if (!video.video) return;
    video.video.muted = !video.video.muted;
    mute.textContent = video.video.muted ? "🔇" : "🔊";
  };
  const full = document.createElement("button");
  full.textContent = "⛶";
  full.title = "Во весь экран";
  full.onclick = (ev) => {
    ev.stopPropagation();
    li.requestFullscreen?.() ?? li.webkitRequestFullscreen?.();
  };
  bar.append(stop, mute, full);
  return bar;
}

// Запускает видео прямо внутри карточки, заменяя снимок <video-stream>,
// muted по умолчанию; другие карточки не затрагиваются.
function playInlineCard(li, cam) {
  if (li.querySelector("video-stream")) return; // уже играет — повторный клик по видео не перезапускает
  const img = li.querySelector("img");
  const video = document.createElement("video-stream");
  video.setAttribute("poster", snapshotUrl(cam.id));
  video.className = "card-video";
  video.mode = info.player_mode;
  video.src = streamUrl(cam.id);
  img.replaceWith(video);
  li.appendChild(inlineCardBar(li, cam, video));
  muteWhenReady(video);
}

const NO_HOME = "Другие камеры";
// Раскрытые дома живут только в памяти: по умолчанию все свёрнуты,
// но периодическая перерисовка списка не должна их сворачивать.
const openHomes = new Set();
// Режим Live: в списке только дома; раскрытый дом сразу показывает видео всех своих онлайн-камер.
// Раскрыт не больше одного дома — иначе упрёмся в лимит потоков на пользователя.
let liveMode = false;
let liveHome = null;

function liveCards(cams) {
  const online = cams.filter((c) => c.online !== false);
  const shown = online.slice(0, info.max_streams);
  const items = shown.map((cam) => {
    const li = document.createElement("li");
    li.className = "live-cam";
    li.dataset.camId = cam.id;
    li.append(player(cam));
    return li;
  });
  const notes = [];
  if (online.length > shown.length) notes.push(`ещё ${online.length - shown.length} не показаны: лимит ${info.max_streams} потоков`);
  if (cams.length > online.length) notes.push(`офлайн: ${cams.length - online.length}`);
  if (!shown.length && !notes.length) notes.push("нет камер");
  if (notes.length) {
    const li = document.createElement("li");
    li.className = "live-note";
    li.textContent = notes.join(" · ");
    items.push(li);
  }
  return items;
}

function camCard(cam) {
  const li = document.createElement("li");
  li.className = "cam";
  li.dataset.camId = cam.id;
  if (cam.online === false) li.classList.add("offline");
  const img = cardSnapshotImg(cam);
  const caption = document.createElement("div");
  caption.className = "caption";
  caption.innerHTML = `<b></b><span class="status"></span>`;
  caption.querySelector("b").textContent = cam.name;
  caption.querySelector(".status").textContent = statusText(cam.online);
  li.append(img, caption);
  li.onclick = () => {
    if (archiveMode) { openArchive(cam); return; }
    // офлайн-камеру не запускаем: сервер её всё равно не отдаст, а облачную это зря будит
    if (li.classList.contains("offline")) return;
    playInlineCard(li, cam);
  };
  return li;
}

function homeGroups(cameras) {
  const groups = new Map();
  for (const cam of cameras) {
    const home = cam.home || NO_HOME;
    if (!groups.has(home)) groups.set(home, []);
    groups.get(home).push(cam);
  }
  // дома по алфавиту, камеры без дома — в конце
  return new Map([...groups].sort(([a], [b]) =>
    (a === NO_HOME) - (b === NO_HOME) || a.localeCompare(b, "ru")));
}

function homeSummary(cams) {
  const offline = cams.filter((c) => c.online === false).length;
  return offline ? `${cams.length} · ${offline} офлайн` : String(cams.length);
}

// Примерный баланс аккаунта Imou этого дома (сервер присылает только админам)
function showBalance(el, home) {
  const b = (info?.balances || {})[home];
  el.hidden = !b;
  if (!b) return;
  el.textContent = `Баланс Imou ≈ $${b.usd.toFixed(2)}`;
  el.classList.toggle("low", b.low);
}

function homeGroup(home, cams) {
  const group = document.createElement("li");
  group.className = "home";
  const head = document.createElement("button");
  head.className = "home-head";
  head.innerHTML = `<span class="home-name"><span class="home-title"></span><small class="home-balance" hidden></small></span><span class="home-count"></span>`;
  head.querySelector(".home-title").textContent = home;
  showBalance(head.querySelector(".home-balance"), home);
  head.querySelector(".home-count").textContent = homeSummary(cams);
  const list = document.createElement("ul");
  list.className = "home-cams";
  // карточки (и их снимки) создаются только при раскрытии дома
  const setOpen = (open) => {
    group.classList.toggle("open", open);
    head.setAttribute("aria-expanded", String(open));
    list.hidden = !open;
    list.classList.toggle("live", liveMode);
    if (open && !list.children.length) list.replaceChildren(...(liveMode ? liveCards(cams) : cams.map(camCard)));
    if (!open) {
      stopPlayersIn(list);
      list.replaceChildren();
    }
  };
  head.onclick = () => {
    if (liveMode) {
      // другой раскрытый дом сворачиваем вместе с его потоками
      liveHome = liveHome === home ? null : home;
      renderList();
      return;
    }
    const open = !openHomes.has(home);
    open ? openHomes.add(home) : openHomes.delete(home);
    setOpen(open);
  };
  setOpen(liveMode ? liveHome === home : openHomes.has(home));
  const row = document.createElement("div");
  row.className = "home-row";
  row.append(head, refreshButton());
  group.append(row, list);
  return group;
}

// Статус камер приходит из облаков раз в несколько минут; кнопка в доме спрашивает их сразу.
function refreshButton() {
  const button = document.createElement("button");
  button.className = "home-refresh";
  button.textContent = "↻";
  button.title = "Обновить онлайн";
  button.setAttribute("aria-label", "Обновить онлайн");
  button.onclick = async () => {
    for (const b of document.querySelectorAll(".home-refresh")) b.disabled = true;
    button.classList.add("busy");
    try {
      const r = await api("/api/cameras/refresh", { method: "POST" });
      if (r.ok) info = await r.json();
    } catch {
      // сеть пропала — оставляем прежний статус
    }
    if (anyCardPlaying()) {
      updateCardStatuses();
      for (const b of document.querySelectorAll(".home-refresh")) b.disabled = false;
      button.classList.remove("busy");
    } else {
      renderList();
    }
  };
  return button;
}

function renderList() {
  stopPlayers();
  const list = $("#cams");
  const groups = homeGroups(info.cameras);
  list.replaceChildren(...[...groups].map(([home, cams]) => homeGroup(home, cams)));
  $("#message").hidden = true;
  $("#viewer").hidden = true;
  $("#viewer").replaceChildren();
  list.hidden = false;
  $("#back").hidden = true;
  $("#grid").hidden = archiveMode || !info.cameras.length;
  $("#grid").textContent = liveMode ? "Камеры" : "Live";
  $("#title").textContent = archiveMode ? "Архив" : liveMode ? "Live" : "Камеры";
  $("#mode-archive").hidden = !info.recording || liveMode;
}

function anyCardPlaying() {
  return Boolean($("#cams").querySelector("video-stream"));
}

// Периодическое обновление без перерисовки: только статус/офлайн-класс и
// снимок неиграющих карточек — перерисовка убила бы активные inline-плееры.
function updateCardStatuses() {
  for (const li of $("#cams").querySelectorAll("li.cam")) {
    const cam = info.cameras.find((c) => c.id === li.dataset.camId);
    if (!cam) continue;
    li.classList.toggle("offline", cam.online === false);
    const status = li.querySelector(".status");
    if (status) status.textContent = statusText(cam.online);
    if (!li.querySelector("video-stream")) {
      const img = li.querySelector("img");
      if (img) img.src = snapshotUrl(cam.id);
    }
  }
}

function player(cam) {
  const box = document.createElement("div");
  box.className = "player";
  const video = document.createElement("video-stream");
  video.setAttribute("poster", snapshotUrl(cam.id));
  video.mode = info.player_mode;
  video.src = streamUrl(cam.id);
  const bar = document.createElement("div");
  bar.className = "bar";
  const name = document.createElement("span");
  name.textContent = cam.online === false ? `${cam.name} — камера офлайн` : cam.name;
  const retry = document.createElement("button");
  retry.textContent = "↻";
  retry.title = "Повторить";
  // VideoRTC игнорирует новый src, пока открыт старый WebSocket — сначала рвём соединение
  retry.onclick = () => { video.ondisconnect(); video.src = streamUrl(cam.id); };
  const mute = document.createElement("button");
  mute.textContent = "🔇";
  mute.title = "Звук";
  mute.onclick = () => {
    if (!video.video) return;
    video.video.muted = !video.video.muted;
    mute.textContent = video.video.muted ? "🔇" : "🔊";
  };
  const full = document.createElement("button");
  full.textContent = "⛶";
  full.title = "Во весь экран";
  full.onclick = () => (box.requestFullscreen?.() ?? box.webkitRequestFullscreen?.());
  bar.append(name, mute, retry, full);
  box.append(video, bar);
  // VideoRTC's video is muted by default, but set it explicitly since we
  // can't verify that from here (video-rtc.js is served by go2rtc, not us).
  muteWhenReady(video);
  return box;
}

function openCameras(cams) {
  stopPlayers();
  currentCams = cams;
  const viewer = $("#viewer");
  viewer.className = cams.length > 1 ? "grid" : "single";
  viewer.replaceChildren(...cams.map(player));
  viewer.hidden = false;
  $("#cams").hidden = true;
  $("#back").hidden = false;
  $("#grid").hidden = true;
  $("#title").textContent = cams.length > 1 ? "Live" : cams[0].name;
  if (cams.length === 1) history.replaceState(null, "", `#cam=${cams[0].id}`);
}

$("#back").onclick = () => { hideArchive(); stopPlayers(); history.replaceState(null, "", location.pathname); renderList(); };
$("#grid").onclick = () => {
  liveMode = !liveMode;
  liveHome = null;
  renderList();
};

async function main() {
  try {
    if (!(await login())) return;
    if (!(await refresh())) return;
    const wanted = new URLSearchParams(location.hash.slice(1)).get("cam");
    const cam = info.cameras.find((c) => c.id === wanted);
    cam ? openCameras([cam]) : renderList();
  } catch (e) {
    showMessage("Не удалось загрузить камеры. Проверьте соединение и обновите страницу.");
    return;
  }
  setInterval(async () => {
    if (!token) return;
    try {
      const ok = await refresh();
      if (!ok || $("#cams").hidden) return;
      // Не перерисовываем список, пока в нём есть играющие карточки — иначе
      // мы бы их остановили; вместо этого просто обновляем статус/снимки.
      if (anyCardPlaying()) updateCardStatuses();
      else renderList();
    } catch {
      // Ignore network errors during periodic refresh
    }
  }, 60000);
}

let archiveMode = false;

function archiveUrl(path) {
  return `/api/archive/${path}`;
}

function fileUrl(cam, day, name, download) {
  const q = `s=${encodeURIComponent(token)}${download ? "&download=1" : ""}`;
  return archiveUrl(`${encodeURIComponent(cam)}/${encodeURIComponent(day)}/${encodeURIComponent(name)}.mp4?${q}`);
}

function hideArchive() {
  const video = $("#archive-video");
  video.pause();
  video.removeAttribute("src");
  video.load();
  $("#archive").hidden = true;
}

function setArchiveMode(on) {
  archiveMode = on;
  $("#mode-archive").textContent = on ? "Камеры" : "Архив";
  hideArchive();
  renderList();
  $("#title").textContent = on ? "Архив" : "Камеры";
}

function chip(text, onClick, active) {
  const b = document.createElement("button");
  b.textContent = text;
  if (active) b.classList.add("active");
  b.onclick = onClick;
  return b;
}

function archiveEmpty(text) {
  $("#archive-empty").textContent = text;
  $("#archive-empty").hidden = false;
}

async function loadArchiveJson(path, key) {
  try {
    const r = await api(archiveUrl(path));
    if (r.status === 401 || r.status === 403) {
      token = null;
      store("sc_token", "");
      hideArchive();
      showMessage(r.status === 403 ? "Доступ отозван." : "Сессия истекла. Запросите новую ссылку командой /cams.");
      return null;
    }
    if (!r.ok) {
      archiveEmpty("Не удалось загрузить архив.");
      return null;
    }
    return (await r.json())[key];
  } catch {
    archiveEmpty("Не удалось загрузить архив. Проверьте соединение.");
    return null;
  }
}

async function openArchive(cam) {
  stopPlayers();
  $("#cams").hidden = true;
  $("#grid").hidden = true;
  $("#back").hidden = false;
  $("#title").textContent = `Архив: ${cam.name}`;
  $("#archive").hidden = false;
  $("#archive-player").hidden = true;
  $("#archive-hours").replaceChildren();
  $("#archive-empty").hidden = true;
  const days = await loadArchiveJson(`${encodeURIComponent(cam.id)}/days`, "days");
  if (days === null) return;
  $("#archive-empty").hidden = days.length > 0;
  $("#archive-empty").textContent = "Записей пока нет.";
  $("#archive-days").replaceChildren(...days.map((d) => chip(d, () => openDay(cam, d))));
  if (days.length) openDay(cam, days[0]);
}

let openDayRequestId = 0;

async function openDay(cam, day) {
  for (const b of $("#archive-days").children) b.classList.toggle("active", b.textContent === day);
  const requestId = ++openDayRequestId;
  const hours = await loadArchiveJson(`${encodeURIComponent(cam.id)}/${encodeURIComponent(day)}`, "hours");
  if (hours === null || requestId !== openDayRequestId) return;
  $("#archive-hours").replaceChildren(...hours.map((h) => {
    const label = `${h.name.slice(0, 2)}:${h.name.slice(3, 5)}${h.recording ? " •" : ""} · ${(h.size / 1e6).toFixed(0)} МБ`;
    return chip(label, (ev) => playHour(cam, day, h, ev.currentTarget));
  }));
}

function playHour(cam, day, h, button) {
  for (const b of $("#archive-hours").children) b.classList.toggle("active", b === button);
  const video = $("#archive-video");
  video.src = fileUrl(cam.id, day, h.name, false);
  video.play().catch(() => {});
  $("#archive-download").href = fileUrl(cam.id, day, h.name, true);
  $("#archive-player").hidden = false;
}

$("#mode-archive").onclick = () => setArchiveMode(!archiveMode);

main();
