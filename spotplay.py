#!/usr/bin/env python3
"""spotplay — Lightweight (~30 MB RAM) ad-free Spotify/YouTube CLI player for Debian.

Uses system python3 + yt-dlp + quickjs + mpv (IPC socket). Zero pip dependencies.
"""

import argparse
import fcntl
import hashlib
import hmac
import json
import os
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

SPOTPLAY_CONFIG = Path(
    os.environ.get("SPOTPLAY_CONFIG")
    or (Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "spotplay" / "config.json")
)


def _load_spotplay_config():
    try:
        with open(SPOTPLAY_CONFIG, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


_BOOT_CFG = _load_spotplay_config()
APP_DIR = Path(
    os.path.expanduser(
        os.environ.get("SPOTPLAY_DATA_DIR")
        or _BOOT_CFG.get("data_dir")
        or str(Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "spotplay")
    )
)
CACHE_DIR = Path(
    os.path.expanduser(
        _BOOT_CFG.get("cache_dir")
        or str(Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "spotplay" / "audio")
    )
)
STARTER_DIR = APP_DIR / "starter"
LAST_SOURCE_FILE = APP_DIR / "last_source.json"
MPV_SOCK = "/tmp/spotplay-mpv.sock"
CTL_SOCK = "/tmp/spotplay-ctl.sock"
LOCK_FILE = "/tmp/spotplay-daemon.lock"
RELOAD_LOCK_FILE = "/tmp/spotplay-reload.lock"
LOG_FILE = "/tmp/spotplay-daemon.log"
YTDLP_BIN = str(_BOOT_CFG.get("ytdlp_bin") or shutil.which("yt-dlp") or "yt-dlp")
MPV_BIN = str(_BOOT_CFG.get("mpv_bin") or "mpv")
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def fmt_time(sec):
    if sec is None or sec < 0:
        return "--:--"
    sec = int(sec)
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def parse_spotify_ref(text):
    """Return (kind, spotify_id) if text is a Spotify track/playlist/album URL or URI."""
    m = re.search(
        r"open\.spotify\.com/(?:intl-[a-z-]+/)?(track|playlist|album)/([A-Za-z0-9]+)",
        text,
    )
    if m:
        return m.group(1), m.group(2)
    m = re.match(r"^spotify:(track|playlist|album):([A-Za-z0-9]+)$", text.strip())
    if m:
        return m.group(1), m.group(2)
    return None, None


DEFAULT_AUDIO_FILTER = "lavfi=[dynaudnorm=f=150:g=15:p=0.9]"
DEFAULT_MPV_MAX_RSS_MB = 85
_XDG_CACHE = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "spotplay"
SPOTPLAY_TOKEN_CACHE = _XDG_CACHE / "token_cache.json"
SPOTPLAY_SECRETS_CACHE = _XDG_CACHE / "totp_secrets.json"
DEFAULT_TOTP_SECRETS_URL = (
    "https://raw.githubusercontent.com/xyloflake/spot-secrets-go"
    "/refs/heads/main/secrets/secretDict.json"
)
DEFAULT_PATHFINDER_PLAYLIST_HASH = (
    "7982b11e21535cd2594badc40030b745671b61a1fa66766e569d45e6364f3422"
)


def _load_sp_dc(cfg=None):
    env_dc = os.environ.get("SPOTIFY_SP_DC", "").strip()
    if env_dc:
        return env_dc
    if cfg is None:
        cfg = _load_spotplay_config()
    return (cfg.get("sp_dc") or "").strip()


def _load_totp_secrets(cfg, force_refresh=False):
    if not force_refresh and SPOTPLAY_SECRETS_CACHE.exists():
        try:
            with open(SPOTPLAY_SECRETS_CACHE, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data:
                return data
        except Exception:
            pass
    url = cfg.get("totp_secrets_url") or DEFAULT_TOTP_SECRETS_URL
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=15) as resp:
        data = json.loads(resp.read().decode("utf-8", errors="replace"))
    try:
        SPOTPLAY_SECRETS_CACHE.parent.mkdir(parents=True, exist_ok=True)
        with open(SPOTPLAY_SECRETS_CACHE, "w", encoding="utf-8") as f:
            json.dump(data, f)
    except Exception:
        pass
    return data


def _generate_spotify_totp(secrets):
    ver = str(max(int(k) for k in secrets.keys()))
    cipher = secrets[ver]
    transformed = "".join(str(b ^ ((i % 33) + 9)) for i, b in enumerate(cipher))
    secret_bytes = transformed.encode("utf-8")

    st_req = urllib.request.Request(
        "https://open.spotify.com/api/server-time",
        headers={"User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(st_req, timeout=10) as resp:
        st = json.loads(resp.read().decode("utf-8", errors="replace"))["serverTime"]
    ts = int(st if st < 1e11 else st // 1000)

    msg = (ts // 30).to_bytes(8, "big")
    digest = hmac.new(secret_bytes, msg, hashlib.sha1).digest()
    off = digest[-1] & 0x0F
    code = (int.from_bytes(digest[off : off + 4], "big") & 0x7FFFFFFF) % 1000000
    return f"{code:06d}", ver


def _get_spotify_web_tokens(sp_dc, cfg, force_refresh=False):
    now = time.time()
    if not force_refresh and SPOTPLAY_TOKEN_CACHE.exists():
        try:
            with open(SPOTPLAY_TOKEN_CACHE, "r", encoding="utf-8") as f:
                cached = json.load(f)
            if (
                cached.get("sp_dc_hash") == hashlib.sha256(sp_dc.encode()).hexdigest()[:16]
                and cached.get("expires_at", 0) > now + 60
                and cached.get("access_token")
                and cached.get("client_token")
            ):
                return cached["access_token"], cached["client_token"]
        except Exception:
            pass

    tok_data = None
    last_err = None
    for refresh_secrets in (False, True):
        try:
            secrets = _load_totp_secrets(cfg, force_refresh=refresh_secrets)
            totp, ver = _generate_spotify_totp(secrets)
            tok_url = (
                "https://open.spotify.com/api/token"
                f"?reason=init&productType=web-player&totp={totp}&totpServer={totp}&totpVer={ver}"
            )
            tok_req = urllib.request.Request(
                tok_url,
                headers={"User-Agent": USER_AGENT, "Cookie": f"sp_dc={sp_dc}"},
            )
            with urllib.request.urlopen(tok_req, timeout=15) as resp:
                tok_data = json.loads(resp.read().decode("utf-8", errors="replace"))
            break
        except Exception as e:
            last_err = e
    if not tok_data:
        raise RuntimeError(f"TOTP token exchange failed: {last_err}")

    access_token = tok_data.get("accessToken")
    client_id = tok_data.get("clientId")
    if not access_token or tok_data.get("isAnonymous", True):
        raise RuntimeError("sp_dc expired or invalid (anonymous token returned)")

    ct_body = json.dumps(
        {
            "client_data": {
                "client_version": "1.2.61.439.g1b9b8e11",
                "client_id": client_id,
                "js_sdk_data": {
                    "device_brand": "unknown",
                    "device_model": "unknown",
                    "os": "linux",
                    "os_version": "unknown",
                    "device_id": "spotplay",
                    "device_type": "computer",
                },
            }
        }
    ).encode("utf-8")
    ct_req = urllib.request.Request(
        "https://clienttoken.spotify.com/v1/clienttoken",
        data=ct_body,
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    with urllib.request.urlopen(ct_req, timeout=15) as resp:
        ct_data = json.loads(resp.read().decode("utf-8", errors="replace"))
    client_token = (ct_data.get("granted_token") or {}).get("token")
    if not client_token:
        raise RuntimeError("Failed to obtain Spotify client-token")

    exp_ms = tok_data.get("accessTokenExpirationTimestampMs") or 0
    expires_at = (exp_ms / 1000.0) if exp_ms else (now + 3000)
    try:
        SPOTPLAY_TOKEN_CACHE.parent.mkdir(parents=True, exist_ok=True)
        with open(SPOTPLAY_TOKEN_CACHE, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "sp_dc_hash": hashlib.sha256(sp_dc.encode()).hexdigest()[:16],
                    "access_token": access_token,
                    "client_token": client_token,
                    "expires_at": expires_at,
                },
                f,
            )
        os.chmod(SPOTPLAY_TOKEN_CACHE, 0o600)
    except Exception:
        pass
    return access_token, client_token


def _fetch_spotify_playlist_api(sp_id, sp_dc, cfg=None):
    """Fetch personalized/private playlist via Spotify Web Player Pathfinder GraphQL API."""
    if cfg is None:
        cfg = _load_spotplay_config()
    gql_hash = cfg.get("pathfinder_playlist_hash") or DEFAULT_PATHFINDER_PLAYLIST_HASH

    def _query(access_token, client_token, offset, limit=100):
        body = json.dumps(
            {
                "variables": {
                    "uri": f"spotify:playlist:{sp_id}",
                    "offset": offset,
                    "limit": limit,
                    "enableWatchFeedEntrypoint": False,
                },
                "operationName": "fetchPlaylist",
                "extensions": {
                    "persistedQuery": {"version": 1, "sha256Hash": gql_hash}
                },
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            "https://api-partner.spotify.com/pathfinder/v2/query",
            data=body,
            headers={
                "User-Agent": USER_AGENT,
                "Authorization": f"Bearer {access_token}",
                "client-token": client_token,
                "app-platform": "WebPlayer",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    access_token, client_token = _get_spotify_web_tokens(sp_dc, cfg, force_refresh=False)
    try:
        res = _query(access_token, client_token, 0)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            access_token, client_token = _get_spotify_web_tokens(
                sp_dc, cfg, force_refresh=True
            )
            res = _query(access_token, client_token, 0)
        else:
            raise

    if res.get("errors"):
        raise RuntimeError(res["errors"][0].get("message", "Pathfinder GraphQL error"))

    pl = (res.get("data") or {}).get("playlistV2") or {}
    if pl.get("__typename") == "NotFound" or not pl.get("content"):
        raise RuntimeError("Playlist not found or inaccessible")

    name = pl.get("name") or "Spotify playlist"
    content = pl.get("content") or {}
    total = int(content.get("totalCount") or 0)
    tracks = []
    offset = 0

    while True:
        items = content.get("items") or []
        for item in items:
            tr = ((item or {}).get("itemV2") or {}).get("data") or {}
            title = tr.get("name") or ""
            if not title:
                continue
            artist = ", ".join(
                (a.get("profile") or {}).get("name", "")
                for a in ((tr.get("artists") or {}).get("items") or [])
                if (a.get("profile") or {}).get("name")
            )
            dur_ms = (tr.get("trackDuration") or {}).get("totalMilliseconds") or 0
            q = f"{artist} - {title} audio" if artist else f"{title} audio"
            tracks.append(
                {
                    "title": title,
                    "artist": artist,
                    "query": q,
                    "url": None,
                    "duration": dur_ms / 1000.0,
                }
            )
        offset += len(items)
        if not items or (total and offset >= total):
            break
        res = _query(access_token, client_token, offset)
        content = ((res.get("data") or {}).get("playlistV2") or {}).get("content") or {}

    if not tracks:
        raise RuntimeError(f"No tracks found in Spotify playlist '{name}'.")
    return name, tracks


def fetch_spotify_tracks(kind, sp_id):
    """Fetch Spotify tracks; uses sp_dc Pathfinder API for playlists if configured, else public embed."""
    if kind == "playlist":
        cfg = _load_spotplay_config()
        sp_dc = _load_sp_dc(cfg)
        if sp_dc:
            try:
                return _fetch_spotify_playlist_api(sp_id, sp_dc, cfg)
            except Exception as e:
                print(
                    f"[spotplay] sp_dc API failed ({e}), falling back to embed.",
                    file=sys.stderr,
                )

    url = f"https://open.spotify.com/embed/{kind}/{sp_id}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            html = resp.read().decode("utf-8", errors="replace")
    except urllib.error.URLError as e:
        raise RuntimeError(f"Failed to fetch Spotify {kind}: {e}") from e

    m = re.search(
        r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
        html,
        re.S,
    )
    if not m:
        raise RuntimeError(
            "Could not read Spotify playlist data (is the playlist public?)."
        )

    data = json.loads(m.group(1))
    entity = (
        data.get("props", {})
        .get("pageProps", {})
        .get("state", {})
        .get("data", {})
        .get("entity", {})
    )
    if not entity:
        raise RuntimeError("Spotify embed returned empty entity (may be private).")

    name = entity.get("name") or entity.get("title") or f"Spotify {kind}"
    tracks = []

    if kind == "track":
        artists = ", ".join(
            a.get("name", "") for a in entity.get("artists", []) if a.get("name")
        )
        title = entity.get("name") or entity.get("title") or ""
        q = f"{artists} - {title} audio".strip(" -")
        tracks.append(
            {
                "title": title,
                "artist": artists,
                "query": q,
                "url": None,
                "duration": (entity.get("duration") or 0) / 1000.0,
            }
        )
    else:
        for item in entity.get("trackList", []):
            title = item.get("title") or ""
            artist = (item.get("subtitle") or "").replace("\xa0", " ").strip()
            if not title:
                continue
            q = f"{artist} - {title} audio" if artist else f"{title} audio"
            tracks.append(
                {
                    "title": title,
                    "artist": artist,
                    "query": q,
                    "url": None,
                    "duration": (item.get("duration") or 0) / 1000.0,
                }
            )

    if not tracks:
        raise RuntimeError(f"No tracks found in Spotify {kind} '{name}'.")
    return name, tracks


def is_url(text):
    return bool(re.match(r"^https?://", text.strip(), re.I))


def ytdlp_base_cmd(fast_client=True):
    ytdlp = YTDLP_BIN if os.path.exists(YTDLP_BIN) else "yt-dlp"
    cmd = [ytdlp, "--no-warnings", "--quiet"]
    if fast_client:
        cmd += ["--extractor-args", "youtube:player_client=visionos"]
    else:
        cmd += ["--js-runtimes", "quickjs"]
    return cmd


def cache_key_for(track):
    raw = (track.get("url") or track.get("query") or track.get("title") or "").lower().strip()
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def find_cached_file(key):
    if not CACHE_DIR.exists():
        return None
    for p in CACHE_DIR.glob(f"{key}.*"):
        if p.is_file() and not p.name.endswith(".part") and p.stat().st_size > 1024:
            return str(p)
    return None


def search_queries_for(track):
    """Build ordered fallback YouTube search queries for a track."""
    queries = []
    primary = (track.get("query") or "").strip()
    if primary:
        queries.append(primary)
    title = (track.get("title") or "").strip()
    artist = (track.get("artist") or "").strip()
    if not title and " - " in primary:
        raw_artist, raw_title = primary.split(" - ", 1)
        artist = raw_artist.strip()
        title = re.sub(r"\s+audio$", "", raw_title.strip(), flags=re.I).strip()
    if title and artist:
        first_artist = re.split(r"[,&]|\bfeat\.?\b|\bft\.?\b", artist, maxsplit=1, flags=re.I)[0].strip()
        if first_artist:
            q2 = f"{first_artist} - {title}"
            if q2 not in queries:
                queries.append(q2)
    no_audio = re.sub(r"\s+audio$", "", primary, flags=re.I).strip()
    if no_audio and no_audio not in queries:
        queries.append(no_audio)
    if title and title not in queries:
        queries.append(title)
    return queries or [primary or title]


class ResolveCancelled(Exception):
    pass


def _kill_proc_group(proc):
    if proc is None or proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass


def _run_ytdlp(cmd, timeout=90, cancel_event=None, proc_hook=None):
    if cancel_event and cancel_event.is_set():
        raise ResolveCancelled()
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    if proc_hook:
        proc_hook(proc)
    try:
        if cancel_event and cancel_event.is_set():
            _kill_proc_group(proc)
            proc.wait(timeout=2)
            raise ResolveCancelled()
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_proc_group(proc)
        try:
            proc.communicate(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
        raise
    finally:
        if proc_hook:
            proc_hook(None)
    if cancel_event and cancel_event.is_set():
        raise ResolveCancelled()
    return proc.returncode, stdout, stderr


VISIONOS_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_7_3) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/26.0 Safari/605.1.15"
)
_VISITOR_DATA = ""


def _extract_yt_id(url):
    m = re.search(r"(?:v=|youtu\.be/|/shorts/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else None


def _innertube_search_vid(query, cancel_event=None):
    global _VISITOR_DATA
    if cancel_event and cancel_event.is_set():
        raise ResolveCancelled()
    req = urllib.request.Request(
        "https://www.youtube.com/youtubei/v1/search?prettyPrint=false",
        data=json.dumps(
            {
                "context": {
                    "client": {
                        "clientName": "WEB",
                        "clientVersion": "2.20250101.00.00",
                    }
                },
                "query": query,
            }
        ).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(req, timeout=8) as r:
        data = r.read().decode("utf-8", errors="replace")
    vd_m = re.search(r'"visitorData":"([^"]+)"', data)
    if vd_m:
        _VISITOR_DATA = vd_m.group(1)
    vid_m = re.search(r'"videoId":"([A-Za-z0-9_-]{11})"', data)
    return vid_m.group(1) if vid_m else None


def _innertube_resolve_audio(track, cancel_event=None):
    """Fast (~1-2.3s) pure-Python YouTube audio-only HLS resolver via VISIONOS InnerTube."""
    global _VISITOR_DATA
    if cancel_event and cancel_event.is_set():
        raise ResolveCancelled()

    url = track.get("url")
    vid = None
    if url:
        vid = _extract_yt_id(url)
        if not vid:
            return None  # Non-YouTube URL -> let yt-dlp handle it
    else:
        for q in search_queries_for(track):
            vid = _innertube_search_vid(q, cancel_event=cancel_event)
            if vid:
                break
        if not vid:
            return None

    if not _VISITOR_DATA:
        # Fetch a lightweight visitorData once if we came in with a direct video URL
        _innertube_search_vid(vid, cancel_event=cancel_event)

    if cancel_event and cancel_event.is_set():
        raise ResolveCancelled()

    client = {
        "clientName": "VISIONOS",
        "clientVersion": "1.02",
        "deviceMake": "Apple",
        "deviceModel": "RealityDevice17,1",
        "userAgent": VISIONOS_UA,
        "osName": "visionOS",
        "osVersion": "26.5.23O471",
    }
    headers = {
        "Content-Type": "application/json",
        "User-Agent": VISIONOS_UA,
        "X-YouTube-Client-Name": "101",
        "X-YouTube-Client-Version": "1.02",
    }
    if _VISITOR_DATA:
        client["visitorData"] = _VISITOR_DATA
        headers["X-Goog-Visitor-Id"] = _VISITOR_DATA

    p_req = urllib.request.Request(
        "https://www.youtube.com/youtubei/v1/player?prettyPrint=false",
        data=json.dumps(
            {
                "context": {"client": client},
                "videoId": vid,
                "contentCheckOk": True,
                "racyCheckOk": True,
            }
        ).encode("utf-8"),
        headers=headers,
    )
    with urllib.request.urlopen(p_req, timeout=8) as r:
        p = json.loads(r.read().decode("utf-8", errors="replace"))

    if p.get("playabilityStatus", {}).get("status") != "OK":
        return None
    hls = p.get("streamingData", {}).get("hlsManifestUrl")
    if not hls:
        return None

    if cancel_event and cancel_event.is_set():
        raise ResolveCancelled()

    with urllib.request.urlopen(
        urllib.request.Request(hls, headers={"User-Agent": VISIONOS_UA}), timeout=8
    ) as hr:
        m3u8 = hr.read().decode("utf-8", errors="replace")

    audio_uris = []
    for line in m3u8.splitlines():
        if line.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in line:
            um = re.search(r'URI="([^"]+)"', line)
            if um:
                audio_uris.append(um.group(1))
    if not audio_uris:
        return None

    yt_title = p.get("videoDetails", {}).get("title") or ""
    display_title = track.get("title") or yt_title
    return audio_uris[-1], display_title, False


def starter_meta_path(sp_id):
    return STARTER_DIR / f"{sp_id}.json"


def _update_starter_tracks(sp_id, source_name, tracks):
    """Refresh cached starter tracklist metadata without redownloading starter audio."""
    mp = starter_meta_path(sp_id)
    if not mp.exists():
        return
    try:
        meta = json.loads(mp.read_text(encoding="utf-8"))
        meta["source_name"] = source_name
        meta["fetched_at"] = time.time()
        meta["tracks"] = [
            {
                "title": t.get("title") or "",
                "artist": t.get("artist") or "",
                "query": t.get("query") or "",
                "url": t.get("url"),
                "duration": t.get("duration") or 0,
            }
            for t in tracks
        ]
        tmp = mp.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(meta), encoding="utf-8")
        os.replace(str(tmp), str(mp))
    except Exception:
        pass


def save_last_source(target, source_name, shuffle=False, cache=False):
    """Persist last loaded playlist target so `spotplay reload` works even after stop."""
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        tmp = LAST_SOURCE_FILE.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(
                {
                    "target": target,
                    "source_name": source_name or "",
                    "shuffle": bool(shuffle),
                    "cache": bool(cache),
                }
            ),
            encoding="utf-8",
        )
        os.replace(str(tmp), str(LAST_SOURCE_FILE))
    except OSError:
        pass


def load_last_source():
    """Return last saved playlist dict, or infer it from running daemon + starter cache."""
    if LAST_SOURCE_FILE.exists():
        try:
            data = json.loads(LAST_SOURCE_FILE.read_text(encoding="utf-8"))
            if data.get("target"):
                return data
        except Exception:
            pass
    if daemon_running():
        try:
            now = send_daemon({"action": "now"}, timeout=3.0)
            src = (now.get("source") or "").strip()
            if src and STARTER_DIR.exists():
                for mp in STARTER_DIR.glob("*.json"):
                    try:
                        meta = json.loads(mp.read_text(encoding="utf-8"))
                    except Exception:
                        continue
                    if (meta.get("source_name") or "").strip() == src:
                        kind = meta.get("kind") or "playlist"
                        return {
                            "target": f"https://open.spotify.com/{kind}/{mp.stem}",
                            "source_name": src,
                            "shuffle": True,
                            "cache": bool(now.get("cached")),
                        }
        except Exception:
            pass
    return None


def starter_load(sp_id):
    """Return (source_name, starter_track, rest_tracks, meta) if a valid 1-song starter exists."""
    mp = starter_meta_path(sp_id)
    if not mp.exists():
        return None
    try:
        meta = json.loads(mp.read_text(encoding="utf-8"))
        sf = meta.get("starter_file") or ""
        if not sf or not os.path.isfile(sf) or os.path.getsize(sf) < 1024:
            return None
        starter = dict(meta["starter_track"])
        starter["local_file"] = sf
        tracks = [dict(t) for t in meta.get("tracks") or []]
        rest = [
            t
            for t in tracks
            if (t.get("title"), t.get("artist"))
            != (starter.get("title"), starter.get("artist"))
        ]
        return meta.get("source_name") or "", starter, rest, meta
    except Exception:
        return None


def _save_starter_track(sp_id, kind, source_name, tracks, pick_track):
    """Download strictly 1 starter audio file (~3 MB) for instant future startup."""
    STARTER_DIR.mkdir(parents=True, exist_ok=True)
    tmp_prefix = f"{sp_id}.new"
    out_tmpl = str(STARTER_DIR / f"{tmp_prefix}.%(ext)s")
    fmt = "bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio"
    targets = (
        [pick_track["url"]]
        if pick_track.get("url")
        else [f"ytsearch1:{q}" for q in search_queries_for(pick_track)]
    )
    new_file = None
    for target in targets:
        for fast in (True, False):
            cmd = ytdlp_base_cmd(fast_client=fast) + [
                "--no-playlist",
                "-f",
                fmt,
                "-o",
                out_tmpl,
                target,
            ]
            rc, stdout, _stderr = _run_ytdlp(cmd, timeout=90)
            for p in STARTER_DIR.glob(f"{tmp_prefix}.*"):
                if p.is_file() and not p.name.endswith(".part") and p.stat().st_size > 1024:
                    new_file = p
                    break
            if new_file:
                break
            if rc == 0 and not stdout.strip():
                break
        if new_file:
            break
    if not new_file:
        return

    final_path = STARTER_DIR / f"{sp_id}{new_file.suffix}"
    # Remove any old starter audio files for this playlist so disk stays at 1 song (~3 MB)
    for old in STARTER_DIR.glob(f"{sp_id}.*"):
        if old.is_file() and old.suffix != ".json" and old != new_file and old != final_path:
            old.unlink(missing_ok=True)
    os.replace(str(new_file), str(final_path))
    meta = {
        "source_name": source_name,
        "kind": kind,
        "fetched_at": time.time(),
        "starter_at": time.time(),
        "starter_track": {
            "title": pick_track.get("title") or "",
            "artist": pick_track.get("artist") or "",
            "query": pick_track.get("query") or "",
            "url": pick_track.get("url"),
            "duration": pick_track.get("duration") or 0,
        },
        "starter_file": str(final_path),
        "tracks": [
            {
                "title": t.get("title") or "",
                "artist": t.get("artist") or "",
                "query": t.get("query") or "",
                "url": t.get("url"),
                "duration": t.get("duration") or 0,
            }
            for t in tracks
        ],
    }
    starter_meta_path(sp_id).write_text(json.dumps(meta), encoding="utf-8")


def _ensure_starter_bg(sp_id, kind, source_name, tracks, used_starter=False):
    """Ensure 1 starter song exists on disk; rotate/refresh at most once per 24h."""
    try:
        mp = starter_meta_path(sp_id)
        now = time.time()
        meta = None
        if mp.exists():
            try:
                meta = json.loads(mp.read_text(encoding="utf-8"))
            except Exception:
                meta = None
        has_file = (
            meta
            and meta.get("starter_file")
            and os.path.isfile(meta["starter_file"])
            and os.path.getsize(meta["starter_file"]) > 1024
        )
        # Refresh tracklist if > 6h old
        if used_starter and kind in ("playlist", "album") and (
            not meta or now - meta.get("fetched_at", 0) > 6 * 3600
        ):
            try:
                source_name, tracks = fetch_spotify_tracks(kind, sp_id)
                if meta:
                    meta["source_name"] = source_name
                    meta["tracks"] = tracks
                    meta["fetched_at"] = now
                    mp.write_text(json.dumps(meta), encoding="utf-8")
            except Exception:
                pass
        # Download 1 starter song if missing or older than 24h
        if not has_file or (now - meta.get("starter_at", 0) > 24 * 3600):
            candidates = [t for t in tracks if t.get("title")]
            if not candidates:
                return
            cur_title = (meta or {}).get("starter_track", {}).get("title")
            others = [t for t in candidates if t.get("title") != cur_title]
            pick = random.choice(others or candidates)
            _save_starter_track(sp_id, kind, source_name, tracks, pick)
    except Exception:
        pass


def resolve_audio(track, use_cache=False, cancel_event=None, proc_hook=None):
    """Resolve a track dict to a playable local file path or direct audio stream URL."""
    local_file = track.get("local_file")
    if local_file and os.path.isfile(local_file) and os.path.getsize(local_file) > 1024:
        return local_file, track.get("title") or Path(local_file).stem, True

    key = cache_key_for(track)
    cached = find_cached_file(key)
    if cached:
        return cached, track.get("title") or Path(cached).stem, True

    if not use_cache:
        try:
            fast_res = _innertube_resolve_audio(track, cancel_event=cancel_event)
            if fast_res:
                return fast_res
        except ResolveCancelled:
            raise
        except Exception:
            pass  # Fall back to yt-dlp

    targets = [track["url"]] if track.get("url") else [f"ytsearch1:{q}" for q in search_queries_for(track)]
    fmt = "bestaudio[ext=webm]/bestaudio[ext=m4a]/bestaudio"

    if use_cache:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        out_tmpl = str(CACHE_DIR / f"{key}.%(ext)s")
        last_err = ""
        for target in targets:
            for fast in (True, False):
                cmd = ytdlp_base_cmd(fast_client=fast) + [
                    "--no-playlist",
                    "-f",
                    fmt,
                    "-o",
                    out_tmpl,
                    "--print",
                    "title",
                    "--no-simulate",
                    target,
                ]
                rc, stdout, stderr = _run_ytdlp(
                    cmd, timeout=90, cancel_event=cancel_event, proc_hook=proc_hook
                )
                cached = find_cached_file(key)
                if cached:
                    title = (stdout.strip().splitlines() or [track.get("title") or ""])[0]
                    return cached, track.get("title") or title, True
                last_err = stderr.strip() or "no results"
                if rc == 0 and not stdout.strip():
                    break  # 0 search results; try next fallback query
        raise RuntimeError(f"yt-dlp cache download failed: {last_err}")

    last_err = ""
    for target in targets:
        for fast in (True, False):
            cmd = ytdlp_base_cmd(fast_client=fast) + [
                "--no-playlist",
                "-f",
                fmt,
                "--print",
                "%(title)s\t%(duration)s\t%(url)s",
                target,
            ]
            rc, stdout, stderr = _run_ytdlp(
                cmd, timeout=90, cancel_event=cancel_event, proc_hook=proc_hook
            )
            if rc == 0 and stdout.strip():
                line = stdout.strip().splitlines()[0]
                parts = line.split("\t")
                if len(parts) >= 3:
                    yt_title, _, stream_url = parts[0], parts[1], parts[2]
                    display_title = track.get("title") or yt_title
                    return stream_url, display_title, False
                last_err = f"Unexpected yt-dlp output: {line}"
            elif rc == 0:
                last_err = f"no YouTube results for '{target}'"
                break  # 0 search results; try next fallback query
            else:
                last_err = stderr.strip() or f"exit {rc}"
    raise RuntimeError(
        f"yt-dlp failed for '{track.get('query') or targets[0]}': {last_err}"
    )


def ytdlp_search(query, count=5):
    cmd = ytdlp_base_cmd() + [
        "--flat-playlist",
        "--print",
        "%(id)s\t%(duration)s\t%(uploader)s\t%(title)s",
        f"ytsearch{count}:{query}",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if res.returncode != 0:
        raise RuntimeError(f"Search failed: {res.stderr.strip()}")
    results = []
    for line in res.stdout.strip().splitlines():
        parts = line.split("\t", 3)
        if len(parts) < 4:
            continue
        vid, dur, uploader, title = parts
        try:
            dur_f = float(dur) if dur and dur != "NA" else 0.0
        except ValueError:
            dur_f = 0.0
        results.append(
            {
                "id": vid,
                "title": title,
                "artist": uploader if uploader != "NA" else "",
                "duration": dur_f,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "query": f"{uploader} - {title}",
            }
        )
    return results


def ytdlp_playlist(url):
    cmd = ytdlp_base_cmd() + [
        "--flat-playlist",
        "--print",
        "%(id)s\t%(duration)s\t%(uploader)s\t%(title)s",
        url,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    if res.returncode != 0:
        raise RuntimeError(f"Playlist fetch failed: {res.stderr.strip()}")
    tracks = []
    for line in res.stdout.strip().splitlines():
        parts = line.split("\t", 3)
        if len(parts) < 4:
            continue
        vid, dur, uploader, title = parts
        if not vid or title in ("[Private video]", "[Deleted video]"):
            continue
        try:
            dur_f = float(dur) if dur and dur != "NA" else 0.0
        except ValueError:
            dur_f = 0.0
        tracks.append(
            {
                "title": title,
                "artist": uploader if uploader != "NA" else "",
                "duration": dur_f,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "query": title,
            }
        )
    return tracks


# ---------------------------------------------------------------------------
# Background Daemon (manages single mpv instance + queue + pre-resolve)
# ---------------------------------------------------------------------------


class SpotplayDaemon:
    def __init__(self):
        self.mpv_proc = None
        self.mpv_sock = None
        self.mpv_lock = threading.Lock()
        self.state_lock = threading.Lock()
        self.req_id = 0
        self.pending = {}
        self.queue = []
        self.index = -1
        self.source_name = ""
        self.use_cache = False
        self.running = True
        self.prefetched = {}  # index -> (media_url, title, is_cached)
        self.inflight = {}  # index -> (Event, box)
        self.loading_seq = 0
        self.retried_seq = set()
        self.active_cancel = None
        self.active_procs = set()
        self.mpv_appended_idx = None
        self.current_cached = False
        self._restarting_mpv = False
        self._lock_fd = None

    def log(self, msg):
        try:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write(f"[{time.strftime('%H:%M:%S')}] {msg}\n")
        except OSError:
            pass

    def start_mpv(self):
        if os.path.exists(MPV_SOCK):
            try:
                os.unlink(MPV_SOCK)
            except OSError:
                pass
        cfg = _load_spotplay_config()
        af = cfg.get("audio_filter", DEFAULT_AUDIO_FILTER)
        cmd = [
            MPV_BIN,
            "--no-video",
            "--idle=yes",
            "--no-terminal",
            "--no-config",
            "--load-scripts=no",
            "--osc=no",
            "--osd-level=0",
            "--audio-display=no",
            "--ytdl=no",
            "--cache=yes",
            "--prefetch-playlist=yes",
            "--demuxer-max-bytes=2MiB",
            "--demuxer-max-back-bytes=512KiB",
            f"--input-ipc-server={MPV_SOCK}",
        ]
        if af:
            cmd.append(f"--af={af}")
        env = os.environ.copy()
        env["MALLOC_ARENA_MAX"] = "2"
        env["MALLOC_TRIM_THRESHOLD_"] = "131072"
        self.mpv_proc = subprocess.Popen(
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(50):
            if os.path.exists(MPV_SOCK):
                try:
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.connect(MPV_SOCK)
                    self.mpv_sock = s
                    break
                except OSError:
                    pass
            time.sleep(0.05)
        if not self.mpv_sock:
            raise RuntimeError("Failed to connect to mpv IPC socket.")
        t = threading.Thread(target=self._mpv_reader, args=(self.mpv_sock,), daemon=True)
        t.start()

    def _mpv_reader(self, sock):
        buf = b""
        while self.running and self.mpv_sock is sock:
            try:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                buf += chunk
                while b"\n" in buf:
                    line, buf = buf.split(b"\n", 1)
                    if not line.strip():
                        continue
                    try:
                        msg = json.loads(line.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        continue
                    rid = msg.get("request_id")
                    if rid is not None and rid in self.pending:
                        ev, box = self.pending.pop(rid)
                        box["resp"] = msg
                        ev.set()
                    elif msg.get("event") == "end-file":
                        reason = msg.get("reason")
                        if reason == "eof":
                            threading.Thread(
                                target=self._on_track_eof, daemon=True
                            ).start()
                        elif reason == "error":
                            err = msg.get("file_error") or "unknown"
                            threading.Thread(
                                target=self._on_track_error,
                                args=(err,),
                                daemon=True,
                            ).start()
            except OSError:
                break

    def mpv_cmd(self, *args, timeout=3.0):
        with self.mpv_lock:
            if not self.mpv_sock:
                return None
            self.req_id += 1
            rid = self.req_id
            ev = threading.Event()
            box = {}
            self.pending[rid] = (ev, box)
            payload = json.dumps({"command": list(args), "request_id": rid}) + "\n"
            try:
                self.mpv_sock.sendall(payload.encode("utf-8"))
            except OSError:
                self.pending.pop(rid, None)
                return None
        if ev.wait(timeout):
            return box.get("resp")
        self.pending.pop(rid, None)
        return None

    def mpv_prop(self, name):
        r = self.mpv_cmd("get_property", name)
        if r and r.get("error") == "success":
            return r.get("data")
        return None

    def _trim_mpv_playlist(self):
        """Remove already-played entries so mpv's internal playlist stays bounded."""
        pos = self.mpv_prop("playlist-pos")
        while isinstance(pos, int) and pos > 0:
            self.mpv_cmd("playlist-remove", 0)
            pos -= 1

    def _mpv_rss_mb(self):
        """Return current mpv resident set size in MiB, or 0.0 if unavailable."""
        proc = self.mpv_proc
        if proc is None or proc.poll() is not None:
            return 0.0
        try:
            with open(f"/proc/{proc.pid}/status", "r", encoding="utf-8") as f:
                for line in f:
                    if line.startswith("VmRSS:"):
                        return int(line.split()[1]) / 1024.0
        except (OSError, ValueError, IndexError):
            pass
        return 0.0

    def _mpv_needs_recycle(self):
        """Return True if mpv RSS exceeds configured limit."""
        try:
            limit = float(
                _load_spotplay_config().get("mpv_max_rss_mb", DEFAULT_MPV_MAX_RSS_MB)
            )
        except (TypeError, ValueError):
            limit = float(DEFAULT_MPV_MAX_RSS_MB)
        return limit > 0 and self._mpv_rss_mb() > limit

    def _restart_mpv(self):
        """Restart mpv cleanly between tracks to reclaim long-session heap/arena growth."""
        rss = self._mpv_rss_mb()
        vol = self.mpv_prop("volume")
        self.log(f"recycling mpv (RSS {rss:.1f} MiB)")
        self._restarting_mpv = True
        try:
            with self.mpv_lock:
                old_sock = self.mpv_sock
                self.mpv_sock = None
                for _rid, (ev, box) in list(self.pending.items()):
                    box["resp"] = None
                    ev.set()
                self.pending.clear()
                if old_sock is not None:
                    try:
                        old_sock.close()
                    except OSError:
                        pass
            old_proc = self.mpv_proc
            self.mpv_proc = None
            if old_proc is not None and old_proc.poll() is None:
                old_proc.terminate()
                try:
                    old_proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    old_proc.kill()
                    try:
                        old_proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
            with self.state_lock:
                self.mpv_appended_idx = None
            self.start_mpv()
            if vol is not None:
                self.mpv_cmd("set_property", "volume", vol)
        finally:
            self._restarting_mpv = False

    def _on_track_eof(self):
        with self.state_lock:
            if not self.queue or self.index + 1 >= len(self.queue):
                return
            next_idx = self.index + 1
            if self.mpv_appended_idx == next_idx:
                # mpv already transitioned gaplessly to the pre-buffered next track
                self.index = next_idx
                self.mpv_appended_idx = None
                self.loading_seq += 1
                seq = self.loading_seq
                cached_res = self.prefetched.pop(next_idx, None)
                self.current_cached = bool(cached_res[2]) if cached_res else False
                total = len(self.queue)
                should_prefetch = next_idx + 1 < total
                gapless = True
            else:
                gapless = False
        if gapless:
            self._trim_mpv_playlist()
            if should_prefetch:
                threading.Thread(
                    target=self._prefetch, args=(next_idx + 1, seq), daemon=True
                ).start()
            return
        self._play_index(next_idx)

    def _on_track_error(self, file_error):
        with self.state_lock:
            idx = self.index
            seq = self.loading_seq
            if idx < 0 or idx >= len(self.queue):
                return
            already_retried = seq in self.retried_seq
            if not already_retried:
                self.retried_seq.add(seq)
            next_idx = idx + 1 if idx + 1 < len(self.queue) else -1
        self.log(f"mpv playback error on track {idx} ({file_error})")
        if not already_retried:
            self.log(f"retrying fresh resolve for track {idx}")
            res = self._play_index(idx, force_fresh=True)
            if res.get("ok"):
                return
        if next_idx >= 0:
            self.log(f"skipping to track {next_idx}")
            self._play_index(next_idx)

    def _cancel_active_resolves_locked(self):
        """Must be called with self.state_lock held."""
        if self.active_cancel is not None:
            self.active_cancel.set()
        for proc in list(self.active_procs):
            _kill_proc_group(proc)

    def _track_proc(self, proc):
        with self.state_lock:
            if proc is not None:
                self.active_procs.add(proc)
            else:
                self.active_procs = {p for p in self.active_procs if p.poll() is None}

    def _prefetch(self, idx, seq):
        with self.state_lock:
            if (
                idx < 0
                or idx >= len(self.queue)
                or idx in self.prefetched
                or idx in self.inflight
            ):
                return
            track = dict(self.queue[idx])
            use_cache = self.use_cache
            ev = threading.Event()
            box = {}
            self.inflight[idx] = (ev, box)
        try:
            resolved = resolve_audio(track, use_cache=use_cache)
            box["result"] = resolved
            should_append = False
            needs_recycle = self._mpv_needs_recycle()
            with self.state_lock:
                if self.loading_seq == seq:
                    self.prefetched[idx] = resolved
                    if (
                        not needs_recycle
                        and idx == self.index + 1
                        and self.mpv_appended_idx is None
                    ):
                        self.mpv_appended_idx = idx
                        should_append = True
            if should_append:
                self.mpv_cmd("loadfile", resolved[0], "append")
        except Exception as e:
            box["error"] = e
            self.log(f"prefetch {idx} failed: {e}")
        finally:
            ev.set()
            with self.state_lock:
                if self.inflight.get(idx) == (ev, box):
                    self.inflight.pop(idx, None)

    def _play_index(self, idx=None, delta=None, force_fresh=False, debounce=0.0):
        with self.state_lock:
            if not self.queue:
                return {"ok": False, "error": "Queue is empty"}
            prev_idx = self.index
            if delta is not None:
                base = self.index if self.index >= 0 else 0
                idx = (base + delta) % len(self.queue)
            if idx is None or idx < 0 or idx >= len(self.queue):
                return {"ok": False, "error": "Queue index out of range"}
            self.index = idx
            self.loading_seq += 1
            seq = self.loading_seq
            self._cancel_active_resolves_locked()
            cancel_ev = threading.Event()
            self.active_cancel = cancel_ev
            track = dict(self.queue[idx])
            use_mpv_next = (not force_fresh) and (self.mpv_appended_idx == idx)
            self.mpv_appended_idx = None
            cached_res = None if force_fresh else self.prefetched.pop(idx, None)
            inflight_entry = None if force_fresh else self.inflight.get(idx)
            use_cache = self.use_cache

        if use_mpv_next:
            with self.state_lock:
                if cached_res and cached_res[1] and not self.queue[idx].get("title"):
                    self.queue[idx]["title"] = cached_res[1]
                self.current_cached = bool(cached_res[2]) if cached_res else False
                track_snapshot = dict(self.queue[idx])
                total = len(self.queue)
            self.mpv_cmd("playlist-next", "force")
            self._trim_mpv_playlist()
            self.mpv_cmd("set_property", "pause", False)
            if idx + 1 < total:
                threading.Thread(
                    target=self._prefetch, args=(idx + 1, seq), daemon=True
                ).start()
            return {
                "ok": True,
                "track": track_snapshot,
                "index": idx,
                "total": total,
                "cached": self.current_cached,
            }

        if cached_res:
            media_url, title, is_cached = cached_res
        else:
            if debounce > 0 and not inflight_entry:
                if cancel_ev.wait(timeout=debounce):
                    return {"ok": True, "superseded": True}
            if inflight_entry:
                ev, box = inflight_entry
                while not ev.wait(timeout=0.05):
                    if cancel_ev.is_set():
                        return {"ok": True, "superseded": True}
                with self.state_lock:
                    if self.loading_seq != seq:
                        return {"ok": True, "superseded": True}
                if "result" in box:
                    media_url, title, is_cached = box["result"]
                    with self.state_lock:
                        self.prefetched.pop(idx, None)
                else:
                    try:
                        media_url, title, is_cached = resolve_audio(
                            track,
                            use_cache=use_cache,
                            cancel_event=cancel_ev,
                            proc_hook=self._track_proc,
                        )
                    except ResolveCancelled:
                        return {"ok": True, "superseded": True}
                    except Exception as e:
                        with self.state_lock:
                            if self.loading_seq == seq:
                                self.index = prev_idx
                        self.log(f"resolve failed for {idx}: {e}")
                        return {"ok": False, "error": str(e)}
            else:
                try:
                    media_url, title, is_cached = resolve_audio(
                        track,
                        use_cache=use_cache,
                        cancel_event=cancel_ev,
                        proc_hook=self._track_proc,
                    )
                except ResolveCancelled:
                    return {"ok": True, "superseded": True}
                except Exception as e:
                    with self.state_lock:
                        if self.loading_seq == seq:
                            self.index = prev_idx
                    self.log(f"resolve failed for {idx}: {e}")
                    return {"ok": False, "error": str(e)}

        with self.state_lock:
            if self.loading_seq != seq:
                return {"ok": True, "superseded": True}
            if title and not self.queue[idx].get("title"):
                self.queue[idx]["title"] = title
            self.current_cached = is_cached
            track_snapshot = dict(self.queue[idx])
            total = len(self.queue)

        if self._mpv_needs_recycle():
            self._restart_mpv()

        self.mpv_cmd("loadfile", media_url, "replace")
        self.mpv_cmd("set_property", "pause", False)

        # Pre-resolve next track in background for gapless transitions
        if idx + 1 < total:
            threading.Thread(
                target=self._prefetch, args=(idx + 1, seq), daemon=True
            ).start()

        return {
            "ok": True,
            "track": track_snapshot,
            "index": idx,
            "total": total,
            "cached": is_cached,
        }

    def handle_request(self, req):
        action = req.get("action")
        if action == "ping":
            return {"ok": self.running}

        if action == "load":
            tracks = req.get("tracks") or []
            if not tracks:
                return {"ok": False, "error": "Empty track list"}
            if req.get("shuffle"):
                if req.get("pin_first") and len(tracks) > 1:
                    rest = tracks[1:]
                    random.shuffle(rest)
                    tracks = [tracks[0]] + rest
                else:
                    random.shuffle(tracks)
            with self.state_lock:
                self.queue = tracks
                self.source_name = req.get("source_name") or ""
                self.use_cache = bool(req.get("cache"))
                self.prefetched.clear()
                self.inflight.clear()
                self.retried_seq.clear()
                self.mpv_appended_idx = None
            res = self._play_index(0)
            starter_id = req.get("starter_id")
            if starter_id and res.get("ok"):
                threading.Thread(
                    target=_ensure_starter_bg,
                    args=(
                        starter_id,
                        req.get("starter_kind") or "playlist",
                        req.get("source_name") or "",
                        list(tracks),
                        bool(req.get("used_starter")),
                    ),
                    daemon=True,
                ).start()
            return res

        if action == "append":
            tracks = req.get("tracks") or []
            with self.state_lock:
                self.queue.extend(tracks)
                total = len(self.queue)
            return {"ok": True, "total": total}

        if action == "next":
            return self._play_index(delta=1, debounce=0.3)

        if action == "prev":
            return self._play_index(delta=-1, debounce=0.3)

        if action == "pause":
            self.mpv_cmd("set_property", "pause", True)
            return {"ok": True, "paused": True}

        if action == "resume":
            self.mpv_cmd("set_property", "pause", False)
            return {"ok": True, "paused": False}

        if action == "toggle":
            cur = bool(self.mpv_prop("pause"))
            self.mpv_cmd("set_property", "pause", not cur)
            return {"ok": True, "paused": not cur}

        if action == "vol":
            val = req.get("value")
            if isinstance(val, str) and (val.startswith("+") or val.startswith("-")):
                cur = self.mpv_prop("volume") or 100
                new_vol = max(0, min(130, int(round(cur + float(val)))))
            else:
                new_vol = max(0, min(130, int(round(float(val)))))
            self.mpv_cmd("set_property", "volume", new_vol)
            return {"ok": True, "volume": new_vol}

        if action == "seek":
            val = str(req.get("value"))
            if val.startswith("+") or val.startswith("-"):
                self.mpv_cmd("seek", float(val), "relative")
            else:
                self.mpv_cmd("seek", float(val), "absolute")
            return {"ok": True, "time_pos": self.mpv_prop("time-pos")}

        if action == "now":
            with self.state_lock:
                track = (
                    self.queue[self.index]
                    if 0 <= self.index < len(self.queue)
                    else None
                )
                idx = self.index
                total = len(self.queue)
                src = self.source_name
                is_cached = self.current_cached
            return {
                "ok": True,
                "track": track,
                "index": idx,
                "total": total,
                "source": src,
                "cached": is_cached,
                "paused": bool(self.mpv_prop("pause")),
                "time_pos": self.mpv_prop("time-pos"),
                "duration": self.mpv_prop("duration"),
                "volume": self.mpv_prop("volume"),
                "mpv_pid": self.mpv_proc.pid if self.mpv_proc else None,
                "daemon_pid": os.getpid(),
            }

        if action == "queue":
            with self.state_lock:
                return {
                    "ok": True,
                    "source": self.source_name,
                    "index": self.index,
                    "total": len(self.queue),
                    "tracks": self.queue,
                }

        if action == "stop":
            self.running = False
            with self.state_lock:
                self._cancel_active_resolves_locked()
            return {"ok": True, "stopped": True}

        return {"ok": False, "error": f"Unknown action: {action}"}

    def _handle_conn(self, conn):
        with conn:
            conn.settimeout(5.0)
            raw = b""
            try:
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    raw += chunk
                    if b"\n" in raw:
                        break
            except OSError:
                return
            try:
                req = json.loads(raw.decode("utf-8").strip())
                resp = self.handle_request(req)
            except Exception as e:
                resp = {"ok": False, "error": str(e)}
            try:
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
            except OSError:
                pass

    def serve(self):
        self._lock_fd = open(LOCK_FILE, "w", encoding="utf-8")
        try:
            fcntl.flock(self._lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._lock_fd.close()
            return
        self._lock_fd.write(f"{os.getpid()}\n")
        self._lock_fd.flush()

        self.start_mpv()
        if os.path.exists(CTL_SOCK):
            try:
                os.unlink(CTL_SOCK)
            except OSError:
                pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(CTL_SOCK)
        srv.listen(16)
        srv.settimeout(0.5)

        def _stop_sig(_sig, _frame):
            self.running = False

        signal.signal(signal.SIGTERM, _stop_sig)
        signal.signal(signal.SIGINT, _stop_sig)

        try:
            while self.running:
                if not self._restarting_mpv and self.mpv_proc and self.mpv_proc.poll() is not None:
                    break
                try:
                    conn, _ = srv.accept()
                except socket.timeout:
                    continue
                threading.Thread(
                    target=self._handle_conn, args=(conn,), daemon=True
                ).start()
        finally:
            try:
                self.mpv_cmd("quit")
            except Exception:
                pass
            if self.mpv_proc and self.mpv_proc.poll() is None:
                self.mpv_proc.terminate()
                try:
                    self.mpv_proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.mpv_proc.kill()
            srv.close()
            for p in (CTL_SOCK, MPV_SOCK):
                if os.path.exists(p):
                    try:
                        os.unlink(p)
                    except OSError:
                        pass
            if self._lock_fd:
                try:
                    fcntl.flock(self._lock_fd.fileno(), fcntl.LOCK_UN)
                    self._lock_fd.close()
                except OSError:
                    pass


# ---------------------------------------------------------------------------
# Client helpers
# ---------------------------------------------------------------------------


def send_daemon(req, timeout=95.0):
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(CTL_SOCK)
    with s:
        s.sendall((json.dumps(req) + "\n").encode("utf-8"))
        s.shutdown(socket.SHUT_WR)
        buf = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
    return json.loads(buf.decode("utf-8").strip())


def ensure_daemon():
    if os.path.exists(CTL_SOCK):
        try:
            r = send_daemon({"action": "ping"}, timeout=1.5)
            if r.get("ok"):
                return
        except OSError:
            pass
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "_daemon"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    for _ in range(60):
        if os.path.exists(CTL_SOCK):
            try:
                r = send_daemon({"action": "ping"}, timeout=1.0)
                if r.get("ok"):
                    return
            except OSError:
                pass
        time.sleep(0.05)
    # If a previous daemon was still shutting down, retry spawning once
    subprocess.Popen(
        [sys.executable, os.path.abspath(__file__), "_daemon"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    for _ in range(60):
        if os.path.exists(CTL_SOCK):
            try:
                r = send_daemon({"action": "ping"}, timeout=1.0)
                if r.get("ok"):
                    return
            except OSError:
                pass
        time.sleep(0.05)
    raise RuntimeError("Failed to start spotplay daemon.")


def daemon_running():
    if not os.path.exists(CTL_SOCK):
        return False
    try:
        return bool(send_daemon({"action": "ping"}, timeout=1.0).get("ok"))
    except OSError:
        return False


def print_playing(resp, source_name=""):
    if not resp.get("ok"):
        print(f"Error: {resp.get('error')}", file=sys.stderr)
        sys.exit(1)
    if resp.get("superseded"):
        return
    t = resp.get("track") or {}
    title = t.get("title") or "Unknown"
    artist = t.get("artist") or ""
    label = f"{artist} — {title}" if artist else title
    idx = resp.get("index", 0) + 1
    total = resp.get("total", 1)
    tag = " [cached]" if resp.get("cached") else ""
    prefix = f"[{source_name}] " if source_name else ""
    print(f"Playing ({idx}/{total}): {prefix}{label}{tag}")


def cmd_play(args):
    target = " ".join(args.query).strip()
    if not target:
        print("Usage: spotplay play <query | Spotify URL | YouTube URL>", file=sys.stderr)
        sys.exit(1)

    kind, sp_id = parse_spotify_ref(target)
    if kind:
        starter = starter_load(sp_id) if kind in ("playlist", "album") else None
        if starter:
            name, st_track, rest, _meta = starter
            tracks = [st_track] + rest
            ensure_daemon()
            resp = send_daemon(
                {
                    "action": "load",
                    "tracks": tracks,
                    "source_name": name,
                    "shuffle": args.shuffle,
                    "pin_first": True,
                    "cache": args.cache,
                    "starter_id": sp_id,
                    "starter_kind": kind,
                    "used_starter": True,
                }
            )
            if resp.get("ok"):
                save_last_source(target, name, args.shuffle, args.cache)
            print_playing(resp, name)
            return
        daemon_t = threading.Thread(target=ensure_daemon, daemon=True)
        daemon_t.start()
        name, tracks = fetch_spotify_tracks(kind, sp_id)
        daemon_t.join()
        ensure_daemon()
        resp = send_daemon(
            {
                "action": "load",
                "tracks": tracks,
                "source_name": name,
                "shuffle": args.shuffle,
                "cache": args.cache,
                "starter_id": sp_id if kind in ("playlist", "album") else None,
                "starter_kind": kind,
            }
        )
        if resp.get("ok") and kind in ("playlist", "album"):
            save_last_source(target, name, args.shuffle, args.cache)
        print_playing(resp, name)
        return

    if is_url(target) and "list=" in target:
        tracks = ytdlp_playlist(target)
        if not tracks:
            print("No playable tracks found in playlist.", file=sys.stderr)
            sys.exit(1)
        ensure_daemon()
        resp = send_daemon(
            {
                "action": "load",
                "tracks": tracks,
                "source_name": "YouTube Playlist",
                "shuffle": args.shuffle,
                "cache": args.cache,
            }
        )
        if resp.get("ok"):
            save_last_source(target, "YouTube Playlist", args.shuffle, args.cache)
        print_playing(resp, "YouTube Playlist")
        return

    track = (
        {"title": "", "artist": "", "url": target, "query": target}
        if is_url(target)
        else {"title": "", "artist": "", "url": None, "query": f"{target} audio"}
    )
    ensure_daemon()
    resp = send_daemon(
        {
            "action": "load",
            "tracks": [track],
            "source_name": "",
            "shuffle": False,
            "cache": args.cache,
        }
    )
    print_playing(resp)


def _load_playlist(target, shuffle=False, cache=False, fresh=False):
    kind, sp_id = parse_spotify_ref(target)
    pin_first = False
    used_starter = False
    starter_id = None
    if kind in ("playlist", "album"):
        starter_id = sp_id
        starter = None if fresh else starter_load(sp_id)
        if starter:
            name, st_track, rest, _meta = starter
            tracks = [st_track] + rest
            pin_first = True
            used_starter = True
        else:
            daemon_t = threading.Thread(target=ensure_daemon, daemon=True)
            daemon_t.start()
            name, tracks = fetch_spotify_tracks(kind, sp_id)
            daemon_t.join()
            if fresh:
                _update_starter_tracks(sp_id, name, tracks)
    elif is_url(target):
        name = "Playlist"
        tracks = ytdlp_playlist(target)
        if not tracks:
            raise RuntimeError("No playable tracks found in playlist.")
    else:
        # Search for a YouTube Music / chill playlist mix by name
        results = ytdlp_search(f"{target} music playlist mix", count=10)
        if not results:
            raise RuntimeError(f"No tracks found for '{target}'.")
        name = target
        tracks = results

    ensure_daemon()
    resp = send_daemon(
        {
            "action": "load",
            "tracks": tracks,
            "source_name": name,
            "shuffle": shuffle,
            "pin_first": pin_first,
            "cache": cache,
            "starter_id": starter_id,
            "starter_kind": kind,
            "used_starter": used_starter,
        }
    )
    if resp.get("ok"):
        save_last_source(target, name, shuffle, cache)
    return resp, name


def cmd_playlist(args):
    target = " ".join(args.target).strip()
    try:
        resp, name = _load_playlist(target, shuffle=args.shuffle, cache=args.cache)
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
    print_playing(resp, name)


def cmd_reload(args):
    lock_fd = open(RELOAD_LOCK_FILE, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_fd.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fd.close()
        return

    try:
        src = load_last_source()
        if not src:
            msg = "No playlist to reload."
            print(msg, file=sys.stderr)
            if args.notify:
                notify_desktop(msg)
            sys.exit(1)

        label = src.get("source_name") or "playlist"
        if args.notify:
            notify_desktop(f"Reloading {label}...")

        try:
            resp, name = _load_playlist(
                src["target"],
                shuffle=bool(src.get("shuffle")),
                cache=bool(src.get("cache")),
                fresh=True,
            )
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            if args.notify:
                notify_desktop(f"Reload failed: {e}")
            sys.exit(1)

        if not resp.get("ok"):
            err = resp.get("error") or "unknown error"
            print(f"Error: {err}", file=sys.stderr)
            if args.notify:
                notify_desktop(f"Reload failed: {err}")
            sys.exit(1)

        print_playing(resp, name)
        if args.notify and not resp.get("superseded"):
            t = resp.get("track") or {}
            artist = t.get("artist") or ""
            title = t.get("title") or "Unknown"
            track_label = f"{artist} — {title}" if artist else title
            total = resp.get("total", 1)
            notify_desktop(f"Reloaded {name} ({total} tracks)\n{track_label}")
    finally:
        try:
            fcntl.flock(lock_fd.fileno(), fcntl.LOCK_UN)
            lock_fd.close()
        except OSError:
            pass


def cmd_search(args):
    q = " ".join(args.query).strip()
    results = ytdlp_search(q, count=args.limit)
    if not results:
        print("No results.")
        return
    if args.play:
        ensure_daemon()
        resp = send_daemon(
            {
                "action": "load",
                "tracks": [results[0]],
                "source_name": "",
                "cache": args.cache,
            }
        )
        print_playing(resp)
        return
    for i, r in enumerate(results, 1):
        dur = fmt_time(r["duration"])
        artist = f" ({r['artist']})" if r["artist"] else ""
        print(f"{i}. {r['title']}{artist} [{dur}]")
    if sys.stdin.isatty():
        try:
            choice = input("Pick # to play (Enter to cancel): ").strip()
        except EOFError:
            return
        if choice.isdigit() and 1 <= int(choice) <= len(results):
            ensure_daemon()
            resp = send_daemon(
                {
                    "action": "load",
                    "tracks": [results[int(choice) - 1]],
                    "source_name": "",
                    "cache": args.cache,
                }
            )
            print_playing(resp)


def cmd_now(args):
    if not daemon_running():
        print("Nothing playing.")
        return
    r = send_daemon({"action": "now"}, timeout=3.0)
    if args.json:
        print(json.dumps(r, indent=2))
        return
    t = r.get("track")
    if not t:
        print("Idle.")
        return
    state = "Paused" if r.get("paused") else "Playing"
    title = t.get("title") or "Unknown"
    artist = t.get("artist") or ""
    label = f"{artist} — {title}" if artist else title
    pos = fmt_time(r.get("time_pos"))
    dur = fmt_time(r.get("duration") or t.get("duration"))
    vol = int(round(r.get("volume") or 0))
    idx = r.get("index", 0) + 1
    total = r.get("total", 1)
    src = f" | {r['source']}" if r.get("source") else ""
    cached = " [cached]" if r.get("cached") else ""
    print(f"{state} ({idx}/{total}{src}): {label}{cached}")
    print(f"  {pos} / {dur}  |  vol {vol}%")


def cmd_queue(args):
    if not daemon_running():
        print("Nothing playing.")
        return
    r = send_daemon({"action": "queue"}, timeout=3.0)
    tracks = r.get("tracks") or []
    cur = r.get("index", -1)
    start = max(0, cur)
    end = min(len(tracks), start + args.limit)
    if r.get("source"):
        print(f"Queue: {r['source']} ({len(tracks)} tracks)")
    for i in range(start, end):
        t = tracks[i]
        mark = ">" if i == cur else " "
        artist = f"{t['artist']} — " if t.get("artist") else ""
        print(f"{mark} {i + 1:2d}. {artist}{t.get('title') or t.get('query')}")


def notify_desktop(body, title="spotplay"):
    try:
        subprocess.Popen(
            ["notify-send", "-t", "2500", "-u", "low", title, body],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        pass


def cmd_simple(action, extra=None, notify=False):
    if not daemon_running():
        print("Nothing playing.")
        if notify:
            notify_desktop("Nothing playing.")
        return
    req = {"action": action}
    if extra:
        req.update(extra)
    r = send_daemon(req, timeout=95.0)
    if not r.get("ok"):
        print(f"Error: {r.get('error')}", file=sys.stderr)
        sys.exit(1)
    if action in ("next", "prev"):
        if r.get("superseded"):
            return
        print_playing(r)
        if notify:
            t = r.get("track") or {}
            artist = t.get("artist") or ""
            title = t.get("title") or "Unknown"
            label = f"{artist} — {title}" if artist else title
            idx = r.get("index", 0) + 1
            total = r.get("total", 1)
            notify_desktop(f"({idx}/{total}) {label}")
    elif action == "vol":
        print(f"Volume: {r.get('volume')}%")
    elif action == "seek":
        print(f"Position: {fmt_time(r.get('time_pos'))}")
    elif action in ("pause", "resume", "toggle"):
        msg = "Paused." if r.get("paused") else "Playing."
        print(msg)
        if notify:
            notify_desktop(msg)
    elif action == "stop":
        print("Stopped.")
        if notify:
            notify_desktop("Stopped.")


def cmd_cache(args):
    if not CACHE_DIR.exists():
        print("Cache empty (0 B).")
        return
    files = [p for p in CACHE_DIR.iterdir() if p.is_file()]
    total_b = sum(p.stat().st_size for p in files)
    if args.sub == "clear":
        for p in files:
            p.unlink(missing_ok=True)
        print(f"Cleared {len(files)} files ({total_b / 1048576:.2f} MB).")
    else:
        print(f"Cache ({CACHE_DIR}): {len(files)} files, {total_b / 1048576:.2f} MB")


def main():
    parser = argparse.ArgumentParser(
        prog="spotplay",
        description="Lightweight ad-free Spotify/YouTube CLI player (~30 MB RAM).",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_play = sub.add_parser("play", help="Play a query, Spotify URL, or YouTube URL")
    p_play.add_argument("query", nargs="+")
    p_play.add_argument("--shuffle", action="store_true")
    p_play.add_argument("--cache", action="store_true", help="Cache audio on E:")
    p_play.set_defaults(func=cmd_play)

    p_pl = sub.add_parser("playlist", help="Play a Spotify/YouTube playlist URL or name")
    p_pl.add_argument("target", nargs="+")
    p_pl.add_argument("--shuffle", action="store_true")
    p_pl.add_argument("--cache", action="store_true")
    p_pl.set_defaults(func=cmd_playlist)

    p_s = sub.add_parser("search", help="Search YouTube audio and pick a track")
    p_s.add_argument("query", nargs="+")
    p_s.add_argument("--play", action="store_true")
    p_s.add_argument("--cache", action="store_true")
    p_s.add_argument("--limit", type=int, default=5)
    p_s.set_defaults(func=cmd_search)

    p_now = sub.add_parser("now", help="Show current track and status")
    p_now.add_argument("--json", action="store_true")
    p_now.set_defaults(func=cmd_now)

    p_q = sub.add_parser("queue", help="Show upcoming queue")
    p_q.add_argument("--limit", type=int, default=10)
    p_q.set_defaults(func=cmd_queue)

    for act in ("pause", "resume", "toggle", "next", "prev", "stop"):
        p_a = sub.add_parser(act, help=f"{act.capitalize()} playback")
        p_a.add_argument("--notify", action="store_true", help="Show desktop notification")
        p_a.set_defaults(func=lambda a, _act=act: cmd_simple(_act, notify=a.notify))

    p_rel = sub.add_parser("reload", help="Re-fetch and reload the current playlist")
    p_rel.add_argument("--notify", action="store_true", help="Show desktop notification")
    p_rel.set_defaults(func=cmd_reload)

    p_v = sub.add_parser("vol", help="Set volume (0-130, or +10 / -10)")
    p_v.add_argument("value")
    p_v.set_defaults(func=lambda a: cmd_simple("vol", {"value": a.value}))

    p_sk = sub.add_parser("seek", help="Seek seconds (+15, -15, or absolute)")
    p_sk.add_argument("value")
    p_sk.set_defaults(func=lambda a: cmd_simple("seek", {"value": a.value}))

    p_c = sub.add_parser("cache", help="Inspect or clear audio cache on E:")
    p_c.add_argument("sub", nargs="?", default="status", choices=["status", "clear"])
    p_c.set_defaults(func=cmd_cache)

    p_d = sub.add_parser("_daemon")
    p_d.set_defaults(func=lambda _a: SpotplayDaemon().serve())

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
