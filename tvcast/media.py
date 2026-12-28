"""Анализ видеофайла и решение, как отдавать его приставке."""
from __future__ import annotations

import json
import os
import re
import struct
import subprocess
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import ffmpeg as ff, mp4

VIDEO_EXTENSIONS = {
    ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".wmv", ".asf", ".flv", ".f4v", ".webm", ".ts", ".m2ts", ".mts",
    ".mpg", ".mpeg", ".m2v", ".vob", ".3gp", ".3g2", ".ogv", ".ogm", ".rm", ".rmvb", ".divx", ".dv", ".mxf",
}
SUBTITLE_EXTENSIONS = {".srt", ".ass", ".ssa", ".vtt"}
TEXT_SUB_CODECS = {"subrip", "srt", "ass", "ssa", "webvtt", "mov_text", "text", "microdvd", "subviewer", "sami"}
IMAGE_SUB_CODECS = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle", "xsub"}
LANGS = {
    "rus": "Русский", "ru": "Русский", "eng": "Английский", "en": "Английский", "ukr": "Украинский",
    "uk": "Украинский", "deu": "Немецкий", "ger": "Немецкий", "fra": "Французский", "fre": "Французский",
    "spa": "Испанский", "ita": "Итальянский", "jpn": "Японский", "kor": "Корейский", "zho": "Китайский",
    "chi": "Китайский", "bel": "Белорусский", "kaz": "Казахский", "pol": "Польский", "tur": "Турецкий",
}

SEGMENT = 6.0          # длина сегмента при перекодировании, секунд
MAX_COPY_GOP = 15.0    # если ключевые кадры реже, перемотка без перекодирования будет плохой


class MediaError(Exception):
    """Ошибка с понятным пользователю текстом."""


@dataclass(frozen=True)
class Quality:
    title: str
    width: int
    height: int
    maxrate: int       # потолок битрейта при перекодировании
    copy_limit: int    # до какого битрейта отдаём видео как есть


QUALITIES = {
    "high": Quality("Высокое (до 1080p)", 1920, 1080, 14_000_000, 22_000_000),
    "medium": Quality("Среднее (слабый Wi-Fi)", 1920, 1080, 7_000_000, 7_000_000),
    "low": Quality("Экономное (720p)", 1280, 720, 3_500_000, 3_500_000),
}


MIN_RATE = 1_500_000


def usable_rate(speed: float, quality: Quality) -> int:
    """Битрейт, который сеть потянет с запасом на неровности и звук."""
    return int(min(quality.maxrate, max(MIN_RATE, speed * 0.65)))


@dataclass
class AudioTrack:
    index: int         # номер потока в файле
    codec: str
    channels: int
    lang: str
    title: str
    default: bool

    @property
    def label(self) -> str:
        layout = {1: "моно", 2: "стерео", 6: "5.1", 8: "7.1"}.get(self.channels, f"{self.channels} кан.")
        name = " · ".join(x for x in (LANGS.get(self.lang, self.lang), self.title) if x) or "Дорожка"
        return f"{name} ({self.codec.upper()}, {layout})"


@dataclass
class SubTrack:
    index: int | None  # номер потока в файле; None — внешний файл
    path: str | None
    codec: str
    lang: str
    title: str
    size: tuple[int, int] = (0, 0)

    @property
    def is_image(self) -> bool:
        return self.codec in IMAGE_SUB_CODECS

    @property
    def key(self) -> str:
        return self.path or f"#{self.index}"

    @property
    def label(self) -> str:
        if self.path:
            return f"Файл: {Path(self.path).name}"
        name = " · ".join(x for x in (LANGS.get(self.lang, self.lang), self.title) if x) or "Субтитры"
        return name + (" (картинками)" if self.is_image else "")


@dataclass
class MediaInfo:
    path: str
    container: str
    duration: float
    start_time: float
    codec: str
    profile: str
    level: int
    pix_fmt: str
    video_index: int
    video_number: int  # какая это видеодорожка по счёту
    width: int         # размеры кадра на экране: с учётом поворота и пропорций пикселя
    height: int
    square_pixels: bool
    fps: float
    bitrate: int
    interlaced: bool
    hdr: bool
    dolby_vision_only: bool
    stamp: tuple       # отпечаток файла на момент чтения
    audios: list[AudioTrack] = field(default_factory=list)
    subs: list[SubTrack] = field(default_factory=list)


def _ratio(text: str | None, default: float = 0.0) -> float:
    try:
        num, _, den = (text or "").replace(":", "/").partition("/")
        value = float(num) / float(den or 1)
        return value if value > 0 else default
    except (ValueError, ZeroDivisionError):
        return default


def _num(value, default=0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def stamp(path: str) -> tuple:
    """Отпечаток файла: меняется, если файл докачали, исправили или заменили."""
    try:
        stat = os.stat(path)
    except OSError:
        return ()
    return stat.st_size, stat.st_mtime_ns


def probe(path: str) -> MediaInfo:
    before = stamp(path)
    if not Path(path).is_file():
        raise MediaError("Файл не найден. Возможно, его переместили или отключили диск.")
    try:
        result = ff.run([ff.ffprobe(), "-v", "error", "-analyzeduration", "20M", "-probesize", "50M", "-print_format",
                         "json", "-show_format", "-show_streams", path], timeout=90)
        data = json.loads(result.stdout or b"{}")
    except subprocess.TimeoutExpired:
        raise MediaError("Файл слишком долго не читается. Проверьте диск.") from None
    streams = data.get("streams", [])
    fmt = data.get("format", {})
    videos = [s for s in streams if s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic")]
    if not videos:
        raise MediaError("В файле не найдено видео, либо файл повреждён.")
    v = next((s for s in videos if s.get("disposition", {}).get("default")), videos[0])

    duration = _num(fmt.get("duration")) or _num(v.get("duration"))
    # Дорожка субтитров или звука бывает длиннее видео, а фильм должен кончаться вместе с картинкой.
    # В MKV длина дорожки — лишь метка, которая бывает устаревшей, её не берём.
    own = _num(v.get("duration"))
    if duration * 0.5 < own < duration - 1:
        duration = own
    if duration <= 0:
        raise MediaError("Не удалось определить длительность. Файл повреждён или скачан не полностью.")

    width, height = int(v.get("width") or 0), int(v.get("height") or 0)
    if not width or not height:
        raise MediaError("Не удалось прочитать видеодорожку. Файл повреждён.")
    sar = _ratio(v.get("sample_aspect_ratio"), 1.0)
    square = 0.98 < sar < 1.02
    if not square:
        width = round(width * sar)
    rotation, dovi_only = 0, False
    for side in v.get("side_data_list", []):
        rotation = int(_num(side.get("rotation"), rotation))
        if side.get("side_data_type", "").startswith("DOVI") and side.get("dv_profile") == 5:
            dovi_only = True
    if rotation % 180:
        width, height = height, width

    audios, subs = [], []
    for s in streams:
        tags = {k.lower(): val for k, val in s.get("tags", {}).items()}
        lang = "" if tags.get("language", "und") == "und" else tags["language"].lower()
        title = (tags.get("title") or "").strip()
        codec = s.get("codec_name") or "?"
        if s.get("codec_type") == "audio" and s.get("channels"):
            audios.append(AudioTrack(s["index"], codec, int(s["channels"]), lang, title,
                                     bool(s.get("disposition", {}).get("default"))))
        elif s.get("codec_type") == "subtitle" and codec in TEXT_SUB_CODECS | IMAGE_SUB_CODECS:
            subs.append(SubTrack(s["index"], None, codec, lang, title,
                                 (int(s.get("width") or 0), int(s.get("height") or 0))))
    subs.extend(find_external_subs(path))

    vtags = {k.lower(): val for k, val in v.get("tags", {}).items()}
    bitrate = int(_num(v.get("bit_rate")) or _num(vtags.get("bps")) or _num(fmt.get("bit_rate")))
    fps = _ratio(v.get("avg_frame_rate")) or _ratio(v.get("r_frame_rate"), 25.0)
    return MediaInfo(
        path=path, container=fmt.get("format_name", ""), duration=duration,
        start_time=_num(fmt.get("start_time")), codec=v.get("codec_name") or "?", profile=v.get("profile") or "",
        level=int(_num(v.get("level"))), pix_fmt=v.get("pix_fmt") or "", video_index=v["index"],
        video_number=sum(s.get("codec_type") == "video" and s["index"] < v["index"] for s in streams),
        width=width, height=height, square_pixels=square and rotation == 0, fps=fps, bitrate=bitrate,
        interlaced=v.get("field_order") in ("tt", "bb", "tb", "bt"),
        hdr=v.get("color_transfer") in ("smpte2084", "arib-std-b67") or dovi_only, dolby_vision_only=dovi_only,
        stamp=before, audios=audios, subs=subs)


def find_external_subs(video: str) -> list[SubTrack]:
    """Файлы вида Фильм.srt, Фильм.rus.srt рядом с видео."""
    path = Path(video)
    stem = path.stem.lower()
    try:
        files = sorted(path.parent.iterdir())
    except OSError:
        return []
    return [external_sub(str(f)) for f in files if f.suffix.lower() in SUBTITLE_EXTENSIONS
            and (f.stem.lower() == stem or f.stem.lower().startswith(stem + "."))]


def external_sub(path: str) -> SubTrack:
    return SubTrack(None, path, Path(path).suffix.lower().lstrip("."), "", "")


# ---------------------------------------------------------------- ключевые кадры

def keyframes(info: MediaInfo, timeout: float = 8.0) -> list[float]:
    """Времена ключевых кадров от начала фильма. Пустой список — быстро узнать не удалось."""
    times: list[float] = []
    if "matroska" in info.container:
        try:
            times = matroska_cues(info.path, info.video_number)
        except (OSError, ValueError, IndexError, struct.error):
            times = []
    elif "mp4" in info.container:
        try:
            times = mp4.file_keyframes(info.path, info.video_number)
        except (OSError, ValueError, IndexError, TypeError, struct.error):
            times = []
    if not times:
        # Индекс не прочитался (например, файл из фрагментов): спрашиваем ffmpeg, обычные кадры он пропускает.
        try:
            out = ff.run([ff.ffmpeg(), "-v", "error", "-discard:v", "nokey", "-i", info.path, "-map",
                          f"0:{info.video_index}", "-c", "copy", "-copyts", "-f", "framecrc", "-"], timeout=timeout)
        except subprocess.TimeoutExpired:
            return []
        text = out.stdout.decode("ascii", "replace")
        base = re.search(r"#tb 0: (\d+)/(\d+)", text)
        if not base:
            return []
        unit = int(base[1]) / int(base[2])
        for line in text.splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 6 and parts[0] == "0" and "F=0x0" not in parts:
                # Берём DTS: PTS при пропуске кадров ffmpeg для MP4 считает неверно.
                # DTS чуть меньше настоящего времени кадра, для выбора точек разреза этого достаточно.
                times.append(int(parts[1]) * unit)
    return sorted({round(t - info.start_time, 3) for t in times})


def _vint(buf, pos: int, keep_marker: bool) -> tuple[int, int]:
    first = buf[pos]
    if not first:
        raise ValueError("bad EBML")
    length = 9 - first.bit_length()
    value = int.from_bytes(buf[pos:pos + length], "big")
    if not keep_marker:
        value &= (1 << (7 * length)) - 1
        if value == (1 << (7 * length)) - 1:
            value = -1  # неизвестный размер
    return value, pos + length


def _children(buf: bytes):
    pos = 0
    while pos < len(buf):
        ident, pos = _vint(buf, pos, True)
        size, pos = _vint(buf, pos, False)
        if size < 0:
            return
        yield ident, buf[pos:pos + size]
        pos += size


def matroska_cues(path: str, number: int = 0) -> list[float]:
    """Индекс (Cues) из MKV/WebM: ключевые кадры видеодорожки (number — какой по счёту) без чтения всего файла."""
    with open(path, "rb") as f:
        def header(at: int) -> tuple[int, int, int]:
            f.seek(at)
            head = f.read(12)
            ident, pos = _vint(head, 0, True)
            size, pos = _vint(head, pos, False)
            return ident, size, at + pos

        def body(at: int, size: int) -> bytes:
            if not 0 <= size <= 64 << 20:
                raise ValueError("bad size")
            f.seek(at)
            return f.read(size)

        ident, size, at = header(0)
        if ident != 0x1A45DFA3:
            raise ValueError("not matroska")
        ident, size, segment = header(at + size)
        if ident != 0x18538067:
            raise ValueError("no segment")

        found: dict[int, bytes] = {}
        seek: dict[int, int] = {}
        at = segment
        while True:  # элементы до первого кластера
            ident, size, data = header(at)
            if ident == 0x1F43B675 or size < 0:
                break
            if ident == 0x114D9B74:
                for _, entry in _children(body(data, size)):
                    item = dict(_children(entry))
                    if 0x53AB in item and 0x53AC in item:
                        seek[int.from_bytes(item[0x53AB], "big")] = segment + int.from_bytes(item[0x53AC], "big")
            elif ident in (0x1549A966, 0x1654AE6B, 0x1C53BB6B):
                found[ident] = body(data, size)
            at = data + size
        for ident in (0x1549A966, 0x1654AE6B, 0x1C53BB6B):
            if ident not in found and ident in seek:
                real, size, data = header(seek[ident])
                if real == ident:
                    found[ident] = body(data, size)

    scale = 1_000_000
    for ident, value in _children(found.get(0x1549A966, b"")):
        if ident == 0x2AD7B1:
            scale = int.from_bytes(value, "big")
    videos = []
    for ident, value in _children(found.get(0x1654AE6B, b"")):
        entry = dict(_children(value)) if ident == 0xAE else {}
        if entry.get(0x83) == b"\x01":
            videos.append(int.from_bytes(entry[0xD7], "big"))
    video_track, times = videos[number], []
    for ident, value in _children(found.get(0x1C53BB6B, b"")):
        if ident != 0xBB:
            continue
        time, tracks = None, set()
        for sub, content in _children(value):
            if sub == 0xB3:
                time = int.from_bytes(content, "big")
            elif sub == 0xB7:
                tracks.add(int.from_bytes(dict(_children(content)).get(0xF7, b""), "big"))
        if time is not None and video_track in tracks:
            times.append(time * scale / 1e9)
    return times


# ---------------------------------------------------------------- план воспроизведения

@dataclass
class Plan:
    info: MediaInfo
    copy: bool                 # видео идёт без перекодирования
    reason: str                # почему перекодируем (для пользователя)
    bounds: list[float]        # начала сегментов
    width: int
    height: int
    quality: Quality
    rate: int                  # потолок битрейта, с которого начинаем перекодирование
    audio: AudioTrack | None
    burn: SubTrack | None      # субтитры, которые впечатываются в картинку
    burn_file: str | None      # подготовленный файл текстовых субтитров
    codecs: str

    @property
    def mp4(self) -> bool:
        """HEVC проигрыватели Cast понимают только в сегментах MP4, всё остальное идёт в MPEG-TS."""
        return self.copy and self.info.codec == "hevc"

    def segment_length(self, k: int) -> float:
        end = self.bounds[k + 1] if k + 1 < len(self.bounds) else self.info.duration
        return max(end - self.bounds[k], 0.1)


H264_PROFILES = {"Constrained Baseline": "42E0", "Baseline": "42E0", "Main": "4D40", "High": "6400"}
HEVC_PROFILES = {"Main": "1.6", "Main 10": "2.4"}


def why_transcode(info: MediaInfo, quality: Quality) -> str:
    """Пустая строка — приставка проиграет видеодорожку как есть."""
    if info.codec == "h264":
        if info.profile not in H264_PROFILES or info.pix_fmt not in ("yuv420p", "yuvj420p") or not 0 < info.level <= 42:
            return f"профиль H.264 {info.profile} не поддерживается приставкой"
    elif info.codec == "hevc":
        if info.profile not in HEVC_PROFILES or info.pix_fmt not in ("yuv420p", "yuvj420p", "yuv420p10le"):
            return f"профиль HEVC {info.profile} не поддерживается приставкой"
        if info.fps > 61:
            return f"{info.fps:.0f} кадров в секунду"
    else:
        return f"видео в формате {info.codec.upper()}"
    if info.width > quality.width or info.height > quality.height:
        return "разрешение больше выбранного"
    if not info.square_pixels:
        return "нестандартные пропорции кадра"
    if info.interlaced:
        return "чересстрочное видео"
    if info.hdr:
        return "HDR"
    if info.bitrate > quality.copy_limit:
        return f"битрейт {info.bitrate / 1e6:.0f} Мбит/с велик для Wi-Fi"
    if not any(x in info.container for x in ("matroska", "mp4")):
        return "контейнер без точного индекса"
    return ""


def fit(width: int, height: int, quality: Quality) -> tuple[int, int]:
    k = min(1.0, quality.width / width, quality.height / height)
    return max(2, round(width * k / 2) * 2), max(2, round(height * k / 2) * 2)


def make_plan(info: MediaInfo, quality: Quality, audio: AudioTrack | None, burn: SubTrack | None = None,
              burn_file: str | None = None, force: str = "", speed: float | None = None) -> Plan:
    """force — причина перекодировать в любом случае, speed — измеренная скорость сети, бит/с."""
    rate = quality.maxrate
    if speed:
        rate = usable_rate(speed, quality)
        quality = replace(quality, copy_limit=min(quality.copy_limit, int(speed * 0.8)))
    reason = why_transcode(info, quality)
    if not reason and burn:
        reason = "субтитры встраиваются в картинку"
    reason = reason or force
    bounds = [0.0]
    if not reason:
        previous = 0.0
        for t in keyframes(info):
            if t - previous > MAX_COPY_GOP:
                break
            previous = t
            if t - bounds[-1] >= SEGMENT - 1 and t < info.duration - 0.5:
                bounds.append(t)
        if info.duration - previous > MAX_COPY_GOP:
            reason, bounds = "в файле нет удобного индекса для перемотки", [0.0]
    if reason:
        if rate < 4_000_000 and quality.height > 720:   # на таком битрейте 720p выглядит лучше
            quality = replace(quality, width=1280, height=720)
        count = max(1, int((info.duration - 0.5) // SEGMENT) + 1)
        bounds = [i * SEGMENT for i in range(count)]
        width, height = fit(info.width, info.height, quality)
        codecs = "avc1.64002A" if info.fps > 31 else "avc1.640029"
    else:
        width, height = info.width, info.height
        if info.codec == "hevc":  # уровень часто завышен, а для 1080p60 всегда хватает 4.1
            codecs = f"hvc1.{HEVC_PROFILES[info.profile]}.L{min(info.level, 123) if info.level > 0 else 123}.B0"
        else:
            codecs = f"avc1.{H264_PROFILES[info.profile]}{info.level:02X}"
    if audio:
        codecs += ",mp4a.40.2"
    return Plan(info, not reason, reason, bounds, width, height, quality, rate, audio, burn, burn_file, codecs)


# ---------------------------------------------------------------- команда ffmpeg

TS_OFFSET = 1.0   # сдвиг меток времени, чтобы в потоке не было отрицательных


def _preroll(plan: Plan) -> float:
    """На сколько раньше нужного места начинать чтение; лишнее отбросит TsCutter.

    В TS, VOB и подобных нет индекса, и ffmpeg может приземлиться позже, чем просили.
    Субтитры-картинки видны, только если прочитан момент их появления.
    """
    if not any(x in plan.info.container for x in ("matroska", "mp4", "avi")):
        return 12.0
    return 8.0 if plan.burn and plan.burn.is_image else 0.5


def _encoder_args(encoder: str, plan: Plan, rate: int) -> list[str]:
    limits = ["-maxrate", str(rate), "-bufsize", str(rate * 2)]
    level = ["-profile:v", "high", "-level", "4.2" if plan.info.fps > 31 else "4.1", "-g", "600"]
    if encoder == "h264_nvenc":
        return ["-c:v", encoder, "-preset", "p5", "-tune", "hq", "-rc", "vbr", "-cq", "20", "-b:v", "0", *limits,
                *level, "-bf", "2", "-spatial-aq", "1", "-no-scenecut", "1", "-forced-idr", "1"]
    if encoder == "h264_amf":
        return ["-c:v", encoder, "-quality", "quality", "-rc", "vbr_peak", "-b:v", str(rate * 2 // 3), *limits,
                *level, "-forced_idr", "1"]
    if encoder == "h264_qsv":
        return ["-c:v", encoder, "-preset", "medium", "-b:v", str(rate * 2 // 3), *limits, *level, "-forced_idr", "1"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", *limits, *level, "-sc_threshold", "0",
            "-forced-idr", "1"]


def _video_filter(plan: Plan, use_gpu: bool) -> str:
    info, w, h = plan.info, plan.width, plan.height
    chain = []
    if info.interlaced:
        chain.append("bwdif=mode=send_frame:deint=interlaced")
    if info.fps > 61:
        chain.append("fps=60")
    if info.hdr and use_gpu and ff.has_libplacebo():
        chain.append(f"libplacebo=w={w}:h={h}:tonemapping=bt.2390:colorspace=bt709:color_primaries=bt709:"
                     "color_trc=bt709:range=tv:format=yuv420p")
    elif info.hdr:
        chain.append(f"zscale=w={w}:h={h}:t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
                     "tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv")
    else:
        chain.append(f"scale={w}:{h}:flags=bicubic")
    chain.append("setsar=1")
    if plan.burn_file:
        chain.append(f"subtitles=f={plan.burn_file}")
    chain.append("format=nv12" if ff.best_encoder() == "h264_qsv" else "format=yuv420p")
    return ",".join(chain)


def build_command(plan: Plan, start: int, forced_file: str, encoder: str, use_gpu: bool, rate: int) -> list[str]:
    """ffmpeg, который пишет MPEG-TS или MP4 в stdout, начиная с сегмента start (и немного раньше)."""
    info = plan.info
    cmd = [ff.ffmpeg(), "-hide_banner", "-nostdin", "-v", "error", "-fflags", "+genpts"]
    seek = plan.bounds[start] - _preroll(plan)
    if start > 0 and seek > 0:
        cmd += ["-ss", f"{seek:.3f}"]
    cmd += ["-i", info.path]

    if plan.copy:
        cmd += ["-map", f"0:{info.video_index}", "-c:v", "copy"]
    else:
        chain = _video_filter(plan, use_gpu)
        if plan.burn and plan.burn.is_image:
            graph = (f"[0:{info.video_index}]{chain}[v];[0:{plan.burn.index}]scale={plan.width}:-2[s];"
                     "[v][s]overlay=(W-w)/2:H-h:eof_action=pass[out]")
            cmd += ["-filter_complex", graph, "-map", "[out]"]
        else:
            cmd += ["-map", f"0:{info.video_index}", "-vf", chain]
        cmd += _encoder_args(encoder, plan, rate) + ["-/force_key_frames", forced_file]
        cmd += ["-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709"] if info.hdr else []
    if plan.audio:
        audio_filter = "aresample=async=1000,aformat=channel_layouts=stereo"
        if plan.mp4 and start == 0:   # звук может начинаться позже видео, а сегменты должны начинаться вместе
            audio_filter = audio_filter.replace("async=1000", "async=1000:first_pts=0")
        if plan.audio.channels > 2:  # при сведении 5.1 в стерео голоса становятся тихими
            audio_filter += ",volume=1.7,alimiter=limit=0.95:level=0"
        cmd += ["-map", f"0:{plan.audio.index}", "-af", audio_filter, "-c:a", "aac", "-b:a", "192k", "-ar", str(mp4.AUDIO_RATE)]
    cmd += ["-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1", "-copyts", "-start_at_zero",
            "-avoid_negative_ts", "disabled", "-output_ts_offset", str(TS_OFFSET), "-max_interleave_delta", "2M"]
    if plan.mp4:   # фрагмент на каждый ключевой кадр, видео и звук в отдельных фрагментах, время абсолютное
        cmd += ["-tag:v", "hvc1", "-video_track_timescale", str(mp4.VIDEO_SCALE), "-use_editlist", "0", "-f", "mp4",
                "-movflags", "frag_keyframe+empty_moov+default_base_moof+separate_moof+frag_discont"]
    else:
        cmd += ["-muxdelay", "0", "-muxpreload", "0", "-f", "mpegts", "-mpegts_copyts", "1", "-mpegts_flags",
                "+pat_pmt_at_frames"]
    return cmd + ["pipe:1"]


# ---------------------------------------------------------------- субтитры

def _decode_text(raw: bytes) -> str:
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return raw.decode("utf-16", "replace")
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("cp1251", "replace")


def extract_subs(info: MediaInfo, track: SubTrack, workdir: str, burn: bool) -> str:
    """Готовит текстовые субтитры: .vtt для показа приставкой или .ass для вшивания. Возвращает имя файла."""
    name = f"sub_{abs(hash((info.path, track.key, stamp(track.path or info.path)))):x}." + ("ass" if burn else "vtt")
    target = Path(workdir) / name
    if target.exists():
        return name
    if track.path:
        source = Path(workdir) / (target.stem + "_src" + Path(track.path).suffix.lower())
        try:
            source.write_text(_decode_text(Path(track.path).read_bytes()), encoding="utf-8")
        except OSError as error:
            raise MediaError(f"Не удалось прочитать файл субтитров: {error}") from None
        args = ["-i", str(source), "-map", "0:s:0"]
    else:
        args = ["-i", info.path, "-map", f"0:{track.index}"]
    temp = target.with_name("tmp_" + name)
    try:
        result = ff.run([ff.ffmpeg(), "-v", "error", "-y", *args, str(temp)], timeout=3600)
    except subprocess.TimeoutExpired:
        raise MediaError("Субтитры слишком долго читаются из файла. Проверьте диск.") from None
    if result.returncode or not temp.exists():
        raise MediaError("Не удалось прочитать субтитры: " + result.stderr.decode("utf-8", "replace").strip()[-200:])
    temp.replace(target)
    return name
