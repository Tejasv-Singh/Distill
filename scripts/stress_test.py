"""Hammer Distill with random actions and check that nothing breaks.

    python scripts/stress_test.py                     # one minute, 8 users
    python scripts/stress_test.py --seconds 600 --users 20 --seed 7

Starts its own copy of the app on a free port, with a temporary database, plus two local websites: the
demo site and a deliberately awkward one (broken encodings, endless answers, redirects to private
addresses, a script that never stops). Your projects, your .env and the internet aren't touched, and no AI
is used.

Fails if any request ends in a server error or takes too long, a job gets stuck, a file is empty or
damaged, a private address is reached, or the server logs an exception.
"""
from __future__ import annotations

import argparse
import functools
import http.server
import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time
import zipfile
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "demo_site")]

import httpx  # noqa: E402

from build_site import OUT, build  # noqa: E402
from tests.hostile_site import Site  # noqa: E402

BUSY = ("queued", "running")
FORMATS = ["pdf", "docx", "markdown", "txt", "html", "csv", "xlsx", "json", "xml", "pptx"]
AWKWARD = ["/ok", "/bad-charset", "/cp1252", "/meta-utf16", "/sjis", "/gb2312", "/redirect-broken", "/redirect-loop", "/bad-gzip", "/empty", "/huge",
           "/pdf", "/cut-off", "/contact", "/challenge", "/leave", "/to-internal", "/missing", "/js", "/fetch", "/iframe", "/socket", "/w/1", "/w/2"]
DEMO = ["/index.html", "/catalogue/page-1.html", "/blog/how-we-pick-books.html", "/reports/sales-2026.html", "/docs/api.html", "/staff-picks.html"]


class Quiet(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a):  # noqa: ANN002
        pass


def free_port() -> int:
    import socket
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Stress:
    def __init__(self, args: argparse.Namespace):
        self.args = args
        self.problems: list[str] = []
        self.count: Counter = Counter()
        self.times: dict[str, list[float]] = defaultdict(list)
        self.projects: list[str] = []
        self.outputs: list[tuple[str, str]] = []
        self.lock = threading.Lock()

    # ------------------------------------------------------------------ set-up
    def start(self) -> None:
        if not (OUT / "index.html").exists():
            build()
        demo = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Quiet, directory=str(OUT)))
        threading.Thread(target=demo.serve_forever, daemon=True).start()
        self.demo = f"http://localhost:{demo.server_address[1]}"
        self.site = Site(elsewhere=demo.server_address[1])
        self.awkward = f"http://localhost:{self.site.server_address[1]}"
        self.dir = tempfile.TemporaryDirectory(prefix="distill-stress-", ignore_cleanup_errors=True)
        self.log = Path(self.dir.name) / "server.log"
        port = free_port()
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
        env.update({  # empty values so that nothing from .env is used
            "DATABASE_URL": self.args.database or f"sqlite:///{Path(self.dir.name).as_posix()}/stress.db", "DATABASE_URL_UNPOOLED": "",
            "POSTGRES_URL_NON_POOLING": "", "RUNTIME_DIR": self.dir.name, "STORAGE_DIR": f"{self.dir.name}/files",
            "PRIVATE_HOST_ALLOWLIST": f"localhost:{demo.server_address[1]},127.0.0.1:{demo.server_address[1]},localhost:{self.site.server_address[1]}",
            "RATE_LIMIT_PER_MINUTE": "0", "MIN_CRAWL_DELAY": "0", "REQUEST_TIMEOUT": "10", "ANTHROPIC_API_KEY": "", "OPENAI_API_KEY": "",
            "GEMINI_API_KEY": "", "GOOGLE_API_KEY": "", "APP_PASSWORD": "", "PRIVATE_WORKSPACES": "false",
            "JS_RENDERING": "false" if self.args.no_browser else "true"})
        with open(self.log, "wb") as log:
            self.server = subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port), "--log-level", "warning"],
                                           cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
        self.base = f"http://127.0.0.1:{port}"
        for _ in range(120):
            try:
                if httpx.get(self.base + "/api/health", timeout=2, trust_env=False).json()["ok"]:
                    return
            except (httpx.HTTPError, ValueError):
                time.sleep(0.5)
        raise SystemExit("The app didn't start:\n" + self.log.read_text(errors="replace")[-3000:])

    # ----------------------------------------------------------------- actions
    def call(self, c: httpx.Client, method: str, path: str, *, label: str = "", **kw) -> httpx.Response | None:  # noqa: ANN003
        t = time.time()
        label = label or f"{method} {re.sub(r'[0-9a-f]{32}', '…', path).split('?')[0]}"
        try:
            r = c.request(method, path, **kw)
        except httpx.HTTPError as e:
            self.problem(f"{label}: {type(e).__name__}")
            return None
        with self.lock:
            self.count[label] += 1
            self.times[label].append(time.time() - t)
        if r.status_code >= 500:
            self.problem(f"{label}: HTTP {r.status_code} {r.text[:200]}")
        return r

    def wait(self, c: httpx.Client, path: str, label: str) -> dict | None:
        """Follow a job like the page does, until it ends or is deleted by somebody else."""
        t = time.time()
        while time.time() - t < 240:
            r = c.get(path)
            if r.status_code != 200 or r.json()["status"] not in BUSY:
                with self.lock:
                    self.times[label].append(time.time() - t)
                return r.json() if r.status_code == 200 else None
            time.sleep(0.2)
        self.problem(f"{label}: still waiting after 4 minutes")
        return None

    def problem(self, text: str) -> None:
        with self.lock:
            self.problems.append(text)
        print(f"  PROBLEM  {text}", flush=True)

    def pick(self, rnd: random.Random, items: list):  # noqa: ANN201
        with self.lock:
            return rnd.choice(items) if items else None

    def act(self, c: httpx.Client, rnd: random.Random) -> None:
        pid = self.pick(rnd, self.projects)
        kind = rnd.choices(["scrape", "crawl", "export", "download", "look", "cancel", "rescrape", "delete", "edit", "nonsense"],
                           [22, 8, 22, 14, 14, 5, 5, 4, 4, 5])[0]
        if kind in ("scrape", "crawl") or not pid:
            crawl = kind == "crawl"
            urls = [rnd.choice([self.demo + rnd.choice(DEMO), self.awkward + rnd.choice(AWKWARD)]) for _ in range(rnd.choice([1, 1, 1, 3]))]
            body = {"urls": [rnd.choice([self.demo + "/index.html", self.demo + "/catalogue/page-1.html", self.awkward + "/dup", self.awkward + "/many"])],
                    "mode": "crawl", "crawl": {"max_pages": rnd.randint(1, 12), "max_depth": rnd.randint(0, 2), "delay_seconds": 0,
                                               "use_sitemap": rnd.random() < 0.3, "next_page_selector": rnd.choice([None, "auto", "li.next a", "[["])}} \
                if crawl else {"urls": urls, "render": rnd.choice(["auto", "auto", "static", "js"])}
            r = self.call(c, "POST", "/api/projects", label="crawl" if crawl else "scrape", json=body)
            if r is not None and r.status_code == 201:
                pid = r.json()["project_id"]
                with self.lock:
                    self.projects.append(pid)
                if rnd.random() < 0.85:                            # the others leave it running
                    self.wait(c, f"/api/projects/{pid}", "crawl finished" if crawl else "scrape finished")
        elif kind == "export":
            r = self.call(c, "POST", f"/api/projects/{pid}/outputs", label="export", json={
                "items": [{"kind": "convert", "format": f} for f in rnd.sample(FORMATS, rnd.randint(1, 3))],
                "options": {"include_toc": rnd.random() < 0.5, "title": rnd.choice([None, "Report / \"x\" \u0936\u093f\u092e\u0932\u093e", "=1+1"])}})
            if r is not None and r.status_code == 201:
                with self.lock:
                    self.outputs += [(o["id"], o["format"]) for o in r.json()]
                for o in r.json():
                    done = self.wait(c, f"/api/outputs/{o['id']}", "export finished")
                    if done and done["status"] == "failed":
                        self.problem(f"export to {o['format']} failed: {done['error_message']}")
        elif kind == "download":
            out = self.pick(rnd, self.outputs)
            if out:
                o = self.call(c, "GET", f"/api/outputs/{out[0]}")
                if o is not None and o.status_code == 200 and o.json()["status"] == "done":
                    f = self.call(c, "GET", f"/api/outputs/{out[0]}/download", label="download")
                    if f is not None and f.status_code == 200:
                        self.check_file(out[1], f.content)
        elif kind == "look":
            p = self.call(c, "GET", f"/api/projects/{pid}")
            self.call(c, "GET", rnd.choice(["/api/projects?q=book%25", "/api/projects", "/api/outputs", f"/api/projects/{pid}/text", "/", "/api/health"]))
            if p is not None and p.status_code == 200 and p.json()["pages"]:
                self.call(c, "GET", f"/api/projects/{pid}/pages/{rnd.choice(p.json()['pages'])['id']}")
        elif kind in ("cancel", "rescrape"):
            self.call(c, "POST", f"/api/projects/{pid}/{kind}")
        elif kind == "delete":
            with self.lock:
                if len(self.projects) > 5:
                    self.projects.remove(pid)
                else:
                    return
            self.call(c, "DELETE", f"/api/projects/{pid}")
        elif kind == "edit":
            self.call(c, "PATCH", f"/api/projects/{pid}", json={"name": f"Renamed {rnd.randint(1, 99)} \u0936\u093f\u092e\u0932\u093e"})
            out = self.pick(rnd, self.outputs)
            if out:
                self.call(c, "PUT", f"/api/outputs/{out[0]}", json={"content": "# Edited\n\n| a | b |\n|---|---|\n| 1 | =2+2 |\n"})
        else:
            self.call(c, *rnd.choice([("POST", "/api/projects"), ("GET", "/api/projects/zzz"), ("GET", "/api/projects?q=a%00b"), ("DELETE", "/api/outputs/zzz")]),
                      label="nonsense", content=rnd.choice([b"{", b'{"urls": []}', b'{"urls": ["file:///etc/passwd"]}', b'{"urls": ["http://169.254.169.254/"]}', b"\xff\xfe"]),
                      headers={"content-type": "application/json"})

    def check_file(self, fmt: str, data: bytes) -> None:
        try:
            if fmt in ("docx", "xlsx", "pptx"):
                assert zipfile.ZipFile(io.BytesIO(data)).testzip() is None
            elif fmt == "pdf":
                assert data.startswith(b"%PDF") and b"%%EOF" in data[-64:]
            elif fmt == "json":
                json.loads(data)
            elif fmt == "xml":
                __import__("xml.etree.ElementTree").etree.ElementTree.fromstring(data)
            else:
                data.decode("utf-8-sig")
            assert data
        except Exception as e:  # noqa: BLE001
            self.problem(f"damaged {fmt} file: {type(e).__name__} {e}")

    # --------------------------------------------------------------------- run
    def user(self, n: int, end: float) -> None:
        rnd = random.Random(f"{self.args.seed}-{n}")
        with httpx.Client(base_url=self.base, timeout=180, trust_env=False) as c:
            while time.time() < end and self.server.poll() is None:
                self.act(c, rnd)

    def run(self) -> int:
        a = self.args
        self.start()
        print(f"{a.users} users for {a.seconds} s (seed {a.seed}) against {self.base}", flush=True)
        t0 = time.time()
        threads = [threading.Thread(target=self.user, args=(n, t0 + a.seconds)) for n in range(a.users)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if self.server.poll() is not None:
            self.problem(f"the server stopped (exit code {self.server.returncode})")
        else:
            self.wait_until_idle()
        for host, path in self.site.hits:
            if host == "127.0.0.1" and path in ("/secret", "/ws"):
                self.problem(f"a private address was reached: {path}")
        self.server.terminate()
        try:
            self.server.wait(20)
        except subprocess.TimeoutExpired:
            self.problem("the server didn't stop when asked to")
            self.server.kill()
        log = self.log.read_text(errors="replace")
        for m in list(dict.fromkeys(re.findall(r"(?m)^(?:\w+\.)*\w*(?:Error|Exception)\b.*", log)))[:10]:
            self.problem(f"in the server log: {m[:300]}")
        self.report(time.time() - t0)
        self.dir.cleanup()
        return 1 if self.problems else 0

    def wait_until_idle(self) -> None:
        """Every job has to end by itself."""
        with httpx.Client(base_url=self.base, timeout=60, trust_env=False) as c:
            end = time.time() + 150
            busy: list = []
            while time.time() < end:
                busy = [p for p in self.projects if (r := c.get(f"/api/projects/{p}")).status_code == 200 and r.json()["status"] in BUSY]
                busy += [o for o, _ in self.outputs if (r := c.get(f"/api/outputs/{o}")).status_code == 200 and r.json()["status"] in BUSY]
                if not busy:
                    return
                time.sleep(1)
            self.problem(f"{len(busy)} jobs never finished: {busy[:5]}")

    def report(self, seconds: float) -> None:
        print(f"\n{sum(self.count.values()):,} requests in {seconds:.0f} s, {self.count['scrape'] + self.count['crawl']} scrapes, {len(self.outputs)} files")
        for label, times in sorted(self.times.items(), key=lambda x: -max(x[1]))[:8]:
            times = sorted(times)
            print(f"  {label:38} {len(times):6}x   usually {times[len(times) // 2] * 1000:6.0f} ms   slowest {times[-1] * 1000:6.0f} ms")
        print(f"\n{'FAILED: ' + str(len(self.problems)) + ' problem(s)' if self.problems else 'PASSED: no problems'}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Stress test Distill")
    ap.add_argument("--seconds", type=int, default=60)
    ap.add_argument("--users", type=int, default=8)
    ap.add_argument("--seed", type=int, default=random.randrange(10_000), help="the same seed repeats the same choices")
    ap.add_argument("--no-browser", action="store_true", help="without the headless browser (faster, lighter)")
    ap.add_argument("--database", help="test on this database instead of a temporary SQLite file (use an empty one)")
    sys.exit(Stress(ap.parse_args()).run())
