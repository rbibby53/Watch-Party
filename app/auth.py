import json
import logging
import secrets
import sqlite3
import time
from urllib.parse import quote, urlencode

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from joserfc import jwt
from joserfc.errors import InvalidKeyIdError
from joserfc.jwk import KeySet
from joserfc.jws import JWSRegistry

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
    """Go through the identity provider again (silent while the Seraph session is alive), so group membership is
    re-checked and someone removed from the access group is stopped there. Raised when the session is older than
    REAUTH_HOURS, or when the provider said the person signed out (back-channel logout)."""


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


API_PATHS = ("/api/",)


def is_page_load(request: Request) -> bool:
    """Whether the person opened this page themselves, as opposed to something a page fetched in the background
    or posted. Browsers say so in Sec-Fetch-Mode; without it, the path decides."""
    if request.method != "GET":
        return False
    mode = request.headers.get("sec-fetch-mode")
    return mode == "navigate" if mode else not request.url.path.startswith(API_PATHS)


def wants_json(request: Request) -> bool:
    """Whether the answer goes to a script (which can't follow a trip through sign-in) rather than to a page."""
    mode = request.headers.get("sec-fetch-mode")
    if mode:
        return mode != "navigate"
    return request.url.path.startswith(API_PATHS) or request.headers.get("accept", "").startswith("application/json")


def current_user(request: Request, db: sqlite3.Connection = Depends(get_db)) -> sqlite3.Row:
    uid = request.session.get("user_id")
    user = db.execute("SELECT * FROM users WHERE id=? AND is_active=1", (uid,)).fetchone() if uid else None
    if user is None:
        request.session.pop("user_id", None)
        raise LoginRequired()
    auth_at = float(request.session.get("auth_at") or 0)
    # The provider said this person signed out (or was deactivated) after this session began: no grace.
    if user["signed_out_at"] and auth_at <= user["signed_out_at"]:
        raise ReauthRequired()
    s = get_settings()
    age = time.time() - auth_at
    if s.reauth_hours > 0 and age > s.reauth_hours * 3600:
        # The re-check happens on a page load, where nothing is lost. Taps and form posts keep working until the
        # next one, but only for as long again, so a tab left open can't dodge the re-check for ever.
        if is_page_load(request) or age > 2 * s.reauth_hours * 3600:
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


def claim_groups(claims: dict) -> list[str] | None:
    """The person's groups from the configured claim, or None when the provider sent none. Some providers send a
    single group as a plain string."""
    groups = claims.get(get_settings().oidc_groups_claim)
    if isinstance(groups, str):
        groups = [groups]
    return [str(g) for g in groups] if isinstance(groups, list) else None


def upsert_from_claims(db: sqlite3.Connection, claims: dict) -> int:
    s = get_settings()
    sub = claims.get("sub")
    if not sub:
        raise HTTPException(400, "The identity provider did not return a subject (sub).")
    username = claims.get("preferred_username") or claims.get("nickname")
    email = claims.get("email")
    name = display_name(claims) or username or email or "Friend"
    full_name = " ".join(str(claims.get("name") or "").split())[:80] or None
    groups = claim_groups(claims)
    with tx(db):
        row = db.execute("SELECT id, is_admin FROM users WHERE sub=?", (sub,)).fetchone()
        if row is None and username:
            row = db.execute("SELECT id, is_admin FROM users WHERE sub IS NULL AND lower(username)=lower(?)", (username,)).fetchone()
        is_admin = row["is_admin"] if row else 0
        if groups is not None and s.oidc_admin_group:
            is_admin = int(s.oidc_admin_group in groups)
        if row is None:
            cur = db.execute(
                "INSERT INTO users(sub, username, display_name, full_name, email, is_admin, last_login) "
                "VALUES (?,?,?,?,?,?,datetime('now'))", (sub, username, name[:80], full_name, email, is_admin))
            return cur.lastrowid
        db.execute(
            "UPDATE users SET sub=?, username=?, display_name=?, full_name=COALESCE(?, full_name), email=?, is_admin=?, "
            "is_active=1, last_login=datetime('now') WHERE id=?",
            (sub, username, name[:80], full_name, email, is_admin, row["id"]))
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
    request.session.pop("signed_out", None)
    if s.dev_mode:
        users = db.execute("SELECT * FROM users WHERE is_active=1 ORDER BY display_name").fetchall()
        return render(request, "dev_login.html", {"users": users})
    try:
        return await _client().authorize_redirect(request, s.base_url + "/auth/callback")
    except Exception:
        log.exception("OIDC discovery failed")
        return _sign_in_error(request, "Can't reach sign-in",
                              "The sign-in service isn't answering right now. Try again in a minute.", 502)


def _sign_in_error(request: Request, title: str, detail: str, status: int):
    """An error page whose button starts sign-in again, keeping where the person was headed."""
    nxt = _safe_next(request.session.get("next"))
    return render(request, "error.html", {"title": title, "detail": detail,
                                          "retry_url": "/login" + (f"?next={quote(nxt)}" if nxt != "/" else "")}, status)


# What the provider's error codes mean, in plain words. Anything else shows the provider's own description.
_OAUTH_ERRORS = {
    "access_denied": "Sign-in was cancelled, or your account isn't allowed to use this app.",
    "mismatching_state": "That sign-in was started in another tab or took too long. Try again.",
    "invalid_grant": "That sign-in took too long or was already used. Try again.",
}


@router.get("/auth/callback")
async def callback(request: Request, db: sqlite3.Connection = Depends(get_db)):
    s = get_settings()
    # Opened by hand (a bookmark, the back button): there is nothing to finish, so start over.
    if "code" not in request.query_params and "error" not in request.query_params:
        return RedirectResponse("/login", status_code=303)
    client = _client()
    try:
        token = await client.authorize_access_token(request)
    except OAuthError as e:
        log.info("sign-in failed: %s %s", e.error, json.dumps(e.description))
        return _sign_in_error(request, "Sign-in failed",
                              _OAUTH_ERRORS.get(e.error) or e.description or "Try again.", 400)
    except Exception:
        log.exception("sign-in failed while talking to the provider")
        return _sign_in_error(request, "Can't reach sign-in",
                              "The sign-in service isn't answering right now. Try again in a minute.", 502)
    claims = dict(token.get("userinfo") or {})
    try:
        claims.update({k: v for k, v in (await client.userinfo(token=token)).items() if v is not None})
    except Exception:
        log.debug("userinfo call failed; using id_token claims only", exc_info=True)
    if s.oidc_allowed_group and s.oidc_allowed_group not in (claim_groups(claims) or []):
        log.info("sign-in refused for %s: not in %s", json.dumps(claims.get("preferred_username")), s.oidc_allowed_group)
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


# ---------------------------------------------------------------- back-channel logout

BACKCHANNEL_EVENT = "http://schemas.openid.net/event/backchannel-logout"


async def logout_token_claims(token: str) -> dict:
    """Check a logout token the way an ID token is checked (OpenID Connect Back-Channel Logout 1.0, section 2.6):
    signed by the provider's keys, issued by it, meant for this client, and carrying the logout event."""
    s = get_settings()
    client = _client()
    meta = await client.load_server_metadata()
    # Public-key signatures only: a token "signed" with none, or with a shared secret, is never accepted.
    algs = [a for a in (meta.get("id_token_signing_alg_values_supported") or ["RS256"])
            if a != "none" and not a.startswith("HS")]
    registry = JWSRegistry(algorithms=algs, strict_check_header=False)

    def decode(jwks):
        return jwt.decode(token, key=KeySet.import_key_set(jwks), registry=registry).claims

    try:
        claims = decode(await client.fetch_jwk_set())
    except InvalidKeyIdError:  # the provider rotated its signing key
        claims = decode(await client.fetch_jwk_set(force=True))
    aud = claims.get("aud")
    events = claims.get("events")
    now = time.time()
    if claims.get("iss") != meta.get("issuer"):
        raise ValueError("wrong issuer")
    if s.oidc_client_id not in (aud if isinstance(aud, list) else [aud]):
        raise ValueError("meant for another client")
    if not isinstance(events, dict) or BACKCHANNEL_EVENT not in events:
        raise ValueError("not a logout event")
    if "nonce" in claims:
        raise ValueError("carries a nonce, so it is not a logout token")
    if isinstance(claims.get("exp"), (int, float)) and claims["exp"] < now - 120:
        raise ValueError("expired")
    if isinstance(claims.get("iat"), (int, float)) and claims["iat"] > now + 300:
        raise ValueError("issued in the future")
    if not claims.get("sub"):
        raise ValueError("names no person (sub)")
    return claims


@router.post("/auth/backchannel-logout")
async def backchannel_logout(request: Request, db: sqlite3.Connection = Depends(get_db)):
    """The identity provider calls this, server to server, when someone signs out of it, is deactivated, or has
    their session ended. Their sessions here stop counting at once: the next request goes back through sign-in."""
    if not get_settings().oidc_issuer:
        raise HTTPException(404)
    no_store = {"Cache-Control": "no-store"}
    token = (await request.form()).get("logout_token")
    try:
        claims = await logout_token_claims(str(token or ""))
    except Exception as e:
        log.warning("back-channel logout refused: %s", e)
        return JSONResponse({"error": "invalid_request", "error_description": "Invalid logout token."},
                            status_code=400, headers=no_store)
    n = db.execute("UPDATE users SET signed_out_at=? WHERE sub=?", (time.time(), str(claims["sub"]))).rowcount
    log.info("back-channel logout for sub %s: %s", json.dumps(str(claims["sub"])),
             "sessions ended" if n else "nobody here by that subject")
    return JSONResponse({}, headers=no_store)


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
    # Remembered so the signed-out page stays put instead of forwarding straight back through sign-in, which
    # would be silent (and so undo the sign-out) while the provider's own session is still alive.
    request.session["signed_out"] = 1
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
