"""Окно программы."""
from __future__ import annotations

import ctypes
import json
import logging
import logging.handlers
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from PySide6.QtCore import QObject, QPointF, QRectF, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QColor, QIcon, QKeySequence, QPainter, QPixmap, QPolygonF, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QCheckBox, QComboBox, QFileDialog, QFormLayout, QHBoxLayout, QInputDialog,
    QLabel, QListWidget, QListWidgetItem, QMainWindow, QMessageBox, QPushButton, QSlider, QStyle, QVBoxLayout,
    QWidget,
)

from . import ffmpeg as ff
from . import media
from .cast import CastError, Device, Discovery, TvPlayer, address_for, local_addresses
from .stream import Session, StreamServer

log = logging.getLogger("tvcast.app")
APP = "TVTranslate"
DATA = Path(os.environ.get("LOCALAPPDATA", Path.home())) / APP
PATH_ROLE = Qt.ItemDataRole.UserRole
NO_SUBS = "Без субтитров"


def clock(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s // 3600}:{s // 60 % 60:02}:{s % 60:02}"


def app_icon() -> QIcon:
    pix = QPixmap(256, 256)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#1f6feb"))
    p.drawRoundedRect(QRectF(12, 36, 232, 156), 24, 24)
    p.drawRoundedRect(QRectF(78, 206, 100, 18), 9, 9)
    p.setBrush(QColor("white"))
    p.drawPolygon(QPolygonF([QPointF(104, 74), QPointF(104, 154), QPointF(172, 114)]))
    p.end()
    return QIcon(pix)


def button_icon(widget: QWidget, kind: QStyle.StandardPixmap) -> QIcon:
    """Стандартный значок, перекрашенный под цвет текста: иначе на тёмной теме он не виден."""
    icon = QIcon()
    for mode, group in ((QIcon.Mode.Normal, "Active"), (QIcon.Mode.Disabled, "Disabled")):
        pix = widget.style().standardIcon(kind).pixmap(32, 32)
        p = QPainter(pix)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
        palette = widget.palette()
        p.fillRect(pix.rect(), palette.color(getattr(palette.ColorGroup, group), palette.ColorRole.ButtonText))
        p.end()
        icon.addPixmap(pix, mode)
    return icon


class Store:
    """Настройки и места остановки, в JSON-файле."""

    def __init__(self, path: Path):
        self.path = path
        try:
            self.data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self.data = {}
        self.positions: dict[str, float] = self.data.setdefault("positions", {})

    def remember(self, path: str, position: float, duration: float) -> None:
        self.positions.pop(path, None)
        if 60 < position < duration * 0.95:
            self.positions[path] = round(position)
            for old in list(self.positions)[:-200]:
                del self.positions[old]

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(".tmp")
            temp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
            temp.replace(self.path)
        except OSError as error:
            log.warning("settings not saved: %s", error)


class SeekSlider(QSlider):
    """Ползунок, который прыгает к месту щелчка."""

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.maximum() > 0:
            self.setSliderDown(True)
            self._move(event)
            event.accept()

    def mouseMoveEvent(self, event):
        if self.isSliderDown():
            self._move(event)

    def mouseReleaseEvent(self, event):
        if self.isSliderDown():
            self._move(event)
            self.setSliderDown(False)

    def _move(self, event):
        value = QStyle.sliderValueFromPosition(self.minimum(), self.maximum(), int(event.position().x()), self.width())
        self.setSliderPosition(value)


class Playlist(QListWidget):
    dropped = Signal(list)

    def __init__(self):
        super().__init__()
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setAcceptDrops(True)
        self.setAlternatingRowColors(True)

    def dragEnterEvent(self, event):
        event.acceptProposedAction() if event.mimeData().hasUrls() else super().dragEnterEvent(event)

    def dragMoveEvent(self, event):
        event.acceptProposedAction() if event.mimeData().hasUrls() else super().dragMoveEvent(event)

    def dropEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            self.dropped.emit([u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()])
        else:
            super().dropEvent(event)

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.count():
            painter = QPainter(self.viewport())
            painter.setPen(self.palette().placeholderText().color())
            painter.drawText(self.viewport().rect(), Qt.AlignmentFlag.AlignCenter,
                             "Перетащите сюда фильмы или папку с сериалом")


class Streamer(QObject):
    """Готовит поток и командует приставкой в фоновых потоках, чтобы окно не зависало."""

    post = Signal(object)          # выполнить функцию в потоке окна
    status = Signal(str)
    failed = Signal(str, int)      # текст, номер команды «играть» (0 — не удалась другая команда)
    started = Signal(str, str, int)      # путь, пояснение, номер команды «играть»
    ended = Signal(str, str, int)        # путь, причина, номер команды «играть»
    subs_ready = Signal(str, str, bool)  # путь, ключ дорожки, вшивать ли: субтитры, которых не стали дожидаться
    devices_changed = Signal()

    def __init__(self):
        super().__init__()
        self.post.connect(self._run_posted, Qt.ConnectionType.QueuedConnection)
        self.workdir = tempfile.mkdtemp(prefix="tvtranslate_")
        self.commands = ThreadPoolExecutor(1, "commands")
        self.readers = ThreadPoolExecutor(2, "readers")
        self.extractor = ThreadPoolExecutor(1, "subs")
        self.subs: dict[tuple, Future] = {}
        self.discovery = Discovery(self.devices_changed.emit)
        self.player = TvPlayer(lambda: None, self._on_end)
        self.server: StreamServer | None = None
        self.session: Session | None = None
        self.path: str | None = None
        self.no_copy: dict[str, str] = {}   # файлы, которые отдаём только с перекодированием, и почему
        self.numbers = 0                 # сколько номеров уже выдано
        self.request = 0                 # номер последнего желания пользователя: «играть» или «стоп»
        self.playing = 0                 # номер команды, по которой идёт текущий фильм
        self.infos: dict[str, media.MediaInfo] = {}

    @Slot(object)
    def _run_posted(self, fn) -> None:
        fn()

    def begin(self) -> int:
        """Номер нового желания пользователя. Всё, что готовилось до него, запускать уже не нужно."""
        self.numbers += 1
        self.request = self.numbers
        return self.request

    def run(self, fn, *args, request: int = 0) -> None:
        """Команда приставке; ошибки показываются пользователю."""
        def job():
            try:
                fn(*args)
            except (CastError, media.MediaError) as error:
                self.failed.emit(str(error), request)
            except Exception as error:
                log.exception("command failed")
                self.failed.emit(f"Ошибка связи с приставкой: {error}", request)
        self.commands.submit(job)

    def info(self, path: str) -> media.MediaInfo:
        known = self.infos.get(path)
        if not known or known.stamp != media.stamp(path):   # файл могли докачать или заменить
            info = media.probe(path)
            keys = {s.key for s in info.subs}
            info.subs += [s for s in known.subs if s.path and s.key not in keys] if known else []
            self.infos[path] = info
        return self.infos[path]

    def play(self, request: int, path: str, device: Device, quality: str, audio: int | None, sub: str | None,
             burn: bool, position: float, paused: bool = False) -> None:
        self.run(self._play, request, path, device, quality, audio, sub, burn, position, paused, request=request)

    def _play(self, request: int, path: str, device: Device, quality: str, audio_index: int | None,
              sub_key: str | None, burn: bool, position: float, paused: bool) -> None:
        if request != self.request:
            return  # пользователь уже выбрал другое
        self.status.emit("Готовлю видео…")
        info = self.infos[path]
        audio = next((a for a in info.audios if a.index == audio_index), info.audios[0] if info.audios else None)
        sub = next((s for s in info.subs if s.key == sub_key), None)
        vtt = burn_file = None
        burn = bool(sub and (burn or sub.is_image))
        late = ""
        if sub and not sub.is_image:
            self.status.emit("Достаю субтитры из файла…")
            name, reading = self._text_subs(info, sub, burn)
            if name:
                vtt, burn_file = (None, name) if burn else (name, None)
            else:
                sub, burn = None, False
                late = ". Субтитры ещё читаются из файла, появятся чуть позже" if reading else ""
        plan = media.make_plan(info, media.QUALITIES[quality], audio, sub if burn else None, burn_file,
                               self.no_copy.get(path, ""), self.server.meter.speed() if self.server else None)
        position = min(max(position, 0.0), max(info.duration - 5, 0.0))
        session = Session(plan, self.workdir, vtt)
        try:
            first = max((k for k, b in enumerate(plan.bounds) if b <= position), default=0)
            if not session.segment(first):
                raise media.MediaError(f"Не удалось обработать видео. {session.error or ''}".strip())
            if request != self.request:
                return session.close()
            self.status.emit(f"Подключаюсь к «{device.name}»…")
            self.player.connect(device, self.discovery.zconf)
            address = address_for(device.host)
            if request != self.request:   # подключение бывает долгим: за это время могли нажать «Стоп»
                return session.close()
            if self.server and self.server.host != address:
                self._close_session()
                self.server.stop()
                self.server = None
            self.server = self.server or StreamServer(address)
        except BaseException:
            session.close()
            raise
        url = self.server.add(session)
        previous, self.session, self.path, self.playing = self.session, session, path, request
        self.status.emit("Запускаю на телевизоре…")
        try:
            self.player.load(url, Path(path).stem, position, info.duration, f"{url}/subs.vtt" if vtt else None,
                             plan.mp4, paused)
        except BaseException:
            self._close_session()
            raise
        finally:
            # Старый поток закрываем только теперь: до этой минуты приставка могла его читать.
            if previous:
                self.server.remove(previous)
        if plan.copy:
            note = "Видео идёт без перекодирования, в исходном качестве"
        else:
            encoder = ff.ENCODER_NAMES.get(session.encoder, session.encoder)
            note = f"Перекодирование на лету ({encoder}): {plan.reason}"
        self.started.emit(path, note + late, request)

    def _text_subs(self, info: media.MediaInfo, sub: media.SubTrack, burn: bool,
                   patience: float = 12.0) -> tuple[str | None, bool]:
        """Имя файла субтитров и читаются ли они ещё.

        Из большого файла они достаются минутами: тогда фильм начинаем без них.
        """
        key = (info.path, sub.key, burn, media.stamp(sub.path or info.path))   # исправленный файл читаем заново
        job = self.subs.get(key)
        known = bool(job)      # повторный запуск того же фильма: второй раз не ждём и не жалуемся
        if not job:
            job = self.subs[key] = self.extractor.submit(media.extract_subs, info, sub, self.workdir, burn)
        try:
            return job.result(timeout=0.5 if known else patience), False
        except media.MediaError:
            if known:
                return None, False
            raise
        except TimeoutError:
            if known:
                return None, True
            def finished(done: Future) -> None:
                if not done.cancelled():
                    if done.exception():
                        self.failed.emit(str(done.exception()), 0)
                    else:
                        self.subs_ready.emit(info.path, sub.key, burn)
            job.add_done_callback(finished)
            return None, True

    def stop(self) -> None:
        self.begin()
        self.run(self._stop)

    def _stop(self) -> None:
        try:
            self.player.stop()
        finally:
            self._close_session()

    def _close_session(self) -> None:
        if self.session and self.server:
            self.server.remove(self.session)
        self.session = self.path = None

    def _on_end(self, reason: str) -> None:
        self.ended.emit(self.path or "", reason, self.playing)

    def shutdown(self) -> None:
        self.begin()
        done = self.commands.submit(self._stop)
        try:
            done.result(timeout=5)
        except Exception:
            log.warning("receiver did not stop cleanly", exc_info=True)
        self.commands.shutdown(wait=False, cancel_futures=True)
        self.readers.shutdown(wait=False, cancel_futures=True)
        self.extractor.shutdown(wait=False, cancel_futures=True)
        ff.stop_all()
        self.player.disconnect()
        self.discovery.stop()
        for _ in range(20):  # ffmpeg держит папку ещё несколько мгновений после остановки
            shutil.rmtree(self.workdir, ignore_errors=True)
            if not os.path.exists(self.workdir):
                break
            time.sleep(0.1)


class MainWindow(QMainWindow):
    PATIENCE = 10.0   # сколько секунд подгрузки за минуту терпим, прежде чем вмешаться
    GIVE_UP = 600.0   # сколько ждём возвращения приставки в сеть

    def __init__(self, store: Store):
        super().__init__()
        self.store = store
        self.streamer = Streamer()
        self.choices: dict[str, dict] = {}     # путь -> {"audio": индекс, "sub": ключ}
        self.last_pick: dict[str, tuple[str, str] | None] = {"audio": None, "sub": None}
        self.pending: tuple[str, float, bool] | None = None   # что готовится к запуску: путь, место, на паузе ли
        self.hold_until = 0.0                  # после перемотки ждём подтверждения приставки
        self.loading_since = 0.0
        self.position = 0.0
        self.saved_at = 0.0
        self.was_reconnecting = False
        self.played_since = 0.0                # с какого момента фильм идёт после запуска
        self.lost_since = 0.0                  # с какого приставка на связи, но без нашего фильма
        self.stalls: deque[tuple[float, float]] = deque()   # недавние подгрузки: когда, сколько секунд
        self.ticked_at = self.paused_since = self.reconnecting_since = 0.0
        self.slowed_at = 0.0
        self.resumes: list[float] = []         # когда продолжали фильм после обрыва
        self.shown_rate: tuple = (None, 0)
        self.shown: str | None = None          # файл, дорожки которого показаны
        self._build()

        s = self.streamer
        s.status.connect(self.say)
        s.failed.connect(self.on_failed)
        s.started.connect(self.on_started)
        s.ended.connect(self.on_ended)
        s.subs_ready.connect(self.on_subs_ready)
        s.devices_changed.connect(self.fill_devices)
        self.timer = QTimer(self, interval=500, timeout=self.tick)
        self.timer.start()
        self.search()
        for host in self.store.data.get("manual", []):
            s.readers.submit(self._add_known, host)
        s.readers.submit(lambda: (ff.best_encoder(), ff.has_libplacebo()))

    # -------------------------------------------------------- интерфейс

    def _build(self) -> None:
        self.setWindowTitle(f"{APP} — фильмы на телевизор")
        self.setWindowIcon(app_icon())
        self.resize(820, 620)

        self.device_box = QComboBox()
        self.device_box.activated.connect(self.on_device_picked)
        refresh = QPushButton("Найти заново", clicked=self.search)
        by_ip = QPushButton("По IP-адресу…", clicked=self.add_by_ip)
        top = QHBoxLayout()
        top.addWidget(QLabel("Телевизор:"))
        top.addWidget(self.device_box, 1)
        top.addWidget(refresh)
        top.addWidget(by_ip)

        self.list = Playlist()
        self.list.dropped.connect(self.add_paths)
        self.list.itemDoubleClicked.connect(lambda item: self.play_item(item))
        self.list.currentItemChanged.connect(lambda *_: self.show_tracks())
        files = QHBoxLayout()
        for text, slot in (("Добавить файлы…", self.pick_files), ("Добавить папку…", self.pick_folder),
                           ("Убрать", self.remove_selected), ("Очистить", self.clear)):
            files.addWidget(QPushButton(text, clicked=slot))
        files.addStretch()

        self.audio_box, self.sub_box, self.quality_box = QComboBox(), QComboBox(), QComboBox()
        for key, quality in media.QUALITIES.items():
            self.quality_box.addItem(quality.title, key)
        self.quality_box.setCurrentIndex(max(0, self.quality_box.findData(self.store.data.get("quality", "high"))))
        self.burn_box = QCheckBox("Вшивать субтитры в картинку (если телевизор их не показывает)")
        self.burn_box.setChecked(bool(self.store.data.get("burn")))
        self.audio_box.activated.connect(lambda: self.on_track_picked("audio"))
        self.sub_box.activated.connect(lambda: self.on_track_picked("sub"))
        self.quality_box.activated.connect(self.on_options_changed)
        self.burn_box.clicked.connect(self.on_options_changed)
        sub_row = QHBoxLayout()
        sub_row.addWidget(self.sub_box, 1)
        sub_row.addWidget(QPushButton("Из файла…", clicked=self.pick_subs))
        form = QFormLayout()
        form.addRow("Озвучка:", self.audio_box)
        form.addRow("Субтитры:", sub_row)
        form.addRow("", self.burn_box)
        form.addRow("Качество:", self.quality_box)

        self.now = QLabel("Ничего не воспроизводится")
        font = self.now.font()
        font.setBold(True)
        self.now.setFont(font)
        self.slider = SeekSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 0)
        self.slider.sliderReleased.connect(lambda: self.seek_to(self.slider.sliderPosition()))
        self.slider.sliderMoved.connect(lambda value: self.time_label.setText(clock(value)))
        self.time_label, self.total_label = QLabel(clock(0)), QLabel(clock(0))
        seek_row = QHBoxLayout()
        seek_row.addWidget(self.time_label)
        seek_row.addWidget(self.slider, 1)
        seek_row.addWidget(self.total_label)

        pixmap = QStyle.StandardPixmap
        self.play_icon, self.pause_icon = button_icon(self, pixmap.SP_MediaPlay), button_icon(self, pixmap.SP_MediaPause)
        self.play_button = QPushButton(self.play_icon, "Смотреть", clicked=self.toggle)
        self.play_button.setMinimumWidth(130)
        self.stop_button = QPushButton(button_icon(self, pixmap.SP_MediaStop), "Стоп", clicked=self.stop)
        self.back_button = QPushButton("−30 с", clicked=lambda: self.jump(-30))
        self.forward_button = QPushButton("+30 с", clicked=lambda: self.jump(30))
        self.next_button = QPushButton(button_icon(self, pixmap.SP_MediaSkipForward), "Следующий",
                                       clicked=self.play_next)
        self.volume = QSlider(Qt.Orientation.Horizontal)
        self.volume.setRange(0, 100)
        self.volume.setFixedWidth(130)
        self.volume.setToolTip("Громкость на приставке")
        self.volume.sliderReleased.connect(
            lambda: self.streamer.run(self.streamer.player.set_volume, self.volume.value() / 100))
        controls = QHBoxLayout()
        for button in (self.play_button, self.stop_button, self.back_button, self.forward_button, self.next_button):
            controls.addWidget(button)
        controls.addStretch()
        controls.addWidget(QLabel("Громкость:"))
        controls.addWidget(self.volume)

        layout = QVBoxLayout()
        layout.setSpacing(10)
        layout.addLayout(top)
        layout.addWidget(self.list, 1)
        layout.addLayout(files)
        layout.addLayout(form)
        layout.addWidget(self.now)
        layout.addLayout(seek_row)
        layout.addLayout(controls)
        root = QWidget()
        root.setLayout(layout)
        self.setCentralWidget(root)
        self.message = QLabel()
        self.message.setWordWrap(True)
        self.message.setContentsMargins(8, 2, 8, 6)
        self.statusBar().setSizeGripEnabled(False)
        self.statusBar().addWidget(self.message, 1)
        QShortcut(QKeySequence(Qt.Key.Key_Space), self, activated=self.toggle)
        QShortcut(QKeySequence(Qt.Key.Key_Delete), self.list, activated=self.remove_selected)
        self.show_tracks()

    def say(self, text: str) -> None:
        self.message.setText(text)

    # -------------------------------------------------------- приставка

    def search(self) -> None:
        self.say("Ищу приставку в сети…")
        self.streamer.run(self.streamer.discovery.start)
        QTimer.singleShot(8000, self._search_result)

    def _search_result(self) -> None:
        if not self.device_box.count():
            self.say("Приставка не найдена. Проверьте, что она включена и что компьютер подключён "
                     "к той же сети Wi-Fi, либо укажите её IP-адрес.")

    def _add_known(self, host: str) -> None:
        try:
            self.streamer.discovery.add_manual(host)
        except CastError as error:
            log.info("known host %s: %s", host, error)

    def fill_devices(self) -> None:
        current = self.device_box.currentData()
        wanted = current.host if current else self.store.data.get("device")
        self.device_box.clear()
        devices = self.streamer.discovery.devices()
        log.info("devices: %s", [(d.name, d.model, d.host) for d in devices])
        for device in devices:
            self.device_box.addItem(f"{device.name}  ({device.model or 'Google Cast'}, {device.host})", device)
            if device.host == wanted:
                self.device_box.setCurrentIndex(self.device_box.count() - 1)
        if self.device_box.count() and not self.streamer.player.active:
            self.say("Приставка найдена. Выберите фильм и нажмите «Смотреть».")

    def on_device_picked(self) -> None:
        self.store.data["device"] = self.device_box.currentData().host
        self.store.save()

    def add_by_ip(self) -> None:
        host, ok = QInputDialog.getText(
            self, "Приставка по IP-адресу",
            "IP-адрес приставки (на ней: Настройки → Настройки устройства → Об устройстве → Статус):")
        if not ok or not host.strip():
            return

        def job():
            device = self.streamer.discovery.add_manual(host)
            self.streamer.post.emit(lambda: self._remember_manual(device))
        self.say("Проверяю адрес…")
        self.streamer.run(job)

    def _remember_manual(self, device: Device) -> None:
        manual = self.store.data.setdefault("manual", [])
        if device.host not in manual:
            manual.append(device.host)
        self.store.data["device"] = device.host
        self.store.save()
        for row in range(self.device_box.count()):
            if self.device_box.itemData(row).host == device.host:
                self.device_box.setCurrentIndex(row)

    # -------------------------------------------------------- список файлов

    def pick_files(self) -> None:
        masks = " ".join("*" + ext for ext in sorted(media.VIDEO_EXTENSIONS))
        files, _ = QFileDialog.getOpenFileNames(self, "Выберите фильмы", self.store.data.get("folder", ""),
                                                f"Видео ({masks});;Все файлы (*)")
        self.add_paths(files)

    def pick_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Выберите папку", self.store.data.get("folder", ""))
        if folder:
            self.add_paths([folder])

    def add_paths(self, paths: list[str]) -> None:
        have = {self.list.item(i).data(PATH_ROLE) for i in range(self.list.count())}
        first = None
        paths = [os.path.abspath(path) for path in paths]   # ffmpeg работает в другой папке
        for path in map(Path, paths):
            if path.is_dir():
                found = sorted((f for f in path.rglob("*") if f.suffix.lower() in media.VIDEO_EXTENSIONS and f.is_file()),
                               key=lambda f: str(f).lower())
            else:
                found = [path]
            for file in found:
                name = str(file)
                if name not in have:
                    have.add(name)
                    item = QListWidgetItem(file.name)
                    item.setData(PATH_ROLE, name)
                    item.setToolTip(name)
                    self.list.addItem(item)
                    first = first or item
        if paths:
            self.store.data["folder"] = str(Path(paths[0]).parent)
        if first:
            self.list.setCurrentItem(first)
        elif paths:
            self.say("Новых видеофайлов не найдено.")

    def remove_selected(self) -> None:
        for item in self.list.selectedItems():
            self.list.takeItem(self.list.row(item))

    def clear(self) -> None:
        self.list.clear()
        self.show_tracks()

    def item_for(self, path: str | None) -> QListWidgetItem | None:
        return next((self.list.item(i) for i in range(self.list.count())
                     if self.list.item(i).data(PATH_ROLE) == path), None)

    # -------------------------------------------------------- дорожки

    def show_tracks(self) -> None:
        item = self.list.currentItem()
        path = item.data(PATH_ROLE) if item else None
        self.shown = path
        self.audio_box.clear()
        self.sub_box.clear()
        info = self.streamer.infos.get(path) if path else None
        self.audio_box.setEnabled(bool(info and info.audios))
        self.sub_box.setEnabled(bool(info))
        if info:
            choice = self.choice(info)
            for track in info.audios:
                self.audio_box.addItem(track.label, track.index)
            self.audio_box.setCurrentIndex(self.audio_box.findData(choice["audio"]))
            self.sub_box.addItem(NO_SUBS, None)
            for track in info.subs:
                self.sub_box.addItem(track.label, track.key)
            row = self.sub_box.findData(choice["sub"]) if choice["sub"] else 0
            self.sub_box.setCurrentIndex(max(0, row))
        elif path:
            self.streamer.readers.submit(self._read_info, path)

    def _read_info(self, path: str) -> None:
        try:
            self.streamer.info(path)
        except media.MediaError as error:
            message = f"{Path(path).name}: {error}"
            self.streamer.post.emit(lambda: self.say(message) if self.shown == path else None)
        except Exception:
            log.exception("probe %s", path)
        else:
            self.streamer.post.emit(lambda: self.show_tracks() if self.shown == path else None)

    def choice(self, info: media.MediaInfo) -> dict:
        """Выбранные дорожки; для новой серии — такие же, как в прошлый раз."""
        if info.path not in self.choices:
            def same(tracks, wanted):
                if not wanted:
                    return None
                return (next((t for t in tracks if (t.lang, t.title) == wanted), None)
                        or next((t for t in tracks if t.lang and t.lang == wanted[0]), None))
            audio = (same(info.audios, self.last_pick["audio"]) or next((a for a in info.audios if a.default), None)
                     or (info.audios[0] if info.audios else None))
            sub = same(info.subs, self.last_pick["sub"])
            self.choices[info.path] = {"audio": audio.index if audio else None, "sub": sub.key if sub else None}
        return self.choices[info.path]

    def on_track_picked(self, kind: str) -> None:
        info = self.streamer.infos.get(self.shown or "")
        if not info:
            return
        value = (self.audio_box if kind == "audio" else self.sub_box).currentData()
        choice = self.choice(info)
        if choice[kind] == value:
            return
        choice[kind] = value
        tracks = info.audios if kind == "audio" else info.subs
        track = next((t for t in tracks if (t.index if kind == "audio" else t.key) == value), None)
        self.last_pick[kind] = (track.lang, track.title) if track else None
        self.restart_if_playing(info.path)

    def on_options_changed(self) -> None:
        self.store.data["quality"] = self.quality_box.currentData()
        self.store.data["burn"] = self.burn_box.isChecked()
        self.store.save()
        self.restart_if_playing(self.pending[0] if self.pending else self.streamer.path)

    def pick_subs(self) -> None:
        info = self.streamer.infos.get(self.shown or "")
        if not info:
            return self.say("Сначала выберите фильм в списке.")
        masks = " ".join("*" + ext for ext in sorted(media.SUBTITLE_EXTENSIONS))
        path, _ = QFileDialog.getOpenFileName(self, "Файл субтитров", str(Path(info.path).parent), f"Субтитры ({masks})")
        if path:
            path = str(Path(path))
            if not any(s.key == path for s in info.subs):
                info.subs.append(media.external_sub(path))
            self.choice(info)["sub"] = path
            self.show_tracks()
            self.restart_if_playing(info.path)

    # -------------------------------------------------------- воспроизведение

    def restart_if_playing(self, path: str | None) -> None:
        """Применяет новые настройки к фильму, который идёт или только готовится к запуску."""
        if self.pending:
            if self.pending[0] == path:
                self.play_path(*self.pending)
        elif path and self.streamer.player.active and self.streamer.path == path:
            self.play_path(path, self.position, self.streamer.player.state().state == "PAUSED")

    def play_item(self, item: QListWidgetItem | None) -> None:
        if not item:
            return self.say("Добавьте фильм в список.")
        path = item.data(PATH_ROLE)
        position = self.store.positions.get(path, 0)
        if position:
            box = QMessageBox(QMessageBox.Icon.Question, APP, f"Вы остановились на {clock(position)}.", parent=self)
            resume = box.addButton("Продолжить", QMessageBox.ButtonRole.AcceptRole)
            restart = box.addButton("С начала", QMessageBox.ButtonRole.DestructiveRole)
            box.addButton("Отмена", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(resume)
            box.exec()
            if box.clickedButton() not in (resume, restart):
                return
            position = position if box.clickedButton() is resume else 0
        self.list.setCurrentItem(item)
        self.play_path(path, position)

    def play_path(self, path: str, position: float = 0.0, paused: bool = False) -> None:
        device = self.device_box.currentData()
        if not device:
            return self.say("Приставка не выбрана. Нажмите «Найти заново» или укажите её IP-адрес.")
        self.store.data["device"] = device.host
        request = self.streamer.begin()
        self.pending = path, position, paused
        self.position = position
        self.hold_until = math.inf             # пока новый фильм не пошёл, время прежнего нас не касается
        self.loading_since = time.monotonic()
        self.played_since = self.lost_since = 0.0
        self.stalls.clear()
        self.now.setText(Path(path).name)

        def ready():
            if request != self.streamer.request:
                return  # пока файл читался, выбрали другой или нажали «Стоп»
            info = self.streamer.infos[path]
            choice = self.choice(info)
            if self.shown == path:
                self.show_tracks()
            self.streamer.play(request, path, device, self.quality_box.currentData(), choice["audio"], choice["sub"],
                               self.burn_box.isChecked(), position, paused)

        def read():
            try:
                self.streamer.info(path)
                self.streamer.post.emit(ready)
            except Exception as error:
                if not isinstance(error, media.MediaError):
                    log.exception("probe %s", path)
                self.streamer.failed.emit(f"{Path(path).name}: {error}", request)
        self.say("Читаю файл…")
        self.streamer.readers.submit(read)

    def toggle(self) -> None:
        player = self.streamer.player
        state = player.state().state
        if state in ("PLAYING", "BUFFERING"):
            self.streamer.run(player.pause)
        elif state == "PAUSED":
            self.streamer.run(player.play)
        elif state == "IDLE":
            self.play_item(self.list.currentItem() or self.list.item(0))

    def stop(self) -> None:
        self.remember_position()
        self.streamer.stop()
        self.idle("Остановлено")

    def jump(self, delta: float) -> None:
        if self.streamer.player.active:
            self.seek_to(self.position + delta)

    def seek_to(self, position: float) -> None:
        if not self.streamer.player.active:
            return
        self.position = min(max(0.0, position), max(0, self.slider.maximum() - 5))
        self.stalls.clear()
        self.hold_until = max(self.hold_until, time.monotonic() + 3)
        self.show_position()
        self.streamer.run(self.streamer.player.seek, self.position)

    def play_next(self) -> None:
        item = self.item_for(self.streamer.path) or self.list.currentItem()
        following = self.list.item(self.list.row(item) + 1) if item else None
        if following:
            self.remember_position()
            self.list.setCurrentItem(following)
            self.play_path(following.data(PATH_ROLE))
        else:
            self.say("Это последний файл в списке.")

    # -------------------------------------------------------- события

    def on_started(self, path: str, note: str, request: int) -> None:
        if not self.streamer.player.active:
            return  # фильм уже остановлен или не принят приставкой, об этом сказано
        self.slider.setMaximum(int(self.streamer.infos[path].duration))
        self.total_label.setText(clock(self.streamer.infos[path].duration))
        if request >= self.streamer.request:   # больше бывает, если выбранный следом файл успел не прочитаться
            self.streamer.request = request
            self.pending = None
            self.hold_until = 0.0
            self.now.setText(Path(path).name)
            self.say(note)

    def on_failed(self, text: str, request: int) -> None:
        streamer = self.streamer
        if request and request != streamer.request:
            return log.info("outdated command failed: %s", text)
        self.say(text)
        if request:
            self.pending = None
            self.hold_until = 0.0
            streamer.request = streamer.playing   # остаёмся с прежним фильмом, если он ещё идёт
            if streamer.player.active:
                self.now.setText(Path(streamer.path or "").name)
                self.position = streamer.player.state().position
                self.show_position()
        if not streamer.player.active and not self.pending:
            self.idle(text)
            streamer.run(streamer._close_session)   # прежний фильм мог кончиться, пока готовился новый

    def on_ended(self, path: str, reason: str, request: int) -> None:
        log.info("ended: %s %s", reason, path)
        if request < self.streamer.request:
            return  # уже запускается что-то другое
        session = self.streamer.session
        if reason == "FINISHED" and session and session.ends_at is not None \
                and session.plan.info.duration - session.ends_at > min(120, session.plan.info.duration * 0.1):
            self.remember_position()
            self.idle(f"Видео в файле обрывается на {clock(session.ends_at)}. Скорее всего, он скачан не полностью.")
        elif reason == "FINISHED":
            self.store.positions.pop(path, None)
            self.store.save()
            self.position = 0.0   # иначе переход к следующему файлу запомнит место в этом
            item = self.item_for(path)
            if item and self.list.item(self.list.row(item) + 1):
                return self.play_next()
            self.idle("Просмотр окончен")
        elif reason == "ERROR" and session and not session.requests:
            self.idle("Телевизор не смог получить видео с компьютера. Разрешите программе доступ в брандмауэре Windows.")
        elif reason == "ERROR" and self.can_resume():
            self.say("Поток прервался, продолжаю с того же места…")
            return self.play_path(path, self.position)
        elif reason == "ERROR" and session and session.plan.copy:
            self.streamer.no_copy[path] = "приставка не приняла исходное видео"
            self.say("Приставка не приняла исходное видео, включаю перекодирование…")
            return self.play_path(path, self.position)
        elif reason == "ERROR":
            self.idle("Приставка не смогла воспроизвести видео. " + (session.error or "" if session else ""))
        else:
            self.remember_position()
            if reason == "LOST":
                self.streamer.run(self.streamer.player.disconnect)
            self.idle({"STOPPED": "Просмотр остановлен на телевизоре"}.get(reason, "Связь с приставкой потеряна"))
        self.streamer.run(self.streamer._close_session)

    def can_resume(self) -> bool:
        """Фильм шёл нормально и оборвался: виновата сеть, а не формат. Но не повторяем без конца."""
        now = time.monotonic()
        self.resumes = [t for t in self.resumes if now - t < 300]
        if not self.played_since or now - self.played_since < self.PATIENCE or len(self.resumes) >= 5:
            return False
        self.resumes.append(now)
        return True

    def on_subs_ready(self, path: str, key: str, burn: bool) -> None:
        info = self.streamer.infos.get(path)
        if info and self.choice(info)["sub"] == key and self.burn_box.isChecked() == burn:
            self.restart_if_playing(path)

    def watch_network(self, state: str) -> None:
        """Следит за подгрузками: сам проигрыватель битрейт исходного видео снизить не может."""
        now, streamer = time.monotonic(), self.streamer
        spent, self.ticked_at = min(now - self.ticked_at, 2.0), now
        session, player = streamer.session, streamer.player
        if player.reconnecting:
            self.lost_since = 0.0
            self.reconnecting_since = self.reconnecting_since or now
            if now - self.reconnecting_since > self.GIVE_UP:
                self.reconnecting_since = 0.0
                player.give_up("LOST")
            return
        self.reconnecting_since = 0.0
        if not session or streamer.playing < streamer.request:
            return
        if state == "PLAYING":
            self.played_since = self.played_since or now
            if not session.plan.copy and self.shown_rate != (session, session.rate):
                if self.shown_rate[0] is session:
                    self.say(f"Подстраиваюсь под скорость Wi-Fi: до {session.rate / 1e6:.1f} Мбит/с")
                self.shown_rate = (session, session.rate)
        if state != "LOADING" or not self.played_since:
            self.lost_since = 0.0
        else:   # после обрыва связи приставка нашего фильма не помнит
            self.lost_since = self.lost_since or now
            if now - self.lost_since > self.PATIENCE:
                self.lost_since = 0.0
                return player.give_up("ERROR")
        if state not in ("BUFFERING", "LOADING"):
            return
        # Подгрузки складываем за минуту: на слабой сети фильм не стоит, а играет рывками.
        self.stalls.append((now, spent))
        while now - self.stalls[0][0] > 60:
            self.stalls.popleft()
        if sum(seconds for _, seconds in self.stalls) < self.PATIENCE:
            return
        if session.ends_at is not None and self.position > session.ends_at - 15:
            return player.give_up("FINISHED")   # дальше в файле картинки нет, ждать нечего
        meter = streamer.server.meter
        speed = meter.speed()
        if now - self.slowed_at < 45 or not speed or not meter.alive() or speed > session.load() * 1.05:
            return
        log.info("stalled: network %.1f Mbit/s, video %.1f", speed / 1e6, session.load() / 1e6)
        if not session.plan.copy and now - session.rate_at < 30:
            return   # битрейт только что подобран на ходу, даём ему время
        self.slowed_at = now
        if not session.plan.copy and session.rate <= media.MIN_RATE:
            return self.say(f"Wi-Fi слишком медленный для видео: {speed / 1e6:.1f} Мбит/с. "
                            "Поставьте приставку или компьютер ближе к роутеру.")
        path = streamer.path
        streamer.no_copy[path] = "Wi-Fi не успевает за исходным видео"
        self.play_path(path, self.position)
        self.say("Wi-Fi не успевает, уменьшаю битрейт…")

    def idle(self, text: str) -> None:
        self.say(text)
        self.pending = None
        self.now.setText("Ничего не воспроизводится")
        self.slider.setRange(0, 0)
        self.position = 0.0
        self.time_label.setText(clock(0))
        self.total_label.setText(clock(0))

    def show_position(self) -> None:
        if not self.slider.isSliderDown():
            self.slider.setValue(int(self.position))
            self.time_label.setText(clock(self.position))

    def remember_position(self) -> None:
        info = self.streamer.infos.get(self.streamer.path or "")
        if info and self.position and self.hold_until != math.inf:
            self.store.remember(info.path, self.position, info.duration)
            self.store.save()

    def tick(self) -> None:
        state = self.streamer.player.state()
        playing = state.state in ("PLAYING", "BUFFERING")
        active = self.streamer.player.active
        self.play_button.setIcon(self.pause_icon if playing else self.play_icon)
        self.play_button.setText("Пауза" if playing else "Продолжить" if state.state == "PAUSED" else "Смотреть")
        for widget in (self.back_button, self.forward_button, self.next_button, self.volume):
            widget.setEnabled(active)
        self.stop_button.setEnabled(active or bool(self.pending))   # запуск, который затянулся, можно отменить
        reconnecting = self.streamer.player.reconnecting
        if reconnecting != self.was_reconnecting:
            self.was_reconnecting = reconnecting
            if active:
                self.say("Связь с приставкой прервалась, переподключаюсь…" if reconnecting else "Связь восстановлена")
        if not self.volume.isSliderDown():
            self.volume.setValue(round(state.volume * 100))
        if state.state in ("PLAYING", "PAUSED", "BUFFERING"):
            self.loading_since = 0.0
            settled = time.monotonic() > self.hold_until
            if settled and state.position:
                self.position = min(state.position, self.slider.maximum() or state.position)
            self.show_position()
            if settled and time.monotonic() - self.saved_at > 10:
                self.saved_at = time.monotonic()
                self.remember_position()
        elif state.state == "LOADING" and self.loading_since and time.monotonic() - self.loading_since > 20:
            session = self.streamer.session
            if session and not session.requests:
                self.say("Телевизор не забирает видео. Скорее всего, его блокирует брандмауэр Windows: "
                         f"разрешите доступ программе {APP}.")
        self.watch_network(state.state)
        self.paused_since = (self.paused_since or time.monotonic()) if state.state == "PAUSED" else 0.0
        # На паузе компьютер ещё час не засыпает: иначе «Продолжить» с пульта не сработает.
        paused = self.paused_since and time.monotonic() - self.paused_since < 3600
        self.keep_awake(bool(playing or paused or state.state == "LOADING"))

    def keep_awake(self, on: bool) -> None:
        """Не даём компьютеру уснуть во время фильма (экран гаснуть может)."""
        if sys.platform == "win32" and getattr(self, "_awake", None) != on:
            self._awake = on
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | (0x1 if on else 0))

    def closeEvent(self, event) -> None:
        if self.streamer.player.active:
            answer = QMessageBox.question(self, APP, "Фильм на телевизоре остановится. Закрыть программу?")
            if answer != QMessageBox.StandardButton.Yes:
                return event.ignore()
            self.remember_position()
        self.timer.stop()
        self.keep_awake(False)
        self.store.save()
        self.streamer.shutdown()
        event.accept()


def check_build() -> int:
    """Проверка сборки без окна и сети: ffmpeg и ffprobe лежат рядом с программой и запускаются."""
    if sys.platform == "win32":
        ctypes.windll.kernel32.SetErrorMode(1)   # если не хватает DLL, нужен код ошибки, а не окно Windows
    try:
        for tool in (ff.ffmpeg(), ff.ffprobe()):
            if getattr(sys, "frozen", False) and not Path(tool).is_relative_to(Path(sys.executable).parent):
                raise FileNotFoundError(f"{Path(tool).name} взят не из сборки: {tool}")
            code = ff.run([tool, "-version"], timeout=60).returncode
            if code:
                raise OSError(f"{tool} завершился с кодом {code:#x}")
    except (OSError, subprocess.TimeoutExpired) as error:
        log.error("check: %s", error)
        return 1
    log.info("check: encoder=%s libplacebo=%s addresses=%s", ff.best_encoder(), ff.has_libplacebo(), local_addresses())
    return 0


def main() -> int:
    DATA.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(DATA / "log.txt", maxBytes=1_000_000, backupCount=1, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler], format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if sys.platform == "win32":
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP)
    app = QApplication(sys.argv)
    app.setApplicationName(APP)
    if "--check" in sys.argv:
        return check_build()
    try:
        ff.ffmpeg(), ff.ffprobe()
    except FileNotFoundError as error:
        QMessageBox.critical(None, APP, str(error))
        return 1
    window = MainWindow(Store(DATA / "settings.json"))
    window.show()
    window.add_paths([arg for arg in sys.argv[1:] if Path(arg).exists()])
    return app.exec()
