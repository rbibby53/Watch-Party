"""Seerr (Overseerr/Jellyseerr API) client: search, details, and whether a title is already in the library.
Seerr proxies TMDB, so no separate TMDB key is needed."""

import logging
from urllib.parse import quote

import httpx

from .config import get_settings

log = logging.getLogger(__name__)
IMG = "https://image.tmdb.org/t/p/"
AVAILABLE = {4, 5}  # Seerr MediaStatus: 4 partially available, 5 available


class SeerrError(Exception):
    pass


def _client() -> httpx.AsyncClient:
    s = get_settings()
    if not s.seerr_enabled:
        raise SeerrError("Search isn't set up (SEERR_URL / SEERR_API_KEY).")
    return httpx.AsyncClient(base_url=s.seerr_url, headers={"X-Api-Key": s.seerr_api_key}, timeout=12)


async def _get(path: str) -> dict:
    try:
        async with _client() as c:
            r = await c.get(path)
    except httpx.HTTPError as e:
        raise SeerrError(f"Couldn't reach Seerr: {e.__class__.__name__}") from e
    if r.status_code == 404:
        raise SeerrError("Not found")
    if r.status_code != 200:
        raise SeerrError(f"Seerr answered {r.status_code}")
    return r.json()


def _year(d: str | None) -> str | None:
    return d[:4] if d and len(d) >= 4 else None


def _summary(item: dict) -> dict:
    mt = item.get("mediaType")
    info = item.get("mediaInfo") or {}
    return {
        "media_type": mt,
        "tmdb_id": item.get("id"),
        "title": item.get("title") if mt == "movie" else item.get("name"),
        "year": _year(item.get("releaseDate") if mt == "movie" else item.get("firstAirDate")),
        "overview": item.get("overview") or "",
        "poster": item.get("posterPath"),
        "in_library": info.get("status") in AVAILABLE,
    }


async def search(query: str) -> list[dict]:
    data = await _get(f"/api/v1/search?query={quote(query.strip(), safe='')}&page=1&language=en")
    out = [_summary(i) for i in data.get("results", []) if i.get("mediaType") in ("movie", "tv")]
    return [o for o in out if o["title"]][:20]


async def details(media_type: str, tmdb_id: int) -> dict:
    if media_type not in ("movie", "tv"):
        raise SeerrError("Bad media type")
    d = await _get(f"/api/v1/{media_type}/{int(tmdb_id)}")
    info = d.get("mediaInfo") or {}
    return {
        "media_type": media_type,
        "tmdb_id": d.get("id") or tmdb_id,
        "title": d.get("title") if media_type == "movie" else d.get("name"),
        "year": _year(d.get("releaseDate") if media_type == "movie" else d.get("firstAirDate")),
        "overview": d.get("overview") or "",
        "poster": d.get("posterPath"),
        "backdrop": d.get("backdropPath"),
        "runtime": d.get("runtime") if media_type == "movie" else ((d.get("episodeRunTime") or [None])[0]),
        "seasons": d.get("numberOfSeasons") if media_type == "tv" else None,
        "genres": ", ".join(g["name"] for g in d.get("genres", [])[:3] if g.get("name")),
        "in_library": info.get("status") in AVAILABLE,
        "plex_url": info.get("mediaUrl") if info.get("status") in AVAILABLE else None,
    }


def refresh_library(con) -> int:
    """Re-check 'in library' for titles not checked recently. Runs in a worker thread."""
    import asyncio

    s = get_settings()
    rows = con.execute(
        "SELECT id, media_type, tmdb_id FROM titles WHERE tmdb_id IS NOT NULL AND status IN ('listed','watching') "
        "AND (checked_at IS NULL OR checked_at < datetime('now', ?)) LIMIT 200",
        (f"-{max(1, s.library_refresh_hours)} hours",),
    ).fetchall()
    changed = 0
    for r in rows:
        try:
            d = asyncio.run(details(r["media_type"], r["tmdb_id"]))
        except SeerrError as e:
            log.info("library refresh %s/%s: %s", r["media_type"], r["tmdb_id"], e)
            continue
        cur = con.execute(
            "UPDATE titles SET in_library=?, plex_url=?, checked_at=datetime('now') "
            "WHERE id=? AND (in_library IS NOT ? OR plex_url IS NOT ?)",
            (int(d["in_library"]), d["plex_url"], r["id"], int(d["in_library"]), d["plex_url"]),
        )
        changed += cur.rowcount
        con.execute("UPDATE titles SET checked_at=datetime('now') WHERE id=?", (r["id"],))
    return changed
