"""Pages people land on when something goes wrong, and the small things around them."""
import importlib

import pytest

from test_app import app_env, signin  # noqa: F401  (app_env is a fixture)


@pytest.fixture()
def no_seerr(tmp_path, monkeypatch):
    monkeypatch.setenv("DEV_MODE", "true")
    monkeypatch.setenv("SECRET_KEY", "x" * 40)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("SEERR_URL", raising=False)
    monkeypatch.delenv("SEERR_API_KEY", raising=False)
    monkeypatch.setenv("BACKUP_KEEP", "0")
    from app.config import get_settings
    get_settings.cache_clear()
    import app.main as main
    importlib.reload(main)
    from fastapi.testclient import TestClient
    with TestClient(main.app) as c:
        yield c
    get_settings.cache_clear()


def test_error_pages_use_plain_words(app_env):
    c = app_env
    tok = signin(c, "Ryan")
    # an unknown page: the app's own sentence, not the framework's "Not Found"
    r = c.get("/no-such-page")
    assert r.status_code == 404 and "That page doesn" in r.text and "exist. It may have been removed" in r.text and ">Not Found<" not in r.text
    assert "data-back" not in r.text  # nothing to go back and fix
    # a mistyped title link is "not found", not a wall of validation JSON
    r = c.get("/t/abc")
    assert r.status_code == 404 and "text/html" in r.headers["content-type"] and "Back to the list" in r.text
    # the wrong method on a real page
    r = c.get("/logout")
    assert r.status_code == 405 and "text/html" in r.headers["content-type"] and "Method Not Allowed" not in r.text
    # a form the app refused offers a way back to it, with what was typed still there
    r = c.post("/groups", data={"csrf": tok, "name": "Nobody"})
    assert r.status_code == 400 and "Pick at least one person" in r.text and "data-back" in r.text
    # a form with a field missing gets a page, in-page requests get JSON with one sentence
    r = c.post("/t/1/rate", data={"csrf": tok})
    assert r.status_code == 422 and "text/html" in r.headers["content-type"] and "Something was missing" in r.text
    r = c.post("/api/rate", json={"title_id": "x"}, headers={"X-CSRF-Token": tok})
    assert r.status_code == 422 and r.json() == {"error": "That didn't look right. Refresh the page and try again."}


def test_signed_out_pages_keep_the_name_at_the_top(app_env):
    c = app_env
    c.cookies.clear()
    r = c.get("/login")
    assert 'class="top plain"' in r.text and "Watch Party" in r.text
    assert "Sign out" not in r.text


def test_suggesting_without_seerr_is_add_by_name(no_seerr):
    c = no_seerr
    tok = signin(c, "Ryan")
    page = c.get("/collect").text
    assert "Add a title by name" in page and 'id="manual"' in page
    assert 'id="search"' not in page and "Can't find it?" not in page
    r = c.post("/api/titles", json={"media_type": "movie", "title": "Paddington 2", "year": "2017"}, headers={"X-CSRF-Token": tok})
    assert r.status_code == 200 and "Paddington 2" in c.get("/collect").text
    assert "Automatic backups are off" in c.get("/admin").text


def test_empty_round_shows_one_prompt_not_two(app_env):
    c = app_env
    tok = signin(c, "Ryan")
    home = c.get("/").text
    assert "Nothing to pick from yet" in home and 'class="banner' not in home
    c.post("/api/titles", json={"media_type": "movie", "title": "Early Bird"}, headers={"X-CSRF-Token": tok})
    assert 'class="banner brief"' in c.get("/").text
