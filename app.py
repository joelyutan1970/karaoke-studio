import base64
import hashlib
import io
import time
import traceback
from datetime import datetime
from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components
from PIL import Image

from karaoke_core import (
    ACTIVE, OUTPUTS_DIR, SEPARATION_MODELS, WORK_DIR,
    build_preview_assets, cancel_job, create_job, list_jobs, title_plan,
    list_saved_videos, make_equal_timed_lines, migrate_legacy_outputs,
    normalize_segments, probe_duration,
)

# Whisper is loaded only when the user starts transcription.
try:
    import whisper_timestamped
except ImportError:
    whisper_timestamped = None


# =============================================================================
# APP CONFIGURATION
# =============================================================================
APP_NAME = "Karaoke Studio"
DONATE_GCASH = "09773744442"          # shown in the "Support the Developer" box
DONATE_QR_IMAGE = Path(__file__).resolve().parent / "gcash_qr.png"   # optional: drop a QR image here

LANGUAGES = {
    "tl": "Filipino / Tagalog",
    "en": "English",
    "es": "Spanish",
    "ja": "Japanese",
    "ko": "Korean",
    "zh": "Chinese",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "pt": "Portuguese",
    "id": "Indonesian",
    "th": "Thai",
    "vi": "Vietnamese",
    "hi": "Hindi",
    "ar": "Arabic",
    "ru": "Russian",
    "": "Auto detect",
}

TITLE_MODES = {
    "Over the start of the song": "overlay",
    "Extra intro before the song": "intro",
}

st.set_page_config(page_title=APP_NAME, page_icon="🎤", layout="wide")

st.markdown("""
<style>
    .stApp { background: #101018; color: #f8fafc; }
    [data-testid="stSidebar"] { background: #171722; }
    .block-container { padding-top: 1.5rem; max-width: 1500px; }
    h1, h2, h3 { color: #ffffff; }
    .subtitle { color: #a1a1aa; margin-top: -12px; margin-bottom: 24px; }
    .step { color: #e879f9; font-weight: 700; font-size: 1.05rem; margin: 12px 0 8px; }
    div.stButton > button[kind="primary"] {
        background: linear-gradient(90deg, #c026d3, #7c3aed);
        border: 0; color: white; font-weight: 700;
    }
    div[data-testid="stDataEditor"] { background: #191925; }
    .small-note { color: #a1a1aa; font-size: .85rem; }
    .support-box {
        background: #191925; border: 1px solid #2d2d42; border-radius: 16px;
        padding: 34px 24px 26px; margin: 28px 0 10px; text-align: center;
    }
    .support-box h2 { margin: 0 0 18px; padding: 0; }
    .support-box p { color: #b4b4c0; margin: 0 0 16px; }
    .support-box .gcash { color: #ff3dbb; font-weight: 800; font-size: 1.35rem; margin: 18px 0; }
    .support-box .thanks { font-size: .9rem; margin: 0; }
</style>
""", unsafe_allow_html=True)

st.title("🎤 Pro Karaoke Studio")
st.markdown(
    "<div class='subtitle'>AI lyrics · word timing · waveform-assisted editing · "
    "vocal removal · cinematic backgrounds · MP4 export</div>",
    unsafe_allow_html=True,
)

# Videos written by the previous version of the app are moved into outputs/.
migrate_legacy_outputs()


# =============================================================================
# SESSION STATE
# =============================================================================
DEFAULTS = {
    "song_path": None,
    "song_sig": None,
    "song_name": "karaoke",
    "bg_path": None,
    "bg_sig": None,
    "segments": [],
    "language": "tl",
    "audio_duration": 0.0,
    "transcript_model": "medium",
    "flash": None,
    "editor_rev": 0,
}
for key, value in DEFAULTS.items():
    if key not in st.session_state:
        st.session_state[key] = value


# =============================================================================
# GENERAL HELPERS
# =============================================================================
def save_upload(uploaded_file, prefix):
    ext = Path(uploaded_file.name).suffix.lower()
    safe_ext = ext if ext else ".bin"
    data = uploaded_file.getvalue()
    sig = hashlib.sha256(data).hexdigest()
    path = WORK_DIR / f"{prefix}_{sig[:12]}{safe_ext}"
    if not path.exists():
        path.write_bytes(data)
    return str(path), sig


EDITOR_DIR = Path(__file__).resolve().parent / "karaoke_editor"
karaoke_editor = components.declare_component("karaoke_editor", path=str(EDITOR_DIR))


def set_segments(segments):
    """Replace the lyrics from Python (transcription, manual entry, clear) and reset the editor."""
    st.session_state.segments = segments
    st.session_state.editor_rev += 1


@st.cache_data(show_spinner="Preparing audio preview...")
def load_preview(audio_path, mtime):
    preview_path, mime, peaks = build_preview_assets(audio_path)
    return base64.b64encode(Path(preview_path).read_bytes()).decode("ascii"), mime, peaks


@st.cache_data
def load_bg_preview(path, mtime):
    try:
        with Image.open(path) as im:
            im = im.convert("RGB")
            im.thumbnail((640, 360))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=70)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return None


def clean_editor_segments(items):
    """Keep the editor's line order; only coerce types."""
    out = []
    for it in items or []:
        text = str(it.get("text", "")).strip()
        if not text:
            continue
        words = [{"text": str(w["text"]), "start": float(w["start"]), "end": float(w["end"])}
                 for w in it.get("words", [])]
        out.append({"text": text, "start": float(it["start"]), "end": float(it["end"]), "words": words})
    return out


if st.session_state.flash:
    st.success(st.session_state.flash)
    st.session_state.flash = None


# =============================================================================
# STEP 1 — UPLOAD MEDIA
# =============================================================================
st.markdown("<div class='step'>1 · Upload your song and background</div>", unsafe_allow_html=True)
left, right = st.columns([1.5, 1])

with left:
    song_upload = st.file_uploader(
        "Audio file (MP3, WAV, M4A, FLAC, OGG)",
        type=["mp3", "wav", "m4a", "flac", "ogg"],
        key="song_upload"
    )
    if song_upload is not None:
        path, sig = save_upload(song_upload, "song")
        if st.session_state.song_sig != sig:
            st.session_state.song_path = path
            st.session_state.song_sig = sig
            st.session_state.song_name = song_upload.name
            st.session_state["title_text"] = Path(song_upload.name).stem
            set_segments([])
            try:
                st.session_state.audio_duration = probe_duration(path)
            except Exception as exc:
                st.error(f"Could not read this audio file: {exc}")
        if st.session_state.song_path:
            st.success(f"Song loaded · {st.session_state.audio_duration:.1f} seconds")
    elif st.session_state.song_path and Path(st.session_state.song_path).exists():
        st.success(f"Current song · {st.session_state.audio_duration:.1f} seconds")
        st.audio(st.session_state.song_path)

with right:
    bg_upload = st.file_uploader(
        "Background image or video (JPG, PNG, WEBP, MP4, MOV)",
        type=["jpg", "jpeg", "png", "webp", "mp4", "mov"],
        key="background_upload"
    )
    if bg_upload is not None:
        path, sig = save_upload(bg_upload, "background")
        if st.session_state.bg_sig != sig:
            st.session_state.bg_path = path
            st.session_state.bg_sig = sig
        st.success("Background loaded")
    if st.session_state.bg_path and Path(st.session_state.bg_path).exists():
        if Path(st.session_state.bg_path).suffix.lower() in (".mp4", ".mov"):
            st.video(st.session_state.bg_path)
        else:
            st.image(st.session_state.bg_path, use_container_width=True)
    else:
        st.caption("Optional. A dark gradient-style background is used if none is uploaded.")

# =============================================================================
# STEP 2 — TRANSCRIBE OR ENTER LYRICS
# =============================================================================
language_options = list(LANGUAGES.keys())

if st.session_state.song_path:
    st.markdown("<div class='step'>2 · Create your lyrics</div>", unsafe_allow_html=True)
    transcribe_tab, manual_tab = st.tabs(["✨ AI transcription", "✍️ Manual lyrics"])

    with transcribe_tab:
        c1, c2, c3 = st.columns([1.2, 1, 1])
        current_language_index = language_options.index(st.session_state.language)
        language = c1.selectbox(
            "Song language", language_options,
            format_func=lambda code: LANGUAGES[code],
            index=current_language_index,
            key="transcription_language"
        )
        model_name = c2.selectbox(
            "Whisper model", ["tiny", "base", "small", "medium", "large-v2", "large-v3"],
            index=3, help="Larger models are generally more accurate but need more memory."
        )
        c3.caption("For better results, use a clear audio file. Instrumental-heavy mixes may need manual correction.")

        if whisper_timestamped is None:
            st.warning("Whisper is not installed. Run: pip install whisper-timestamped")
        if st.button("🎙️ Transcribe song with AI", type="primary", disabled=whisper_timestamped is None):
            try:
                with st.spinner(f"Transcribing with {model_name}. This may take several minutes..."):
                    audio_data = whisper_timestamped.load_audio(st.session_state.song_path)
                    model = whisper_timestamped.load_model(model_name)
                    kwargs = {}
                    if language:
                        kwargs["language"] = language
                    result = whisper_timestamped.transcribe(model, audio_data, **kwargs)
                    raw_segments = []
                    for segment in result.get("segments", []):
                        raw_segments.append({
                            "text": segment.get("text", "").strip(),
                            "start": segment.get("start", 0),
                            "end": segment.get("end", 0),
                            "words": segment.get("words", []),
                        })
                    st.session_state.language = language or result.get("language", "en")
                    set_segments(normalize_segments(raw_segments, st.session_state.language))
                st.success(f"Transcription complete: {len(st.session_state.segments)} lyric lines.")
                st.rerun()
            except Exception as exc:
                st.error(f"Transcription failed: {exc}")
                st.code(traceback.format_exc())

    with manual_tab:
        st.caption("Paste one lyric line per row. The app distributes lines across the song as a starting point; adjust the timings below.")
        manual_language = st.selectbox(
            "Lyrics language", language_options,
            format_func=lambda code: LANGUAGES[code],
            index=language_options.index(st.session_state.language)
            if st.session_state.language in language_options else 0,
            key="manual_language"
        )
        raw_lyrics = st.text_area(
            "Paste lyrics here", height=180, key="manual_lyrics",
            placeholder="First line of the song\nSecond line of the song\nThird line..."
        )
        if st.button("Create timed lyric lines"):
            if not raw_lyrics.strip():
                st.warning("Paste some lyrics first.")
            else:
                st.session_state.language = manual_language
                set_segments(make_equal_timed_lines(
                    raw_lyrics, st.session_state.audio_duration, manual_language
                ))
                st.success(f"Created {len(st.session_state.segments)} timed lines.")
                st.rerun()


# =============================================================================
# STEP 3 — VISUAL LYRIC EDITOR (play the song and watch the lyrics sync)
# =============================================================================
preview_segments = st.session_state.segments

if st.session_state.segments and st.session_state.song_path and Path(st.session_state.song_path).exists():
    st.markdown("<div class='step'>3 · Edit lyrics and synchronization</div>", unsafe_allow_html=True)
    st.caption(
        "Press play and watch the lyrics light up. Click a line to jump to it, press **T** at the "
        "start of each line to re-sync it, or drag the blocks on the timeline. Changes save automatically."
    )
    song_path = st.session_state.song_path
    audio_b64, audio_mime, peaks = load_preview(song_path, Path(song_path).stat().st_mtime)
    bg_path = st.session_state.bg_path
    bg_uri = None
    if bg_path and Path(bg_path).suffix.lower() not in (".mp4", ".mov") and Path(bg_path).exists():
        bg_uri = load_bg_preview(bg_path, Path(bg_path).stat().st_mtime)

    title_arg = None
    if st.session_state.get("title_enabled") and str(st.session_state.get("title_text", "")).strip():
        first_start = min((seg["start"] for seg in st.session_state.segments), default=0.0)
        mode_key = TITLE_MODES.get(st.session_state.get("title_mode"), "overlay")
        intro_s, until_s = title_plan(first_start, True, mode_key, st.session_state.get("title_duration", 6.0))
        if mode_key == "overlay" and until_s > 0:  # extra intros are not part of the song timeline
            title_arg = {"text": st.session_state["title_text"].strip(),
                         "subtitle": str(st.session_state.get("title_sub", "")).strip(),
                         "until": until_s, "color": st.session_state.get("title_color", "#FFFFFF")}

    editor_result = karaoke_editor(
        rev=st.session_state.editor_rev,
        segments=st.session_state.segments,
        audio_id=st.session_state.song_sig,
        audio_b64=audio_b64,
        audio_mime=audio_mime,
        peaks=peaks,
        peak_rate=100,
        duration=float(st.session_state.audio_duration or 0),
        language=st.session_state.language,
        colors={"hl": st.session_state.get("hl_color", "#F5D547"),
                "text": st.session_state.get("txt_color", "#FFFFFF")},
        bg=bg_uri,
        title=title_arg,
        key="karaoke_editor",
        default=None,
    )
    if isinstance(editor_result, dict) and editor_result.get("rev") == st.session_state.editor_rev:
        st.session_state.segments = clean_editor_segments(editor_result.get("segments"))
    preview_segments = st.session_state.segments

    if st.button("🧹 Clear all lyrics"):
        set_segments([])
        st.rerun()


# =============================================================================
# STEP 4 — VIDEO DESIGN AND RENDER REQUEST
# =============================================================================
if st.session_state.song_path and st.session_state.segments:
    st.markdown("<div class='step'>4 · Design your karaoke video</div>", unsafe_allow_html=True)

    with st.expander("🎨 Lyrics and visual design", expanded=True):
        a, b, c = st.columns(3)
        width_choice = a.selectbox("Video resolution", ["1920 × 1080 (Full HD)", "1280 × 720 (HD)", "3840 × 2160 (4K)"])
        resolution_map = {
            "1920 × 1080 (Full HD)": (1920, 1080),
            "1280 × 720 (HD)": (1280, 720),
            "3840 × 2160 (4K)": (3840, 2160),
        }
        width, height = resolution_map[width_choice]
        font_size = b.slider("Lyric font size", 28, 120, 68, 2)
        vertical_position = c.slider("Vertical position", 0.35, 0.85, 0.68, 0.01)

        a, b, c = st.columns(3)
        highlight_color = a.color_picker("Sung word color", "#F5D547", key="hl_color")
        text_color = b.color_picker("Unsung word color", "#FFFFFF", key="txt_color")
        outline_color = c.color_picker("Text outline color", "#000000")

        a, b, c = st.columns(3)
        outline_width = a.slider("Outline thickness", 0, 10, 4)
        dim_overlay = b.slider("Background darkening", 0, 220, 80)
        shadow = c.checkbox("Add text shadow", value=True)

        a, b = st.columns(2)
        show_next_line = a.checkbox("Show next lyric line", value=False)
        custom_font = b.text_input(
            "Custom font path (optional)",
            placeholder=r"C:\Windows\Fonts\arial.ttf"
        )

        st.markdown("**Title at the beginning**")
        add_title = st.checkbox("Add a title at the beginning of the video", value=False, key="title_enabled")
        t1, t2 = st.columns(2)
        title_text = t1.text_input("Title", key="title_text", disabled=not add_title)
        title_subtitle = t2.text_input("Subtitle or artist (optional)", key="title_sub", disabled=not add_title)
        t1, t2, t3, t4 = st.columns([1.4, 1, 1, 0.8])
        title_mode_label = t1.selectbox(
            "Placement", list(TITLE_MODES.keys()), key="title_mode", disabled=not add_title,
            help="'Over the start' shows the title while the song begins and fades it out before the first "
                 "lyric. 'Extra intro' adds seconds before the song so nothing overlaps.")
        title_duration = t2.slider("Seconds on screen", 2.0, 15.0, 6.0, 0.5, key="title_duration",
                                   disabled=not add_title)
        title_size = t3.slider("Title size", 40, 200, 96, 4, key="title_size", disabled=not add_title)
        title_color = t4.color_picker("Title color", "#FFFFFF", key="title_color", disabled=not add_title)

        title_mode = TITLE_MODES[title_mode_label]
        first_lyric = min((seg["start"] for seg in preview_segments), default=0.0)
        title_intro, title_until = title_plan(
            first_lyric, add_title and bool(title_text.strip()), title_mode, title_duration)
        if add_title and title_text.strip():
            if title_mode == "overlay" and title_until < 1.0:
                st.warning(f"The first lyric starts at {first_lyric:.1f}s, leaving almost no room for the title. "
                           "Choose 'Extra intro before the song' instead.")
            elif title_mode == "overlay" and title_until < title_duration:
                st.caption(f"The title will show for {title_until:.1f}s, then fade out before the first lyric at {first_lyric:.1f}s.")
            elif title_mode == "intro":
                st.caption(f"The video will be {title_intro:.1f}s longer: the title plays first, then the song starts.")

    with st.expander("⚙️ Audio and export settings", expanded=True):
        a, b, c = st.columns(3)
        karaoke_mode = a.checkbox(
            "Remove vocals (instrumental)",
            value=False,
            help="Uses audio-separator. This can require a large model download the first time."
        )
        fps = b.selectbox("Frame rate", [24, 30, 60], index=1)
        quality = c.selectbox("Encoding preset", ["ultrafast", "veryfast", "fast", "medium"], index=2)
        separation_model = st.selectbox(
            "Vocal removal model",
            list(SEPARATION_MODELS.keys()),
            format_func=lambda name: SEPARATION_MODELS[name],
            disabled=not karaoke_mode,
            help="Only used when 'Remove vocals' is ticked. The result is cached, so "
                 "re-rendering the same song does not repeat the separation.",
        )
        bg_is_video = bool(
            st.session_state.bg_path and
            Path(st.session_state.bg_path).suffix.lower() in (".mp4", ".mov")
        )

    if st.button("🎬 Generate karaoke video", type="primary", use_container_width=True):
        try:
            create_job(
                title=st.session_state.song_name,
                audio_path=st.session_state.song_path,
                background_path=st.session_state.bg_path,
                background_is_video=bg_is_video,
                segments=normalize_segments(preview_segments, st.session_state.language),
                settings={
                    "width": width,
                    "height": height,
                    "font_size": font_size,
                    "vertical_position": vertical_position,
                    "highlight_color": highlight_color,
                    "text_color": text_color,
                    "outline_color": outline_color,
                    "outline_width": outline_width,
                    "shadow": shadow,
                    "dim_overlay": dim_overlay,
                    "show_next_line": show_next_line,
                    "language": st.session_state.language,
                    "custom_font": custom_font.strip(),
                    "preset": quality,
                    "title_text": title_text.strip() if add_title else "",
                    "title_subtitle": title_subtitle.strip() if add_title else "",
                    "title_size": title_size,
                    "title_color": title_color,
                    "title_intro": title_intro,
                    "title_until": title_until,
                },
                fps=fps,
                separate_vocals_flag=karaoke_mode,
                separation_model=separation_model,
            )
            st.session_state.flash = ("Render job started in a separate process. "
                                      "Follow its status in section 5 below; you can keep editing or even close this tab.")
            st.rerun()
        except Exception as exc:
            st.error(f"Could not start the render job: {exc}")
            st.code(traceback.format_exc())


# =============================================================================
# STEP 5 — RENDER STATUS AND SAVED VIDEOS
# =============================================================================
BADGES = {
    "queued": "🕒 Queued",
    "running": "⚙️ Running",
    "completed": "✅ Completed",
    "failed": "❌ Failed",
}


def fmt_time(ts):
    return datetime.fromtimestamp(ts).strftime("%b %d, %H:%M") if ts else "-"


@st.fragment(run_every=2)
def active_jobs_panel():
    """Polls every 2 seconds without rerunning the rest of the page."""
    active_jobs = [j for j in list_jobs(limit=15) if j["status"] in ACTIVE]
    if not active_jobs:
        # A job just finished or failed: refresh the full page so the new video shows up.
        st.session_state.pop("saved_video_choice", None)
        st.rerun()
        return
    for job in active_jobs:
        st.markdown(f"**{BADGES[job['status']]}** · {job['title']} · `{job['id']}`")
        st.progress(min(1.0, max(0.0, float(job.get("progress") or 0))),
                    text=job.get("message") or "")
        if job.get("warning"):
            st.warning(job["warning"])
        st.button("Cancel render", key=f"cancel_{job['id']}",
                  on_click=cancel_job, args=(job["id"],))


st.markdown("<div class='step'>5 · Render status and saved videos</div>", unsafe_allow_html=True)
st.caption(f"Videos are stored permanently in `{OUTPUTS_DIR}` and stay available after Streamlit restarts.")

jobs = list_jobs(limit=15)
if any(j["status"] in ACTIVE for j in jobs):
    active_jobs_panel()

finished_jobs = [j for j in jobs if j["status"] not in ACTIVE][:8]
if finished_jobs:
    with st.expander("Recent render jobs", expanded=any(j["status"] == "failed" for j in finished_jobs[:1])):
        for job in finished_jobs:
            st.markdown(
                f"**{BADGES.get(job['status'], job['status'])}** · {job['title']} · "
                f"{fmt_time(job.get('created'))} · {job.get('message') or ''}"
            )
            if job.get("warning"):
                st.caption(f"⚠️ {job['warning']}")
            if job["status"] == "failed" and job.get("error"):
                st.code(job["error"])

videos = list_saved_videos()
if videos:
    st.markdown("### 🎞️ Saved videos")

    def video_label(p):
        p = Path(p)
        return f"{p.name} · {p.stat().st_size / (1024 * 1024):.1f} MB · {fmt_time(p.stat().st_mtime)}"

    choice = st.selectbox("Choose a video", [str(p) for p in videos],
                          format_func=video_label, key="saved_video_choice")
    if choice and Path(choice).exists():
        st.video(choice)
        with open(choice, "rb") as video_file:
            st.download_button(
                "⬇️ Download MP4",
                data=video_file,
                file_name=Path(choice).name,
                mime="video/mp4",
                type="primary",
                use_container_width=True,
            )
else:
    st.caption("No finished videos yet.")


# =============================================================================
# FOOTER / TROUBLESHOOTING
# =============================================================================
with st.expander("🛠️ Installation and troubleshooting"):
    st.markdown("""
**Recommended installation**

1. Install Python 3.10 or 3.11.
2. FFmpeg is used for encoding. A system `ffmpeg` is preferred; otherwise the copy bundled with `imageio-ffmpeg` is used.
3. In a terminal, run:

```bash
pip install -r requirements.txt
```

4. Keep `app.py`, `karaoke_core.py`, `render_worker.py` and the `karaoke_editor` folder together, then start the app:

```bash
streamlit run app.py
```

**Notes**
- Rendering runs in a separate process (`render_worker.py`). Per-job logs are in `karaoke_work/jobs/<job id>/` (`worker.log`, `ffmpeg.log`).
- Only one render runs at a time; extra jobs wait in the queue.
- Videos are written to a `.mp4.part` file first and renamed only when encoding succeeds.
- The first Whisper transcription downloads the selected model and may take time.
- `large-v2` / `large-v3` needs considerably more memory than `small` or `medium`.
- Vocal separation is optional and may download a large separation model.
- For Japanese, Chinese, Korean, and other non-Latin scripts, install a font that supports the language and enter its full path in the font field.
- The 4K setting requires more rendering time than Full HD.
- This app creates lyric timing suggestions. Always review and correct the timings before exporting.
""")

def support_box_html():
    qr_html = ""
    if DONATE_QR_IMAGE.exists():
        qr_b64 = base64.b64encode(DONATE_QR_IMAGE.read_bytes()).decode("ascii")
        qr_html = (f'<img src="data:image/png;base64,{qr_b64}" alt="GCash QR code" '
                   'style="width:260px;max-width:80%;border-radius:16px;margin:4px 0 6px;">'
                   '<p style="font-size:.85rem;margin:0 0 16px;">Scan with GCash or any InstaPay-enabled app</p>')
    return f"""
<div class="support-box">
    <h2>☕ Support the Developer</h2>
    <p>If you enjoyed using Karaoke Studio and want to support its development,
       you can buy me a cup of coffee via GCash!</p>
    <div class="gcash">📱 GCash: {DONATE_GCASH}</div>
    {qr_html}
    <p class="thanks">Maraming salamat! Your support keeps the music playing. 🎤 🎶</p>
</div>
"""


st.markdown(support_box_html(), unsafe_allow_html=True)

st.caption("Karaoke Studio · Local Streamlit application")
