"""What the names of clips and recordings say: when it was played, what happens in the clip, and how good it is.

A clip is named apex_20261221_220611_c02499_46m10s_wipe_2knocks_elim.mp4: start of the recording (Steam's names hold
UTC), number of the clip's first chunk (only from older versions, when Steam had already deleted the start of the
recording), place in the recording, and what happens in it. "_new" at the end means that an older clip with that name
was open in a player or shows something else.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import re

CHUNK_SEC = 3.0  # Steam cuts its recordings into pieces of this length, and every clip starts with one of them

# kind of event -> (word in file names, one of them, several, points for "Best")
_KINDS = {
    "squad_wipe": ("wipe", "squad wipe", "squad wipes", 4),
    "knock": ("knock", "knock", "knocks", 3),
    "elimination": ("elim", "elim", "elims", 1),
    "assist": ("assist", "assist", "assists", 1),
}
_KIND_OF_WORD = {word: kind for kind, (word, *_rest) in _KINDS.items()}
_CLIP_RE = re.compile(r"^apex_(\d{8}_\d{6}(?:_.+?)??)_(?:c(\d+)_)?(\d+)m(\d\d)s_(.+?)(?:_new)?$")
_TAG_RE = re.compile(r"(\d*)(wipe|knock|elim|assist)s?")
_START_RE = re.compile(r"(\d{4})-?(\d\d)-?(\d\d)_(\d\d)-?(\d\d)-?(\d\d)")


@dataclass(frozen=True)
class ClipInfo:
    recording: str  # as in Steam's folder name, for example 20261221_220611
    start_sec: float  # where the clip starts in the recording
    name_sec: int  # the same as the name says it: without the part that Steam had deleted, if there is a chunk number
    counts: dict[str, int] = field(default_factory=dict)  # kind of event -> how often

    @property
    def start(self) -> datetime | None:
        """Local time at which the clip starts."""
        begin = recording_start(self.recording)
        return None if begin is None else begin + timedelta(seconds=self.start_sec)

    @property
    def title(self) -> str:
        """For example: Squad wipe + 2 knocks + elim"""
        parts = [
            f"{self.counts[kind]} {many}" if self.counts[kind] > 1 else one
            for kind, (_word, one, many, _points) in _KINDS.items()
            if self.counts.get(kind)
        ]
        text = " + ".join(parts) or "highlight"
        return text[0].upper() + text[1:]

    @property
    def score(self) -> int:
        return sum(_KINDS[kind][3] * count for kind, count in self.counts.items())


def parse_clip_name(name: str) -> ClipInfo | None:
    """Read a clip's file name, with or without .mp4. None if the app did not give the file its name."""
    m = _CLIP_RE.match(name.removesuffix(".mp4"))
    if m is None:
        return None
    recording, chunk, minutes, seconds, tags = m.groups()
    name_sec = int(minutes) * 60 + int(seconds)
    counts: dict[str, int] = {}
    for tag in tags.split("_"):
        t = _TAG_RE.fullmatch(tag)
        if t:
            counts[_KIND_OF_WORD[t[2]]] = int(t[1] or 1)
    return ClipInfo(recording, (int(chunk) - 1) * CHUNK_SEC if chunk else float(name_sec), name_sec, counts)


def recording_start(name: str) -> datetime | None:
    """Local start time of a recording, from the name of Steam's folder, of the clips folder or of a clip."""
    m = _START_RE.search(name)
    if m is None:
        return None
    try:
        return datetime(*map(int, m.groups()), tzinfo=timezone.utc).astimezone()
    except (ValueError, OverflowError, OSError):
        return None


def when_text(t: datetime) -> str:
    """For example: 22 Dec, 02:06"""
    return f"{t.day} {t:%b}, {t:%H:%M}"


def recording_label(name: str) -> str:
    """The local start time of a recording, or its name if that holds no time."""
    start = recording_start(name)
    return name if start is None else when_text(start)


def event_label(kind: str) -> str:
    """For example: Squad wipe"""
    one = _KINDS[kind][1] if kind in _KINDS else kind
    return one[0].upper() + one[1:]
