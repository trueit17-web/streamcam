import os
from pathlib import Path
from urllib.parse import quote, urlencode

import yaml

from .catalog import CameraInfo
from .config import Config, DahuaCamera, RtspCamera, TapoCamera, XiaomiCamera

COMPAT_SUFFIX = "~h264"
REC_SUFFIX = "~rec"
LIVE_SUFFIX = "~live"
TUYA_AUDIO_FILTER = "highpass=f=120,lowpass=f=3400,aresample=48000"
# Imou отдаёт живой HLS сегментами по ~4 с. Без -re ffmpeg выкачивает сегмент разом и замолкает
# до следующего — плеер в браузере получает видео рывками и подвисает. -re отдаёт кадры в реальном темпе.
# По умолчанию ffmpeg перед стартом анализирует 5 с потока, и с -re это 5 с реального ожидания до первого
# кадра на сайте. Для copy хватает полсекунды: параметры H.265 есть в первом же ключевом кадре сегмента.
IMOU_HLS_INPUT = "imou_hls"
# -readrate_initial_burst: первые секунды (уже лежащие в облаке сегменты) отдаём сразу, без ожидания -re,
# поэтому на сайте видео появляется почти мгновенно, как в плеере облака; дальше — в реальном темпе.
FFMPEG_TEMPLATES = {IMOU_HLS_INPUT: "-re -readrate_initial_burst 6 -fflags nobuffer -flags low_delay "
                                    "-analyzeduration 500000 -probesize 1000000 -i {input}"}


def compat_name(cam_id: str) -> str:
    return cam_id + COMPAT_SUFFIX


def compat_src(cam_id: str) -> str:
    return f"ffmpeg:{cam_id}#video=h264#width=1280#audio=aac"


def tuya_http_input(cam_id: str, base: str = "http://127.0.0.1:1984") -> str:
    return f"{base}/api/stream.mp4?src={cam_id}&mp4=flac"


def tuya_live_src(cam_id: str) -> str:
    return f"ffmpeg:{tuya_http_input(cam_id)}#video=copy#audio=aac#raw=-af {TUYA_AUDIO_FILTER}"


def tuya_compat_src(cam_id: str) -> str:
    return f"ffmpeg:{tuya_http_input(cam_id)}#video=h264#width=1280#audio=aac#raw=-af {TUYA_AUDIO_FILTER}"


P2P_HOST = "dhp2p"  # сервис P2P-туннелей к камерам Imou в docker-compose


def rec_stream_name(cfg: Config, cam: CameraInfo) -> str | None:
    if cam.kind == "tuya":
        return cam.id if cfg.recording.tuya else None
    if cam.kind == "imou":
        return cam.id + REC_SUFFIX if cfg.recording.imou else None
    src = cfg.camera(cam.id)
    if src is None or not src.record:
        return None
    if isinstance(src, (XiaomiCamera, DahuaCamera, TapoCamera)):
        return cam.id + REC_SUFFIX
    return cam.id


def stream_url(cam, subtype: int | None = None) -> str:
    match cam:
        case RtspCamera():
            return cam.url
        case DahuaCamera():
            user = quote(cam.user, safe="")
            password = quote(cam.password, safe="")
            sub = subtype if subtype is not None else cam.subtype
            url = (f"rtsp://{user}:{password}@{cam.host}:{cam.port}"
                   f"/cam/realmonitor?channel={cam.channel}&subtype={sub}")
            # через P2P-туннель (сервис dhp2p) ответ идёт через облачный relay: 5 с go2rtc по умолчанию мало
            return url + "#timeout=30" if cam.host == P2P_HOST else url
        case TapoCamera():
            user = quote(cam.user, safe="")
            password = quote(cam.password, safe="")
            sub = subtype if subtype is not None else cam.stream
            return f"rtsp://{user}:{password}@{cam.host}:{cam.port}/stream{sub}"
        case XiaomiCamera():
            query = {"did": cam.did, "model": cam.model}
            sub = subtype if subtype is not None else cam.subtype
            if sub is not None:
                query["subtype"] = sub
            return f"xiaomi://{quote(cam.account, safe='')}:{cam.region}@{cam.host}?{urlencode(query)}"
    raise TypeError(f"unknown camera type: {cam!r}")


def render(cfg: Config, existing: dict | None) -> dict:
    data = dict(existing or {})
    streams = {cam.id: stream_url(cam) for cam in cfg.cameras}
    for cam in cfg.cameras:
        streams[compat_name(cam.id)] = compat_src(cam.id)
    for cam in cfg.cameras:
        if not cam.record:
            continue
        if isinstance(cam, XiaomiCamera):
            streams[cam.id + REC_SUFFIX] = stream_url(cam, subtype=cam.record_subtype)
        elif isinstance(cam, TapoCamera):
            # тот же поток, что и для просмотра, — берём у go2rtc, без второго подключения к камере
            streams[cam.id + REC_SUFFIX] = (f"rtsp://127.0.0.1:8554/{cam.id}" if cam.record_stream == cam.stream
                                            else stream_url(cam, subtype=cam.record_stream))
        elif isinstance(cam, DahuaCamera):
            # основной поток уже второй (subtype 1): запись берёт его у go2rtc, а не открывает второе
            # подключение к камере (важно для P2P-туннеля dhp2p, где каждое подключение — отдельная сессия)
            streams[cam.id + REC_SUFFIX] = (f"rtsp://127.0.0.1:8554/{cam.id}" if cam.subtype == 1
                                            else stream_url(cam, subtype=1))
    data["streams"] = streams
    data["api"] = {**(data.get("api") or {}), "listen": cfg.go2rtc_api_listen}
    data["webrtc"] = {**(data.get("webrtc") or {}), "listen": cfg.webrtc_listen}
    data["rtsp"] = {**(data.get("rtsp") or {}), "listen": ":8554"}
    data["ffmpeg"] = {**(data.get("ffmpeg") or {}), **FFMPEG_TEMPLATES}
    return data


def write_go2rtc_config(path: str | os.PathLike, cfg: Config) -> None:
    path = Path(path)
    existing = None
    if path.exists():
        existing = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(render(cfg, existing), allow_unicode=True, sort_keys=False),
                    encoding="utf-8")
