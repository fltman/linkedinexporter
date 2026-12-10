"""Shared helpers for the LinkedIn archive."""

import re
from datetime import datetime, timezone
from typing import Optional

ACTIVITY_RE = re.compile(r'urn:li:activity:(\d+)')

# Avatars, logos, video poster frames and UI chrome that show up in a post's
# <img> tags but are not part of the post's own media.
NON_CONTENT_IMAGE_MARKERS = (
    'profile-displayphoto', 'profile-picture', 'profile-framedphoto',
    'avatar', 'icon', 'company-logo', 'shrink_100_100', 'shrink_200_200',
    'videocover',
)


def activity_id(urn: str) -> Optional[int]:
    """Numeric part of an activity URN, or None."""
    match = ACTIVITY_RE.search(urn or '')
    return int(match.group(1)) if match else None


def urn_to_datetime(urn: str) -> Optional[datetime]:
    """LinkedIn activity IDs embed their creation time in the high bits."""
    aid = activity_id(urn)
    if aid is None:
        return None
    try:
        return datetime.fromtimestamp((aid >> 22) / 1000, timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def is_content_image(url: str) -> bool:
    """True for post media, False for avatars/logos/UI chrome."""
    if not url:
        return False
    low = url.lower()
    if not any(d in low for d in ('media.licdn.com', 'dms.licdn.com')):
        return False
    return not any(marker in low for marker in NON_CONTENT_IMAGE_MARKERS)


def clean_text(text: str) -> str:
    """Normalise whitespace and strip zero-width characters."""
    if not text:
        return ""
    text = text.replace('\u200b', '').replace('\xa0', ' ')
    return re.sub(r'\s+', ' ', text).strip()


def extract_hashtags(text: str) -> list:
    """Unique hashtags in document order, lowercased."""
    seen, out = set(), []
    for tag in re.findall(r'#\w+', text or ''):
        low = tag.lower()
        if low not in seen:
            seen.add(low)
            out.append(low)
    return out


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec='seconds')
