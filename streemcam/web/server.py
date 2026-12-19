import asyncio
import contextlib
import hashlib
import logging
import time
from pathlib import Path
from urllib.parse import urlencode

import anyio
import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.websockets import WebSocketDisconnect
from websockets.asyncio.client import connect as ws_connect
from websockets.exceptions import WebSocketException as UpstreamError

from ..access import Access, AccessDenied
from ..catalog import Catalog
from ..config import Config
from ..go2rtc_config import LIVE_SUFFIX
from ..go2rtc_sync import compat_name
from ..identity import Identity
from ..imou.usage import MAX_REPORT_BYTES
from ..recording.archive import Archive
from ..streams import StreamLimitError, StreamRegistry, TranscodeLimiter
from ..tg_auth import TgAuthError
from ..tokens import TokenError

log = logging.getLogger(__name__)

GO2RTC_JS = {"video-rtc.js", "video-stream.js"}
STATIC_DIR = Path(__file__).parent / "static"
ARCHIVE_CHUNK_SIZE = 64 * 1024
VERSIONED_ASSETS = ("app.js", "style.css", "web.js", "web.css")


def _index_html(page: str = "index.html") -> str:
    """index.html со ссылками на app.js/style.css вида ?v=<хеш>: WebView Telegram кеширует статику,
    и без смены адреса после деплоя открывается старый интерфейс."""
    html = (STATIC_DIR / page).read_text(encoding="utf-8")
    for name in VERSIONED_ASSETS:
        digest = hashlib.sha256((STATIC_DIR / name).read_bytes()).hexdigest()[:10]
        html = html.replace(f"/static/{name}\"", f"/static/{name}?v={digest}\"")
    return html


async def _stream_file(path: Path, size: int):
    """Отдаёт ровно `size` байт файла чанками, даже если файл продолжает расти
    (ffmpeg дописывает текущий час) — иначе Starlette FileResponse без Range
    читает до EOF мимо Content-Length, взятого из stat при построении ответа."""
    f = await anyio.to_thread.run_sync(open, path, "rb")
    try:
        remaining = size
        while remaining > 0:
            chunk = await anyio.to_thread.run_sync(f.read, min(ARCHIVE_CHUNK_SIZE, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk
    finally:
        await anyio.to_thread.run_sync(f.close)


def default_upstream(go2rtc_url: str):
    ws_base = "ws" + go2rtc_url[4:] if go2rtc_url.startswith("http") else go2rtc_url

    def connect(src: str):
        return ws_connect(f"{ws_base}/api/ws?{urlencode({'src': src})}", max_size=None)
    return connect


async def _pump(ws: WebSocket, upstream, kicked: asyncio.Event) -> bool:
    """Relay messages between the client and go2rtc until either side ends.

    Returns True iff go2rtc caused the end (an error, or its stream closing) —
    the caller then closes the client socket with 1011. A kick always takes
    precedence over that (checked by the caller via `kicked.is_set()`), and
    client-side endings (disconnect, or an error sending to the client) are
    never reported as a go2rtc error.
    """
    async def client_to_upstream():
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                return
            if msg.get("text") is not None:
                await upstream.send(msg["text"])
            elif msg.get("bytes") is not None:
                await upstream.send(msg["bytes"])

    async def upstream_to_client():
        async for msg in upstream:
            if isinstance(msg, bytes):
                await ws.send_bytes(msg)
            else:
                await ws.send_text(msg)
        # go2rtc ended the stream without an error — still a go2rtc-caused end.
        raise UpstreamError("go2rtc closed the stream")

    client_task = asyncio.create_task(client_to_upstream())
    upstream_task = asyncio.create_task(upstream_to_client())
    kicked_task = asyncio.create_task(kicked.wait())
    tasks = [client_task, upstream_task, kicked_task]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if kicked.is_set():
            return False
        if upstream_task.done() and not upstream_task.cancelled() and upstream_task.exception() is not None:
            log.debug("upstream stream ended: %r", upstream_task.exception())
            return True
        if client_task.done() and not client_task.cancelled() and client_task.exception() is not None:
            log.debug("client stream ended: %r", client_task.exception())
        return False
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class TgSessionIn(BaseModel):
    init_data: str


class LinkIn(BaseModel):
    t: str


class TrafficIn(BaseModel):
    bytes: int = Field(ge=0, le=MAX_REPORT_BYTES)


REFRESH_MIN_SECONDS = 30


def _denied(ident: Identity) -> JSONResponse:
    return JSONResponse({"error": "not_allowed", "user_id": ident.user_id}, status_code=403)


def create_app(cfg: Config, catalog: Catalog, access: Access, monitor, registry: StreamRegistry,
               http: httpx.AsyncClient, upstream_connect=None, archive: Archive | None = None,
               refresh_status=None, tg_username=None, imou_live=None, imou_traffic=None) -> FastAPI:
    """tg_username — async-функция, возвращающая имя бота (для кнопки «Войти через Telegram» на сайте).
    imou_live — async-функция device_id → адрес живого HLS в облаке Imou (браузер играет его напрямую).
    imou_traffic — счётчик трафика Imou (TrafficMeter): браузер сообщает, сколько скачал из облака напрямую."""
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    index_html = _index_html()
    web_html = _index_html("web.html")
    refresh_lock = asyncio.Lock()
    last_refresh: list[float] = []
    upstream_connect = upstream_connect or default_upstream(cfg.go2rtc_url)
    transcodes = TranscodeLimiter(cfg.max_transcodes)

    def current_user(request: Request, s: str | None = None) -> Identity:
        token = s
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            token = auth[7:].strip()
        if not token:
            raise HTTPException(401, "no session")
        try:
            return access.check_session(token)
        except TokenError:
            raise HTTPException(401, "invalid session") from None
        except AccessDenied:
            raise HTTPException(403, "not allowed") from None

    @app.post("/api/tg/session")
    async def tg_session(body: TgSessionIn):
        try:
            ident = access.login_telegram(body.init_data)
        except TgAuthError:
            return JSONResponse({"error": "invalid_init_data"}, status_code=401)
        except AccessDenied as e:
            return _denied(e.identity)
        return {"token": access.issue_session(ident)}

    @app.post("/api/link/redeem")
    async def link_redeem(body: LinkIn, web: int = 0):
        try:
            ident = access.redeem_link_token(body.t)
        except TokenError:
            return JSONResponse({"error": "invalid_link"}, status_code=401)
        except AccessDenied as e:
            return _denied(e.identity)
        hours = cfg.web_session_days * 24 if web else None
        return {"token": access.issue_session(ident, hours)}

    @app.get("/api/web/config")
    async def web_config():
        username = None
        if tg_username is not None:
            try:
                username = await tg_username()
            except Exception as e:  # бот недоступен — сайт всё равно пускает по ссылке из /web
                log.warning("cannot get telegram bot username: %s", e)
        return {"bot": username}

    @app.post("/api/web/login")
    async def web_login_start():
        username = await tg_username() if tg_username is not None else None
        if not username:
            raise HTTPException(503, "telegram bot unavailable")
        code = access.start_web_login()
        return {"code": code, "bot": username, "ttl": access.WEB_LOGIN_TTL}

    @app.get("/api/web/login/{code}")
    async def web_login_poll(code: str):
        try:
            ident = access.poll_web_login(code)
        except TokenError:
            return JSONResponse({"error": "expired"}, status_code=410)
        if ident is None:
            return {"status": "pending"}
        return {"token": access.issue_session(ident, cfg.web_session_days * 24)}

    @app.post("/api/tg/widget")
    async def tg_widget(body: dict):
        try:
            ident = access.login_telegram_widget(body)
        except TgAuthError:
            return JSONResponse({"error": "invalid_widget_data"}, status_code=401)
        except AccessDenied as e:
            return _denied(e.identity)
        return {"token": access.issue_session(ident, cfg.web_session_days * 24)}

    def balances(user: Identity) -> dict:
        """Оценка баланса Imou по домам сайта (дом, все камеры которого из одного аккаунта) — только админам."""
        if imou_traffic is None or not access.is_admin(user):
            return {}
        by_account = {}
        for it in imou_traffic.report():
            if it["usd"] is not None:
                low = it["usd"] < max(imou_traffic.low_usd, 2 * it["day_usd"])
                by_account[it["account"]] = {"usd": round(it["usd"], 2), "low": low}
        return {home: by_account[acc] for home, acc in imou_traffic.homes().items() if acc in by_account}

    def cameras_payload(user: Identity) -> dict:
        return {
            "balances": balances(user),
            "player_mode": cfg.player_mode,
            "max_streams": cfg.max_streams_per_user,
            "max_transcodes": cfg.max_transcodes,
            "recording": archive is not None,
            "cameras": [{"id": c.id, "name": c.name, "kind": c.kind, "online": monitor.is_online(c.id),
                         "home": c.home}
                        for c in catalog.all()],
        }

    @app.get("/api/cameras")
    async def cameras(user: Identity = Depends(current_user)):
        return cameras_payload(user)

    @app.post("/api/cameras/refresh")
    async def cameras_refresh(user: Identity = Depends(current_user)):
        """Кнопка «обновить» в доме: заново спросить облака о статусе камер (не чаще раза в REFRESH_MIN_SECONDS)."""
        if refresh_status is not None:
            async with refresh_lock:
                now = time.monotonic()
                if not last_refresh or now - last_refresh[0] >= REFRESH_MIN_SECONDS:
                    last_refresh[:] = [now]
                    await refresh_status()
        return cameras_payload(user)

    @app.get("/api/snapshot/{cam_id}")
    async def snapshot(cam_id: str, user: Identity = Depends(current_user)):
        data = monitor.snapshot(cam_id) if catalog.get(cam_id) else None
        if data is None:
            raise HTTPException(404, "no snapshot")
        return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.get("/api/live/{cam_id}")
    async def live_direct(cam_id: str, user: Identity = Depends(current_user)):
        """Облачная камера Imou: адрес HLS облака, чтобы браузер играл его сам, как ссылка облака, — так видео
        стартует быстрее, чем через пересборку потока на сервере. Адрес тот же, что берёт сервер (кэш, без лишних
        запросов к API). Нет адреса — 404, и сайт играет поток сервера."""
        cam = catalog.get(cam_id)
        if cam is None or cam.kind != "imou" or imou_live is None or not cam.device_id:
            raise HTTPException(404, "no direct stream")
        if monitor.is_online(cam_id) is False:
            raise HTTPException(410, "camera offline")
        try:
            url = await imou_live(cam.device_id)
        except Exception as e:  # noqa: BLE001 — облако недоступно: сайт перейдёт на поток сервера
            log.info("direct live for %s failed: %r", cam_id, e)
            raise HTTPException(404, "no direct stream") from None
        if not isinstance(url, str) or not url.startswith("https://"):
            raise HTTPException(404, "no direct stream")
        return JSONResponse({"hls": url}, headers={"Cache-Control": "no-store"})

    @app.post("/api/live/{cam_id}")
    async def live_traffic(cam_id: str, body: TrafficIn, user: Identity = Depends(current_user)):
        """Браузер сообщает, сколько байт видео скачал из облака напрямую: этот трафик Imou тоже платный,
        а сервер его не видит. Нужен для оценки баланса (/balance)."""
        cam = catalog.get(cam_id)
        if cam is None or cam.kind != "imou" or not cam.device_id:
            raise HTTPException(404, "not an imou camera")
        if imou_traffic is not None:
            imou_traffic.add(cam.device_id, body.bytes)
        return Response(status_code=204)

    def _archive() -> Archive:
        if archive is None:
            raise HTTPException(404, "recording disabled")
        return archive

    @app.get("/api/archive/{cam_id}/days")
    async def archive_days(cam_id: str, user: Identity = Depends(current_user)):
        days = _archive().days(cam_id)
        if days is None:
            raise HTTPException(404, "unknown camera")
        return {"days": days}

    @app.get("/api/archive/{cam_id}/{day}")
    async def archive_hours(cam_id: str, day: str, user: Identity = Depends(current_user)):
        hours = _archive().hours(cam_id, day)
        if hours is None:
            raise HTTPException(404, "not found")
        return {"hours": [{"name": e.name, "hour": e.hour, "size": e.size, "recording": e.recording}
                          for e in hours]}

    @app.get("/api/archive/{cam_id}/{day}/{name}.mp4")
    async def archive_file(request: Request, cam_id: str, day: str, name: str, download: int = 0,
                           user: Identity = Depends(current_user)):
        path = _archive().file(cam_id, day, name)
        if path is None:
            raise HTTPException(404, "not found")
        filename = f"{cam_id}_{day}_{name}.mp4" if download else None
        if request.headers.get("range"):
            # Bounded read (206) — Starlette's Range handling is safe against growth.
            if filename:
                return FileResponse(path, media_type="video/mp4", filename=filename)
            return FileResponse(path, media_type="video/mp4")
        size = path.stat().st_size
        headers = {"Content-Length": str(size), "Accept-Ranges": "bytes"}
        if filename:
            headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return StreamingResponse(_stream_file(path, size), media_type="video/mp4", headers=headers)

    @app.get("/go2rtc/{name}")
    async def go2rtc_js(name: str):
        if name not in GO2RTC_JS:
            raise HTTPException(404)
        r = await http.get(f"/{name}")
        if r.status_code != 200:
            raise HTTPException(502, "go2rtc unavailable")
        return Response(r.content, media_type="application/javascript",
                        headers={"Cache-Control": "public, max-age=3600"})

    @app.websocket("/api/ws")
    async def ws_proxy(ws: WebSocket, src: str = "", s: str = "", compat: int = 0):
        try:
            ident = access.check_session(s)
        except TokenError:
            await ws.close(code=4401)
            return
        except AccessDenied:
            await ws.close(code=4403)
            return
        cam = catalog.get(src)
        if cam is None:
            await ws.close(code=4404)
            return
        if monitor.is_online(src) is False:
            await ws.close(code=4410)  # офлайн-камеру не будим: облако и go2rtc не дёргаем
            return
        if compat:
            upstream_name = compat_name(src)
        elif cam.kind == "tuya":
            upstream_name = src + LIVE_SUFFIX
        else:
            upstream_name = src
        if compat and not transcodes.try_acquire():
            await ws.close(code=4430)
            return

        kicked = asyncio.Event()

        async def closer():
            kicked.set()

        try:
            registry.acquire(ident, closer)
        except StreamLimitError:
            if compat:
                transcodes.release()
            await ws.close(code=4429)
            return

        close_code = 1000
        try:
            await ws.accept()
            async with upstream_connect(upstream_name) as upstream:
                if await _pump(ws, upstream, kicked):
                    close_code = 1011
        except (WebSocketDisconnect, UpstreamError, OSError) as e:
            log.info("stream %s for %s ended: %r", upstream_name, ident, e)
            close_code = 1011
        finally:
            registry.release(ident, closer)
            if compat:
                transcodes.release()
        if kicked.is_set():
            close_code = 4403  # kick always takes precedence
        with contextlib.suppress(Exception):
            await ws.close(code=close_code)

    @app.get("/")
    async def index():
        return HTMLResponse(index_html, headers={"Cache-Control": "no-cache"})

    @app.get("/web")
    async def web_index():
        return HTMLResponse(web_html, headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    return app
