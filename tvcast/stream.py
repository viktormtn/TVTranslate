"""HLS-поток для приставки: сегменты готовятся на лету и живут в памяти."""
from __future__ import annotations

import logging
import re
import secrets
import socket
import subprocess
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from socketserver import TCPServer

from . import ffmpeg as ff
from .media import TS_OFFSET, Plan, build_command, usable_rate
from .mp4 import AUDIO_TRACK, EMPTY, VIDEO_TRACK, Mp4Cutter, only_track

log = logging.getLogger("tvcast.stream")

PACKET = 188
AHEAD = 10       # сколько сегментов готовим заранее
BEHIND = 4       # сколько уже показанных держим для короткой перемотки назад
VIDEO_PID = 0x100   # так ffmpeg нумерует первый поток и таблицу программ
PMT_PID = 0x1000


class TsCutter:
    """Режет MPEG-TS от ffmpeg на сегменты по абсолютному времени ключевых кадров.

    Метки времени в потоке равны времени фильма плюс TS_OFFSET, поэтому сегмент k всегда
    содержит один и тот же кусок фильма, с какого бы места ни был запущен ffmpeg.
    """

    def __init__(self, bounds: list[float], start: int):
        self.bounds = bounds
        self.pat = self.pmt = self.tail = b""
        self.video_seen = False
        if start == 0:                # начало фильма берём целиком, даже если звук идёт раньше видео
            self.next, self.current = 1, bytearray()
        else:                         # до нужного ключевого кадра всё отбрасываем
            self.next, self.current = start, None

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        data = self.tail + data
        size = len(data) - len(data) % PACKET
        self.tail = data[size:]
        done, copied = [], 0
        for at in range(0, size, PACKET):
            pid = (data[at + 1] & 0x1F) << 8 | data[at + 2]
            if pid == 0:
                self.pat = data[at:at + PACKET]
            elif pid == PMT_PID:
                self.pmt = data[at:at + PACKET]
            if pid != VIDEO_PID:
                continue
            pts = self._keyframe_pts(data, at)
            if pts is None:
                continue
            self.video_seen = True
            if self.next >= len(self.bounds) or pts < self.bounds[self.next] - 0.01:
                continue
            if self.current is not None:
                self.current += data[copied:at]
                done.append((self.next - 1, bytes(self.current)))
            # ключевой кадр мог перескочить через несколько границ — пропущенные сегменты пустые
            while self.next + 1 < len(self.bounds) and pts >= self.bounds[self.next + 1] - 0.01:
                done.append((self.next, self.pat + self.pmt))
                self.next += 1
            self.current = bytearray(self.pat + self.pmt)
            self.next += 1
            copied = at
        if self.current is not None:
            self.current += data[copied:size]
        return done

    def finish(self) -> list[tuple[int, bytes]]:
        done = [(self.next - 1, bytes(self.current))] if self.current is not None else []
        return done + [(k, self.pat + self.pmt) for k in range(self.next, len(self.bounds))]

    @staticmethod
    def _keyframe_pts(data: bytes, at: int) -> float | None:
        # начало PES + поле адаптации с флагом random access
        if not data[at + 1] & 0x40 or not data[at + 3] & 0x20 or not data[at + 4] or not data[at + 5] & 0x40:
            return None
        p = at + 5 + data[at + 4]
        if data[p:p + 3] != b"\0\0\1" or not data[p + 7] & 0x80:
            return None
        pts = ((data[p + 9] >> 1 & 7) << 30 | data[p + 10] << 22 | (data[p + 11] >> 1) << 15
               | data[p + 12] << 7 | data[p + 13] >> 1)
        return pts / 90000 - TS_OFFSET


class Meter:
    """Скорость сети до приставки: сколько времени заняла отдача последних видеосегментов."""

    CHUNK = 1 << 16
    BUFFER = 1 << 19   # буфер сокета: столько байт «отдаётся» мгновенно, в замер они не идут
    PAUSE = 3.0        # более долгая остановка — это обрыв связи, а не её скорость
    MEMORY = 900.0     # старым измерениям не верим

    def __init__(self):
        self._lock = threading.Lock()
        self._done: deque[tuple[float, int, float]] = deque(maxlen=4)   # когда, байт, секунд
        self._active: dict[object, list] = {}                           # байт, секунд, последний успех

    def send(self, write, body: bytes) -> None:
        key, now = object(), time.monotonic()
        entry = [0, 0.0, now]
        with self._lock:
            self._active[key] = entry
        try:
            for at in range(0, len(body), self.CHUNK):
                part = body[at:at + self.CHUNK]
                write(part)
                now = time.monotonic()
                with self._lock:
                    entry[0] += len(part)
                    entry[1] += min(now - entry[2], self.PAUSE)
                    entry[2] = now
        finally:
            with self._lock:
                del self._active[key]
                size = entry[0] - self.BUFFER
                if size > 200_000 or size > 0 and entry[1] > 1:   # на мелочи скорость не измерить
                    self._done.append((now, size, entry[1]))

    def speed(self) -> float | None:
        """Бит/с, вместе с сегментом, который отдаётся прямо сейчас."""
        with self._lock:
            now = time.monotonic()
            parts = [(size, spent) for when, size, spent in self._done if now - when < self.MEMORY]
            parts += [(max(0, size - self.BUFFER), spent) for size, spent, _ in self._active.values() if spent > 2]
        total = sum(spent for _, spent in parts)
        return sum(size for size, _ in parts) * 8 / max(total, 0.001) if parts else None

    def alive(self) -> bool:
        """Нет ли сейчас передачи, которая совсем встала."""
        with self._lock:
            return all(time.monotonic() - last < self.PAUSE for _, _, last in self._active.values())


class Session:
    """Один фильм с выбранными дорожками. Перезапускает ffmpeg при перемотке."""

    def __init__(self, plan: Plan, workdir: str, vtt: str | None = None):
        self.plan = plan
        self.workdir = workdir
        self.vtt = vtt
        self.token = secrets.token_urlsafe(9)
        self.error: str | None = None
        self.requests = 0               # сколько раз приставка к нам обратилась
        self.encoder = ""
        self.rate = plan.rate           # нынешний потолок битрейта при перекодировании
        self.rate_at = time.monotonic()
        self._loads: deque[float] = deque(maxlen=4)   # битрейт последних отданных сегментов
        self._cond = threading.Condition()
        self._segments: dict[int, bytes] = {}
        self._init = b""                # описание дорожек, только для MP4
        self._run = 0                   # номер запуска ffmpeg
        self._seek = 0                  # номер перемотки (запуск может смениться и без неё)
        self._wants = {"v": 0, "a": 0}  # что проигрыватель просил последним: видео и звук он может качать порознь
        self._produced = -1
        self._proc: subprocess.Popen | None = None
        self._attempt = 0
        self._failures = 0              # сбои ffmpeg посреди фильма
        self._failed_at = -1
        self.ends_at: float | None = None   # где на самом деле кончилось видео, если раньше обещанного
        self._closed = False

    @property
    def _want(self) -> int:
        return max(self._wants.values())

    # Варианты запуска: если первый не сработал, пробуем более простые.
    def _attempts(self) -> list[tuple[str, bool]]:
        if self.plan.copy:
            return [("copy", False)]
        best = ff.best_encoder()
        return list(dict.fromkeys([(best, True), (best, False), ("libx264", False)]))

    def playlist(self, kind: str = "") -> str:
        """kind для MP4: v — видео, a — звук. В MPEG-TS они вместе."""
        lengths = [self.plan.segment_length(k) for k in range(len(self.plan.bounds))]
        lines = ["#EXTM3U", f"#EXT-X-VERSION:{7 if kind else 3}", f"#EXT-X-TARGETDURATION:{int(max(lengths)) + 1}",
                 "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:VOD", "#EXT-X-INDEPENDENT-SEGMENTS"]
        if kind:
            lines.append(f'#EXT-X-MAP:URI="{kind}-init.mp4"')
        for k, length in enumerate(lengths):
            lines += [f"#EXTINF:{length:.3f},", f"{kind}-{k}.m4s" if kind else f"{k}.ts"]
        return "\n".join(lines + ["#EXT-X-ENDLIST", ""])

    def master(self) -> str:
        plan = self.plan
        rate = int((plan.info.bitrate * 1.5 if plan.copy else plan.quality.maxrate) + 256_000)
        stream = f'#EXT-X-STREAM-INF:BANDWIDTH={rate},CODECS="{plan.codecs}",RESOLUTION={plan.width}x{plan.height}'
        if not plan.mp4:
            return f"#EXTM3U\n#EXT-X-VERSION:3\n{stream}\nmedia.m3u8\n"
        audio = ""
        if plan.audio:
            audio = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="a",NAME="audio",DEFAULT=YES,AUTOSELECT=YES,URI="a.m3u8"\n'
            stream += ',AUDIO="a"'
        return f"#EXTM3U\n#EXT-X-VERSION:7\n{audio}{stream}\nv.m3u8\n"

    def init(self, timeout: float = 45.0) -> bytes | None:
        """Описание дорожек MP4; появляется, как только заработает ffmpeg."""
        with self._cond:
            if not self._init and not self._run:
                self._start(0)
            self._cond.wait_for(lambda: self._init or self.error or self._closed, timeout)
            return self._init or None

    def segment(self, k: int, timeout: float = 45.0, kind: str = "") -> bytes | None:
        """Готовый сегмент; при необходимости ждёт ffmpeg или запускает его с нового места."""
        if not 0 <= k < len(self.plan.bounds):
            return None
        deadline = time.monotonic() + timeout
        with self._cond:
            if k not in self._segments and not (self._run and self._produced < k <= self._produced + 3):
                self._seek += 1
                self._segments.clear()
                self._start(k)
            if kind and self.plan.audio:
                self._wants[kind] = k
            else:
                self._wants = {"v": k, "a": k}
            for old in [s for s in self._segments if s < min(self._wants.values()) - BEHIND]:
                del self._segments[old]
            self._cond.notify_all()
            seek = self._seek
            while k not in self._segments:
                left = deadline - time.monotonic()
                # Если пользователь перемотал дальше, старый запрос не должен тянуть ffmpeg назад.
                if self._closed or self.error or seek != self._seek or left <= 0:
                    return self._segments.get(k)
                self._cond.wait(min(left, 1.0))
            return self._segments[k]

    def load(self) -> float:
        """Сколько бит нужно на секунду фильма в том месте, которое сейчас смотрят."""
        with self._cond:
            if self._loads:
                return sum(self._loads) / len(self._loads)
        return self.plan.info.bitrate if self.plan.copy else self.rate

    def delivered(self, k: int, size: int, speed: float | None) -> None:
        """Приставка скачала сегмент k. При перекодировании подгоняем битрейт следующих под сеть.

        Проигрыватель этого не замечает: разрешение и границы сегментов прежние.
        """
        with self._cond:
            self._loads.append(size * 8 / self.plan.segment_length(k))
            if self.plan.copy or self._closed or not speed or k + 1 >= len(self.plan.bounds):
                return
            if not k <= self._want <= k + 2:
                return   # фильм уже перемотали, ffmpeg нужен в другом месте
            load = sum(self._loads) / len(self._loads)
            target = usable_rate(speed, self.plan.quality)
            lower = target < self.rate * 0.85 and load > speed * 0.7
            higher = target > self.rate * 1.4 and time.monotonic() - self.rate_at > 60
            target = min(target, int(self.rate * 1.6))   # поднимаем не рывком: замер мог быть случайным
            if lower or higher:
                log.info("network %.1f Mbit/s, video %.1f: limit %.1f -> %.1f", speed / 1e6, load / 1e6,
                         self.rate / 1e6, target / 1e6)
                self.rate, self.rate_at = target, time.monotonic()
                self._loads.clear()
                self._start(k + 1)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._stop()
            self._segments.clear()
            self._cond.notify_all()

    # -------- внутреннее, вызывается под self._cond

    def _stop(self) -> None:
        self._run += 1
        if self._proc and self._proc.poll() is None:
            self._proc.kill()
        self._proc = None

    def _start(self, k: int) -> None:
        if self._closed:
            return
        self._stop()
        for old in [s for s in self._segments if s >= k]:
            del self._segments[old]
        self._wants = {"v": k, "a": k}
        self._produced = k - 1
        self.error = None
        self.encoder, use_gpu = self._attempts()[self._attempt]
        forced = f"keys_{self.token}_{self._run}.txt"
        if not self.plan.copy:
            (Path(self.workdir) / forced).write_text(",".join(f"{b:.3f}" for b in self.plan.bounds[k:]))
        cmd = build_command(self.plan, k, forced, self.encoder, use_gpu, self.rate)
        log.info("ffmpeg from segment %d: %s", k, subprocess.list2cmdline(cmd))
        self._proc = subprocess.Popen(cmd, cwd=self.workdir, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                      stderr=subprocess.PIPE, creationflags=ff.NO_WINDOW)
        threading.Thread(target=self._pump, args=(self._proc, self._run, k), daemon=True).start()

    def _pump(self, proc: subprocess.Popen, run: int, start: int) -> None:
        errors: deque[str] = deque(maxlen=20)

        def read_errors():
            for line in proc.stderr:
                errors.append(line.decode("utf-8", "replace").strip())

        reader = threading.Thread(target=read_errors, daemon=True)
        reader.start()
        cutter = Mp4Cutter(self.plan.bounds, start, bool(self.plan.audio), TS_OFFSET) if self.plan.mp4 \
            else TsCutter(self.plan.bounds, start)
        while data := proc.stdout.read1(1 << 20):
            try:
                ready = cutter.feed(data)
            except Exception as error:   # поток, который не удалось разобрать, равносилен сбою ffmpeg
                log.exception("cutter failed")
                errors.append(f"не удалось разобрать поток: {error}")
                proc.kill()
                break
            if self.plan.mp4 and not self._init and cutter.video_seen:
                with self._cond:
                    self._init = cutter.init
                    self._cond.notify_all()
            if not self._publish(run, ready):
                proc.kill()
                break
        code = proc.wait()
        reader.join(1)
        with self._cond:
            if run != self._run:
                return
            if cutter.video_seen:
                if code:
                    log.warning("ffmpeg exited with %s: %s", code, " | ".join(errors))
                    return self._recover(cutter, errors[-1] if errors else f"ffmpeg завершился с кодом {code}")
                if cutter.next < len(self.plan.bounds):
                    self.ends_at = self.plan.bounds[cutter.next]
                    log.warning("video ends at %.0f of %.0f", self.ends_at, self.plan.info.duration)
            elif self._attempt + 1 < len(self._attempts()):
                log.warning("%s failed, trying simpler mode: %s", self.encoder, " | ".join(errors))
                self._attempt += 1
                self._start(start)   # кто ждал сегмент, продолжит ждать уже новый запуск
                return
            elif start < len(self.plan.bounds) - 1:
                self.error = errors[-1] if errors else f"ffmpeg завершился с кодом {code}" if code \
                    else "В этом месте файла видео нет: возможно, он скачан не полностью."
                log.error("ffmpeg failed: %s", " | ".join(errors))
                self._cond.notify_all()
                return
        self._publish(run, cutter.finish())

    def _recover(self, cutter: TsCutter | Mp4Cutter, error: str) -> None:
        """ffmpeg упал посреди фильма: повторяем с того же места, а если там же снова сбой — пропускаем кусок."""
        k = self._produced + 1
        repeated, self._failed_at, self._failures = k == self._failed_at, k, self._failures + 1
        if self._failures > 12:
            self.error = error
        elif k < len(self.plan.bounds):
            wants = self._wants
            if repeated:
                try:
                    part = dict(cutter.finish()).get(k)
                except Exception:
                    part = None
                self._start(k + 1) if k + 1 < len(self.plan.bounds) else self._stop()
                self._segments[k] = part or (EMPTY if self.plan.mp4 else cutter.pat + cutter.pmt)
                self._produced = max(self._produced, k)
            else:
                self._start(k)
            self._wants = wants
        self._cond.notify_all()

    def _publish(self, run: int, ready: list[tuple[int, bytes]]) -> bool:
        with self._cond:
            for k, data in ready:
                # Не читаем ffmpeg дальше, чем нужно: он сам остановится на заполненном канале.
                while run == self._run and not self._closed and k > self._want + AHEAD:
                    self._cond.wait(1.0)
                if run != self._run or self._closed:
                    return False
                self._segments[k] = data
                self._produced = k
                self._cond.notify_all()
            return run == self._run and not self._closed


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 60
    server: "StreamServer"

    def setup(self):
        # С большим буфером Windows «отдаёт» сегмент мгновенно, и скорость сети не измерить.
        self.request.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, Meter.BUFFER)
        super().setup()

    def do_OPTIONS(self):
        self._send(204, b"", "text/plain")

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        parts = self.path.split("?")[0].strip("/").split("/")
        session = self.server.sessions.get(parts[0])
        if len(parts) != 2 or not session:
            return self._send(404, b"", "text/plain")
        session.requests += 1
        name = parts[1]
        if name == "master.m3u8":
            return self._send(200, session.master().encode(), "application/vnd.apple.mpegurl")
        if name == "media.m3u8":
            return self._send(200, session.playlist().encode(), "application/vnd.apple.mpegurl")
        if name == "subs.vtt" and session.vtt:
            return self._send(200, (Path(session.workdir) / session.vtt).read_bytes(), "text/vtt; charset=utf-8")
        if name in ("v.m3u8", "a.m3u8"):
            return self._send(200, session.playlist(name[0]).encode(), "application/vnd.apple.mpegurl")
        match = re.fullmatch(r"(\d+)\.ts|([va])-(?:(\d+)\.m4s|init\.mp4)", name)
        if not match:
            return self._send(404, b"", "text/plain")
        number, kind = match[1] or match[3], match[2]
        if number and int(number) >= len(session.plan.bounds):
            return self._send(404, b"", "text/plain")
        data = session.segment(int(number), kind=kind or "") if number else session.init()
        if data is None:
            return self._send(503, b"", "text/plain")  # проигрыватель попробует ещё раз
        if kind:
            data = only_track(data, VIDEO_TRACK if kind == "v" else AUDIO_TRACK)
        watched = number and kind != "a"      # звук слишком мал, чтобы судить по нему о сети
        sent = self._send(200, data, {"v": "video/mp4", "a": "audio/mp4"}.get(kind, "video/mp2t"),
                          self.server.meter if watched else None)
        if watched and sent:
            session.delivered(int(number), len(data), self.server.meter.speed())

    def _send(self, code: int, body: bytes, kind: str, meter: Meter | None = None) -> bool:
        try:
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "*")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                meter.send(self.wfile.write, body) if meter else self.wfile.write(body)
            return self.command != "HEAD"
        except OSError:
            self.close_connection = True  # приставка закрыла соединение (перемотка, остановка)
            return False

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.client_address[0], fmt % args)


class StreamServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, host: str, ports=range(8010, 8040)):
        self.sessions: dict[str, Session] = {}   # по случайному токену из адреса
        self.meter = Meter()
        for port in ports:
            try:
                super().__init__((host, port), _Handler)
                break
            except OSError:
                continue
        else:
            raise OSError(f"Не удалось открыть порт на {host}")
        self.host = host
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def server_bind(self):
        # HTTPServer здесь ищет имя компьютера через DNS, а с VPN это занимает секунды.
        TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def add(self, session: Session) -> str:
        self.sessions[session.token] = session
        return f"http://{self.host}:{self.server_port}/{session.token}"

    def remove(self, session: Session) -> None:
        self.sessions.pop(session.token, None)
        session.close()

    def stop(self) -> None:
        for session in list(self.sessions.values()):
            self.remove(session)
        self.shutdown()
        self.server_close()

    def handle_error(self, request, client_address):
        log.debug("connection error from %s", client_address, exc_info=True)
