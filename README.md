# 🎤 Karaoke Studio

Make karaoke videos on your own computer: add a song, get the lyrics timed automatically (or paste your own), fine-tune the timing in a visual editor, and export an MP4 with highlighted, word-by-word lyrics.

![Lyric editor](docs/editor.png)

## Features

- **AI lyric timing** with Whisper (Filipino/Tagalog, English, Japanese, Korean, Chinese and more), or paste your own lyrics
- **Visual lyric editor**: play the song and watch the lyrics light up, drag blocks on a waveform timeline, tap to sync lines (press **T**), edit words, undo/redo
- **Vocal removal** (optional) to turn a song into an instrumental
- **Backgrounds**: image or looping video, with adjustable darkening
- **Title at the beginning**: over the start of the song or as an extra intro
- **Fast, safe rendering** in a separate process with a live status (queued / running / completed / failed); finished videos are saved in `karaoke_work/outputs`
- Runs **locally**: your songs and videos never leave your computer

## Install (Windows 10/11)

1. Go to the [**Releases**](../../releases) page and download `KaraokeStudio_Installer.1.zip`.
2. Right-click the zip → **Extract All**.
3. Double-click **Install.bat** and wait for "Setup complete" (needs internet; 10–30 minutes the first time).
4. Open **Karaoke Studio** from your Desktop.

> Windows may show a blue "protected your PC" screen because the scripts are not code-signed. Click **More info → Run anyway**.

The first AI transcription downloads a Whisper model (about 1.5 GB for "medium"). Use "small" or "base" on slower computers.

### Manual install (any OS with Python 3.10–3.12)

```bash
pip install -r requirements.txt
streamlit run app.py
```

Vocal removal is optional: `pip install "audio-separator[cpu]"`.

## Please note

- Use only songs you own or have permission to use. This project is a tool and does not include any music.
- Vocal removal can be slow on computers without a graphics card.

## Support the developer ☕

If this app is useful to you, there's a **Support the Developer** section at the bottom of the app with a GCash QR code. Maraming salamat!

## License

[MIT](LICENSE)
