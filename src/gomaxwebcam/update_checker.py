"""
update_checker.py -- Looks for a newer GoMaxWebcam release on GitHub.

Runs only when the user presses "Check for updates" in Settings; the app never
contacts the internet by itself.
"""

from __future__ import annotations

import logging
import re

import httpx

from gomaxwebcam import __version__

log = logging.getLogger("gomaxwebcam.update_checker")

RELEASES_URL = "https://api.github.com/repos/plactix/GoMaxWebcam/releases/latest"
RELEASES_PAGE = "https://github.com/plactix/GoMaxWebcam/releases"
REQUEST_TIMEOUT_S = 5.0


def _parse_version(version_str: str) -> tuple[int, ...]:
    """Parse a version string like 'v1.2.3' or '1.2.3' into a tuple of ints."""
    cleaned = version_str.lstrip("vV").strip()
    parts = re.split(r"[.\-]", cleaned)
    result = []
    for p in parts:
        try:
            result.append(int(p))
        except ValueError:
            break
    return tuple(result) if result else (0,)


async def fetch_latest_release(current_version: str = __version__) -> dict:
    """Compare this version with the latest release.

    Returns a dict with ``ok``, ``update_available``, ``current_version``,
    ``latest_version`` and ``url``. ``ok`` is False when GitHub is unreachable.
    """
    result = {
        "ok": False,
        "update_available": False,
        "current_version": current_version,
        "latest_version": "",
        "url": RELEASES_PAGE,
    }
    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_S, follow_redirects=True) as client:
            resp = await client.get(RELEASES_URL, headers={"Accept": "application/vnd.github+json"})
            resp.raise_for_status()
            tag = str(resp.json().get("tag_name", ""))
    except (httpx.HTTPError, ValueError) as exc:
        log.info("Update check failed: %r", exc)
        return result
    result["ok"] = bool(tag)
    result["latest_version"] = tag
    result["update_available"] = _parse_version(tag) > _parse_version(current_version)
    return result
