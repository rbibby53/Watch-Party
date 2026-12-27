import json
import logging
import secrets
import sqlite3
import time
from urllib.parse import quote, urlencode

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse

from .config import get_settings
from .db import get_db, tx
from .templating import render

log = logging.getLogger(__name__)
router = APIRouter()
oauth = OAuth()
_registered = False


class LoginRequired(Exception):
    pass


class ReauthRequired(Exception):
    """The session is older than REAUTH_HOURS: go through the identity provider again so group membership is
    re-checked (silent while the Seraph session is alive). Someone removed from the access group is stopped there."""


def _client():
    global _registered
    s = get_settings()
    if not _registered:
        oauth.register(
            name="authentik",
            client_id=s.oidc_client_id,
            client_secret=s.oidc_client_secret,
            server_metadata_url=s.oidc_metadata_url,
            client_kwargs={"scope": s.oidc_scopes, "code_challenge_method": "S256"},
        )
        _registered = True
    return oauth.authentik


# ---------------------------------------------------------------- dependencies


def current_user(request: Request, db: sqlite3.Connection = Depends(get_db)) -> sqlite3.Row:
    uid = request.session.get("user_id")
    user = db.execute("SELECT * FROM users WHERE id=? AND is_active=1", (uid,)).fetchone() if uid else None
    if user is None:
        request.session.pop("user_id", None)
        raise LoginRequired()
    s = get_settings()
    if s.reauth_hours > 0 and time.time() - float(request.session.get("auth_at") or 0) > s.reauth_hours * 3600:
        raise ReauthRequired()
    request.state.user = user
    return user


def require_admin(request: Request, user: sqlite3.Row = Depends(current_user)) -> sqlite3.Row:
    if not user["is_admin"]:
        raise HTTPException(403, "Only the admin can do that.")
    return user


async def verify_csrf(request: Request) -> None:
    expected = request.session.get("csrf")
    sent = request.headers.get("x-csrf-token")
    if sent is None:
        form = await request.form()
        sent = form.get("csrf")
    if not expected or not sent or not secrets.compare_digest(str(sent), expected):
        raise HTTPException(400, "Form expired or invalid. Go back, refresh, and try again.")


# ---------------------------------------------------------------- user linking


def display_name(claims: dict) -> str:
    """What to call the person: their preferred name when the sign-in provider sends one (the OIDC
    `nickname` claim), else their full name. Some providers put the username in `nickname` (Authentik's
    default profile scope does), and without `preferred_username` this app takes the username from it;
    either way that is not a preferred name, so it is ignored."""
    nick = " ".join(str(claims.get("nickname") or "").split())[:40]
    username = str(claims.get("preferred_username") or "").strip()
    if nick and username and nick.lower() != username.lower():
        return nick
    return (claims.get("name") or "").strip()


def upsert_from_claims(db: sqlite3.Connection, claims: dict) -> int:
    s = get_settings()
    sub = claims.get("sub")
    if not sub:
        raise HTTPException(400, "The identity provider did not return a subject (sub).")
    username = claims.get("preferred_username") or claims.get("nickname")
    email = claims.get("email")
    name = display_name(claims) or username or email or "Friend"
    groups = claims.get(s.oidc_groups_claim)
    groups = groups if isinstance(groups, list) else None
    with tx(db):
        row = db.execute("SELECT id, is_admin FROM users WHERE sub=?", (sub,)).fetchone()
        if row is None and username:
            row = db.execute("SELECT id, is_admin FROM users WHERE sub IS NULL AND lower(username)=lower(?)", (username,)).fetchone()
        is_admin = row["is_admin"] if row else 0
        if groups is not None and s.oidc_admin_group:
            is_admin = int(s.oidc_admin_group in groups)
        if row is None:
            cur = db.execute(
                "INSERT INTO users(sub, username, display_name, email, is_admin, last_login) "
                "VALUES (?,?,?,?,?,datetime('now'))", (sub, username, name[:80], email, is_admin))
            return cur.lastrowid
        db.execute(
            "UPDATE users SET sub=?, username=?, display_name=?, email=?, is_admin=?, is_active=1, "
            "last_login=datetime('now') WHERE id=?", (sub, username, name[:80], email, is_admin, row["id"]))
        return row["id"]


# ---------------------------------------------------------------- routes


def _safe_next(nxt: str | None) -> str:
    # Local paths only. Control characters are refused too: browsers drop tabs/newlines, so "/\t/evil" would
    # otherwise turn into "//evil" if anything ever stopped percent-encoding the Location header.
    if (nxt and nxt.startswith("/") and not nxt.startswith("//") and "\\" not in nxt
            and not any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in nxt)):
        return nxt
    return "/"


@router.get("/login")
async def login(request: Request, next: str | None = None, canon: int = 0, db: sqlite3.Connection = Depends(get_db)):
    s = get_settings()
    # Start on the BASE_URL host, or the state cookie lands on the wrong host and the callback fails.
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    if not s.dev_mode and not canon and host and host.lower() != s.base_host:
        return RedirectResponse(f"{s.base_url}/login?canon=1&next={quote(_safe_next(next))}", status_code=307)
    request.session["next"] = _safe_next(next)
    if s.dev_mode:
        users = db.execute("SELECT * FROM users WHERE is_active=1 ORDER BY display_name").fetchall()
        return render(request, "dev_login.html", {"users": users})
    try:
        return await _client().authorize_redirect(request, s.base_url + "/auth/callback")
    except Exception as e:
        log.exception("OIDC discovery failed")
        return render(request, "error.html", {"title": "Can't reach sign-in", "detail": str(e)}, 502)


@router.get("/auth/callback")
async def callback(request: Request, db: sqlite3.Connection = Depends(get_db)):
    s = get_settings()
    client = _client()
    try:
        token = await client.authorize_access_token(request)
    except OAuthError as e:
        return render(request, "error.html", {"title": "Sign-in failed", "detail": e.description or e.error}, 400)
    claims = dict(token.get("userinfo") or {})
    try:
        claims.update({k: v for k, v in (await client.userinfo(token=token)).items() if v is not None})
    except Exception:
        log.debug("userinfo call failed; using id_token claims only", exc_info=True)
    if s.oidc_allowed_group and s.oidc_allowed_group not in (claims.get(s.oidc_groups_claim) or []):
        log.info("sign-in refused for %s: not in %s", claims.get("preferred_username"), s.oidc_allowed_group)
        return render(request, "error.html", {
            "title": "Not on the guest list",
            "detail": "Your account isn't in the group that can use this app. Ask the admin to add you.",
        }, 403)
    uid = upsert_from_claims(db, claims)
    nxt = request.session.pop("next", "/")
    request.session.clear()
    request.session["user_id"] = uid
    request.session["auth_at"] = time.time()
    log.info("signed in: %s", json.dumps(claims.get("preferred_username")))
    return RedirectResponse(_safe_next(nxt), status_code=303)


@router.post("/dev-login")
async def dev_login(request: Request, user_id: int | None = Form(None), new_name: str | None = Form(None),
                    db: sqlite3.Connection = Depends(get_db)):
    if not get_settings().dev_mode:
        raise HTTPException(404)
    if new_name and new_name.strip():
        first = db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
        uid = db.execute("INSERT INTO users(display_name, is_admin) VALUES (?, ?)",
                         (new_name.strip()[:80], int(first))).lastrowid
    elif user_id and db.execute("SELECT 1 FROM users WHERE id=?", (user_id,)).fetchone():
        uid = user_id
    else:
        raise HTTPException(400, "Pick someone")
    db.execute("UPDATE users SET last_login=datetime('now') WHERE id=?", (uid,))
    nxt = request.session.pop("next", "/")
    request.session.clear()
    request.session["user_id"] = uid
    request.session["auth_at"] = time.time()
    return RedirectResponse(_safe_next(nxt), status_code=303)


@router.post("/logout", dependencies=[Depends(verify_csrf)])
async def logout(request: Request):
    request.session.clear()
    s = get_settings()
    if s.dev_mode:
        return RedirectResponse("/login", status_code=303)
    try:
        end = (await _client().load_server_metadata()).get("end_session_endpoint")
    except Exception:
        end = None
    if end:
        return RedirectResponse(end + "?" + urlencode({"client_id": s.oidc_client_id,
                                                       "post_logout_redirect_uri": s.base_url + "/"}), status_code=303)
    return RedirectResponse("/", status_code=303)
