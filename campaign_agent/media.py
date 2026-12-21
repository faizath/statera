"""Multimodal asset loader (Pillow images/crops + PyAV video keyframes) with sha256 manifest caching."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import av
from PIL import Image, ImageDraw

from .config import CODE_ROOT
from .dossier import AdRecord
from .schemas import CreativeManifest


MEDIA_PROMPT_VERSION = "v1"


class MediaDecodeError(RuntimeError):
    """Raised loudly whenever a referenced image or video asset cannot be decoded."""


@dataclass
class EncodedMediaFrame:
    label: str
    timestamp_sec: float | None
    base64_jpeg: str
    width: int
    height: int


@dataclass
class PreparedMediaBundle:
    ad_id: str
    media_type: str  # text_only | image | carousel | video
    asset_count: int
    duration_sec: float | None
    content_hash: str
    frames: list[EncodedMediaFrame]


def _encode_pil_jpeg(img: Image.Image, max_side_px: int = 1024, stamp_text: str | None = None) -> tuple[str, int, int]:
    rgb = img.convert("RGB")
    if max(rgb.size) > max_side_px:
        rgb.thumbnail((max_side_px, max_side_px), Image.Resampling.LANCZOS)
    if stamp_text:
        draw = ImageDraw.Draw(rgb)
        # Subtle high-contrast timestamp tag in top-left corner for video frame alignment
        pad = 4
        box_w = max(72, len(stamp_text) * 7 + pad * 2)
        draw.rectangle([(0, 0), (box_w, 20)], fill=(0, 0, 0))
        draw.text((pad, 4), stamp_text, fill=(255, 255, 255))
    buf = io.BytesIO()
    rgb.save(buf, format="JPEG", quality=88)
    raw = buf.getvalue()
    if not raw:
        raise MediaDecodeError("JPEG encoding returned empty bytes")
    return base64.b64encode(raw).decode("ascii"), rgb.width, rgb.height


def _format_mmss(sec: float) -> str:
    total = max(0.0, sec)
    mins = int(total // 60)
    rem = total - mins * 60
    if abs(rem - round(rem)) < 0.05:
        return f"{mins:02d}:{int(round(rem)):02d}"
    return f"{mins:02d}:{rem:04.1f}"


def compute_files_sha256(paths: list[Path], extra_salt: str = "") -> str:
    h = hashlib.sha256()
    h.update(MEDIA_PROMPT_VERSION.encode("utf-8"))
    h.update(b"|")
    h.update(extra_salt.encode("utf-8"))
    for p in paths:
        if not p.is_file():
            raise MediaDecodeError(f"Referenced media file does not exist: {p}")
        h.update(b"|")
        h.update(p.name.encode("utf-8"))
        h.update(p.read_bytes())
    return h.hexdigest()


def extract_video_keyframes(
    video_path: Path,
    segment_windows_ms: list[tuple[int, int]] | None = None,
    time_window_ms: tuple[int, int] | None = None,
    frames_per_segment: int = 2,
    overview_frames: int = 4,
    max_side_px: int = 1024,
) -> tuple[float, list[EncodedMediaFrame]]:
    """Decode an .mp4 via PyAV (bundled FFmpeg) and sample crisp timestamp-labeled keyframes."""
    if not video_path.is_file():
        raise MediaDecodeError(f"Video file missing: {video_path}")

    try:
        container = av.open(str(video_path))
    except Exception as exc:
        raise MediaDecodeError(f"PyAV failed to open video {video_path}: {exc}") from exc

    try:
        if not container.streams.video:
            raise MediaDecodeError(f"Video file has no video stream: {video_path}")
        stream = container.streams.video[0]
        time_base = float(stream.time_base) if stream.time_base else (1.0 / 30.0)
        if stream.duration is not None:
            duration_sec = float(stream.duration * stream.time_base)
        elif container.duration is not None:
            duration_sec = float(container.duration) / 1_000_000.0
        else:
            duration_sec = 0.0

        # Build target timestamps (in seconds from 00:00 of the linked original video)
        targets: list[float] = []
        if time_window_ms is not None:
            s_sec = max(0.0, time_window_ms[0] / 1000.0)
            e_sec = min(duration_sec if duration_sec > 0 else (time_window_ms[1] / 1000.0), time_window_ms[1] / 1000.0)
            span = max(0.0, e_sec - s_sec)
            n = max(3, frames_per_segment + 1)
            for i in range(n):
                frac = i / max(1, n - 1)
                targets.append(round(s_sec + frac * span, 2))
        else:
            if segment_windows_ms:
                for sm, em in segment_windows_ms:
                    s_sec = sm / 1000.0
                    e_sec = em / 1000.0
                    if frames_per_segment <= 1:
                        targets.append(round((s_sec + e_sec) / 2.0, 2))
                    else:
                        targets.append(round(s_sec + 0.2 * (e_sec - s_sec), 2))
                        targets.append(round(s_sec + 0.8 * (e_sec - s_sec), 2))
            if duration_sec > 0:
                for i in range(max(2, overview_frames)):
                    frac = i / max(1, overview_frames - 1)
                    t = min(max(0.0, duration_sec - 0.15), frac * duration_sec)
                    targets.append(round(t, 2))
            elif not targets:
                targets = [0.0, 1.0, 3.0]

        # Deduplicate targets within 0.45s and cap at 6 frames for crisp, fast VLM inspection
        targets = sorted(set(targets))
        deduped: list[float] = []
        for t in targets:
            if not deduped or (t - deduped[-1]) >= 0.45:
                deduped.append(t)
        if len(deduped) > 6:
            step = (len(deduped) - 1) / 5.0
            deduped = [deduped[int(round(i * step))] for i in range(6)]

        # Decode once sequentially (fast on these <2MB ad clips) and pick nearest frame per target
        best_frames: dict[int, tuple[float, float, Image.Image]] = {}
        last_ts = 0.0
        for frame in container.decode(video=0):
            ts = float(frame.pts * time_base) if frame.pts is not None else last_ts
            last_ts = ts
            for idx, tgt in enumerate(deduped):
                diff = abs(ts - tgt)
                prev = best_frames.get(idx)
                if prev is None or diff < prev[0]:
                    best_frames[idx] = (diff, ts, frame.to_image())

        if duration_sec <= 0 and last_ts > 0:
            duration_sec = last_ts

        if not best_frames:
            raise MediaDecodeError(f"Decoded zero video frames from {video_path}")

        encoded: list[EncodedMediaFrame] = []
        for idx in sorted(best_frames.keys()):
            _, actual_ts, pil_img = best_frames[idx]
            stamp = _format_mmss(actual_ts)
            b64, w, h = _encode_pil_jpeg(pil_img, max_side_px=max_side_px, stamp_text=stamp)
            encoded.append(
                EncodedMediaFrame(
                    label=f"video_frame@{stamp}",
                    timestamp_sec=round(actual_ts, 2),
                    base64_jpeg=b64,
                    width=w,
                    height=h,
                )
            )
        return round(duration_sec, 2), encoded
    finally:
        container.close()


def prepare_media_bundle(
    dataset_dir: Path,
    ad: AdRecord,
    crop_top_pct: float | None = None,
    time_window_ms: tuple[int, int] | None = None,
    segment_windows_ms: list[tuple[int, int]] | None = None,
    frames_per_segment: int = 2,
    overview_frames: int = 4,
    max_side_px: int = 1024,
) -> PreparedMediaBundle:
    """Load local image(s), cropped image, or video keyframes for an AdRecord; fail loudly on errors."""
    if not ad.media_paths:
        salt = f"text_only|{ad.ad_id}|{ad.ad_copy}|{ad.cta}"
        h = hashlib.sha256(salt.encode("utf-8")).hexdigest()
        return PreparedMediaBundle(
            ad_id=ad.ad_id,
            media_type="text_only",
            asset_count=0,
            duration_sec=None,
            content_hash=h,
            frames=[],
        )

    abs_paths = [dataset_dir / p for p in ad.media_paths]
    exts = {p.suffix.lower() for p in abs_paths}
    salt = f"crop={crop_top_pct}|win={time_window_ms}|segs={segment_windows_ms}|fps={frames_per_segment}|ov={overview_frames}"
    content_hash = compute_files_sha256(abs_paths, extra_salt=salt)

    if len(abs_paths) == 1 and ".mp4" in exts:
        dur, frames = extract_video_keyframes(
            abs_paths[0],
            segment_windows_ms=segment_windows_ms,
            time_window_ms=time_window_ms,
            frames_per_segment=frames_per_segment,
            overview_frames=overview_frames,
            max_side_px=max_side_px,
        )
        return PreparedMediaBundle(
            ad_id=ad.ad_id,
            media_type="video",
            asset_count=1,
            duration_sec=dur,
            content_hash=content_hash,
            frames=frames,
        )

    # Single image or multi-image carousel
    frames_out: list[EncodedMediaFrame] = []
    for idx, img_path in enumerate(abs_paths, start=1):
        try:
            with Image.open(img_path) as raw_img:
                img = raw_img.convert("RGB")
                if crop_top_pct is not None:
                    if not (0.05 <= crop_top_pct <= 1.0):
                        raise MediaDecodeError(f"Invalid crop_top_pct={crop_top_pct} for {ad.ad_id}")
                    crop_h = max(1, int(round(img.height * crop_top_pct)))
                    img = img.crop((0, 0, img.width, crop_h))
                b64, w, h = _encode_pil_jpeg(img, max_side_px=max_side_px)
                lbl = f"slide_{idx}/{len(abs_paths)}" if len(abs_paths) > 1 else "image"
                if crop_top_pct is not None:
                    lbl += f"_top_{int(round(crop_top_pct * 100))}pct"
                frames_out.append(
                    EncodedMediaFrame(label=lbl, timestamp_sec=None, base64_jpeg=b64, width=w, height=h)
                )
        except MediaDecodeError:
            raise
        except Exception as exc:
            raise MediaDecodeError(f"Pillow failed to decode image {img_path}: {exc}") from exc

    media_type = "carousel" if len(abs_paths) > 1 else "image"
    return PreparedMediaBundle(
        ad_id=ad.ad_id,
        media_type=media_type,
        asset_count=len(abs_paths),
        duration_sec=None,
        content_hash=content_hash,
        frames=frames_out,
    )


class MediaManifestCache:
    """Thread-safe sha256 JSON disk cache for VLM CreativeManifest extractions."""

    def __init__(self, cache_path: Path | None = None) -> None:
        self.cache_path = cache_path or (CODE_ROOT / ".cache" / "media_manifests.json")
        self._lock = threading.Lock()
        self._data: dict[str, dict[str, Any]] = {}
        if self.cache_path.is_file():
            try:
                self._data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            except Exception:
                self._data = {}

    def get(self, key: str) -> CreativeManifest | None:
        with self._lock:
            raw = self._data.get(key)
        if raw is None:
            return None
        return CreativeManifest.model_validate(raw)

    def put(self, key: str, manifest: CreativeManifest) -> None:
        with self._lock:
            self._data[key] = manifest.model_dump(mode="json")
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.cache_path)
