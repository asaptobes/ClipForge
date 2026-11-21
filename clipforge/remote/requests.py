"""Validation of the JSON a phone sends to create a job. Pure Python, no Qt."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

from ..core.captions import PRESETS as CAPTION_STYLES
from ..core.timecode import parse_timecode
from ..media import MediaError
from ..media.downloader import validate_url

ASPECTS = ("source", "9:16", "4:5", "1:1", "16:9")
REFRAMES = ("fill", "blur", "fit")
QUALITIES = ("best", "2160", "1440", "1080", "720", "480")
MAX_URL_LENGTH = 2048
MAX_SECONDS = 24 * 3600.0
_FIELDS = {"url", "start", "end", "quality", "aspect", "reframe", "captions",
           "caption_style", "trim_start", "trim_end"}


class RequestError(ValueError):
    """The request is invalid; ``str(exc)`` is safe to show on the phone."""


@dataclass
class JobRequest:
    url: str                              # normalised by downloader.validate_url
    start: Optional[float] = None         # download only this section (source seconds)
    end: Optional[float] = None
    quality: str = "1080"
    aspect: str = "9:16"
    reframe: str = "fill"
    captions: bool = False
    caption_style: str = "pop"
    trim_start: Optional[float] = None    # trim inside the downloaded file (its own seconds)
    trim_end: Optional[float] = None


def _seconds(value: Any, name: str) -> Optional[float]:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise RequestError(f"\"{name}\" must be a time.")
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        try:
            seconds = float(parse_timecode(value))
        except (ValueError, TypeError):
            raise RequestError(f"\"{name}\" is not a valid time (use 1:23 or seconds).") from None
    else:
        raise RequestError(f"\"{name}\" must be a time.")
    if seconds != seconds or not (0.0 <= seconds <= MAX_SECONDS):
        raise RequestError(f"\"{name}\" is out of range.")
    return seconds


def _choice(data: dict, key: str, allowed: tuple[str, ...], default: str) -> str:
    value = data.get(key, default)
    if not isinstance(value, str) or value not in allowed:
        raise RequestError(f"\"{key}\" must be one of: {', '.join(allowed)}.")
    return value


def validate_url_text(url: Any) -> str:
    """Normalised URL of a supported site or ``RequestError`` (never raises anything else)."""
    if not isinstance(url, str) or len(url) > MAX_URL_LENGTH:
        raise RequestError("Paste a video link.")
    try:
        return validate_url(url)
    except MediaError as exc:
        raise RequestError(str(exc)) from None


def parse_job_request(data: Any) -> JobRequest:
    if not isinstance(data, dict):
        raise RequestError("The request must be a JSON object.")
    unknown = sorted(set(data) - _FIELDS)
    if unknown:
        raise RequestError(f"Unknown field: {unknown[0][:40]}.")
    url = validate_url_text(data.get("url"))

    quality = data.get("quality", "1080")
    if isinstance(quality, int) and not isinstance(quality, bool):
        quality = str(quality)
    if not isinstance(quality, str) or not (
            quality in QUALITIES or (quality.isascii() and quality.isdigit()
                                     and 0 < int(quality) <= 8640)):
        raise RequestError("\"quality\" must be best or a height such as 1080.")

    captions = data.get("captions", False)
    if not isinstance(captions, bool):
        raise RequestError("\"captions\" must be true or false.")

    req = JobRequest(
        url=url,
        start=_seconds(data.get("start"), "start"),
        end=_seconds(data.get("end"), "end"),
        quality=quality,
        aspect=_choice(data, "aspect", ASPECTS, "9:16"),
        reframe=_choice(data, "reframe", REFRAMES, "fill"),
        captions=captions,
        caption_style=_choice(data, "caption_style", tuple(CAPTION_STYLES), "pop"),
        trim_start=_seconds(data.get("trim_start"), "trim_start"),
        trim_end=_seconds(data.get("trim_end"), "trim_end"),
    )
    if req.start is not None and req.end is not None and req.end - req.start < 0.5:
        raise RequestError("The section must be at least half a second long (end after start).")
    if (req.trim_start is not None and req.trim_end is not None
            and req.trim_end - req.trim_start < 0.2):
        raise RequestError("The trim range is too short (trim end must be after trim start).")
    return req
