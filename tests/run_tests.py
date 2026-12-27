"""Сквозная проверка без телевизора: python tests/run_tests.py

Создаёт короткие видео, запускает настоящее окно программы и имитатор приставки.
"""
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path[:0] = [str(Path(__file__).parent.parent), str(Path(__file__).parent)]
sys.stdout.reconfigure(encoding="utf-8")

from PySide6.QtWidgets import QApplication  # noqa: E402

from fake_tv import FakeTv  # noqa: E402
from tvcast import app as ui, cast, ffmpeg as ff, media, mp4 as mp4box, stream  # noqa: E402

logging.basicConfig(level=logging.CRITICAL)
work = Path(tempfile.mkdtemp(prefix="tvtranslate_test_"))
failures = 0


def check(name: str, ok, details="") -> None:
    global failures
    failures += not ok
    print(("OK    " if ok else "ОШИБКА ") + name + ("" if ok else f"  {details}"), flush=True)


def make(name: str, *args: str) -> str:
    target = work / name
    result = ff.run([ff.ffmpeg(), "-v", "error", "-y", *args, str(target)])
    assert result.returncode == 0, result.stderr.decode()
    return str(target)


def times(session: stream.Session, k: int, kind: str) -> list[float]:
    data = session.segment(k)
    if session.plan.mp4:   # ffprobe прибавляет к времени показа отрицательные сдвиги, поэтому читаем метки сами
        track, scale = (mp4box.VIDEO_TRACK, mp4box.VIDEO_SCALE) if kind == "v" else (mp4box.AUDIO_TRACK, mp4box.AUDIO_RATE)
        out = []
        for name, at, _, end in mp4box.boxes(data):
            if name == b"moof":
                number, clock, samples = mp4box._parse(data[at:end])
                for length, _, show in samples if number == track else []:
                    out.append((clock + show) / scale)
                    clock += length
        return sorted(out)
    out = subprocess.run([ff.ffprobe(), "-v", "error", "-select_streams", kind, "-show_entries", "packet=pts_time",
                          "-of", "csv=p=0", "-"], input=data, capture_output=True).stdout.decode().split()
    return sorted(float(t.split(",")[0]) - media.TS_OFFSET for t in out)


video = lambda size, d: ["-f", "lavfi", "-i", f"testsrc2=s={size}:r=24000/1001:d={d}"]  # noqa: E731
tone = lambda f, d: ["-f", "lavfi", "-i", f"sine={f}:d={d}"]  # noqa: E731
(work / "s.srt").write_text("1\n00:00:02,000 --> 00:00:05,000\nПервая\n\n2\n00:00:40,000 --> 00:00:50,000\nВторая\n",
                            encoding="utf-8")
film = make("Фильм один.mkv", *video("1280x720", 90), *tone(440, 90), *tone(880, 90), "-i", str(work / "s.srt"),
            "-map", "0", "-map", "1", "-map", "2", "-map", "3", "-c:v", "libx264", "-preset", "veryfast", "-g", "140",
            "-c:a:0", "ac3", "-ac:a:0", "6", "-c:a:1", "aac", "-c:s", "srt", "-metadata:s:a:0", "language=rus",
            "-metadata:s:a:1", "language=eng", "-metadata:s:s:0", "language=rus")
mp4 = make("film.mp4", "-i", film, "-map", "0:v", "-map", "0:a:1", "-c", "copy")
avi = make("xvid.avi", *video("720x400", 40), *tone(440, 40), "-c:v", "mpeg4", "-vtag", "XVID", "-c:a", "libmp3lame")
ts = make("film.ts", *video("1280x720", 40), *tone(440, 40), "-c:v", "mpeg2video", "-b:v", "4M", "-c:a", "ac3")
x265 = lambda name, *args: make(name, *video("1280x720", 40), *tone(440, 40), "-c:v", "libx265", "-preset",  # noqa: E731
                                "ultrafast", "-bf", "4", "-x265-params", "log-level=error:keyint=100", "-c:a", "eac3", *args)
hevc = x265("hevc.mkv")
hevc10 = x265("hevc10.mp4", "-pix_fmt", "yuv420p10le", "-tag:v", "hvc1")
hdr = x265("hdr.mkv", "-vf", "format=yuv420p10le,setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc")
(work / "broken.avi").write_bytes(os.urandom(50_000))

print("— Поток: после перемотки сегменты те же, что и при непрерывном просмотре")
for path, copied in ((film, True), (mp4, True), (avi, False), (ts, False), (hevc, True), (hevc10, True), (hdr, False)):
    info = media.probe(path)
    plan = media.make_plan(info, media.QUALITIES["high"], info.audios[0])
    name = Path(path).suffix + " " + info.codec
    check(f"{name}: режим {'без перекодирования' if copied else 'с перекодированием'}", plan.copy == copied, plan.reason)
    linear, jumped = stream.Session(plan, str(work)), stream.Session(plan, str(work))
    frames = [times(linear, k, "v") for k in range(len(plan.bounds))]
    k = len(plan.bounds) - 3
    straight, after_seek = frames[k], times(jumped, k, "v")
    check(f"{name}: сегмент {k} совпал", straight and straight == after_seek, (straight[:2], after_seek[:2]))
    early = 0.3 if plan.mp4 else 0.15   # в HEVC после ключевого кадра идут несколько более ранних
    check(f"{name}: начинается вовремя", straight and abs(straight[0] - plan.bounds[k]) < early, plan.bounds[k])
    count = sum(map(len, frames))
    check(f"{name}: все кадры на месте", abs(count - info.duration * info.fps) < 4, count)
    sound, picture = times(jumped, k, "a"), after_seek
    check(f"{name}: звук рядом с картинкой", sound and picture and abs(sound[0] - picture[0]) < 0.7, (sound[:1], picture[:1]))
    linear.close()
    jumped.close()

print("— Повреждённые файлы, сбои и замер скорости")
info = media.probe(hevc)
half, hole = work / "half.mkv", work / "hole.mkv"
raw = Path(hevc).read_bytes()
half.write_bytes(raw[:len(raw) * 6 // 10])
hole.write_bytes(raw[:len(raw) // 2] + bytes(150_000) + raw[len(raw) // 2 + 150_000:])
for title, path in (("недокачанный", half), ("с дырой", hole)):
    info = media.probe(str(path))
    broken = stream.Session(media.make_plan(info, media.QUALITIES["high"], info.audios[0]), str(work))
    got = [broken.segment(k, 20) for k in range(len(broken.plan.bounds))]
    check(f"файл {title}: ни один запрос не завис", all(got), [g and len(g) for g in got])
    check(f"файл {title}: конец картинки замечен", (broken.ends_at is not None) == (path == half), broken.ends_at)
    broken.close()
for path in (film, hevc, avi):
    info = media.probe(path)
    plan = media.make_plan(info, media.QUALITIES["high"], info.audios[0])
    session = stream.Session(plan, str(work))
    whole, counts = stream.Session(plan, str(work)), []
    for k in range(len(plan.bounds)):
        if k in (1, 13):
            session._proc.kill()
        counts.append((len(times(session, k, "v")), len(times(whole, k, "v"))))
    check(f"{Path(path).suffix} {info.codec}: ffmpeg падал посреди фильма, но кадры все", all(a == b for a, b in counts), counts)
    session.close()
    whole.close()
info = media.probe(hevc)
session = stream.Session(media.make_plan(info, media.QUALITIES["high"], info.audios[0]), str(work))
for k in range(len(session.plan.bounds)):
    session.segment(k, kind="a")
runs = session._run
for k in range(len(session.plan.bounds)):
    session.segment(k, kind="v")
check("звук скачан раньше видео — ffmpeg не мечется", session._run == runs, session._run - runs)
session.close()

print("— Программа целиком с имитатором приставки")
openssl = shutil.which("openssl") or r"C:\Program Files\Git\usr\bin\openssl.exe"
subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=tv", "-keyout",
                str(work / "k"), "-out", str(work / "c")], check=True, capture_output=True)
(work / "tv.pem").write_text((work / "k").read_text() + (work / "c").read_text())
host = cast.local_addresses()[0][0]
tv = FakeTv(host, str(work / "tv.pem"))
qt = QApplication([])
cast.Discovery.start = lambda self: None   # без поиска: тест не должен трогать настоящие приставки в сети
store = ui.Store(work / "settings.json")
store.data.update(manual=[host], device=host)
window = ui.MainWindow(store)
window.show()
player = window.streamer.player


def wait(condition, timeout=30.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        qt.processEvents()
        time.sleep(0.01)
        if condition():
            return True
    return False


def step(name: str, condition, timeout=30.0) -> None:
    before = len(tv.problems)
    check(name, wait(condition, timeout), f"{player.state()} {window.message.text()!r} {tv.state} {tv.problems}")
    if tv.problems[before:]:
        print("      проигрыватель:", tv.problems[before:], flush=True)


says = lambda text: lambda: text in window.message.text()  # noqa: E731
playing = lambda: player.state().state == "PLAYING"  # noqa: E731
step("приставка найдена по IP", lambda: window.device_box.count() == 1)
window.add_paths([film, avi])
step("дорожки прочитаны", lambda: window.audio_box.count() == 2 and window.sub_box.count() == 2)
window.toggle()
step("фильм пошёл", playing)
window.toggle()
step("пауза", lambda: tv.state == "PAUSED" and player.state().state == "PAUSED")
window.seek_to(30)
step("перемотка на паузе не снимает с паузы", lambda: tv.state == "PAUSED" and tv.position == 30)
window.quality_box.setCurrentIndex(1)
window.on_options_changed()
step("смена качества на паузе тоже", lambda: len(tv.loads) == 2 and tv.state == "PAUSED")
window.quality_box.setCurrentIndex(0)
window.on_options_changed()
wait(lambda: len(tv.loads) == 3 and tv.state == "PAUSED")
tv.loads[:] = tv.loads[:1]
window.toggle()
step("продолжение", playing)
window.seek_to(45)
step("перемотка", lambda: tv.state == "PLAYING" and tv.position >= 45)
wait(lambda: False, 3.5)
window.sub_box.setCurrentIndex(1)
window.on_track_picked("sub")
step("субтитры", lambda: len(tv.loads) == 2 and "subs.vtt" in tv.fetched and playing())
check("место не потерялось", tv.loads[-1]["currentTime"] > 45, tv.loads[-1]["currentTime"])
window.audio_box.setCurrentIndex(1)
window.on_track_picked("audio")
step("смена озвучки", lambda: len(tv.loads) == 3 and playing())
check("озвучка та самая", window.streamer.session.plan.audio.lang == "eng")
window.burn_box.setChecked(True)
window.on_options_changed()
step("субтитры вшиты в картинку", lambda: len(tv.loads) == 4 and playing() and not window.streamer.session.plan.copy)
window.burn_box.setChecked(False)
window.seek_to(85)
step("сам включился следующий файл", lambda: window.streamer.path == avi and playing(), 45)
tv.app, tv.media = False, None
tv._set("IDLE", 0)
tv._receiver_status()
step("«Домой» на пульте", says("остановлен на телевизоре"))
for how in ("code", "silent"):
    window.streamer.no_copy.clear()
    tv.reject_next, count = how, len(tv.loads)
    window.play_path(film, 30)
    step("приставка отказалась — включилось перекодирование", lambda: len(tv.loads) == count + 2 and playing())
    check("с того же места", tv.loads[-1]["currentTime"] == 30, tv.loads[-1]["currentTime"])
window.play_path(str(work / "broken.avi"))
step("понятная ошибка для битого файла", says("повреждён"))
window.seek_to(70)
wait(lambda: False, 4)
window.stop()
step("стоп", lambda: not tv.app and not player.active)
check("место остановки запомнено", 69 < store.positions.get(film, 0) < 80, store.positions)
check("ошибок у проигрывателя нет", not tv.problems, tv.problems)
window.play_path(hevc)
step("запуск после остановки", playing)
check("HEVC идёт без перекодирования", window.streamer.session.plan.mp4
      and tv.loads[-1]["media"]["hlsVideoSegmentFormat"] == "fmp4" and {"v-0.m4s", "a-0.m4s"} <= set(tv.fetched))
window.seek_to(25)
step("перемотка HEVC", lambda: tv.state == "PLAYING" and tv.position >= 25)
tv.offline = True
tv.drop()
step("обрыв Wi-Fi замечен", says("прервалась"))
tv.offline = False
step("связь восстановилась, фильм идёт", lambda: says("восстановлена")() and playing())
tv.listener.close()
tv.drop()
window.GIVE_UP = 5
step("приставка пропала совсем", says("потеряна"), 90)
tv = FakeTv(host, None)
tv.problems.clear()
window.play_path(film)
step("приставка без шифрования: фильм пошёл", playing)
tv.offline = True
tv.drop()
step("без шифрования: обрыв замечен", says("прервалась"))
tv.offline = False
step("без шифрования: связь восстановилась", lambda: says("восстановлена")() and playing())
window.stop()
step("без шифрования: стоп", lambda: not tv.app and not player.active)

print("— Плохая сеть и большие файлы")
window.PATIENCE = 2.0
heavy = make("Тяжёлый.mkv", *video("1280x720", 120), *tone(440, 120), "-vf", "noise=alls=30:allf=t", "-c:v", "libx264",
             "-preset", "ultrafast", "-b:v", "8M", "-minrate", "8M", "-maxrate", "8M", "-bufsize", "8M", "-g", "120",
             "-c:a", "aac")
heavy_avi = make("Тяжёлый.avi", "-i", heavy, "-c:v", "mpeg4", "-q:v", "2", "-c:a", "libmp3lame")
session = lambda: window.streamer.session  # noqa: E731


def forget_speed() -> None:
    """Новый замер скорости: недокачанный при прежней скорости сегмент допишется в старый."""
    window.streamer.server.meter = stream.Meter()


window.play_path(heavy_avi)
step("тяжёлый фильм пошёл", playing)
count, tv.bandwidth = len(tv.loads), 6_000_000
forget_speed()
step("сеть просела — битрейт снижен на ходу", lambda: session().rate < 4_500_000, 60)
wait(lambda: False, 12)
stalls = tv.stalls
wait(lambda: False, 15)
speed = window.streamer.server.meter.speed()
check("скорость сети измерена верно", 4_500_000 < speed < 7_500_000, speed)
check("после этого подгрузок нет", tv.stalls == stalls and playing(), (stalls, tv.stalls, session().rate))
check("фильм при этом не перезапускался", len(tv.loads) == count, len(tv.loads) - count)
check("зритель видит, что происходит", says("Подстраиваюсь")(), window.message.text())
low, tv.bandwidth = session().rate, 0
session().rate_at -= 60
forget_speed()
step("сеть наладилась — битрейт вырос", lambda: session().rate > low * 1.4, 40)
forget_speed()
window.play_path(heavy)
step("тяжёлый фильм без перекодирования", lambda: playing() and session().plan.copy)
count, tv.bandwidth = len(tv.loads), 5_000_000
step("сеть не тянет исходное видео — включилось сжатие",
     lambda: len(tv.loads) == count + 1 and playing() and not session().plan.copy, 90)
check("с того же места", tv.loads[-1]["currentTime"] > 5, tv.loads[-1]["currentTime"])
tv.bandwidth = 0
window.streamer.no_copy.clear()
forget_speed()
window.play_path(film, 20)
step("фильм пошёл", playing)
wait(lambda: False, 3)
window.play_path(str(half))
step("недокачанный файл пошёл", playing)
window.seek_to(18)
step("место обрыва файла названо", says("обрывается на"), 40)
window.play_path(film, 20)
step("фильм пошёл снова", playing)
wait(lambda: False, 3)
count, tv.break_next = len(tv.loads), True
window.seek_to(40)
step("поток оборвался — фильм продолжился сам", lambda: len(tv.loads) == count + 1 and playing())
check("с того же места, без перекодирования", tv.loads[-1]["currentTime"] >= 39 and session().plan.copy,
      tv.loads[-1]["currentTime"])
wait(lambda: False, 3)
count, tv.offline = len(tv.loads), True
tv.drop()
tv.media = None
tv._set("IDLE", 0)
wait(says("прервалась"))
tv.offline = False
step("приставка за время обрыва забыла фильм — он продолжился", lambda: len(tv.loads) == count + 1 and playing(), 40)
slow = media.extract_subs
media.extract_subs = lambda *args: time.sleep(4) or slow(*args)
window.streamer._text_subs.__func__.__defaults__ = (1.0,)
window.streamer.subs.clear()
window.choice(window.streamer.infos[film])["sub"] = window.streamer.infos[film].subs[0].key
count = len(tv.loads)
window.play_path(film, 10)
step("субтитры достаются долго — фильм идёт без них", lambda: len(tv.loads) == count + 1 and playing(), 3.5)
step("об этом сказано", says("появятся чуть позже"), 2)
step("и подключаются, когда готовы", lambda: len(tv.loads) == count + 2 and playing() and tv.loads[-1]["media"].get("tracks"))
check("ошибок у проигрывателя нет", not tv.problems, tv.problems)
window.stop()
wait(lambda: not tv.app)
tv.no_apps = True
window.play_path(film)
step("неисправная служба Chromecast: понятная ошибка", says("закрыт доступ к серверам Google"))
window.close()
check("временные файлы убраны", not os.path.exists(window.streamer.workdir))
shutil.rmtree(work, ignore_errors=True)
print(f"\nОшибок: {failures}" if failures else "\nВсе проверки пройдены")
sys.stdout.flush()
os._exit(bool(failures))
