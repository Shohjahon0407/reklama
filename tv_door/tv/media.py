"""ffmpeg / ffprobe wrappers."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import numpy as np

# chromaprint (ffmpeg muxer defaults): 11025 Hz, frame 4096, hop 4096/3 -> one uint32 per ~0.1238 s.
CHROMA_ITEM_SEC = 4096 / 3 / 11025


class MediaError(RuntimeError):
    pass


def require_ffmpeg() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if not shutil.which(tool):
            raise MediaError(f"{tool} not found on PATH")


def run(args: list[str], timeout: float, check: bool = True) -> subprocess.CompletedProcess:
    try:
        p = subprocess.run(args, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise MediaError(f"{args[0]} timed out after {timeout:.0f}s") from e
    if check and p.returncode != 0:
        tail = p.stderr.decode("utf-8", "replace").strip().splitlines()[-3:]
        raise MediaError(f"{args[0]} exit {p.returncode}: {' | '.join(tail)}")
    return p


def probe(path: Path, timeout: float = 60) -> dict:
    p = run(["ffprobe", "-v", "error", "-show_entries",
             "format=duration,size:stream=codec_type,width,height", "-of", "json", str(path)], timeout)
    data = json.loads(p.stdout or b"{}")
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    fmt = data.get("format") or {}
    return {"duration": float(fmt.get("duration") or 0), "size": int(fmt.get("size") or 0),
            "width": video.get("width"), "height": video.get("height"),
            "has_video": bool(video), "has_audio": any(s.get("codec_type") == "audio" for s in streams)}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def chromaprint(path: Path, timeout: float = 600) -> np.ndarray:
    """Raw chromaprint of the first audio stream as uint32 (one value per CHROMA_ITEM_SEC)."""
    p = run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-map", "0:a:0", "-ac", "1",
             "-f", "chromaprint", "-fp_format", "raw", "-"], timeout)
    return np.frombuffer(p.stdout, dtype="<u4").copy()


def extract_clip(src: Path, dst: Path, start: float, end: float, height: int, crf: int, audio_kbps: int,
                 timeout: float = 300) -> None:
    """Re-encoded low-res clip [start, end) seconds of src (input seek; accurate because it re-encodes)."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{max(0.0, start):.3f}", "-i", str(src),
         "-t", f"{max(0.1, end - start):.3f}", "-map", "0:v:0?", "-map", "0:a:0?",
         "-vf", f"scale=-2:{height}", "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
         "-c:a", "aac", "-b:a", f"{audio_kbps}k", "-movflags", "+faststart", "-f", "mp4", str(tmp)], timeout)
    tmp.replace(dst)


def extract_frame(src: Path, dst: Path, at: float, height: int, timeout: float = 60) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{max(0.0, at):.3f}", "-i", str(src),
         "-frames:v", "1", "-vf", f"scale=-2:{height}", "-q:v", "4", str(dst)], timeout)
