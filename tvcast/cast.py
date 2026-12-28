"""Поиск приставок Google Cast в сети и управление воспроизведением."""
from __future__ import annotations

import ipaddress
import logging
import re
import socket
import ssl
import threading
import types
import uuid
from collections.abc import Callable
from dataclasses import dataclass

import ifaddr
import pychromecast
import zeroconf
from pychromecast import dial, socket_client
from pychromecast.discovery import CastBrowser, SimpleCastListener
from pychromecast.models import CastInfo, HostServiceInfo

log = logging.getLogger("tvcast.cast")
CAST_PORT = 8009
MEDIA_RECEIVER = "CC1AD845"  # стандартный проигрыватель Google Cast
_VPN = re.compile(r"tun|tap|vpn|wireguard|sing|loopback|wsl|vmware|virtualbox", re.I)


class CastError(Exception):
    """Ошибка с понятным пользователю текстом."""


class _PlainSocket(socket.socket):
    """Обычный сокет с повадками SSLSocket, на которые рассчитывает pychromecast."""

    def pending(self) -> int:
        return 0

    def recv(self, size: int, flags: int = 0) -> bytes:
        try:
            return super().recv(size, flags)
        except BlockingIOError:
            raise ssl.SSLWantReadError() from None


class _CastContext(ssl.SSLContext):
    """TLS, а если приставка его не понимает — тот же протокол без шифрования.

    Так ведёт себя Mi TV Stick (MiTV-AESP0, Android 9, Cast 3.72), пока не скачает настройки с серверов
    Google: первые 4 байта TLS она принимает за длину сообщения и рвёт соединение. Со связью с Google
    та же приставка работает по TLS, поэтому способ выбирается заново при каждом подключении.
    """

    def wrap_socket(self, sock, *args, **kwargs):
        peer, timeout = sock.getpeername(), sock.gettimeout()
        try:
            return super().wrap_socket(sock, *args, **kwargs)
        except (ConnectionError, ssl.SSLEOFError) as error:
            log.info("%s:%s: TLS не принят (%s), подключаюсь без шифрования", *peer[:2], error)
        plain = _PlainSocket(socket.AF_INET, socket.SOCK_STREAM)
        plain.settimeout(timeout)
        try:
            plain.connect(peer)
        except BaseException:
            plain.close()
            raise
        return plain


# pychromecast умеет только TLS: подменяем контекст в нём одном, не трогая модуль ssl у остальных
_cast_ssl = types.ModuleType("ssl")
_cast_ssl.__dict__.update(vars(ssl), SSLContext=_CastContext)
socket_client.ssl = _cast_ssl


def local_addresses() -> list[tuple[str, int]]:
    """IPv4-адреса компьютера и длины масок; VPN и виртуальные сети — в конце списка."""
    found = []
    for adapter in ifaddr.get_adapters():
        for ip in adapter.ips:
            if ip.is_IPv4 and not ip.ip.startswith(("127.", "169.254.")):
                found.append((bool(_VPN.search(adapter.nice_name)), ip.ip, ip.network_prefix))
    return [(ip, prefix) for _, ip, prefix in sorted(found, key=lambda x: x[0])]


def address_for(host: str, port: int = CAST_PORT) -> str:
    """Адрес этого компьютера, по которому его увидит приставка (а не адрес внутри VPN)."""
    addresses = local_addresses()
    same_network = [ip for ip, prefix in addresses
                    if ipaddress.ip_address(host) in ipaddress.ip_network(f"{ip}/{prefix}", strict=False)]
    for ip in same_network + [ip for ip, _ in addresses if ip not in same_network]:
        try:
            socket.create_connection((host, port), timeout=3, source_address=(ip, 0)).close()
            return ip
        except OSError:
            continue
    raise CastError("Приставка не отвечает. Проверьте, что она включена и подключена к той же сети Wi-Fi.")


@dataclass(frozen=True)
class Device:
    name: str
    model: str
    host: str
    info: CastInfo


class Discovery:
    """Следит за появлением приставок. on_change вызывается из чужого потока."""

    def __init__(self, on_change: Callable[[], None]):
        self._on_change = on_change
        self._zeroconf: zeroconf.Zeroconf | None = None
        self._browser: CastBrowser | None = None
        self._manual: dict[str, Device] = {}

    def start(self) -> None:
        self.stop()
        addresses = [ip for ip, _ in local_addresses()]
        for choice in [addresses, *([ip] for ip in addresses)]:
            try:
                self._zeroconf = zeroconf.Zeroconf(interfaces=choice)
                break
            except OSError as error:
                log.warning("mDNS on %s: %s", choice, error)
        if not self._zeroconf:
            raise CastError("Нет подключения к локальной сети.")
        notify = lambda *_: self._on_change()  # noqa: E731
        self._browser = CastBrowser(SimpleCastListener(notify, notify, notify), self._zeroconf)
        self._browser.start_discovery()

    def stop(self) -> None:
        if self._browser:
            self._browser.stop_discovery()
        if self._zeroconf:
            self._zeroconf.close()
        self._browser = self._zeroconf = None

    @property
    def zconf(self) -> zeroconf.Zeroconf | None:
        return self._zeroconf

    def devices(self) -> list[Device]:
        found = dict(self._manual)
        for info in list(self._browser.devices.values()) if self._browser else []:
            if info.cast_type in (None, "cast"):  # колонки и группы колонок видео не покажут
                found[info.host] = Device(info.friendly_name or info.host, info.model_name or "", info.host, info)
        return sorted(found.values(), key=lambda d: d.name.lower())

    def add_manual(self, host: str) -> Device:
        """Приставка по IP — когда поиск в сети её не видит."""
        try:
            host = str(ipaddress.IPv4Address(host.strip()))
        except ValueError:
            raise CastError("Это не похоже на IP-адрес. Пример: 192.168.1.50") from None
        address_for(host)  # выбросит понятную ошибку, если приставка недоступна
        status = dial.get_device_info(host, timeout=5)
        service = HostServiceInfo(host, CAST_PORT)
        info = CastInfo({service}, status.uuid if status else uuid.uuid4(), status.model_name if status else "",
                        status.friendly_name if status else host, host, CAST_PORT, "cast",
                        status.manufacturer if status else "")
        self._manual[host] = Device(info.friendly_name or host, info.model_name or "", host, info)
        self._on_change()
        return self._manual[host]


@dataclass
class PlayerState:
    state: str = "IDLE"        # IDLE, LOADING, BUFFERING, PLAYING, PAUSED
    position: float = 0.0
    volume: float = 1.0
    muted: bool = False


class TvPlayer:
    """Одна приставка и то, что на ней играет. События приходят из чужого потока."""

    def __init__(self, on_state: Callable[[], None], on_end: Callable[[str], None]):
        self._on_state = on_state
        self._on_end = on_end   # причина: FINISHED, ERROR, STOPPED, LOST
        self._cast: pychromecast.Chromecast | None = None
        self._device: Device | None = None
        self._url: str | None = None
        self._started = False
        self.reconnecting = False
        self._lock = threading.Lock()

    @property
    def active(self) -> bool:
        return self._url is not None

    def connect(self, device: Device, zconf: zeroconf.Zeroconf | None) -> None:
        if self._cast and self._device == device and self._cast.socket_client.is_connected:
            return
        self.disconnect()
        cast = pychromecast.get_chromecast_from_cast_info(device.info, zconf, tries=None, retry_wait=2, timeout=8)
        try:
            cast.wait(timeout=12)
        except Exception as error:  # библиотека бросает разные типы ошибок
            cast.disconnect(timeout=1)
            raise CastError("Не удалось подключиться к приставке.") from error
        self._cast, self._device = cast, device
        cast.media_controller.register_status_listener(self)
        cast.register_status_listener(self)
        cast.register_connection_listener(self)

    def disconnect(self) -> None:
        self._url, self.reconnecting = None, False
        if self._cast:
            cast, self._cast = self._cast, None
            cast.disconnect(timeout=2)

    def load(self, url: str, title: str, position: float, duration: float, subtitles: str | None,
             mp4: bool = False, paused: bool = False) -> None:
        """Запускает поток. url — адрес сессии без имени файла."""
        cast = self._need_cast()
        master = url + "/master.m3u8"
        with self._lock:
            self._url, self._started = master, False
        formats = ("fmp4", "fmp4") if mp4 else ("ts", "mpeg2_ts")
        media_info = {"duration": duration, "hlsSegmentFormat": formats[0], "hlsVideoSegmentFormat": formats[1]}
        extra = {}
        if subtitles:
            extra = {"subtitles": subtitles, "subtitles_lang": "ru", "subtitles_mime": "text/vtt"}
        done, answer = threading.Event(), {}

        def finished(sent: bool, response: dict | None) -> None:
            answer.update(sent=sent, type=(response or {}).get("type"), reason=(response or {}).get("reason"))
            done.set()

        try:
            cast.media_controller.play_media(
                master, "application/x-mpegurl", title=title, current_time=position, stream_type="BUFFERED",
                autoplay=not paused,
                media_info=media_info, callback_function=finished, **extra)
        except Exception:
            self._url = None   # связь пропала, команда не ушла
            raise
        if not done.wait(60) or not answer["sent"]:
            self._url = None
            log.error("LOAD was not accepted: %s", answer)
            if answer.get("type") == "LAUNCH_ERROR":
                if answer["reason"] == "NOT_FOUND":  # не загрузился список приложений Cast с серверов Google
                    raise CastError("Приставка не может открыть проигрыватель Chromecast: скорее всего, ей закрыт доступ "
                                    "к серверам Google. Подключите приставку и компьютер к сети Wi-Fi с VPN.")
                raise CastError(f"Приставка не смогла открыть проигрыватель ({answer['reason']}). Перезагрузите её.")
            raise CastError("Приставка не ответила на команду воспроизведения.")
        if answer["type"] == "LOAD_FAILED":  # load_media_failed вызывается не для всех ошибок
            self._end("ERROR")

    def _need_cast(self) -> pychromecast.Chromecast:
        if not self._cast:
            raise CastError("Приставка не подключена.")
        return self._cast

    def play(self) -> None:
        self._need_cast().media_controller.play()

    def pause(self) -> None:
        self._need_cast().media_controller.pause()

    def seek(self, position: float) -> None:
        # Своя команда вместо media_controller.seek: та снимает с паузы и считает медленный ответ ошибкой.
        media = self._need_cast().media_controller
        if media.status.media_session_id is not None:
            media._send_command({"type": "SEEK", "currentTime": max(0.0, position)}, None)

    def set_volume(self, level: float) -> None:
        self._need_cast().set_volume(level)

    def stop(self) -> None:
        """Останавливает фильм и возвращает приставку на её главный экран."""
        with self._lock:
            was_active, self._url = self._url is not None, None
        if self._cast and was_active:
            self._cast.quit_app()

    def state(self) -> PlayerState:
        cast = self._cast
        if not cast:
            return PlayerState()
        media, status = cast.media_controller.status, cast.status
        state = PlayerState(volume=status.volume_level if status else 1.0,
                            muted=bool(status and status.volume_muted))
        if self._url:
            if media.content_id == self._url and media.player_state in ("PLAYING", "PAUSED", "BUFFERING"):
                state.state = media.player_state
                state.position = media.adjusted_current_time or 0.0
            else:
                state.state = "LOADING"
        return state

    # -------- события pychromecast

    def _end(self, reason: str) -> None:
        with self._lock:
            if not self._url:
                return
            self._url = None
        self._on_end(reason)

    def give_up(self, reason: str) -> None:
        """Прекращает ждать: приставка на связи без нашего фильма (ERROR), пропала (LOST) или фильм кончился (FINISHED)."""
        self._end(reason)

    def new_media_status(self, status) -> None:
        if self._url and status.content_id == self._url:
            if status.player_state in ("PLAYING", "PAUSED", "BUFFERING"):
                self._started = True
            elif status.player_state == "IDLE" and status.idle_reason in ("FINISHED", "ERROR", "CANCELLED"):
                self._end({"CANCELLED": "STOPPED"}.get(status.idle_reason, status.idle_reason))
        self._on_state()

    def load_media_failed(self, queue_item_id: int, error_code: int) -> None:
        log.warning("LOAD_FAILED item=%s code=%s", queue_item_id, error_code)
        self._end("ERROR")

    def new_cast_status(self, status) -> None:
        # На приставке открыли другое приложение или нажали «Домой»
        if self._url and self._started and status.app_id != MEDIA_RECEIVER:
            self._end("STOPPED")
        self._on_state()

    def new_connection_status(self, status) -> None:
        log.info("connection: %s", status.status)
        # После короткого обрыва Wi-Fi библиотека переподключается сама, а фильм тем временем
        # идёт из буфера. DISCONNECTED означает, что все попытки кончились.
        if status.status in ("LOST", "CONNECTED"):
            self.reconnecting = status.status == "LOST"
        elif status.status == "DISCONNECTED":
            self.reconnecting = False
            self._end("LOST")
