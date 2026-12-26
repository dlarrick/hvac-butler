"""Hosted + bundled Advisor guide catalog with ETag caching and SHA-256 verification."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

from homeassistant.core import HomeAssistant

from .const import DEFAULT_ADVISOR_BASE_URL, DOMAIN, AdvisorGuideSource

_LOGGER = logging.getLogger(__name__)

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*\Z")
_SEMVER_RE = re.compile(r"^(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}\Z")
_PACKAGE_DIR = Path(__file__).resolve().parent
_BUNDLED_GUIDES_DIR = _PACKAGE_DIR / "advisor_guides"
_MANIFEST_PATH = _PACKAGE_DIR / "manifest.json"
_INTEGRATION_VERSION_CACHE: tuple[int, int, int] | None = None
_FETCH_TIMEOUT_SECONDS = 15

_BUNDLED_GUIDES: dict[str, dict[str, str]] = {
    "butler_house_tour": {
        "id": "butler_house_tour",
        "title": "HVAC Butler House Tour & Onboarding",
        "description": (
            "Guided onboarding or post-hardware-change re-tour that interviews the "
            "homeowner, discovers trackers/sensors/weather/calendars, populates the "
            "House Almanac and lean Butler Notebook, and schedules the next check-in."
        ),
        "file": "butler_house_tour.md",
    },
    "butler_habit_and_tuneup_review": {
        "id": "butler_habit_and_tuneup_review",
        "title": "HVAC Butler Habit, Telemetry & Seasonal Tune-Up",
        "description": (
            "Audit entity/sensor health (missing, renamed, stale, or newly added), "
            "presence history, journal/briefing logs, and rolling prompt/tool "
            "telemetry; enforce Notebook vs. Almanac vs. Calendar storage hygiene; "
            "swap seasonal Notebook guidance; and schedule the next seasonal check-in."
        ),
        "file": "butler_habit_and_tuneup_review.md",
    },
    "schedule_efficiency_audit": {
        "id": "schedule_efficiency_audit",
        "title": "7-Day Schedule & Efficiency Audit",
        "description": (
            "Audit and optimize 7-day native Home Assistant heating/cooling "
            "schedules across HVAC Fusion and/or HVAC Butler, keeping tractable "
            "plant-physics and metered-cost findings cleanly separated from "
            "refutable observed-behavior hypotheses and Almanac constraints."
        ),
        "file": "schedule_efficiency_audit.md",
    },
}


def safe_contained_path(root: Path, *rel_parts: str) -> Path | None:
    """Resolve `root / rel_parts` strictly inside `root`, rejecting symlinks/escapes."""
    if not rel_parts:
        return None
    for part in rel_parts:
        if (
            not isinstance(part, str)
            or not part
            or "\x00" in part
            or "/" in part
            or "\\" in part
            or part in (".", "..")
        ):
            return None
    try:
        resolved_root = root.resolve()
        candidate = root
        for part in rel_parts:
            candidate = candidate / part
            if candidate.is_symlink():
                return None
        resolved_candidate = candidate.resolve()
        if not resolved_candidate.is_relative_to(resolved_root):
            return None
        return resolved_candidate
    except OSError:
        return None


def _parse_semver(version_str: Any) -> tuple[int, int, int] | None:
    """Parse strict X.Y.Z semver string into a comparable 3-tuple."""
    if not isinstance(version_str, str) or not _SEMVER_RE.fullmatch(version_str):
        return None
    parts = version_str.split(".")
    return int(parts[0]), int(parts[1]), int(parts[2])


def _normalize_sha256(raw_sha: Any) -> str | None:
    """Validate and normalize a 64-character hex SHA-256 digest, or return None."""
    if not isinstance(raw_sha, str):
        return None
    normalized = raw_sha.strip().lower()
    return normalized if _SHA256_RE.fullmatch(normalized) else None


def _resolve_safe_skill_url(base_url: str, rel_url: Any) -> str | None:
    """Resolve a relative skill URL strictly within base_url (anti-SSRF/traversal)."""
    if not isinstance(rel_url, str) or not rel_url or rel_url != rel_url.strip():
        return None
    if any(ch in rel_url for ch in ("\r", "\n", "\t", "\\")) or rel_url.startswith("/"):
        return None

    parsed_rel = urlsplit(rel_url)
    if (
        parsed_rel.scheme
        or parsed_rel.netloc
        or parsed_rel.query
        or parsed_rel.fragment
    ):
        return None
    if ".." in parsed_rel.path.split("/"):
        return None

    normalized_base = base_url if base_url.endswith("/") else f"{base_url}/"
    parsed_base = urlsplit(normalized_base)
    if parsed_base.scheme not in ("http", "https") or not parsed_base.netloc:
        return None

    resolved = urljoin(normalized_base, rel_url)
    parsed_resolved = urlsplit(resolved)
    if (
        parsed_resolved.scheme != parsed_base.scheme
        or parsed_resolved.netloc != parsed_base.netloc
        or not parsed_resolved.path.startswith(parsed_base.path)
    ):
        return None
    return resolved


def read_installed_butler_version_sync() -> str:
    """Synchronously read the raw installed hvac_butler version from manifest.json."""
    try:
        manifest = json.loads(_MANIFEST_PATH.read_text(encoding="utf-8"))
        return str(manifest.get("version") or "0.0.0")
    except (OSError, json.JSONDecodeError):
        return "0.0.0"


async def async_get_installed_butler_version_str(hass: HomeAssistant) -> str:
    """Read installed hvac_butler version string off the event loop."""
    return await hass.async_add_executor_job(read_installed_butler_version_sync)


async def _async_get_installed_butler_version(
    hass: HomeAssistant,
) -> tuple[int, int, int] | None:
    """Resolve and cache installed hvac_butler semver tuple off the event loop."""
    global _INTEGRATION_VERSION_CACHE
    if _INTEGRATION_VERSION_CACHE is not None:
        return _INTEGRATION_VERSION_CACHE
    raw = await async_get_installed_butler_version_str(hass)
    parsed = _parse_semver(raw)
    if parsed is not None:
        _INTEGRATION_VERSION_CACHE = parsed
    return parsed


def get_advisor_cache_dir(hass: HomeAssistant | None) -> Path | None:
    """Return the local .storage cache directory for hosted Advisor guides."""
    if hass is None:
        return None
    config = getattr(hass, "config", None)
    path_fn = getattr(config, "path", None)
    if not callable(path_fn):
        return None
    try:
        candidate = path_fn(".storage", DOMAIN, "advisor")
    except Exception:  # noqa: BLE001 - safe under lightweight mock hass
        return None
    if isinstance(candidate, (str, os.PathLike)):
        return Path(candidate)
    return None


def _get_clientsession_safe(hass: HomeAssistant) -> Any | None:
    """Return HA's shared aiohttp ClientSession when available."""
    try:
        from homeassistant.helpers.aiohttp_client import async_get_clientsession

        return async_get_clientsession(hass)
    except Exception:  # noqa: BLE001 - safe under lightweight test hass
        return None


async def _fetch_with_etag(
    session: Any, url: str, cached_etag: str | None
) -> tuple[int, str | None, str | None]:
    """Perform conditional GET with If-None-Match ETag header (no redirects for anti-SSRF)."""
    headers: dict[str, str] = {}
    if cached_etag:
        headers["If-None-Match"] = cached_etag
    async with session.get(
        url,
        headers=headers,
        timeout=_FETCH_TIMEOUT_SECONDS,
        allow_redirects=False,
    ) as resp:
        new_etag = resp.headers.get("ETag")
        if resp.status == 304:
            return 304, None, new_etag or cached_etag
        if resp.status == 200:
            try:
                body = await resp.text(encoding="utf-8")
            except TypeError:
                body = await resp.text()
            return 200, body, new_etag
        return resp.status, None, new_etag


def _load_json_file(path: Path) -> Any | None:
    if not path.is_file() or path.is_symlink():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _write_text_file(path: Path, text: str) -> None:
    if path.is_symlink():
        raise OSError(f"Refusing to overwrite symlink {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        tmp_path.replace(path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _write_json_file(path: Path, obj: Any) -> None:
    _write_text_file(path, json.dumps(obj, indent=2, sort_keys=True))


def _read_contained_text(root: Path, *rel_parts: str) -> str | None:
    """Synchronously read UTF-8 text strictly within `root`, returning None on failure."""
    path = safe_contained_path(root, *rel_parts)
    if path is None or not path.is_file():
        return None
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        _LOGGER.debug("Failed reading advisor guide %s: %s", path, err)
        return None


def _is_skill_compatible(
    skill: dict[str, Any], installed_version: tuple[int, int, int] | None
) -> bool:
    """Return True if a hosted Advisor skill targets hvac_butler, matches version, and has valid SHA-256."""
    integrations = skill.get("integrations")
    if not isinstance(integrations, list) or DOMAIN not in integrations:
        return False
    if _normalize_sha256(skill.get("sha256")) is None:
        return False
    min_ver_raw = skill.get("min_butler_version")
    if min_ver_raw is None:
        return True
    min_ver = _parse_semver(min_ver_raw)
    if min_ver is None:
        return False
    if installed_version is None:
        return True
    return installed_version >= min_ver


async def _async_fetch_advisor_index(
    hass: HomeAssistant,
    base_url: str = DEFAULT_ADVISOR_BASE_URL,
) -> tuple[dict[str, Any] | None, AdvisorGuideSource]:
    """Fetch hosted advisor/v1/index.json with ETag caching, falling back to cache."""
    cache_dir = get_advisor_cache_dir(hass)
    index_path = cache_dir / "index.json" if cache_dir else None
    etags_path = cache_dir / "etags.json" if cache_dir else None

    etags: dict[str, Any] = {}
    if etags_path is not None:
        loaded_etags = await hass.async_add_executor_job(_load_json_file, etags_path)
        if isinstance(loaded_etags, dict):
            etags = loaded_etags

    cached_index = (
        await hass.async_add_executor_job(_load_json_file, index_path)
        if index_path is not None
        else None
    )
    source = AdvisorGuideSource.CACHED

    session = _get_clientsession_safe(hass)
    index_url = _resolve_safe_skill_url(base_url, "index.json")
    if session is not None and index_url is not None:
        cached_etag = etags.get("index.json") if cached_index is not None else None
        try:
            status, body, new_etag = await _fetch_with_etag(
                session, index_url, cached_etag
            )
            if status == 200 and body is not None:
                parsed = json.loads(body)
                if isinstance(parsed, dict) and isinstance(parsed.get("skills"), list):
                    cached_index = parsed
                    source = AdvisorGuideSource.REMOTE
                    if index_path is not None:
                        await hass.async_add_executor_job(
                            _write_text_file, index_path, body
                        )
                    if etags_path is not None and new_etag:
                        etags["index.json"] = new_etag
                        await hass.async_add_executor_job(
                            _write_json_file, etags_path, etags
                        )
            elif status == 304:
                source = AdvisorGuideSource.CACHED
                if etags_path is not None and new_etag and new_etag != cached_etag:
                    etags["index.json"] = new_etag
                    await hass.async_add_executor_job(
                        _write_json_file, etags_path, etags
                    )
            else:
                _LOGGER.warning(
                    "Unexpected HTTP %s fetching advisor index %s", status, index_url
                )
        except Exception as err:  # noqa: BLE001 - network errors fall back cleanly
            _LOGGER.debug(
                "Could not refresh hosted advisor index (%s); using cached/bundled fallback",
                err,
            )

    if isinstance(cached_index, dict) and isinstance(cached_index.get("skills"), list):
        return cached_index, source
    return None, AdvisorGuideSource.BUNDLED


def _build_guides_list(
    index_data: dict[str, Any] | None,
    idx_source: AdvisorGuideSource,
    installed_version: tuple[int, int, int] | None,
) -> list[dict[str, Any]]:
    """Build merged compatible guide metadata list from fetched index + bundled guides."""
    guides_by_id: dict[str, dict[str, Any]] = {}
    if index_data is not None:
        for raw_skill in index_data.get("skills", []):
            if not isinstance(raw_skill, dict):
                continue
            skill_id = raw_skill.get("id")
            if not isinstance(skill_id, str) or not _SLUG_RE.fullmatch(skill_id):
                continue
            if not _is_skill_compatible(raw_skill, installed_version):
                continue
            guides_by_id[skill_id] = {
                "id": skill_id,
                "title": str(raw_skill.get("title") or skill_id),
                "description": str(raw_skill.get("description") or ""),
                "source": idx_source.value,
            }

    for skill_id, meta in _BUNDLED_GUIDES.items():
        if skill_id not in guides_by_id:
            guides_by_id[skill_id] = {
                "id": skill_id,
                "title": meta["title"],
                "description": meta["description"],
                "source": AdvisorGuideSource.BUNDLED.value,
            }
    return [guides_by_id[k] for k in sorted(guides_by_id)]


async def async_list_advisor_guides(
    hass: HomeAssistant,
    base_url: str = DEFAULT_ADVISOR_BASE_URL,
) -> dict[str, Any]:
    """List compatible Advisor guides from hosted/cached index merged with bundled fallback."""
    installed_version = await _async_get_installed_butler_version(hass)
    index_data, idx_source = await _async_fetch_advisor_index(hass, base_url=base_url)

    return {
        "topic": "index",
        "index_source": idx_source.value
        if index_data is not None
        else AdvisorGuideSource.BUNDLED.value,
        "guides": _build_guides_list(index_data, idx_source, installed_version),
    }


async def async_get_advisor_guide(
    hass: HomeAssistant,
    topic: str = "index",
    base_url: str = DEFAULT_ADVISOR_BASE_URL,
) -> dict[str, Any]:
    """Return the Advisor guide index or Markdown content for a specific `topic`."""
    cleaned = str(topic or "index").strip().lower()
    if cleaned in ("", "index", "list"):
        return await async_list_advisor_guides(hass, base_url=base_url)
    if not _SLUG_RE.fullmatch(cleaned):
        return {"error": f"Invalid advisor guide topic {topic!r}."}

    installed_version = await _async_get_installed_butler_version(hass)
    index_data, idx_source = await _async_fetch_advisor_index(hass, base_url=base_url)

    if index_data is not None:
        url_template = index_data.get("url_template")
        skill = next(
            (
                s
                for s in index_data.get("skills", [])
                if isinstance(s, dict)
                and s.get("id") == cleaned
                and _is_skill_compatible(s, installed_version)
            ),
            None,
        )
        if skill is not None:
            expected_sha = _normalize_sha256(skill.get("sha256"))
            raw_rel_url = skill.get("url")
            if not raw_rel_url and isinstance(url_template, str):
                raw_rel_url = url_template.replace("{id}", cleaned)
            skill_url = _resolve_safe_skill_url(base_url, raw_rel_url)
            cache_dir = get_advisor_cache_dir(hass)
            cached_md_path = (
                safe_contained_path(cache_dir, "skills", f"{cleaned}.md")
                if cache_dir is not None
                else None
            )
            etags_path = cache_dir / "etags.json" if cache_dir is not None else None
            etags: dict[str, Any] = {}
            if etags_path is not None:
                loaded = await hass.async_add_executor_job(_load_json_file, etags_path)
                if isinstance(loaded, dict):
                    etags = loaded

            cached_text = (
                await hass.async_add_executor_job(
                    _read_contained_text, cache_dir, "skills", f"{cleaned}.md"
                )
                if cache_dir is not None
                else None
            )
            if (
                cached_text is not None
                and expected_sha is not None
                and hashlib.sha256(cached_text.encode("utf-8")).hexdigest()
                != expected_sha
            ):
                cached_text = None

            session = _get_clientsession_safe(hass)
            if (
                session is not None
                and skill_url is not None
                and expected_sha is not None
            ):
                etag_key = f"skills/{cleaned}.md"
                cached_etag = etags.get(etag_key) if cached_text is not None else None
                try:
                    status, body, new_etag = await _fetch_with_etag(
                        session, skill_url, cached_etag
                    )
                    if status == 200 and body is not None:
                        actual_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
                        if actual_sha == expected_sha:
                            if cached_md_path is not None:
                                await hass.async_add_executor_job(
                                    _write_text_file, cached_md_path, body
                                )
                            if etags_path is not None and new_etag:
                                etags[etag_key] = new_etag
                                await hass.async_add_executor_job(
                                    _write_json_file, etags_path, etags
                                )
                            return {
                                "topic": cleaned,
                                "title": str(skill.get("title") or cleaned),
                                "source": AdvisorGuideSource.REMOTE.value,
                                "content": body,
                            }
                        _LOGGER.warning(
                            "SHA-256 mismatch for hosted advisor guide %s; refusing unverified content",
                            cleaned,
                        )
                    elif status == 304 and cached_text is not None:
                        if (
                            etags_path is not None
                            and new_etag
                            and new_etag != cached_etag
                        ):
                            etags[etag_key] = new_etag
                            await hass.async_add_executor_job(
                                _write_json_file, etags_path, etags
                            )
                        return {
                            "topic": cleaned,
                            "title": str(skill.get("title") or cleaned),
                            "source": AdvisorGuideSource.CACHED.value,
                            "content": cached_text,
                        }
                except Exception as err:  # noqa: BLE001 - fall back to cached/bundled
                    _LOGGER.debug(
                        "Could not fetch hosted advisor guide %s (%s); falling back",
                        cleaned,
                        err,
                    )

            if cached_text is not None:
                return {
                    "topic": cleaned,
                    "title": str(skill.get("title") or cleaned),
                    "source": AdvisorGuideSource.CACHED.value,
                    "content": cached_text,
                }

    bundled_meta = _BUNDLED_GUIDES.get(cleaned)
    if bundled_meta is not None:
        bundled_text = await hass.async_add_executor_job(
            _read_contained_text, _BUNDLED_GUIDES_DIR, bundled_meta["file"]
        )
        if bundled_text is not None:
            return {
                "topic": cleaned,
                "title": bundled_meta["title"],
                "source": AdvisorGuideSource.BUNDLED.value,
                "content": bundled_text,
            }

    available_guides = _build_guides_list(index_data, idx_source, installed_version)
    return {
        "error": f"Unknown or unavailable advisor guide topic {topic!r}.",
        "available_topics": [g["id"] for g in available_guides],
    }
