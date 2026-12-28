"""GUI server: offline, no sockets except one smoke test. Fixture DB + decisions in a temp data dir."""
import csv
import datetime as dt
import io
import json
import sys
import threading
import time
import urllib.request

import pytest

from carhunt import common, gui, run, store
from carhunt.common import Listing, load_yaml, now_utc
from carhunt.store import Store

CFG = load_yaml("config.yaml")
CAT = load_yaml("models.yaml")
LOCAL = {"Host": "127.0.0.1:8765"}
JSON = {**LOCAL, "Content-Type": "application/json"}


@pytest.fixture
def env(tmp_path, monkeypatch):
    for mod in (common, run, store):
        monkeypatch.setattr(mod, "ROOT", tmp_path)
    (tmp_path / "data").mkdir()
    cfg = json.loads(json.dumps(CFG))
    cfg["data_dir"] = "data"
    run_at = now_utc().replace(microsecond=0).isoformat()
    recent = (now_utc() - dt.timedelta(days=3)).isoformat()
    st = Store(cfg["paths"]["db"])
    cars = [
        Listing("haraj", "10", "https://haraj.com.sa/10/", "سبورتاج 2021 فل كامل", 48000, 2021, 110000, "الرياض",
                "kia_sportage", recent, description="سعودي نظيف", comment_count=2,
                comments=[{"body": "كم السعر", "by_seller": False}, {"body": "السعر 48 الف", "by_seller": True}]),
        Listing("haraj", "11", "https://haraj.com.sa/11/", "سبورتاج 2020 مصدوم", 38000, 2020, 140000, "الرياض",
                "kia_sportage", recent, description="<img src=x onerror=alert(1)>"),
        Listing("carswitch", "871118", "https://cs/871118", "2021 Kia Sportage", 48500, 2021, 129248, "riyadh",
                "kia_sportage", status={"switch_type": "safe", "specs": "saudi", "reserved": True}),
        Listing("haraj", "12", "https://haraj.com.sa/12/", "توسان 2020", 45000, 2020, 90000, "الرياض",
                "hyundai_tucson", recent),               # not reviewed yet -> pending
    ]
    for l in cars:
        st.upsert(l, None, run_at)
    st.log_run("haraj", 3, run_at)
    st.log_run("carswitch", 1, run_at)
    st.commit()
    (tmp_path / "data/last_run.json").write_text(json.dumps({"run_at": run_at, "sources": ["haraj", "carswitch"], "stats": {}}))
    dec = [{"source": "haraj", "source_id": "10", "decision": "keep", "reasons": [], "notes": "Saudi spec, 1 owner"},
           {"source": "haraj", "source_id": "11", "decision": "exclude", "reasons": ["accident"], "notes": ""},
           {"source": "carswitch", "source_id": "871118", "decision": "keep", "reasons": [], "notes": "Saudi",
            "inspection_note": "Clean, 2 light panel notes"}]
    (tmp_path / "data/review_decisions.jsonl").write_text("".join(json.dumps(d) + "\n" for d in dec))
    (tmp_path / "data/shortlist.json").write_text(json.dumps(["haraj:10"]))
    (tmp_path / "data/contacts.json").write_text(json.dumps({"haraj:10": "+966500000000"}))
    app = gui.App(loader=lambda p: (cfg, CAT), profile_list=[""])
    return tmp_path, cfg, app


def call(app, method, path, body=None, headers=None):
    raw = json.dumps(body).encode() if isinstance(body, (dict, list)) else (body or b"")
    code, hdrs, out = app.handle(method, path, headers if headers is not None else (JSON if method == "POST" else LOCAL), raw)
    return code, hdrs, (json.loads(out) if hdrs["Content-Type"].startswith("application/json") else out)


def protected(tmp_path):
    return {p: p.read_bytes() for p in (tmp_path / "data").iterdir()
            if p.name in ("review_decisions.jsonl", "shortlist.json", "shortlist2.json", "watch.json")}


def test_build_rows_matches_report_csv(env):
    tmp_path, cfg, _ = env
    run.cmd_report(cfg, CAT)
    written = (tmp_path / cfg["paths"]["report_csv"]).read_bytes().decode("utf-8-sig")
    rows, pending, gone, last = run.build_rows(cfg, CAT, Store(cfg["paths"]["db"]))
    buf = io.StringIO(newline="")
    w = csv.DictWriter(buf, fieldnames=run.CSV_COLUMNS, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    assert buf.getvalue() == written
    assert next(csv.reader(io.StringIO(written))) == run.CSV_COLUMNS          # extras never reach the CSV
    assert pending == 1 and gone == [] and last["sources"] == ["haraj", "carswitch"]
    assert {r["id"] for r in rows} == {"10", "871118"}
    assert all({"title", "city", "tier", "_active"} <= set(r) for r in rows)


def test_api_cars_shape(env):
    _, _, app = env
    code, _, j = call(app, "GET", "/api/cars?profile=")
    assert code == 200
    assert j["pending"] == 1 and j["models"] == ["kia_sportage"] and j["profiles"] == [{"id": "", "label": "SUVs"}]
    rows = {r["key"]: r for r in j["rows"]}
    assert set(rows) == {"haraj:10", "carswitch:871118"}
    assert rows["haraj:10"]["interaction"] == "Short list" and rows["haraj:10"]["active"] is True
    assert rows["carswitch:871118"]["reserved"] == "yes"
    assert "_active" not in rows["haraj:10"] and j["notes"] == {}


def test_api_car_detail(env):
    _, _, app = env
    code, _, j = call(app, "GET", "/api/car/haraj/10?profile=")
    assert code == 200
    assert j["contact"] == "+966500000000" and j["description"] == "سعودي نظيف"
    assert j["comments"][1] == {"body": "السعر 48 الف", "by_seller": True}
    assert j["row"]["review"] == "Saudi spec, 1 owner" and isinstance(j["changes"], list)
    assert call(app, "GET", "/api/car/haraj/11?profile=")[0] == 404        # excluded cars are not served
    assert call(app, "GET", "/api/car/haraj/10?profile=nope")[0] == 400
    assert call(app, "GET", "/api/car/haraj?profile=")[0] == 404


def test_note_write_is_atomic_and_validated(env):
    tmp_path, _, app = env
    before = protected(tmp_path)
    code, _, j = call(app, "POST", "/api/note", {"profile": "", "key": "haraj:10", "fav": True, "status": "to call", "note": "ask km"})
    assert code == 200 and j["note"]["fav"] is True and j["note"]["status"] == "to call"
    saved = json.loads((tmp_path / "data/gui_notes.json").read_text())
    assert saved["haraj:10"]["note"] == "ask km"
    assert not list((tmp_path / "data").glob("*.tmp"))                    # temp file renamed away
    assert call(app, "GET", "/api/cars?profile=")[2]["notes"]["haraj:10"]["fav"] is True
    # clearing everything removes the entry
    call(app, "POST", "/api/note", {"profile": "", "key": "haraj:10", "fav": False, "status": "", "note": ""})
    assert json.loads((tmp_path / "data/gui_notes.json").read_text()) == {}
    for bad in ({"profile": "", "key": "haraj:11", "fav": True},           # not a report car
                {"profile": "x", "key": "haraj:10", "fav": True},
                {"profile": "", "key": "haraj:10", "status": "bought"},
                {"profile": "", "key": "haraj:10", "fav": "yes"},
                {"profile": "", "key": "haraj:10", "note": "x" * 501},
                {"profile": "", "key": ["haraj:10"]}):
        assert call(app, "POST", "/api/note", bad)[0] == 400, bad
    assert call(app, "POST", "/api/note", b"not json")[0] == 400
    assert call(app, "POST", "/api/note", b"[1]")[0] == 400
    assert protected(tmp_path) == before                                   # decisions/shortlists untouched
    assert not (tmp_path / "data/watch.json").exists() and not (tmp_path / "data/shortlist2.json").exists()


def test_post_needs_json_and_local_host(env):
    _, _, app = env
    body = {"profile": "", "key": "haraj:10", "fav": True}
    assert call(app, "POST", "/api/note", body, {**LOCAL, "Content-Type": "text/plain"})[0] == 415
    assert call(app, "POST", "/api/note", body, {"Host": "evil.example:8765", "Content-Type": "application/json"})[0] == 403
    assert call(app, "GET", "/api/cars?profile=", headers={"Host": "evil.example"})[0] == 403
    assert call(app, "GET", "/api/cars?profile=", headers={"Host": "192.168.1.5:8765"})[0] == 403   # not in LAN mode
    assert call(app, "GET", "/api/cars?profile=", headers={"Host": "localhost:8765"})[0] == 200
    assert call(app, "GET", "/api/cars?profile=", headers={"Host": "[::1]:8765"})[0] == 200
    assert call(app, "POST", "/api/run", {"profile": "", "cmd": "fetch"})[0] == 400    # fetch stays with Claude


def test_token_in_lan_mode(env):
    _, cfg, _ = env
    app = gui.App(token="family42", lan=True, loader=lambda p: (cfg, CAT), profile_list=[""])
    lan = {"Host": "192.168.1.5:8765"}
    assert call(app, "GET", "/api/cars?profile=", headers=lan)[0] == 403
    assert call(app, "GET", "/api/cars?profile=", headers={**lan, "Cookie": "carhunt_token=wrong"})[0] == 403
    assert call(app, "GET", "/api/cars?profile=&token=%D8%B3", headers=lan)[0] == 403      # non-ASCII token
    code, hdrs, _ = call(app, "GET", "/?token=family42", headers=lan)
    assert code == 200 and "carhunt_token=family42" in hdrs["Set-Cookie"] and "HttpOnly" in hdrs["Set-Cookie"]
    assert call(app, "GET", "/api/cars?profile=", headers={**lan, "Cookie": "carhunt_token=family42"})[0] == 200
    assert call(app, "GET", "/api/cars?profile=", headers={"Host": "rebind.example", "Cookie": "carhunt_token=family42"})[0] == 403
    with pytest.raises(SystemExit):
        gui.serve("0.0.0.0", 0, token="")                                  # LAN without a token is refused


def test_busy_database_answers_retry(env, monkeypatch):
    _, _, app = env
    import sqlite3

    def locked(*a):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(run, "build_rows", locked)
    code, _, j = call(app, "GET", "/api/cars?profile=")
    assert code == 503 and j["error"] == "data busy, retry"


def test_rows_cached_until_data_changes(env, monkeypatch):
    tmp_path, _, app = env
    calls = []
    real = run.build_rows
    monkeypatch.setattr(run, "build_rows", lambda *a: calls.append(1) or real(*a))
    call(app, "GET", "/api/cars?profile=")
    call(app, "GET", "/api/cars?profile=")
    assert len(calls) == 1
    p = tmp_path / "data/shortlist.json"
    p.write_text(json.dumps([]))
    import os
    os.utime(p, ns=(p.stat().st_mtime_ns + 10**9,) * 2)
    rows = call(app, "GET", "/api/cars?profile=")[2]["rows"]
    assert len(calls) == 2 and all(r["interaction"] == "" for r in rows)


def test_recheck_includes_gui_favourites(env, monkeypatch):
    tmp_path, cfg, _ = env
    (tmp_path / "data/gui_notes.json").write_text(json.dumps({"haraj:99": {"fav": True}, "haraj:98": {"note": "x"},
                                                              "carswitch:1": {"fav": True}}))
    seen = []
    monkeypatch.setattr(run.haraj_api, "ad_is_live", lambda i, d: seen.append(i) or True)
    run.cmd_recheck(cfg)
    assert sorted(seen) == ["10", "99"]


def test_index_served_and_http_smoke(env):
    _, _, app = env
    code, hdrs, body = call(app, "GET", "/")
    assert code == 200 and hdrs["Content-Type"].startswith("text/html") and b"innerHTML" not in body
    srv = gui.ThreadingHTTPServer(("127.0.0.1", 0), gui.make_handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/api/cars?profile="
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(url, timeout=5) as r:
            assert r.status == 200 and len(json.loads(r.read())["rows"]) == 2
        import http.client
        for length in ("-5", "abc"):                                       # bad Content-Length: no hang, no crash
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            c.putrequest("POST", "/api/note")
            c.putheader("Content-Type", "application/json")
            c.putheader("Content-Length", length)
            c.endheaders()
            assert c.getresponse().status == 400
            c.close()
    finally:
        srv.shutdown()
        srv.server_close()


def fake_claude(tmp_path, monkeypatch):
    """A stand-in for the Claude Code CLI: records its arguments, prints a line, exits 0."""
    exe = tmp_path / "claude"
    exe.write_text(f"#!{sys.executable}\nimport json, sys\n"
                   f"open({str(tmp_path / 'argv.json')!r}, 'w').write(json.dumps(sys.argv[1:]))\nprint('review done')\n")
    exe.chmod(0o755)
    monkeypatch.setenv("CARHUNT_CLAUDE", str(exe))
    return tmp_path / "argv.json"


def wait_job(app):
    for _ in range(100):
        st = app.job_state()
        if not st["running"]:
            return st
        time.sleep(0.05)
    raise AssertionError("job did not finish")


def test_full_hunt_runs_local_claude(env, monkeypatch):
    tmp_path, _, app = env
    argv_file = fake_claude(tmp_path, monkeypatch)
    assert call(app, "GET", "/api/run")[2]["hunt_available"] is True
    assert call(app, "POST", "/api/run", {"profile": "", "cmd": "hunt"})[0] == 200
    st = wait_job(app)
    assert st["code"] == 0 and "review done" in st["log"] and st["log"][0].startswith("$ claude -p")
    argv = json.loads(argv_file.read_text())
    assert argv[:2] == ["-p", "/car-hunt"] and "--allowedTools" in argv and "Bash(python -m carhunt.run:*)" in argv
    assert gui.hunt_prompt("sedans") == "/sedan-hunt"
    assert "--profile friend" in gui.hunt_prompt("friend") and "data/friend/" in gui.hunt_prompt("friend")


def test_full_hunt_needs_claude_installed(env, monkeypatch):
    _, _, app = env
    monkeypatch.delenv("CARHUNT_CLAUDE", raising=False)
    monkeypatch.setattr(gui.shutil, "which", lambda name: None)
    assert call(app, "GET", "/api/run")[2]["hunt_available"] is False
    code, _, out = call(app, "POST", "/api/run", {"profile": "", "cmd": "hunt"})
    assert code == 400 and "not installed" in out["error"]
    assert app.job_state()["running"] is False
