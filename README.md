# spotplay

Lightweight (~30 MB RAM), zero-pip-dependency ad-free Spotify & YouTube CLI audio player for Linux, powered by `yt-dlp` and `mpv` over IPC.

## Features
- **Zero pip dependencies:** Uses Python 3 standard library only.
- **Spotify & YouTube support:** Accepts Spotify track/playlist/album URLs or URIs, YouTube URLs, or plain search queries.
- **Background daemon + IPC control:** Controls `mpv` via Unix socket (`/tmp/spotplay-mpv.sock`) with instant play/pause, next/prev, seek, status, and queue management.
- **Audio normalization & RAM cap:** Configurable `mpv` audio filter (`dynaudnorm`) and RSS watchdog.
- **Local audio caching:** Caches resolved tracks for instant replay.

## Requirements
- Python 3.10+
- `mpv`
- `yt-dlp` (with `quickjs` or Node.js for YouTube extraction)

## Setup
```bash
chmod +x spotplay.py
ln -sf "$(pwd)/spotplay.py" ~/.local/bin/spotplay

mkdir -p ~/.config/spotplay
cp config.example.json ~/.config/spotplay/config.json
```

All paths (`data_dir`, `cache_dir`, `ytdlp_bin`, `mpv_bin`) and optional Spotify `sp_dc` cookie are configured in `~/.config/spotplay/config.json` (or `SPOTPLAY_DATA_DIR` / `SPOTIFY_SP_DC` environment variables), defaulting to standard XDG directories (`~/.local/share/spotplay`, `~/.cache/spotplay`).

## Usage
```bash
spotplay "lofi hip hop"
spotplay https://open.spotify.com/playlist/...
spotplay status
spotplay next
spotplay pause
spotplay stop
spotplay --help
```
