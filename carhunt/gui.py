"""Small local web GUI over the report: browse, filter, compare, favourite and share cars.

    python -m carhunt.run gui                                   # http://127.0.0.1:8765, opens the browser
    python -m carhunt.run gui --host 0.0.0.0 --token WORD       # family on the same Wi-Fi: http://<this pc>:8765/?token=WORD

Stdlib only. Reads the same rows as `report` (run.build_rows). Writes only data/<profile>/gui_notes.json
(favourites, status, private note); never the review decisions, shortlists, watch list or the sheet.
"""
from __future__ import annotations

import datetime as dt
import hmac
import ipaddress
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import webbrowser
from collections import deque
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from . import common, run
from .store import Store

INDEX = Path(__file__).parent / "gui" / "index.html"
STATUSES = ("", "to call", "called", "visited", "rejected")
NOTE_MAX = 500
COOKIE = "carhunt_token"
HUNT_TIMEOUT_S = 2 * 3600          # a full fetch + review takes 15–40 min; kill a run that hangs
HUNT_TOOLS = ["Bash(python -m carhunt.run:*)", "Read", "Edit", "Write", "Glob", "Grep"]
WATCHED = ("review_decisions.jsonl", "shortlist.json", "shortlist2.json", "recheck.json", "syarah_reports.json",
           "last_run.json")


def profiles() -> list[str]:
    """'' (the SUV hunt) plus every profile with a models_<name>.yaml."""
    return [""] + sorted(p.stem[len("models_"):] for p in run.ROOT.glob("models_*.yaml"))


def claude_bin() -> str | None:
    """The Claude Code CLI on this PC (signed in with the owner's subscription); CARHUNT_CLAUDE overrides (tests)."""
    return os.environ.get("CARHUNT_CLAUDE") or shutil.which("claude")


def hunt_prompt(profile: str) -> str:
    if not profile:
        return "/car-hunt"
    if profile == "sedans":
        return "/sedan-hunt"
    return (f"Run the car hunt for profile '{profile}': follow .claude/commands/car-hunt.md exactly, but add "
            f"`--profile {profile}` to every `python -m carhunt.run` command and use the files under data/{profile}/ "
            f"(review_queue.jsonl, review_decisions.jsonl, shortlist.json). Never touch other profiles' files.")


class Busy(Exception):
    pass


class App:
    """All GUI logic, independent of the HTTP plumbing (tests call `handle` directly)."""

    def __init__(self, token: str = "", lan: bool = False, loader=common.load_profile, profile_list=None):
        self.token, self.lan, self.loader = token, lan, loader
        self.profile_list = profile_list if profile_list is not None else profiles()
        self.lock = threading.RLock()               # one lock: the shared Stores, the row cache, gui_notes writes
        self.ctx: dict[str, tuple] = {}             # profile -> (cfg, catalogue, Store)
        self.cache: dict[str, tuple] = {}           # profile -> (key, payload)
        self.job = {"cmd": None, "profile": None, "running": False, "code": None, "log": deque(maxlen=200)}

    # ------------------------------------------------------------------ data
    def _ctx(self, profile: str):
        if profile not in self.ctx:
            cfg, cat = self.loader(profile)
            self.ctx[profile] = (cfg, cat, Store(cfg["paths"]["db"], shared=True))
        return self.ctx[profile]

    def _cache_key(self, cfg) -> tuple:
        files = [run.ROOT / cfg["paths"]["db"]] + [run._data(cfg, n) for n in WATCHED]
        return tuple(f.stat().st_mtime_ns if f.exists() else None for f in files) + (dt.date.today(),)

    def cars(self, profile: str) -> dict:
        with self.lock:
            cfg, cat, store = self._ctx(profile)
            key = self._cache_key(cfg)
            hit = self.cache.get(profile)
            if hit and hit[0] == key:
                return hit[1]
            try:
                rows, pending, _gone, last = run.build_rows(cfg, cat, store)
            except sqlite3.OperationalError as e:
                raise Busy() from e
            out = [{**{k: v for k, v in r.items() if k != "_active"}, "active": r["_active"],
                    "key": f"{r['source']}:{r['id']}"} for r in rows]
            payload = {"profile": profile, "rows": out, "pending": pending,
                       "last_fetch": (last.get("run_at") or "")[:16],
                       "models": sorted({r["model"] for r in out})}
            self.cache[profile] = (key, payload)
            return payload

    def car(self, profile: str, source: str, sid: str) -> dict | None:
        with self.lock:
            rows = {r["key"]: r for r in self.cars(profile)["rows"]}
            row = rows.get(f"{source}:{sid}")
            if not row:
                return None
            _cfg, _cat, store = self._ctx(profile)
            try:
                db = store.db.execute("SELECT payload FROM listings WHERE source=? AND source_id=?",
                                      (source, sid)).fetchone()
                changes = [dict(c) for c in store.changes_for(source, sid)]
            except sqlite3.OperationalError as e:
                raise Busy() from e
        p = json.loads(db["payload"]) if db else {}
        contacts = run._read_json(run.ROOT / "data" / "contacts.json")
        return {"row": row, "description": p.get("description") or "", "seller": p.get("seller"),
                "comments": [{"body": c.get("body", ""), "by_seller": bool(c.get("by_seller"))} for c in p.get("comments") or []],
                "changes": changes, "contact": contacts.get(f"{source}:{sid}")}

    def notes(self, profile: str) -> dict:
        return run._read_json(run._data(self._ctx(profile)[0], "gui_notes.json"))

    def save_note(self, body: dict) -> dict:
        profile, key = body.get("profile", ""), body.get("key")
        if profile not in self.profile_list:
            raise ValueError("unknown profile")
        if not isinstance(key, str) or key not in {r["key"] for r in self.cars(profile)["rows"]}:
            raise ValueError("unknown car")
        if "fav" in body and not isinstance(body["fav"], bool):
            raise ValueError("fav must be true/false")
        if "status" in body and body["status"] not in STATUSES:
            raise ValueError("unknown status")
        if "note" in body and (not isinstance(body["note"], str) or len(body["note"]) > NOTE_MAX):
            raise ValueError(f"note must be text of at most {NOTE_MAX} characters")
        with self.lock:
            path = run._data(self._ctx(profile)[0], "gui_notes.json")
            notes = run._read_json(path)
            n = {**notes.get(key, {}), **{k: body[k] for k in ("fav", "status", "note") if k in body}}
            if n.get("fav") or n.get("status") or n.get("note"):
                n["updated"] = common.now_utc().replace(microsecond=0).isoformat()
                notes[key] = n
            else:
                notes.pop(key, None)
            atomic_write(path, json.dumps(notes, ensure_ascii=False, indent=1))
            return notes.get(key, {})

    # ------------------------------------------------------------------ jobs (recheck / report)
    def start_job(self, profile: str, cmd: str) -> None:
        """recheck / report: the CLI. hunt: fetch + Claude review + recheck + report through the local Claude Code CLI."""
        if profile not in self.profile_list or cmd not in ("recheck", "report", "hunt"):
            raise ValueError("unknown profile or command")
        with self.lock:
            if self.job["running"]:
                raise ValueError(f"{self.job['cmd']} is still running")
            if cmd == "hunt":
                exe = claude_bin()
                if not exe:
                    raise ValueError("Claude Code is not installed on this PC, so a full hunt can't run from here")
                argv = [exe, "-p", hunt_prompt(profile), "--allowedTools", *HUNT_TOOLS]
                shown = "$ claude -p " + json.dumps(hunt_prompt(profile), ensure_ascii=False)
            else:
                argv = [sys.executable, "-m", "carhunt.run"] + (["--profile", profile] if profile else []) + [cmd]
                shown = "$ python " + " ".join(argv[1:])
            proc = subprocess.Popen(argv, cwd=run.ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace")
            self.job.update(cmd=cmd, profile=profile, running=True, code=None)
            self.job["log"].clear()
            self.job["log"].append(shown)
        if cmd == "hunt":
            timer = threading.Timer(HUNT_TIMEOUT_S, self._kill, args=(proc,))
            timer.daemon = True
            timer.start()
        threading.Thread(target=self._follow, args=(proc,), daemon=True).start()

    def _kill(self, proc) -> None:
        if proc.poll() is None:
            with self.lock:
                self.job["log"].append(f"Stopped: no result after {HUNT_TIMEOUT_S // 60} minutes.")
            proc.kill()

    def _follow(self, proc) -> None:
        for line in proc.stdout:
            with self.lock:
                self.job["log"].append(line.rstrip("\n"))
        code = proc.wait()
        with self.lock:
            self.job.update(code=code, running=False)

    def job_state(self) -> dict:
        with self.lock:
            state = {k: (list(v) if k == "log" else v) for k, v in self.job.items()}
        state["hunt_available"] = bool(claude_bin())
        return state

    # ------------------------------------------------------------------ HTTP
    def host_ok(self, host: str) -> bool:
        """Blocks DNS-rebinding: only localhost names, or in LAN mode an IP address or this machine's name."""
        h = (host or "").strip().lower()
        h = h[1:h.find("]")] if h.startswith("[") else h.rsplit(":", 1)[0] if h.count(":") == 1 else h
        if h in ("localhost", "127.0.0.1", "::1"):
            return True
        if not self.lan:
            return False
        try:
            ipaddress.ip_address(h)
            return True
        except ValueError:
            name = socket.gethostname().lower()
            return h in (name, name + ".local", name.split(".")[0] + ".local")

    def token_ok(self, query: dict, cookie: str) -> tuple[bool, bool]:
        """(allowed, set the cookie now)"""
        if not self.token:
            return True, False
        given = (query.get("token") or [""])[0]
        if given and same(given, self.token):
            return True, True
        c = SimpleCookie()
        try:
            c.load(cookie or "")
        except Exception:
            return False, False
        return bool(COOKIE in c and same(c[COOKIE].value, self.token)), False

    def handle(self, method: str, target: str, headers: dict, body: bytes = b"") -> tuple[int, dict, bytes]:
        h = {k.lower(): v for k, v in headers.items()}
        url = urlsplit(target)
        q = parse_qs(url.query)
        if not self.host_ok(h.get("host", "")):
            return reply(403, {"error": "bad host"})
        ok, set_cookie = self.token_ok(q, h.get("cookie", ""))
        if not ok:
            return reply(403, {"error": "token needed: open the link with ?token=…"})
        extra = {"Set-Cookie": f"{COOKIE}={self.token}; Path=/; HttpOnly; SameSite=Strict"} if set_cookie else {}
        profile = (q.get("profile") or [""])[0]
        try:
            if method == "GET" and url.path == "/":
                return 200, {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store", **extra}, INDEX.read_bytes()
            if method == "GET" and url.path == "/api/run":
                return reply(200, self.job_state())
            if method == "GET" and (url.path == "/api/cars" or url.path.startswith("/api/car/")):
                if profile not in self.profile_list:
                    return reply(400, {"error": "unknown profile"})
                if url.path == "/api/cars":
                    data = dict(self.cars(profile), notes=self.notes(profile),
                                profiles=[{"id": p, "label": p.capitalize() if p else "SUVs"} for p in self.profile_list])
                    return reply(200, data, extra)
                parts = url.path.split("/")
                if len(parts) != 5:
                    return reply(404, {"error": "not found"})
                car = self.car(profile, parts[3], parts[4])
                return reply(200, car, extra) if car else reply(404, {"error": "not found"})
            if method == "POST" and url.path in ("/api/note", "/api/run"):
                if h.get("content-type", "").split(";")[0].strip() != "application/json":
                    return reply(415, {"error": "JSON only"})
                try:
                    data = json.loads(body or b"{}")
                    if not isinstance(data, dict):
                        raise ValueError
                except ValueError:
                    return reply(400, {"error": "bad JSON"})
                if url.path == "/api/note":
                    return reply(200, {"ok": True, "note": self.save_note(data)})
                self.start_job(data.get("profile", ""), data.get("cmd"))
                return reply(200, self.job_state())
            return reply(404, {"error": "not found"})
        except (Busy, sqlite3.OperationalError):
            return reply(503, {"error": "data busy, retry"})
        except ValueError as e:
            return reply(400, {"error": str(e) or "bad request"})


def same(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode(), b.encode())


def reply(code: int, obj, extra: dict | None = None) -> tuple[int, dict, bytes]:
    return code, {"Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", **(extra or {})}, \
        json.dumps(obj, ensure_ascii=False, default=str).encode()


def atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        def _go(self, method):
            try:
                n = max(0, min(int(self.headers.get("Content-Length") or 0), 64_000))
            except ValueError:
                n = 0
            code, hdrs, body = app.handle(method, self.path, dict(self.headers.items()), self.rfile.read(n) if n else b"")
            self.send_response(code)
            for k, v in {**hdrs, "Content-Length": str(len(body)), "X-Content-Type-Options": "nosniff"}.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._go("GET")

        def do_POST(self):
            self._go("POST")

        def log_request(self, code="-", size="-"):      # quiet: errors only
            if isinstance(code, int) and code >= 400:
                super().log_request(code, size)
    return Handler


def serve(host: str = "127.0.0.1", port: int = 8765, token: str = "", profile: str = "") -> None:
    lan = host not in ("127.0.0.1", "localhost", "::1")
    if lan and not token:
        raise SystemExit("gui: --host other than 127.0.0.1 needs --token WORD (the family opens the link with ?token=WORD)")
    if token and not (len(token) >= 6 and token.replace("-", "").replace("_", "").isalnum() and token.isascii()):
        raise SystemExit("gui: --token must be at least 6 letters/digits (- and _ allowed)")
    app = App(token=token, lan=lan)
    if profile not in app.profile_list:
        raise SystemExit(f"gui: unknown profile {profile!r}")
    srv = ThreadingHTTPServer((host, port), make_handler(app))
    query = "&".join(x for x in (profile and f"profile={profile}", token and f"token={token}") if x)
    url = f"http://{'127.0.0.1' if not lan else socket.gethostname()}:{srv.server_address[1]}/" + (f"?{query}" if query else "")
    print(f"carhunt GUI on {url}  (Ctrl+C to stop)")
    if not lan:
        threading.Timer(0.5, webbrowser.open, args=(url,)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
