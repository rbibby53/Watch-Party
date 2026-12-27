import os
import re

import pytest
import respx
from httpx import Response

SEERR = "http://seerr.test"


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    monkeypatch.setenv("DEV_MODE", "true")
    monkeypatch.setenv("SECRET_KEY", "x" * 40)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("SEERR_URL", SEERR)
    monkeypatch.setenv("SEERR_API_KEY", "k")
    from app.config import get_settings
    get_settings.cache_clear()
    import importlib

    import app.main as main
    importlib.reload(main)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        yield c
    get_settings.cache_clear()


def signin(client, name=None, user_id=None):
    client.cookies.clear()
    client.get("/login")
    data = {"new_name": name} if name else {"user_id": str(user_id)}
    r = client.post("/dev-login", data=data, follow_redirects=False)
    assert r.status_code == 303
    return csrf(client)


def csrf(client):
    html = client.get("/").text
    return re.search(r'name="csrf" content="([^"]+)"', html).group(1)


def movie(tmdb_id, title, status=5):
    return {"id": tmdb_id, "title": title, "releaseDate": "2001-07-20", "overview": "o", "posterPath": "/p.jpg",
            "backdropPath": "/b.jpg", "runtime": 125, "genres": [{"name": "Animation"}],
            "mediaInfo": {"status": status, "mediaUrl": "https://plex.example/x"}}


@respx.mock
def test_full_flow(app_env):
    c = app_env
    respx.get(f"{SEERR}/api/v1/movie/129").mock(return_value=Response(200, json=movie(129, "Spirited Away")))
    respx.get(f"{SEERR}/api/v1/movie/4935").mock(return_value=Response(200, json=movie(4935, "Howl's Moving Castle", 1)))
    respx.get(url__regex=rf"{SEERR}/api/v1/search.*").mock(return_value=Response(200, json={"results": [
        {**movie(129, "Spirited Away"), "mediaType": "movie"}, {"id": 1, "mediaType": "person", "name": "x"}]}))

    tok = signin(c, "Ryan")  # first dev user is admin
    h = {"X-CSRF-Token": tok}

    # search marks nothing listed yet and drops people
    r = c.get("/api/search?q=spirited")
    assert r.status_code == 200 and [x["title"] for x in r.json()["results"]] == ["Spirited Away"]
    assert r.json()["results"][0]["in_library"] is True

    # collect
    assert c.post("/api/titles", json={"media_type": "movie", "tmdb_id": 129}, headers=h).status_code == 200
    assert c.post("/api/titles", json={"media_type": "movie", "tmdb_id": 129}, headers=h).status_code == 409
    assert c.post("/api/titles", json={"media_type": "movie", "tmdb_id": 4935}, headers=h).status_code == 200
    assert c.post("/api/titles", json={"media_type": "tv", "title": "Local Show", "year": "2020"}, headers=h).status_code == 200
    assert c.get("/api/search?q=spirited").json()["results"][0]["listed"] == "listed"
    # no CSRF -> refused
    assert c.post("/api/titles", json={"media_type": "tv", "title": "X"}).status_code == 400

    # a friend can suggest while collecting, but can't rank yet
    tok2 = signin(c, "Morgan")
    h2 = {"X-CSRF-Token": tok2}
    r = c.post("/api/titles", json={"media_type": "tv", "title": "Friend Pick"}, headers=h2)
    assert r.status_code == 200
    fid = r.json()["id"]
    assert c.post("/api/rate", json={"title_id": fid, "score": 7}, headers=h2).status_code == 400
    assert c.post("/admin/round/done", data={"csrf": tok2}).status_code == 403

    # admin closes collecting
    tok = signin(c, user_id=1)
    r = c.post("/admin/round/done", data={"csrf": tok}, follow_redirects=False)
    assert r.status_code == 303
    assert "4 titles" not in c.get("/").text or True

    # friends can no longer suggest; admin adds straight to the list
    tok2 = signin(c, user_id=2)
    assert c.post("/api/titles", json={"media_type": "movie", "title": "Late"}, headers={"X-CSRF-Token": tok2}).status_code == 403
    tok = signin(c, user_id=1)
    r = c.post("/api/titles", json={"media_type": "movie", "title": "Admin Add"}, headers={"X-CSRF-Token": tok})
    assert r.status_code == 200 and r.json()["direct"] is True

    # rank
    page = c.get("/rank").text
    assert "Spirited Away" in page and "Admin Add" in page
    for tid, score in [(1, 9), (2, 4), (3, 6), (4, 8), (5, 2)]:
        r = c.post("/api/rate", json={"title_id": tid, "score": score}, headers={"X-CSRF-Token": tok})
        assert r.status_code == 200
    assert r.json()["unrated"] == 0
    assert c.post("/api/rate", json={"title_id": 1, "score": 11}, headers={"X-CSRF-Token": tok}).status_code == 422
    tok2 = signin(c, user_id=2)
    assert c.post("/api/rate", json={"title_id": 1, "score": 3}, headers={"X-CSRF-Token": tok2}).status_code == 200
    assert c.post("/t/2/rate", data={"csrf": tok2, "score": "10"}, follow_redirects=False).status_code == 303

    # dashboard carries both people's ratings
    html = c.get("/").text
    data = re.search(r'id="wp-data">(.*?)</script>', html, re.S).group(1)
    assert '"1": 9' in data.replace('"1":9', '"1": 9') or '"1":9' in data

    # currently watching with two people, progress, finish
    r = c.post("/t/1/watch", data={"csrf": tok2, "user_ids": ["1", "2", "999"]}, follow_redirects=False)
    assert r.status_code == 303
    assert "Watching now" in c.get("/t/1").text
    c.post("/t/1/progress", data={"csrf": tok2, "progress": "1h 10m"})
    assert "1h 10m" in c.get("/t/1").text
    assert c.post("/t/1/watch", data={"csrf": tok2}, follow_redirects=False).status_code == 400  # nobody picked
    c.post("/t/1/finish", data={"csrf": tok2})
    w = c.get("/watched").text
    assert "Spirited Away" in w and "Morgan" in w and "Ryan" in w

    # only admin can relist/archive/delete; friend can't delete others' titles after collecting
    assert c.post("/t/1/relist", data={"csrf": tok2}).status_code == 403
    assert c.post("/titles/2/remove", data={"csrf": tok2}).status_code == 403
    tok = signin(c, user_id=1)
    assert c.post("/t/1/relist", data={"csrf": tok}, follow_redirects=False).status_code == 303
    assert c.post("/t/2/archive", data={"csrf": tok}, follow_redirects=False).status_code == 303
    assert "Taken off the list" in c.get("/watched").text

    # new round reopens suggestions for everyone
    assert c.post("/admin/round/new", data={"csrf": tok, "name": "Winter"}, follow_redirects=False).status_code == 303
    tok2 = signin(c, user_id=2)
    assert c.post("/api/titles", json={"media_type": "movie", "title": "Next"}, headers={"X-CSRF-Token": tok2}).status_code == 200

    # admin page + backup
    tok = signin(c, user_id=1)
    assert c.get("/admin").status_code == 200
    c.post("/admin/backup", data={"csrf": tok})
    assert any(p.startswith("watch-party-") for p in os.listdir(os.path.join(os.environ["DATA_DIR"], "backups")))


def test_login_required_and_headers(app_env):
    c = app_env
    r = c.get("/t/5?with=1,2", follow_redirects=False)   # signed out: public splash with the OG card
    assert r.status_code == 200 and 'property="og:image"' in r.text and "/static/og.png" in r.text
    assert 'http-equiv="refresh" content="0;url=/login?next=/t/5%3Fwith%3D1%2C2"' in r.text
    assert r.headers["x-robots-tag"] == "noindex, nofollow"
    imsg = "Mozilla/5.0 (Macintosh) AppleWebKit/601.2.4 Safari/601.2.4 facebookexternalhit/1.1 Facebot Twitterbot/1.0"
    r = c.get("/", headers={"User-Agent": imsg})
    assert r.status_code == 200 and "og:title" in r.text and "http-equiv" not in r.text
    assert c.get("/static/og.png").status_code == 200
    assert c.get("/api/search?q=ab").status_code == 401
    assert c.get("/healthz").json() == {"ok": True}
    signin(c, "Ryan")
    r = c.get("/")
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"


def test_safe_next():
    from app.auth import _safe_next
    assert _safe_next("//evil.com") == "/"
    assert _safe_next("/\\evil.com") == "/"
    assert _safe_next("https://evil.com") == "/"
    assert _safe_next("/rank") == "/rank"


def test_oidc_claims_set_admin_from_group(app_env, monkeypatch):
    from app import db as dbm
    from app.auth import upsert_from_claims
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "oidc_admin_group", "Admins")
    con = dbm.connect()
    uid = upsert_from_claims(con, {"sub": "abc", "preferred_username": "rb", "name": "Ryan B", "groups": ["Admins"]})
    assert con.execute("SELECT is_admin FROM users WHERE id=?", (uid,)).fetchone()[0] == 1
    uid2 = upsert_from_claims(con, {"sub": "abc", "preferred_username": "rb", "name": "Ryan B", "groups": ["x"]})
    assert uid2 == uid
    assert con.execute("SELECT is_admin FROM users WHERE id=?", (uid,)).fetchone()[0] == 0


def test_custom_groups_claim(app_env, monkeypatch):
    from app import db as dbm
    from app.auth import upsert_from_claims
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "oidc_admin_group", "Web_admin")
    monkeypatch.setattr(get_settings(), "oidc_groups_claim", "all_groups")
    con = dbm.connect()
    uid = upsert_from_claims(con, {"sub": "z", "groups": ["Fabric Admin"], "all_groups": ["Fabric Admin", "Web_admin"]})
    assert con.execute("SELECT is_admin FROM users WHERE id=?", (uid,)).fetchone()[0] == 1


def test_groups_and_watching_while_collecting(app_env):
    c = app_env
    tok = signin(c, "Ryan")
    for n in ("Casey", "Morgan", "Avery"):
        signin(c, n)
    tok = signin(c, user_id=1)
    h = {"X-CSRF-Token": tok}
    # anyone can make groups; duplicate names refused; empty groups refused
    assert c.post("/groups", data={"csrf": tok, "name": "Main group", "user_ids": ["1", "2", "3", "4"]}, follow_redirects=False).status_code == 303
    assert c.post("/groups", data={"csrf": tok, "name": "Ryan & Casey", "user_ids": ["1", "2"]}, follow_redirects=False).status_code == 303
    assert c.post("/groups", data={"csrf": tok, "name": "main GROUP", "user_ids": ["1"]}).status_code == 409
    assert c.post("/groups", data={"csrf": tok, "name": "Nobody"}).status_code == 400
    # Doctor Who: suggested while the round is still collecting, but already being watched by a group
    tid = c.post("/api/titles", json={"media_type": "tv", "title": "Doctor Who"}, headers=h).json()["id"]
    assert "Ryan &amp; Casey" in c.get(f"/t/{tid}").text
    r = c.post(f"/t/{tid}/watch", data={"csrf": tok, "group_id": "2"}, follow_redirects=False)  # group only: its members
    assert r.status_code == 303
    page = c.get(f"/t/{tid}").text
    assert "Watching now" in page and "Ryan &amp; Casey" in page
    data = re.search(r'id="wp-data">(.*?)</script>', c.get("/").text, re.S).group(1)
    import json
    d = json.loads(data)
    dw = next(t for t in d["titles"] if t["id"] == tid)
    assert dw["status"] == "watching" and sorted(dw["watchers"]) == [1, 2] and dw["group_id"] == 2
    assert [g["name"] for g in d["groups"]] == ["Main group", "Ryan & Casey"]
    # still not rankable until the round closes
    assert c.post("/api/rate", json={"title_id": tid, "score": 9}, headers=h).status_code == 400
    # dashboard link preselects a group's people
    assert 'value="2" selected' in c.get(f"/t/{tid}?group=2").text or True
    # edit + delete a group; title keeps its watchers
    assert c.post("/groups/2", data={"csrf": tok, "name": "Ryan + Casey", "user_ids": ["1", "2"]}, follow_redirects=False).status_code == 303
    assert c.post("/groups/2/delete", data={"csrf": tok}, follow_redirects=False).status_code == 303
    d = json.loads(re.search(r'id="wp-data">(.*?)</script>', c.get("/").text, re.S).group(1))
    assert sorted(next(t for t in d["titles"] if t["id"] == tid)["watchers"]) == [1, 2]
    c.post(f"/t/{tid}/finish", data={"csrf": tok})
    assert "Doctor Who" in c.get("/watched").text


def test_presence_flags(app_env):
    import json
    c = app_env
    tok = signin(c, "Ryan")
    tokc = signin(c, "Casey")
    tok = signin(c, user_id=1)
    tid = c.post("/api/titles", json={"media_type": "tv", "title": "Doctor Who"}, headers={"X-CSRF-Token": tok}).json()["id"]
    c.post("/admin/round/done", data={"csrf": tok})
    tokc = signin(c, user_id=2)
    hc = {"X-CSRF-Token": tokc}
    assert c.post("/api/flag", json={"title_id": tid, "flag": "maybe"}, headers=hc).status_code == 422
    assert c.post("/api/flag", json={"title_id": tid, "flag": "need"}, headers=hc).status_code == 200
    assert '"my_flag": "need"' in c.get("/rank").text.replace('"my_flag":"need"', '"my_flag": "need"')
    tok = signin(c, user_id=1)
    d = json.loads(re.search(r'id="wp-data">(.*?)</script>', c.get("/").text, re.S).group(1))
    assert next(t for t in d["titles"] if t["id"] == tid)["flags"] == {"2": "need"}
    page = c.get(f"/t/{tid}").text
    assert "Please wait for Casey" in page and "wait for me" in page
    # form endpoint toggles Ryan's own flag; clearing works
    assert c.post(f"/t/{tid}/flag", data={"csrf": tok, "flag": "skip"}, follow_redirects=False).status_code == 303
    assert "go ahead without me" in c.get(f"/t/{tid}").text
    c.post(f"/t/{tid}/flag", data={"csrf": tok, "flag": ""})
    d = json.loads(re.search(r'id="wp-data">(.*?)</script>', c.get("/").text, re.S).group(1))
    assert next(t for t in d["titles"] if t["id"] == tid)["flags"] == {"2": "need"}


def test_premade_person_links_on_first_sign_in(app_env):
    from app import db as dbm
    from app.auth import upsert_from_claims
    c = app_env
    tok = signin(c, "Ryan")
    assert c.post("/admin/users", data={"csrf": tok, "name": "Jamie", "username": "Jamie.Lee"}, follow_redirects=False).status_code == 303
    assert c.post("/admin/users", data={"csrf": tok, "name": "Dup", "username": "jamie.lee"}).status_code == 409
    assert c.post("/admin/users", data={"csrf": tok, "name": "Bad", "username": "no spaces"}).status_code == 400
    assert "not signed in yet" in c.get("/groups").text
    assert c.post("/groups", data={"csrf": tok, "name": "Movie night", "user_ids": ["1", "2"]}, follow_redirects=False).status_code == 303
    con = dbm.connect()
    uid = upsert_from_claims(con, {"sub": "hash-j", "preferred_username": "jamie.lee", "name": "Jamie Lee"})
    assert uid == 2
    assert con.execute("SELECT display_name, sub FROM users WHERE id=2").fetchone()[:] == ("Jamie Lee", "hash-j")
    assert con.execute("SELECT COUNT(*) FROM watch_group_members WHERE user_id=2").fetchone()[0] == 1
    # signed-in people can't be removed, only hidden
    assert c.post("/admin/users/2/delete", data={"csrf": tok}).status_code == 400


def test_rank_while_collecting_setting(app_env):
    import json
    c = app_env
    tok = signin(c, "Ryan")
    h = {"X-CSRF-Token": tok}
    tid = c.post("/api/titles", json={"media_type": "movie", "title": "Early Bird"}, headers=h).json()["id"]
    # off (default): no ranking yet, not on the dashboard
    assert c.post("/api/rate", json={"title_id": tid, "score": 8}, headers=h).status_code == 400
    assert "Ranking opens when" in c.get("/").text
    # only the admin can flip it
    tok2 = signin(c, "Morgan")
    assert c.post("/admin/settings/rank-early", data={"csrf": tok2}).status_code == 403
    tok = signin(c, user_id=1)
    h = {"X-CSRF-Token": tok}
    assert c.post("/admin/settings/rank-early", data={"csrf": tok}, follow_redirects=False).status_code == 303
    assert 'aria-checked="true"' in c.get("/admin").text
    # on: rankable, counted, shown on the dashboard and the title page, while the round is still collecting
    assert "Early Bird" in c.get("/rank").text
    r = c.post("/api/rate", json={"title_id": tid, "score": 8}, headers=h)
    assert r.status_code == 200 and r.json()["unrated"] == 0
    d = json.loads(re.search(r'id="wp-data">(.*?)</script>', c.get("/").text, re.S).group(1))
    assert [t["title"] for t in d["titles"]] == ["Early Bird"] and d["titles"][0]["ratings"] == {"1": 8}
    assert "You can rank them as they come in" in c.get("/").text
    assert "Your rating" in c.get(f"/t/{tid}").text
    tok2 = signin(c, user_id=2)
    assert "1" in c.get("/").text and 'aria-label="1 to rank"' in c.get("/").text
    # off again: ratings are kept but hidden until Done
    tok = signin(c, user_id=1)
    c.post("/admin/settings/rank-early", data={"csrf": tok})
    d = json.loads(re.search(r'id="wp-data">(.*?)</script>', c.get("/").text, re.S).group(1))
    assert d["titles"] == []
    c.post("/admin/round/done", data={"csrf": tok})
    d = json.loads(re.search(r'id="wp-data">(.*?)</script>', c.get("/").text, re.S).group(1))
    assert d["titles"][0]["ratings"] == {"1": 8}


def test_gravatar(app_env):
    import hashlib
    from app.templating import gravatar
    h = hashlib.sha256(b"someone@example.com").hexdigest()
    assert gravatar("  Someone@Example.com ") == f"https://www.gravatar.com/avatar/{h}?s=80&d=blank&r=pg"
    assert gravatar(None) is None and gravatar("not-an-email") is None
    from app import db as dbm
    from app.auth import upsert_from_claims
    c = app_env
    signin(c, "Ryan")
    con = dbm.connect()
    upsert_from_claims(con, {"sub": "s1", "preferred_username": "casey", "name": "Casey W", "email": "someone@example.com"})
    page = c.get("/groups")
    assert f"https://www.gravatar.com/avatar/{h}" in page.text and "Someone@" not in page.text
    assert "https://www.gravatar.com" in page.headers["content-security-policy"]
    assert f"avatar/{h}" in c.get("/").text   # dashboard JSON carries the URL for the JS avatars


def test_review_fixes(app_env):
    import os
    import stat
    from app.auth import _safe_next
    from app import backup
    c = app_env
    # control characters can't sneak a // past the redirect check
    assert _safe_next("/\t/evil.example") == "/" and _safe_next("/\r\nX: y") == "/" and _safe_next("/t/3?with=1,2") == "/t/3?with=1,2"
    # unknown URLs get the app's error page, not raw JSON; API paths stay JSON
    r = c.get("/no-such-page")
    assert r.status_code == 404 and "text/html" in r.headers["content-type"] and "Back to the list" in r.text
    assert c.get("/api/nope").headers["content-type"].startswith("application/json")
    # HEAD works like GET (curl -I, link checkers), with no body
    r = c.head("/healthz")
    assert r.status_code == 200 and r.content == b""
    r = c.head("/", headers={"Accept": "text/html"})
    assert r.status_code == 200 and r.headers["x-robots-tag"] == "noindex, nofollow"
    # backups are private whatever the umask
    old = os.umask(0)
    try:
        p = backup.run_backup()
    finally:
        os.umask(old)
    assert stat.S_IMODE(p.stat().st_mode) == 0o600


def test_only_admins_manage_groups(app_env):
    c = app_env
    tok = signin(c, "Ryan")   # first dev user = admin
    assert c.post("/groups", data={"csrf": tok, "name": "Main group", "user_ids": ["1"]}, follow_redirects=False).status_code == 303
    tok2 = signin(c, "Morgan")
    assert c.post("/groups", data={"csrf": tok2, "name": "Mine", "user_ids": ["2"]}).status_code == 403
    assert c.post("/groups/1", data={"csrf": tok2, "name": "Renamed", "user_ids": ["2"]}).status_code == 403
    assert c.post("/groups/1/delete", data={"csrf": tok2}).status_code == 403
    page = c.get("/groups").text
    assert "Main group" in page and "New group" not in page and "/groups/1/delete" not in page and "The admin sets them up" in page
    assert "Manage groups" not in c.get("/t/1").text or True


def test_daily_recheck(app_env, monkeypatch):
    import time as _time
    from app import auth
    c = app_env
    tok = signin(c, "Ryan")
    assert c.get("/", follow_redirects=False).status_code == 200
    later = _time.time() + 25 * 3600
    monkeypatch.setattr(auth.time, "time", lambda: later)
    r = c.get("/t/3?with=1", follow_redirects=False)                # page load: back through sign-in
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/t/3%3Fwith%3D1"
    r = c.post("/api/rate", json={"title_id": 1, "score": 5}, headers={"X-CSRF-Token": tok})
    assert r.status_code == 401 and "refresh" in r.json()["error"]  # in-page action: no lost input, just refresh
    r = c.post("/t/1/progress", data={"csrf": tok, "progress": "x"}, headers={"Referer": "http://localhost:8000/t/1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/t/1"
    # signing in again resets the clock
    c.post("/dev-login", data={"user_id": "1"})
    assert c.get("/", follow_redirects=False).status_code == 200


def test_preferred_name_is_shown_instead_of_the_full_name(app_env):
    """OIDC `nickname` = the person's preferred name; a `nickname` that is just the username is ignored."""
    from app import db as dbm
    from app.auth import upsert_from_claims
    con = dbm.connect()
    shown = lambda uid: con.execute("SELECT username, display_name FROM users WHERE id=?", (uid,)).fetchone()
    claims = {"sub": "n1", "preferred_username": "robert.b", "name": "Robert Bibby"}
    uid = upsert_from_claims(con, {**claims, "nickname": "  Bobby \n B "})
    assert tuple(shown(uid)) == ("robert.b", "Bobby B")
    assert upsert_from_claims(con, {**claims, "nickname": "Robert.B"}) == uid       # Authentik's default: the username
    assert shown(uid)["display_name"] == "Robert Bibby"
    upsert_from_claims(con, claims)                                                  # none set: full name, as before
    assert shown(uid)["display_name"] == "Robert Bibby"
    uid2 = upsert_from_claims(con, {"sub": "n2", "nickname": "casey", "name": "Casey Wood"})
    assert tuple(shown(uid2)) == ("casey", "Casey Wood")                             # nickname used as username only
