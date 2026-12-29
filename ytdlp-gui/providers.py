"""Local account storage (OS Keychain), Yandex Music provider, cross-service matching,
and release checks for Wax Digger.

Tokens never leave the machine and are never written to ~/.wax-digger_config.json.
"""
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

KEYCHAIN_SERVICE = "io.github.sukaslitno.waxdigger"
YANDEX_OAUTH_URL = (
    "https://oauth.yandex.ru/authorize"
    "?response_type=token&client_id=23cabbbdc6cd418abb4b39c32c41195d"
)
DEEZER_LOGIN_URL = "https://www.deezer.com/login"
GITHUB_LATEST_RELEASE_API = "https://api.github.com/repos/sukaslitno/wax-digger/releases/latest"
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# Local credential storage — macOS Keychain via /usr/bin/security (zero extra deps).
# shortcut: Windows/Linux keep credentials in memory for the launch unless DPAPI/libsecret is added.
# ---------------------------------------------------------------------------
def keychain_get(account):
    if sys.platform != "darwin":
        return ""
    try:
        r = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account, "-w"],
            capture_output=True, text=True, timeout=4, stdin=subprocess.DEVNULL,
        )
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def keychain_set(account, secret):
    if sys.platform != "darwin" or not secret:
        return False
    try:
        r = subprocess.run(
            ["/usr/bin/security", "add-generic-password", "-U", "-s", KEYCHAIN_SERVICE, "-a", account, "-w", secret],
            capture_output=True, text=True, timeout=4, stdin=subprocess.DEVNULL,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def keychain_delete(account):
    if sys.platform != "darwin":
        return False
    try:
        r = subprocess.run(
            ["/usr/bin/security", "delete-generic-password", "-s", KEYCHAIN_SERVICE, "-a", account],
            capture_output=True, text=True, timeout=4, stdin=subprocess.DEVNULL,
        )
        return r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


# ---------------------------------------------------------------------------
# URL helpers
# ---------------------------------------------------------------------------
def _host(url):
    try:
        parsed = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
        return (parsed.hostname or "").lower() if parsed.scheme in ("http", "https") else ""
    except ValueError:
        return ""


def yandex_link(url):
    h = _host(url)
    return bool(re.fullmatch(r"(?:[a-z0-9-]+\.)?music\.yandex\.(?:ru|com|kz|by|uz)", h))


def apple_music_link(url):
    h = _host(url)
    return h == "music.apple.com" or h.endswith(".music.apple.com")


def deezer_link(url):
    h = _host(url)
    return h in ("deezer.com", "www.deezer.com", "link.deezer.com")


def parse_yandex_url(url):
    """Parse Yandex Music URL -> (kind, value) or (None, None).

    Supports:
      /album/<aid>/track/<tid>  -> ("track", "<tid>:<aid>")
      /track/<tid>              -> ("track", "<tid>")
      /album/<aid>              -> ("album", "<aid>")
      /users/<owner>/playlists/<kind> -> ("playlist", (owner, kind))
      /playlists/<uuid>         -> ("playlist_uuid", uuid)  # e.g. lk.<uuid>
    """
    if not yandex_link(url):
        return None, None
    parsed = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
    path = parsed.path.rstrip("/")
    m = re.search(r"/album/(\d+)/track/(\d+)", path)
    if m:
        return "track", f"{m.group(2)}:{m.group(1)}"
    m = re.search(r"/track/(\d+)", path)
    if m:
        return "track", m.group(1)
    m = re.search(r"/album/(\d+)", path)
    if m:
        return "album", m.group(1)
    m = re.search(r"/users/([^/]+)/playlists/(\d+)", path)
    if m:
        return "playlist", (urllib.parse.unquote(m.group(1)), m.group(2))
    m = re.search(r"/playlists/([A-Za-z0-9._-]+)", path)
    if m:
        return "playlist_uuid", m.group(1)
    return None, None


# ---------------------------------------------------------------------------
# Cross-service metadata resolvers (no paid keys / OAuth app limits)
# ---------------------------------------------------------------------------
def _http_get_text(url, timeout=15):
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA, "Accept-Language": "en-US,en;q=0.9"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(6 << 20).decode("utf-8", errors="replace")


def resolve_spotify_metadata(url):
    """Extract track(s) from Spotify's public embed page (__NEXT_DATA__).

    Returns {"kind": "track"|"album"|"playlist", "title": str, "tracks": [{artist, title, album, duration, position}]}.
    """
    m = re.search(r"/(track|album|playlist)/([A-Za-z0-9]+)", url)
    if not m:
        raise ValueError("invalid spotify link")
    kind, sid = m.group(1), m.group(2)
    body = _http_get_text(f"https://open.spotify.com/embed/{kind}/{sid}")
    script = re.search(r'<script[^>]*id="__NEXT_DATA__"[^>]*>(.*?)</script>', body, re.S)
    if not script:
        raise RuntimeError("spotify metadata not found")
    data = json.loads(html.unescape(script.group(1)))
    entity = data.get("props", {}).get("pageProps", {}).get("state", {}).get("data", {}).get("entity") or {}
    name = entity.get("name") or entity.get("title") or ""
    tracks = []
    if kind == "track":
        artists = [a.get("name", "") for a in (entity.get("artists") or []) if a.get("name")]
        tracks.append({
            "artist": artists[0] if artists else (entity.get("subtitle") or ""),
            "title": entity.get("title") or entity.get("name") or "",
            "album": "",
            "duration": round((entity.get("duration") or 0) / 1000.0),
            "position": 1,
        })
    else:
        for idx, item in enumerate(entity.get("trackList") or [], 1):
            tracks.append({
                "artist": item.get("subtitle") or "",
                "title": item.get("title") or "",
                "album": name if kind == "album" else "",
                "duration": round((item.get("duration") or 0) / 1000.0),
                "position": idx,
            })
    if not tracks:
        raise RuntimeError("spotify returned no tracks")
    return {"kind": kind, "title": name, "tracks": tracks}


def _parse_iso_duration(val):
    if not isinstance(val, str):
        return 0
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?", val.strip())
    if not m:
        return 0
    h, mi, s = int(m.group(1) or 0), int(m.group(2) or 0), float(m.group(3) or 0)
    return round(h * 3600 + mi * 60 + s)


def resolve_apple_music_metadata(url):
    """Extract track or album tracks from public music.apple.com JSON-LD."""
    parsed = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
    qs = urllib.parse.parse_qs(parsed.query)
    wanted_id = (qs.get("i") or [""])[0].strip()
    body = _http_get_text(parsed.geturl())
    scripts = re.findall(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', body, re.S | re.I)
    for raw in scripts:
        try:
            doc = json.loads(html.unescape(raw.strip()))
        except ValueError:
            continue
        if not isinstance(doc, dict):
            continue
        dtype = str(doc.get("@type") or "")
        if dtype == "MusicAlbum":
            album_name = doc.get("name") or ""
            by = doc.get("byArtist")
            album_artist = ""
            if isinstance(by, list) and by:
                album_artist = by[0].get("name", "") if isinstance(by[0], dict) else str(by[0])
            elif isinstance(by, dict):
                album_artist = by.get("name", "")
            items = doc.get("tracks") or doc.get("track") or []
            tracks = []
            for idx, tr_item in enumerate(items, 1):
                if not isinstance(tr_item, dict):
                    continue
                turl = str(tr_item.get("url") or "")
                t_by = tr_item.get("byArtist")
                artist = album_artist
                if isinstance(t_by, list) and t_by and isinstance(t_by[0], dict):
                    artist = t_by[0].get("name") or artist
                elif isinstance(t_by, dict):
                    artist = t_by.get("name") or artist
                entry = {
                    "artist": artist,
                    "title": tr_item.get("name") or "",
                    "album": album_name,
                    "duration": _parse_iso_duration(tr_item.get("duration")),
                    "position": idx,
                    "url": turl,
                }
                if wanted_id and (f"i={wanted_id}" in turl or turl.rstrip("/").endswith("/" + wanted_id)):
                    return {"kind": "track", "title": entry["title"], "tracks": [entry]}
                tracks.append(entry)
            if wanted_id and tracks:
                # fallback if URL format didn't carry ?i= in ld+json
                return {"kind": "album", "title": album_name, "tracks": tracks}
            if tracks:
                return {"kind": "album", "title": album_name, "tracks": tracks}
        elif dtype == "MusicRecording":
            by = doc.get("byArtist")
            artist = by[0].get("name", "") if isinstance(by, list) and by and isinstance(by[0], dict) else (by.get("name", "") if isinstance(by, dict) else "")
            title = doc.get("name") or ""
            return {"kind": "track", "title": title, "tracks": [{
                "artist": artist, "title": title, "album": "",
                "duration": _parse_iso_duration(doc.get("duration")), "position": 1,
            }]}
        elif dtype == "MusicPlaylist":
            pname = doc.get("name") or ""
            tracks = []
            for idx, tr_item in enumerate(doc.get("track") or [], 1):
                if not isinstance(tr_item, dict):
                    continue
                t_by = tr_item.get("byArtist")
                artist = t_by.get("name", "") if isinstance(t_by, dict) else ""
                tracks.append({
                    "artist": artist,
                    "title": tr_item.get("name") or "",
                    "album": "",
                    "duration": _parse_iso_duration(tr_item.get("duration")),
                    "position": idx,
                })
            if tracks:
                return {"kind": "playlist", "title": pname, "tracks": tracks}
    raise RuntimeError("apple music metadata not found")


def resolve_deezer_public_metadata(url):
    """Resolve Deezer track/album/playlist via public api.deezer.com (for Yandex fallback)."""
    resolved = url if "://" in url else "https://" + url
    if _host(resolved) == "link.deezer.com":
        req = urllib.request.Request(resolved, headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(req, timeout=12) as r:
            resolved = r.geturl()
    m = re.search(r"/(track|album|playlist)/(\d+)", resolved)
    if not m:
        raise ValueError("invalid deezer link")
    kind, did = m.group(1), m.group(2)
    raw = json.loads(_http_get_text(f"https://api.deezer.com/{kind}/{did}"))
    if raw.get("error"):
        raise RuntimeError(raw["error"].get("message", "deezer error"))
    if kind == "track":
        return {"kind": "track", "title": raw.get("title", ""), "tracks": [{
            "artist": (raw.get("artist") or {}).get("name", ""),
            "title": raw.get("title", ""),
            "album": (raw.get("album") or {}).get("title", ""),
            "duration": int(raw.get("duration") or 0),
            "position": 1,
        }]}
    items = (raw.get("tracks") or {}).get("data") or []
    title = raw.get("title") or ""
    tracks = []
    for idx, item in enumerate(items, 1):
        tracks.append({
            "artist": (item.get("artist") or {}).get("name", ""),
            "title": item.get("title", ""),
            "album": title if kind == "album" else (item.get("album") or {}).get("title", ""),
            "duration": int(item.get("duration") or 0),
            "position": idx,
        })
    if not tracks:
        raise RuntimeError("deezer returned no tracks")
    return {"kind": kind, "title": title, "tracks": tracks}


_YT_NOISE_RE = re.compile(
    r"\s*[\(\[]\s*(?:official\s*(?:music\s*)?video|official\s*audio|lyric\s*video|lyrics|"
    r"hd|hq|4k|audio|video|visualizer|music\s*video|mv)\s*[\)\]]",
    re.I,
)


def parse_youtube_title(info):
    """Best-effort (artist, title, duration) from a yt-dlp -J entry."""
    artist = (info.get("artist") or info.get("creator") or "").strip()
    track = (info.get("track") or "").strip()
    raw_title = (info.get("title") or "").strip()
    duration = round(info.get("duration") or 0)
    if artist and track:
        return artist.split(",")[0].strip(), track, duration
    cleaned = _YT_NOISE_RE.sub("", raw_title).strip()
    parts = re.split(r"\s+[-–—]\s+", cleaned, maxsplit=1)
    if len(parts) == 2:
        return parts[0].strip(), parts[1].strip(), duration
    uploader = (info.get("uploader") or info.get("channel") or "").replace(" - Topic", "").strip()
    return uploader, cleaned or raw_title, duration


# ---------------------------------------------------------------------------
# Text normalization & track matching
# ---------------------------------------------------------------------------
def _norm(text):
    s = unicodedata.normalize("NFKD", str(text or "")).lower()
    s = re.sub(r"\b(?:feat\.?|ft\.?|featuring)\b.*$", "", s)
    s = re.sub(r"[\(\[\{].*?[\)\]\}]", " ", s)
    s = re.sub(r"[^\w\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _match_score(target_artist, target_title, target_dur, cand_artist, cand_title, cand_dur):
    ta, tt = _norm(target_artist), _norm(target_title)
    ca, ct = _norm(cand_artist), _norm(cand_title)
    if not tt or not ct:
        return -1.0
    score = 0.0
    if tt == ct:
        score += 60.0
    elif tt in ct or ct in tt:
        score += 38.0
    else:
        tw, cw = set(tt.split()), set(ct.split())
        overlap = len(tw & cw) / max(1, len(tw | cw))
        if overlap < 0.5:
            return -1.0
        score += 40.0 * overlap
    if ta and ca:
        if ta == ca or ta in ca or ca in ta:
            score += 35.0
        else:
            aw, bw = set(ta.split()), set(ca.split())
            if aw & bw:
                score += 20.0 * len(aw & bw) / max(1, len(aw))
            else:
                score -= 25.0
    if target_dur > 0 and cand_dur > 0:
        diff = abs(target_dur - cand_dur)
        if diff <= 3:
            score += 15.0
        elif diff <= 8:
            score += 6.0
        elif diff > 25:
            score -= 30.0
    # Avoid picking remixes/karaoke/sped-up when not requested
    raw_t = (target_title or "").lower()
    raw_c = (cand_title or "").lower()
    for tag in ("remix", "karaoke", "instrumental", "sped up", "slowed", "nightcore", "cover", "live"):
        if tag in raw_c and tag not in raw_t:
            score -= 22.0
    return score


def _sanitize_name(text):
    """Cross-platform safe filename fragment, matching Wax's naming conventions."""
    s = str(text or "").strip()
    for ch, rep in (("/", "／"), ("\\", "＼"), (":", "："), ("*", "＊"), ("?", "？"), ('"', "＂"), ("<", "＜"), (">", "＞"), ("|", "｜")):
        s = s.replace(ch, rep)
    s = re.sub(r"[\x00-\x1f]", "", s).strip(" .")
    return s or "Unknown"


# ---------------------------------------------------------------------------
# Yandex Music provider (MarshalX/yandex-music-api >= 3.2, with [crypto])
# ---------------------------------------------------------------------------
class WrongLicenseError(RuntimeError):
    pass


def _ym_module():
    import yandex_music
    return yandex_music


def verify_yandex_token(token):
    """Validate a Yandex Music OAuth token; return {ok, has_plus, login, error?}."""
    token = (token or "").strip()
    if len(token) < 8:
        return {"ok": False, "has_plus": False, "login": "", "error": "invalid token"}
    try:
        ym = _ym_module()
        client = ym.Client(token).init()
        status = client.account_status()
        account = getattr(status, "account", None)
        plus = getattr(status, "plus", None)
        login = getattr(account, "login", "") or getattr(account, "display_name", "") or ""
        has_plus = bool(getattr(plus, "has_plus", False)) if plus is not None else False
        if not account or not getattr(account, "uid", None):
            return {"ok": False, "has_plus": False, "login": "", "error": "unauthorized"}
        return {"ok": True, "has_plus": has_plus, "login": str(login)}
    except Exception as e:
        return {"ok": False, "has_plus": False, "login": "", "error": str(e)}


def _track_artists_str(track):
    names = [a.name for a in (getattr(track, "artists", None) or []) if getattr(a, "name", None)]
    return ", ".join(names) if names else "Unknown"


def _track_title_str(track):
    title = getattr(track, "title", None) or "Unknown"
    ver = getattr(track, "version", None)
    if ver and ver.lower() not in title.lower():
        title = f"{title} ({ver})"
    return title


def _resolve_yandex_tracks(client, url):
    kind, val = parse_yandex_url(url)
    if not kind:
        raise ValueError("unsupported yandex music url")
    if kind == "track":
        items = client.tracks([val])
        if not items:
            raise RuntimeError("track not found on yandex music")
        return "track", "", [items[0]]
    if kind == "album":
        album = client.albums_with_tracks(val)
        if not album:
            raise RuntimeError("album not found on yandex music")
        tracks = [t for vol in (album.volumes or []) for t in (vol or [])]
        return "album", album.title or "Album", tracks
    if kind == "playlist":
        owner, pkind = val
        pl = client.users_playlists(pkind, owner)
        if isinstance(pl, list):
            pl = pl[0] if pl else None
        if not pl:
            raise RuntimeError("playlist not found on yandex music")
        shorts = pl.fetch_tracks() if hasattr(pl, "fetch_tracks") else (pl.tracks or [])
        ids = [str(s.track_id) for s in shorts if getattr(s, "track_id", None)]
        tracks = _fetch_tracks_chunked(client, ids)
        return "playlist", pl.title or "Playlist", tracks
    if kind == "playlist_uuid":
        pl = client.playlist(val)
        if not pl:
            raise RuntimeError("playlist not found on yandex music")
        shorts = pl.tracks or []
        ids = [str(s.track_id) for s in shorts if getattr(s, "track_id", None)]
        tracks = _fetch_tracks_chunked(client, ids)
        return "playlist", pl.title or "Playlist", tracks
    raise ValueError("unsupported yandex music url")


def _fetch_tracks_chunked(client, ids, chunk_size=100):
    out = []
    for i in range(0, len(ids), chunk_size):
        out.extend(client.tracks(ids[i:i + chunk_size]) or [])
    return out


def match_on_yandex(client, artist, title, duration_sec=0):
    query = f"{artist} {title}".strip() if artist else title
    if not query:
        return None
    res = client.search(query, type_="track")
    candidates = getattr(getattr(res, "tracks", None), "results", None) or []
    best, best_score = None, 42.0  # minimum acceptance threshold
    for cand in candidates[:12]:
        c_artist = _track_artists_str(cand)
        c_title = _track_title_str(cand)
        c_dur = round((getattr(cand, "duration_ms", 0) or 0) / 1000.0)
        sc = _match_score(artist, title, duration_sec, c_artist, c_title, c_dur)
        if sc > best_score:
            best_score, best = sc, cand
    return best


def _ffmpeg_cmd(ffmpeg_bin, raw_path, cover_path, out_path, fmt, meta):
    cmd = [ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error", "-i", raw_path]
    has_cover = bool(cover_path and os.path.isfile(cover_path) and fmt != "wav")
    if has_cover:
        cmd += ["-i", cover_path, "-map", "0:a:0", "-map", "1:v:0"]
    else:
        cmd += ["-map", "0:a:0"]

    if fmt == "flac":
        cmd += ["-c:a", "flac"]
    elif fmt == "wav":
        cmd += ["-c:a", "pcm_s16le"]
    elif fmt == "mp3_320":
        cmd += ["-c:a", "libmp3lame", "-b:a", "320k", "-id3v2_version", "3"]
    elif fmt == "mp3_128":
        cmd += ["-c:a", "libmp3lame", "-b:a", "128k", "-id3v2_version", "3"]
    elif fmt == "aac":
        cmd += ["-c:a", "aac", "-b:a", "256k"]
    else:
        cmd += ["-c:a", "libmp3lame", "-b:a", "320k"]

    if has_cover:
        cmd += ["-c:v", "mjpeg", "-disposition:v:0", "attached_pic"]
        if fmt in ("mp3_128", "mp3_320"):
            cmd += ["-metadata:s:v", "title=Album cover", "-metadata:s:v", "comment=Cover (front)"]

    for k, v in meta.items():
        if v:
            cmd += ["-metadata", f"{k}={v}"]
    cmd.append(out_path)
    return cmd


_EXT_BY_FMT = {"flac": ".flac", "wav": ".wav", "mp3_320": ".mp3", "mp3_128": ".mp3", "aac": ".m4a"}
_TAG_BY_FMT = {"flac": "flac", "wav": "wav", "mp3_320": "320", "mp3_128": "128", "aac": "aac"}


def _download_cover(track, dest_path, size="1000x1000"):
    try:
        uri = getattr(track, "cover_uri", None)
        if not uri:
            return None
        url = "https://" + uri.replace("%%", size)
        req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(req, timeout=12) as r, open(dest_path, "wb") as f:
            shutil.copyfileobj(r, f)
        return dest_path if os.path.getsize(dest_path) > 0 else None
    except Exception:
        return None


def download_via_yandex(
    token,
    url,
    fmt,
    output_dir,
    ffmpeg_bin,
    emit,
    is_cancelled,
    log_line,
    cross_meta=None,
    tr_fn=None,
):
    """Download a Yandex Music URL or cross-matched track list into output_dir.

    Emits standard Wax events: status / progress / track / result / error.
    Returns True if every expected track was saved/skipped, False otherwise.
    """
    _tr = tr_fn or (lambda k, **kw: k)
    ym = _ym_module()
    emit({"type": "status", "message": _tr("st.connecting_yandex")})
    log_line("[yandex] connecting with local token")
    client = ym.Client(token).init()
    status = client.account_status()
    plus = getattr(status, "plus", None)
    has_plus = bool(getattr(plus, "has_plus", False)) if plus is not None else False
    if not getattr(getattr(status, "account", None), "uid", None):
        emit({"type": "error", "message": _tr("ya.connect"), "code": "ya.connect"})
        return False

    tracks = []
    missing = []
    collection_title = ""
    is_multi = False

    if cross_meta is not None:
        is_multi = cross_meta["kind"] != "track"
        collection_title = cross_meta.get("title") or ""
        src_tracks = cross_meta.get("tracks") or []
        total_expected = len(src_tracks)
        for i, item in enumerate(src_tracks, 1):
            if is_cancelled():
                return False
            emit({"type": "status", "message": _tr("st.finding_yandex_n", n=i, m=total_expected)})
            found = match_on_yandex(client, item.get("artist", ""), item.get("title", ""), item.get("duration", 0))
            if found is None:
                missing.append((item.get("artist", ""), item.get("title", "")))
                emit({"type": "track", "status": "failed", "artist": item.get("artist", ""),
                      "title": item.get("title", ""), "reason": _tr("why.not_found_yandex")})
            else:
                tracks.append((item.get("position", i), found))
    else:
        emit({"type": "status", "message": _tr("st.finding_yandex")})
        kind, collection_title, raw_tracks = _resolve_yandex_tracks(client, url)
        is_multi = kind != "track"
        total_expected = len(raw_tracks)
        tracks = [(i, trk) for i, trk in enumerate(raw_tracks, 1)]

    if not tracks:
        emit({"type": "error", "message": _tr("ya.no_matches")})
        return False

    ext = _EXT_BY_FMT.get(fmt, ".mp3")
    qtag = _TAG_BY_FMT.get(fmt, "320")
    target_dir = os.path.join(output_dir, _sanitize_name(collection_title)) if is_multi and collection_title else output_dir
    os.makedirs(target_dir, exist_ok=True)

    saved, skipped, failed = 0, 0, len(missing)
    saved_paths = []
    n_tracks = len(tracks)

    with tempfile.TemporaryDirectory(prefix="wax-ya-") as tmp:
        for idx, (pos, track) in enumerate(tracks):
            if is_cancelled():
                return False
            artist = _track_artists_str(track)
            title = _track_title_str(track)
            base_name = f"{_sanitize_name(artist)} - {_sanitize_name(title)} [{qtag}]{ext}"
            if is_multi:
                base_name = f"{pos:03d} - {base_name}"
            final_path = os.path.join(target_dir, base_name)

            if os.path.isfile(final_path):
                emit({"type": "track", "status": "skipped", "artist": artist, "title": title, "reason": _tr("why.already_there")})
                skipped += 1
                saved += 1
                saved_paths.append(final_path)
                continue

            base_pct = idx * 100.0 / max(1, n_tracks)
            span_pct = 100.0 / max(1, n_tracks)
            emit({"type": "progress", "percent": round(base_pct + span_pct * 0.05, 1),
                  "message": _tr("st.track", n=idx + 1, m=n_tracks) if is_multi else _tr("st.downloading")})

            try:
                want_lossless = fmt in ("flac", "wav")
                req_quality = "lossless" if fmt in ("flac", "wav", "mp3_320", "aac") else "hq"
                req_codecs = ["flac", "flac-mp4"] if want_lossless else ["flac", "flac-mp4", "mp3", "aac-mp4", "aac"]
                finfo = track.get_file_info(quality=req_quality, codecs=req_codecs, transport="encraw")
                dinfo = getattr(finfo, "download_info", None)
                if dinfo is None:
                    raise RuntimeError("no download info")
                codec = str(getattr(dinfo, "codec", "") or "").lower()
                bitrate = int(getattr(dinfo, "bitrate", 0) or 0)
                log_line(f"[yandex] {artist} - {title}: codec={codec} bitrate={bitrate} quality={getattr(dinfo, 'quality', '')}")

                # Never silently save a lossy file under a lossless/320k label
                if want_lossless and not codec.startswith("flac"):
                    raise WrongLicenseError("flac" if has_plus else "yandex plus")
                if fmt == "mp3_320" and not codec.startswith("flac") and bitrate < 256:
                    raise WrongLicenseError("320k" if has_plus else "yandex plus")

                raw_ext = ".m4a" if codec.endswith("-mp4") else (".flac" if codec == "flac" else ".mp3")
                raw_path = os.path.join(tmp, f"raw_{idx}{raw_ext}")
                try:
                    total_bytes = dinfo.get_size() or 0
                except Exception:
                    total_bytes = 0

                got = 0
                with open(raw_path, "wb") as rf:
                    for chunk in dinfo.stream():
                        if is_cancelled():
                            return False
                        rf.write(chunk)
                        got += len(chunk)
                        if total_bytes > 0:
                            frac = min(1.0, got / total_bytes) * 0.85
                            emit({"type": "progress", "percent": round(base_pct + span_pct * frac, 1),
                                  "message": _tr("st.track", n=idx + 1, m=n_tracks) if is_multi else _tr("st.downloading")})

                emit({"type": "progress", "percent": round(base_pct + span_pct * 0.9, 1),
                      "message": _tr("st.converting_n", n=idx + 1, m=n_tracks) if is_multi else _tr("st.converting")})

                cover_size = "1000x1000" if fmt == "flac" else "500x500"
                cover_path = _download_cover(track, os.path.join(tmp, f"cover_{idx}.jpg"), cover_size) if fmt != "wav" else None
                album_obj = (getattr(track, "albums", None) or [None])[0]
                meta = {
                    "title": title,
                    "artist": artist,
                    "album": getattr(album_obj, "title", "") if album_obj else collection_title,
                    "date": str(getattr(album_obj, "year", "") or "") if album_obj else "",
                    "track": str(pos) if is_multi else "",
                }
                staged_out = os.path.join(tmp, f"out_{idx}{ext}")
                ff = _ffmpeg_cmd(ffmpeg_bin, raw_path, cover_path, staged_out, fmt, meta)
                r = subprocess.run(ff, capture_output=True, text=True, errors="replace", stdin=subprocess.DEVNULL)
                if r.returncode != 0 or not os.path.isfile(staged_out):
                    raise RuntimeError(f"ffmpeg failed: {(r.stderr or '').strip()[:200]}")

                shutil.move(staged_out, final_path)
                saved += 1
                saved_paths.append(final_path)
            except WrongLicenseError:
                reason = _tr("why.yandex_plus") if not has_plus else _tr("why.license", label=qtag)
                log_line(f"[yandex] WrongLicense: {artist} - {title} ({reason})")
                emit({"type": "track", "status": "failed", "artist": artist, "title": title, "reason": reason})
                failed += 1
                if not is_multi:
                    emit({"type": "error", "message": reason})
            except Exception as e:
                log_line(f"[yandex] failed {artist} - {title}: {e}")
                emit({"type": "track", "status": "failed", "artist": artist, "title": title,
                      "reason": _tr("why.generic"), "detail": str(e)[:200]})
                failed += 1
                if not is_multi:
                    emit({"type": "error", "message": _tr("err.generic")})

    res = {"type": "result", "saved": saved, "failed": failed, "total": total_expected, "skipped": skipped,
           "folder": target_dir}
    if saved_paths:
        res["paths"] = saved_paths
    emit(res)
    return failed == 0 and saved == total_expected


# ---------------------------------------------------------------------------
# App release checker (GitHub Releases API)
# ---------------------------------------------------------------------------
def _ver_tuple(text):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", str(text or ""))
    return tuple(int(g) for g in m.groups()) if m else None


def check_github_release(current_version):
    """Return {latest, update_available, url} for sukaslitno/wax-digger."""
    try:
        req = urllib.request.Request(
            GITHUB_LATEST_RELEASE_API,
            headers={"User-Agent": "wax-digger", "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(req, timeout=8) as r:
            data = json.loads(r.read(256 << 10).decode("utf-8", errors="replace"))
        tag = str(data.get("tag_name") or "").lstrip("vV")
        url = str(data.get("html_url") or "https://github.com/sukaslitno/wax-digger/releases")
        cur_t, lat_t = _ver_tuple(current_version), _ver_tuple(tag)
        avail = bool(cur_t and lat_t and lat_t > cur_t)
        return {"latest": tag or current_version, "update_available": avail, "url": url, "ok": True}
    except Exception as e:
        return {"latest": current_version, "update_available": False,
                "url": "https://github.com/sukaslitno/wax-digger/releases", "ok": False, "error": str(e)}
