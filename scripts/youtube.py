"""YouTube discovery. No API key, no quota, no account.

Two sources, used for different jobs:

* The channel's public Atom feed, https://www.youtube.com/feeds/videos.xml —
  cheap and instant, but it only ever returns the **latest 15 videos**. This is
  what the hourly watcher polls.
* yt-dlp's flat channel listing, which walks the whole channel history. Slower,
  so it is only used by the one-time backfill script.
"""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from typing import List, Optional, Tuple

import requests
import yt_dlp

FEED_URL = "https://www.youtube.com/feeds/videos.xml?channel_id=%s"
WATCH_URL = "https://www.youtube.com/watch?v=%s"
CHANNEL_VIDEOS_URL = "https://www.youtube.com/channel/%s/videos"
# Every channel has an auto-generated "uploads" playlist whose ID is the
# channel ID with UC swapped for UU. Unlike the Videos tab — which honours
# whatever sort order the channel owner picked, often "Popular" — this playlist
# is always strictly newest-first, which the backfill cutoff depends on.
UPLOADS_PLAYLIST_URL = "https://www.youtube.com/playlist?list=UU%s"

NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}

USER_AGENT = "sermon-podcast-bot/1.0 (+https://github.com)"


class YouTubeError(RuntimeError):
    pass


def _text(node, path: str) -> str:
    found = node.find(path, NS)
    return (found.text or "").strip() if found is not None else ""


def fetch_channel_feed(channel_id: str, timeout: int = 30) -> List[dict]:
    """Latest videos from the public Atom feed, newest first."""
    url = FEED_URL % channel_id
    response = requests.get(url, timeout=timeout, headers={"User-Agent": USER_AGENT})
    if response.status_code == 404:
        raise YouTubeError(
            "YouTube returned 404 for channel %s. Check that youtube.channel_id "
            "is the 24-character ID starting with 'UC' (not the @handle)."
            % channel_id
        )
    response.raise_for_status()

    try:
        root = ET.fromstring(response.content)
    except ET.ParseError as exc:
        raise YouTubeError("Could not parse the YouTube feed: %s" % exc)

    videos = []
    for entry in root.findall("atom:entry", NS):
        video_id = _text(entry, "yt:videoId")
        if not video_id:
            continue
        videos.append(
            {
                "video_id": video_id,
                "title": _text(entry, "atom:title"),
                "published": _text(entry, "atom:published"),
                "description": _text(entry, "media:group/media:description"),
                "link": WATCH_URL % video_id,
            }
        )
    return videos


def list_channel_videos(channel_id: str, limit: Optional[int] = None) -> List[dict]:
    """Every public video on the channel, newest first.

    Uses a flat (metadata-free) extraction, so this is one request per ~100
    videos rather than one per video.
    """
    if not channel_id.startswith("UC"):
        raise YouTubeError(
            "Channel ID %r does not start with 'UC'. The uploads playlist can "
            "only be derived from a real channel ID, not a handle." % channel_id
        )

    options = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "ignoreerrors": True,
    }
    if limit:
        options["playlistend"] = int(limit)

    info = None
    for url in (
        UPLOADS_PLAYLIST_URL % channel_id[2:],
        CHANNEL_VIDEOS_URL % channel_id,  # fallback; ordering is not guaranteed
    ):
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
        if info and info.get("entries"):
            break

    if not info or not info.get("entries"):
        raise YouTubeError(
            "yt-dlp found no videos on channel %s. Check the channel ID and "
            "that the channel has public videos." % channel_id
        )

    videos = []
    for entry in info["entries"]:
        if not entry or not entry.get("id"):
            continue
        videos.append(
            {
                "video_id": entry["id"],
                "title": entry.get("title") or "",
                "link": WATCH_URL % entry["id"],
            }
        )
    return videos


def list_all_videos_unordered(channel_id: str) -> List[dict]:
    """Every video on the channel, in no meaningful order.

    The uploads playlist is correctly ordered but YouTube caps it at 100
    entries. The Videos tab returns the full catalogue, but in whatever order
    the channel owner chose — often "Popular". Use this only to mark old videos
    as history, never to decide a cutoff.
    """
    options = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": "in_playlist",
        "skip_download": True,
        "ignoreerrors": True,
    }
    try:
        with yt_dlp.YoutubeDL(options) as ydl:
            info = ydl.extract_info(CHANNEL_VIDEOS_URL % channel_id, download=False)
    except Exception:
        return []

    return [
        {"video_id": e["id"], "title": e.get("title") or ""}
        for e in (info or {}).get("entries") or []
        if e and e.get("id")
    ]


# Errors that mean "this player client will not serve this video" — as opposed
# to a transient hiccup. There is no point retrying the same client on these;
# move straight to the next one.
CLIENT_REJECTION_MARKERS = (
    "confirm you're not a bot",       # IP blocked for this client
    "confirm you are not a bot",
    "sign in to confirm",
    "no longer supported in this application",   # client retired by YouTube
    "error code: 152",                           # embedding disallowed
    "requested format is not available",         # client exposes no audio
    "video is unavailable",
)


def client_rejected(message: str) -> bool:
    lowered = (message or "").lower()
    return any(marker in lowered for marker in CLIENT_REJECTION_MARKERS)


# Kept for readability at call sites that specifically report bot-blocking.
def is_bot_block(message: str) -> bool:
    lowered = (message or "").lower()
    return "not a bot" in lowered or "sign in to confirm" in lowered


def player_clients(cfg) -> List[str]:
    configured = cfg.get("youtube.player_clients") if cfg else None
    return [str(c) for c in (configured or ["default"])]


# YouTube's signature challenges are JavaScript, so yt-dlp needs a runtime to
# solve them. It only looks for deno unless told otherwise; this Mac has node.
JS_RUNTIMES = {"deno": {}, "node": {}}


def client_options(client: str) -> dict:
    """yt-dlp options selecting a specific YouTube player client.

    YouTube serves the same video to several client apps — the TV interface,
    the embedded player, the mobile web page. They are gated differently, and
    when the default web client demands a sign-in from a datacenter address
    another client will often still answer.
    """
    options: dict = {"js_runtimes": {k: dict(v) for k, v in JS_RUNTIMES.items()}}
    if client and client != "default":
        options["extractor_args"] = {"youtube": {"player_client": [client]}}
    return options


def fetch_title(video_id: str, timeout: int = 20) -> Optional[str]:
    """Current title of one video via YouTube's oEmbed endpoint, or None.

    The channel Atom feed is the only listing the pipeline reads, and it
    sometimes serves a days-old snapshot (2026-11-02: stuck on Oct 25 for
    most of a day). oEmbed is a per-video lookup that does not depend on it,
    needs no sign-in and does not trip the bot check, so it can still see a
    livestream's placeholder title change to the sermon title.
    """
    try:
        response = requests.get(
            "https://www.youtube.com/oembed",
            params={"format": "json", "url": WATCH_URL % video_id},
            timeout=timeout,
            headers={"User-Agent": USER_AGENT},
        )
        if response.status_code != 200:
            return None
        return str(response.json().get("title") or "").strip() or None
    except Exception:
        return None


def fetch_video_info(
    video_id: str, clients: Optional[List[str]] = None, attempts: int = 2
) -> dict:
    """Full metadata for one video, without downloading it.

    Two distinct failures are handled here. "The page needs to be reloaded" is
    transient, so it is retried with a backoff. "Sign in to confirm you're not
    a bot" is not transient — it means this IP is blocked for that client — so
    it moves straight on to the next player client instead of waiting.
    """
    last_error = None

    for client in clients or ["default"]:
        options = {"quiet": True, "no_warnings": True, "skip_download": True}
        options.update(client_options(client))
        delay = 3

        for attempt in range(1, attempts + 1):
            try:
                with yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(WATCH_URL % video_id, download=False)
                if info:
                    return info
                last_error = "yt-dlp returned no metadata"
            except Exception as exc:
                last_error = str(exc).strip()
                if client_rejected(last_error):
                    break  # this client will never serve it; try the next one
            if attempt < attempts:
                time.sleep(delay)
                delay = min(delay * 2, 20)

    raise YouTubeError(
        "Could not read metadata for %s (tried player clients: %s). Last error: %s"
        % (video_id, ", ".join(clients or ["default"]), last_error)
    )


def published_iso(info: dict) -> Optional[str]:
    """Best available publication timestamp from a yt-dlp info dict."""
    import datetime as dt

    for key in ("release_timestamp", "timestamp"):
        value = info.get(key)
        if value:
            return (
                dt.datetime.fromtimestamp(int(value), dt.timezone.utc)
                .replace(microsecond=0)
                .isoformat()
            )
    date = info.get("upload_date")  # YYYYMMDD
    if date and len(date) == 8:
        return "%s-%s-%sT12:00:00+00:00" % (date[0:4], date[4:6], date[6:8])
    return None


def check_eligibility(cfg, title: str, duration, live_status=None) -> Tuple[bool, str]:
    """Decide whether a video belongs in the podcast.

    Returns (eligible, reason). A False result with reason "live" is temporary —
    the caller should leave the video queued and try again later. Every other
    False reason is permanent.
    """
    if live_status in ("is_live", "is_upcoming"):
        return False, "live"

    # An allow-list pattern is far more reliable than blacklisting every kind
    # of non-sermon upload: Shorts, worship sets and midweek clips simply do
    # not follow the sermon title convention.
    required = cfg.get("youtube.require_title_pattern")
    if required:
        try:
            if not re.search(required, title or "", re.IGNORECASE):
                return False, "title does not match the sermon pattern %r" % required
        except re.error:
            pass

    for pattern in cfg.get("youtube.skip_title_patterns", []) or []:
        try:
            if re.search(pattern, title or "", re.IGNORECASE):
                return False, "title matched skip pattern %r" % pattern
        except re.error:
            continue  # A broken pattern must not take down the run.

    minimum = int(cfg.get("youtube.min_duration_seconds", 0) or 0)
    maximum = int(cfg.get("youtube.max_duration_seconds", 0) or 0)
    if duration is not None:
        if minimum and duration < minimum:
            return False, "shorter than %ss (%ss)" % (minimum, int(duration))
        if maximum and duration > maximum:
            return False, "longer than %ss (%ss)" % (maximum, int(duration))

    return True, "eligible"
