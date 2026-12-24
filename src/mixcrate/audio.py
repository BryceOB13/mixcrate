"""ffmpeg / ffprobe wrappers."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .errors import AnalysisError, MissingDependency

SAMPLE_RATE = 22050


@dataclass(frozen=True)
class AudioInfo:
    ext: str
    codec: str
    bitrate: int  # kbps
    duration: float
    lossless: bool
    sample_rate: int = 44100

    @property
    def quality(self) -> str:
        return self.codec.upper() if self.lossless else f"{self.codec.upper()} {self.bitrate}"


def tool(name: str) -> str:
    if path := shutil.which(name):
        return path
    raise MissingDependency(f"{name} is not installed.",
                            "macOS: brew install ffmpeg | Debian/Ubuntu: apt install ffmpeg | Windows: winget install ffmpeg")


def _run(args: list[str], path: Path) -> subprocess.CompletedProcess:
    p = subprocess.run(args, capture_output=True)
    if p.returncode:
        tail = p.stderr.decode(errors="replace").strip().splitlines()[-1:] or ["unknown error"]
        raise AnalysisError(f"ffmpeg could not read {path.name}: {tail[0]}", "The file may be damaged or incomplete.")
    return p


def _arg(path: Path) -> str:
    return "file:" + str(path)


def probe(path: Path) -> AudioInfo:
    p = _run([tool("ffprobe"), "-v", "error", "-select_streams", "a:0", "-show_entries",
              "stream=codec_name,bit_rate,sample_rate:format=format_name,bit_rate,duration", "-of", "json", _arg(path)], path)
    d = json.loads(p.stdout)
    if not d.get("streams"):
        raise AnalysisError(f"{path.name} has no audio stream.")
    s, f = d["streams"][0], d["format"]
    raw = s["codec_name"]
    codec = "pcm" if raw.startswith("pcm") else raw
    fmt = f["format_name"]
    ext = ("wav" if "wav" in fmt else "aiff" if "aiff" in fmt else "m4a" if "mp4" in fmt
           else {"vorbis": "ogg"}.get(codec, codec))
    label = "wav" if ext == "wav" else "aiff" if ext == "aiff" else codec
    rate = s.get("bit_rate") or f.get("bit_rate") or 0
    return AudioInfo(ext, label, round(int(rate) / 1000), float(f.get("duration") or 0),
                     codec in {"flac", "alac", "pcm"}, int(s.get("sample_rate") or 44100))


def packet_hash(path: Path) -> str:
    """Hash encoded audio packets, so tag edits do not change identity."""
    p = _run([tool("ffmpeg"), "-v", "error", "-i", _arg(path), "-map", "0:a:0", "-c", "copy", "-f", "hash", "-hash",
              "sha256", "-"], path)
    return p.stdout.decode().strip().split("=")[-1]


def to_mp3(src: Path, dest: Path, bitrate: str = "320k") -> Path:
    _run([tool("ffmpeg"), "-v", "error", "-y", "-i", _arg(src), "-map", "0:a:0", "-c:a", "libmp3lame", "-b:a", bitrate,
          _arg(dest)], src)
    return dest


def to_jpeg(data: bytes) -> bytes | None:
    if data[:3] == b"\xff\xd8\xff":
        return data
    p = subprocess.run([tool("ffmpeg"), "-v", "error", "-i", "pipe:0", "-frames:v", "1", "-f", "mjpeg", "-q:v", "2",
                        "pipe:1"], input=data, capture_output=True)
    return p.stdout or None


def decode(path: Path) -> np.ndarray:
    p = _run([tool("ffmpeg"), "-v", "error", "-i", _arg(path), "-map", "0:a:0", "-ac", "1", "-ar", str(SAMPLE_RATE),
              "-f", "f32le", "-"], path)
    y = np.frombuffer(p.stdout, dtype="<f4")
    if len(y) < SAMPLE_RATE:
        raise AnalysisError(f"{path.name} is shorter than one second.")
    return y


def loudness(path: Path) -> tuple[float | None, float | None, float | None]:
    """(integrated LUFS, loudness range, true peak)"""
    p = _run([tool("ffmpeg"), "-hide_banner", "-nostats", "-i", _arg(path), "-map", "0:a:0", "-af",
              "ebur128=peak=true:framelog=quiet", "-f", "null", "-"], path)
    tail = p.stderr.decode(errors="replace").rsplit("Summary:", 1)[-1]

    def value(label: str) -> float | None:
        m = re.search(rf"\b{label}:\s+(-?[\d.]+)", tail)
        return float(m[1]) if m else None

    return value("I"), value("LRA"), value("Peak")
