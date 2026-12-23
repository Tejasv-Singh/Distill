"""A deliberately awkward website: wrong encodings, endless and broken responses, redirects to
places they shouldn't go. Used by the tests and by scripts/stress_test.py."""
from __future__ import annotations

import gzip
import http.server
import socketserver
import threading
import time
import zlib
from collections import Counter

WORDS = "This paragraph has a reasonable number of ordinary words so that the page counts as a real page with content. "


def html(title: str, body: str, head: str = "") -> bytes:
    return (f"<!doctype html><html lang='en'><head><meta charset='utf-8'><title>{title}</title>{head}</head>"
            f"<body>{body}</body></html>").encode()


def article(title: str, extra: str = "", n: int = 6) -> bytes:
    return html(title, f"<article><h1>{title}</h1><p>{WORDS * n}</p>{extra}</article>")


def gzip_bomb(megabytes: int) -> bytes:
    """A small file that unpacks to `megabytes` MB."""
    c = zlib.compressobj(9, zlib.DEFLATED, 31)
    out = [c.compress(b"<urlset>")]
    zeros = b"\0" * 1_000_000
    out += [c.compress(zeros) for _ in range(megabytes)]
    return b"".join(out) + c.flush()


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):  # noqa: ANN002
        pass

    def out(self, body: bytes, ctype: str | None = "text/html; charset=utf-8", status: int = 200, headers: dict | None = None) -> None:
        self.send_response(status)
        if ctype:
            self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, to: str, code: int = 302) -> None:
        self.send_response(code)
        self.send_header("Location", to)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):  # noqa: N802
        host = self.headers.get("Host", "").partition(":")[0]
        self.server.hits[(host, self.path.split("?")[0])] += 1
        try:
            self.route(self.path.split("?")[0], self.server)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def route(self, p: str, srv: "Site") -> None:
        port = srv.server_address[1]
        ascii_words = WORDS.encode() * 5
        if srv.down:
            return self.out(b"down", status=503, headers={"Retry-After": "99"})
        if p == "/robots.txt":
            return self.out(srv.robots, "text/plain") if srv.robots else self.out(b"none", "text/plain", 404)
        pages = {
            "/ok": lambda: self.out(article("Plain page")),
            "/away": lambda: self.out(article("Somewhere else")),
            # encodings
            "/bad-charset": lambda: self.out(article("Bad charset"), "text/html; charset=utf-8-foo"),
            "/bad-meta": lambda: self.out(b"<html><head><meta charset='x-nonsense'><title>M</title></head><body><p>" + ascii_words, "text/html"),
            "/cp1252": lambda: self.out(("<title>Q</title><p>\u201cSmart quotes\u201d \u2013 it\u2019s 5\u20ac " + WORDS * 5).encode("cp1252"),
                                        "text/html; charset=ISO-8859-1"),
            "/meta-utf16": lambda: self.out(b"<html><head><meta charset='utf-16'><title>S</title></head><body><p>" + ascii_words, "text/html"),
            "/bom-utf16": lambda: self.out(("<html><title>B</title><body><p>" + WORDS * 5).encode("utf-16"), "text/html"),
            "/sjis": lambda: self.out(("<title>\u65e5\u672c\u8a9e</title><p>" + "\u3053\u308c\u306f\u6587\u7ae0\u3067\u3059\u2460\u9ad9\u3002" * 30).encode("cp932"),
                                      "text/html; charset=Shift_JIS"),
            "/gb2312": lambda: self.out(("<title>\u4e2d\u6587</title><p>" + "\u8fd9\u662f\u4e2d\u6587\u6587\u7ae0\uff0c\u9555\u3002" * 40).encode("gbk"),
                                        "text/html; charset=gb2312"),
            # broken answers
            "/redirect-broken": lambda: self.redirect("http://[broken/"),
            "/redirect-loop": lambda: self.redirect("/redirect-loop"),
            "/bad-gzip": lambda: self.out(b"not gzip", "text/html", headers={"Content-Encoding": "gzip"}),
            "/empty": lambda: self.out(b""),
            "/huge": lambda: self.out(b"<p>" + b"x" * 9_000_000),
            "/pdf": lambda: self.out(b"%PDF-1.4", "application/pdf"),
            "/bomb.xml.gz": lambda: self.out(srv.bomb, "application/gzip"),
            "/cut.xml.gz": lambda: self.out(gzip.compress(b"<urlset>" + b"<url><loc>http://x.example/</loc></url>" * 2000)[:200], "application/gzip"),
            # ordinary things that look suspicious
            "/contact": lambda: self.out(html("Contact us", f"<h1>Contact us</h1><p>{WORDS * 8}</p><form><div class='g-recaptcha'></div></form>")),
            "/challenge": lambda: self.out(html("Just a moment...", "<p>Checking your browser</p><div class='g-recaptcha'></div>")),
            # crawling
            "/dup": lambda: self.out(article("Dup home", "<a href='/canon'>a</a> <a href='/canon/'>b</a> <a href='/alias'>c</a> <a href='/leave'>d</a>")),
            "/canon": lambda: self.redirect("/canon/", 301),
            "/alias": lambda: self.redirect("/canon/", 301),
            "/canon/": lambda: self.out(article("Canonical page")),
            "/leave": lambda: self.redirect(f"http://127.0.0.1:{srv.elsewhere}/index.html"),
            "/many": lambda: self.out(article("Many links", "".join(f"<a href='/w/{i}'>{i}</a> " for i in range(30)))),
            # a public page that tries to reach a private address: this same server, as 127.0.0.1
            "/to-internal": lambda: self.redirect(f"http://127.0.0.1:{port}/secret"),
            "/secret": lambda: self.out(html("INTERNAL", "<h1>TOP-SECRET-INTERNAL</h1>"), headers={"Access-Control-Allow-Origin": "*"}),
            "/iframe": lambda: self.out(html("Photos", f"<h1>Photos</h1><p>{WORDS}</p><iframe src='/to-internal' width=900 height=400></iframe>")),
            "/fetch": lambda: self.out(html("App", "<div id=app></div><script>const say=t=>{app.innerText=t+' word'.repeat(60)};"
                                                   "fetch('/to-internal').then(r=>r.text()).then(t=>say('LEAK '+t)).catch(()=>say('blocked'))</script>")),
            "/socket": lambda: self.out(html("Sock", f"<div id=app></div><script>const s=new WebSocket('ws://127.0.0.1:{port}/ws');"
                                                     "s.onerror=()=>{app.innerText='closed'+' word'.repeat(60)}</script>")),
            "/js": lambda: self.out(html("JS app", "<div id=root></div><script>setTimeout(()=>{root.innerHTML='<h1>Rendered by script</h1><p>'+"
                                                   "'dynamic words here '.repeat(60)+'</p>'},200)</script>")),
            "/busy-loop": lambda: self.out(html("Busy", "<div id=root></div><script>addEventListener('load',()=>{for(;;);})</script>")),
        }
        if p in pages:
            return pages[p]()
        if p.startswith("/w/"):
            time.sleep(0.02)
            return self.out(article("W " + p[3:]))
        if p == "/drip":                                  # a byte now and then, for ever
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            for ch in b"<html><body><p>" + WORDS.encode() * 50:
                self.wfile.write(bytes([ch]))
                self.wfile.flush()
                time.sleep(0.2)
            return None
        if p == "/cut-off":
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", "100000")
            self.end_headers()
            self.wfile.write(b"<p>cut")
            self.close_connection = True
            return None
        return self.out(b"<h1>404</h1>", status=404)


class Site(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    request_queue_size = 256

    def __init__(self, port: int = 0, elsewhere: int = 0):
        super().__init__(("127.0.0.1", port), Handler)
        self.hits: Counter = Counter()
        self.robots = b""
        self.bomb = b""
        self.down = False
        self.elsewhere = elsewhere            # port of "another website" on 127.0.0.1
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def handle_error(self, *a):  # noqa: ANN002
        pass
