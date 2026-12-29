"""FastAPI web app: login, user watches, Southwest session upload, admin panel."""
import datetime as dt
import functools
import hashlib
import hmac
import json
import mimetypes
import os
import re
import signal
import sys
import threading
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote_plus, urlsplit

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import airports, applog, buildinfo, db, envfile, envspec, password_reset, seats, swa, trends
from . import worker as worker_mod
from .config import settings
from .mailer import fmt_dur
from .security import (decrypt_json, encrypt_json, hash_password, new_token, recovery_codes, recovery_hash,
                       temp_password, token_hash, totp_match, totp_secret, verify_password)
from .worker import worker as default_worker

HERE = Path(__file__).parent
mimetypes.add_type("text/javascript", ".mjs")  # module scripts must be served as JavaScript
COOKIE = "swa_session"
MFA_COOKIE = "swa_2step"   # between the password and the two-step code: 5 minutes
templates = Jinja2Templates(directory=str(HERE / "templates"))
templates.env.filters["dur"] = lambda m: fmt_dur(int(m or 0))
templates.env.filters["money"] = lambda v: "—" if v is None else f"${v:,.0f}"
templates.env.filters["pts"] = lambda v: "—" if v is None else f"{int(v):,}"
templates.env.filters["airport_names"] = lambda v: airports.describe(swa.airports(v))
def _stops_label(f):
    try:
        via = f["via"]
    except (KeyError, IndexError):
        via = ""
    return swa.stops_label(f["stops"], via or "")


templates.env.globals["stops_label"] = _stops_label


@functools.lru_cache(maxsize=None)
def _asset(name):
    """/static/<name>?v=<content hash>: a new app.css or app.js is fetched after an upgrade
    instead of the browser reusing its cached copy with new pages."""
    try:
        v = hashlib.sha256((HERE / "static" / name).read_bytes()).hexdigest()[:10]
    except OSError:
        v = "0"
    return f"/static/{name}?v={v}"


templates.env.globals["asset"] = _asset
# The release build generates the changelog; without it (dev/tests) skip the What's-new script.
templates.env.globals["whats_new"] = lambda: (HERE / "static" / "changelog.json").is_file()
templates.env.globals["booked_of"] = lambda w: {b["leg"]: b for b in swa.booked(w)}
templates.env.globals["seats"] = seats
templates.env.globals["seat_prefs"] = seats.prefs_of


def _seat_presets(user_id):
    """Built-in and the user's saved Seat Selection Priorities, for the seat watch form."""
    out = [{"id": None, "name": n, "prefs": seats.normalize(p)} for n, p in seats.BUILTIN_PRESETS.items()]
    for r in db.query("SELECT id, name, prefs FROM seat_presets WHERE user_id=? ORDER BY name COLLATE NOCASE",
                      (user_id,)):
        out.append({"id": r["id"], "name": r["name"], "prefs": seats.normalize(json.loads(r["prefs"]))})
    return [{**p, "prefs": {k: v for k, v in p["prefs"].items() if k != "migrated"}} for p in out]


templates.env.globals["seat_presets"] = _seat_presets


def _travelers(user_id):
    """The user's saved travelers, for the seat watch form."""
    return [{"id": r["id"], "name": r["name"], "first": r["first"], "last": r["last"], "email": r["email"] or "",
             "status": r["status"] or "none",
             "prefs": {k: v for k, v in seats.normalize(json.loads(r["prefs"])).items() if k != "migrated"}}
            for r in db.query("SELECT * FROM travelers WHERE user_id=? ORDER BY name COLLATE NOCASE", (user_id,))]


templates.env.globals["travelers"] = _travelers
def _my_seats(w):
    """The seats this watch's passengers have now, from its seat checks: [{"seat", "flight"}]."""
    wid = (w.get("id") if isinstance(w, dict) else w["id"]) if w else None
    if not wid:
        return []
    out = []
    for j in db.query("SELECT leg, seats_now FROM seat_jobs WHERE watch_id=? ORDER BY leg DESC", (wid,)):
        try:
            for p in json.loads(j["seats_now"] or "[]"):
                if p.get("seat"):
                    out.append({"seat": p["seat"]["seat"], "flight": "return" if j["leg"] == "ret" else "outbound"})
        except (ValueError, TypeError, KeyError):
            pass
    return out


templates.env.globals["my_seats"] = _my_seats
templates.env.globals["prio_rows"] = lambda p: sorted(
    p["priorities"].items(), key=lambda kv: (kv[1] is None, kv[1] or 0, list(seats.CATEGORIES).index(kv[0])))
templates.env.globals["max_dates"] = settings.max_dates_per_watch
templates.env.filters["days_ahead"] = lambda n: (dt.date.today() + dt.timedelta(days=int(n))).isoformat()
templates.env.filters["airports"] = lambda v: "/".join(swa.airports(v))
templates.env.filters["when"] = lambda s: (s or "")[:16].replace("T", " ") or "—"
# Version label / About dialog: build info embedded in every page; "<" escaped so it can't close the tag
templates.env.globals["build_info_json"] = json.dumps(buildinfo.load()).replace("<", "\\u003c")
STARTED_AT = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
WEEKDAY_LABELS = list(zip(swa.WEEKDAYS, ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]))
IATA = re.compile(r"^[A-Z]{3}$")
TIME = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class Redirect(Exception):
    def __init__(self, url):
        self.url = url


def bootstrap_admin():
    if db.one("SELECT 1 FROM users WHERE is_admin=1"):
        return
    pw = settings.admin_password or temp_password()
    with db.tx() as con:
        con.execute(
            "INSERT INTO users(username, email, pw_hash, is_admin, must_change_pw, created_at)"
            " VALUES (?,?,?,1,?,?)",
            (settings.admin_username, settings.gmail_user or "", hash_password(pw),
             0 if settings.admin_password else 1, db.now()))
    if not settings.admin_password:
        # printed to the container log only, never stored in the Log tab
        print(f"[setup] Created admin user '{settings.admin_username}' with temporary password: {pw}",
              file=sys.stderr, flush=True)
    applog.info(f"Created admin user '{settings.admin_username}'", source="setup")


def create_app(worker=None, start_worker=True):
    worker = worker or default_worker

    @asynccontextmanager
    async def lifespan(app):
        db.init()
        applog.install_python_logging()
        bootstrap_admin()
        if start_worker:
            import threading

            from . import startup
            threading.Thread(target=startup.run, name="swa-startup-check", daemon=True).start()
            worker.start(scheduler=settings.scheduler)
        yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.worker = worker
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")
    login_failures = defaultdict(list)     # per address and per "user:<name>", failure times
    dummy_hash = hash_password(new_token())  # unknown usernames cost the same time as wrong passwords
    proxy_warned = []
    mfa_pending = {}   # token hash -> (user id, expires, wrong codes, password hash)
    reset_requests = []  # bounded (address, timestamp) list for email request throttling
    mfa_enroll = {}    # session token hash -> secret being set up

    @app.exception_handler(Redirect)
    async def _redirect(request, exc):
        return RedirectResponse(exc.url, status_code=303)

    @app.middleware("http")
    async def security_headers(request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Content-Security-Policy",
                                "default-src 'self'; style-src 'self'; script-src 'self'; "
                                "img-src 'self' data:; form-action 'self'; frame-ancestors 'none'")
        if settings.cookie_secure:  # served over HTTPS: browsers refuse plain HTTP for a year
            resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        return resp

    # ---------- auth helpers ----------
    def session(request):
        tok = request.cookies.get(COOKIE)
        if not tok:
            return None, None
        s = db.one("SELECT * FROM sessions WHERE token_hash=?", (token_hash(tok),))
        if not s or s["expires_at"] < db.now():
            return None, None
        u = db.one("SELECT * FROM users WHERE id=?", (s["user_id"],))
        if not u or not db.user_can_run(u):
            return None, None
        return u, s

    def require(request, admin=False, allow_pw_change=False):
        u, s = session(request)
        if not u:
            raise Redirect("/login")
        if u["must_change_pw"] and not allow_pw_change:
            raise Redirect("/password")
        if admin and not u["is_admin"]:
            raise Redirect("/?err=Admins+only")
        return u, s

    async def form(request, s):
        f = await request.form()
        if not hmac.compare_digest(str(f.get("csrf", "")), s["csrf"]):
            raise Redirect("/?err=Form+expired.+Try+again.")
        return f

    def pending_code(u):
        if not u:
            return None
        return db.one("SELECT * FROM code_requests WHERE user_id=? AND status='waiting' AND expires_at > ?"
                      " ORDER BY id DESC LIMIT 1", (u["id"], db.now()))

    def render(request, name, user=None, sess=None, status=200, **ctx):
        ctx.setdefault("code_request", pending_code(user))
        ctx.update(user=user, csrf=sess["csrf"] if sess else "", today_str=db.today(), now_str=db.now(),
                   msg=request.query_params.get("ok"), err=ctx.get("err") or request.query_params.get("err"))
        return templates.TemplateResponse(request, name, ctx, status_code=status)

    def start_session(user_id):
        tok = new_token()
        exp = (dt.datetime.now() + dt.timedelta(days=settings.session_days)).isoformat(timespec="seconds")
        with db.tx() as con:
            con.execute("DELETE FROM sessions WHERE expires_at < ?", (db.now(),))
            con.execute("INSERT INTO sessions VALUES (?,?,?,?)", (token_hash(tok), user_id, new_token(), exp))
            con.execute("UPDATE users SET last_login=? WHERE id=?", (db.now(), user_id))
        resp = RedirectResponse("/", status_code=303)
        resp.set_cookie(COOKIE, tok, max_age=settings.session_days * 86400, httponly=True,
                        samesite="lax", secure=settings.cookie_secure)
        return resp

    @app.post("/resume")
    async def resume(request: Request):
        """Lift the pause put on scheduled runs after Southwest blocked a request."""
        user, sess = require(request)
        await form(request, sess)
        with db.tx() as con:
            con.execute("UPDATE users SET blocked_until=NULL WHERE id=?", (user["id"],))
        applog.info("Scheduled runs resumed by the user after a block pause", user_id=user["id"], source="run")
        raise Redirect("/?ok=Scheduled+runs+resumed")

    # ---------- public ----------
    @app.get("/health")
    @app.get("/healthz")
    def health():
        """Container health: the database answers and the worker threads are alive (503 if not)."""
        try:
            last = db.one("SELECT MAX(finished) f FROM runs")["f"]
        except Exception as e:
            return JSONResponse({"status": f"database error: {e.__class__.__name__}"}, status_code=503)
        worker = getattr(app.state, "worker", None)
        ok = worker is None or worker.alive()
        stuck = worker.stuck() if worker is not None else {}
        status = "ok" if ok else f"worker loop hung: {stuck}" if stuck else "worker stopped"
        return JSONResponse({"status": status, "last_run_finished": last}, status_code=200 if ok else 503)

    @app.get("/api/status")
    def api_status(request: Request):
        u, _ = session(request)
        if not u:
            return JSONResponse({"error": "signed out"}, status_code=401)
        return JSONResponse(app.state.worker.snapshot(u["id"]), headers={"Cache-Control": "no-store"})

    # ---------- log ----------
    def log_query(u, params, after=0, limit=300):
        where, args = ["l.id > ?"], [after]
        if not u["is_admin"]:
            where.append("l.user_id = ?")
            args.append(u["id"])
        else:
            who = params.get("user", "")
            if who == "system":
                where.append("l.user_id IS NULL")
            elif who.isdigit():
                where.append("l.user_id = ?")
                args.append(int(who))
        level = params.get("level", "")
        if level in ("warn", "error"):
            where.append("l.level IN ('warn','error')" if level == "warn" else "l.level = 'error'")
        q = params.get("q", "").strip()
        if q:
            where.append("l.message LIKE ? ESCAPE '\\'")
            args.append("%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        wid = params.get("watch", "")
        if wid.isdigit():
            where.append("l.watch_id = ?")
            args.append(int(wid))
        rows = db.query(f"SELECT l.*, u.username FROM logs l LEFT JOIN users u ON u.id = l.user_id "
                        f"WHERE {' AND '.join(where)} ORDER BY l.id DESC LIMIT ?", (*args, limit))
        out = []
        for r in rows:
            d = dict(r)
            att = d.pop("attachment", None)
            d["shot_url"] = f"/log/shot/{d['id']}" if att else None
            d["shot_kind"] = "zip" if att and att.endswith(".zip") else "image" if att else None
            out.append(d)
        return out

    @app.get("/log/shot/{log_id}")
    def log_shot(request: Request, log_id: int):
        u, _ = require(request)
        row = db.one("SELECT user_id, attachment FROM logs WHERE id=?", (log_id,))
        if not row or not (u["is_admin"] or row["user_id"] == u["id"]):
            return JSONResponse({"error": "not found"}, status_code=404)
        path = applog.attachment_path(row["attachment"])
        if not path:
            return JSONResponse({"error": "screenshot no longer available"}, status_code=404)
        if path.suffix == ".zip":
            return FileResponse(path, media_type="application/zip", filename=path.name,
                                headers={"Cache-Control": "private, no-store"})
        return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/log", response_class=HTMLResponse)
    def log_page(request: Request):
        u, s = require(request)
        params = dict(request.query_params)
        users = db.query("SELECT id, username FROM users ORDER BY username") if u["is_admin"] else []
        watches = db.query("SELECT id, name FROM watches WHERE user_id=? ORDER BY name", (u["id"],)) \
            if not u["is_admin"] else db.query("SELECT id, name FROM watches ORDER BY name")
        return render(request, "log.html", u, s, rows=log_query(u, params), params=params, users=users,
                      watches=watches)

    @app.get("/api/log")
    def api_log(request: Request):
        u, _ = session(request)
        if not u:
            return JSONResponse({"error": "signed out"}, status_code=401)
        params = dict(request.query_params)
        after = int(params.get("after", "0") or 0) if str(params.get("after", "0")).isdigit() else 0
        return JSONResponse({"rows": log_query(u, params, after=after, limit=200)},
                            headers={"Cache-Control": "no-store"})

    @app.get("/api/about")
    def about():
        # server start time for the About dialog (no dependency versions)
        return JSONResponse({"started_at": STARTED_AT}, headers={"Cache-Control": "no-store"})

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        if session(request)[0]:
            raise Redirect("/")
        return render(request, "login.html")

    IP_LIMIT, USER_LIMIT, WINDOW = 10, 5, 900

    def _recent(key):
        login_failures[key] = [t for t in login_failures[key] if t > time.time() - WINDOW]
        return login_failures[key]

    def _check_proxy(request, ip):
        fwd = request.headers.get("x-forwarded-for")
        if fwd and not proxy_warned and fwd.split(",")[-1].strip() != ip:
            proxy_warned.append(ip)
            applog.warn(f"Sign-ins come through a proxy at {ip} that the app doesn't trust, so sign-in limits "
                        f"treat everyone as one address: set FORWARDED_ALLOW_IPS={ip}", source="web")

    def reset_page(request, **ctx):
        response = render(request, "reset_password.html", **ctx)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/reset-password", response_class=HTMLResponse)
    def reset_password_page(request: Request):
        return reset_page(request)

    @app.post("/reset-password/request")
    async def request_password_reset(request: Request, background_tasks: BackgroundTasks):
        f = await request.form()
        name = str(f.get("username", "")).strip()
        ip = request.client.host if request.client else "?"
        _check_proxy(request, ip)
        now = time.monotonic()
        reset_requests[:] = [(address, ts) for address, ts in reset_requests if ts > now - WINDOW]
        # Always use the same response, even for unknown, disabled or throttled accounts.
        if len(reset_requests) < 30 and sum(address == ip for address, _ in reset_requests) < 5:
            reset_requests.append((ip, now))
            if 0 < len(name) <= 128:
                background_tasks.add_task(password_reset.request_reset, name)
        return reset_page(request, requested=True)

    @app.post("/reset-password/complete")
    async def complete_password_reset(request: Request):
        f = await request.form()
        code = str(f.get("code", "")).strip()
        new, confirm = (str(f.get(k, "")) for k in ("new", "confirm"))
        if not 10 <= len(new) <= 1024:
            return reset_page(request, requested=True, err="Use 10 to 1024 characters.", status=400)
        if new != confirm:
            return reset_page(request, requested=True, err="New passwords don't match.", status=400)
        if not password_reset.complete(code, new):
            return reset_page(request, requested=True, err="Invalid or expired reset code.", status=400)
        response = RedirectResponse("/login?ok=Password+reset.+Sign+in+with+your+new+password.", status_code=303)
        response.delete_cookie(COOKIE)
        response.delete_cookie(MFA_COOKIE, path="/login")
        return response

    @app.post("/login")
    async def login(request: Request):
        ip = request.client.host if request.client else "?"
        _check_proxy(request, ip)
        f = await request.form()
        name = str(f.get("username", "")).strip()
        ukey = "user:" + name.lower()
        if len(_recent(ip)) >= IP_LIMIT or len(_recent(ukey)) >= USER_LIMIT:
            return render(request, "login.html", err="Too many attempts. Try again in 15 minutes.", status=429)
        u = db.one("SELECT * FROM users WHERE username=?", (name,))
        pw = str(f.get("password", ""))
        ok = verify_password(pw, u["pw_hash"]) if u is not None else (verify_password(pw, dummy_hash) and False)
        if not ok:
            now = time.time()
            login_failures[ip].append(now)
            login_failures[ukey].append(now)
            if u is not None and len(login_failures[ukey]) == USER_LIMIT:
                applog.warn(f"Sign-in for {name[:40]!r} paused for 15 minutes after {USER_LIMIT} wrong passwords "
                            f"(last from {ip})", source="web")
            return render(request, "login.html", err="Wrong username or password.", status=401)
        if not u["active"]:
            return render(request, "login.html", err="This account has been revoked.", status=403)
        if db.user_expired(u):
            return render(request, "login.html", err="This account has expired.", status=403)
        if u["totp_secret"]:
            tok = new_token()
            now = time.time()
            for k in [k for k, v in mfa_pending.items() if v[1] < now]:
                mfa_pending.pop(k)
            mfa_pending[token_hash(tok)] = (u["id"], now + 300, 0, u["pw_hash"])
            resp = render(request, "login_code.html")
            resp.set_cookie(MFA_COOKIE, tok, max_age=300, httponly=True, samesite="strict", path="/login",
                            secure=settings.cookie_secure)
            return resp
        login_failures.pop(ip, None)
        login_failures.pop(ukey, None)
        return start_session(u["id"])

    def use_second_step(u, code):
        """A TOTP code or an unused recovery code for u; True (and used up) if it fits."""
        secret = decrypt_json(u["totp_secret"])
        step = totp_match(secret, code, after=u["totp_step"]) if secret else None
        if step is not None:
            with db.tx() as con:
                con.execute("UPDATE users SET totp_step=? WHERE id=? AND totp_step<?", (step, u["id"], step))
            return True
        left = json.loads(u["totp_recovery"] or "[]")
        h = recovery_hash(code)
        if len(re.sub(r"[^0-9a-f]", "", (code or "").lower())) == 12 and h in left:
            left.remove(h)
            with db.tx() as con:
                con.execute("UPDATE users SET totp_recovery=? WHERE id=?", (json.dumps(left), u["id"]))
            applog.warn(f"{u['username']} signed in with a recovery code ({len(left)} left)", source="web")
            return True
        return False

    @app.post("/login/code")
    async def login_code(request: Request):
        ip = request.client.host if request.client else "?"
        tok = request.cookies.get(MFA_COOKIE, "")
        p = mfa_pending.get(token_hash(tok)) if tok else None
        if not p or p[1] < time.time():
            raise Redirect("/login?err=" + quote_plus("That took too long. Sign in again."))
        u = db.one("SELECT * FROM users WHERE id=?", (p[0],))
        if not u or not db.user_can_run(u) or u["pw_hash"] != p[3] or not u["totp_secret"]:
            mfa_pending.pop(token_hash(tok), None)
            raise Redirect("/login?err=Sign+in+again")
        ukey = "user:" + u["username"].lower()
        if len(_recent(ip)) >= IP_LIMIT or len(_recent(ukey)) >= USER_LIMIT:
            mfa_pending.pop(token_hash(tok), None)
            return render(request, "login.html", err="Too many attempts. Try again in 15 minutes.", status=429)
        f = await request.form()
        if not use_second_step(u, str(f.get("code", ""))):
            now = time.time()
            login_failures[ip].append(now)
            login_failures[ukey].append(now)
            if p[2] + 1 >= 3:   # three wrong codes: start again from the password
                mfa_pending.pop(token_hash(tok), None)
                raise Redirect("/login?err=" + quote_plus("Wrong code. Sign in again."))
            mfa_pending[token_hash(tok)] = (p[0], p[1], p[2] + 1, p[3])
            return render(request, "login_code.html", err="That code didn't work. Try the newest one.", status=401)
        mfa_pending.pop(token_hash(tok), None)
        login_failures.pop(ip, None)
        login_failures.pop(ukey, None)
        resp = start_session(u["id"])
        resp.delete_cookie(MFA_COOKIE, path="/login")
        return resp

    @app.post("/logout")
    async def logout(request: Request):
        u, s = session(request)
        if s:
            await form(request, s)
            with db.tx() as con:
                con.execute("DELETE FROM sessions WHERE token_hash=?", (s["token_hash"],))
        resp = RedirectResponse("/login", status_code=303)
        resp.delete_cookie(COOKIE)
        return resp

    @app.get("/password", response_class=HTMLResponse)
    def password_page(request: Request):
        u, s = require(request, allow_pw_change=True)
        return render(request, "password.html", u, s)

    @app.post("/password")
    async def change_password(request: Request):
        u, s = require(request, allow_pw_change=True)
        f = await form(request, s)
        cur, new, confirm = (str(f.get(k, "")) for k in ("current", "new", "confirm"))
        err = None
        if not verify_password(cur, u["pw_hash"]):
            err = "Current password is wrong."
        elif len(new) < 10:
            err = "New password must be at least 10 characters."
        elif new != confirm:
            err = "New passwords don't match."
        elif new == cur:
            err = "Choose a different password."
        if err:
            return render(request, "password.html", u, s, err=err, status=400)
        with db.tx() as con:
            con.execute("UPDATE users SET pw_hash=?, must_change_pw=0 WHERE id=?", (hash_password(new), u["id"]))
            con.execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (u["id"], s["token_hash"]))
        raise Redirect("/?ok=Password+changed")

    # ---------- watches ----------
    def watch_or_404(u, wid):
        w = db.one("SELECT * FROM watches WHERE id=? AND user_id=?", (wid, u["id"]))
        if not w:
            raise Redirect("/?err=Watch+not+found")
        return w

    def limits_for(u):
        active = db.query("SELECT * FROM watches WHERE user_id=? AND active=1", (u["id"],))
        return {
            "watches": len(active), "max_watches": u["max_watches"],
            "per_day": sum(swa.searches_per_run(w) for w in active),
            "max_searches": u["max_searches_per_day"],
            "today": db.searches_today(u["id"]),
        }

    def check_limits(u, w, exclude_id=None):
        if not w["active"] or w.get("kind") == "seats":   # seat watches don't search
            return None
        others = [x for x in db.query("SELECT * FROM watches WHERE user_id=? AND active=1 AND kind<>'seats'",
                                      (u["id"],)) if x["id"] != exclude_id]
        if u["max_watches"] is not None and len(others) + 1 > u["max_watches"]:
            return f"You can have at most {u['max_watches']} active watch(es). Pause or delete one first."
        need = swa.searches_per_run(w)
        if need == 0:
            return "No upcoming dates match. Check the dates and weekdays."
        total = need + sum(swa.searches_per_run(x) for x in others)
        cap = u["max_searches_per_day"]
        if cap is not None and total > cap:
            return (f"This watch needs {need} searches per day (2 per date); with your other watches that's "
                    f"{total}, over your limit of {cap}. Narrow the dates or weekdays.")
        return None

    def parse_watch(f):
        errs = []

        def opt_int(k, lo=0, hi=10**7):
            v = str(f.get(k, "")).strip().replace(",", "")
            if not v:
                return None
            try:
                n = int(float(v))
            except ValueError:
                errs.append(f"{k.replace('_', ' ').capitalize()} must be a number.")
                return None
            if not lo <= n <= hi:
                errs.append(f"{k.replace('_', ' ').capitalize()} must be between {lo} and {hi}.")
            return n

        w = {
            "name": str(f.get("name", "")).strip()[:60],
            "origin": ",".join(swa.airports(str(f.get("origin", "")))),
            "destination": ",".join(swa.airports(str(f.get("destination", "")))),
            "dates": None, "days_from": None, "days_to": None, "date_from": None, "date_to": None,
            "weekdays": ",".join(d for d in swa.WEEKDAYS if f.get(f"wd_{d}")) or None,
            "adults": opt_int("adults", 1, 8) or 1,
            "max_stops": opt_int("max_stops", 0, 3),
            "max_duration_min": None,
            "depart_after": str(f.get("depart_after", "")).strip() or None,
            "depart_before": str(f.get("depart_before", "")).strip() or None,
            "max_price": opt_int("max_price", 1, 100000),
            "max_points": opt_int("max_points", 1, 10**7),
            "min_cpp": 1.3,
            "active": 1 if f.get("active", "1") == "1" else 0,
        }
        hours = str(f.get("max_duration_h", "")).strip()
        if hours:
            try:
                w["max_duration_min"] = int(round(float(hours) * 60))
            except ValueError:
                errs.append("Max duration must be a number of hours.")
        try:
            w["min_cpp"] = round(float(str(f.get("min_cpp", "1.3")).strip() or 1.3), 2)
        except ValueError:
            errs.append("Minimum ¢/point must be a number.")
        if not w["name"]:
            w["name"] = swa.route_label(w)
        for k, label in (("origin", "From"), ("destination", "To")):
            codes = swa.airports(w[k])
            if not codes or not all(IATA.match(c) for c in codes):
                errs.append(f"{label} must be 3-letter airport codes, separated by commas.")
            elif len(codes) > swa.MAX_AIRPORTS:
                errs.append(f"{label}: at most {swa.MAX_AIRPORTS} airports.")
        if not errs and not swa.routes(w):
            errs.append("Origin and destination must differ.")
        for k in ("depart_after", "depart_before"):
            if w[k] and not TIME.match(w[k]):
                errs.append("Departure times must be HH:MM.")
        if f.get("date_mode") == "between":
            try:
                a = dt.date.fromisoformat(str(f.get("between_start", "")))
                b = dt.date.fromisoformat(str(f.get("between_end", "")))
            except ValueError:
                errs.append("Between dates needs a first and last departure date.")
            else:
                if b < a:
                    errs.append("Between dates: the last date must be on or after the first.")
                elif b < dt.date.today():
                    errs.append("Between dates: the last date has already passed.")
                elif (b - a).days > 365:
                    errs.append("Between dates: at most a year apart.")
                w["date_from"], w["date_to"] = a.isoformat(), b.isoformat()
        elif f.get("date_mode") == "window":
            # picked as calendar dates, stored as days ahead so the window rolls forward daily
            for k, src in (("days_from", "window_start"), ("days_to", "window_end")):
                if f.get(src):
                    try:
                        days = (dt.date.fromisoformat(str(f[src])) - dt.date.today()).days
                    except ValueError:
                        days = None
                    w[k] = days if days is not None and 0 <= days <= 365 else None
                else:
                    w[k] = opt_int(k, 0, 365)
            if w["days_from"] is None or w["days_to"] is None or w["days_to"] < w["days_from"]:
                errs.append("Rolling window needs a start and end date between today and a year ahead, "
                            "with the end on or after the start.")
        else:
            raw = [d.strip() for d in re.split(r"[,\s]+", str(f.get("dates", ""))) if d.strip()]
            try:
                parsed = sorted({dt.date.fromisoformat(d) for d in raw})
            except ValueError:
                parsed = None
                errs.append("Dates must be YYYY-MM-DD, separated by commas.")
            if parsed is not None:
                if not parsed:
                    errs.append("Enter at least one travel date.")
                elif len(parsed) > settings.max_dates_per_watch:
                    errs.append(f"At most {settings.max_dates_per_watch} departure dates ({len(parsed)} picked).")
                w["dates"] = ",".join(d.isoformat() for d in parsed) or None
        # round trip: searched as two one-ways (Southwest prices each direction separately)
        w["trip_type"] = "roundtrip" if f.get("trip_type") == "roundtrip" else "oneway"
        w["ret_dates"] = w["nights_min"] = w["nights_max"] = None
        w["ret_depart_after"] = str(f.get("ret_depart_after", "")).strip() or None
        w["ret_depart_before"] = str(f.get("ret_depart_before", "")).strip() or None
        w["mix_payment"] = 1 if f.get("mix_payment") else 0
        w["same_airports"] = 1 if f.get("same_airports") else 0
        if w["trip_type"] == "roundtrip":
            for k in ("ret_depart_after", "ret_depart_before"):
                if w[k] and not TIME.match(w[k]):
                    errs.append("Return departure times must be HH:MM.")
            if f.get("return_mode") == "dates":
                raw = [d.strip() for d in re.split(r"[,\s]+", str(f.get("ret_dates", ""))) if d.strip()]
                try:
                    parsed = sorted({dt.date.fromisoformat(d) for d in raw})
                    if not parsed:
                        errs.append("Enter at least one return date.")
                    elif len(parsed) > settings.max_dates_per_watch:
                        errs.append(f"At most {settings.max_dates_per_watch} return dates ({len(parsed)} picked).")
                    w["ret_dates"] = ",".join(d.isoformat() for d in parsed) or None
                except ValueError:
                    errs.append("Return dates must be YYYY-MM-DD, separated by commas.")
            else:
                w["nights_min"] = opt_int("nights_min", 0, 60)
                w["nights_max"] = opt_int("nights_max", 0, 60)
                if w["nights_min"] is None or w["nights_max"] is None or w["nights_max"] < w["nights_min"]:
                    errs.append("Stay length needs a minimum and maximum number of nights, with max ≥ min.")
            if not errs and not swa.trip_pairs(w):
                errs.append("No return date falls on or after an outbound date. Check the return dates or stay length.")
        else:
            w["ret_depart_after"] = w["ret_depart_before"] = None
        w["kind"] = "fare"
        return w, errs

    def parse_booked(f, kind):
        """A rebook watch (fares paid on booked flights) or a seats watch (booking to pick seats
        on): one route, the booked flight(s), and kind-specific fields."""
        errs = []

        def num(k, lo, hi):
            v = str(f.get(k, "")).strip().replace(",", "")
            if not v:
                return None
            try:
                n = int(float(v))
            except ValueError:
                errs.append("Amounts must be numbers.")
                return None
            if not lo <= n <= hi:
                errs.append(f"Amounts must be between {lo:,} and {hi:,}.")
            return n

        rt = f.get("trip_type") == "roundtrip"
        w = {"kind": kind, "name": str(f.get("name", "")).strip()[:60],
             "origin": ",".join(swa.airports(str(f.get("origin", ""))))[:3],
             "destination": ",".join(swa.airports(str(f.get("destination", ""))))[:3],
             "trip_type": "roundtrip" if rt else "oneway",
             "adults": num("adults", 1, 8) or 1,
             "active": 1 if f.get("active", "1") == "1" else 0}
        # a seat watch with no flights entered: they're read from the booking after saving
        lookup = kind == "seats" and not (w["origin"] or w["destination"] or str(f.get("out_date", "")).strip())
        for k, label in (("origin", "From"), ("destination", "To")):
            if not lookup and not IATA.match(w[k] or ""):
                errs.append(f"{label} must be one 3-letter airport code.")
        if not errs and not lookup and w["origin"] == w["destination"]:
            errs.append("From and To must differ.")
        if not w["name"] and not errs and not lookup:
            w["name"] = f"{swa.route_label(w)} booked" if kind == "rebook" else f"{swa.route_label(w)} seats"
        booked = []
        for leg in () if lookup else ("out", "ret") if rt else ("out",):
            label = "return" if leg == "ret" else "outbound"
            d = str(f.get(f"{leg}_date", "")).strip()
            try:
                dt.date.fromisoformat(d)
            except ValueError:
                errs.append(f"Enter the {label} flight's date.")
                continue
            b = {"leg": leg, "date": d, "from": w["origin"] if leg == "out" else w["destination"],
                 "flights": re.sub(r"[^0-9/ ,]", "", str(f.get(f"{leg}_flights", "")))[:40].strip(),
                 "cash": None, "points": None, "time": None}
            if kind == "rebook":
                b["cash"], b["points"] = num(f"{leg}_cash", 1, 100_000), num(f"{leg}_points", 1, 10_000_000)
                if b["cash"] is None and b["points"] is None:
                    errs.append(f"Enter what you paid per person for the {label} flight (cash or points).")
                t = str(f.get(f"{leg}_time", "")).strip()
                b["time"] = t if re.fullmatch(r"\d{2}:\d{2}", t) else None
                if f.get("checkin_auto") and not b["time"]:
                    errs.append(f"Enter the {label} flight's departure time to check in automatically.")
            else:
                b["time"] = str(f.get(f"{leg}_time", "")).strip()
                if not re.fullmatch(r"\d{2}:\d{2}", b["time"]):
                    errs.append(f"Enter the {label} flight's departure time (local, HH:MM).")
                elif not seats.airport_tz(b["from"]):
                    errs.append(f"Unknown airport {b['from']}.")
            booked.append(b)
        w["booked"] = json.dumps(booked) if booked else None
        w["dates"] = ",".join(b["date"] for b in booked if b["leg"] == "out") or None
        w["ret_dates"] = ",".join(b["date"] for b in booked if b["leg"] == "ret") or None
        w["checkin_auto"] = 1 if f.get("checkin_auto") else 0
        if kind == "rebook":
            conf = re.sub(r"[^A-Za-z0-9]", "", str(f.get("booking_conf", ""))).upper()
            w.update(booking_conf=conf or None,
                     booking_first=str(f.get("booking_first", "")).strip()[:30] or None,
                     booking_last=str(f.get("booking_last", "")).strip()[:30] or None)
            if w["checkin_auto"] and not (len(conf) == 6 and w["booking_first"] and w["booking_last"]):
                errs.append("To check in automatically, enter the 6-character confirmation number and the first "
                            "and last name as booked.")
        if kind == "seats":
            conf = re.sub(r"[^A-Za-z0-9]", "", str(f.get("booking_conf", ""))).upper()
            w.update(seat_auto=1, booking_conf=conf or None,
                     booking_first=str(f.get("booking_first", "")).strip()[:30] or None,
                     booking_last=str(f.get("booking_last", "")).strip()[:30] or None)
            if not (len(conf) == 6 and w["booking_first"] and w["booking_last"]):
                errs.append("Enter the 6-character confirmation number and the first and last name as booked.")
            w["booking_email"] = str(f.get("booking_email", "")).strip()[:120] or None
            if not (w["booking_email"] and re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", w["booking_email"])):
                errs.append("Enter an email for Southwest's seat-change receipt.")
            if lookup and not w["name"]:
                w["name"] = f"Seats {conf}"
            status = str(f.get("seat_status", "none"))
            w["seat_status"] = seats.status_of(status)
            w["seat_prefs"] = seats.to_json(parse_seat_prefs(f))
        return w, errs

    def parse_seat_prefs(f):
        """Seat selection priorities from the form: prio_<category> = 1-8 or blank (Off), the
        tie-breakers in tiebreak_order with tb_<name> ticked, seat_position, fallback, explain."""
        if not any(f"prio_{k}" in f for k in seats.CATEGORIES):     # a form without the list: defaults
            return seats.normalize({"position": str(f.get("seat_position", "window"))})
        pri = {}
        for k in seats.CATEGORIES:
            v = str(f.get(f"prio_{k}", "")).strip()
            pri[k] = int(v) if v.isdigit() and 1 <= int(v) <= seats.MAX_PRIORITY else None
        order = [k for k in str(f.get("tiebreak_order", "")).split(",") if k in seats.TIEBREAKS] or seats.DEFAULT_TIEBREAK
        order += [k for k in seats.TIEBREAKS if k not in order]
        return seats.normalize({
            "position": str(f.get("seat_position", "window")), "priorities": pri,
            "tiebreak": [k for k in order if f.get(f"tb_{k}")],
            "tiebreak_v2": True, "tiebreak_v3": True,
            "fallback": bool(f.get("seat_fallback")), "explain": bool(f.get("seat_explain"))})

    def _maybe_lookup(wid, w):
        """A seat watch saved without its flights: read them from the booking in the background."""
        if w.get("kind") == "seats" and not w.get("booked") and w.get("active"):
            with db.tx() as con:
                con.execute("UPDATE watches SET last_status=? WHERE id=?",
                            ("Looking up the booking on southwest.com…", wid))
            threading.Thread(target=app.state.worker.lookup_booking, args=(wid,), name="swa-lookup",
                             daemon=True).start()

    @app.post("/watches/{wid}/seat-prefs")
    async def save_seat_prefs(request: Request, wid: int):
        """Auto-save from the seat watch form: just the seat selection priorities."""
        u, s = require(request)
        f = await request.form()
        if not hmac.compare_digest(str(f.get("csrf", "")), s["csrf"]):
            return JSONResponse({"ok": False, "error": "form expired"}, status_code=403)
        w = watch_or_404(u, wid)
        if w["kind"] != "seats":
            return JSONResponse({"ok": False, "error": "not a seat watch"}, status_code=400)
        p = parse_seat_prefs(f)
        with db.tx() as con:
            con.execute("UPDATE watches SET seat_prefs=? WHERE id=?", (seats.to_json(p), wid))
        return JSONResponse({"ok": True, "saved": db.now()})

    MAX_PRESETS = 20

    @app.post("/seat-presets")
    async def save_seat_preset(request: Request):
        """Save the priorities on the form as a named preset (same name: replaced)."""
        u, s = require(request)
        f = await request.form()
        if not hmac.compare_digest(str(f.get("csrf", "")), s["csrf"]):
            return JSONResponse({"ok": False, "error": "form expired"}, status_code=403)
        name = " ".join(str(f.get("preset_name", "")).split())[:40]
        if not name:
            return JSONResponse({"ok": False, "error": "Give the preset a name"}, status_code=400)
        if name.lower() in (n.lower() for n in seats.BUILTIN_PRESETS):
            return JSONResponse({"ok": False, "error": "That name is a built-in preset"}, status_code=400)
        have = db.query("SELECT name FROM seat_presets WHERE user_id=?", (u["id"],))
        if name not in {r["name"] for r in have} and len(have) >= MAX_PRESETS:
            return JSONResponse({"ok": False, "error": f"Up to {MAX_PRESETS} presets: delete one first"},
                                status_code=400)
        with db.tx() as con:
            con.execute("INSERT INTO seat_presets(user_id, name, prefs, created) VALUES (?,?,?,?) "
                        "ON CONFLICT(user_id, name) DO UPDATE SET prefs=excluded.prefs",
                        (u["id"], name, seats.to_json(parse_seat_prefs(f)), db.now()))
        return JSONResponse({"ok": True, "presets": _seat_presets(u["id"])})

    MAX_TRAVELERS = 30

    @app.post("/travelers")
    async def save_traveler(request: Request):
        """Save the form's passenger, receipt email, status and seat priorities as a named traveler."""
        u, s = require(request)
        f = await request.form()
        if not hmac.compare_digest(str(f.get("csrf", "")), s["csrf"]):
            return JSONResponse({"ok": False, "error": "form expired"}, status_code=403)
        first, last = (" ".join(str(f.get(k, "")).split())[:40] for k in ("booking_first", "booking_last"))
        if not (first and last):
            return JSONResponse({"ok": False, "error": "Fill in the first and last name first"}, status_code=400)
        name = " ".join(str(f.get("traveler_name", "")).split())[:40] or f"{first} {last[0]}."
        email = str(f.get("booking_email", "")).strip()[:120]
        if email and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
            return JSONResponse({"ok": False, "error": "The receipt email doesn't look right"}, status_code=400)
        status = str(f.get("seat_status", "none"))
        status = status if status in seats.STATUSES else "none"
        have = db.query("SELECT name FROM travelers WHERE user_id=?", (u["id"],))
        if name not in {r["name"] for r in have} and len(have) >= MAX_TRAVELERS:
            return JSONResponse({"ok": False, "error": f"Up to {MAX_TRAVELERS} travelers: delete one first"},
                                status_code=400)
        with db.tx() as con:
            con.execute("INSERT INTO travelers(user_id, name, first, last, email, status, prefs, created) "
                        "VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(user_id, name) DO UPDATE SET first=excluded.first, "
                        "last=excluded.last, email=excluded.email, status=excluded.status, prefs=excluded.prefs",
                        (u["id"], name, first, last, email or None, status, seats.to_json(parse_seat_prefs(f)),
                         db.now()))
        return JSONResponse({"ok": True, "name": name, "travelers": _travelers(u["id"])})

    @app.post("/travelers/{tid}/delete")
    async def delete_traveler(request: Request, tid: int):
        u, s = require(request)
        f = await request.form()
        if not hmac.compare_digest(str(f.get("csrf", "")), s["csrf"]):
            return JSONResponse({"ok": False, "error": "form expired"}, status_code=403)
        with db.tx() as con:
            con.execute("DELETE FROM travelers WHERE id=? AND user_id=?", (tid, u["id"]))
        return JSONResponse({"ok": True, "travelers": _travelers(u["id"])})

    @app.post("/seat-presets/{pid}/delete")
    async def delete_seat_preset(request: Request, pid: int):
        u, s = require(request)
        f = await request.form()
        if not hmac.compare_digest(str(f.get("csrf", "")), s["csrf"]):
            return JSONResponse({"ok": False, "error": "form expired"}, status_code=403)
        with db.tx() as con:
            con.execute("DELETE FROM seat_presets WHERE id=? AND user_id=?", (pid, u["id"]))
        return JSONResponse({"ok": True, "presets": _seat_presets(u["id"])})

    @app.post("/watches/{wid}/lookup")
    async def relookup(request: Request, wid: int):
        u, s = require(request)
        await form(request, s)
        w = dict(watch_or_404(u, wid))
        if w["kind"] != "seats":
            raise Redirect(f"/watches/{wid}")
        _maybe_lookup(wid, {**w, "booked": None})
        raise Redirect(f"/watches/{wid}?ok=Looking+up+the+booking:+refresh+in+a+minute")

    def parse_any(f, kind):
        return parse_booked(f, kind) if kind in ("rebook", "seats") else parse_watch(f)


    def latest_legs(wid, day=None):
        return db.latest_legs(wid, day)

    def fare_route(w, f):
        if f["origin"] and f["dest"]:
            return f["origin"], f["dest"]
        o, d = swa.airports(w["origin"])[0], swa.airports(w["destination"])[0]   # stored before multi-airport
        return (o, d) if f["leg"] == "out" else (d, o)

    def best_roundtrip(w):
        trips = swa.roundtrips(w, latest_legs(w["id"]))
        matched = [t for t in trips if t["matched"]]
        cash = min((t["cash"] for t in matched if t["cash"] is not None), default=None)
        points = min((t["points"] for t in matched if t["points"] is not None), default=None)
        return {"cash": cash, "points": points, "any_cash": min((t["cash"] for t in trips if t["cash"]), default=None),
                "n": len(trips)}

    def watch_ctx(w):
        has_dates = w.get("dates") or w.get("date_from") or w.get("days_to") is not None or w.get("booked")
        return {"w": w, "weekdays": WEEKDAY_LABELS,
                "estimate": swa.searches_per_run(w) if has_dates else 0}

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        u, s = require(request)
        watches = db.query("SELECT * FROM watches WHERE user_id=? ORDER BY active DESC, id", (u["id"],))
        best = {}
        for w in watches:
            if swa.is_roundtrip(w):
                best[w["id"]] = best_roundtrip(w)
                continue
            best[w["id"]] = db.one(
                "SELECT MIN(CASE WHEN matched=1 THEN cash END) AS cash,"
                " MIN(CASE WHEN matched=1 THEN points END) AS points,"
                " MIN(cash) AS any_cash, COUNT(*) AS n FROM fares"
                " WHERE watch_id=? AND ts=(SELECT MAX(ts) FROM fares WHERE watch_id=?)", (w["id"], w["id"]))
        seat_next = {}
        labels = {"pending": "Scheduled", "running": "Picking now", "watching": "Watching for better",
                  "holding": "Top seat held",
                  "done": "Seat changed", "unchanged": "Kept current seat", "failed": "Needs you"}
        for w in watches:
            if (w["kind"] or "fare") == "seats":
                jobs = _seat_jobs(w["id"])
                j = next((x for x in jobs if x["status"] in ("pending", "running", "watching", "holding")),
                         jobs[-1] if jobs else None)
                if j:
                    when = (f"next {_next_check(w, u, jobs)[0]}" if j["status"] in ("pending", "watching", "holding")
                            else j["opens_local"])
                    now_seat = next((p["seat"] for jj in jobs for p in jj["seats_now"] if p.get("seat")), None)
                    seat_next[w["id"]] = {"label": labels[j["status"]], "when": f"{j['leg_label']} · {when}",
                                          "seat": f"{now_seat['seat']} · " + (
                                              f"P{now_seat['priority']}" if now_seat.get("priority")
                                              else "not in priorities" if "priority" in now_seat
                                              else f"score {round(now_seat['score'])}")
                                          if now_seat else "",
                                          "occ": seats.occupancy(w)}
        return render(request, "dashboard.html", u, s, watches=watches, best=best, seat_next=seat_next,
                      est={w["id"]: swa.searches_per_run(w) for w in watches},
                      limits=limits_for(u), run_status=app.state.worker.status(u["id"]),
                      live=app.state.worker.snapshot(u["id"]),
                      daily_at=settings.daily_at, jitter=settings.daily_jitter_min,
                      slots=", ".join(f"{t:%H:%M}" for t in worker_mod.habit_slots(u["id"], dt.date.today(), jitter_min=0))
                      if settings.habit_slots else "",
                      next_run=app.state.worker.next_run_for(u["id"]))

    FORMS = {"fare": "watch_form.html", "rebook": "watch_form_rebook.html", "seats": "watch_form_seats.html"}

    def form_for(w):
        return FORMS.get(w.get("kind") or "fare", "watch_form.html")

    @app.get("/watches/new", response_class=HTMLResponse)
    def new_watch(request: Request, kind: str = ""):
        u, s = require(request)
        if kind not in FORMS:
            return render(request, "watch_kind.html", u, s)
        w = {"kind": kind, "booked": None, "booking_conf": None, "booking_first": None, "booking_last": None,
             "booking_email": None, "seat_auto": 0, "seat_status": "none", "seat_prefs": None, "checkin_auto": 0, "name": "", "origin": "", "destination": "", "dates": "", "days_from": 14, "days_to": 45,
             "date_from": None, "date_to": None,
             "weekdays": "", "adults": 1, "max_stops": 1, "max_duration_min": None, "depart_after": "",
             "depart_before": "", "max_price": None, "max_points": None, "min_cpp": 1.3, "active": 1,
             "trip_type": "oneway", "ret_dates": "", "nights_min": 2, "nights_max": 5,
             "ret_depart_after": "", "ret_depart_before": "", "mix_payment": 1, "same_airports": 0}
        return render(request, form_for(w), u, s, **watch_ctx(w), new=True, limits=limits_for(u))

    @app.post("/watches")
    async def create_watch(request: Request):
        u, s = require(request)
        f = await form(request, s)
        kind = str(f.get("kind", "fare"))
        w, errs = parse_any(f, kind if kind in FORMS else "fare")
        err = "; ".join(errs) if errs else check_limits(u, w)
        if err:
            return render(request, form_for(w), u, s, **watch_ctx(w), new=True,
                          limits=limits_for(u), err=err, status=400)
        cols = list(w)
        with db.tx() as con:
            wid = con.execute(
                f"INSERT INTO watches(user_id, created_at, {', '.join(cols)}) VALUES (?,?,{','.join('?' * len(cols))})",
                (u["id"], db.now(), *w.values())).lastrowid
        db.sync_jobs(wid)
        _maybe_lookup(wid, w)
        raise Redirect(f"/watches/{wid}?ok=Watch+created")

    def _seat_jobs(wid):
        out = []
        for j in db.query("SELECT * FROM seat_jobs WHERE watch_id=? ORDER BY opens_at", (wid,)):
            opens = dt.datetime.fromisoformat(j["opens_at"]).astimezone()
            nxt = dt.datetime.fromisoformat(j["next_at"]).astimezone() if j["next_at"] else None
            try:
                now_seats = json.loads(j["seats_now"] or "[]")
            except ValueError:
                now_seats = []
            for p in now_seats:
                p["checked_local"] = f"{dt.datetime.fromisoformat(p['checked']).astimezone():%a %b %-d, %H:%M}"
            out.append({**dict(j), "opens_local": f"{opens:%a %b %-d, %H:%M}", "seats_now": now_seats,
                        "next_local": f"{nxt:%a %b %-d, %H:%M}" if nxt else "",
                        "leg_label": "Return" if j["leg"] == "ret" else "Outbound"})
        return out

    def _seat_history(wid):
        """The watch's seat history, newest first; runs of checks that kept the same seat are one line."""
        items = []
        for r in db.query("SELECT * FROM seat_history WHERE watch_id=? ORDER BY id", (wid,)):
            seat, prev, best = (json.loads(r[k]) if r[k] else None for k in ("seat", "prev", "best"))
            when = dt.datetime.fromisoformat(r["ts"]).astimezone()
            last = items[-1] if items else None
            if (r["event"] == "kept" and last and last["event"] in ("kept", "first") and last["leg"] == r["leg"]
                    and last["passenger"] == r["passenger"] and (last["seat"] or {}).get("seat") == (seat or {}).get("seat")):
                last.update(checks=last["checks"] + 1, until=when)
                if best and (not last["best"] or best["score"] > last["best"]["score"]):
                    last["best"] = best
                continue
            items.append({"event": r["event"], "leg": r["leg"], "passenger": r["passenger"], "flight": r["flight"],
                          "seat": seat, "prev": prev, "best": best, "note": r["note"], "checks": 1,
                          "at": when, "until": when})
        for i in items:
            i["leg_label"] = "Return" if i["leg"] == "ret" else "Outbound" if i["leg"] == "out" else ""
            a, b = i["at"], i["until"]
            i["when"] = f"{a:%a %b %-d, %H:%M}" + ("" if f"{a:%d%H%M}" == f"{b:%d%H%M}" else
                                                   f"–{b:%H:%M}" if a.date() == b.date() else f" – {b:%a %b %-d, %H:%M}")
        return items[::-1]

    def _checkin_jobs(wid):
        out = []
        for j in db.query("SELECT * FROM checkin_jobs WHERE watch_id=? ORDER BY opens_at", (wid,)):
            opens = dt.datetime.fromisoformat(j["opens_at"]).astimezone()
            out.append({**dict(j), "leg_label": "Return" if j["leg"] == "ret" else "Outbound",
                        "opens_local": f"{opens:%a %b %-d, %H:%M}"})
        return out

    def _next_check(w, u, jobs):
        """(when, detail) of the watch's next automatic run, as the watch page shows it."""
        fmt = "%a %b %-d, %H:%M"
        if not w["active"]:
            return "Paused", "Turn the watch back on to resume"
        if (w["kind"] or "fare") == "seats":
            if any(j["status"] == "running" for j in jobs):
                return "Now", "On the seat map"
            nxt = []
            for j in jobs:
                if j["status"] == "watching" and j["next_at"]:
                    nxt.append((dt.datetime.fromisoformat(j["next_at"]), f"{j['leg_label']}: checking for a better seat"))
                elif j["status"] == "holding" and j["next_at"]:
                    nxt.append((dt.datetime.fromisoformat(j["next_at"]),
                                f"{j['leg_label']}: daily check that the top seat still holds"))
                elif j["status"] == "pending":
                    t = dt.datetime.fromisoformat(j["opens_at"]) - dt.timedelta(seconds=app.state.worker.SEAT_EARLY)
                    nxt.append((t, f"{j['leg_label']}: seat selection opens"))
            if not nxt:
                return "Nothing scheduled", "Seat selection is finished, or the flights have left"
            t, why = min(nxt)
            return t.astimezone().strftime(fmt), why
        now = db.now()
        if u["blocked_until"] and u["blocked_until"] > now:
            until = dt.datetime.fromisoformat(u["blocked_until"]).astimezone()
            return "Paused", f"After a block page, scheduled runs resume {until.strftime(fmt)}"
        if not settings.scheduler:
            return "Only on Search now", "Scheduled runs are turned off"
        start, window = app.state.worker.next_run_for(u["id"])
        if start:
            return start.astimezone().strftime(fmt), "Your next check-in (dates rotate, so not every date every run)"
        if window and window[0]:
            a, b = window
            when = a.astimezone().strftime(fmt) + (f"–{b.astimezone():%H:%M}" if b else "")
            return when, "Your next run starts in this window"
        return "Not planned yet", "Planned when the day's schedule is made"

    def _lows(trips):
        m = [x for x in trips if x["matched"]]
        return {"cash": min((x["cash"] for x in m if x["cash"]), default=None),
                "points": min((x["points"] for x in m if x["points"]), default=None),
                "any_cash": min((x["cash"] for x in trips if x["cash"]), default=None)}

    @app.get("/watches/{wid}", response_class=HTMLResponse)
    def watch_detail(request: Request, wid: int):
        u, s = require(request)
        w = watch_or_404(u, wid)
        last = db.one("SELECT MAX(ts) AS ts FROM fares WHERE watch_id=?", (wid,))["ts"]
        # latest results per date (dates can be searched in different runs)
        fares = db.query(
            "SELECT f.* FROM fares f JOIN (SELECT leg, date, MAX(ts) ts FROM fares WHERE watch_id=? GROUP BY leg, date) l"
            " ON f.leg=l.leg AND f.date=l.date AND f.ts=l.ts WHERE f.watch_id=?"
            " ORDER BY CASE f.leg WHEN 'out' THEN 0 ELSE 1 END, f.date, f.matched DESC, f.cash", (wid, wid))
        rt = swa.is_roundtrip(w)
        trips = swa.roundtrips(w, latest_legs(wid))[:40] if rt else []
        if rt:  # best matching round trip as it stood at the end of each day
            days = [r["day"] for r in db.query("SELECT DISTINCT substr(ts,1,10) day FROM fares WHERE watch_id=?"
                                               " ORDER BY day DESC LIMIT 30", (wid,))]
            trend, per = [], {}
            for d in days:
                t = swa.roundtrips(w, latest_legs(wid, d))
                trend.append({"day": d, **_lows(t)})
                pairs = {}
                for x in t:   # one series per date pair: that pair's best trip at the end of each day
                    pairs.setdefault((x["out_date"], x["ret_date"]), []).append(x)
                for k, xs in pairs.items():
                    per.setdefault(k, []).insert(0, {"day": d, **_lows(xs)})
            history = {"All dates": list(reversed(trend))}
            for (o, r), pts in sorted(per.items())[:60]:
                history[f"{o} → {r}"] = pts
        else:
            trend = db.query(
                "SELECT substr(ts,1,10) AS day, MIN(CASE WHEN matched=1 THEN cash END) AS cash,"
                " MIN(CASE WHEN matched=1 THEN points END) AS points, MIN(cash) AS any_cash"
                " FROM fares WHERE watch_id=? GROUP BY day ORDER BY day DESC LIMIT 30", (wid,))
            history = {"All dates": [dict(r) for r in reversed(trend)]}
            for r in db.query(
                    "SELECT date, substr(ts,1,10) AS day, MIN(CASE WHEN matched=1 THEN cash END) AS cash,"
                    " MIN(CASE WHEN matched=1 THEN points END) AS points, MIN(cash) AS any_cash"
                    " FROM fares WHERE watch_id=? AND leg='out' AND ts >= date('now', '-60 days')"
                    " GROUP BY date, day ORDER BY date, day", (wid,)):
                history.setdefault(r["date"], []).append({k: r[k] for k in ("day", "cash", "points", "any_cash")})
        runs = db.query("SELECT * FROM runs WHERE watch_id=? ORDER BY id DESC LIMIT 10", (wid,))
        legs = swa.search_legs(w)
        return render(request, "watch_detail.html", u, s, w=w, fares=fares, last=last, trend=trend,
                      history=history, checkin_jobs=_checkin_jobs(wid), seat_jobs=(jobs := _seat_jobs(wid)), seat_history=_seat_history(wid),
                      watch_log=log_query(u, {"watch": str(wid)}, limit=25) if w["kind"] == "seats" else [],
                      next_check=_next_check(w, u, jobs),
                      flight_trends=trends.flight_trends(wid) if (w["kind"] or "fare") == "fare" else [],
                      trends_min=trends.MIN_SAMPLES,
                      runs=runs, dates=[d for leg, d in legs if leg == "out"],
                      ret_dates=[d for leg, d in legs if leg == "ret"], rt=rt, trips=trips,
                      pairs=len(swa.trip_pairs(w)) if rt else 0,
                      run_status=(run_status := app.state.worker.status(u["id"])),
                      ask_run=request.query_params.get("ask_run") == "1" and bool(w["active"]) and (
                          not run_status if (w["kind"] or "fare") != "seats" else bool(w["seat_auto"] and w["booked"])),
                      book=lambda f: swa.booking_url(*fare_route(w, f), f["date"], w["adults"]),
                      fare_route=lambda f: "→".join(fare_route(w, f)),
                      multi=len(swa.routes(w)) > 1, searches=swa.searches_per_run(w),
                      recommend=lambda r: swa.recommend(r, w),
                      recommend_detail=lambda r: swa.recommend_detail(r, w))

    @app.get("/watches/{wid}/edit", response_class=HTMLResponse)
    def edit_watch(request: Request, wid: int):
        u, s = require(request)
        w = dict(watch_or_404(u, wid))
        return render(request, form_for(w), u, s, **watch_ctx(w), new=False, limits=limits_for(u))

    @app.post("/watches/{wid}")
    async def update_watch(request: Request, wid: int):
        u, s = require(request)
        old = watch_or_404(u, wid)
        f = await form(request, s)
        w, errs = parse_any(f, old["kind"] or "fare")
        err = "; ".join(errs) if errs else check_limits(u, w, exclude_id=wid)
        if err:
            return render(request, form_for(w), u, s, **watch_ctx({**w, "id": wid}), new=False,
                          limits=limits_for(u), err=err, status=400)
        with db.tx() as con:
            con.execute(f"UPDATE watches SET {', '.join(f'{k}=?' for k in w)} WHERE id=? AND user_id=?",
                        (*w.values(), wid, u["id"]))
        db.sync_jobs(wid)
        _maybe_lookup(wid, w)
        raise Redirect(f"/watches/{wid}?ok=Watch+saved" + ("&ask_run=1" if w.get("active") else ""))

    @app.post("/watches/{wid}/toggle")
    async def toggle_watch(request: Request, wid: int):
        u, s = require(request)
        w = dict(watch_or_404(u, wid))
        await form(request, s)
        if not w["active"]:
            err = check_limits(u, {**w, "active": 1}, exclude_id=wid)
            if err:
                raise Redirect("/?err=" + quote_plus(err))
        with db.tx() as con:
            con.execute("UPDATE watches SET active=? WHERE id=?", (0 if w["active"] else 1, wid))
        db.sync_jobs(wid)
        raise Redirect("/?ok=" + ("Watch+paused" if w["active"] else "Watch+resumed"))

    @app.post("/watches/{wid}/delete")
    async def delete_watch(request: Request, wid: int):
        u, s = require(request)
        watch_or_404(u, wid)
        await form(request, s)
        with db.tx() as con:
            con.execute("DELETE FROM watches WHERE id=? AND user_id=?", (wid, u["id"]))
        raise Redirect("/?ok=Watch+deleted")

    @app.post("/watches/{wid}/run")
    async def run_watch(request: Request, wid: int):
        u, s = require(request)
        w = watch_or_404(u, wid)
        await form(request, s)
        if not w["active"]:
            raise Redirect(f"/watches/{wid}?err=Resume+the+watch+first")
        if w["kind"] == "seats":
            if not w["seat_auto"]:
                raise Redirect(f"/watches/{wid}?err=" + quote_plus("Turn on automatic seat selection first"))
            if not w["booked"]:
                _maybe_lookup(wid, dict(w))
                raise Redirect(f"/watches/{wid}?ok=Looking+up+the+booking:+refresh+in+a+minute")
            n, why = app.state.worker.seat_check_now(wid)
            if not n:
                raise Redirect(f"/watches/{wid}?err=" + quote_plus(f"Not checking now: {why}"))
            raise Redirect(f"/watches/{wid}?ok=" + quote_plus(
                f"Seat check queued ({n} flight{'s' if n > 1 else ''}). It starts within a minute; refresh to see it."))
        need, cap = swa.searches_per_run(w), u["max_searches_per_day"]
        if cap is not None and db.searches_today(u["id"]) + 2 > cap:
            raise Redirect(f"/watches/{wid}?err=Daily+search+limit+reached")
        app.state.worker.enqueue(u["id"], [wid])
        raise Redirect(f"/watches/{wid}?ok=Search+queued+({need}+searches).+Refresh+in+a+few+minutes.")

    @app.post("/run/cancel")
    async def cancel_run(request: Request):
        u, s = require(request)
        await form(request, s)
        state = app.state.worker.cancel(u["id"])
        ref = request.headers.get("referer") or ""
        back = urlsplit(ref).path if ref.startswith(str(request.base_url)) else ""
        back = back if back.startswith("/") and not back.startswith("//") else "/"
        msg = {"running": "Cancelling+after+the+current+search.+Results+so+far+are+saved.",
               "queued": "Queued+search+cancelled."}.get(state)
        raise Redirect(back + (f"?ok={msg}" if msg else "?err=Nothing+is+running"))

    # ---------- settings ----------
    @app.get("/settings", response_class=HTMLResponse)
    def settings_page(request: Request):
        u, s = require(request)
        creds = decrypt_json(u["swa_creds"]) or {}
        attempts = u["auto_login_attempts"] if u["auto_login_day"] == db.today() else 0
        return render(request, "settings.html", u, s, limits=limits_for(u), digest_at=settings.digest_at, creds_username=creds.get("username"),
                      auto_login_available=settings.auto_login, signin_attempts_today=attempts,
                      signin_status=app.state.worker.status(u["id"]),
                      code_wait_minutes=max(1, settings.code_wait_seconds // 60))

    @app.post("/settings/auto-login")
    async def save_auto_login(request: Request):
        u, s = require(request)
        f = await form(request, s)
        old = decrypt_json(u["swa_creds"]) or {}
        username = str(f.get("swa_username", "")).strip()
        password = str(f.get("swa_password", ""))
        enable = 1 if f.get("auto_login") else 0
        if not username:
            raise Redirect("/settings?err=" + quote_plus("Enter your Rapid Rewards number or username.") + "#auto")
        if not password:
            if not old.get("password") or old.get("username") != username:
                raise Redirect("/settings?err=" + quote_plus("Enter your Southwest password.") + "#auto")
            password = old["password"]
        changed = old.get("username") != username or old.get("password") != password
        with db.tx() as con:
            con.execute("UPDATE users SET swa_creds=?, auto_login=? WHERE id=?",
                        (encrypt_json({"username": username, "password": password}), enable, u["id"]))
            if changed or (enable and not u["auto_login"]):
                con.execute("UPDATE users SET auto_login_failures=0, auto_login_status=? WHERE id=?",
                            ("Saved; not tried yet" if changed else "Turned on; not tried yet", u["id"]))
        raise Redirect("/settings?ok=" + quote_plus("Automatic sign-in " + ("on" if enable else "saved but off")) + "#auto")

    @app.post("/settings/auto-login/remove")
    async def remove_auto_login(request: Request):
        u, s = require(request)
        await form(request, s)
        with db.tx() as con:
            con.execute("UPDATE users SET swa_creds=NULL, auto_login=0, auto_login_status=NULL, "
                        "auto_login_failures=0 WHERE id=?", (u["id"],))
        raise Redirect("/settings?ok=" + quote_plus("Saved Southwest username and password removed") + "#auto")

    @app.post("/settings/auto-login/test")
    async def test_auto_login(request: Request):
        u, s = require(request)
        await form(request, s)
        if not (settings.auto_login and u["auto_login"] and u["swa_creds"]):
            raise Redirect("/settings?err=" + quote_plus("Save your details and turn automatic sign-in on first.") + "#auto")
        attempts = u["auto_login_attempts"] if u["auto_login_day"] == db.today() else 0
        if attempts >= app.state.worker.MANUAL_ATTEMPTS_PER_DAY:
            raise Redirect("/settings?err=" + quote_plus("No sign-in attempts left today. Try again tomorrow.") + "#auto")
        app.state.worker.enqueue_signin(u["id"])
        raise Redirect("/settings?ok=" + quote_plus("Sign-in check queued. Refresh in a minute or two.") + "#auto")

    @app.get("/verify", response_class=HTMLResponse)
    def verify_page(request: Request):
        u, s = require(request)
        return render(request, "verify.html", u, s)

    @app.post("/verify/{rid}")
    async def verify_submit(request: Request, rid: int):
        u, s = require(request)
        f = await form(request, s)
        code = re.sub(r"\s+", "", str(f.get("code", "")))
        req = db.one("SELECT * FROM code_requests WHERE id=? AND user_id=?", (rid, u["id"]))
        if not req or req["status"] != "waiting" or req["expires_at"] <= db.now():
            raise Redirect("/verify?err=" + quote_plus("That request has expired. The next sign-in will ask again."))
        if not re.fullmatch(r"[A-Za-z0-9]{4,10}", code):
            raise Redirect("/verify?err=" + quote_plus("Enter the code exactly as Southwest sent it."))
        with db.tx() as con:
            con.execute("UPDATE code_requests SET code=?, status='submitted' WHERE id=? AND status='waiting'",
                        (code, rid))
        raise Redirect("/settings?ok=" + quote_plus("Code sent to the sign-in. Check the status below in a minute.") + "#auto")

    # ---------- two-step sign-in ----------
    def _two_step_page(request, u, s, **ctx):
        if not u["totp_secret"] and "codes" not in ctx:
            import segno
            secret = mfa_enroll.setdefault(s["token_hash"], totp_secret())
            label = quote_plus(f"SWA Fare Watcher:{u['username']}").replace("+", "%20")
            uri = f"otpauth://totp/{label}?secret={secret}&issuer=SWA%20Fare%20Watcher"
            ctx.update(uri=uri, qr=segno.make(uri, error="m").svg_data_uri(scale=5, border=2),
                       secret_spaced=" ".join(secret[i:i + 4] for i in range(0, len(secret), 4)))
        left = len(json.loads(u["totp_recovery"] or "[]"))
        return render(request, "two_step.html", u, s, enabled=bool(u["totp_secret"]), recovery_left=left, **ctx)

    def _new_recovery(uid):
        codes = recovery_codes()
        with db.tx() as con:
            con.execute("UPDATE users SET totp_recovery=? WHERE id=?",
                        (json.dumps([recovery_hash(c) for c in codes]), uid))
        return codes

    @app.get("/settings/2fa", response_class=HTMLResponse)
    def two_step(request: Request):
        u, s = require(request)
        return _two_step_page(request, u, s)

    @app.post("/settings/2fa/enable", response_class=HTMLResponse)
    async def two_step_enable(request: Request):
        u, s = require(request)
        f = await form(request, s)
        secret = mfa_enroll.get(s["token_hash"])
        step = totp_match(secret, str(f.get("code", ""))) if secret and not u["totp_secret"] else None
        if step is None:
            return _two_step_page(request, u, s, err="That code didn't match. Check the phone's clock and try "
                                  "the newest code.")
        with db.tx() as con:
            con.execute("UPDATE users SET totp_secret=?, totp_step=? WHERE id=?", (encrypt_json(secret), step, u["id"]))
        mfa_enroll.pop(s["token_hash"], None)
        codes = _new_recovery(u["id"])
        applog.info(f"Two-step sign-in turned on by {u['username']}", source="web")
        return _two_step_page(request, db.one("SELECT * FROM users WHERE id=?", (u["id"],)), s, codes=codes)

    @app.post("/settings/2fa/recovery", response_class=HTMLResponse)
    async def two_step_recovery(request: Request):
        u, s = require(request)
        f = await form(request, s)
        secret = decrypt_json(u["totp_secret"])
        step = totp_match(secret, str(f.get("code", "")), after=u["totp_step"]) if secret else None
        if step is None:
            return _two_step_page(request, u, s, err="That code didn't match.")
        with db.tx() as con:
            con.execute("UPDATE users SET totp_step=? WHERE id=?", (step, u["id"]))
        return _two_step_page(request, u, s, codes=_new_recovery(u["id"]))

    @app.post("/settings/2fa/disable")
    async def two_step_disable(request: Request):
        u, s = require(request)
        f = await form(request, s)
        if not (verify_password(str(f.get("password", "")), u["pw_hash"]) and use_second_step(u, str(f.get("code", "")))):
            raise Redirect("/settings/2fa?err=" + quote_plus("Wrong password or code."))
        with db.tx() as con:
            con.execute("UPDATE users SET totp_secret=NULL, totp_recovery=NULL WHERE id=?", (u["id"],))
        applog.warn(f"Two-step sign-in turned off by {u['username']}", source="web")
        raise Redirect("/settings?ok=" + quote_plus("Two-step sign-in is off."))

    @app.post("/settings")
    async def save_settings(request: Request):
        u, s = require(request)
        f = await form(request, s)
        email = str(f.get("email", "")).strip()
        if email and not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            raise Redirect("/settings?err=Enter+a+valid+email+address")
        if email != u["email"] and not verify_password(str(f.get("current_password", "")), u["pw_hash"]):
            raise Redirect("/settings?err=Enter+your+current+password+to+change+your+email")
        mode = str(f.get("alert_mode", "instant"))
        mode = mode if mode in ("instant", "daily", "weekly") else "instant"
        with db.tx() as con:
            con.execute("UPDATE users SET email=?, alert_mode=? WHERE id=?", (email, mode, u["id"]))
        raise Redirect("/settings?ok=Saved")

    @app.post("/settings/swa")
    async def upload_swa(request: Request):
        u, s = require(request)
        f = await form(request, s)
        raw = str(f.get("state_text", "")).strip()
        up = f.get("state_file")
        if up is not None and hasattr(up, "read"):
            data = await up.read()
            if len(data) > 1_000_000:
                raise Redirect("/settings?err=File+too+large")
            if data.strip():
                raw = data.decode("utf-8", "replace")
        if not raw:
            raise Redirect("/settings?err=Choose+a+file+or+paste+the+JSON")
        try:
            state = swa.normalize_state(raw)
        except json.JSONDecodeError:
            raise Redirect("/settings?err=" + quote_plus("That isn't valid JSON."))
        except ValueError as e:
            raise Redirect("/settings?err=" + quote_plus(str(e)))
        except (KeyError, TypeError):
            raise Redirect("/settings?err=" + quote_plus("Unrecognized session file format."))
        with db.tx() as con:
            con.execute("UPDATE users SET swa_state=?, swa_state_updated=?, swa_status=?, swa_status_at=?"
                        " WHERE id=?", (encrypt_json(state), db.now(), "Uploaded, not used yet", db.now(), u["id"]))
        raise Redirect(f"/settings?ok=Southwest+session+saved+({len(state['cookies'])}+cookies)")

    @app.post("/settings/swa/clear")
    async def clear_swa(request: Request):
        u, s = require(request)
        await form(request, s)
        with db.tx() as con:
            con.execute("UPDATE users SET swa_state=NULL, swa_state_updated=NULL, swa_status=NULL WHERE id=?",
                        (u["id"],))
        swa.wipe_profile(u["id"])  # also forget the browser's own Southwest cookies
        raise Redirect("/settings?ok=Southwest+session+removed")

    # ---------- admin ----------
    def user_or_404(uid):
        t = db.one("SELECT * FROM users WHERE id=?", (uid,))
        if not t:
            raise Redirect("/admin?err=User+not+found")
        return t

    def parse_limits(f):
        errs, out = [], {}
        for k in ("max_watches", "max_searches_per_day"):
            v = str(f.get(k, "")).strip()
            if v == "":
                out[k] = None
            elif v.isdigit():
                out[k] = int(v)
            else:
                errs.append(f"{k.replace('_', ' ').capitalize()} must be a whole number or blank.")
        exp = str(f.get("expires_at", "")).strip()
        if exp:
            try:
                exp = dt.date.fromisoformat(exp).isoformat()
            except ValueError:
                errs.append("Expiry must be a date.")
        out["expires_at"] = exp or None
        out["is_admin"] = 1 if f.get("is_admin") else 0
        out["email"] = str(f.get("email", "")).strip()
        return out, errs

    @app.get("/admin", response_class=HTMLResponse)
    def admin(request: Request):
        u, s = require(request, admin=True)
        users = db.query(
            "SELECT u.*, (SELECT COUNT(*) FROM watches w WHERE w.user_id=u.id AND w.active=1) AS n_watches,"
            " (SELECT searches FROM usage g WHERE g.user_id=u.id AND g.day=?) AS today"
            " FROM users u ORDER BY u.active DESC, u.username", (db.today(),))
        from . import tzcheck
        return render(request, "admin_users.html", u, s, users=users, today=db.today(),
                      worker=app.state.worker, tz=tzcheck.last_result)

    @app.get("/admin/health", response_class=HTMLResponse)
    def admin_health(request: Request):
        """How Southwest has been treating each account: searches, seat checks, blocks, challenges
        and sign-ins per day, and the share of page visits that hit a block or challenge."""
        u, s = require(request, admin=True)
        rows = db.site_report(14)
        tot = {k: sum(r[k] for r in rows) for k in ("searches", *db.SITE_EVENTS)}
        visits = tot["searches"] + tot["seat_visit"]
        tot["rate"] = round(100 * (tot["block"] + tot["challenge"]) / visits, 1) if visits else 0.0
        paused = db.query("SELECT username, blocked_until, blocked_reason FROM users WHERE blocked_until > ?",
                          (db.now(),))
        from . import startup
        return render(request, "admin_health.html", u, s, rows=rows, tot=tot, events=db.SITE_EVENTS,
                      paused=paused, checks=startup.last)

    # ---------- admin: settings (.env) ----------
    def _env_view():
        values = envfile.read()
        rows = []
        for title, items in envspec.GROUPS:
            group = []
            for st in items:
                in_file = st.name in values
                val = values.get(st.name, st.default)
                running = os.environ.get(st.name, "")
                group.append({"s": st, "value": "" if st.kind == "secret" else val, "in_file": in_file,
                              "is_set": bool(values.get(st.name)) if st.kind == "secret" else None,
                              "differs": st.kind != "secret" and not st.compose and in_file
                              and running != val and not (running == "" and val == st.default)})
            rows.append((title, group))
        return rows

    def _env_value(st, f, errs):
        """A posted setting, checked; None = leave the file as it is."""
        name = st.name
        if st.kind == "bool":
            return "true" if f.get(name) else "false"
        v = str(f.get(name, "")).strip()
        if st.kind == "secret":
            return "" if f.get(f"clear_{name}") else (v or None)
        if v == "":
            return ""
        ok = {"int": r"-?\d+", "float": r"-?\d+(\.\d+)?", "time": r"([01]\d|2[0-3]):[0-5]\d",
              "range": r"\d+(\.\d+)?\s*,\s*\d+(\.\d+)?", "url": r"https?://\S+"}.get(st.kind)
        if ok and not re.fullmatch(ok, v):
            errs.append(f"{name}: not a valid {st.kind} ({v})")
        if st.kind == "choice" and v not in st.choices:
            errs.append(f"{name}: must be one of {', '.join(st.choices)}")
        if "\n" in v:
            errs.append(f"{name}: one line only")
        return re.sub(r"\s*,\s*", ",", v) if st.kind == "range" else v

    @app.get("/admin/settings", response_class=HTMLResponse)
    def admin_settings(request: Request):
        u, s = require(request, admin=True)
        return render(request, "admin_settings.html", u, s, groups=_env_view(), env_path=envfile.path(),
                      env_exists=envfile.path().exists(), env_writable=envfile.writable())

    @app.post("/admin/settings", response_class=HTMLResponse)
    async def admin_settings_save(request: Request):
        u, s = require(request, admin=True)
        f = await form(request, s)
        errs, values = [], envfile.read()
        before = dict(values)
        for st in envspec.ALL.values():
            if st.compose:
                continue                       # docker compose's own settings: edit the .env on the NAS
            v = _env_value(st, f, errs)
            if v is None:
                continue
            if st.name not in values and v == st.default:
                continue                       # untouched default: stays a commented line
            values[st.name] = v
        if errs:
            return render(request, "admin_settings.html", u, s, groups=_env_view(), env_path=envfile.path(),
                          env_exists=envfile.path().exists(), env_writable=envfile.writable(),
                          error="; ".join(errs))
        if not envfile.writable():
            raise Redirect(f"/admin/settings?err=Can't+write+{envfile.path()}")
        changed = sorted(k for k in set(values) | set(before) if values.get(k) != before.get(k))
        envfile.write(values)
        applog.info(f"Settings saved by {u['username']}: {', '.join(changed) or 'no changes'}", source="admin")
        msg = f"Saved {len(changed)} change(s). Restart the app to apply them." if changed else "No changes."
        raise Redirect("/admin/settings?ok=" + quote_plus(msg))

    @app.post("/admin/settings/restart")
    async def admin_restart(request: Request):
        u, s = require(request, admin=True)
        await form(request, s)
        applog.warn(f"Restart requested by {u['username']}", source="admin")
        threading.Timer(1.5, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
        raise Redirect("/admin/settings?ok=" + quote_plus("Restarting: the page comes back in about a minute."))

    @app.get("/admin/users/new", response_class=HTMLResponse)
    def admin_new(request: Request):
        u, s = require(request, admin=True)
        t = {"username": "", "email": "", "is_admin": 0, "max_watches": settings.default_max_watches,
             "max_searches_per_day": settings.default_max_searches, "expires_at": None}
        return render(request, "admin_user_form.html", u, s, t=t, new=True)

    @app.post("/admin/users")
    async def admin_create(request: Request):
        u, s = require(request, admin=True)
        f = await form(request, s)
        lim, errs = parse_limits(f)
        username = str(f.get("username", "")).strip()
        if not re.match(r"^[A-Za-z0-9._-]{3,32}$", username):
            errs.append("Username must be 3–32 letters, digits, dots, dashes or underscores.")
        elif db.one("SELECT 1 FROM users WHERE username=?", (username,)):
            errs.append("That username is taken.")
        if errs:
            return render(request, "admin_user_form.html", u, s, t={**lim, "username": username}, new=True,
                          err="; ".join(errs), status=400)
        pw = temp_password()
        with db.tx() as con:
            uid = con.execute(
                "INSERT INTO users(username, email, pw_hash, is_admin, must_change_pw, max_watches,"
                " max_searches_per_day, expires_at, created_at) VALUES (?,?,?,?,1,?,?,?,?)",
                (username, lim["email"], hash_password(pw), lim["is_admin"], lim["max_watches"],
                 lim["max_searches_per_day"], lim["expires_at"], db.now())).lastrowid
        return render(request, "temp_password.html", u, s, t=user_or_404(uid), password=pw, created=True)

    @app.get("/admin/users/{uid}", response_class=HTMLResponse)
    def admin_edit(request: Request, uid: int):
        u, s = require(request, admin=True)
        t = user_or_404(uid)
        watches = db.query("SELECT * FROM watches WHERE user_id=? ORDER BY active DESC, id", (uid,))
        return render(request, "admin_user_form.html", u, s, t=t, new=False, watches=watches,
                      today_used=db.searches_today(uid),
                      est={w["id"]: swa.searches_per_run(w) for w in watches})

    @app.post("/admin/users/{uid}")
    async def admin_update(request: Request, uid: int):
        u, s = require(request, admin=True)
        t = user_or_404(uid)
        f = await form(request, s)
        lim, errs = parse_limits(f)
        if uid == u["id"] and not lim["is_admin"]:
            errs.append("You can't remove your own admin role.")
        if errs:
            return render(request, "admin_user_form.html", u, s, t={**dict(t), **lim}, new=False,
                          err="; ".join(errs), status=400, watches=[], est={}, today_used=0)
        with db.tx() as con:
            con.execute("UPDATE users SET email=?, is_admin=?, max_watches=?, max_searches_per_day=?, expires_at=?"
                        " WHERE id=?", (lim["email"], lim["is_admin"], lim["max_watches"],
                                        lim["max_searches_per_day"], lim["expires_at"], uid))
        raise Redirect(f"/admin/users/{uid}?ok=Saved")

    async def _admin_action(request, uid):
        u, s = require(request, admin=True)
        t = user_or_404(uid)
        await form(request, s)
        return u, s, t

    @app.post("/admin/users/{uid}/revoke")
    async def admin_revoke(request: Request, uid: int):
        u, s, t = await _admin_action(request, uid)
        if uid == u["id"]:
            raise Redirect("/admin?err=You+can't+revoke+yourself")
        with db.tx() as con:
            con.execute("UPDATE users SET active=0 WHERE id=?", (uid,))
            con.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        raise Redirect(f"/admin?ok=Revoked+{t['username']}")

    @app.post("/admin/users/{uid}/restore")
    async def admin_restore(request: Request, uid: int):
        u, s, t = await _admin_action(request, uid)
        with db.tx() as con:
            con.execute("UPDATE users SET active=1 WHERE id=?", (uid,))
        raise Redirect(f"/admin?ok=Restored+{t['username']}")

    @app.post("/admin/users/{uid}/reset-password")
    async def admin_reset(request: Request, uid: int):
        u, s, t = await _admin_action(request, uid)
        pw = temp_password()
        with db.tx() as con:
            con.execute("UPDATE users SET pw_hash=?, must_change_pw=1 WHERE id=?", (hash_password(pw), uid))
            con.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        return render(request, "temp_password.html", u, s, t=t, password=pw, created=False)

    @app.post("/admin/users/{uid}/2fa-off")
    async def admin_two_step_off(request: Request, uid: int):
        u, s, t = await _admin_action(request, uid)
        if uid == u["id"]:
            raise Redirect("/settings/2fa")
        with db.tx() as con:
            con.execute("UPDATE users SET totp_secret=NULL, totp_recovery=NULL WHERE id=?", (uid,))
            con.execute("DELETE FROM sessions WHERE user_id=?", (uid,))
        applog.warn(f"Two-step sign-in for {t['username']} turned off by {u['username']}", source="admin")
        raise Redirect(f"/admin/users/{uid}?ok=" + quote_plus("Two-step sign-in is off."))

    @app.post("/admin/users/{uid}/delete")
    async def admin_delete(request: Request, uid: int):
        u, s, t = await _admin_action(request, uid)
        if uid == u["id"]:
            raise Redirect("/admin?err=You+can't+delete+yourself")
        with db.tx() as con:
            con.execute("DELETE FROM users WHERE id=?", (uid,))
        swa.wipe_profile(uid)
        raise Redirect(f"/admin?ok=Deleted+{t['username']}")

    @app.post("/admin/run-all")
    async def admin_run_all(request: Request):
        u, s = require(request, admin=True)
        await form(request, s)
        n = app.state.worker.enqueue_all()
        raise Redirect(f"/admin?ok=Queued+{n}+user(s)")

    return app
