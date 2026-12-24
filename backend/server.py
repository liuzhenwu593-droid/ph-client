"""PH parser backend — stdlib-only Python, zero dependencies.

Why stdlib instead of FastAPI: the deploy target is a free Cloady
container next to the user's Xray service. Zero dependencies means no
pip install step, no build failures, ~60 MB RAM, and it runs on any
Python 3.11+ host (Cloady / Render / any VPS) with a single command:
`PORT=8080 python3 server.py`.

Endpoints (all JSON, CORS open for the app):
  GET /                            -> {"ok": true, ...} (root, for host health checks)
  GET /health                      -> {"ok": true, ...}
  GET /api/home?page=1             -> most-viewed this month (Webmasters)
  GET /api/search?q=...&page=1     -> Webmasters search, 30/page
  GET /api/categories              -> Webmasters category list
  GET /api/category?id=37&page=1   -> videos in one category (site list)
  GET /api/video?viewkey=...       -> metadata + playable HLS sources
  GET /api/video_by_id?id=...     -> metadata only
  GET /api/author?path=/pornstar/eva-elfie&page=1&ordering=mostRecent
    -> one author's videos + preview clips (mobile author page)

The app loads media straight from phncdn.com. The one exception is
GET /api/hls?u=<phncdn url>: a referer-adding proxy for the HTML room
game, because browsers cannot set the Referer phncdn requires on .ts
segments (playlists load, segments 410 without it). It rewrites m3u8
lines back through itself and streams segments; only *.phncdn.com.

Signed HLS URLs expire 2h after issue; the app fetches /api/video fresh
on every play, never caches URLs across launches.
"""

import json
import os
import socket
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import ph_parse

# Tiny TTL cache for detail pages only: reopening the same video within
# 2 minutes reuses the (still valid, 2h) signed URLs instead of
# re-fetching the 1.6 MB detail page. Search/home are never cached.
_CACHE_TTL = 120
_cache = {}  # viewkey -> (timestamp, payload)


def _cached_video(viewkey):
    now = time.time()
    hit = _cache.get(viewkey)
    if hit and now - hit[0] < _CACHE_TTL:
        return hit[1]
    payload = ph_parse.video_sources(viewkey)
    try:
        payload["meta"] = ph_parse.video_by_id(viewkey)
    except Exception:
        payload["meta"] = None
    _cache[viewkey] = (now, payload)
    return payload


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep stdout clean-ish
        print(f"[{time.strftime('%H:%M:%S')}] {self.address_string()} {fmt % args}")

    def _send(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _query(self):
        parsed = urllib.parse.urlparse(self.path)
        return parsed.path, urllib.parse.parse_qs(parsed.query)

    def _int(self, qs, name, default):
        try:
            return max(1, int(qs.get(name, [default])[0]))
        except (TypeError, ValueError):
            return default


    def _proxy_hls(self, qs):
        target = qs.get("u", [""])[0]
        host = urllib.parse.urlparse(target).hostname or ""
        if not (host == "phncdn.com" or host.endswith(".phncdn.com")):
            self._send(400, {"error": "only phncdn.com urls"})
            return
        req = urllib.request.Request(target, headers={
            "Referer": "https://www.pornhub.com/",
            "Accept-Encoding": "identity",
            "User-Agent": "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36",
        })
        resp = None
        for attempt in range(4):
            try:
                resp = urllib.request.urlopen(req, timeout=30)
                break
            except Exception:
                if attempt == 3:
                    raise
        with resp:
            ctype = resp.headers.get("Content-Type", "")
            if "mpegurl" in ctype or target.split("?")[0].endswith(".m3u8"):
                raw = b""
                for attempt in range(4):
                    try:
                        chunks = []
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            chunks.append(chunk)
                        raw = b"".join(chunks)
                        break
                    except Exception:
                        if attempt == 3:
                            raise
                        resp = urllib.request.urlopen(req, timeout=30)
                text = raw.decode("utf-8", "replace")
                out = []
                for line in text.splitlines():
                    line = line.strip()
                    if line and not line.startswith("#"):
                        absolute = urllib.parse.urljoin(target, line)
                        line = "/api/hls?u=" + urllib.parse.quote(absolute, safe="")
                    out.append(line)
                body = ("\n".join(out) + "\n").encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/vnd.apple.mpegurl")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            else:
                # Buffer the whole segment with retries before sending
                # headers, so a truncated upstream read never reaches
                # the player as a half segment.
                data = b""
                for attempt in range(4):
                    try:
                        chunks = []
                        while True:
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            chunks.append(chunk)
                        data = b"".join(chunks)
                        break
                    except Exception:
                        if attempt == 3:
                            raise
                        resp = urllib.request.urlopen(req, timeout=30)
                self.send_response(200)
                self.send_header("Content-Type", ctype or "video/mp2t")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(data)

    def do_GET(self):
        path, qs = self._query()
        try:
            if path in ("/", "/health"):
                self._send(200, {"ok": True, "service": "ph-parser", "time": int(time.time())})
            elif path == "/api/home":
                page = self._int(qs, "page", 1)
                self._send(200, ph_parse.home(page))
            elif path == "/api/search":
                q = qs.get("q", [""])[0]
                page = self._int(qs, "page", 1)
                ordering = qs.get("ordering", ["mostviewed"])[0]
                period = qs.get("period", [""])[0]
                self._send(200, ph_parse.search(q, page, ordering, period))
            elif path == "/api/categories":
                self._send(200, ph_parse.categories())
            elif path == "/api/category":
                cid = qs.get("id", [""])[0]
                if not cid:
                    self._send(400, {"error": "missing id"})
                    return
                page = self._int(qs, "page", 1)
                self._send(200, ph_parse.category_videos(cid, page))
            elif path == "/api/video_by_id":
                viewkey = qs.get("id", [""])[0]
                if not viewkey:
                    self._send(400, {"error": "missing id"})
                    return
                self._send(200, ph_parse.video_by_id(viewkey))
            elif path == "/api/video":
                viewkey = qs.get("viewkey", [""])[0] or qs.get("url", [""])[0]
                if "view_video.php" in viewkey:
                    viewkey = urllib.parse.parse_qs(
                        urllib.parse.urlparse(viewkey).query
                    ).get("viewkey", [""])[0]
                if not viewkey:
                    self._send(400, {"error": "missing viewkey"})
                    return
                self._send(200, _cached_video(viewkey))
            elif path == "/api/author":
                apath = qs.get("path", [""])[0]
                if not apath or not apath.startswith(
                    ("/channels/", "/model/", "/users/", "/pornstar/")
                ):
                    self._send(400, {"error": "missing or invalid path"})
                    return
                page = self._int(qs, "page", 1)
                ordering = qs.get("ordering", ["mostRecent"])[0]
                self._send(200, ph_parse.author_videos(apath, page, ordering))
            elif path == "/api/hls":
                self._proxy_hls(qs)
            else:
                self._send(404, {"error": "not found", "path": path})
        except ph_parse.ParseError as exc:
            self._send(502, {"error": f"parse failed: {exc}"})
        except Exception as exc:  # noqa: BLE001 - surface as 502, keep serving
            self._send(502, {"error": f"upstream error: {exc}"})

    def do_OPTIONS(self):  # CORS preflight
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Content-Length", "0")
        self.end_headers()


class _Server(ThreadingHTTPServer):
    """ThreadingHTTPServer that binds IPv6 when given an IPv6 host.

    AlwaysData's User-program sites must listen on the IPv6 address in
    the IP env var (plus PORT); Cloady/local use 0.0.0.0. The stdlib
    server defaults to AF_INET, so an IPv6 host needs AF_INET6."""

    daemon_threads = True

    def __init__(self, address, handler):
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, handler)


if __name__ == "__main__":
    host = os.environ.get("IP", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    server = _Server((host, port), Handler)
    print(f"ph-parser listening on {host}:{port} (stdlib-only, no deps)")
    server.serve_forever()
