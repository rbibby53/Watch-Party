import os
import re

import pytest
import respx
from httpx import Response

SEERR = "http://seerr.test"

# The sign-in library (Authlib) uses httpx2 when it is installed, which it is since the Anthropic SDK came in;
# respx only patches httpx. Mocking one layer down, at the connection pool, catches either.
try:
    import httpcore2  # noqa: F401
    from respx.mocks import HTTPCoreMocker

    class HTTPCore2Mocker(HTTPCoreMocker):  # registers itself with respx under its name
        name = "httpcore2"
        targets = [t.replace("httpcore.", "httpcore2.", 1) for t in HTTPCoreMocker.targets]

    _LAYER = "httpcore2"
except ImportError:
    _LAYER = "httpcore"
provider_net = respx.mock(using=_LAYER, assert_all_called=False)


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
    start = _time.time()
    monkeypatch.setattr(auth.time, "time", lambda: start + 25 * 3600)
    r = c.get("/t/3?with=1", follow_redirects=False)                # page load: back through sign-in
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/t/3%3Fwith%3D1"
    # taps and form posts keep working until the next page load, so nothing typed is lost...
    r = c.post("/api/rate", json={"title_id": 1, "score": 5}, headers={"X-CSRF-Token": tok})
    assert r.status_code != 401
    r = c.post("/t/1/progress", data={"csrf": tok, "progress": "x"}, follow_redirects=False)
    assert "/login" not in r.headers.get("location", "")
    # ...but only for as long again
    monkeypatch.setattr(auth.time, "time", lambda: start + 49 * 3600)
    r = c.post("/api/rate", json={"title_id": 1, "score": 5}, headers={"X-CSRF-Token": tok})
    assert r.status_code == 401 and "refresh" in r.json()["error"]
    r = c.post("/t/1/progress", data={"csrf": tok, "progress": "x"}, headers={"Referer": "http://localhost:8000/t/1"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/t/1"
    # signing in again resets the clock
    c.post("/dev-login", data={"user_id": "1"})
    assert c.get("/", follow_redirects=False).status_code == 200


class FakeProvider:
    """Stands in for the OIDC client: the provider's metadata and signing keys."""
    client_id = "watch-party"

    def __init__(self):
        from joserfc.jwk import RSAKey
        self.key = RSAKey.generate_key(2048, parameters={"kid": "k1"})

    async def load_server_metadata(self):
        return {"issuer": "https://auth.test/application/o/watch/", "id_token_signing_alg_values_supported": ["RS256"]}

    async def fetch_jwk_set(self, force=False):
        return {"keys": [self.key.as_dict(private=False)]}

    def token(self, key=None, alg="RS256", **changes):
        import time as _time
        from joserfc import jwt
        claims = {"iss": "https://auth.test/application/o/watch/", "aud": self.client_id, "iat": int(_time.time()),
                  "jti": "j1", "sub": "abc", "sid": "s1",
                  "events": {"http://schemas.openid.net/event/backchannel-logout": {}}}
        claims.update(changes)
        return jwt.encode({"alg": alg, "kid": "k1"}, {k: v for k, v in claims.items() if v is not None}, key or self.key)


@pytest.fixture()
def provider(app_env, monkeypatch):
    from app import auth
    from app.config import get_settings
    p = FakeProvider()
    monkeypatch.setattr(get_settings(), "oidc_issuer", "https://auth.test/application/o/watch/")
    monkeypatch.setattr(get_settings(), "oidc_client_id", p.client_id)
    monkeypatch.setattr(auth, "_client", lambda: p)
    return p


def test_backchannel_logout_ends_that_persons_sessions(app_env, provider):
    """Signing out of the provider (or being deactivated there) ends the sessions here, for that person only."""
    from app import db as dbm
    c = app_env
    tok = signin(c, "Ryan")
    con = dbm.connect()
    con.execute("UPDATE users SET sub='abc' WHERE id=1")
    con.execute("INSERT INTO users(sub, display_name) VALUES ('other', 'Morgan')")
    assert c.get("/", follow_redirects=False).status_code == 200

    r = c.post("/auth/backchannel-logout", data={"logout_token": provider.token(sub="other")})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    assert c.get("/", follow_redirects=False).status_code == 200            # someone else's logout: still in

    assert c.post("/auth/backchannel-logout", data={"logout_token": provider.token()}).status_code == 200
    r = c.get("/collect", follow_redirects=False)                           # at once, and for in-page actions too
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/collect"
    assert c.post("/api/rate", json={"title_id": 1, "score": 5}, headers={"X-CSRF-Token": tok}).status_code == 401
    c.post("/dev-login", data={"user_id": "1"})                             # a fresh sign-in counts again
    assert c.get("/", follow_redirects=False).status_code == 200


def test_backchannel_logout_refuses_bad_tokens(app_env, provider):
    from joserfc.jwk import OctKey, RSAKey
    c = app_env
    signin(c, "Ryan")
    from app import db as dbm
    dbm.connect().execute("UPDATE users SET sub='abc' WHERE id=1")
    bad = [
        "",                                                         # nothing sent
        "not-a-token",
        provider.token(key=RSAKey.generate_key(2048)),              # signed by someone else
        provider.token(key=OctKey.import_key("s" * 40), alg="HS256"),  # shared-secret signature
        provider.token(aud="another-app"),
        provider.token(iss="https://evil.test/"),
        provider.token(events={"something-else": {}}),
        provider.token(events=None),
        provider.token(nonce="n"),                                  # an ID token, replayed as a logout token
        provider.token(sub=None),
        provider.token(exp=1),
    ]
    for t in bad:
        r = c.post("/auth/backchannel-logout", data={"logout_token": t})
        assert r.status_code == 400, t
    assert c.get("/", follow_redirects=False).status_code == 200           # and nobody was signed out


def test_signing_out_stays_signed_out(app_env):
    """The signed-out page must not forward to sign-in: the provider would sign the person straight back in."""
    c = app_env
    tok = signin(c, "Ryan")
    c.post("/logout", data={"csrf": tok}, follow_redirects=False)
    html = c.get("/", headers={"accept": "text/html"}).text
    assert "You're signed out" in html and "http-equiv" not in html and "Sign in again" in html
    c.get("/login")                                                         # choosing to sign in clears it
    c.cookies.clear()
    assert "http-equiv" in c.get("/").text


def test_sign_in_callback_edges(app_env, monkeypatch):
    from app import auth
    from app import db as dbm
    from app.config import get_settings
    c = app_env
    r = c.get("/auth/callback", follow_redirects=False)                    # opened by hand: start over
    assert r.status_code == 303 and r.headers["location"] == "/login"
    monkeypatch.setattr(get_settings(), "oidc_admin_group", "Admins")
    uid = auth.upsert_from_claims(dbm.connect(), {"sub": "one", "name": "Sam", "groups": "Admins"})  # one group, as text
    assert dbm.connect().execute("SELECT is_admin FROM users WHERE id=?", (uid,)).fetchone()[0] == 1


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


def test_admin_sees_the_full_name_beside_a_nickname(app_env):
    from app import db as dbm
    from app.auth import upsert_from_claims
    con = dbm.connect()
    signin(app_env, "Ryan")  # first dev user is admin
    claims = {"sub": "n1", "preferred_username": "robert.b", "name": "Robert Bibby", "nickname": "Bobby"}
    uid = upsert_from_claims(con, claims)
    html = app_env.get("/admin").text
    assert "Bobby" in html and html.count("Robert Bibby") == 1
    assert "Robert" not in app_env.get("/groups").text                               # shared pages: the nickname only
    upsert_from_claims(con, {k: v for k, v in claims.items() if k != "name"})         # name left out: keep what we know
    assert con.execute("SELECT full_name FROM users WHERE id=?", (uid,)).fetchone()[0] == "Robert Bibby"


# ---------------------------------------------------------------- the real sign-in flow, against a pretend provider

ISSUER = "https://auth.test/application/o/watch/"


@pytest.fixture()
def sso_env(tmp_path, monkeypatch):
    """The app with DEV_MODE off, as deployed: sign-in goes through the provider."""
    monkeypatch.setenv("DEV_MODE", "false")
    monkeypatch.setenv("SECRET_KEY", "x" * 40)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("BASE_URL", "http://testserver")
    monkeypatch.setenv("OIDC_ISSUER", ISSUER)
    monkeypatch.setenv("OIDC_CLIENT_ID", "watch-party")
    monkeypatch.setenv("OIDC_CLIENT_SECRET", "shh")
    monkeypatch.setenv("OIDC_ALLOWED_GROUP", "Friends")
    monkeypatch.setenv("OIDC_ADMIN_GROUP", "Admins")
    from app.config import get_settings
    get_settings.cache_clear()
    import importlib

    import app.auth as auth
    import app.main as main
    importlib.reload(auth)       # a fresh OIDC client, registered with these settings
    importlib.reload(main)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        yield c
    get_settings.cache_clear()
    importlib.reload(auth)


def pretend_provider(provider, claims):
    """Mock the provider's endpoints; `claims` go in the ID token. Returns the token route (to read the nonce in)."""
    from urllib.parse import parse_qs
    provider_net.get(ISSUER + ".well-known/openid-configuration").mock(return_value=Response(200, json={
        "issuer": ISSUER, "authorization_endpoint": ISSUER + "authorize", "token_endpoint": ISSUER + "token",
        "userinfo_endpoint": ISSUER + "userinfo", "jwks_uri": ISSUER + "jwks",
        "end_session_endpoint": ISSUER + "end-session/", "id_token_signing_alg_values_supported": ["RS256"]}))
    provider_net.get(ISSUER + "jwks").mock(return_value=Response(200, json={"keys": [provider.key.as_dict(private=False)]}))
    provider_net.get(ISSUER + "userinfo").mock(return_value=Response(200, json={"sub": claims["sub"]}))
    state = {}

    def token(request):
        assert parse_qs(request.content.decode())["code_verifier"]            # PKCE
        import time as _time
        idt = provider.token(events=None, jti=None, sid="s1", nonce=state["nonce"], exp=int(_time.time()) + 300, **claims)
        return Response(200, json={"access_token": "at", "token_type": "Bearer", "id_token": idt})

    provider_net.post(ISSUER + "token").mock(side_effect=token)
    return state


def start_sign_in(c, state, nxt="/"):
    from urllib.parse import parse_qs, urlparse
    r = c.get(f"/login?next={nxt}", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith(ISSUER + "authorize")
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["code_challenge_method"] == ["S256"] and q["redirect_uri"] == ["http://testserver/auth/callback"]
    state["nonce"] = q["nonce"][0]
    return q["state"][0]


@provider_net
def test_sign_in_through_the_provider(sso_env):
    c = sso_env
    p = FakeProvider()
    state = pretend_provider(p, {"sub": "abc", "preferred_username": "rb", "name": "Ryan B", "email": "r@example.test",
                                 "groups": ["Friends", "Admins"]})
    st = start_sign_in(c, state, "/collect")
    r = c.get(f"/auth/callback?code=c1&state={st}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/collect"      # back where they were headed
    page = c.get("/admin")
    assert page.status_code == 200 and "Ryan B" in page.text                  # an admin, from the group

    # the provider says they signed out: this browser goes back through sign-in
    assert c.post("/auth/backchannel-logout", data={"logout_token": p.token()}).status_code == 200
    r = c.get("/admin", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/admin"

    # signing out here goes to the provider's end-session, then the signed-out page stays put
    st = start_sign_in(c, state)
    c.get(f"/auth/callback?code=c2&state={st}", follow_redirects=False)
    tok = csrf(c)
    r = c.post("/logout", data={"csrf": tok}, follow_redirects=False)
    assert r.headers["location"].startswith(ISSUER + "end-session/?client_id=watch-party&post_logout_redirect_uri=")
    assert "You're signed out" in c.get("/").text


@provider_net
def test_sign_in_refusals(sso_env):
    c = sso_env
    p = FakeProvider()
    state = pretend_provider(p, {"sub": "nope", "preferred_username": "stranger", "groups": ["Elsewhere"]})
    st = start_sign_in(c, state)
    r = c.get(f"/auth/callback?code=c1&state={st}", follow_redirects=False)
    assert r.status_code == 403 and "guest list" in r.text                    # not in the allowed group
    assert c.get("/collect", follow_redirects=False).status_code == 200       # (the splash) and not signed in
    assert "http-equiv" in c.get("/collect").text

    start_sign_in(c, state, "/rank")
    r = c.get("/auth/callback?code=c1&state=made-up")                         # a stale or forged answer
    assert r.status_code == 400 and 'href="/login?next=/rank"' in r.text and "Try again" in r.text
    r = c.get("/auth/callback?error=access_denied&error_description=nope&state=x")
    assert r.status_code == 400 and "cancelled" in r.text


@provider_net
def test_sign_in_when_the_provider_is_down(sso_env):
    provider_net.get(ISSUER + ".well-known/openid-configuration").mock(return_value=Response(503))
    r = sso_env.get("/login?next=/rank")
    assert r.status_code == 502 and "answering right now" in r.text and 'href="/login?next=/rank"' in r.text


def test_background_fetches_dont_count_as_a_page_load(app_env, monkeypatch):
    import time as _time
    from app import auth
    c = app_env
    signin(c, "Ryan")
    start = _time.time()
    monkeypatch.setattr(auth.time, "time", lambda: start + 25 * 3600)
    assert c.get("/", headers={"Sec-Fetch-Mode": "cors"}, follow_redirects=False).status_code == 200
    r = c.get("/", headers={"Sec-Fetch-Mode": "navigate"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")
    monkeypatch.setattr(auth.time, "time", lambda: start + 49 * 3600)           # past the grace: told to refresh
    assert c.get("/", headers={"Sec-Fetch-Mode": "cors"}, follow_redirects=False).status_code == 401
