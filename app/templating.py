import hashlib
import secrets
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.templating import Jinja2Templates

from .config import get_settings

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
STATIC_DIR = Path(__file__).parent / "static"
IMG = "https://image.tmdb.org/t/p/"
PALETTE_SIZE = 12


def _asset_version() -> str:
    h = hashlib.sha256()
    for f in sorted(STATIC_DIR.rglob("*")):
        if f.is_file():
            h.update(f.name.encode())
            h.update(f.read_bytes())
    return h.hexdigest()[:10]


ASSET_VERSION = _asset_version()


def csrf_token(request: Request) -> str:
    tok = request.session.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(32)
        request.session["csrf"] = tok
    return tok


def color_of(uid: int | None) -> str:
    """CSS class c0..c11 (colors live in app.css; the CSP blocks inline styles)."""
    return f"c{(uid or 0) % PALETTE_SIZE}"


def gravatar(email: str | None, px: int = 80) -> str | None:
    """Gravatar URL (SHA-256 of the trimmed, lower-cased email, so the address itself is never sent). d=blank returns a
    transparent image for people without one, so the coloured initials underneath stay visible."""
    if not email or "@" not in email:
        return None
    return f"https://www.gravatar.com/avatar/{hashlib.sha256(email.strip().lower().encode()).hexdigest()}?s={px}&d=blank&r=pg"


def initials(name: str | None) -> str:
    parts = [p for p in (name or "?").replace(".", " ").split() if p]
    if not parts:
        return "?"
    return (parts[0][0] + (parts[-1][0] if len(parts) > 1 else "")).upper()


def poster(path: str | None, size: str = "w342") -> str | None:
    return IMG + size + path if path else None


def local(ts: str | None, fmt: str = "%b %-d, %Y") -> str:
    """SQLite datetime('now') strings are UTC."""
    if not ts:
        return ""
    dt = datetime.fromisoformat(ts).replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo(get_settings().timezone)).strftime(fmt)


def runtime(minutes: int | None) -> str:
    if not minutes:
        return ""
    h, m = divmod(int(minutes), 60)
    return f"{h}h {m}m" if h else f"{m}m"


templates.env.globals.update(V=ASSET_VERSION, color_of=color_of, initials=initials, gravatar=gravatar)
templates.env.filters.update(poster=poster, local=local, runtime=runtime)


def render(request: Request, name: str, ctx: dict | None = None, status_code: int = 200):
    base = {
        "user": getattr(request.state, "user", None),
        "csrf": csrf_token(request),
        "settings": get_settings(),
        "flash": request.session.pop("flash", None),
        "path": request.url.path,
    }
    base.update(ctx or {})
    return templates.TemplateResponse(request, name, base, status_code=status_code)


def flash(request: Request, message: str, kind: str = "ok") -> None:
    request.session["flash"] = {"message": message, "kind": kind}
