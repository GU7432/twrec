"""Tests for web control mode: authentication, CSRF, rate limiting, activity log and all control APIs."""

import http.client
import json
import threading
import time
import urllib.request
from http.cookies import SimpleCookie
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
import requests

import twrec.cli
import twrec.jobs
import twrec.util
import twrec.web
import twrec.web_control
import twrec.youtube
from conftest import MEDIA, load


class Client:
    """Thin HTTP client for testing the status page server without using requests."""

    def __init__(self, port: int):
        self.port = port
        self.host = f"127.0.0.1:{port}"
        self.cookies: dict[str, str] = {}
        self.csrf: str | None = None

    def request(self, method: str, path: str, body=None, headers: dict | None = None,
                origin: str | None = ..., csrf: str | None = ..., content_type: str | None = "application/json"):
        hdrs = {"Host": self.host}
        if self.cookies:
            hdrs["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        if method == "POST":
            if origin is ...:
                hdrs["Origin"] = f"http://{self.host}"
            elif origin is not None:
                hdrs["Origin"] = origin
            if content_type is not None:
                hdrs["Content-Type"] = content_type
            tok = self.csrf if csrf is ... else csrf
            if tok:
                hdrs["X-Twrec-CSRF"] = tok
        if headers:
            hdrs.update(headers)
        raw = b""
        if isinstance(body, (bytes, bytearray)):
            raw = bytes(body)
        elif isinstance(body, str):
            raw = body.encode("utf-8")
        elif body is not None:
            raw = json.dumps(body).encode("utf-8")
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, body=raw if method == "POST" else None, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            resp_headers = resp.getheaders()
        finally:
            conn.close()
        for k, v in resp_headers:
            if k.lower() == "set-cookie":
                sc = SimpleCookie()
                sc.load(v)
                for name, morsel in sc.items():
                    if morsel["max-age"] == "0" or not morsel.value:
                        self.cookies.pop(name, None)
                    else:
                        self.cookies[name] = morsel.value
        parsed = None
        if data and any(k.lower() == "content-type" and "application/json" in v for k, v in resp_headers):
            parsed = json.loads(data.decode("utf-8"))
        return SimpleNamespace(status=resp.status, data=data, json=parsed,
                               headers={k.lower(): v for k, v in resp_headers},
                               raw_headers=resp_headers)

    def login(self, token: str, remember: bool = False):
        r = self.request("POST", "/api/login", {"token": token, "remember": remember}, csrf=None)
        if r.status == 200 and r.json:
            self.csrf = r.json.get("csrf")
        return r


@pytest.fixture
def start_web():
    servers = []

    def start(cfg, control=None):
        srv = twrec.web.make_web_server(cfg, "127.0.0.1", 0, control=control)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        servers.append((srv, t))
        return srv, Client(port)

    yield start
    for srv, t in servers:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


# ───────────── P0: Read-only default, auth, CSRF, rate limit ─────────────


def test_default_is_readonly_and_rejects_mutations(make_cfg, start_web):
    cfg = make_cfg()
    srv, c = start_web(cfg)
    assert not cfg.web_token_file.exists()

    s = c.request("GET", "/api/session")
    assert s.status == 200
    assert s.json == {"control": False, "public_view": True, "logged_in": False, "csrf": None}
    assert c.request("GET", "/api/state").status == 200
    assert c.request("GET", "/api/files").status == 200
    assert c.request("GET", "/api/activity").status == 403
    assert c.request("POST", "/api/login", {"token": "x"}).status == 403
    assert c.request("POST", "/api/channels/add", {"channels": ["foo"]}).status == 403


def test_login_cookie_attributes_logout_and_token_rotation(make_cfg, start_web, capsys):
    cfg = make_cfg("[web]\ncontrol = true")
    srv, c = start_web(cfg)
    assert cfg.web_token_file.exists()
    assert cfg.web_token_file.stat().st_mode & 0o777 == 0o600
    token = twrec.web_control.read_web_token(cfg)
    assert token and len(token) >= 32

    # Wrong token fails
    r = c.login("wrong-token")
    assert r.status == 401 and not r.json["ok"]

    # Correct token with remember=True sets Max-Age and HttpOnly/SameSite=Strict
    r = c.login(token, remember=True)
    assert r.status == 200 and r.json["ok"] and c.csrf
    sc = r.headers["set-cookie"]
    assert "HttpOnly" in sc and "SameSite=Strict" in sc and "Max-Age=2592000" in sc

    s = c.request("GET", "/api/session")
    assert s.json["logged_in"] is True and s.json["csrf"] == c.csrf

    # Rotating token via CLI immediately invalidates existing sessions
    capsys.readouterr()
    twrec.cli.cmd_web_token(SimpleNamespace(config=str(cfg.path), rotate=True))
    new_token = capsys.readouterr().out.strip()
    assert new_token != token
    assert c.request("GET", "/api/session").json["logged_in"] is False
    assert c.request("POST", "/api/channels/add", {"channels": ["foo"]}).status == 401

    # Sign in with new token, then log out: reused old cookie is revoked
    assert c.login(new_token).status == 200
    saved_cookie = dict(c.cookies)
    saved_csrf = c.csrf
    out = c.request("POST", "/api/logout", {})
    assert out.status == 200 and "twrec_session" not in c.cookies
    c.cookies = saved_cookie
    c.csrf = saved_csrf
    assert c.request("GET", "/api/session").json["logged_in"] is False
    assert c.request("POST", "/api/channels/add", {"channels": ["foo"]}).status == 401


def test_onetime_login_link(make_cfg, start_web):
    cfg = make_cfg("[web]\ncontrol = true")
    srv, c = start_web(cfg)
    code = srv.web_control.mint_login_code()

    # First use succeeds, sets session cookie, redirects to /
    r = c.request("GET", f"/?login={code}")
    assert r.status == 303 and r.headers["location"] == "/"
    assert "twrec_session" in c.cookies
    assert c.request("GET", "/api/session").json["logged_in"] is True

    # Second use of the same link fails
    c2 = Client(c.port)
    r2 = c2.request("GET", f"/?login={code}")
    assert r2.status == 303 and r2.headers["location"] == "/#login-invalid"
    assert "twrec_session" not in c2.cookies


def test_login_rate_limit_lockout(make_cfg, start_web, clock):
    cfg = make_cfg("[web]\ncontrol = true")
    srv, c = start_web(cfg)
    token = twrec.web_control.read_web_token(cfg)

    for _ in range(4):
        assert c.login("bad").status == 401
    # 5th failure triggers 10-minute lockout
    r5 = c.login("bad")
    assert r5.status == 429 and int(r5.headers["retry-after"]) == 600
    # Even the right token is rejected during lockout
    assert c.login(token).status == 429
    # After lockout expires, login works again
    clock.now += 601
    assert c.login(token).status == 200


def test_public_view_false_blocks_unauthenticated_reads(make_cfg, start_web):
    cfg = make_cfg("[web]\ncontrol = true\npublic_view = false")
    srv, c = start_web(cfg)
    assert c.request("GET", "/").status == 200
    assert c.request("GET", "/api/session").json == {
        "control": True, "public_view": False, "logged_in": False, "csrf": None,
    }
    assert c.request("GET", "/api/state").status == 401
    assert c.request("GET", "/api/files").status == 401
    assert c.request("GET", "/api/activity").status == 401

    assert c.login(twrec.web_control.read_web_token(cfg)).status == 200
    assert c.request("GET", "/api/state").status == 200
    assert c.request("GET", "/api/files").status == 200
    assert c.request("GET", "/api/activity").status == 200


def test_csrf_and_origin_enforcement(make_cfg, start_web):
    cfg = make_cfg("[web]\ncontrol = true")
    cfg.channels_file.write_text("foo\n")
    srv, c = start_web(cfg)
    assert c.login(twrec.web_control.read_web_token(cfg)).status == 200

    # Missing Origin/Referer
    assert c.request("POST", "/api/channels/switch",
                     {"channel": "foo", "switch": "upload", "on": False}, origin=None).status == 403
    # Cross-origin
    assert c.request("POST", "/api/channels/switch",
                     {"channel": "foo", "switch": "upload", "on": False},
                     origin="https://evil.example").status == 403
    # Missing CSRF header
    assert c.request("POST", "/api/channels/switch",
                     {"channel": "foo", "switch": "upload", "on": False}, csrf=None).status == 403
    # Wrong CSRF header
    assert c.request("POST", "/api/channels/switch",
                     {"channel": "foo", "switch": "upload", "on": False}, csrf="wrong").status == 403
    # Non-JSON Content-Type
    assert c.request("POST", "/api/channels/switch",
                     {"channel": "foo", "switch": "upload", "on": False},
                     content_type="application/x-www-form-urlencoded").status == 415
    # Oversized body
    assert c.request("POST", "/api/channels/switch",
                     body=b"x" * (twrec.web_control.MAX_BODY_BYTES + 1)).status == 413
    # All checks pass
    r = c.request("POST", "/api/channels/switch",
                  {"channel": "foo", "switch": "upload", "on": False})
    assert r.status == 200 and r.json["ok"] is True


# ───────────── P1: Channels, switches, retry, targets ─────────────


def test_channel_add_switch_remove_and_activity(make_cfg, start_web):
    cfg = make_cfg(ia='[youtube]\nenabled = true\nclient_id = "cid"\nclient_secret = "cs"\n[web]\ncontrol = true')
    cfg.channels_file.write_text("# my channels\n")
    srv, c = start_web(cfg)
    assert c.login(twrec.web_control.read_web_token(cfg)).status == 200

    # Add two channels with youtube off
    r = c.request("POST", "/api/channels/add", {
        "channels": ["https://www.twitch.tv/Alpha", "beta", "not a valid url!"],
        "off": ["youtube"],
    })
    assert r.status == 200 and r.json["ok"]
    assert r.json["added"] == ["alpha", "beta"]
    assert r.json["invalid"] == ["not a valid url!"]
    assert "twitch:alpha no-youtube\ntwitch:beta no-youtube\n" in cfg.channels_file.read_text()

    # Toggle switches independently
    r2 = c.request("POST", "/api/channels/switch", {"channel": "alpha", "switch": "youtube", "on": True})
    assert r2.status == 200 and r2.json["uploads_to"] == ["IA", "YouTube"]
    r3 = c.request("POST", "/api/channels/switch", {"channel": "alpha", "switch": "ia", "on": False})
    assert r3.status == 200 and r3.json["uploads_to"] == ["YouTube"]

    # State reflects changes immediately and never leaks secrets
    st = c.request("GET", "/api/state").json
    assert [ch["login"] for ch in st["channels"]] == ["alpha", "beta"]
    assert st["channels"][0]["switches"] == {"upload": True, "ia": False, "youtube": True}
    assert st["config_switches"] == {"upload": True, "ia": True, "youtube": True}
    raw_state = json.dumps(st)
    assert "cs" not in raw_state  # client_secret never exposed

    # Remove channel
    r4 = c.request("POST", "/api/channels/remove", {"channel": "beta"})
    assert r4.status == 200 and r4.json["ok"]
    assert cfg.channels() == ["alpha"]
    assert c.request("POST", "/api/channels/remove", {"channel": "beta"}).status == 404

    # Activity log captured every change
    acts = c.request("GET", "/api/activity").json["actions"]
    assert len(acts) == 4
    assert acts[0]["action"] == "Remove channel: beta"
    assert acts[1]["action"] == "alpha: IA off"


def test_retry_single_and_all_failed(make_cfg, make_job, start_web, clock):
    cfg = make_cfg("[web]\ncontrol = true")
    cfg.channels_file.write_text("foo\n")
    p1 = make_job(cfg, name="f1", status="ready", identifier="item1",
                  targets={"ia": {"status": "failed", "attempts": 2, "next_try": clock.now + 3600, "error": "503"}})
    p2 = make_job(cfg, name="f2", status="ready", identifier="item2",
                  targets={"ia": {"status": "failed", "attempts": 1, "next_try": clock.now + 1800, "error": "500"}})
    p_att = make_job(cfg, name="f3", status="attention", identifier="item3", error="remux failed")

    srv, c = start_web(cfg)
    assert c.login(twrec.web_control.read_web_token(cfg)).status == 200

    # Single retry
    r = c.request("POST", "/api/files/retry", {"login": "foo", "file": "f1.ts"})
    assert r.status == 200 and r.json["retried"] == 1
    assert load(p1)["targets"]["ia"]["next_try"] == 0
    assert load(p2)["targets"]["ia"]["next_try"] == clock.now + 1800

    # Attention file is refused
    assert c.request("POST", "/api/files/retry", {"login": "foo", "file": "f3.ts"}).status == 409

    # Retry all failed
    r_all = c.request("POST", "/api/files/retry", {"all_failed": True})
    assert r_all.status == 200 and r_all.json["retried"] == 2
    assert load(p2)["targets"]["ia"]["next_try"] == 0
    assert load(p_att)["status"] == "attention"


# ───────────── P2: Delete, Resolve, YouTube OAuth ─────────────


def test_delete_files_safety_and_verify_cleanup(make_cfg, make_job, start_web):
    cfg = make_cfg("[web]\ncontrol = true")
    cfg.channels_file.write_text("foo\n")
    p_job = make_job(cfg, name="unup", status="ready", identifier="i1")
    uploaded_file = cfg.output_dir / "foo" / "done.mp4"
    uploaded_file.write_bytes(MEDIA)
    twrec.jobs._verify_queue(cfg, lambda q: q.__setitem__(str(uploaded_file), {
        "md5": "0" * 32, "job_path": str(cfg.output_dir / "foo" / "done.job.json"),
        "job": {"login": "foo", "date": "2026-01-02", "identifier": "i2"},
        "targets": {"ia": {"identifier": "i2", "file": "done.mp4", "uploaded": 1, "verified": True}},
    }))
    secret_outside = cfg.base / "config.toml"

    srv, c = start_web(cfg)
    assert c.login(twrec.web_control.read_web_token(cfg)).status == 200

    # Rejects path traversal
    assert c.request("POST", "/api/files/delete", {
        "files": [{"login": "foo", "file": "../../config.toml"}],
        "confirm_unuploaded": True,
    }).status == 400
    assert secret_outside.exists()

    # Refuses unuploaded file without confirm_unuploaded
    r_no = c.request("POST", "/api/files/delete", {
        "files": [{"login": "foo", "file": "unup.ts"}],
        "confirm_unuploaded": False,
    })
    assert r_no.status == 400 and r_no.json["unuploaded"] == ["unup.ts"]
    assert (cfg.output_dir / "foo" / "unup.ts").exists()

    # Uploaded file deletes without confirm_unuploaded and cleans verify.json
    r_up = c.request("POST", "/api/files/delete", {
        "files": [{"login": "foo", "file": "done.mp4"}],
        "confirm_unuploaded": False,
    })
    assert r_up.status == 200 and r_up.json["deleted"] == ["done.mp4"]
    assert not uploaded_file.exists()
    assert twrec.jobs._verify_queue(cfg) == {}

    # Busy (locked) file is skipped cleanly
    lock = twrec.util.try_lock(twrec.jobs.lock_path(p_job))
    try:
        r_busy = c.request("POST", "/api/files/delete", {
            "files": [{"login": "foo", "file": "unup.ts"}],
            "confirm_unuploaded": True,
        })
        assert r_busy.status == 409 and len(r_busy.json["skipped"]) == 1
        assert (cfg.output_dir / "foo" / "unup.ts").exists()
    finally:
        twrec.util.unlock(lock)

    # Once unlocked, unuploaded deletes with confirm_unuploaded=True
    r_ok = c.request("POST", "/api/files/delete", {
        "files": [{"login": "foo", "file": "unup.ts"}],
        "confirm_unuploaded": True,
    })
    assert r_ok.status == 200 and r_ok.json["deleted"] == ["unup.ts"]
    assert not (cfg.output_dir / "foo" / "unup.ts").exists() and not p_job.exists()


def test_resolve_upload_ts_use_mp4_and_background_retry(make_cfg, make_job, start_web, monkeypatch):
    cfg = make_cfg("remux_mp4 = true\n[web]\ncontrol = true")
    cfg.channels_file.write_text("foo\n")
    p_ts = make_job(cfg, name="att1", status="attention", identifier="item1", error="bad audio")
    p_use = make_job(cfg, name="att2", status="attention", identifier="item2", error="bad audio")
    p_retry = make_job(cfg, name="att3", status="attention", identifier="item3", error="missing ffmpeg")
    # Put a local-only mp4 in foo/ and another tracked recording mp4
    good_mp4 = cfg.output_dir / "foo" / "att2.fixed.mp4"
    good_mp4.write_bytes(MEDIA)
    other_job = make_job(cfg, name="other", status="ready", identifier="item_other")
    other_mp4 = cfg.output_dir / "foo" / "other.mp4"
    other_mp4.write_bytes(MEDIA)
    twrec.util.write_json(other_job, {**load(other_job), "file": "other.mp4"})

    monkeypatch.setattr(twrec.jobs, "check_replacement", lambda p: None)

    done_ev = threading.Event()

    def fake_remux(src, lock=None):
        tmp = twrec.jobs.remux_tmp(src)
        tmp.write_bytes(src.read_bytes())
        return tmp

    monkeypatch.setattr(twrec.jobs, "remux", fake_remux)

    srv, c = start_web(cfg)
    assert c.login(twrec.web_control.read_web_token(cfg)).status == 200

    # 1. upload_ts
    r1 = c.request("POST", "/api/files/resolve", {"login": "foo", "file": "att1.ts", "how": "upload_ts"})
    assert r1.status == 200 and r1.json["ok"]
    assert load(p_ts)["status"] == "ready" and load(p_ts)["upload_ts"] is True

    # 2. use rejects paths and rejects another job's mp4
    assert c.request("POST", "/api/files/resolve", {
        "login": "foo", "file": "att2.ts", "how": "use", "mp4": "../foo/att2.fixed.mp4",
    }).status == 400
    assert c.request("POST", "/api/files/resolve", {
        "login": "foo", "file": "att2.ts", "how": "use", "mp4": "other.mp4",
    }).status == 400
    r2 = c.request("POST", "/api/files/resolve", {
        "login": "foo", "file": "att2.ts", "how": "use", "mp4": "att2.fixed.mp4",
    })
    assert r2.status == 200 and r2.json["ok"]
    assert load(p_use)["status"] == "ready" and load(p_use)["file"] == "att2.mp4"
    assert (cfg.output_dir / "foo" / "att2.ts").exists()  # original .ts kept

    # 3. retry runs in background and logs result in Activity
    orig_log = srv.web_control.log_action

    def spy_log(ip, action, ok, result):
        orig_log(ip, action, ok, result)
        if "remux again" in action:
            done_ev.set()

    srv.web_control.log_action = spy_log
    r3 = c.request("POST", "/api/files/resolve", {"login": "foo", "file": "att3.ts", "how": "retry"})
    assert r3.status == 200 and r3.json["background"] is True
    assert done_ev.wait(timeout=5)
    assert load(p_retry)["status"] == "ready" and load(p_retry)["file"] == "att3.mp4"
    acts = c.request("GET", "/api/activity").json["actions"]
    assert any("remux again" in a["action"] and a["ok"] for a in acts)


def _fake_yt_oauth(monkeypatch):
    def post(url, data=None, timeout=None):
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"access_token": "at", "refresh_token": "rt_web", "expires_in": 3600,
                          "scope": " ".join(twrec.youtube.SCOPES)},
        )

    def get(url, **kw):
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"items": [{"id": "UC99", "snippet": {"title": "Web VODs"}}]},
        )

    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests, "get", get)


def test_youtube_oauth_loopback_and_paste_finish(make_cfg, start_web, monkeypatch):
    twrec.youtube._tokens.clear()
    _fake_yt_oauth(monkeypatch)
    cfg = make_cfg(ia='[youtube]\nenabled = true\nclient_id = "cid"\nclient_secret = "cs"\n[web]\ncontrol = true')
    srv, c = start_web(cfg)
    assert c.login(twrec.web_control.read_web_token(cfg)).status == 200

    # Flow 1: same-machine loopback auto-completion
    r = c.request("POST", "/api/auth/youtube/start", {})
    assert r.status == 200 and r.json["ok"]
    fid = r.json["flow_id"]
    q = {k: v[0] for k, v in parse_qs(urlparse(r.json["auth_url"]).query).items()}
    urllib.request.urlopen(f"{q['redirect_uri']}/?code=abc1&state={q['state']}", timeout=5).read()

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        st = c.request("GET", f"/api/auth/youtube/status?flow_id={fid}").json
        if st["status"] != "waiting":
            break
        time.sleep(0.05)
    assert st["status"] == "done" and st["channel_title"] == "Web VODs"
    assert cfg.yt_token_file.stat().st_mode & 0o777 == 0o600

    # Token metadata is visible in upload_targets without exposing refresh_token
    snap = c.request("GET", "/api/state").json
    yt_card = next(t for t in snap["upload_targets"] if t["target"] == "youtube")
    assert yt_card["token"]["channel_title"] == "Web VODs"
    assert "rt_web" not in json.dumps(snap)

    # Flow 2: remote browser paste-back
    r2 = c.request("POST", "/api/auth/youtube/start", {})
    fid2 = r2.json["flow_id"]
    q2 = {k: v[0] for k, v in parse_qs(urlparse(r2.json["auth_url"]).query).items()}
    # Wrong state is rejected
    bad = c.request("POST", "/api/auth/youtube/finish", {
        "flow_id": fid2, "url": f"{q2['redirect_uri']}/?code=abc2&state=wrong",
    })
    assert bad.status == 400 and not bad.json["ok"]

    # Restart and paste valid URL
    r3 = c.request("POST", "/api/auth/youtube/start", {})
    fid3 = r3.json["flow_id"]
    q3 = {k: v[0] for k, v in parse_qs(urlparse(r3.json["auth_url"]).query).items()}
    fin = c.request("POST", "/api/auth/youtube/finish", {
        "flow_id": fid3, "url": f"{q3['redirect_uri']}/?code=abc3&state={q3['state']}",
    })
    assert fin.status == 200 and fin.json["ok"] and fin.json["channel_title"] == "Web VODs"


def test_cli_control_flag_requires_web(make_cfg):
    cfg = make_cfg()
    with pytest.raises(SystemExit, match="--control requires --web"):
        twrec.cli.cmd_run(SimpleNamespace(config=str(cfg.path), control=True, web=None,
                                          no_upload=False, no_ia=False, no_youtube=False))


def test_control_flag_overrides_config_and_web_token_cmd(make_cfg, start_web, capsys):
    cfg = make_cfg()  # [web] control defaults to false
    srv, c = start_web(cfg, control=True)
    assert c.request("GET", "/api/session").json["control"] is True
    capsys.readouterr()
    twrec.cli.cmd_web_token(SimpleNamespace(config=str(cfg.path), rotate=False))
    tok = capsys.readouterr().out.strip()
    assert c.login(tok).status == 200


def test_resolve_retry_failure_and_yt_cancel(make_cfg, make_job, start_web, monkeypatch):
    cfg = make_cfg(
        top="remux_mp4 = true",
        ia='[youtube]\nenabled = true\nclient_id = "cid"\nclient_secret = "cs"\n[web]\ncontrol = true',
    )
    cfg.channels_file.write_text("foo\n")
    p = make_job(cfg, name="bad", status="attention", identifier="item1", error="earlier error")
    monkeypatch.setattr(twrec.jobs, "remux", lambda src, lock=None: (_ for _ in ()).throw(ValueError("still broken")))

    srv, c = start_web(cfg)
    assert c.login(twrec.web_control.read_web_token(cfg)).status == 200

    done_ev = threading.Event()
    orig_log = srv.web_control.log_action

    def spy_log(ip, action, ok, result):
        orig_log(ip, action, ok, result)
        if "remux again" in action:
            done_ev.set()

    srv.web_control.log_action = spy_log
    r = c.request("POST", "/api/files/resolve", {"login": "foo", "file": "bad.ts", "how": "retry"})
    assert r.status == 200 and r.json["background"] is True
    assert done_ev.wait(timeout=5)
    assert load(p)["status"] == "attention"
    acts = c.request("GET", "/api/activity").json["actions"]
    assert any("remux again" in a["action"] and not a["ok"] and "still broken" in a["result"] for a in acts)

    # YouTube cancel
    r_st = c.request("POST", "/api/auth/youtube/start", {})
    fid = r_st.json["flow_id"]
    assert c.request("POST", "/api/auth/youtube/cancel", {"flow_id": fid}).status == 200
    assert c.request("GET", f"/api/auth/youtube/status?flow_id={fid}").json["status"] == "none"
