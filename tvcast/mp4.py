"""MP4 без сторонних библиотек: список ключевых кадров файла и нарезка потока ffmpeg на сегменты HLS."""
from __future__ import annotations

import math
import struct
from bisect import bisect_right
from collections import deque
from itertools import accumulate

VIDEO_TRACK, AUDIO_TRACK = 1, 2   # так ffmpeg нумерует дорожки: сначала видео, потом звук
VIDEO_SCALE = 90000     # единиц времени в секунде у видео
AUDIO_RATE = 48000      # и у звука
AAC_FRAME = 1024        # отсчётов в одном кадре AAC
KEY, NOT_KEY = 0x02000000, 0x01010000   # признаки ключевого и обычного кадра

Sample = tuple[int, int, int]           # длительность, размер, на сколько показ позже декодирования


def boxes(data, start: int = 0, end: int | None = None):
    """Блоки одного уровня: тип, начало, начало содержимого, конец. Неполный последний блок пропускается."""
    end = len(data) if end is None else end
    while start + 8 <= end:
        size, kind, head = int.from_bytes(data[start:start + 4], "big"), bytes(data[start + 4:start + 8]), 8
        if size == 1:
            size, head = int.from_bytes(data[start + 8:start + 16], "big"), 16
        if size < head:
            raise ValueError(f"bad MP4 box {kind!r}")
        if start + size > end:
            return
        yield kind, start, start + head, start + size
        start += size


def _find(data, start: int, end: int, *path: bytes) -> tuple[int, int] | None:
    """Границы содержимого вложенного блока."""
    for name in path:
        found = next(((a, b) for kind, _, a, b in boxes(data, start, end) if kind == name), None)
        if not found:
            return None
        start, end = found
    return start, end


def _box(kind: bytes, *parts: bytes) -> bytes:
    body = b"".join(parts)
    return struct.pack(">I4s", len(body) + 8, kind) + body


EMPTY = _box(b"styp", b"msdh", bytes(4))   # сегмент без кадров
SILENCE = bytes.fromhex("21100000001c")   # тишина: такой кадр выдаёт кодировщик AAC в ffmpeg для стерео


# ---------------------------------------------------------------- ключевые кадры файла

def file_keyframes(path: str, number: int = 0) -> list[float]:
    """Времена показа ключевых кадров видеодорожки (number — какой по счёту) по таблицам moov, без чтения самого видео."""
    with open(path, "rb") as f:
        at = 0
        while True:
            f.seek(at)
            head = f.read(16)
            if len(head) < 8:
                return []
            size, kind = struct.unpack(">I4s", head[:8])
            size = int.from_bytes(head[8:16], "big") if size == 1 else size
            if kind == b"moov":
                if size > 256 << 20:
                    return []
                f.seek(at)
                moov = f.read(size)
                break
            if size < 8:
                return []
            at += size
    _, _, start, end = next(boxes(moov))
    movie = _find(moov, start, end, b"mvhd")
    movie_scale = struct.unpack_from(">I", moov, movie[0] + (20 if moov[movie[0]] else 12))[0]
    videos = []
    for kind, _, a, b in boxes(moov, start, end):
        if kind == b"trak":
            handler = _find(moov, a, b, b"mdia", b"hdlr")
            if handler and moov[handler[0] + 8:handler[0] + 12] == b"vide":
                videos.append((a, b))
    return _track_keyframes(moov, *videos[number], movie_scale)


def _track_keyframes(moov: bytes, a: int, b: int, movie_scale: int) -> list[float]:
    def table(name: bytes, row: str) -> list[tuple]:
        found = _find(moov, a, b, b"mdia", b"minf", b"stbl", name)
        if not found:
            return []
        count = struct.unpack_from(">I", moov, found[0] + 4)[0]
        size = struct.calcsize(row)
        return list(struct.iter_unpack(row, moov[found[0] + 8:found[0] + 8 + count * size]))

    header = _find(moov, a, b, b"mdia", b"mdhd")[0]
    scale = struct.unpack_from(">I", moov, header + (20 if moov[header] else 12))[0]
    keys = [number - 1 for number, in table(b"stss", ">I")]
    durations = table(b"stts", ">II")
    if not keys or not durations:
        return []

    offset = 0.0                      # список правок: пауза в начале и пропуск первых кадров
    edits = _find(moov, a, b, b"edts", b"elst")
    if edits:
        at, count = edits[0] + 8, struct.unpack_from(">I", moov, edits[0] + 4)[0]
        row = ">Qqi" if moov[edits[0]] else ">Iii"
        for i in range(count):
            length, media_time, _ = struct.unpack_from(row, moov, at + i * struct.calcsize(row))
            if media_time >= 0:
                offset -= media_time / scale
                break
            offset += length / movie_scale

    def runs(rows: list[tuple]) -> list[int]:
        return [0, *accumulate(count for count, _ in rows)]

    starts, times = runs(durations), [0, *accumulate(count * step for count, step in durations)]
    shifts = table(b"ctts", ">Ii")
    shift_starts = runs(shifts)
    out = []
    for key in keys:
        i = min(bisect_right(starts, key) - 1, len(durations) - 1)
        time = times[i] + (key - starts[i]) * durations[i][1]
        if shifts:
            time += shifts[min(bisect_right(shift_starts, key) - 1, len(shifts) - 1)][1]
        out.append(time / scale + offset)
    return out


# ---------------------------------------------------------------- фрагменты

def _track_of(moof) -> int:
    return struct.unpack_from(">I", moof, _find(moof, 8, len(moof), b"traf", b"tfhd")[0] + 4)[0]


def _parse(moof: bytes) -> tuple[int, int, list[Sample]]:
    """Фрагмент от ffmpeg, где всегда одна дорожка: её номер, время декодирования и кадры."""
    at = _find(moof, 8, len(moof), b"traf", b"tfhd")[0]
    flags, track = struct.unpack_from(">II", moof, at)
    at += 8 + 8 * (flags & 1) + 2 * (flags & 2)
    defaults = [0, 0, 0]
    for i, bit in enumerate((0x8, 0x10)):
        if flags & bit:
            defaults[i] = struct.unpack_from(">I", moof, at)[0]
            at += 4
    at = _find(moof, 8, len(moof), b"traf", b"tfdt")[0]
    time = struct.unpack_from(">Q" if moof[at] else ">I", moof, at + 4)[0]
    at = _find(moof, 8, len(moof), b"traf", b"trun")[0]
    flags, count = struct.unpack_from(">II", moof, at)
    at += 8 + 4 * (flags & 0x5).bit_count()
    # поля кадра идут в таком порядке; признаки (0x400) не нужны: ключевой кадр всегда первый
    row = ">" + "".join(code for bit, code in ((0x100, "I"), (0x200, "I"), (0x400, "4x"), (0x800, "i")) if flags & bit)
    if row == ">":
        return track, time, [tuple(defaults)] * count
    present = [i for i, bit in enumerate((0x100, 0x200, 0x800)) if flags & bit]
    samples = []
    for values in struct.iter_unpack(row, moof[at:at + count * struct.calcsize(row)]):
        sample = list(defaults)
        for i, value in zip(present, values):
            sample[i] = value
        samples.append(tuple(sample))
    return track, time, samples


def _fragment(number: int, track: int, time: int, samples: list[Sample], data: bytes) -> bytes:
    """moof + mdat. Сдвиги показа могут быть отрицательными."""
    rows = b"".join(struct.pack(">IIi", *sample) for sample in samples)
    other = NOT_KEY if track == VIDEO_TRACK else KEY

    def moof(offset: int) -> bytes:
        return _box(b"moof", _box(b"mfhd", struct.pack(">II", 0, number)), _box(
            b"traf",
            _box(b"tfhd", struct.pack(">III", 0x020020, track, other)),
            _box(b"tfdt", struct.pack(">IQ", 0x01000000, max(0, time))),
            _box(b"trun", struct.pack(">IIiI", 0x01000B05, len(samples), offset, KEY), rows)))
    return moof(len(moof(0)) + 8) + _box(b"mdat", data)


def only_track(data: bytes, track: int) -> bytes:
    """Оставляет одну дорожку: проигрыватель берёт видео и звук отдельными списками."""
    out, wanted = bytearray(), True
    for kind, at, inner, end in boxes(data):
        if kind == b"moov":
            parts = []
            for name, a, b, c in boxes(data, inner, end):
                part = data[a:c]
                if name == b"trak":
                    head = _find(data, b, c, b"tkhd")[0]
                    if struct.unpack_from(">I", data, head + (20 if data[head] else 12))[0] != track:
                        continue
                elif name == b"mvex":
                    part = _box(b"mvex", *(data[x:z] for item, x, y, z in boxes(data, b, c)
                                           if item != b"trex" or struct.unpack_from(">I", data, y + 4)[0] == track))
                parts.append(part)
            out += _box(b"moov", *parts)
            continue
        if kind == b"moof":
            wanted = _track_of(data[at:end]) == track
        if kind not in (b"moof", b"mdat") or wanted:
            out += data[at:end]
    return bytes(out) or EMPTY


def _signed(length: int) -> int:
    """Отрицательную длительность кадра ffmpeg пишет как беззнаковую."""
    return length - (1 << 32 if length >> 31 else 0)


def _shifted(samples: list[Sample], first: int, last: int) -> list[Sample]:
    """Сдвигает время декодирования на first в начале и на last в конце, время показа не меняется.

    В повреждённых файлах время может скакать назад; тогда кадры идут вплотную друг за другом.
    """
    old, new, times = 0, first, []
    for n, (length, _, show) in enumerate(samples):
        new = max(new, old + first + (last - first) * n // len(samples)) if n else first
        times.append((new, old + show - new))
        old += _signed(length)
        new += 1
    end = max(new, old + last)
    ends = [time for time, _ in times[1:]] + [end]
    limit = (1 << 31) - 1
    return [(min(after - time, limit), size, max(-limit, min(show, limit)))
            for (time, show), after, (_, size, _) in zip(times, ends, samples)]


class _Open:
    """Начатый сегмент: ждёт остальное видео и звук."""

    def __init__(self, number: int, start: float, shift: int):
        self.number, self.start, self.shift = number, start, shift
        self.video: list[tuple[int, list[Sample], bytes]] = []


class Mp4Cutter:
    """Режет фрагментированный MP4 от ffmpeg (по фрагменту на ключевой кадр) на сегменты HLS.

    Проигрыватели привязывают начало сегмента к времени декодирования его первого кадра, причём видео и
    звук по отдельности. Поэтому время декодирования первого кадра делаем равным времени его показа, а звук
    режем по тому же моменту с точностью до половины кадра AAC. Метки времени равны времени фильма.
    """

    def __init__(self, bounds: list[float], start: int, audio: bool, offset: float):
        self.bounds = bounds
        self.next = start
        self.has_audio = audio
        self.offset = offset          # насколько метки ffmpeg больше времени фильма
        self.init = b""               # описание дорожек, нужно проигрывателю до первого сегмента
        self.video_seen = False
        self.tail = bytearray()
        self.moof: tuple[int, int, list[Sample]] | None = None
        self.open: deque[_Open] = deque()
        self.sound: deque[tuple[float, bytes]] = deque()
        self.sound_end: float | None = None   # докуда звук уже отдан

    def feed(self, data: bytes) -> list[tuple[int, bytes]]:
        self.tail += data
        done, used = [], 0
        for kind, at, inner, end in boxes(self.tail):
            used = end
            if kind in (b"ftyp", b"moov"):
                self.init += self.tail[at:end]
            elif kind == b"moof":
                self.moof = _parse(bytes(self.tail[at:end]))
            elif kind == b"mdat":
                track, time, samples = self.moof
                seen = (self._video if track == VIDEO_TRACK else self._audio)(time, samples, bytes(self.tail[inner:end]))
                while len(self.open) > 1 and (not self.has_audio or seen >= self.open[1].start):
                    done.append(self._close())
        del self.tail[:used]
        return done

    def _video(self, time: int, samples: list[Sample], data: bytes) -> float:
        self.video_seen = True
        shift = samples[0][2]
        pts = (time + shift) / VIDEO_SCALE - self.offset
        if self.next < len(self.bounds) and (self.next == 0 or pts >= self.bounds[self.next] - 0.01):
            self.open.append(_Open(self.next, pts, shift))
            self.next += 1
            # ключевой кадр мог перескочить через несколько границ — тогда промежуточные сегменты пустые
            while self.next < len(self.bounds) and pts >= self.bounds[self.next] - 0.01:
                self.open.append(_Open(self.next, pts, shift))
                self.next += 1
        if self.open:
            self.open[-1].video.append((time - round(self.offset * VIDEO_SCALE), samples, data))
        return pts - 5                # столько ждём звук, который отстал или кончился раньше видео

    def _audio(self, time: int, samples: list[Sample], data: bytes) -> float:
        at, pts = 0, 0.0
        for _, size, _ in samples:
            pts = time / AUDIO_RATE - self.offset
            self.sound.append((pts, data[at:at + size]))
            at, time = at + size, time + AAC_FRAME
        return pts

    def _close(self) -> tuple[int, bytes]:
        segment = self.open.popleft()
        following = self.open[0] if self.open else None
        out, number = [], segment.number * 2 + 1
        for i, (time, samples, data) in enumerate(segment.video):
            # к началу следующего сегмента сдвиг плавно приходит к его значению, иначе на стыке будет разрыв
            last = segment.shift
            if following and i == len(segment.video) - 1:
                last = following.shift
            out.append(_fragment(number, VIDEO_TRACK, time + segment.shift,
                                 _shifted(samples, segment.shift, last), data))
        if self.has_audio and segment.video:
            at, frames = self._sound(segment, following)
            if frames:
                out.append(_fragment(number + 1, AUDIO_TRACK, round(at * AUDIO_RATE),
                                     [(AAC_FRAME, len(data), 0) for data in frames], b"".join(frames)))
        return segment.number, b"".join(out) or EMPTY

    def _sound(self, segment: _Open, following: _Open | None) -> tuple[float, list[bytes]]:
        """Кадры звука сегмента и время первого из них.

        Звук бывает короче видео или начинается позже. Сегмент без звука остановил бы проигрыватель,
        поэтому всюду, где есть картинка, недостающее заполняем тишиной.
        """
        step = AAC_FRAME / AUDIO_RATE

        def missing(at: float, until: float) -> int:
            return max(0, math.ceil((until - at - 0.0001) / step - 0.5))

        begin = segment.start if segment.number else 0.0
        if following:
            end = following.start
        else:
            time, samples, _ = segment.video[-1]
            end = (time + segment.shift + sum(_signed(length) for length, _, _ in samples)) / VIDEO_SCALE
        while self.sound and self.sound[0][0] < begin - step / 2:
            self.sound.popleft()
        at, frames = begin if self.sound_end is None else self.sound_end, []
        if self.sound and self.sound[0][0] < end - step / 2:
            first = self.sound[0][0]
            frames = [SILENCE] * missing(at, first)
            at = first - len(frames) * step
        while self.sound and (self.sound[0][0] < end - step / 2 or frames and not following):
            frames.append(self.sound.popleft()[1])
        frames += [SILENCE] * missing(at + len(frames) * step, end)
        self.sound_end = at + len(frames) * step
        return at, frames

    def finish(self) -> list[tuple[int, bytes]]:
        done = [self._close() for _ in range(len(self.open))]
        return done + [(k, EMPTY) for k in range(self.next, len(self.bounds))]
