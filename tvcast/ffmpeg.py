"""Запуск ffmpeg/ffprobe: поиск программ, проверка аппаратных кодировщиков."""
from __future__ import annotations

import functools
import os
import shutil
import subprocess
import sys
from pathlib import Path

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _find(name: str) -> str:
    exe = name + (".exe" if os.name == "nt" else "")
    roots = [Path(__file__).resolve().parent.parent]
    if getattr(sys, "frozen", False):
        roots = [Path(sys.executable).parent, Path(getattr(sys, "_MEIPASS", "."))]
    for root in roots:
        candidate = root / "ffmpeg" / exe
        if candidate.exists():
            return str(candidate)
    found = shutil.which(name)
    if not found:
        raise FileNotFoundError(f"Не найден {exe}. Он должен лежать в папке ffmpeg рядом с программой.")
    return found


@functools.cache
def ffmpeg() -> str:
    return _find("ffmpeg")


@functools.cache
def ffprobe() -> str:
    return _find("ffprobe")


_running: set[subprocess.Popen] = set()


def run(cmd: list[str], timeout: float | None = None) -> subprocess.CompletedProcess:
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=NO_WINDOW) as process:
        _running.add(process)
        try:
            out, err = process.communicate(timeout=timeout)
        except BaseException:
            process.kill()
            raise
        finally:
            _running.discard(process)
    return subprocess.CompletedProcess(cmd, process.returncode, out, err)


def stop_all() -> None:
    """Обрывает долгие вспомогательные задачи, чтобы программа закрывалась сразу."""
    for process in list(_running):
        process.kill()


def _works(args: list[str]) -> bool:
    try:
        return run([ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=25:d=0.4",
                    *args, "-f", "null", "-"], timeout=30).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


ENCODER_NAMES = {"h264_nvenc": "NVIDIA", "h264_amf": "AMD", "h264_qsv": "Intel", "libx264": "процессор"}


@functools.cache
def best_encoder() -> str:
    """Первый кодировщик, который реально работает на этом компьютере."""
    for name in ("h264_nvenc", "h264_amf", "h264_qsv"):
        if _works(["-pix_fmt", "yuv420p" if name != "h264_qsv" else "nv12", "-c:v", name]):
            return name
    return "libx264"


@functools.cache
def has_libplacebo() -> bool:
    return _works(["-vf", "libplacebo=w=640:h=360:format=yuv420p"])
