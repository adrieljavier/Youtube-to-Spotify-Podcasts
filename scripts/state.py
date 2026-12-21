"""Persistent processing state.

state.json is the single source of truth for what has been handled. It is
committed back to the repo after every run, so a run always starts from the
result of the previous one.

Status values
-------------
queued     Known, eligible, not yet processed.
uploaded   Audio is on archive.org but the feed entry was not written yet.
           A retry resumes here and does not re-download or re-upload.
published  Live in the RSS feed. Terminal.
skipped    Deliberately excluded (backfill cutoff, title filter, too short).
           Terminal.
parked     Failed run.max_attempts times in a row, then run.daily_retries more
           times at one try a day. No longer retried automatically; unpark
           with `python -m scripts.run --retry <id>`.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
from typing import Dict, List, Optional

from .config import STATE_PATH

SCHEMA_VERSION = 1

TERMINAL = {"published", "skipped"}

# Gap between the slow retries. Under 24 hours so a run that lands a little
# early still counts as the next day's try.
SLOW_RETRY_HOURS = 20


def _now() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


class State:
    def __init__(self, path: pathlib.Path = STATE_PATH):
        self.path = path
        self.data = self._load()

    def _load(self) -> dict:
        if not self.path.exists():
            return {"version": SCHEMA_VERSION, "updated_at": None, "videos": {}}
        with self.path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        data.setdefault("version", SCHEMA_VERSION)
        data.setdefault("videos", {})
        return data

    def save(self) -> None:
        """Atomic write with stable key order, so git diffs stay readable."""
        self.data["updated_at"] = _now()
        self.data["videos"] = dict(sorted(self.data["videos"].items()))
        tmp = self.path.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(self.data, handle, indent=2, sort_keys=True)
            handle.write("\n")
        tmp.replace(self.path)

    # -- queries -----------------------------------------------------------

    @property
    def videos(self) -> Dict[str, dict]:
        return self.data["videos"]

    def knows(self, video_id: str) -> bool:
        return video_id in self.videos

    def get(self, video_id: str) -> Optional[dict]:
        return self.videos.get(video_id)

    def status(self, video_id: str) -> Optional[str]:
        entry = self.get(video_id)
        return entry.get("status") if entry else None

    def _resting(self, entry: dict, slow_after: Optional[int]) -> bool:
        """True while a repeatedly failing episode waits for its daily retry."""
        if slow_after is None or entry.get("status") != "queued":
            return False
        if int(entry.get("attempts", 0)) < slow_after:
            return False
        try:
            last = dt.datetime.fromisoformat(entry.get("last_attempt") or "")
        except ValueError:
            return False
        age = dt.datetime.now(dt.timezone.utc) - last
        return age < dt.timedelta(hours=SLOW_RETRY_HOURS)

    def pending(self, slow_after: Optional[int] = None) -> List[dict]:
        """Work still to do, oldest video first.

        Oldest-first matters during a backfill: episodes then enter the feed in
        the order they were preached.

        Work already in flight comes first. An "uploaded" episode only needs a
        HEAD request and a feed entry — seconds — whereas a "queued" one costs a
        download, a transcode and an upload. Finishing what is already paid for
        before starting anything new gets episodes live sooner and keeps a
        stalled item from sitting behind a long backfill.

        Backfilled videos may not carry a publication date — seeding one costs
        a metadata request per video, which YouTube rate-limits — so they fall
        back to `backfill_rank`, assigned oldest-first when the queue was
        seeded. An empty date sorts before any real one, so a backfill drains
        ahead of newly discovered uploads.

        With `slow_after`, an episode that has already failed that many times
        is left out until SLOW_RETRY_HOURS have passed since its last try.
        """
        items = [
            dict(entry, video_id=vid)
            for vid, entry in self.videos.items()
            if entry.get("status") in ("queued", "uploaded")
            and not self._resting(entry, slow_after)
        ]
        items.sort(
            key=lambda e: (
                0 if e.get("status") == "uploaded" else 1,
                e.get("published") or "",
                e.get("backfill_rank") or 0,
            )
        )
        return items

    def counts(self) -> Dict[str, int]:
        out: Dict[str, int] = {}
        for entry in self.videos.values():
            key = entry.get("status", "unknown")
            out[key] = out.get(key, 0) + 1
        return out

    # -- mutations ---------------------------------------------------------

    def upsert(self, video_id: str, **fields) -> dict:
        entry = self.videos.setdefault(
            video_id,
            {"status": "queued", "attempts": 0, "first_seen": _now()},
        )
        entry.update({k: v for k, v in fields.items() if v is not None})
        return entry

    def mark_queued(self, video_id: str, title: str, published: str) -> dict:
        return self.upsert(
            video_id, title=title, published=published, status="queued"
        )

    def mark_skipped(self, video_id: str, reason: str, **fields) -> dict:
        return self.upsert(
            video_id, status="skipped", skip_reason=reason, **fields
        )

    def mark_uploaded(
        self,
        video_id: str,
        identifier: str,
        audio_url: str,
        audio_bytes: int,
        duration_seconds: int,
        encoded_kbps: int = None,
        encoded_channels: int = None,
    ) -> dict:
        entry = self.upsert(
            video_id,
            status="uploaded",
            archive_identifier=identifier,
            audio_url=audio_url,
            audio_bytes=audio_bytes,
            duration_seconds=duration_seconds,
            uploaded_at=_now(),
            # Recorded so a later change to the audio settings can be detected
            # and the episode re-encoded to match.
            encoded_kbps=encoded_kbps,
            encoded_channels=encoded_channels,
        )
        # The upload succeeded, so any error from a previous attempt is history
        # and would otherwise sit in state.json looking like a live problem.
        entry.pop("last_error", None)
        entry["attempts"] = 0
        return entry

    def mark_published(self, video_id: str) -> dict:
        entry = self.upsert(video_id, status="published", published_at=_now())
        entry.pop("last_error", None)
        entry["attempts"] = 0
        return entry

    def mark_failure(
        self, video_id: str, error: str, max_attempts: int, counts: bool = True
    ) -> dict:
        """Record a failed attempt. `counts=False` is for outages that are not
        the episode's fault (archive.org throttling everyone): the error is
        noted but the attempt does not move it toward `parked`."""
        entry = self.upsert(video_id)
        if counts:
            entry["attempts"] = int(entry.get("attempts", 0)) + 1
        entry["last_error"] = error[:500]
        entry["last_attempt"] = _now()
        if entry["attempts"] >= max_attempts and entry.get("status") != "uploaded":
            entry["status"] = "parked"
        return entry

    def stale_encodings(self, kbps: int, channels: int) -> List[dict]:
        """Published episodes whose audio was not made at the current settings.

        An entry with no recorded settings predates this tracking, so it is
        treated as stale — which is exactly right for the episodes published
        before the bitrate was raised.
        """
        out = []
        for video_id, entry in self.videos.items():
            if entry.get("status") != "published" or not entry.get("audio_url"):
                continue
            if (
                entry.get("encoded_kbps") != kbps
                or entry.get("encoded_channels") != channels
            ):
                out.append(dict(entry, video_id=video_id))
        out.sort(key=lambda e: e.get("published") or "", reverse=True)
        return out

    def unpark(self, video_id: str) -> bool:
        entry = self.get(video_id)
        if not entry:
            return False
        entry["status"] = "uploaded" if entry.get("audio_url") else "queued"
        entry["attempts"] = 0
        entry.pop("last_error", None)
        return True
