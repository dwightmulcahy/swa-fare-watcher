"""End-to-end sign-in against a local fake airline site, in a real browser with the app's
launch settings and human input. Skipped where no browser is installed (e.g. the CI pytest job);
the container smoke test covers the browser itself."""
import functools
import http.server
import os
import json
import shutil
import threading
import time
from pathlib import Path

import pytest

from app.swa_login import Recorder, login

SITE = Path(__file__).parent / "fake_swa"


def _browser_available():
    if os.environ.get("SWA_BROWSER_TESTS") == "0":
        return False
    if os.uname().sysname == "Linux" and not os.environ.get("DISPLAY") and not shutil.which("Xvfb"):
        return False
    if shutil.which("google-chrome") or shutil.which("google-chrome-stable"):
        return True
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            return Path(p.chromium.executable_path).exists()
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _browser_available(), reason="no browser installed")


@pytest.fixture(scope="module")
def site():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(SITE))
    handler.log_message = lambda *a: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/index.html"
    srv.shutdown()


def run(site, tmp_path, mode, username="dwight123", password="S3cret!pass", code="123456"):
    from app.swa import BrowserSearcher

    with BrowserSearcher(profile_key=f"t-{mode}") as b:
        b.human.speed = 0.1
        rec = Recorder(b.page, tmp_path / mode, log=lambda m: None)
        res = login(b.page, b.human, username, password, rec, code_provider=lambda: code,
                    home_url=f"{site}?mode={mode}")
        events = b.page.evaluate("window.events || null")
        events = {**(events or {}), "rememberMe": b.page.evaluate("window.rememberMe")}
    return res, events, rec


def test_signs_in_with_human_input(site, tmp_path):
    res, events, rec = run(site, tmp_path, "ok")
    assert res.status == "success" and res.name == "Dwight", res
    assert res.detail == "header shows account instead of Log in"  # no "Log out"/"Hi," on the page
    assert events.get("trap") is None, "followed the 'Forgot login?' link"
    assert events["untrusted"] == 0 and events["keys"] >= len("dwight123S3cret!pass")
    # only scrolls back up about as far as it read down (the old bug scrolled up at the top of the
    # page); compared in pixels, since an upward scroll may come in more, smaller wheel ticks
    assert events["pxUp"] <= events["pxDown"] + 300, events
    shots = sorted(p.name for p in rec.dir.glob("*.png"))
    assert shots[0].endswith("home.png") and shots[-1].endswith("signed-in.png")


def test_second_run_reuses_profile(site, tmp_path):
    from app.swa import BrowserSearcher

    run(site, tmp_path, "ok")
    with BrowserSearcher(profile_key="t-ok") as b:
        b.human.speed = 0.1
        res = login(b.page, b.human, "x", "y", Recorder(b.page, tmp_path / "again", log=lambda m: None),
                    home_url=f"{site}?mode=ok")
    assert res.status == "already_signed_in"


def test_verification_code_flow(site, tmp_path):
    res, events, _ = run(site, tmp_path, "mfa")
    assert res.status == "success", res
    assert events["rememberMe"] is True


def test_verification_code_unavailable(site, tmp_path):
    res, _, _ = run(site, tmp_path, "mfa", code=None)
    assert res.status == "mfa_required"


def test_wrong_password(site, tmp_path):
    res, _, _ = run(site, tmp_path, "ok", password="wrong-password")
    assert res.status == "bad_credentials" and "invalid" in res.detail


def test_blocked(site, tmp_path):
    res, _, _ = run(site, tmp_path, "block")
    assert res.status == "blocked"


# ---------- the app's automatic sign-in, end to end (worker + real browser + fake site) ----------
def _user_with_creds(password="S3cret!pass"):
    from app import db
    from app.security import encrypt_json, hash_password

    with db.tx() as con:
        return con.execute(
            "INSERT INTO users(username, email, pw_hash, must_change_pw, created_at, swa_creds, auto_login)"
            " VALUES ('u', '', ?, 0, ?, ?, 1)",
            (hash_password("x" * 10), db.now(), encrypt_json({"username": "dwight123", "password": password}))
        ).lastrowid


def _worker(site, mode, monkeypatch):
    from app.config import settings
    from app.worker import Worker

    monkeypatch.setattr(settings, "home_url", f"{site}?mode={mode}")
    w = Worker(sleep=lambda s: None)
    return w


def test_worker_signs_in_and_reuses_session(site, monkeypatch, sent):
    from app import db
    from app.security import decrypt_json

    uid = _user_with_creds()
    w = _worker(site, "ok", monkeypatch)
    assert w.run_user(uid, signin_only=True)["signin"] == "success"
    u = db.one("SELECT * FROM users WHERE id=?", (uid,))
    assert u["auto_login_status"].startswith("Signed in automatically")
    assert decrypt_json(u["swa_state"])["cookies"] is not None
    # next run: the persistent profile is still signed in, so no attempt is used
    assert w.run_user(uid, signin_only=True)["signin"] == "already_signed_in"
    assert db.one("SELECT auto_login_attempts FROM users WHERE id=?", (uid,))[0] == 1


def test_worker_waits_for_code_from_the_app(site, monkeypatch, sent):
    from app import db
    from app.config import settings

    monkeypatch.setattr(settings, "code_wait_seconds", 60)
    uid = _user_with_creds()
    w = _worker(site, "mfa", monkeypatch)

    def user_enters_code():
        for _ in range(600):
            try:
                req = db.one("SELECT * FROM code_requests WHERE user_id=? AND status='waiting'", (uid,))
            except Exception:
                return  # test already over
            if req:
                with db.tx() as con:
                    con.execute("UPDATE code_requests SET code='123456', status='submitted' WHERE id=?", (req["id"],))
                return
            time.sleep(0.1)

    t = threading.Thread(target=user_enters_code, daemon=True)
    t.start()
    res = w.run_user(uid, signin_only=True)
    t.join()
    assert res["signin"] == "success"
    assert any(subj == "Southwest verification code needed" for _, subj, _ in sent)


def test_worker_wrong_password_turns_off(site, monkeypatch, sent):
    from app import db

    uid = _user_with_creds(password="wrong-password")
    w = _worker(site, "ok", monkeypatch)
    assert w.run_user(uid, signin_only=True)["signin"] == "bad_credentials"
    assert db.one("SELECT auto_login FROM users WHERE id=?", (uid,))[0] == 0
    # the failed sign-in is logged with a real screenshot of the page
    from app import applog
    row = db.one("SELECT * FROM logs WHERE source='signin' AND message LIKE 'Sign-in result%'")
    shot = applog.attachment_path(row["attachment"])
    assert shot is not None and shot.read_bytes()[:4] == b"\x89PNG"


def test_calendar_skips_manifest_and_reads_fares(site, monkeypatch, tmp_path):
    from app.config import settings
    from app.swa import BrowserSearcher

    monkeypatch.setattr(settings, "calendar_url", site.replace("index.html", "calendar.html"))
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    with BrowserSearcher(profile_key="t-cal", human=False) as b:
        b._warmed = True
        days = b.calendar("LIR", "HOU", "2026-11-09", 1, "USD")
        assert days == {"2026-11-09": 481.0, "2026-11-10": 256.0, "2026-11-11": None}
        assert b.calendar_switches_currency
        points = b.calendar("LIR", "HOU", "2026-11-09", 1, "POINTS")      # a click, not a page load
        fetches = b.page.evaluate("window.calendarFetches")
    assert points == {"2026-11-09": 38000.0, "2026-11-10": 19500.0, "2026-11-11": None}
    assert fetches == ["USD 2026-11", "POINTS 2026-11"]                 # same page: both on its log
    saved = sorted(p.read_text() for p in (tmp_path / "debug" / "calendar").glob("*.json"))
    assert any("calendar-data-USD.json" in t for t in saved) and any("calendar-data-POINTS" in t for t in saved)
    assert not any("someone@example.com" in t or "userinfo" in t for t in saved)   # account data never saved




def test_day_without_flights_is_empty_not_a_failure(site, monkeypatch, tmp_path):
    import json

    from app import swa
    from app.config import settings

    monkeypatch.setattr(swa, "SEARCH_URL", site.replace("index.html", "select-depart.html"))
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    with swa.BrowserSearcher(profile_key="t-noflights", human=False) as b:
        b._warmed = True
        b.page.route("**/air-booking/page/air/booking/shopping", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"success": False, "notifications": {"formErrors": [{"code": "ERROR__NO_FLIGHTS"}]}})))
        assert b.search("SJO", "JAX", "2026-12-16", 1, "USD") == {}
        assert "noflights=1" in b.page.url                       # Southwest's redirect happened
    assert not (tmp_path / "debug").exists() or not list((tmp_path / "debug").glob("*.json"))   # nothing to debug

def test_calendar_read_from_page_cells_when_data_is_missed(site, monkeypatch, tmp_path):
    from app import swa
    from app.config import settings

    monkeypatch.setattr(settings, "calendar_url", site.replace("index.html", "calendar-cells.html"))
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    monkeypatch.setattr(swa, "CALENDAR_WAIT", 1)
    with swa.BrowserSearcher(profile_key="t-cal-cells", human=False) as b:
        b._warmed = True
        days = b.calendar("SJO", "JAX", "2026-12-19", 1, "USD")
    assert days == {"2026-12-01": None, "2026-12-19": 342.0, "2026-12-20": 418.0}   # selected month only


def test_calendar_months_by_tab_and_currency_by_switch_on_one_page(site, monkeypatch, tmp_path):
    from app.config import settings
    from app.swa import BrowserSearcher

    monkeypatch.setattr(settings, "calendar_url", site.replace("index.html", "calendar.html"))
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    loads = []
    with BrowserSearcher(profile_key="t-cal-tabs", human=False) as b:
        b._warmed = True
        b.page.on("framenavigated", lambda f: f == b.page.main_frame and loads.append(f.url))
        nov_usd = b.calendar("LIR", "HOU", "2026-11-09", 1, "USD")
        assert b.calendar_can_click("LIR", "HOU", "2026-12-05", 1, "USD")          # month tab
        assert not b.calendar_can_click("LIR", "HOU", "2026-12-05", 1, "POINTS")   # two changes
        assert not b.calendar_can_click("SJO", "HOU", "2026-12-05", 1, "USD")      # other route
        dec_usd = b.calendar("LIR", "HOU", "2026-12-05", 1, "USD")
        dec_pts = b.calendar("LIR", "HOU", "2026-12-05", 1, "POINTS")
        nov_pts = b.calendar("LIR", "HOU", "2026-11-09", 1, "POINTS")
        fetches = b.page.evaluate("window.calendarFetches")
    assert len(loads) == 1                                                       # one page load
    assert fetches == ["USD 2026-11", "USD 2026-12", "POINTS 2026-12", "POINTS 2026-11"]
    assert nov_usd["2026-11-10"] == 256 and dec_usd == {"2026-12-05": 301.0, "2026-12-06": 199.0, "2026-12-07": None}
    assert dec_pts["2026-12-06"] == 15000 and nov_pts["2026-11-09"] == 38000



def test_refused_calendar_is_a_bot_block(site, monkeypatch, tmp_path):
    """{"code": 403050700} and "Sorry, we found some errors" is Southwest's bot detection (it used to
    answer 429): stop like any block, so the run pauses instead of pushing on."""
    import pytest

    from app import db, swa
    from app.config import settings
    from app.swa import BrowserSearcher

    monkeypatch.setattr(swa, "CALENDAR_WAIT", 5)
    monkeypatch.setattr(settings, "calendar_url", site.replace("index.html", "calendar-refused.html"))
    monkeypatch.setattr(settings, "form_share", 0.0)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    db.init()
    with BrowserSearcher(profile_key="t-cal-refused", human=False) as b:
        b._warmed = True
        with pytest.raises(swa.Blocked) as e:
            b.calendar("JAX", "LIR", "2027-04-01", 1, "USD")
    assert e.value.where == "calendar" and "403050700" in e.value.reason and "bot detection" in e.value.reason
    import json
    import zipfile
    z = zipfile.ZipFile(e.value.bundle)          # what led to it, for debugging
    names = z.namelist()
    assert {"current.html", "settings.json", "southwest-answer.json", "README.txt"} <= set(names)
    assert any(n.startswith("before-") for n in names)
    assert "403050700" in z.read("southwest-answer.json").decode()
    snap = json.loads(z.read("settings.json"))
    assert "SWA_SEARCH_DELAY" in snap and snap["GMAIL_APP_PASSWORD"] in ("(set)", "(blank)")
    assert snap["browser"]["chrome"] and "Chrome/" in snap["browser"]["userAgent"]
    assert e.value.browser["chrome"] == snap["browser"]["chrome"]

def test_points_calendar_without_the_form_opens_dollars_and_switches(site, monkeypatch, tmp_path):
    from app.config import settings
    from app.swa import BrowserSearcher

    monkeypatch.setattr(settings, "calendar_url", site.replace("index.html", "calendar.html"))
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    loads = []
    with BrowserSearcher(profile_key="t-cal-pts", human=False) as b:
        b._warmed = True
        b._form_works = False                      # the Book a Flight form isn't usable this session
        b.page.on("framenavigated", lambda f: f == b.page.main_frame and loads.append(f.url))
        pts = b.calendar("LIR", "HOU", "2026-11-09", 1, "POINTS")
        fetches = b.page.evaluate("window.calendarFetches")
    assert len(loads) == 1 and "fareType=USD" in loads[0]          # never the points address
    assert fetches == ["USD 2026-11", "POINTS 2026-11"]
    assert pts["2026-11-09"] == 38000


def test_protection_signals_names_only(site, monkeypatch, tmp_path):
    from app.config import settings
    from app.swa import BrowserSearcher

    monkeypatch.setattr(settings, "home_url", site)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    with BrowserSearcher(profile_key="t-protect", human=False) as b:
        b.page.goto(site.replace("index.html", "protected.html"))
        b.page.wait_for_timeout(800)
        sig = b.protection_signals()
    assert sig["F5 BIG-IP ASM / Bot Defense"] == ["TSPD_101", "TS…", "f5_cspm"]
    assert sig["F5 Distributed Cloud / Shape (request headers)"] == ["x-…-a", "x-…-b"]
    assert "opaque" not in str(sig) and "ordinary" not in str(sig)


def test_block_pages_stop_the_search(site, monkeypatch, tmp_path):
    import pytest

    from app import swa
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    monkeypatch.setattr(settings, "calendar_url", site.replace("index.html", "blocked.html"))
    monkeypatch.setattr(swa, "CALENDAR_WAIT", 1)
    with swa.BrowserSearcher(profile_key="t-blocked", human=False) as b:
        b._warmed = True
        b.page.goto(site.replace("index.html", "tspd.html"))
        assert b.blocked_reason() in ("F5 JavaScript challenge page", 'page says "Please enable JavaScript to view the page content"')
        b.page.goto(site)
        assert b.blocked_reason() is None                          # an ordinary page isn't a block
        with pytest.raises(swa.Blocked) as e:
            b.calendar("LIR", "HOU", "2026-11-09", 1, "USD")
    assert "rejected" in e.value.reason.lower() and e.value.screenshot


def test_browser_screen_matches_the_users_desk(site, monkeypatch, tmp_path):
    from app import swa
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    key = next(k for k in range(100, 200) if swa.window_size_for(k) == (1366, 768))
    (sw, sh), _ = swa.screen_for(key)
    with swa.BrowserSearcher(profile_key=key, human=False) as b:
        b.page.goto(site)
        got = b.page.evaluate("() => [screen.width, screen.height, outerWidth, outerHeight]")
    assert got[:2] == [sw, sh] and got[2] == 1366 and (got[0], got[1]) != (got[2], got[3])


def test_next_dates_by_clicking_the_date_strip(site, monkeypatch, tmp_path):
    import json

    from app import swa
    from app.config import settings
    from tests.conftest import detail, payload

    monkeypatch.setattr(swa, "SEARCH_URL", site.replace("index.html", "select-depart.html"))
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    loads = []
    with swa.BrowserSearcher(profile_key="t-strip", human=False) as b:
        b._warmed = True

        def shopping(route):
            body = json.loads(route.request.post_data)
            price = {"2027-01-01": "150.00", "2027-01-02": "120.00", "2027-01-03": "175.00"}.get(body["departureDate"])
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps(payload(detail(price, "20.00")) if price else {"success": False}))
        b.page.route("**/air-booking/page/air/booking/shopping", shopping)
        b.page.on("load", lambda pg: loads.append(pg.url))            # real page loads, not pushState
        first = b.search("SJO", "JAX", "2027-01-01", 1, "USD")
        assert b.shown_currency("SJO", "JAX", 1) == "USD" and b.shown_currency("JAX", "SJO", 1) is None
        assert b.page.locator('[aria-label="Flight date calendar"] [role=tab]'
                              '[aria-label="Saturday January 2"]').count() == 1   # found by Southwest's label
        second = b.search("SJO", "JAX", "2027-01-02", 1, "USD")       # click "Sat Jan 2"
        third = b.search("SJO", "JAX", "2027-01-03", 1, "USD")        # click "Sun Jan 3"
        far = b.search("SJO", "JAX", "2027-02-20", 1, "USD")          # far along the strip: scrolled to and clicked
        selected = b.page.get_attribute('[role=tab][aria-selected="true"]', "aria-label") \
            if "select-depart" in b.page.url else None
    price = lambda r: next(iter(r.values()))["fare"][0]
    assert (price(first), price(second), price(third)) == (150.0, 120.0, 175.0)
    assert far == {}                                                   # no flights that day (redirect)
    assert len([u for u in loads if "select-depart" in u]) == 1       # one page load; the rest were clicks
    assert selected in (None, "Saturday February 20")


def test_saved_cookies_only_restored_into_a_profile_without_them(site, monkeypatch, tmp_path):
    from app import swa
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "home_url", site)
    names = lambda b: {c["name"] for c in b._ctx.cookies()}
    with swa.BrowserSearcher(profile_key="t-cookies", human=False) as b:      # first run
        b.page.goto(site)
        b.page.evaluate("document.cookie = 'TSsess=1; path=/'; "
                        "document.cookie = 'keep=1; path=/; max-age=86400'")
    saved = b.state
    assert {"TSsess", "keep"} <= {c["name"] for c in saved["cookies"]}
    with swa.BrowserSearcher(saved, profile_key="t-cookies", human=False) as b:  # next run
        got = names(b)
    assert "keep" in got and "TSsess" not in got          # Chrome dropped the session cookie; not re-added
    imported = {"cookies": [{"name": "imported", "value": "1", "domain": "127.0.0.1", "path": "/",
                             "expires": -1, "httpOnly": False, "secure": False, "sameSite": "Lax"}], "origins": []}
    with swa.BrowserSearcher(imported, profile_key="t-cookies", human=False) as b:  # cookies imported in Settings
        assert "imported" in names(b)


def _shopping_route(b, prices):
    import json

    from tests.conftest import detail, payload

    def handle(route):
        body = json.loads(route.request.post_data)
        price = prices.get((body.get("fareType"), body["departureDate"]))
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps(payload(detail(price, "5.60")) if price else {"success": False}))
    b.page.route("**/air-booking/page/air/booking/shopping", handle)


@pytest.mark.parametrize("human", [False, True])
def test_search_from_the_book_a_flight_form(site, monkeypatch, tmp_path, human):
    from app import swa
    from app.config import settings

    monkeypatch.setattr(swa, "SEARCH_URL", site.replace("index.html", "select-depart.html"))
    monkeypatch.setattr(settings, "home_url", site.replace("index.html", "home-menu.html"))
    monkeypatch.setattr(settings, "book_url", site.replace("index.html", "book.html"))
    monkeypatch.setattr(settings, "form_share", 1.0)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    with swa.BrowserSearcher(profile_key=f"t-form-{human}", human=human) as b:
        b._warmed = True
        if human:
            b.human.speed = 0.15
            # the destination typed as the start of its city's name, then picked from the list
            # (and the origin typed as a name with no match first, then corrected to the code)
            b._airport_query = lambda code: {"JAX": "jackso", "SJO": "zzzz"}[code]
        _shopping_route(b, {("POINTS", "2027-01-02"): "12,000"})
        b.page.goto(settings.home_url)                                  # starts on the home page
        got = b.search("SJO", "JAX", "2027-01-02", 1, "POINTS")         # FLIGHT → Book a Flight → form
        url = b.page.url
    (f,) = got.values()
    assert f["fare"][0] == 12000 and b._form_works is True
    # the form was really used: one-way, both airports picked, MM/DD date, 2 -> 1 passengers, points ticked
    for part in ("originationAirportCode=SJO", "destinationAirportCode=JAX", "departureDate=2027-01-02",
                 "fareType=POINTS", "adultPassengersCount=1", "tripType=oneway"):
        assert part in url, part


def test_missing_form_falls_back_to_the_search_address(site, monkeypatch, tmp_path):
    from app import swa
    from app.config import settings

    monkeypatch.setattr(swa, "SEARCH_URL", site.replace("index.html", "select-depart.html"))
    monkeypatch.setattr(settings, "book_url", site.replace("index.html", "home-menu.html"))  # no full form there
    monkeypatch.setattr(settings, "form_share", 1.0)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    with swa.BrowserSearcher(profile_key="t-noform", human=False) as b:
        b._warmed = True
        b.page.goto(site)
        _shopping_route(b, {("USD", "2027-01-02"): "150.00"})
        got = b.search("SJO", "JAX", "2027-01-02", 1, "USD")
        works = b._form_works
    assert next(iter(got.values()))["fare"][0] == 150.0 and works is False


def test_points_calendar_opened_from_the_form(site, monkeypatch, tmp_path):
    from app import swa
    from app.config import settings

    monkeypatch.setattr(settings, "book_url", site.replace("index.html", "book.html"))
    monkeypatch.setattr(settings, "calendar_url", site.replace("index.html", "calendar.html"))
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    # form_share is 0 in tests: points calendars use the form anyway (their address is rejected)
    with swa.BrowserSearcher(profile_key="t-form-cal", human=False) as b:
        b._warmed = True
        days = b.calendar("LIR", "HOU", "2026-11-09", 1, "POINTS")
        url = b.page.url
    assert days == {"2026-11-09": 38000.0, "2026-11-10": 19500.0, "2026-11-11": None}
    assert "calendar.html" in url and "fareType=POINTS" in url and b._form_works is True



@pytest.mark.parametrize("human", [False, True])
def test_other_currency_by_the_shop_in_switch(site, monkeypatch, tmp_path, human):
    import json

    from app import swa
    from app.config import settings
    from tests.conftest import detail, payload

    monkeypatch.setattr(swa, "SEARCH_URL", site.replace("index.html", "select-depart.html"))
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    monkeypatch.setattr(settings, "form_share", 0.0)
    loads, asked = [], []
    with swa.BrowserSearcher(profile_key=f"t-switch-{human}", human=human) as b:
        b._warmed = True
        if human:
            b.human.speed = 0.15

        def shopping(route):
            body = json.loads(route.request.post_data)
            asked.append(body["fareType"])
            price = "12,000" if body["fareType"] == "POINTS" else "150.00"
            route.fulfill(status=200, content_type="application/json",
                          body=json.dumps(payload(detail(price, "5.60"))))
        b.page.route("**/air-booking/page/air/booking/shopping", shopping)
        b.page.on("load", lambda pg: loads.append(pg.url))
        cash = b.search("SJO", "JAX", "2027-01-02", 1, "USD")
        pts = b.search("SJO", "JAX", "2027-01-02", 1, "POINTS")      # Shop in: Dollars -> Points
        back = b.search("SJO", "JAX", "2027-01-02", 1, "USD")        # and back
        shown = b.page.input_value("#currency")
    price = lambda r: next(iter(r.values()))["fare"][0]
    assert (price(cash), price(pts), price(back)) == (150.0, 12000, 150.0)
    assert asked == ["USD", "POINTS", "USD"] and len(loads) == 1 and shown == "Dollars"
    assert b._switch_works is True


@pytest.mark.parametrize("human", [False, True])
def test_seat_picker_waits_for_free_seats_then_confirms(site, monkeypatch, tmp_path, human):
    from app import seat_picker, seats, swa
    from app.config import settings

    root = site.replace("/index.html", "")
    monkeypatch.setattr(seat_picker, "MANAGE_URL", root + "/air/manage-reservation/index.html")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    with swa.BrowserSearcher(profile_key=f"t-seat-{human}", human=human) as b:
        if human:
            b.human.speed = 0.15
        b.warm_up = lambda: None
        b.page.goto(root + "/index.html")
        b.page.evaluate("localStorage.clear(); sessionStorage.clear()")
        prefs = {**seats.DEFAULT_PREFS, "position": "window"}
        picker = seat_picker.SeatPicker(b, "ABC123", "Pat", "Lee", prefs, "priority", receipt_email="me@x.com")
        changes, note = picker.run(time.time() + 60, poll=(0.2, 0.3), sleep=time.sleep)
        assert b.page.evaluate("sessionStorage.getItem('seatLoads')") == "2"     # waited for free seats
        assert b.page.evaluate("localStorage.getItem('receipt')") == "me@x.com"  # required receipt email
        assert b.page.evaluate("localStorage.getItem('paid')") == "0.00"
        assert b.page.evaluate("localStorage.getItem('lookup')") == "ABC123|Pat|Lee"
    assert note == "confirmed" and changes == [("11F", "9A (Preferred, Window)")]
    rep = picker.report[0]
    m = list(picker.maps.values())[0]                                   # the flight's map, for the heat map
    assert m["plane"] == "Boeing 737 MAX 8" and m["flight"].startswith("Flight 1 of 1") and len(m["seats"]) > 100
    assert not any("PAT" in json.dumps(x) or "Lee" in json.dumps(x) for x in m["seats"])    # no personal data
    assert rep["current"]["seat"] == "11F" and rep["picked"] == "9A" and rep["options"][0]["seat"] == "9A"


def test_seat_picker_retries_the_seat_link_goes_back_from_an_unfinished_change_and_oks_the_notice(site, monkeypatch, tmp_path):
    from app import seat_picker, seats, swa
    from app.config import settings

    root = site.replace("/index.html", "")
    monkeypatch.setattr(seat_picker, "MANAGE_URL", root + "/air/manage-reservation/index.html")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    with swa.BrowserSearcher(profile_key="t-seat-unfinished", human=False) as b:
        b.warm_up = lambda: None
        b.page.goto(root + "/index.html")
        b.page.evaluate("localStorage.clear(); sessionStorage.clear(); sessionStorage.setItem('seatLoads', '1');"
                        "localStorage.setItem('unfinished', '14A'); localStorage.setItem('checkedin', '1');"
                        "localStorage.setItem('deadclick', '1')")
        prefs = {**seats.DEFAULT_PREFS, "position": "window"}
        picker = seat_picker.SeatPicker(b, "ABC123", "Pat", "Lee", prefs, "priority", receipt_email="me@x.com")
        changes, note = picker.run(time.time() + 30, poll=(0.2, 0.3), sleep=time.sleep)
        assert b.page.evaluate("localStorage.getItem('seat')") == "9A"            # confirmed past the notice
    assert note == "confirmed" and changes == [("11F", "9A (Preferred, Window)")]
    assert picker.recheckin                                                      # told to check in again

def test_seat_picker_never_confirms_a_charge(site, monkeypatch, tmp_path):
    from app import seat_picker, seats, swa
    from app.config import settings

    root = site.replace("/index.html", "")
    monkeypatch.setattr(seat_picker, "MANAGE_URL", root + "/air/manage-reservation/index.html")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(seats, "ranked", lambda smap, *a, **k: [  # pretend a $39 seat looked free
        {**s, "price": 0} for s in smap if s["seat"] == "9A"])
    with swa.BrowserSearcher(profile_key="t-seat-paid", human=False) as b:
        b.warm_up = lambda: None
        b.page.goto(root + "/index.html")
        b.page.evaluate("localStorage.clear(); sessionStorage.clear()")
        picker = seat_picker.SeatPicker(b, "ABC123", "Pat", "Lee", dict(seats.DEFAULT_PREFS), "priority")
        with pytest.raises(seat_picker.NotFree):
            picker.run(time.time() + 5, poll=(0.2, 0.3), sleep=time.sleep)
        assert b.page.evaluate("localStorage.getItem('paid')") is None


def test_trip_page_lookup_reads_the_flights(site, monkeypatch, tmp_path):
    from app import seat_picker, seats, swa
    from app.config import settings

    root = site.replace("/index.html", "")
    monkeypatch.setattr(seat_picker, "MANAGE_URL", root + "/air/manage-reservation/index.html")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    with swa.BrowserSearcher(profile_key="t-trip", human=False) as b:
        picker = seat_picker.SeatPicker(b, "ABC123", "Pat", "Lee", dict(seats.DEFAULT_PREFS), "none")
        picker.open_reservation()
        legs = seat_picker.parse_trip(b.page.inner_text("body"))
    assert legs == [{"leg": "out", "date": "2026-11-14", "time": "13:15", "from": "LIR", "to": "HOU",
                     "flights": "567"}]


def test_checkin_retries_while_too_early_then_reads_the_boarding_group(site, monkeypatch, tmp_path):
    from app import checkin, swa
    from app.config import settings

    root = site.replace("/index.html", "")
    monkeypatch.setattr(checkin, "CHECKIN_URL", root + "/air/check-in/index.html")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    with swa.BrowserSearcher(profile_key="t-checkin", human=False) as b:
        b.warm_up = lambda: None
        b.page.goto(root + "/index.html")
        b.page.evaluate("localStorage.clear(); localStorage.setItem('earlyTries', '1')")
        sleeps = []
        got = checkin.CheckIn(b, "ABC123", "Pat", "Lee").run(time.time() + 60, sleep=sleeps.append)
        assert b.page.evaluate("localStorage.getItem('checkin')") == "ABC123|Pat|Lee"
        assert b.page.evaluate("localStorage.getItem('checkedIn')") == "1"
        assert b.page.evaluate("localStorage.getItem('paid')") is None          # never buys EarlyBird
    assert len(sleeps) == 1 and got == (["Group 3"], ["14A"])


def _app_page(client, p, path):
    """A page of the app in a real browser, served through the test client (headers and CSP included)."""
    kw = {"channel": "chrome"} if shutil.which("google-chrome") or shutil.which("google-chrome-stable") else {}
    b = p.chromium.launch(**kw)
    pg = b.new_page(viewport={"width": 1200, "height": 2200})
    errors, posts = [], []
    pg.on("console", lambda m: m.type == "error" and errors.append(m.text))

    def serve(route):
        from urllib.parse import urlsplit
        u = urlsplit(route.request.url)
        path = u.path + (f"?{u.query}" if u.query else "")
        if route.request.method == "POST":
            posts.append(path)
            r = client.post(path, content=route.request.post_data_buffer,
                            headers={"content-type": route.request.headers.get("content-type", "")})
        else:
            r = client.get(path)
        route.fulfill(status=r.status_code, headers=dict(r.headers), body=r.content)
    pg.route("http://app.test/**", serve)
    pg.goto("http://app.test" + path)
    return b, pg, errors, posts


def test_seat_heat_map_matches_the_server_ranking_and_follows_the_priorities(client):
    from playwright.sync_api import sync_playwright

    from app import seats
    from tests.test_web import admin_client
    admin_client(client)
    with sync_playwright() as p:
        b, pg, errors, _ = _app_page(client, p, "/watches/new?kind=seats")
        pg.evaluate("localStorage.clear()")
        pg.wait_for_selector(".heat-seat", state="attached")
        assert not [e for e in errors if "Content Security Policy" in e], errors

        def state():
            return {e["seat"]: e for e in pg.eval_on_selector_all(
                ".heat-seat", "els => els.map(e => ({seat: e.dataset.seat, fit: +e.dataset.fit, pr: e.dataset.priority}))")}

        def check(prefs, plane):
            got = state()
            for s in seats.example_maps()[plane]:
                s = {**s, "features": set(s["features"])}
                pr = seats.priority(s, prefs)[0]
                assert got[s["seat"]]["pr"] == ("" if pr is None else str(pr)), s["seat"]
                assert abs(got[s["seat"]]["fit"] - seats.fit(s, prefs)) < 0.06, s["seat"]
            pick = seats.choose([{**s, "features": set(s["features"])} for s in seats.example_maps()[plane]], prefs)
            assert pg.eval_on_selector_all(".heat-best", "els => els.map(e => e.dataset.seat)") == [pick["seat"]]
        check(seats.normalize({}), "Boeing 737 MAX 8")
        pg.select_option("#heat-plane", "Boeing 737-700")
        check(seats.normalize({}), "Boeing 737-700")
        pg.select_option("[name=prio_extra_window]", "")                     # change priorities: map redraws
        pg.select_option("[name=prio_middle]", "")
        pg.select_option("#heat-plane", "Boeing 737 MAX 8")
        prefs = seats.normalize({"priorities": {**seats.DEFAULT_PRIORITIES, "extra_window": None, "middle": None}})
        check(prefs, "Boeing 737 MAX 8")
        assert state()["2B"]["pr"] == ""                                         # middle is Off now
        pg.focus('.heat-seat[data-seat="16A"]')                                 # tooltip: priority + category
        tip = pg.locator("#heat-tip")
        assert tip.is_visible() and "Seat 16A: Priority 1 · Exit-row window, no seat in front" in tip.inner_text()
        bg = pg.eval_on_selector('.heat-seat[data-seat="16A"]', "e => e.style.backgroundColor")
        r, g, bl = map(int, bg[4:-1].split(","))
        assert abs(r - 48) <= 2 and abs(g - 76) <= 2 and abs(bl - 178) <= 2, bg  # #304CB2 at priority 1
        b.close()


def test_priorities_ui_reorders_restores_and_autosaves(client):
    from playwright.sync_api import expect, sync_playwright

    from app import db, seats
    from tests.test_seats import _seat_watch
    from tests.conftest import future
    wid, _ = _seat_watch(client, future(10))
    with sync_playwright() as p:
        b, pg, errors, posts = _app_page(client, p, f"/watches/{wid}/edit")
        order = lambda: pg.eval_on_selector_all("#prio-list > li", "els => els.map(e => e.dataset.key)")  # noqa: E731
        assert order() == list(seats.CATEGORIES)
        pg.click('#prio-list li[data-key="std_window"] [data-move="-1"]')          # ↑: renumbers in order
        assert order().index("std_window") == 6
        assert pg.input_value("[name=prio_std_window]") == "7" and pg.input_value("[name=prio_bulkhead_aisle]") == "8"
        pg.select_option("[name=prio_middle]", "1")                                 # select: row moves up
        assert order().index("middle") <= 1
        expect(pg.locator("#prio-saved")).to_have_text("Saved")
        saved = seats.prefs_of(db.one("SELECT * FROM watches WHERE id=?", (wid,)))
        assert saved["priorities"]["middle"] == 1 and saved["priorities"]["std_window"] == 7
        assert any(x.endswith("/seat-prefs") for x in posts)
        pg.click("#prio-defaults")
        assert order() == list(seats.CATEGORIES) and pg.input_value("[name=prio_middle]") == "10"
        expect(pg.locator("#prio-saved")).to_have_text("Saved")
        assert seats.prefs_of(db.one("SELECT * FROM watches WHERE id=?", (wid,)))["priorities"] == seats.DEFAULT_PRIORITIES
        assert not errors, errors
        b.close()


def test_priorities_drag_and_new_watch_draft(client):
    from playwright.sync_api import expect, sync_playwright

    from tests.test_web import admin_client
    admin_client(client)
    with sync_playwright() as p:
        b, pg, errors, _ = _app_page(client, p, "/watches/new?kind=seats")
        pg.evaluate("localStorage.clear()")
        pg.reload()
        order = lambda: pg.eval_on_selector_all("#prio-list > li", "els => els.map(e => e.dataset.key)")  # noqa: E731
        pg.locator("#prio-list").scroll_into_view_if_needed()
        pg.drag_and_drop('#prio-list li[data-key="middle"] .prio-handle', '#prio-list li[data-key="exit_window_open"] .prio-handle')
        assert order()[0] == "middle" and pg.input_value("[name=prio_middle]") == "1"
        expect(pg.locator("#prio-saved")).to_contain_text("Draft")
        pg.reload()                                                            # a new watch: the draft comes back
        expect(pg.locator("#prio-saved")).to_contain_text("Restored")
        assert pg.input_value("[name=prio_middle]") == "1" and order()[0] == "middle"
        assert not errors, errors
        b.close()



def test_heat_map_marks_your_current_seat(client):
    import json as _json

    from playwright.sync_api import sync_playwright

    from app import db
    from tests.conftest import future
    from tests.test_seats import _seat_watch
    wid, _ = _seat_watch(client, future(10))
    now = {"passenger": "Pat L.", "seat": {"seat": "7A", "describe": "7A", "price": 0, "score": 50, "priority": 6}}
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET seats_now=? WHERE watch_id=?", (_json.dumps([now]), wid))
    with sync_playwright() as p:
        b, pg, errors, _ = _app_page(client, p, f"/watches/{wid}/edit")
        pg.wait_for_selector(".heat-seat", state="attached")
        assert pg.eval_on_selector_all(".heat-mine", "els => els.map(e => e.dataset.seat)") == ["7A"]
        pg.focus('.heat-seat[data-seat="7A"]')
        assert "your seat (outbound)" in pg.inner_text("#heat-tip")
        real = [{"flight": "Flight 1 of 1 LIR to HOU", "plane": "Boeing 737 MAX 8", "seats": [
            {**s, "selected": s["seat"] == "11F"} for s in seats_example()]}]
        db.save_seat_maps(wid, real)
        pg.reload()
        pg.wait_for_selector(".heat-seat", state="attached")
        assert pg.eval_on_selector_all(".heat-mine", "els => els.map(e => e.dataset.seat)") == ["11F"]   # the real map says
        assert "faded: taken" in pg.inner_text(".heat-legend")
        db.save_seat_maps(wid, [{"flight": "Flight 1 of 1 HOU to LIR", "plane": "Boeing 737-700",
                                 "seats": seats_700()}])
        pg.reload()
        pg.select_option("#heat-plane", label=next(t for t in pg.eval_on_selector_all(
            "#heat-plane option", "els => els.map(e => e.textContent)") if "HOU to LIR" in t))
        rows = pg.eval_on_selector_all(".heat-row:not(.heat-cols) .heat-num:first-child", "els => els.map(e => e.textContent)")
        assert "10" not in rows and "14" in rows and len(rows) == 23                              # no empty rows
        assert not errors, errors
        b.close()


def seats_example():
    from app import seats
    return seats.example_maps()["Boeing 737 MAX 8"]



def test_form_remembering_our_departure_in_arrive_is_filled_arrive_first(site, monkeypatch, tmp_path):
    """Southwest's form keeps the last search: with Arrive = LIR, typing LIR into Depart gives
    'Invalid route with departure airport' and no suggestion (the warning seen on Nov 20)."""
    from app import swa
    from app.config import settings

    monkeypatch.setattr(swa, "SEARCH_URL", site.replace("index.html", "select-depart.html"))
    monkeypatch.setattr(settings, "home_url", site.replace("index.html", "home-menu.html"))
    monkeypatch.setattr(settings, "book_url", site.replace("index.html", "book.html"))
    monkeypatch.setattr(settings, "form_share", 1.0)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    with swa.BrowserSearcher(profile_key="t-form-prefill", human=False) as b:
        b._warmed = True
        _shopping_route(b, {("POINTS", "2027-01-02"): "12,000"})
        b.page.goto(settings.home_url)
        b.page.evaluate("localStorage.setItem('prefillOrigin', 'HOU'); localStorage.setItem('prefillDest', 'SJO')")
        got = b.search("SJO", "JAX", "2027-01-02", 1, "POINTS")
        url = b.page.url
    assert got and b._form_works is True
    assert "originationAirportCode=SJO" in url and "destinationAirportCode=JAX" in url




def test_masked_date_is_typed_without_typos(site, monkeypatch, tmp_path):
    """Dec 3: "the date didn't stick" with 01/2_ for 12/12 in the "__/__" date mask: a typo fixed with
    Backspace ate the mask's slash. The date is typed without typos (digits only if needed)."""
    from app import swa
    from app.config import settings

    monkeypatch.setattr(settings, "book_url", site.replace("index.html", "book.html"))
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    with swa.BrowserSearcher(profile_key="t-date-mask", human=True) as b:
        b.human.sleep, b.human.typo_rate = (lambda s: None), 1.0       # a typo on every key, no waiting
        b.human.pause = lambda *a, **k: None
        monkeypatch.setattr(b, "_beat", lambda *a, **k: None)
        b.page.goto(settings.book_url)
        el = b.page.locator("#departureDate")
        b.human.type(el, "12/12", clear=True)
        broken = el.input_value()
        b._type(el, "12/12", typos=False)
        assert el.input_value() == "12/12" and broken != "12/12"         # typos break the mask; none don't

def test_form_picks_the_route_from_recent_searches(site, monkeypatch, tmp_path):
    """Searching the same route again, a person picks it from "Recent searches" instead of typing it."""
    from app import swa
    from app.config import settings

    monkeypatch.setattr(swa, "SEARCH_URL", site.replace("index.html", "select-depart.html"))
    monkeypatch.setattr(settings, "home_url", site.replace("index.html", "home-menu.html"))
    monkeypatch.setattr(settings, "book_url", site.replace("index.html", "book.html"))
    monkeypatch.setattr(settings, "form_share", 1.0)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    monkeypatch.setattr(swa.BrowserSearcher, "RECENT_SHARE", 1.0)
    with swa.BrowserSearcher(profile_key="t-form-recent", human=False) as b:
        b._warmed = True
        _shopping_route(b, {("POINTS", "2027-01-02"): "12,000", ("POINTS", "2027-01-09"): "13,000"})
        b.page.goto(settings.home_url)
        b.page.evaluate("""localStorage.setItem('recent', JSON.stringify([
            {o: 'SJO', d: 'JAX', date: '2027-01-02', ret: '2027-01-20'},
            {o: 'LIR', d: 'HOU', date: '2027-01-02'}, {o: 'SJO', d: 'JAX', date: '2027-01-09'},
            {o: 'SJO', d: 'JAX', date: '2027-01-02'}]))""")
        typed = []
        real = b._type
        monkeypatch.setattr(b, "_type", lambda el, text: typed.append(text) or real(el, text))
        got = b.search("SJO", "JAX", "2027-01-02", 1, "POINTS")
        used = b.page.evaluate("localStorage.getItem('usedRecent')")
        url = b.page.url
    assert got and used == "1" and "originationAirportCode=SJO" in url and "departureDate=2027-01-02" in url
    assert not [x for x in typed if x in ("SJO", "JAX") or "San Jose" in x or "Jacksonville" in x]   # not typed
    assert "01/02" not in typed                                     # the same-day entry filled the date too

def test_form_remembering_the_reverse_route_is_swapped_first(site, monkeypatch, tmp_path):
    """The last search was the other way round (JAX → SJO when we want SJO → JAX): each field leaves the
    other's airport out of its suggestions, so neither order works ("no suggestion for DAL", Nov 27).
    A person presses the ⇄ button."""
    from app import swa
    from app.config import settings

    monkeypatch.setattr(swa, "SEARCH_URL", site.replace("index.html", "select-depart.html"))
    monkeypatch.setattr(settings, "home_url", site.replace("index.html", "home-menu.html"))
    monkeypatch.setattr(settings, "book_url", site.replace("index.html", "book.html"))
    monkeypatch.setattr(settings, "form_share", 1.0)
    monkeypatch.setattr(settings, "debug_dir", tmp_path / "debug")
    with swa.BrowserSearcher(profile_key="t-form-swap", human=False) as b:
        b._warmed = True
        _shopping_route(b, {("POINTS", "2027-01-02"): "12,000"})
        b.page.goto(settings.home_url)
        b.page.evaluate("localStorage.setItem('prefillOrigin', 'JAX'); localStorage.setItem('prefillDest', 'SJO')")
        got = b.search("SJO", "JAX", "2027-01-02", 1, "POINTS")
        url = b.page.url
    assert got and b._form_works is True
    assert "originationAirportCode=SJO" in url and "destinationAirportCode=JAX" in url


def seats_700():
    from app import seats
    return seats.example_maps()["Boeing 737-700"]


def test_seat_confirm_blocked_by_the_page_says_why(site, monkeypatch, tmp_path):
    from app import seat_picker, swa
    from app.config import settings

    root = site.replace("/index.html", "")
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(seat_picker, "CONFIRM_WAIT", (1500, 500))
    with swa.BrowserSearcher(profile_key="t-seat-err", human=False) as b:
        b.page.goto(root + "/air/seat/purchase.html?seat=9A&due=0.00")
        picker = seat_picker.SeatPicker(b, "ABC123", "Pat", "Lee", {}, "none")
        with pytest.raises(RuntimeError, match="needs an email"):
            picker._fill_receipt()                                  # no email to give
        with pytest.raises(RuntimeError, match="Enter email address"):
            picker._confirm(b.page.locator(seat_picker.CONFIRM).first)


def test_human_click_scrolls_a_seat_out_from_under_a_sticky_bar(monkeypatch, tmp_path):
    """Southwest's bottom bar ("Select new seat to continue") covers the last rows on screen: a click
    there hit the bar, so seat 3F 'didn't stick'."""
    import random

    from app import swa
    from app.config import settings
    from app.human import Human
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    html = """<body style="margin:0;height:3000px">
      <button id="seat" style="position:absolute;top:calc(100vh - 80px);left:200px;width:40px;height:40px"
        onclick="window.hit='seat'">3F</button>
      <div style="position:fixed;bottom:0;left:0;right:0;height:120px;background:#304cb2"
        onclick="window.hit='bar'"></div></body>"""
    with swa.BrowserSearcher(profile_key="t-sticky", human=False) as b:
        b.page.set_content(html)
        h = Human(b.page, rng=random.Random(1), sleep=lambda s: None)
        h.click(b.page.locator("#seat"))
        b.page.wait_for_timeout(300)
        where = b.page.evaluate("[innerWidth, innerHeight, scrollY, document.getElementById('seat').getBoundingClientRect().top]")
        assert b.page.evaluate("window.hit") == "seat", f"window/scroll/seat top: {where}, pointer {h.pos}"


def test_page_structure_leaves_out_open_suggestion_lists(monkeypatch, tmp_path):
    """Nov 29: the airport suggestions (checkboxes named "Miami, FL - MIA" …) were open when the page
    was last read, so their closing looked like a change."""
    from app import swa
    from app.config import settings
    from app.pagewatch import STRUCTURE_JS
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    with swa.BrowserSearcher(profile_key="t-structure", human=False) as b:
        b.page.set_content("""<form><input id="destinationAirportCode" role="combobox" aria-controls="l">
          <ul id="l" role="listbox"><li role="option"><input type="checkbox" name="Miami, FL - MIA"></li></ul>
          <div role="dialog"><input name="promo"></div></form>""")
        got = b.page.evaluate(STRUCTURE_JS)
    assert got == ["form", "input|combobox|destinationAirportCode"]
