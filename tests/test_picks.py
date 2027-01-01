"""'Help us pick': what is sent to Claude, how its answer is checked, and what happens when it can't answer
(fake API client, no network)."""
import json
import types

import anthropic
import pytest
from httpx import Response

try:  # the Anthropic SDK builds its errors on httpx2 when that is what it was installed with
    import httpx2 as sdk_httpx
except ImportError:  # pragma: no cover
    import httpx as sdk_httpx

from test_app import SEERR, app_env, movie, signin  # noqa: F401  (app_env is a fixture)

REQ = sdk_httpx.Request("POST", "https://api.anthropic.com/v1/messages")


class FakeClaude:
    """Stands in for anthropic.Anthropic(): .messages.create() returns a reply or raises."""

    def __init__(self):
        self.reply, self.error, self.stop_reason, self.calls = {"picks": [], "note": ""}, None, "end_turn", []
        self.messages = self

    def create(self, **kw):
        self.calls.append(kw)
        if self.error is not None:
            raise self.error
        text = self.reply if isinstance(self.reply, str) else json.dumps(self.reply)
        return types.SimpleNamespace(stop_reason=self.stop_reason,
                                     content=[types.SimpleNamespace(type="thinking", thinking=""),
                                              types.SimpleNamespace(type="text", text=text)])


@pytest.fixture()
def ai(monkeypatch, app_env, respx_mock):
    """The app with the pick helper on and three listed movies. Returns (client, fake Claude, headers, ids)."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    from app import claude
    from app.config import get_settings
    get_settings.cache_clear()
    import importlib

    import app.main as main
    importlib.reload(main)
    claude.reset()
    fc = FakeClaude()
    monkeypatch.setattr(claude, "_client", lambda: fc)
    from fastapi.testclient import TestClient
    names = {11: "Spirited Away", 12: "Alien", 13: "Paddington 2"}
    for k, v in names.items():
        respx_mock.get(f"{SEERR}/api/v1/movie/{k}").mock(return_value=Response(200, json=movie(k, v, 5 if k != 12 else 1)))
    with TestClient(main.app) as c:
        h = {"X-CSRF-Token": signin(c, "Ryan")}
        for k in names:
            assert c.post("/api/titles", json={"media_type": "movie", "tmdb_id": k}, headers=h).status_code == 200
        assert c.post("/admin/round/done", data={"csrf": h["X-CSRF-Token"]}, follow_redirects=False).status_code == 303
        from app import db as dbm
        con = dbm.connect()
        ids = {r["title"]: r["id"] for r in con.execute("SELECT id, title FROM titles")}
        me = con.execute("SELECT id FROM users").fetchone()["id"]
        con.close()
        yield c, fc, h, ids, me
    claude.reset()
    get_settings.cache_clear()


def test_off_without_a_key(app_env):
    c = app_env
    h = {"X-CSRF-Token": signin(c, "Ryan")}
    assert "ask-form" not in c.get("/").text
    assert c.post("/api/suggest", json={"present": [1]}, headers=h).status_code == 404


def test_pick_sends_scores_without_names_and_checks_the_answer(ai):
    c, fc, h, ids, me = ai
    assert 'id="ask-form"' in c.get("/").text
    assert c.post("/api/rate", json={"title_id": ids["Paddington 2"], "score": 9}, headers=h).status_code == 200
    assert c.post("/api/rate", json={"title_id": ids["Alien"], "score": 2}, headers=h).status_code == 200
    fc.reply = {"picks": [{"id": ids["Paddington 2"], "reason": "Short, warm and everyone rated it 9."},
                          {"id": 99999, "reason": "Not on the list."},
                          {"id": ids["Paddington 2"], "reason": "Again."}], "note": ""}
    r = c.post("/api/suggest", json={"present": [me, 424242], "mood": "  short   and funny "}, headers=h)
    assert r.status_code == 200, r.text
    assert r.json() == {"picks": [{"id": ids["Paddington 2"], "reason": "Short, warm and everyone rated it 9."}], "note": ""}
    sent = fc.calls[0]
    assert sent["model"] == "claude-haiku-5-5" and sent["output_config"]["format"]["type"] == "json_schema"
    body = json.loads(sent["messages"][0]["content"])
    assert body["mood"] == "short and funny"
    by = {x["title"]: x for x in body["shortlist"]}
    assert set(by) == {"Spirited Away", "Alien", "Paddington 2"}
    assert by["Paddington 2"]["scores"] == [9] and by["Alien"]["scores"] == [2] and by["Spirited Away"]["unrated"] == 1
    assert body["shortlist"][0]["title"] == "Paddington 2"  # best-scored first
    assert "Ryan" not in sent["messages"][0]["content"] and "Ryan" not in sent["system"]  # no names leave the app


def test_filters_and_wait_for_me_limit_the_shortlist(ai):
    c, fc, h, ids, me = ai
    fc.reply = {"picks": [{"id": ids["Spirited Away"], "reason": "In Plex."}], "note": ""}
    assert c.post("/api/suggest", json={"present": [me], "library_only": True}, headers=h).status_code == 200
    assert {x["title"] for x in json.loads(fc.calls[-1]["messages"][0]["content"])["shortlist"]} == {"Spirited Away", "Paddington 2"}
    # nothing of that type on the list: said plainly, and Claude isn't asked
    n = len(fc.calls)
    r = c.post("/api/suggest", json={"present": [me], "media_type": "tv"}, headers=h)
    assert r.status_code == 400 and len(fc.calls) == n
    # a second person asks the group to wait for them on one title; watching without them leaves it out
    tok2 = signin(c, "Julia")
    h2 = {"X-CSRF-Token": tok2}
    assert c.post("/api/flag", json={"title_id": ids["Spirited Away"], "flag": "need"}, headers=h2).status_code == 200
    fc.reply = {"picks": [{"id": ids["Spirited Away"], "reason": "x"}, {"id": ids["Alien"], "reason": "y"}], "note": ""}
    r = c.post("/api/suggest", json={"present": [me]}, headers=h2)
    assert r.status_code == 200 and [p["id"] for p in r.json()["picks"]] == [ids["Alien"]]
    assert "Spirited Away" not in fc.calls[-1]["messages"][0]["content"]


def test_failures_are_plain_and_pause_the_helper(ai):
    c, fc, h, ids, me = ai
    fc.reply = {"picks": [{"id": 99999, "reason": "x"}], "note": ""}  # only unknown titles
    r = c.post("/api/suggest", json={"present": [me]}, headers=h)
    assert r.status_code == 503 and "ranked list" in r.json()["error"]
    fc.stop_reason = "refusal"
    r = c.post("/api/suggest", json={"present": [me]}, headers=h)
    assert r.status_code == 503 and "different words" in r.json()["error"]
    fc.stop_reason = "end_turn"
    fc.error = anthropic.PaymentRequiredError("budget", response=sdk_httpx.Response(402, request=REQ), body=None)
    n = len(fc.calls)
    assert c.post("/api/suggest", json={"present": [me]}, headers=h).status_code == 503
    fc.error = None
    fc.reply = {"picks": [{"id": ids["Alien"], "reason": "x"}], "note": ""}
    assert c.post("/api/suggest", json={"present": [me]}, headers=h).status_code == 503  # paused: not asked again
    assert len(fc.calls) == n + 1


def test_daily_limit(ai, monkeypatch):
    c, fc, h, ids, me = ai
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "claude_daily_limit", 1)
    fc.reply = {"picks": [{"id": ids["Alien"], "reason": "x"}], "note": "Closest match."}
    r = c.post("/api/suggest", json={"present": [me]}, headers=h)
    assert r.status_code == 200 and r.json()["note"] == "Closest match."
    r = c.post("/api/suggest", json={"present": [me]}, headers=h)
    assert r.status_code == 503 and "enough picks for today" in r.json()["error"] and len(fc.calls) == 1
