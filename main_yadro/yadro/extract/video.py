"""Video -> speech transcript (STT) + text and description of a few key frames, cached by file hash."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image

from yadro.config import Settings
from yadro.extract.cache import ExtractionCache
from yadro.llm.base import ContentBlockedError, ImagePart, InvalidOutputError, OutputTruncatedError, RequestRejectedError
from yadro.llm.gateway import LLMGateway
from yadro.prompts import prompt
from yadro.schemas import FramesOut
from yadro.stt.base import STTError

log = logging.getLogger(__name__)
TRANSCRIPT_VERSION = "stt-v1"  # transcripts are reused whichever provider made them


class FFmpegError(Exception):
    pass


@dataclass
class Probe:
    duration: float | None
    has_audio: bool
    has_video: bool


@dataclass
class FrameText:
    index: int
    time_sec: float | None
    text: str
    visual_description: str | None
    extraction_id: int | None


@dataclass
class VideoText:
    sha256: str
    frames: list[FrameText] = field(default_factory=list)
    transcript: str | None = None
    transcript_language: str | None = None
    transcript_extraction_id: int | None = None
    stt_status: str = "skipped"  # ok, cached, skipped:no_provider, skipped:no_audio, error
    frames_status: str = "skipped"  # ok, cached, error, skipped:no_video
    cost_usd: float = 0.0
    errors: list[str] = field(default_factory=list)
    models: dict = field(default_factory=dict)


async def _run(args: list[str], timeout: float) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(*args, stdin=asyncio.subprocess.DEVNULL,
                                                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise FFmpegError(f"{args[0]} timed out after {timeout}s") from None
    return proc.returncode, out.decode(errors="replace"), err.decode(errors="replace")


async def probe(path: Path, timeout: float) -> Probe:
    code, out, err = await _run(["ffprobe", "-v", "error", "-show_entries", "format=duration:stream=codec_type",
                                 "-of", "json", str(path)], timeout)
    if code != 0:
        raise FFmpegError(f"ffprobe failed: {err.strip()[:300]}")
    data = json.loads(out or "{}")
    kinds = {s.get("codec_type") for s in data.get("streams", [])}
    dur = data.get("format", {}).get("duration")
    return Probe(float(dur) if dur not in (None, "N/A") else None, "audio" in kinds, "video" in kinds)


async def extract_audio(path: Path, out: Path, timeout: float) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    code, _, err = await _run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", str(path), "-vn", "-ac", "1",
                               "-ar", "16000", "-b:a", "48k", str(out)], timeout)
    if code != 0 or not out.exists():
        raise FFmpegError(f"audio extraction failed: {err.strip()[:300]}")


async def scene_times(path: Path, threshold: float, timeout: float) -> list[float]:
    # showinfo prints frame times at loglevel info; at "error" it prints nothing.
    code, _, err = await _run(["ffmpeg", "-nostdin", "-v", "info", "-i", str(path), "-vf",
                               f"scale=320:-2,select='gt(scene,{threshold})',showinfo", "-an", "-f", "null", "-"],
                              timeout)
    if code != 0:
        return []
    return [float(m) for m in re.findall(r"pts_time:([0-9.]+)", err)]


def choose_times(duration: float | None, scenes: list[float], max_frames: int, min_gap: float) -> list[float]:
    if not duration or duration <= 0:
        return [0.0]
    base = [duration * 0.05, duration * 0.5, duration * 0.95]
    chosen: list[float] = []
    for t in base + scenes:
        t = min(max(t, 0.0), max(duration - 0.1, 0.0))
        if all(abs(t - c) >= min_gap for c in chosen):
            chosen.append(t)
        if len(chosen) >= max_frames:
            break
    return sorted(chosen)


async def grab_frame(path: Path, t: float, out: Path, max_px: int, timeout: float) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    vf = f"scale='min({max_px},iw)':'min({max_px},ih)':force_original_aspect_ratio=decrease"
    code, _, err = await _run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-ss", f"{t:.3f}", "-i", str(path),
                               "-frames:v", "1", "-vf", vf, "-q:v", "3", str(out)], timeout)
    if code != 0 or not out.exists():
        raise FFmpegError(f"frame grab at {t:.2f}s failed: {err.strip()[:300]}")


def average_hash(path: Path) -> int:
    with Image.open(path) as im:
        small = im.convert("L").resize((8, 8))
        px = list(small.tobytes())
    avg = sum(px) / len(px)
    return sum(1 << i for i, p in enumerate(px) if p > avg)


def frames_version(settings: Settings) -> str:
    v = settings.video
    payload = {"prompt": prompt("frames"), "schema": FramesOut.model_json_schema(), "max": v.max_frames,
               "scene": v.scene_threshold, "gap": v.min_gap_sec, "px": v.frame_max_px,
               "model": settings.llm.stage("vision").model}
    return "frm-" + hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:10]


class VideoExtractor:
    def __init__(self, settings: Settings, gateway: LLMGateway, cache: ExtractionCache, stt_chain: list):
        self.settings = settings
        self.gateway = gateway
        self.cache = cache
        self.stt_chain = stt_chain
        self.version = frames_version(settings)

    async def extract(self, sha256: str, path: Path, analysis_id: int | None, language: str | None) -> VideoText:
        vt = VideoText(sha256)
        timeout = self.settings.video.ffmpeg_timeout_sec
        try:
            info = await probe(path, timeout)
        except (FFmpegError, ValueError) as e:
            vt.errors.append(str(e))
            vt.frames_status = vt.stt_status = "error"
            return vt
        await asyncio.gather(self._frames(vt, path, info, analysis_id),
                             self._transcript(vt, path, info, language))
        return vt

    async def _frames(self, vt: VideoText, path: Path, info: Probe, analysis_id: int | None) -> None:
        if not info.has_video:
            vt.frames_status = "skipped:no_video"
            return
        cached = self.cache.frames(vt.sha256, self.version)
        if cached:
            vt.frames = [FrameText(r.frame_index, (r.meta or {}).get("time_sec"), r.text, r.visual_description, r.id)
                         for r in cached]
            vt.frames_status = "cached"
            return
        v = self.settings.video
        try:
            scenes = await scene_times(path, v.scene_threshold, v.ffmpeg_timeout_sec)
            times = choose_times(info.duration, scenes, v.max_frames, v.min_gap_sec)
            out_dir = self.settings.frames_dir / vt.sha256
            files: list[tuple[float, Path]] = []
            hashes: list[int] = []
            for n, t in enumerate(times):
                out = out_dir / f"{n}.jpg"
                await grab_frame(path, t, out, v.frame_max_px, v.ffmpeg_timeout_sec)
                h = average_hash(out)
                if any(bin(h ^ other).count("1") <= 5 for other in hashes):
                    out.unlink(missing_ok=True)  # nearly the same picture as a frame already kept
                    continue
                hashes.append(h)
                files.append((t, out))
        except FFmpegError as e:
            vt.errors.append(str(e))
            vt.frames_status = "error"
            return
        if not files:
            vt.frames_status = "error"
            vt.errors.append("no frames extracted")
            return
        images, labels = [], []
        for n, (t, f) in enumerate(files):
            data = f.read_bytes()
            images.append(ImagePart(data, "image/jpeg", hashlib.sha256(data).hexdigest()))
            labels.append(f"Frame {n} (t={t:.1f}s):")
        try:
            res = await self.gateway.vision("vision", prompt("frames"), f"{len(images)} frames follow.", images,
                                            FramesOut, analysis_id=analysis_id, labels=labels)
        except (ContentBlockedError, InvalidOutputError, OutputTruncatedError, RequestRejectedError) as e:
            vt.errors.append(f"frames: {type(e).__name__}: {e}")
            vt.frames_status = "error"
            return
        vt.cost_usd += res.cost_usd
        vt.models["frames"] = res.model
        by_n = {fr.frame: fr for fr in res.data.frames}
        for n, (t, f) in enumerate(files):
            fr = by_n.get(n)
            text = fr.text if fr else ""
            desc = fr.visual_description if fr else None
            ext_id = self.cache.save(vt.sha256, "video_frame", self.version, frame_index=n, status="ok", text=text,
                                     visual_description=desc, provider=self.gateway.provider.name, model=res.model,
                                     meta={"time_sec": round(t, 3),
                                           "file": f.relative_to(self.settings.core_data_dir).as_posix()},
                                     cost_usd=res.cost_usd if n == 0 else 0.0, duration_ms=res.duration_ms)
            vt.frames.append(FrameText(n, round(t, 3), text, desc, ext_id))
        vt.frames_status = "ok"

    async def _transcript(self, vt: VideoText, path: Path, info: Probe, language: str | None) -> None:
        if not info.has_audio:
            vt.stt_status = "skipped:no_audio"
            return
        cached = self.cache.get(vt.sha256, "video_transcript", TRANSCRIPT_VERSION)
        if cached is not None:
            vt.transcript, vt.transcript_language = cached.text, cached.language
            vt.transcript_extraction_id = cached.id
            vt.stt_status = "cached"
            return
        if not self.stt_chain:
            vt.stt_status = "skipped:no_provider"
            return
        audio = self.settings.core_data_dir / "audio" / f"{vt.sha256}.mp3"
        try:
            await extract_audio(path, audio, self.settings.video.ffmpeg_timeout_sec)
        except FFmpegError as e:
            vt.errors.append(str(e))
            vt.stt_status = "error"
            return
        try:
            last_error = None
            for provider in self.stt_chain:
                try:
                    tr = await provider.transcribe(audio, language, info.duration)
                except STTError as e:
                    last_error = f"{provider.name}: {e}"
                    log.warning("STT %s failed for %s: %s", provider.name, vt.sha256[:12], e)
                    continue
                vt.transcript, vt.transcript_language = tr.text, tr.language
                vt.cost_usd += tr.cost_usd
                vt.models["stt"] = f"{tr.provider}:{tr.model or '-'}"
                vt.transcript_extraction_id = self.cache.save(
                    vt.sha256, "video_transcript", TRANSCRIPT_VERSION, status="ok", text=tr.text,
                    language=tr.language, provider=tr.provider, model=tr.model, cost_usd=tr.cost_usd,
                    meta={"duration_sec": info.duration})
                vt.stt_status = "ok"
                return
            vt.errors.append(last_error or "all STT providers failed")
            vt.stt_status = "error"
        finally:
            audio.unlink(missing_ok=True)
