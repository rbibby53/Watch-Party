import asyncio
import contextlib
import logging
import re
import sqlite3
from pathlib import Path
from urllib.parse import quote

from fastapi import Body, Depends, FastAPI, Form, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from . import auth, backup, claude, db as dbm, picks, seerr
from .auth import current_user, require_admin, verify_csrf
from .config import get_settings
from .db import get_db, tx
from .templating import STATIC_DIR, color_of, flash, gravatar, initials, render

log = logging.getLogger("watch-party")
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

ACTIVE = ("listed", "watching")
# Link-preview fetchers (iMessage sends facebookexternalhit + Twitterbot).
PREVIEW_BOTS = re.compile(r"facebookexternalhit|facebot|twitterbot|slackbot|discordbot|telegrambot|whatsapp|linkedinbot|"
                          r"redditbot|embedly|pinterest|skypeuripreview|iframely|mastodon|bluesky|signal|google-pagerenderer|"
                          r"applebot|bot\b|preview", re.I)


# ---------------------------------------------------------------- helpers


def collecting_round(db) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM rounds WHERE status='collecting' ORDER BY id DESC LIMIT 1").fetchone()


def latest_round(db) -> sqlite3.Row | None:
    return db.execute("SELECT * FROM rounds ORDER BY id DESC LIMIT 1").fetchone()


def members(db) -> list[dict]:
    rows = db.execute("SELECT id, display_name, is_admin, sub, last_login, email FROM users WHERE is_active=1 "
                      "ORDER BY display_name COLLATE NOCASE")
    # pending = added by the admin ahead of time (no sign-in yet); linked by username at first sign-in
    return [{"id": r["id"], "name": r["display_name"], "initials": initials(r["display_name"]),
             "color": color_of(r["id"]), "admin": bool(r["is_admin"]),
             "pending": r["sub"] is None and r["last_login"] is None, "avatar": gravatar(r["email"])} for r in rows]


def setting(db, key: str, default: str = "") -> str:
    row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def rank_early(db) -> bool:
    """Admin setting: titles can be ranked (and show on the dashboard) while their round is still collecting."""
    return setting(db, "rank_while_collecting") == "1"


def open_rounds(db) -> str:
    """SQL condition on rounds r: whose titles can be ranked right now."""
    return "r.status IN ('ranking', 'collecting')" if rank_early(db) else "r.status = 'ranking'"


def rankable(db) -> str:
    return (f"FROM titles t JOIN rounds r ON r.id = t.round_id "
            f"WHERE {open_rounds(db)} AND t.status IN ('listed', 'watching')")


def on_dashboard(db) -> str:
    # Also titles being watched from a round that is still collecting (e.g. an ongoing show added as "already watching").
    return (f"FROM titles t JOIN rounds r ON r.id = t.round_id "
            f"WHERE ({open_rounds(db)} AND t.status IN ('listed', 'watching')) OR t.status = 'watching'")


def can_rate(db, t) -> bool:
    return t["round_status"] == "ranking" or (t["round_status"] == "collecting" and rank_early(db))


def groups(db, active: set[int] | None = None) -> list[dict]:
    out = {r["id"]: {"id": r["id"], "name": r["name"], "members": []}
           for r in db.execute("SELECT id, name FROM watch_groups ORDER BY name COLLATE NOCASE")}
    for r in db.execute("SELECT group_id, user_id FROM watch_group_members"):
        if r["group_id"] in out and (active is None or r["user_id"] in active):
            out[r["group_id"]]["members"].append(r["user_id"])
    return list(out.values())


def unrated_count(db, uid: int) -> int:
    return db.execute(f"SELECT COUNT(*) {rankable(db)} AND NOT EXISTS "
                      "(SELECT 1 FROM ratings x WHERE x.title_id = t.id AND x.user_id = ?)", (uid,)).fetchone()[0]


def page(request: Request, db, name: str, ctx: dict | None = None, status_code: int = 200):
    user = request.state.user
    base = {"unrated": unrated_count(db, user["id"]), "collecting": collecting_round(db), "rank_early": rank_early(db)}
    base.update(ctx or {})
    return render(request, name, base, status_code)


def get_title(db, tid: int) -> sqlite3.Row:
    t = db.execute("SELECT t.*, r.status AS round_status, r.name AS round_name, u.display_name AS added_by_name "
                   "FROM titles t JOIN rounds r ON r.id = t.round_id LEFT JOIN users u ON u.id = t.added_by "
                   "WHERE t.id = ?", (tid,)).fetchone()
    if t is None:
        raise HTTPException(404, "That title isn't on the list.")
    return t


def title_json(t: sqlite3.Row) -> dict:
    return {k: t[k] for k in ("id", "media_type", "tmdb_id", "title", "year", "poster", "runtime", "seasons",
                              "genres", "in_library", "status", "progress", "group_id")}


def back(request: Request, fallback: str = "/") -> RedirectResponse:
    ref = request.headers.get("referer") or ""
    s = get_settings()
    if ref.startswith(s.base_url + "/") or ref.startswith(f"{request.url.scheme}://{request.url.netloc}/"):
        return RedirectResponse(ref, status_code=303)
    return RedirectResponse(fallback, status_code=303)


# ---------------------------------------------------------------- background jobs


async def _backup_loop():
    while True:
        await asyncio.sleep(backup.seconds_until_next())
        try:
            await asyncio.to_thread(backup.run_backup)
        except Exception:
            log.exception("scheduled backup failed")


async def _library_loop():
    await asyncio.sleep(20)
    while True:
        def go():
            con = dbm.connect()
            try:
                return seerr.refresh_library(con)
            finally:
                con.close()
        try:
            n = await asyncio.to_thread(go)
            if n:
                log.info("library status changed for %d titles", n)
        except Exception:
            log.exception("library refresh failed")
        await asyncio.sleep(1800)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    s = get_settings()
    v = dbm.migrate()
    log.info("database schema v%d at %s", v, s.db_path)
    if s.dev_mode:
        log.warning("DEV_MODE is on: sign-in is bypassed. Never expose this instance.")
    tasks = []
    if s.backup_keep > 0:
        tasks.append(asyncio.create_task(_backup_loop()))
    if s.seerr_enabled:
        tasks.append(asyncio.create_task(_library_loop()))
    yield
    for t in tasks:
        t.cancel()


# ---------------------------------------------------------------- app


class AddTitle(BaseModel):
    media_type: str = Field(pattern="^(movie|tv)$")
    tmdb_id: int | None = None
    title: str | None = Field(None, max_length=200)
    year: str | None = Field(None, max_length=4)


class Rate(BaseModel):
    title_id: int
    score: int | None = Field(None, ge=1, le=10)


class Suggest(BaseModel):
    present: list[int] = Field(max_length=200)
    media_type: str = Field("all", pattern="^(all|movie|tv)$")
    library_only: bool = False
    mood: str = Field("", max_length=200)


class Flag(BaseModel):
    title_id: int
    flag: str | None = Field(None, pattern="^(need|skip)$")


def create_app() -> FastAPI:
    s = get_settings()
    app = FastAPI(title=s.app_name, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SessionMiddleware, secret_key=s.secret_key, session_cookie="wp_session",
                       max_age=60 * 60 * 24 * 30, same_site="lax", https_only=s.secure_cookies)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    app.include_router(auth.router)

    @app.exception_handler(auth.ReauthRequired)
    async def _reauth(request: Request, exc):
        # Re-check of the sign-in (silent while Seraph remembers them): daily on a page load, or at once when Seraph
        # says they signed out. In-page actions don't lose input: they get a 401 asking for a refresh, and the next
        # page load does the re-check.
        if auth.wants_json(request):
            return JSONResponse({"error": "Please refresh the page to keep going."}, status_code=401)
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        if request.method != "GET":
            ref = request.headers.get("referer", "")
            base = get_settings().base_url
            nxt = ref[len(base):] if ref.startswith(base + "/") else "/"
        return RedirectResponse(f"/login?next={quote(nxt, safe='/')}", status_code=303)

    @app.exception_handler(auth.LoginRequired)
    async def _login_required(request: Request, exc):
        if request.url.path.startswith("/api/") or request.method != "GET":
            return JSONResponse({"error": "Your sign-in expired. Refresh the page."}, status_code=401)
        nxt = request.url.path + (f"?{request.url.query}" if request.url.query else "")
        # A small public page instead of a bare redirect, so link previews can read the OG card.
        # People are forwarded by a meta refresh; preview bots (which may follow it) don't get one.
        # Someone who just signed out stays on it until they choose to sign in again.
        ua = request.headers.get("user-agent", "")
        signed_out = bool(request.session.get("signed_out"))
        return render(request, "splash.html", {"login_url": f"/login?next={quote(nxt, safe='/')}",
                                               "bot": bool(PREVIEW_BOTS.search(ua)),
                                               "signed_out": signed_out})

    # Also Starlette's own errors (unknown URL, wrong method), which otherwise came back as raw JSON.
    @app.exception_handler(StarletteHTTPException)
    async def _http_error(request: Request, exc: StarletteHTTPException):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
        titles = {403: "Not allowed", 404: "Not found", 400: "That didn't work", 409: "Already there",
                  405: "That didn't work"}
        # Starlette's stock wording ("Not Found", "Method Not Allowed") only repeats the title.
        stock = {404: ("Not Found", "That page doesn't exist. It may have been removed, or the link is wrong."),
                 405: ("Method Not Allowed", "That page can't be opened that way. Go back and use the buttons on the page.")}
        detail = exc.detail
        if exc.status_code in stock and detail == stock[exc.status_code][0]:
            detail = stock[exc.status_code][1]
        # A refused form (400/409) is fixed on the form itself, so offer the way back to it with what was typed.
        return render(request, "error.html", {"title": titles.get(exc.status_code, "Error"), "detail": detail,
                                              "back": exc.status_code in (400, 409) and request.method == "POST"},
                      exc.status_code)

    # Something missing or malformed in a request (a form posted without a field, /t/abc). FastAPI's default is raw JSON.
    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, exc: RequestValidationError):
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": "That didn't look right. Refresh the page and try again."}, status_code=422)
        if any(e.get("loc", ("",))[0] == "path" for e in exc.errors()):
            return render(request, "error.html", {"title": "Not found", "detail": "That page doesn't exist. It may have "
                                                  "been removed, or the link is wrong."}, 404)
        return render(request, "error.html", {"title": "That didn't work", "detail": "Something was missing from that "
                                              "form. Go back, check it, and try again.",
                                              "back": request.method == "POST"}, 422)

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        # HEAD (curl -I, link checkers) is answered like GET without a body; FastAPI routes are GET-only.
        head = request.method == "HEAD"
        if head:
            request.scope["method"] = "GET"
        resp = await call_next(request)
        if head:
            from starlette.responses import Response
            resp = Response(status_code=resp.status_code, headers={k: v for k, v in resp.headers.items()
                                                                   if k.lower() != "content-length"})
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        # Not for search engines. (The NPMplus host's own noindex switch is off: it drops link-preview bots.)
        resp.headers.setdefault("X-Robots-Tag", "noindex, nofollow")
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'self'; img-src 'self' data: https://image.tmdb.org https://www.gravatar.com https://secure.gravatar.com; "
                                "style-src 'self'; script-src 'self'; object-src 'none'; base-uri 'none'; "
                                "frame-ancestors 'none'; form-action 'self' " + s.oidc_issuer.split("/application")[0])
        return resp

    # ------------------------------------------------------------ plain routes

    @app.get("/healthz")
    def healthz(db=Depends(get_db)):
        db.execute("SELECT 1").fetchone()
        return {"ok": True}

    @app.get("/manifest.webmanifest")
    def manifest():
        return FileResponse(STATIC_DIR / "manifest.webmanifest", media_type="application/manifest+json")

    # ------------------------------------------------------------ dashboard

    @app.get("/")
    def dashboard(request: Request, user=Depends(current_user), db=Depends(get_db)):
        dash = on_dashboard(db)
        rows = db.execute(f"SELECT t.* {dash} ORDER BY t.title COLLATE NOCASE").fetchall()
        ids = [r["id"] for r in rows]
        ratings: dict[int, dict[int, int]] = {i: {} for i in ids}
        watchers: dict[int, list[int]] = {i: [] for i in ids}
        for r in db.execute(f"SELECT x.title_id, x.user_id, x.score FROM ratings x WHERE x.title_id IN "
                            f"(SELECT t.id {dash})"):
            ratings[r["title_id"]][r["user_id"]] = r["score"]
        for r in db.execute("SELECT title_id, user_id FROM watchers w JOIN titles t ON t.id = w.title_id "
                            "WHERE t.status = 'watching'"):
            if r["title_id"] in watchers:
                watchers[r["title_id"]].append(r["user_id"])
        flags: dict[int, dict[int, str]] = {i: {} for i in ids}
        for r in db.execute(f"SELECT title_id, user_id, flag FROM presence_flags WHERE title_id IN (SELECT t.id {dash})"):
            flags[r["title_id"]][r["user_id"]] = r["flag"]
        titles = [dict(title_json(r), ratings=ratings[r["id"]], watchers=watchers[r["id"]], flags=flags[r["id"]])
                  for r in rows]
        coll = collecting_round(db)
        coll_count = db.execute("SELECT COUNT(*) FROM titles WHERE round_id=?", (coll["id"],)).fetchone()[0] if coll else 0
        mem = members(db)
        data = {"me": user["id"], "members": mem, "titles": titles,
                "groups": [g for g in groups(db, {m["id"] for m in mem}) if g["members"]]}
        return page(request, db, "dashboard.html", {"data": data, "coll_count": coll_count,
                                                     "has_titles": any(t["status"] == "listed" for t in titles)})

    @app.post("/api/suggest", dependencies=[Depends(verify_csrf)])
    def suggest(body: Suggest, user=Depends(current_user), db=Depends(get_db)):
        """'Help us pick': Claude chooses up to three listed titles for the people watching (app/picks.py)."""
        if not s.ai_enabled:
            raise HTTPException(404, "The pick helper isn't set up on this server.")
        present = {m["id"] for m in members(db)} & set(body.present)
        if not present:
            raise HTTPException(400, "Someone has to be watching.")
        cands = picks.candidates(db, on_dashboard(db), present, body.media_type, body.library_only)
        if not cands:
            raise HTTPException(400, "Nothing on the list matches. Try another filter.")
        try:
            return picks.pick(cands, " ".join(body.mood.split()))
        except claude.Unavailable as e:
            raise HTTPException(503, str(e)) from e

    # ------------------------------------------------------------ collecting

    @app.get("/collect")
    def collect(request: Request, user=Depends(current_user), db=Depends(get_db)):
        coll = collecting_round(db)
        noms = []
        if coll:
            noms = db.execute("SELECT t.*, u.display_name AS added_by_name FROM titles t LEFT JOIN users u "
                              "ON u.id = t.added_by WHERE t.round_id = ? ORDER BY t.added_at DESC, t.id DESC",
                              (coll["id"],)).fetchall()
        return page(request, db, "collect.html", {"round": coll, "noms": noms, "latest": latest_round(db)})

    @app.get("/api/search")
    async def api_search(q: str = "", user=Depends(current_user), db=Depends(get_db)):
        q = q.strip()
        if len(q) < 2:
            return {"results": []}
        try:
            results = await seerr.search(q[:100])
        except seerr.SeerrError as e:
            raise HTTPException(502, str(e))
        listed = {(r["media_type"], r["tmdb_id"]): r["status"] for r in
                  db.execute("SELECT media_type, tmdb_id, status FROM titles WHERE tmdb_id IS NOT NULL")}
        for r in results:
            r["listed"] = listed.get((r["media_type"], r["tmdb_id"]))
        return {"results": results}

    @app.post("/api/titles", dependencies=[Depends(verify_csrf)])
    async def api_add(body: AddTitle, request: Request, user=Depends(current_user), db=Depends(get_db)):
        coll = collecting_round(db)
        rnd = coll or (latest_round(db) if user["is_admin"] else None)
        if rnd is None:
            raise HTTPException(403, "Suggestions are closed right now. The admin opens a new round to collect more.")
        if body.tmdb_id:
            dup = db.execute("SELECT id, title, status FROM titles WHERE media_type=? AND tmdb_id=?",
                             (body.media_type, body.tmdb_id)).fetchone()
            if dup:
                what = {"listed": "is already on the list", "watching": "is being watched right now",
                        "watched": "was already watched", "archived": "was taken off the list"}[dup["status"]]
                raise HTTPException(409, f"{dup['title']} {what}.")
            try:
                d = await seerr.details(body.media_type, body.tmdb_id)
            except seerr.SeerrError as e:
                raise HTTPException(502, f"Couldn't look that up: {e}")
        else:
            name = (body.title or "").strip()
            if not name:
                raise HTTPException(400, "Type a title.")
            if db.execute("SELECT 1 FROM titles WHERE media_type=? AND lower(title)=lower(?) AND status IN "
                          "('listed','watching')", (body.media_type, name)).fetchone():
                raise HTTPException(409, f"{name} is already on the list.")
            d = {"media_type": body.media_type, "tmdb_id": None, "title": name,
                 "year": (body.year or "").strip() or None}
        cols = ["round_id", "added_by", "media_type", "tmdb_id", "title", "year", "overview", "poster", "backdrop",
                "runtime", "seasons", "genres", "in_library", "plex_url"]
        vals = [rnd["id"], user["id"]] + [d.get(c) for c in cols[2:]]
        vals[cols.index("in_library")] = int(bool(d.get("in_library")))
        try:
            tid = db.execute(f"INSERT INTO titles({', '.join(cols)}, checked_at) VALUES "
                             f"({', '.join('?' * len(cols))}, datetime('now'))", vals).lastrowid
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"{d['title']} is already on the list.")
        log.info("%s added %s %r", user["display_name"], body.media_type, d["title"])
        return {"ok": True, "id": tid, "title": d["title"], "round": rnd["name"], "direct": coll is None,
                "media_type": body.media_type, "year": d.get("year"), "poster": d.get("poster"),
                "in_library": bool(d.get("in_library"))}

    @app.post("/titles/{tid}/remove", dependencies=[Depends(verify_csrf)])
    def remove_title(tid: int, request: Request, user=Depends(current_user), db=Depends(get_db)):
        t = get_title(db, tid)
        own = t["added_by"] == user["id"] and t["round_status"] == "collecting"
        if not (own or user["is_admin"]):
            raise HTTPException(403, "You can remove your own suggestions while the round is still collecting.")
        db.execute("DELETE FROM titles WHERE id=?", (tid,))
        flash(request, f"Removed {t['title']}.")
        return RedirectResponse("/collect" if t["round_status"] == "collecting" else "/", status_code=303)

    # ------------------------------------------------------------ ranking

    @app.get("/rank")
    def rank(request: Request, user=Depends(current_user), db=Depends(get_db)):
        rows = db.execute(f"SELECT t.*, x.score AS my_score {rankable(db).replace('WHERE', 'LEFT JOIN ratings x ON x.title_id = t.id AND x.user_id = ? WHERE')} "
                          "ORDER BY t.added_at, t.id", (user["id"],)).fetchall()
        mine = {r["title_id"]: r["flag"] for r in db.execute("SELECT title_id, flag FROM presence_flags WHERE user_id=?", (user["id"],))}
        items = [dict(title_json(r), overview=r["overview"], my_score=r["my_score"], my_flag=mine.get(r["id"])) for r in rows]
        return page(request, db, "rank.html", {"items": items})

    @app.post("/api/rate", dependencies=[Depends(verify_csrf)])
    def api_rate(body: Rate, user=Depends(current_user), db=Depends(get_db)):
        t = get_title(db, body.title_id)
        if not can_rate(db, t):
            raise HTTPException(400, "Ranking for this one hasn't opened yet.")
        if body.score is None:
            db.execute("DELETE FROM ratings WHERE user_id=? AND title_id=?", (user["id"], t["id"]))
        else:
            db.execute("INSERT INTO ratings(user_id, title_id, score) VALUES (?,?,?) ON CONFLICT(user_id, title_id) "
                       "DO UPDATE SET score=excluded.score, updated_at=datetime('now')",
                       (user["id"], t["id"], body.score))
        return {"ok": True, "unrated": unrated_count(db, user["id"])}

    def set_flag(db, uid: int, tid: int, flag: str | None) -> None:
        t = get_title(db, tid)
        if t["status"] not in ACTIVE:
            raise HTTPException(400, "That one isn't on the list any more.")
        if flag is None:
            db.execute("DELETE FROM presence_flags WHERE user_id=? AND title_id=?", (uid, tid))
        else:
            db.execute("INSERT INTO presence_flags(user_id, title_id, flag) VALUES (?,?,?) ON CONFLICT(user_id, title_id) "
                       "DO UPDATE SET flag=excluded.flag, updated_at=datetime('now')", (uid, tid, flag))

    @app.post("/api/flag", dependencies=[Depends(verify_csrf)])
    def api_flag(body: Flag, user=Depends(current_user), db=Depends(get_db)):
        set_flag(db, user["id"], body.title_id, body.flag)
        return {"ok": True}

    @app.post("/t/{tid}/flag", dependencies=[Depends(verify_csrf)])
    def form_flag(tid: int, request: Request, flag: str = Form(""), user=Depends(current_user), db=Depends(get_db)):
        if flag not in ("need", "skip", ""):
            raise HTTPException(400, "Unknown choice.")
        set_flag(db, user["id"], tid, flag or None)
        flash(request, {"need": "Saved: they'll wait for you.", "skip": "Saved: they can go ahead without you.",
                        "": "Cleared."}[flag])
        return RedirectResponse(f"/t/{tid}", status_code=303)

    @app.post("/t/{tid}/rate", dependencies=[Depends(verify_csrf)])
    def form_rate(tid: int, request: Request, score: int = Form(...), user=Depends(current_user), db=Depends(get_db)):
        if not 1 <= score <= 10:
            raise HTTPException(400, "Ratings go from 1 to 10.")
        api_rate(Rate(title_id=tid, score=score), user, db)
        flash(request, f"Saved your {score}/10.")
        return RedirectResponse(f"/t/{tid}", status_code=303)

    # ------------------------------------------------------------ one title

    @app.get("/t/{tid}")
    def title_page(tid: int, request: Request, user=Depends(current_user), db=Depends(get_db)):
        t = get_title(db, tid)
        mem = members(db)
        ratings = {r["user_id"]: r["score"] for r in db.execute("SELECT user_id, score FROM ratings WHERE title_id=?", (tid,))}
        flags = {r["user_id"]: r["flag"] for r in db.execute("SELECT user_id, flag FROM presence_flags WHERE title_id=?", (tid,))}
        watching = [r["user_id"] for r in db.execute("SELECT user_id FROM watchers WHERE title_id=?", (tid,))]
        preset = set(watching)
        if not preset:
            want = request.query_params.get("with", "")
            preset = {int(x) for x in want.split(",") if x.isdigit()} or {user["id"]}
        scores = [v for v in ratings.values()]
        avg = round(sum(scores) / len(scores), 1) if scores else None
        grps = [g for g in groups(db, {m["id"] for m in mem}) if g["members"]]
        group_id = t["group_id"]
        if group_id is None and t["status"] != "watching" and request.query_params.get("group", "").isdigit():
            group_id = int(request.query_params["group"])
            g = next((g for g in grps if g["id"] == group_id), None)
            if g:
                preset = set(g["members"])
        group_name = next((g["name"] for g in grps if g["id"] == t["group_id"]), None)
        return page(request, db, "title.html", {"t": t, "members": mem, "ratings": ratings, "watching": watching,
                                                 "preset": preset, "avg": avg, "groups": grps, "can_rate": can_rate(db, t),
                                                 "group_id": group_id, "group_name": group_name, "flags": flags,
                                                 "needers": [u for u, f in flags.items() if f == "need"]})

    @app.post("/t/{tid}/watch", dependencies=[Depends(verify_csrf)])
    def start_watching(tid: int, request: Request, user_ids: list[int] = Form([]), group_id: str = Form(""),
                       user=Depends(current_user), db=Depends(get_db)):
        t = get_title(db, tid)
        if t["status"] not in ACTIVE:
            raise HTTPException(400, "Put it back on the list first.")
        valid = {m["id"] for m in members(db)}
        gid = int(group_id) if group_id.isdigit() else None
        if gid is not None:
            g = next((g for g in groups(db, valid) if g["id"] == gid), None)
            if g is None:
                raise HTTPException(400, "That group doesn't exist any more.")
            if not user_ids:
                user_ids = g["members"]
        chosen = [u for u in dict.fromkeys(user_ids) if u in valid]
        if not chosen:
            raise HTTPException(400, "Pick at least one person who's watching.")
        with tx(db):
            db.execute("UPDATE titles SET status='watching', started_at=COALESCE(started_at, datetime('now')), "
                       "finished_at=NULL, group_id=? WHERE id=?", (gid, tid))
            db.execute("DELETE FROM watchers WHERE title_id=?", (tid,))
            db.executemany("INSERT INTO watchers(title_id, user_id) VALUES (?,?)", [(tid, u) for u in chosen])
        flash(request, f"Now watching {t['title']}.")
        return RedirectResponse(f"/t/{tid}", status_code=303)

    @app.post("/t/{tid}/progress", dependencies=[Depends(verify_csrf)])
    def set_progress(tid: int, request: Request, progress: str = Form(""), user=Depends(current_user), db=Depends(get_db)):
        get_title(db, tid)
        db.execute("UPDATE titles SET progress=? WHERE id=?", (progress.strip()[:60] or None, tid))
        flash(request, "Progress saved.")
        return back(request, f"/t/{tid}")

    @app.post("/t/{tid}/finish", dependencies=[Depends(verify_csrf)])
    def finish(tid: int, request: Request, user=Depends(current_user), db=Depends(get_db)):
        t = get_title(db, tid)
        if t["status"] != "watching":
            raise HTTPException(400, "It isn't being watched.")
        db.execute("UPDATE titles SET status='watched', finished_at=datetime('now') WHERE id=?", (tid,))
        flash(request, f"Finished {t['title']}. Nice.")
        return RedirectResponse("/", status_code=303)

    @app.post("/t/{tid}/stop", dependencies=[Depends(verify_csrf)])
    def stop(tid: int, request: Request, user=Depends(current_user), db=Depends(get_db)):
        t = get_title(db, tid)
        with tx(db):
            db.execute("UPDATE titles SET status='listed', started_at=NULL, progress=NULL, group_id=NULL WHERE id=?", (tid,))
            db.execute("DELETE FROM watchers WHERE title_id=?", (tid,))
        flash(request, f"{t['title']} is back on the list.")
        return RedirectResponse(f"/t/{tid}", status_code=303)

    @app.post("/t/{tid}/relist", dependencies=[Depends(verify_csrf)])
    def relist(tid: int, request: Request, user=Depends(require_admin), db=Depends(get_db)):
        t = get_title(db, tid)
        with tx(db):
            db.execute("UPDATE titles SET status='listed', started_at=NULL, finished_at=NULL, progress=NULL, group_id=NULL "
                       "WHERE id=?", (tid,))
            db.execute("DELETE FROM watchers WHERE title_id=?", (tid,))
        flash(request, f"{t['title']} is back on the list.")
        return RedirectResponse(f"/t/{tid}", status_code=303)

    @app.post("/t/{tid}/archive", dependencies=[Depends(verify_csrf)])
    def archive(tid: int, request: Request, user=Depends(require_admin), db=Depends(get_db)):
        t = get_title(db, tid)
        with tx(db):
            db.execute("UPDATE titles SET status='archived' WHERE id=?", (tid,))
            db.execute("DELETE FROM watchers WHERE title_id=?", (tid,))
        flash(request, f"Took {t['title']} off the list. Its ratings are kept; put it back from Watched & removed.")
        return RedirectResponse("/", status_code=303)

    # ------------------------------------------------------------ history

    @app.get("/watched")
    def watched(request: Request, user=Depends(current_user), db=Depends(get_db)):
        rows = db.execute("SELECT * FROM titles WHERE status IN ('watched','archived') "
                          "ORDER BY status = 'archived', COALESCE(finished_at, added_at) DESC").fetchall()
        who: dict[int, list[str]] = {}
        for r in db.execute("SELECT w.title_id, u.display_name FROM watchers w JOIN users u ON u.id = w.user_id "
                            "ORDER BY u.display_name"):
            who.setdefault(r["title_id"], []).append(r["display_name"])
        avg = {r["title_id"]: round(r["a"], 1) for r in
               db.execute("SELECT title_id, AVG(score) AS a FROM ratings GROUP BY title_id")}
        gnames = {g["id"]: g["name"] for g in groups(db)}
        return page(request, db, "watched.html", {"rows": rows, "who": who, "avg": avg, "gnames": gnames})

    # ------------------------------------------------------------ groups (everyone can see and use them; only admins manage them, Ryan 2026-12-07)

    def _save_group(db, gid: int | None, name: str, user_ids: list[int], uid: int) -> None:
        name = name.strip()[:60]
        if not name:
            raise HTTPException(400, "Give the group a name.")
        valid = {m["id"] for m in members(db)}
        chosen = [u for u in dict.fromkeys(user_ids) if u in valid]
        if not chosen:
            raise HTTPException(400, "Pick at least one person for the group.")
        try:
            with tx(db):
                if gid is None:
                    gid = db.execute("INSERT INTO watch_groups(name, created_by) VALUES (?,?)", (name, uid)).lastrowid
                else:
                    if not db.execute("SELECT 1 FROM watch_groups WHERE id=?", (gid,)).fetchone():
                        raise HTTPException(404, "That group doesn't exist.")
                    db.execute("UPDATE watch_groups SET name=? WHERE id=?", (name, gid))
                    # hidden members stay in the group; only the visible ones are edited here
                    db.execute(f"DELETE FROM watch_group_members WHERE group_id=? AND user_id IN "
                               f"({','.join('?' * len(valid))})", (gid, *valid))
                db.executemany("INSERT OR IGNORE INTO watch_group_members(group_id, user_id) VALUES (?,?)",
                               [(gid, u) for u in chosen])
        except sqlite3.IntegrityError:
            raise HTTPException(409, f"There's already a group called {name}.")

    @app.get("/groups")
    def groups_page(request: Request, user=Depends(current_user), db=Depends(get_db)):
        mem = members(db)
        return page(request, db, "groups.html", {"groups": groups(db, {m["id"] for m in mem}), "members": mem})

    @app.post("/groups", dependencies=[Depends(verify_csrf)])
    def group_create(request: Request, name: str = Form(""), user_ids: list[int] = Form([]),
                     user=Depends(require_admin), db=Depends(get_db)):
        _save_group(db, None, name, user_ids, user["id"])
        flash(request, f"Made the group {name.strip()}.")
        return RedirectResponse("/groups", status_code=303)

    @app.post("/groups/{gid}", dependencies=[Depends(verify_csrf)])
    def group_update(gid: int, request: Request, name: str = Form(""), user_ids: list[int] = Form([]),
                     user=Depends(require_admin), db=Depends(get_db)):
        _save_group(db, gid, name, user_ids, user["id"])
        flash(request, f"Saved {name.strip()}.")
        return RedirectResponse("/groups", status_code=303)

    @app.post("/groups/{gid}/delete", dependencies=[Depends(verify_csrf)])
    def group_delete(gid: int, request: Request, user=Depends(require_admin), db=Depends(get_db)):
        db.execute("DELETE FROM watch_groups WHERE id=?", (gid,))
        flash(request, "Group deleted. Anything it was watching keeps its people.")
        return RedirectResponse("/groups", status_code=303)

    # ------------------------------------------------------------ admin

    @app.get("/admin")
    def admin(request: Request, user=Depends(require_admin), db=Depends(get_db)):
        rounds = db.execute("SELECT r.*, (SELECT COUNT(*) FROM titles t WHERE t.round_id = r.id) AS n "
                            "FROM rounds r ORDER BY r.id DESC").fetchall()
        total = db.execute(f"SELECT COUNT(*) {rankable(db)}").fetchone()[0]
        people = db.execute(f"SELECT u.*, (SELECT COUNT(*) FROM ratings x JOIN titles t ON t.id = x.title_id "
                            f"JOIN rounds r ON r.id = t.round_id WHERE x.user_id = u.id AND {open_rounds(db)} "
                            f"AND t.status IN ('listed','watching')) AS rated FROM users u "
                            f"ORDER BY u.is_active DESC, u.display_name COLLATE NOCASE").fetchall()
        backups = sorted((p.name for p in backup.backup_dir().glob("watch-party-*.db.gz")), reverse=True)[:5]
        return page(request, db, "admin.html", {"rounds": rounds, "people": people, "total": total,
                                                 "backups": backups})

    @app.post("/admin/round/done", dependencies=[Depends(verify_csrf)])
    def round_done(request: Request, user=Depends(require_admin), db=Depends(get_db)):
        coll = collecting_round(db)
        if coll is None:
            raise HTTPException(400, "No round is collecting.")
        n = db.execute("SELECT COUNT(*) FROM titles WHERE round_id=?", (coll["id"],)).fetchone()[0]
        if n == 0:
            raise HTTPException(400, "Nothing has been suggested yet.")
        db.execute("UPDATE rounds SET status='ranking', ranking_at=datetime('now') WHERE id=?", (coll["id"],))
        log.info("%s closed collecting for %s (%d titles)", user["display_name"], coll["name"], n)
        flash(request, f"Collecting is done. Everyone can rank the {n} titles now.")
        return RedirectResponse("/rank", status_code=303)

    @app.post("/admin/settings/rank-early", dependencies=[Depends(verify_csrf)])
    def toggle_rank_early(request: Request, user=Depends(require_admin), db=Depends(get_db)):
        on = not rank_early(db)
        db.execute("INSERT INTO settings(key, value) VALUES ('rank_while_collecting', ?) "
                   "ON CONFLICT(key) DO UPDATE SET value=excluded.value", ("1" if on else "0",))
        flash(request, "People can rank suggestions as soon as they are added." if on else
              "Ranking now waits until you click Done.")
        return RedirectResponse("/admin", status_code=303)

    @app.post("/admin/round/new", dependencies=[Depends(verify_csrf)])
    def round_new(request: Request, name: str = Form(""), user=Depends(require_admin), db=Depends(get_db)):
        if collecting_round(db):
            raise HTTPException(400, "A round is already collecting.")
        n = db.execute("SELECT COUNT(*) FROM rounds").fetchone()[0] + 1
        db.execute("INSERT INTO rounds(name, status) VALUES (?, 'collecting')", (name.strip()[:60] or f"Round {n}",))
        flash(request, "New round open. Everyone can suggest titles again.")
        return RedirectResponse("/collect", status_code=303)

    @app.post("/admin/users", dependencies=[Depends(verify_csrf)])
    def add_person(request: Request, name: str = Form(""), username: str = Form(""),
                   user=Depends(require_admin), db=Depends(get_db)):
        """Pre-make someone (for groups) before their first sign-in. Their sign-in links to this row by username."""
        name, username = name.strip()[:80], username.strip().lower()[:150]
        if not name or not re.fullmatch(r"[a-z0-9._@+-]+", username):
            raise HTTPException(400, "Give a name and their Seraph username (e.g. jamie.lee).")
        if db.execute("SELECT 1 FROM users WHERE lower(username)=?", (username,)).fetchone():
            raise HTTPException(409, f"{username} is already here.")
        db.execute("INSERT INTO users(display_name, username) VALUES (?,?)", (name, username))
        flash(request, f"Added {name}. They can be put in groups now; their sign-in links up automatically.")
        return RedirectResponse("/admin", status_code=303)

    @app.post("/admin/users/{uid}/delete", dependencies=[Depends(verify_csrf)])
    def delete_person(uid: int, request: Request, user=Depends(require_admin), db=Depends(get_db)):
        row = db.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
        if row is None or row["sub"] is not None or row["last_login"] is not None:
            raise HTTPException(400, "Only people who never signed in can be removed. Hide others instead.")
        db.execute("DELETE FROM users WHERE id=?", (uid,))
        flash(request, f"Removed {row['display_name']}.")
        return RedirectResponse("/admin", status_code=303)

    @app.post("/admin/users/{uid}/active", dependencies=[Depends(verify_csrf)])
    def toggle_user(uid: int, request: Request, user=Depends(require_admin), db=Depends(get_db)):
        if uid == user["id"]:
            raise HTTPException(400, "You can't hide yourself.")
        db.execute("UPDATE users SET is_active = 1 - is_active WHERE id=?", (uid,))
        return RedirectResponse("/admin", status_code=303)

    @app.post("/admin/backup", dependencies=[Depends(verify_csrf)])
    async def backup_now(request: Request, user=Depends(require_admin)):
        p = await asyncio.to_thread(backup.run_backup)
        flash(request, f"Backup written: {p.name}")
        return RedirectResponse("/admin", status_code=303)

    return app


app = create_app()
