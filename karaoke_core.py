"""
Shared logic for Karaoke Studio.

This module must NOT import streamlit: it is used both by the Streamlit UI
(app.py) and by the stand-alone render process (render_worker.py).

Disk layout
-----------
karaoke_work/
    song_*.mp3 / background_*.jpg   uploaded media (written by app.py)
    jobs/<job_id>/job.json          status, progress, parameters of one render
    jobs/<job_id>/ffmpeg.log        encoder output (for debugging failures)
    jobs/<job_id>/worker.log        worker stdout/stderr
    jobs/render.lock                only one render runs at a time
    outputs/<name>_<job_id>.mp4     finished videos (permanent)
    outputs/<name>_<job_id>.mp4.part   in-progress file, renamed on success
"""
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageOps

# -----------------------------------------------------------------------------
# Paths
# -----------------------------------------------------------------------------
WORK_DIR = Path(os.environ.get("KARAOKE_WORK_DIR") or "karaoke_work").resolve()
JOBS_DIR = WORK_DIR / "jobs"
OUTPUTS_DIR = WORK_DIR / "outputs"
LOCK_PATH = JOBS_DIR / "render.lock"
for _d in (WORK_DIR, JOBS_DIR, OUTPUTS_DIR):
    _d.mkdir(parents=True, exist_ok=True)

def ensure_ffmpeg_on_path():
    """
    Whisper and audio-separator call a program literally named "ffmpeg". If the computer has none,
    make one available from the copy bundled with imageio-ffmpeg (copied once into karaoke_work/bin).
    """
    if shutil.which("ffmpeg"):
        return
    try:
        import imageio_ffmpeg
        source = Path(imageio_ffmpeg.get_ffmpeg_exe())
        bindir = WORK_DIR / "bin"
        bindir.mkdir(parents=True, exist_ok=True)
        target = bindir / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
        if not target.exists():
            tmp = target.with_name(target.name + ".tmp")
            shutil.copy2(source, tmp)
            if os.name != "nt":
                tmp.chmod(0o755)
            os.replace(tmp, target)
        os.environ["PATH"] = str(bindir) + os.pathsep + os.environ.get("PATH", "")
    except Exception:
        pass  # rendering still works through get_ffmpeg(); only AI transcription would be affected



ensure_ffmpeg_on_path()

ACTIVE = ("queued", "running")
NO_WINDOW = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}

FONT_CANDIDATES = [
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\meiryo.ttc",
    r"C:\Windows\Fonts\YuGothM.ttc",
    r"C:\Windows\Fonts\malgun.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]


# =============================================================================
# FFMPEG HELPERS
# =============================================================================
@lru_cache(maxsize=1)
def get_ffmpeg():
    found = shutil.which("ffmpeg")
    if found:
        return found
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def probe_duration(path):
    """Audio/video duration in seconds, read from ffmpeg's header output."""
    proc = subprocess.run(
        [get_ffmpeg(), "-hide_banner", "-i", str(path)],
        capture_output=True, text=True, errors="replace", **NO_WINDOW,
    )
    match = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", proc.stderr)
    if not match:
        raise RuntimeError(f"Could not read the duration of {Path(path).name}")
    h, m, s = match.groups()
    return int(h) * 3600 + int(m) * 60 + float(s)


def _tail(path, chars=2500):
    try:
        data = Path(path).read_bytes()[-chars:]
        return data.decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


# =============================================================================
# LYRIC / TEXT HELPERS
# =============================================================================
@lru_cache(maxsize=64)
def load_font(size, custom_path=""):
    candidates = ([custom_path] if custom_path else []) + FONT_CANDIDATES
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            try:
                return ImageFont.truetype(candidate, size=size)
            except Exception:
                pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def normalize_word_timings(segment):
    result = []
    for word in (segment.get("words") or []):
        text = str(word.get("text", "")).strip()
        if not text:
            continue
        try:
            start = float(word.get("start", segment.get("start", 0)))
            end = float(word.get("end", start))
        except (TypeError, ValueError):
            continue
        result.append({"text": text, "start": start, "end": max(start, end)})
    return result


def tokenize_lyrics(text, language="en"):
    text = str(text).strip()
    if language in ("ja", "zh", "th"):
        return [ch for ch in text if not ch.isspace()]
    return re.findall(r"\S+", text)


def distribute_word_timings(text, start, end, language="en"):
    tokens = tokenize_lyrics(text, language)
    if not tokens:
        return []
    weights = [max(1, len(token)) for token in tokens]
    total = sum(weights)
    cursor = float(start)
    duration = max(0.05, float(end) - float(start))
    words = []
    for token, weight in zip(tokens, weights):
        part = duration * weight / total
        words.append({"text": token, "start": cursor, "end": cursor + part})
        cursor += part
    return words


def normalize_segments(segments, language):
    cleaned = []
    for item in segments:
        text = str(item.get("text", "")).strip()
        if not text:
            continue
        try:
            start = max(0.0, float(item.get("start", 0)))
            end = max(start + 0.05, float(item.get("end", start + 1)))
        except (TypeError, ValueError):
            continue
        words = normalize_word_timings(item)
        if not words:
            words = distribute_word_timings(text, start, end, language)
        cleaned.append({"text": text, "start": start, "end": end, "words": words})
    cleaned.sort(key=lambda x: x["start"])
    return cleaned


def make_equal_timed_lines(raw_text, duration, language):
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if not lines:
        return []
    slot = max(0.5, duration / len(lines)) if duration > 0 else 4.0
    segments = []
    for index, line in enumerate(lines):
        start = index * slot
        end = min(duration, (index + 1) * slot) if duration > 0 else start + slot
        if end <= start:
            end = start + 0.5
        segments.append({
            "text": line, "start": start, "end": end,
            "words": distribute_word_timings(line, start, end, language),
        })
    return segments


def fit_background_image(path, width, height):
    if path and Path(path).exists():
        with Image.open(path) as image:
            return ImageOps.fit(
                image.convert("RGB"), (width, height),
                method=Image.Resampling.LANCZOS,
            )
    return Image.new("RGB", (width, height), (13, 15, 28))


def wrap_text(draw, text, font, max_width, language):
    tokens = tokenize_lyrics(text, language)
    if not tokens:
        return []
    separator = "" if language in ("ja", "zh", "th") else " "
    rows, current = [], []
    for token in tokens:
        candidate = separator.join(current + [token])
        box = draw.textbbox((0, 0), candidate, font=font, stroke_width=0)
        if current and (box[2] - box[0]) > max_width:
            rows.append(current)
            current = [token]
        else:
            current.append(token)
    if current:
        rows.append(current)
    return rows


def draw_lyrics(
    layer, segment, sung_count, language, font_size, highlight_color,
    text_color, outline_color, outline_width, shadow, vertical_position,
    max_width, custom_font_path="",
):
    """Draw one lyric line (centered) onto a transparent RGBA layer."""
    draw = ImageDraw.Draw(layer)
    font = load_font(font_size, custom_font_path)
    stroke = max(0, int(outline_width))
    rows = wrap_text(draw, segment["text"], font, max_width, language)
    if not rows:
        return

    no_space = language in ("ja", "zh", "th")
    space_width = draw.textlength("" if no_space else " ", font=font)
    line_gap = int(font_size * 1.35)
    total_height = line_gap * len(rows)
    first_y = int(layer.height * vertical_position) - total_height // 2

    word_index = 0
    for row_index, row in enumerate(rows):
        boxes, row_width = [], 0
        for token in row:
            bbox = draw.textbbox((0, 0), token, font=font, stroke_width=stroke)
            width = bbox[2] - bbox[0]
            boxes.append((token, width))
            row_width += width
        if len(row) > 1:
            row_width += space_width * (len(row) - 1)

        x = (layer.width - row_width) / 2
        y = first_y + row_index * line_gap
        for token, token_width in boxes:
            color = highlight_color if word_index < sung_count else text_color
            if shadow:
                draw.text((x + 3, y + 4), token, font=font, fill=(0, 0, 0, 255),
                          stroke_width=stroke + 2, stroke_fill=(0, 0, 0, 255))
            draw.text((x, y), token, font=font, fill=color,
                      stroke_width=stroke, stroke_fill=outline_color)
            x += token_width + space_width
            word_index += 1


def title_plan(first_lyric_start, enabled, mode, seconds):
    """
    Returns (intro_seconds, title_visible_until) in video time.
    mode "intro":   the video is extended by `seconds` and the title fills that intro.
    mode "overlay": the title appears over the start of the song, but never overlaps the first lyric.
    """
    if not enabled:
        return 0.0, 0.0
    if mode == "intro":
        return float(seconds), float(seconds)
    return 0.0, max(0.0, min(float(seconds), float(first_lyric_start) - 0.4))


def draw_title(layer, text, subtitle, language, size, color, outline_color,
               outline_width, shadow, custom_font_path=""):
    """Centered title (and optional smaller subtitle) on a transparent RGBA layer."""
    draw = ImageDraw.Draw(layer)
    sep = "" if language in ("ja", "zh", "th") else " "
    max_width = int(layer.width * 0.86)
    stroke = max(0, int(outline_width))

    def rows_for(txt, font):
        out = []
        for part in str(txt).splitlines():
            out += [sep.join(r) for r in wrap_text(draw, part, font, max_width, language)]
        return out

    t_font = load_font(int(size), custom_font_path)
    s_size = max(20, int(size * 0.45))
    s_font = load_font(s_size, custom_font_path)
    t_rows = rows_for(text, t_font)
    s_rows = rows_for(subtitle, s_font) if str(subtitle or "").strip() else []
    t_gap, s_gap, between = int(size * 1.25), int(s_size * 1.35), int(size * 0.3) if s_rows else 0
    total = len(t_rows) * t_gap + between + len(s_rows) * s_gap
    y = int(layer.height * 0.42 - total / 2)

    def put(row, font, yy, fill):
        box = draw.textbbox((0, 0), row, font=font, stroke_width=stroke)
        x = (layer.width - (box[2] - box[0])) / 2
        if shadow:
            draw.text((x + 3, yy + 4), row, font=font, fill=(0, 0, 0, 255),
                      stroke_width=stroke + 2, stroke_fill=(0, 0, 0, 255))
        draw.text((x, yy), row, font=font, fill=fill, stroke_width=stroke, stroke_fill=outline_color)

    for row in t_rows:
        put(row, t_font, y, color); y += t_gap
    y += between
    for row in s_rows:
        put(row, s_font, y, "#E5E7EB"); y += s_gap


# =============================================================================
# FRAME RENDERER  (one frame at a time, constant memory)
# =============================================================================
class FrameRenderer:
    """
    Produces raw RGB bytes for a single timestamp.

    * Static backgrounds are resized/darkened once and frames are cached until
      the lyric state (active line + highlighted word count) changes.
    * Video backgrounds arrive as raw frames from an ffmpeg decoder pipe.
    * The lyric layer is only redrawn when the lyric state changes.
    """

    def __init__(self, segments, settings, background_path, background_is_video):
        self.w, self.h = settings["width"], settings["height"]
        self.s = settings
        self.segments = normalize_segments(segments, settings["language"])
        if not self.segments:
            raise ValueError("There are no valid lyric lines to render.")
        self.dim = max(0, min(255, int(settings["dim_overlay"]))) / 255
        self.black = Image.new("RGB", (self.w, self.h), (0, 0, 0))
        self.static = None
        if not background_is_video:
            base = fit_background_image(background_path, self.w, self.h)
            if self.dim > 0:
                base = Image.blend(base, self.black, self.dim)
            self.static = base
        self._last_key = self._last_bytes = None
        self._layer_key = self._layer = None
        self.intro = float(settings.get("title_intro", 0) or 0)
        self.title_until = float(settings.get("title_until", 0) or 0)
        self.title_text = str(settings.get("title_text", "") or "").strip()
        self._title_layer = None

    def _state(self, t):
        for idx in range(len(self.segments) - 1, -1, -1):
            seg = self.segments[idx]
            if seg["start"] <= t <= seg["end"]:
                return idx, sum(1 for w in seg["words"] if w["start"] <= t)
        return None, 0

    def _build_layer(self, idx, sung):
        s = self.s
        layer = Image.new("RGBA", (self.w, self.h), (0, 0, 0, 0))
        max_width = int(self.w * 0.88)
        draw_lyrics(
            layer, self.segments[idx], sung, s["language"], s["font_size"],
            s["highlight_color"], s["text_color"], s["outline_color"],
            s["outline_width"], s["shadow"], s["vertical_position"],
            max_width, s["custom_font"],
        )
        if s["show_next_line"] and idx + 1 < len(self.segments):
            draw_lyrics(
                layer, self.segments[idx + 1], 0, s["language"],
                max(24, int(s["font_size"] * 0.55)), "#777777", "#9ca3af",
                s["outline_color"], max(1, s["outline_width"] // 2), False,
                0.83, max_width, s["custom_font"],
            )
        return layer

    def _title_alpha(self, t):
        if not self.title_text or self.title_until <= 0 or t < 0 or t >= self.title_until:
            return 0.0
        fade = min(0.6, self.title_until / 3)
        return max(0.0, min(1.0, t / fade, (self.title_until - t) / fade))

    def _get_title_layer(self):
        if self._title_layer is None:
            s = self.s
            layer = Image.new("RGBA", (self.w, self.h), (0, 0, 0, 0))
            draw_title(layer, self.title_text, s.get("title_subtitle", ""), s["language"],
                       s.get("title_size", 96), s.get("title_color", "#FFFFFF"),
                       s["outline_color"], max(2, s["outline_width"]), s["shadow"], s["custom_font"])
            self._title_layer = layer
        return self._title_layer

    def render(self, t, raw_background=None):
        ta = round(self._title_alpha(t), 2)
        state = self._state(t - self.intro)          # lyric time = video time minus the title intro
        key = state + (ta,)
        if self.static is not None and key == self._last_key and self._last_bytes:
            return self._last_bytes

        if self.static is not None:
            frame = self.static.copy()
        else:
            frame = Image.frombytes("RGB", (self.w, self.h), raw_background)
            if self.dim > 0:
                frame = Image.blend(frame, self.black, self.dim)

        if state[0] is not None:
            if state != self._layer_key:
                self._layer, self._layer_key = self._build_layer(*state), state
            frame.paste(self._layer, (0, 0), self._layer)

        if ta > 0:
            tl = self._get_title_layer()
            if ta < 1:
                alpha = tl.getchannel("A").point(lambda v, k=ta: int(v * k))
                tl = tl.copy()
                tl.putalpha(alpha)
            frame.paste(tl, (0, 0), tl)

        data = frame.tobytes()
        if self.static is not None:
            self._last_key, self._last_bytes = key, data
        return data


def render_to_file(
    segments, audio_path, background_path, background_is_video,
    settings, fps, part_path, log_path, progress_cb=None,
):
    """
    Stream frames straight into ffmpeg (stdin) and write to `part_path`.
    Nothing is accumulated in memory; no per-line clips are created.
    """
    duration = probe_duration(audio_path)
    intro = float(settings.get("title_intro", 0) or 0)   # extra seconds before the song
    total = max(1, math.ceil((duration + intro) * fps))
    w, h = settings["width"], settings["height"]
    frame_size = w * h * 3
    renderer = FrameRenderer(segments, settings, background_path, background_is_video)
    ffmpeg = get_ffmpeg()

    encode_cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{w}x{h}", "-r", str(fps),
        "-i", "pipe:0", "-i", str(audio_path),
        *(["-af", f"adelay={int(intro * 1000)}:all=1"] if intro > 0 else []),
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-preset", settings["preset"], "-crf", "20",
        "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
        "-shortest", "-movflags", "+faststart",
        "-f", "mp4", str(part_path),
    ]
    decode_cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error",
        "-stream_loop", "-1", "-i", str(background_path), "-an",
        "-vf", f"fps={fps},scale={w}:{h}:force_original_aspect_ratio=increase,crop={w}:{h}",
        "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
    ]

    decoder = encoder = None
    with open(log_path, "ab") as log:
        try:
            if background_is_video:
                decoder = subprocess.Popen(
                    decode_cmd, stdout=subprocess.PIPE, stderr=log,
                    stdin=subprocess.DEVNULL, **NO_WINDOW)
            encoder = subprocess.Popen(
                encode_cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=log, **NO_WINDOW)
            try:
                for n in range(total):
                    raw = None
                    if decoder is not None:
                        raw = decoder.stdout.read(frame_size)
                        if len(raw) < frame_size:
                            raise RuntimeError("The background video could not be decoded.")
                    encoder.stdin.write(renderer.render(n / fps, raw))
                    if progress_cb:
                        progress_cb(n + 1, total)
                encoder.stdin.close()
            except (BrokenPipeError, OSError) as exc:
                encoder.wait()
                raise RuntimeError(f"FFmpeg stopped unexpectedly ({exc}).\n{_tail(log_path)}")
            if encoder.wait() != 0:
                raise RuntimeError(f"FFmpeg encoding failed.\n{_tail(log_path)}")
        finally:
            for proc in (decoder, encoder):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait()


# =============================================================================
# EDITOR PREVIEW ASSETS  (small audio proxy + waveform peaks for the lyric editor)
# =============================================================================
PREVIEW_DIR = WORK_DIR / "previews"
PEAK_RATE = 100  # waveform values per second
_MIMES = {".mp3": "audio/mpeg", ".wav": "audio/wav", ".m4a": "audio/mp4",
          ".flac": "audio/flac", ".ogg": "audio/ogg"}


def build_preview_assets(audio_path):
    """
    Returns (preview_audio_path, mime, peaks). The preview is a small mono MP3
    (fast to load in the browser); peaks are 0-255 ints at PEAK_RATE per second.
    Both are cached on disk per song.
    """
    import numpy as np
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
    stem = Path(audio_path).stem
    mp3 = PREVIEW_DIR / f"{stem}.preview.mp3"
    pk = PREVIEW_DIR / f"{stem}.peaks.json"
    ff = get_ffmpeg()

    if not mp3.exists():
        tmp = PREVIEW_DIR / f"{stem}.tmp.mp3"
        proc = subprocess.run(
            [ff, "-y", "-hide_banner", "-loglevel", "error", "-i", str(audio_path), "-vn",
             "-ac", "1", "-ar", "22050", "-b:a", "64k", str(tmp)],
            capture_output=True, **NO_WINDOW)
        if proc.returncode == 0 and tmp.exists():
            os.replace(tmp, mp3)
    if mp3.exists():
        audio_file, mime = mp3, "audio/mpeg"
    else:  # fall back to the original file
        audio_file, mime = Path(audio_path), _MIMES.get(Path(audio_path).suffix.lower(), "audio/mpeg")

    if pk.exists():
        peaks = json.loads(pk.read_text())
    else:
        raw = subprocess.run(
            [ff, "-hide_banner", "-loglevel", "error", "-i", str(audio_path), "-vn",
             "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"],
            capture_output=True, **NO_WINDOW).stdout
        samples = np.abs(np.frombuffer(raw[: len(raw) // 2 * 2], dtype="<i2").astype("float32"))
        block = 8000 // PEAK_RATE
        n = len(samples) // block
        if n == 0:
            peaks = []
        else:
            vals = samples[: n * block].reshape(n, block).max(axis=1)
            top = float(np.percentile(vals, 99.5)) or 1.0
            peaks = (np.clip(vals / top, 0, 1) * 255).astype(int).tolist()
        pk.write_text(json.dumps(peaks))
    return str(audio_file), mime, peaks


SEPARATION_MODELS = {
    "UVR-MDX-NET-Inst_HQ_3.onnx": "Fast: good quality, recommended for CPU",
    "UVR_MDXNET_KARA_2.onnx": "Fast: karaoke style, keeps backing vocals",
    "model_bs_roformer_ep_317_sdr_12.9755.ckpt": "Best quality: VERY slow without a GPU (can take over an hour)",
}
DEFAULT_SEPARATION_MODEL = "UVR-MDX-NET-Inst_HQ_3.onnx"
STEMS_DIR = WORK_DIR / "stems"


def _find_instrumental(folder, audio_path):
    stem = Path(audio_path).stem
    hits = [p for p in Path(folder).glob("*")
            if p.is_file() and "instrumental" in p.name.lower() and p.name.startswith(stem)]
    return max(hits, key=lambda p: p.stat().st_mtime) if hits else None


def separate_vocals(audio_path, model=DEFAULT_SEPARATION_MODEL):
    """
    Return (audio_path_to_use, warning_or_None).

    Speed measures: a light MDX-Net model by default, only the instrumental
    stem is written, low overlap, and the result is cached per song + model so
    re-rendering the same song skips separation entirely.
    """
    cache_dir = STEMS_DIR / Path(model).stem
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = _find_instrumental(cache_dir, audio_path)
    if cached:
        return str(cached), None
    try:
        from audio_separator.separator import Separator
    except ImportError:
        return audio_path, ("audio-separator is not installed, so the original audio was used. "
                            "Install with: pip install audio-separator onnxruntime")
    try:
        separator = Separator(
            output_dir=str(cache_dir),
            output_format="WAV",
            output_single_stem="Instrumental",
            mdx_params={"hop_length": 1024, "segment_size": 256, "overlap": 0.1,
                        "batch_size": 1, "enable_denoise": False},
        )
        separator.load_model(model_filename=model)
        files = separator.separate(str(audio_path))
        for item in (files or []):
            p = Path(item)
            if not p.is_absolute():
                p = cache_dir / p
            if p.exists() and "instrumental" in p.name.lower():
                return str(p), None
        found = _find_instrumental(cache_dir, audio_path)
        if found:
            return str(found), None
        return audio_path, "No instrumental output was found; the original audio was used."
    except Exception as exc:
        return audio_path, f"Vocal separation failed ({exc}); the original audio was used."


# =============================================================================
# JOB STORAGE  (JSON file per job, written atomically)
# =============================================================================
PROCS = {}  # job_id -> Popen handle (only for jobs started by this Streamlit process)


def job_dir(job_id):
    return JOBS_DIR / job_id


def _write_json_atomic(path, data):
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, default=float), encoding="utf-8")
    os.replace(tmp, path)


def read_job(job_id):
    path = job_dir(job_id) / "job.json"
    for _ in range(5):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (json.JSONDecodeError, OSError):
            time.sleep(0.05)
    return None


def update_job(job_id, **fields):
    job = read_job(job_id)
    if job is None:
        return None
    job.update(fields)
    _write_json_atomic(job_dir(job_id) / "job.json", job)
    return job


def pid_alive(pid):
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
        kernel32.CloseHandle(handle)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _worker_alive(job):
    handle = PROCS.get(job["id"])
    if handle is not None:
        return handle.poll() is None
    if job.get("pid"):
        return pid_alive(job["pid"])
    return time.time() - job.get("created", 0) < 60  # worker still starting up


def _remove_part(job):
    try:
        Path(job["part_path"]).unlink(missing_ok=True)
    except OSError:
        pass


def reconcile_job(job):
    """If a job claims to be active but its worker is gone, mark it failed."""
    if not job or job.get("status") not in ACTIVE or _worker_alive(job):
        return job
    fresh = read_job(job["id"])  # the worker may have finished a moment ago
    if fresh and fresh.get("status") in ACTIVE:
        _remove_part(fresh)
        return update_job(
            fresh["id"], status="failed", finished=time.time(),
            message="Render stopped unexpectedly",
            error=("The render process exited before finishing (the computer may have "
                   "restarted or the process was killed). Please start a new render."),
        )
    return fresh


def list_jobs(limit=20):
    jobs = []
    dirs = sorted((d for d in JOBS_DIR.iterdir() if d.is_dir()), key=lambda d: d.name, reverse=True)
    for d in dirs[:limit]:
        job = reconcile_job(read_job(d.name))
        if job:
            jobs.append(job)
    return jobs


def list_saved_videos():
    """Finished videos on disk (the .part files are excluded by the pattern)."""
    return sorted(OUTPUTS_DIR.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)


def migrate_legacy_outputs():
    """Move videos written by the old version (karaoke_work/karaoke_*.mp4) into outputs/."""
    for p in WORK_DIR.glob("karaoke_*.mp4"):
        try:
            os.replace(p, OUTPUTS_DIR / p.name)
        except OSError:
            pass


def create_job(title, audio_path, background_path, background_is_video,
               segments, settings, fps, separate_vocals_flag,
               separation_model=DEFAULT_SEPARATION_MODEL):
    job_id = datetime.now().strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    safe = re.sub(r"[^\w.-]+", "_", Path(title or "karaoke").stem).strip("_")[:40] or "karaoke"
    final = OUTPUTS_DIR / f"{safe}_{job_id}.mp4"
    job_dir(job_id).mkdir(parents=True, exist_ok=True)
    _write_json_atomic(job_dir(job_id) / "job.json", {
        "id": job_id, "title": title or "Untitled", "status": "queued",
        "message": "Queued, waiting for a render slot", "progress": 0.0,
        "created": time.time(), "started": None, "finished": None, "pid": None,
        "output_path": str(final), "part_path": str(final) + ".part",
        "error": None, "warning": None,
        "audio_path": str(audio_path),
        "background_path": str(background_path) if background_path else None,
        "background_is_video": bool(background_is_video),
        "fps": int(fps), "separate_vocals": bool(separate_vocals_flag),
        "separation_model": separation_model,
        "settings": settings, "segments": segments,
    })
    launch_worker(job_id)
    return job_id


def launch_worker(job_id):
    """Start render_worker.py as an independent process that outlives Streamlit reruns/restarts."""
    script = Path(__file__).resolve().with_name("render_worker.py")
    env = dict(os.environ, KARAOKE_WORK_DIR=str(WORK_DIR), PYTHONUNBUFFERED="1")
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP
                                   | subprocess.CREATE_NO_WINDOW)
    else:
        kwargs["start_new_session"] = True
    with open(job_dir(job_id) / "worker.log", "ab") as log:
        PROCS[job_id] = subprocess.Popen(
            [sys.executable, str(script), job_id],
            stdin=subprocess.DEVNULL, stdout=log, stderr=log, env=env, **kwargs)


def _kill_tree(pid):
    if not pid:
        return
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, **NO_WINDOW)
        else:
            os.killpg(int(pid), signal.SIGTERM)
    except Exception:
        pass


def cancel_job(job_id):
    job = read_job(job_id)
    if not job or job.get("status") not in ACTIVE:
        return
    _kill_tree(job.get("pid"))
    handle = PROCS.pop(job_id, None)
    if handle is not None:
        try:
            handle.kill()
            handle.wait(timeout=5)
        except Exception:
            pass
    release_render_slot(job.get("pid"))
    time.sleep(0.2)
    _remove_part(job)
    update_job(job_id, status="failed", message="Cancelled by user",
               error=None, finished=time.time())


# =============================================================================
# RENDER SLOT  (one render at a time, oldest queued job first)
# =============================================================================
def _try_lock():
    try:
        fd = os.open(str(LOCK_PATH), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return True
    except FileExistsError:
        try:
            pid = int(LOCK_PATH.read_text().strip() or 0)
            age = time.time() - LOCK_PATH.stat().st_mtime
            if (pid and not pid_alive(pid)) or (not pid and age > 5):
                LOCK_PATH.unlink(missing_ok=True)  # stale lock from a crashed worker
        except (OSError, ValueError):
            pass
        return False


def _my_turn(job_id):
    me = read_job(job_id)
    for d in JOBS_DIR.iterdir():
        if not d.is_dir() or d.name >= job_id:
            continue
        other = read_job(d.name)
        if other and other.get("status") == "queued" and _worker_alive_nohandle(other):
            return False
    return bool(me)


def _worker_alive_nohandle(job):
    if job.get("pid"):
        return pid_alive(job["pid"])
    return time.time() - job.get("created", 0) < 60


def acquire_render_slot(job_id, poll=1.0):
    while not (_my_turn(job_id) and _try_lock()):
        time.sleep(poll)


def release_render_slot(pid=None):
    pid = pid or os.getpid()
    try:
        if int(LOCK_PATH.read_text().strip() or 0) == int(pid):
            LOCK_PATH.unlink(missing_ok=True)
    except (OSError, ValueError):
        pass
