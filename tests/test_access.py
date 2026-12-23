"""Who may see what, and what happens when things are deleted, cancelled or edited in the middle."""
import asyncio
import re
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import access, db, main
from app.ai.providers import AssistantTurn, set_provider
from app.config import settings
from app.main import app


@pytest.fixture(autouse=True)
def _fresh_limits():
    access.login_limiter.hits.clear()


@pytest.fixture()
def private(monkeypatch):
    monkeypatch.setattr(settings, "private_workspaces", True)


@pytest.fixture()
def password(monkeypatch):
    monkeypatch.setattr(settings, "app_password", "correct horse")


def finish(client, pid, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        p = client.get(f"/api/projects/{pid}").json()
        if p["status"] in ("done", "failed"):
            return p
        time.sleep(0.05)
    raise AssertionError("the scrape never finished")


def scrape(client, *urls, **body):  # noqa: ANN002
    r = client.post("/api/projects", json={"urls": list(urls), **body})
    assert r.status_code == 201, r.text
    return finish(client, r.json()["project_id"])


def export(client, pid, *formats, **options):  # noqa: ANN002
    r = client.post(f"/api/projects/{pid}/outputs", json={"items": [{"kind": "convert", "format": f} for f in formats], "options": options})
    assert r.status_code == 201, r.text
    done = []
    for o in r.json():
        end = time.time() + 60
        while (o := client.get(f"/api/outputs/{o['id']}").json())["status"] not in ("done", "failed") and time.time() < end:
            time.sleep(0.05)
        done.append(o)
    return done


# ------------------------------------------------------------------- private workspaces
def test_every_visitor_has_a_workspace_of_their_own(hostile, private):
    with TestClient(app) as ann, TestClient(app) as bob:
        p = scrape(ann, hostile.url + "/ok")
        o = export(ann, p["id"], "markdown")[0]
        cookie = next(iter(ann.cookies.jar))
        assert cookie.name == access.VISITOR_COOKIE and "HttpOnly" in cookie._rest and "lax" in str(cookie._rest).lower()
        page = p["pages"][0]["id"]
        base = f"/api/projects/{p['id']}"
        attempts = [("GET", base), ("PATCH", base), ("DELETE", base), ("POST", base + "/rescrape"), ("POST", base + "/cancel"),
                    ("GET", f"{base}/pages/{page}"), ("GET", base + "/text"), ("GET", base + "/preview.png"), ("POST", base + "/outputs"),
                    ("GET", f"/api/outputs/{o['id']}"), ("PUT", f"/api/outputs/{o['id']}"), ("DELETE", f"/api/outputs/{o['id']}"),
                    ("POST", f"/api/outputs/{o['id']}/render"), ("POST", f"/api/outputs/{o['id']}/regenerate"),
                    ("GET", f"/api/outputs/{o['id']}/download"), ("GET", f"/api/outputs/{o['id']}/preview.html")]
        body = {"name": "x", "content": "x", "format": "html", "items": [{"kind": "convert", "format": "csv"}]}
        scrape(bob, hostile.url + "/ok")                     # Bob has a workspace too
        for who in (bob, TestClient(app)):
            for method, url in attempts:
                r = who.request(method, url, json=body if method in ("POST", "PUT", "PATCH") else None)
                assert r.status_code == 404, (method, url, r.status_code)
            assert p["id"] not in who.get("/api/projects").text and o["id"] not in who.get("/api/outputs").text
        assert ann.get(base).status_code == 200


def test_every_route_checks_the_workspace():
    """A new route without a check would be open to everybody."""
    open_routes = {"/api/health", "/api/config", "/api/login", "/api/logout"}
    for r in app.routes:
        if getattr(r, "path", "").startswith("/api/") and r.path not in open_routes:
            needs = {d.call for d in r.dependant.dependencies}
            assert needs & {access.workspace, access.new_workspace}, r.path


def test_invented_workspace_cookies_open_nothing(private, hostile):
    with TestClient(app) as c:
        for token in ("x", "a" * 43, "../../etc", "'; drop table users;--"):
            assert c.get("/api/projects", headers={"Cookie": f"{access.VISITOR_COOKIE}={token}"}).json() == []


def test_old_visitor_projects_are_tidied_but_never_the_owners(private, hostile, monkeypatch):
    with TestClient(app) as c:
        ids = [scrape(c, f"{hostile.url}/w/{i}")["id"] for i in range(3)]
        with db.session() as s:
            old = datetime.now(timezone.utc) - timedelta(days=90)
            mine = db.Project(user_id=db.local_user_id(), name="mine", source_url="https://a.example/", config={}, scraping_status="done")
            s.add(mine)
            s.flush()
            mine_id = mine.id
            for pid in (ids[0], mine_id):
                s.query(db.Project).filter_by(id=pid).update({"updated_at": old})
        main.tidy_visitors()
        assert c.get(f"/api/projects/{ids[0]}").status_code == 404 and c.get(f"/api/projects/{ids[1]}").status_code == 200
        with db.session() as s:
            assert s.get(db.Project, mine_id)


# ------------------------------------------------------------------------- password
def test_password_protects_everything(password, hostile):
    with TestClient(app) as c:
        who = c.get("/api/config").json()["access"]
        assert who["mode"] == "password" and not who["signed_in"]
        for r in app.routes:
            if getattr(r, "path", "").startswith("/api/") and r.path not in ("/api/health", "/api/config", "/api/login", "/api/logout"):
                url = re.sub(r"\{\w+\}", "x", r.path)
                method = next(iter(r.methods))
                assert c.request(method, url, json={"message": "https://a.example", "urls": ["https://a.example"], "name": "x", "content": "x",
                                                    "format": "html", "items": [{"kind": "convert", "format": "csv"}]}
                                 if method in ("POST", "PUT", "PATCH") else None).status_code == 401, url
        assert c.post("/api/login", json={"password": "wrong"}).status_code == 401
        assert c.post("/api/login", json={"password": "correct horse"}).status_code == 200
        p = scrape(c, hostile.url + "/ok")
        assert c.get("/api/config").json()["access"]["signed_in"] and p["page_count"] == 1
        c.post("/api/logout")
        assert c.get("/api/projects").status_code == 401


def test_passwords_cannot_be_guessed_quickly_and_cookies_not_forged(password):
    with TestClient(app) as c:
        codes = [c.post("/api/login", json={"password": f"guess {i}"}).status_code for i in range(12)]
        assert codes.count(401) == 8 and codes[-1] == 429
        for forged in (f"{int(time.time()) + 999}.{'0' * 64}", f"{int(time.time()) + 999}.", "9" * 11 + ".x", "\u0661\u0662.x", "."):
            assert c.get("/api/projects", headers={"Cookie": f"{access.LOGIN_COOKIE}={forged}".encode()}).status_code == 401


def test_changing_the_password_signs_everybody_out(password, monkeypatch):
    with TestClient(app) as c:
        c.post("/api/login", json={"password": "correct horse"})
        assert c.get("/api/projects").status_code == 200
        monkeypatch.setattr(settings, "app_password", "new one")
        assert c.get("/api/projects").status_code == 401


def test_other_websites_cannot_act_for_the_user():
    with TestClient(app) as c:
        r = c.post("/api/projects", json={"urls": ["https://a.example"]}, headers={"Sec-Fetch-Site": "cross-site"})
        assert r.status_code == 403
        assert c.get("/api/projects", headers={"Sec-Fetch-Site": "same-origin"}).status_code == 200


# ------------------------------------------------------------ in the middle of things
def test_failed_rescrape_keeps_the_pages(hostile):
    with TestClient(app) as c:
        p = scrape(c, hostile.url + "/ok")
        hostile.down = True
        c.post(f"/api/projects/{p['id']}/rescrape")
        after = finish(c, p["id"])
        hostile.down = False
        assert after["page_count"] == 1 and after["pages"][0]["id"] == p["pages"][0]["id"]
        assert after["job"]["status"] == "failed" and after["job"]["error_message"]
        c.post(f"/api/projects/{p['id']}/rescrape")
        again = finish(c, p["id"])
        assert again["job"]["status"] == "done" and again["pages"][0]["id"] == p["pages"][0]["id"]       # exports of it stay valid


def test_deleting_a_project_while_it_is_scraped_or_exported(hostile):
    with TestClient(app) as c:
        pid = c.post("/api/projects", json={"urls": [hostile.url + "/many"], "mode": "crawl",
                                            "crawl": {"max_pages": 20, "max_depth": 1, "delay_seconds": 0}}).json()["project_id"]
        time.sleep(0.3)
        assert c.delete(f"/api/projects/{pid}").status_code == 204 and c.get(f"/api/projects/{pid}").status_code == 404
        p = scrape(c, hostile.url + "/ok")
        c.post(f"/api/projects/{p['id']}/outputs", json={"items": [{"kind": "convert", "format": f} for f in ("docx", "pdf", "xlsx")]})
        assert c.delete(f"/api/projects/{p['id']}").status_code == 204
        time.sleep(1)
        with db.session() as s:
            assert not s.query(db.GeneratedOutput).filter_by(project_id=p["id"]).count()
            assert not s.query(db.ScrapedPage).filter_by(project_id=pid).count()


def test_all_formats_of_a_real_page(hostile):
    formats = ["pdf", "docx", "markdown", "txt", "html", "csv", "xlsx", "json", "xml", "pptx"]
    magic = {"pdf": b"%PDF", "docx": b"PK", "xlsx": b"PK", "pptx": b"PK", "xml": b"<?xml", "json": b"{"}
    with TestClient(app) as c:
        p = scrape(c, hostile.url + "/ok")
        for o in export(c, p["id"], *formats, title='We\u0131rd / "name" \u0936\u093f\u092e\u0932\u093e'):
            r = c.get(f"/api/outputs/{o['id']}/download")
            assert o["status"] == "done" and r.status_code == 200 and r.content.startswith(magic.get(o["format"], b"")), o
            assert "attachment" in r.headers["content-disposition"]


def test_bad_text_is_never_a_server_error(hostile):
    """NUL and broken surrogates: PostgreSQL and JSON both refuse them."""
    with TestClient(app, raise_server_exceptions=False) as c:
        p = scrape(c, hostile.url + "/ok", name="a\x00b")
        o = export(c, p["id"], "markdown", title="T\x00")[0]
        head = {"content-type": "application/json"}
        for method, url, body in (("PATCH", f"/api/projects/{p['id']}", '{"name": "x\\u0000\\ud800y"}'), ("PUT", f"/api/outputs/{o['id']}", '{"content": "# T\\u0000\\ud800"}'),
                                  ("GET", "/api/projects?q=a%00b", None), ("GET", "/api/projects?q=100%25_", None), ("GET", "/api/projects/%00", None),
                                  ("POST", "/api/projects", "{broken"), ("POST", "/api/projects", '{"urls": [{"a": 1}]}')):
            r = c.request(method, url, content=body, headers=head)
            assert r.status_code < 500, (method, url, r.text)
        assert c.get("/api/projects?q=%25").json() == []           # % is a character here, not a wildcard


def test_chat_can_be_stopped_and_deleted_while_it_works(monkeypatch):
    started = threading.Event()

    class Slow:
        name = model = fast_model = "slow"

        async def chat(self, *a, **k):  # noqa: ANN002, ANN003
            import asyncio
            started.set()
            await asyncio.sleep(20)
            return AssistantTurn(text="too late")
    set_provider(Slow())
    try:
        with TestClient(app) as c:
            for action in ("stop", "delete"):
                started.clear()
                cid = c.post("/api/chats", json={"message": "https://a.example titles"}).json()["id"]
                assert started.wait(5) and c.get(f"/api/chats/{cid}").json()["status"] == "running"
                assert c.post(f"/api/chats/{cid}/messages", json={"message": "hello"}).status_code == 409
                t = time.time()
                if action == "stop":
                    assert c.post(f"/api/chats/{cid}/stop").status_code == 200
                    while c.get(f"/api/chats/{cid}").json()["status"] != "idle" and time.time() - t < 10:
                        time.sleep(0.05)
                    chat = c.get(f"/api/chats/{cid}").json()
                    assert chat["status"] == "idle" and chat["messages"][-1]["content"] == "Stopped." and time.time() - t < 8
                else:
                    assert c.delete(f"/api/chats/{cid}").status_code == 204 and c.get(f"/api/chats/{cid}").status_code == 404
    finally:
        set_provider(None)


def test_pages_and_security_headers():
    with TestClient(app) as c:
        for path in ("/", "/docs", "/openapi.json", "/static/app.js", "/some/screen"):
            r = c.get(path)
            assert r.status_code == 200 and r.headers["x-content-type-options"] == "nosniff", path
            assert "default-src 'self'" in r.headers["content-security-policy"], path
        assert "cdn.jsdelivr.net" in c.get("/docs").headers["content-security-policy"]
        assert "cdn.jsdelivr.net" not in c.get("/").headers["content-security-policy"]
        assert c.get("/api/nothing").status_code == 404 and "no-store" in c.get("/api/projects").headers["cache-control"]


def test_deleting_at_the_very_moment_of_saving(hostile):
    """Between reading a row and writing it back, somebody else deletes it."""
    from app import generation
    from app.scraping import pipeline
    with TestClient(app) as c:
        p = scrape(c, hostile.url + "/ok")
        o = export(c, p["id"], "markdown")[0]
        deleted = []
        original = generation.store_output_file

        def store_then_vanish(*args):  # noqa: ANN002
            key = original(*args)
            deleted.append(c.delete(f"/api/outputs/{o['id']}").status_code)
            return key
        generation.store_output_file = store_then_vanish
        try:
            asyncio.run(generation.run_output(o["id"]))
        finally:
            generation.store_output_file = original
        assert deleted == [204] and c.get(f"/api/outputs/{o['id']}").status_code == 404
        assert generation.get_storage().get(generation.output_key(p["id"], o["id"], "markdown")) is None        # no file left behind
        assert not generation._set(o["id"], stage="x") and not pipeline._set_project("0" * 32, name="x")
        assert pipeline._start_job(p["id"], p["job"]["id"]) is False                    # a finished job isn't started again
