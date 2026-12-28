"""Имитатор приставки: протокол Google Cast (protobuf поверх TLS или без него) и проигрыватель, скачивающий HLS."""
from __future__ import annotations

import json
import re
import socket
import ssl
import struct
import threading
import time
import urllib.parse

from pychromecast.generated import cast_channel_pb2 as pb

NS = "urn:x-cast:com.google.cast."
APP = {"appId": "CC1AD845", "displayName": "Default Media Receiver", "sessionId": "sess", "transportId": "web-1",
       "statusText": "", "namespaces": [{"name": NS + "media"}]}


class FakeTv:
    def __init__(self, host: str, certfile: str | None, port: int = 8009):  # без сертификата — без TLS
        self.loads: list[dict] = []       # все полученные команды LOAD
        self.fetched: list[str] = []      # что скачал «проигрыватель»
        self.problems: list[str] = []
        self.reject_next: str | None = None   # LOAD_FAILED на следующий LOAD: "silent" или "code"
        self.no_apps = False              # неисправная служба Cast: LAUNCH_ERROR на любой запуск
        self.offline = False              # не принимать новые подключения
        self.bandwidth = 0                # скорость Wi-Fi, бит/с; 0 — не ограничена
        self.break_next = False           # оборвать воспроизведение на следующем сегменте
        self.stalls = 0                   # сколько раз видео вставало из-за подгрузки
        self.loaded = 0.0                 # до какого места фильм скачан
        self.paused = False               # остаться на паузе, когда подгрузится
        self.app = False
        self.volume = 0.5
        self.media: dict | None = None
        self.state, self.idle_reason = "IDLE", None
        self.base, self.base_at = 0.0, 0.0
        self.session = 0
        self.lock = threading.RLock()
        self.clients: list[socket.socket] = []
        self.listener = socket.create_server((host, port))
        if certfile:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certfile)
            self.listener = context.wrap_socket(self.listener, server_side=True)
        threading.Thread(target=self._accept, daemon=True).start()

    # ---- сеть
    def _accept(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except ssl.SSLError:
                continue
            except OSError:
                if self.listener.fileno() < 0:
                    return
                continue
            if self.offline:
                client.close()
                continue
            self.clients.append(client)
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client):
        def read(n):
            data = b""
            while len(data) < n:
                part = client.recv(n - len(data))
                if not part:
                    raise ConnectionError
                data += part
            return data
        try:
            while True:
                size = struct.unpack(">I", read(4))[0]
                if not 0 < size <= 65536:   # сюда попадает TLS, если он не ожидается
                    client.close()
                    raise ConnectionError
                message = pb.CastMessage()
                message.ParseFromString(read(size))
                self._handle(message, json.loads(message.payload_utf8))
        except (ConnectionError, OSError, ValueError):
            if client in self.clients:
                self.clients.remove(client)

    def _send(self, namespace, data, source, destination="*"):
        message = pb.CastMessage(protocol_version=0, source_id=source, destination_id=destination,
                                 namespace=NS + namespace, payload_type=0, payload_utf8=json.dumps(data))
        raw = message.SerializeToString()
        with self.lock:
            for client in list(self.clients):
                try:
                    client.sendall(struct.pack(">I", len(raw)) + raw)
                except OSError:
                    pass

    def drop(self):
        for client in list(self.clients):
            try:
                socket.socket.shutdown(client, socket.SHUT_RDWR)
            except OSError:
                pass

    # ---- состояние
    @property
    def position(self):
        return self.base + (time.monotonic() - self.base_at if self.state == "PLAYING" else 0)

    def _receiver_status(self, request=0):
        status = {"volume": {"level": self.volume, "muted": False}, "applications": [APP] if self.app else []}
        self._send("receiver", {"type": "RECEIVER_STATUS", "requestId": request, "status": status}, "receiver-0")

    def _media_status(self, request=0):
        entry = []
        if self.media:
            entry = [{"mediaSessionId": self.session, "playbackRate": 1, "playerState": self.state,
                      "currentTime": self.position, "supportedMediaCommands": 15, "media": self.media,
                      "volume": {"level": 1, "muted": False}}]
            if self.idle_reason:
                entry[0]["idleReason"] = self.idle_reason
        self._send("media", {"type": "MEDIA_STATUS", "requestId": request, "status": entry}, "web-1")

    def _set(self, state, position=None, reason=None):
        position = self.position if position is None else position
        self.state, self.base, self.base_at, self.idle_reason = state, position, time.monotonic(), reason

    def _handle(self, message, data):
        kind, request = data.get("type"), data.get("requestId", 0)
        if message.namespace.endswith("heartbeat"):
            if kind == "PING":
                self._send("tp.heartbeat", {"type": "PONG"}, message.destination_id, message.source_id)
        elif message.namespace.endswith("cast.receiver"):
            if kind == "LAUNCH" and self.no_apps:
                return self._send("receiver", {"type": "LAUNCH_ERROR", "requestId": request, "reason": "NOT_FOUND"},
                                  "receiver-0")
            if kind == "LAUNCH":
                self.app = True
            elif kind == "STOP":
                self.app, self.media = False, None
                self._set("IDLE", 0)
            elif kind == "SET_VOLUME":
                self.volume = data["volume"].get("level", self.volume)
            self._receiver_status(request)
        elif message.namespace.endswith("cast.media"):
            if kind == "LOAD":
                return self._load(data, request)
            if kind in ("PLAY", "PAUSE"):
                self.paused = kind == "PAUSE"
                self._set("PAUSED" if self.paused else "PLAYING")
            elif kind == "SEEK":
                self.paused = self.state == "PAUSED" and data.get("resumeState") != "PLAYBACK_START"
                self._set("BUFFERING", data["currentTime"])
                self.session_seek = getattr(self, "session_seek", 0) + 1
                threading.Thread(target=self._player, args=(self.session, self.session_seek), daemon=True).start()
            self._media_status(request)

    def _load(self, data, request):
        self.loads.append(data)
        if self.reject_next:
            how, self.reject_next = self.reject_next, None
            self.session += 1          # прежний фильм при этом прекращается
            self.media = None
            self._http(data["media"]["contentId"])
            failure = {"type": "LOAD_FAILED", "requestId": request}
            if how == "code":
                failure |= {"itemId": 1, "detailedErrorCode": 104}
            return self._send("media", failure, "web-1")
        self.session += 1
        self.session_seek = 0
        self.media = data["media"]
        self.paused = not data.get("autoplay", True)
        self._set("BUFFERING", data.get("currentTime", 0))
        self._media_status(request)
        threading.Thread(target=self._player, args=(self.session, 0), daemon=True).start()

    # ---- проигрыватель
    def _http(self, url):
        address = urllib.parse.urlsplit(url)
        with socket.socket() as link:     # своё соединение: у него маленький буфер, как в настоящей медленной сети
            link.settimeout(60)
            link.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 16)
            link.connect((address.hostname, address.port))
            link.sendall(f"GET {address.path} HTTP/1.0\r\nOrigin: https://www.gstatic.com\r\n\r\n".encode())
            data, started = bytearray(), time.monotonic()
            while part := link.recv(1 << 15):
                data += part
                if self.bandwidth:
                    time.sleep(max(0.0, len(data) * 8 / self.bandwidth - (time.monotonic() - started)))
                self._starve()
        head, _, body = bytes(data).partition(b"\r\n\r\n")
        head = head.decode()
        if " 200 " not in head.splitlines()[0]:
            raise ConnectionError(f"{head.splitlines()[0]} {url}")
        if "Access-Control-Allow-Origin: *" not in head:
            self.problems.append(f"no CORS: {url}")
        self.fetched.append(url.rsplit("/", 1)[1])
        return body

    def _starve(self):
        if self.state == "PLAYING" and self.position >= self.loaded:
            self.stalls += 1
            self._set("BUFFERING", self.loaded)
            self._media_status()

    def _player(self, session, seek):
        current = lambda: session == self.session and seek == self.session_seek and self.media  # noqa: E731
        try:
            media = self.media
            url = media["contentId"]
            base = url.rsplit("/", 1)[0]
            master = self._http(url).decode()
            playlists = [master.strip().splitlines()[-1], *re.findall(r'TYPE=AUDIO.*URI="(.+?)"', master)]
            lists = [self._http(f"{base}/{name}").decode().splitlines() for name in playlists]
            lines = lists[0]
            for name in re.findall(r'#EXT-X-MAP:URI="(.+?)"', "\n".join(sum(lists, []))):
                if self._http(f"{base}/{name}")[4:8] != b"ftyp":
                    self.problems.append(f"bad init {name}")
            files = [[x for x in part if x and x[0] != "#"] for part in lists]
            for track in media.get("tracks", []):
                if not self._http(track["trackContentId"]).startswith(b"WEBVTT"):
                    self.problems.append("bad subtitles")
            lengths = [float(x[8:].rstrip(",")) for x in lines if x.startswith("#EXTINF")]
            starts = [sum(lengths[:i]) for i in range(len(lengths))]
            k = max(i for i, s in enumerate(starts) if s <= self.base + 0.01)
            while current() and k < len(lengths):
                if self.break_next:
                    self.break_next = False
                    self._set("IDLE", 0, "ERROR")
                    return self._media_status()
                for name in [part[k] for part in files]:
                    data = self._http(f"{base}/{name}")
                    if len(data) <= 376:      # пустой сегмент: проигрыватель встаёт и ждёт
                        while current() and self.position < starts[k]:
                            time.sleep(0.05)
                        if current():
                            self._set("BUFFERING", starts[k])
                            self._media_status()
                        while current():
                            time.sleep(0.05)
                        return
                    good = data[4:8] == b"moof" if name.endswith(".m4s") else not len(data) % 188 and data[:1] == b"G"
                    if not good:
                        self.problems.append(f"bad segment {name}: {len(data)}")
                if current():
                    self.loaded = starts[k] + lengths[k]
                if self.state == "BUFFERING" and current():
                    self._set("PAUSED" if self.paused else "PLAYING")
                    self._media_status()
                k += 1
                while current() and starts[min(k, len(starts) - 1)] - self.position > 15:
                    time.sleep(0.05)
            while current() and (self.state != "PLAYING" or self.position < sum(lengths)):
                time.sleep(0.05)
            if current():
                self._set("IDLE", 0, "FINISHED")
                self._media_status()
        except Exception as error:
            if current():
                self.problems.append(f"player: {error!r} {getattr(error, 'url', '')} after {self.fetched[-4:]}")
                self._set("IDLE", 0, "ERROR")
                self._media_status()
