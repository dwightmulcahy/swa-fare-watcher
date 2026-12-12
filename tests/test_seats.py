import datetime as dt
import json
from pathlib import Path

from app import seats

LABELS = (Path(__file__).parent / "fake_swa" / "air" / "seat" / "labels.txt").read_text().splitlines()
MAP = [seats.parse_seat(x) for x in LABELS]


def test_parse_real_seat_labels():
    assert all(MAP) and len(MAP) == 112
    s = seats.parse_seat("Seat 5E  $0. (Chargeable, Front cabin, Extra leg room, Middle)")
    assert s["seat"] == "5E" and s["row"] == 5 and s["price"] == 0 and s["available"]
    assert s["type"] == "extra" and "middle" in s["features"] and not s["selected"]
    cur = next(x for x in MAP if x["selected"])
    assert cur["seat"] == "11F" and cur["type"] == "preferred" and not cur["available"]
    assert "window without window view" in cur["features"]
    assert seats.parse_seat("Seat 9A  $49.99. (Chargeable, Preferred, Window)")["price"] == 49.99
    assert seats.parse_seat("Dwight M. Seat: 11F, checked") is None
    assert sum(x["available"] for x in MAP) == 34


def test_choose_by_priorities_and_status():
    cur = next(x for x in MAP if x["selected"])
    prefs = seats.normalize({})
    best = seats.choose(MAP, prefs, "priority")
    assert "middle" not in best["features"] and seats.better(best, cur, prefs)
    assert seats.priority(best, prefs)[0] == min(seats.priority(x, prefs)[0] for x in seats.ranked(MAP, prefs, "priority"))
    assert seats.choose(MAP, prefs, "premier")["type"] != "extra"          # not free for that card
    assert seats.choose(MAP, prefs, "priority", taken={best["seat"]})["seat"] != best["seat"]
    paid = [{**x, "price": 39.0} for x in MAP]
    assert seats.choose(paid, prefs, "priority") is None                    # never anything that costs


def test_exit_window_with_no_seat_in_front():
    import copy
    plane = seats.annotate([x for x in copy.deepcopy(MAP) if x["seat"] not in ("14A", "14F")])  # door space
    open_ = {x["seat"] for x in plane if seats.OPEN_FRONT in x["features"]}
    assert open_ == {"15A", "15F"}                       # not row 1 (nothing ahead) or full rows
    assert not any(seats.OPEN_FRONT in x["features"] for x in seats.annotate(copy.deepcopy(MAP)))
    s15 = next(x for x in plane if x["seat"] == "15A")
    assert "no seat in front" in seats.describe(s15)
    free = [{**x, "available": True, "price": 0} if x["seat"] in ("15A", "2A") else x for x in plane]
    assert seats.choose(free, seats.normalize({}), "priority")["seat"] == "15A"


def test_old_preferences_become_priorities():
    old = {"seat_prefs": json.dumps({"position": "aisle", "order": ["no_middle", "extra_legroom", "seat_type"]})}
    p = seats.prefs_of(old)
    assert p["migrated"] and p["priorities"]["middle"] is None              # "never a middle" kept
    pri = p["priorities"]
    assert pri["extra_aisle"] < pri["extra_window"] < pri["std_aisle"] < pri["std_window"]
    flags = seats.prefs_of({"seat_prefs": json.dumps({"position": "window", "extra_legroom": True, "no_middle": False,
                                                      "exit_row": False})})
    assert flags["migrated"] and flags["priorities"]["middle"] is not None   # wasn't excluded: not switched off
    assert seats.prefs_of({"seat_prefs": None})["priorities"] == seats.DEFAULT_PRIORITIES


def test_ranked_lists_free_seats_best_first():
    prefs = dict(seats.DEFAULT_PREFS)
    r = seats.ranked(MAP, prefs, "priority")
    assert r[0] == seats.choose(MAP, prefs, "priority") and len(r) > 6
    assert all(x["price"] == 0 and x["available"] for x in r)
    keys = [seats.key(x, prefs) for x in r]
    assert keys == sorted(keys)
    assert all(x["type"] != "extra" for x in seats.ranked(MAP, prefs, "premier"))


def test_seat_email_shows_scored_options_even_when_unchanged():
    from app import mailer
    report = [{"flight": "Flight 1 LIR to HOU", "passenger": "Pat Lee",
               "current": {"seat": "1F", "describe": "1F (Extra Legroom, Window)", "price": 0, "score": 69.0},
               "options": [{"seat": "9A", "describe": "9A (Preferred, Window)", "price": 0, "score": 33.0}],
               "picked": None}]
    body = mailer.render_seat_result("Trip: outbound flight", [], "no better free seat was offered", True,
                                     "https://x/", report)
    assert "Pat Lee" in body and "1F (Extra Legroom, Window)" in body and "your seat" in body
    assert "9A (Preferred, Window)" in body and "33.0" in body and "chosen" not in body
    report[0]["picked"] = "9A"
    assert "chosen" in mailer.render_seat_result("T", [], "", True, "https://x/", report)


def test_no_change_when_current_seat_is_as_good():
    prefs = {**seats.DEFAULT_PREFS, "position": "window"}
    great = seats.parse_seat("Seat 1F Selected for passenger number 1 X. $0. (Chargeable, Front cabin, "
                             "Bulkhead seat, Extra leg room, Window) unavailable")
    pick = seats.choose(MAP, prefs, "priority")
    assert not seats.better(pick, great, prefs)
    assert seats.describe(great) == "1F (Extra Legroom, Window, bulkhead)"


def test_opens_48_hours_before_local_departure():
    t = seats.opens_at("2026-11-14", "13:15", "LIR")             # Costa Rica, UTC-6
    assert t == dt.datetime(2026, 11, 12, 19, 15, tzinfo=dt.timezone.utc)
    assert seats.opens_at("2026-11-14", "13:15", "ZZZ") is None
    assert seats.airport_tz("HOU") == "America/Chicago"


def test_seat_watch_form_saves_preferences(client):
    from app import db
    from tests.conftest import future
    from tests.test_web import admin_client
    t = admin_client(client)
    page = client.get("/watches/new?kind=seats").text
    assert 'name="seat_status"' in page and "max_price" not in page and "out_cash" not in page
    data = {"csrf": t, "kind": "seats", "booking_conf": "abc12-3", "booking_first": "Pat", "booking_last": "Lee", "booking_email": "pat@x.com",
            "origin": "LIR", "destination": "HOU", "trip_type": "oneway", "out_date": future(10),
            "out_time": "13:15", "seat_status": "priority", "seat_position": "aisle", "prio_exit_aisle": "1",
            "prio_extra_aisle": "1", "prio_std_aisle": "2", "prio_std_window": "3", "tiebreak_order": "view,legroom",
            "tb_view": "1", "tb_legroom": "1", "seat_explain": "1", "active": "1"}
    loc = client.post("/watches", data=data, follow_redirects=False).headers["location"].split("?")[0]
    w = db.one("SELECT * FROM watches WHERE id=?", (int(loc.rstrip("/").split("/")[-1]),))
    assert (w["kind"], w["seat_auto"], w["booking_conf"], w["seat_status"]) == ("seats", 1, "ABC123", "priority")
    p = json.loads(w["seat_prefs"])
    assert p["priorities"] == {"exit_window_open": None, "exit_window": None, "extra_window": None,
                               "bulkhead_window": None, "exit_aisle": 1, "extra_aisle": 1, "bulkhead_aisle": None,
                               "std_window": 3, "std_aisle": 2, "middle": None}
    assert p["tiebreak"] == ["view", "legroom"] and p["explain"] and not p["fallback"] and p["version"] == 2
    b = json.loads(w["booked"])[0]
    assert b["time"] == "13:15" and b["from"] == "LIR"
    edit = client.get(loc + "/edit").text
    assert 'value="ABC123"' in edit and 'value="priority" selected' in edit
    assert edit.index('name="prio_exit_aisle"') < edit.index('name="prio_std_aisle"') < edit.index('name="prio_std_window"')
    assert edit.index('name="prio_std_window"') < edit.index('name="prio_middle"')        # off ones last
    assert "departure time" in client.post("/watches", data={**data, "out_time": ""}).text
    assert "confirmation number" in client.post("/watches", data={**data, "booking_conf": ""}).text


def _seat_watch(client, date, time_="13:15", origin="LIR", status="premier"):
    from app import db
    from tests.test_web import admin_client
    t = admin_client(client)
    data = {"csrf": t, "kind": "seats", "booking_conf": "ABC123", "booking_first": "Pat", "booking_last": "Lee", "booking_email": "pat@x.com",
            "origin": origin, "destination": "HOU", "trip_type": "oneway", "out_date": date, "out_time": time_,
            "seat_status": status, "seat_position": "window", "active": "1"}
    loc = client.post("/watches", data=data, follow_redirects=False).headers["location"].split("?")[0]
    with db.tx() as con:
        con.execute("UPDATE users SET email='pat@example.com' WHERE username='admin'")
    return int(loc.rstrip("/").split("/")[-1]), db


def test_saving_a_watch_schedules_seat_selection(client):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    jobs = db.query("SELECT * FROM seat_jobs WHERE watch_id=?", (wid,))
    assert len(jobs) == 1 and jobs[0]["status"] == "pending" and jobs[0]["leg"] == "out"
    want = seats.opens_at(future(10), "13:15", "LIR").isoformat(timespec="seconds")
    assert jobs[0]["opens_at"] == want
    assert "Seat selection" in client.get(f"/watches/{wid}").text and "scheduled" in client.get(f"/watches/{wid}").text
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET status='done' WHERE watch_id=?", (wid,))
    db.sync_seat_jobs(wid)                                   # a job already run isn't planned again
    assert [j["status"] for j in db.query("SELECT status FROM seat_jobs WHERE watch_id=?", (wid,))] == ["done"]


def test_seat_job_runs_when_due_and_emails(client, worker, sent):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    now = seats.opens_at(future(10), "13:15", "LIR")
    assert worker.due_seat_jobs(now - dt.timedelta(minutes=10)) == []
    job = worker.due_seat_jobs(now - dt.timedelta(minutes=2))[0]

    class Browser:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        human, page, humanize = None, None, False

    class Picker:
        def __init__(self, b, conf, first, last, prefs, status, user_id=None, window=True, receipt_email=None, hold=False):
            assert (conf, first, last, status, window) == ("ABC123", "Pat", "Lee", "premier", True)
            assert receipt_email                                     # the review page requires one
        report = [{"flight": "", "passenger": "Pat Lee", "current": None, "picked": "9A",
                   "options": [{"seat": "9A", "describe": "9A (Preferred, Window)", "price": 0, "score": 21.0}]}]
        def run(self, until, sleep=None, **kw):
            return [("11F", "9A (Preferred, Window)")], "confirmed"
    import app.seat_picker as sp
    real = sp.SeatPicker
    sp.SeatPicker = Picker
    try:
        status, changes, note = worker.run_seat_job(dict(job), picker_factory=Browser)
    finally:
        sp.SeatPicker = real
    assert status == "watching" and changes[0][1].startswith("9A")        # 21/100: keeps looking
    j = db.one("SELECT * FROM seat_jobs WHERE id=?", (job["id"],))
    assert j["status"] == "watching" and j["visits"] == 1 and json.loads(j["log"]) == [["11F", "9A (Preferred, Window)"]]
    assert "Seat selected" in sent[-1][1] and "9A (Preferred, Window)" in sent[-1][2]
    assert "21.0" in sent[-1][2] and "chosen" in sent[-1][2] and "Checking again" in sent[-1][2]
    assert "confirmationNumber=ABC123&amp;passengerFirstName=Pat&amp;passengerLastName=Lee" in sent[-1][2]


def test_seat_change_that_undoes_check_in_checks_in_again(client, worker, sent, monkeypatch):
    from app import checkin
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    job = worker.due_seat_jobs(seats.opens_at(future(10), "13:15", "LIR"))[0]

    class Browser:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        human, page, humanize = None, None, False

    class Picker:
        def __init__(self, *a, **k): self.recheckin = False
        report = []
        def run(self, until, sleep=None, **kw):
            self.recheckin = True                               # "You must check in again" was shown
            return [("11F", "9A (Preferred, Window)")], "confirmed"

    class CheckIn:
        def __init__(self, browser, conf, first, last, user_id=None): pass
        def run(self, until, sleep=None): return ["A23"], ["9A"]
    monkeypatch.setattr(checkin, "CheckIn", CheckIn)
    import app.seat_picker as sp
    monkeypatch.setattr(sp, "SeatPicker", Picker)
    status, changes, note = worker.run_seat_job(dict(job), picker_factory=Browser)
    assert "checks in again" in note
    cj = db.one("SELECT * FROM checkin_jobs WHERE watch_id=? AND leg=?", (wid, job["leg"]))
    assert cj["status"] == "done" and "A23" in cj["note"]
    assert any("SWA checked in" in m[1] for m in sent)

def test_seat_job_that_would_charge_reports_and_changes_nothing(client, worker, sent):
    import app.seat_picker as sp
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    job = db.query("SELECT j.*, w.user_id FROM seat_jobs j JOIN watches w ON w.id=j.watch_id")[0]

    class Browser:
        def __enter__(self): return self
        def __exit__(self, *a): pass

    class Picker:
        def __init__(self, *a, **k): pass
        def run(self, *a, **k): raise sp.NotFree("the review page shows amount due 39.00")
    real, sp.SeatPicker = sp.SeatPicker, Picker
    try:
        status, _, note = worker.run_seat_job(dict(job), picker_factory=Browser)
    finally:
        sp.SeatPicker = real
    assert status == "failed" and "before paying anything" in note and "needs you" in sent[-1][1]


def test_new_watch_starts_with_a_choice_of_kind(client):
    from tests.test_web import admin_client
    admin_client(client)
    page = client.get("/watches/new").text
    for k in ("fare", "rebook", "seats"):
        assert f'href="/watches/new?kind={k}"' in page


def test_seat_watches_dont_search_or_count_against_limits(client, worker):
    from tests.conftest import FakeSearcher, future
    wid, db = _seat_watch(client, future(10))
    uid = db.one("SELECT user_id FROM watches WHERE id=?", (wid,))["user_id"]
    assert worker.run_user(uid) == {"skipped": "no active watches"}
    assert FakeSearcher.calls == [] and uid not in [u for u in worker.eligible_users()]


def test_old_booked_fares_become_rebook_watches():
    from app import db
    from tests.test_worker import make_user, make_watch
    uid = make_user()
    make_watch(uid, name="Trip", booked=json.dumps([{"leg": "out", "date": "2027-02-01", "cash": 200,
                                                           "points": None, "flights": "9"}]))
    with db.tx() as con:
        con.execute("DELETE FROM app_state WHERE key='kinds_split'")
    db.init()
    rows = db.query("SELECT * FROM watches WHERE user_id=? ORDER BY id", (uid,))
    assert [r["kind"] for r in rows] == ["fare", "rebook"] and rows[0]["booked"] is None
    assert rows[1]["name"] == "Trip (booked)" and json.loads(rows[1]["booked"])[0]["cash"] == 200
    db.init()                                   # only once
    assert len(db.query("SELECT * FROM watches WHERE user_id=?", (uid,))) == 2


def test_pages_render_for_each_kind(client):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    page = client.get(f"/watches/{wid}").text
    assert "Conf. ABC123" in page and "Search now" in page and "Seat selection" in page
    dash = client.get("/").text
    assert "kind-seats" in dash and "Scheduled" in dash


TRIP = """Departing
Sat, November 14, 2026
Flight
WN567
Boeing 737-800 (subject to change)
Departs
Liberia (Guanacaste)
1:15
PM
Liberia (Guanacaste), Costa Rica - LIR
On Time
Arrives
Houston
4:45
PM
Houston (Hobby), TX - HOU
Seat Assignments
Returning
Sat, November 21, 2026
Flight
WN1203
Departs
Houston
9:05
AM
Houston (Hobby), TX - HOU
Arrives
Dallas
10:10
AM
Dallas (Love Field), TX - DAL
Flight
WN4972
Departs
Dallas
12:40
PM
Dallas (Love Field), TX - DAL
Arrives
Liberia
4:30
PM
Liberia (Guanacaste), Costa Rica - LIR
"""


def test_parse_trip_page_flights():
    from app.seat_picker import parse_trip
    legs = parse_trip(TRIP)
    assert legs == [
        {"leg": "out", "date": "2026-11-14", "time": "13:15", "from": "LIR", "to": "HOU", "flights": "567"},
        {"leg": "ret", "date": "2026-11-21", "time": "09:05", "from": "HOU", "to": "LIR", "flights": "1203/4972"},
    ]
    assert parse_trip("nothing here") == []
    assert parse_trip("Departing\nSun, November 15, 2026\nDeparts\nX\n12:05\nAM\nX - LIR\nArrives\nY - HOU")[0]["time"] == "00:05"


def test_seat_watch_with_just_the_booking_looks_it_up(client, worker, monkeypatch):
    from app import db
    from tests.test_web import admin_client
    t = admin_client(client)
    started = []
    monkeypatch.setattr(worker, "lookup_booking", lambda wid: started.append(wid))
    data = {"csrf": t, "kind": "seats", "booking_conf": "ABC123", "booking_first": "Pat", "booking_last": "Lee", "booking_email": "pat@x.com",
            "seat_status": "premier", "seat_position": "window", "active": "1"}
    loc = client.post("/watches", data=data, follow_redirects=False).headers["location"].split("?")[0]
    wid = int(loc.rstrip("/").split("/")[-1])
    import time as _t
    for _ in range(50):
        if started:
            break
        _t.sleep(0.02)
    w = db.one("SELECT * FROM watches WHERE id=?", (wid,))
    assert started == [wid] and w["booked"] is None and w["name"] == "Seats ABC123"
    page = client.get(loc).text
    assert "Looking up the booking" in page and "Look up the booking again" in page


def test_lookup_booking_fills_the_watch_and_plans_seats(client, worker):
    from tests.test_web import admin_client
    t = admin_client(client)
    worker.lookup_booking = lambda wid: None          # don't start one from the web request
    data = {"csrf": t, "kind": "seats", "booking_conf": "ABC123", "booking_first": "Pat", "booking_last": "Lee", "booking_email": "pat@x.com",
            "seat_status": "premier", "seat_position": "window", "active": "1"}
    loc = client.post("/watches", data=data, follow_redirects=False).headers["location"].split("?")[0]
    wid = int(loc.rstrip("/").split("/")[-1])
    from app import db
    from app.worker import Worker
    future_trip = TRIP.replace("2026", "2030")

    class Page:
        def inner_text(self, sel): return future_trip

    class Browser:
        humanize, human, page = False, None, Page()
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def warm_up(self): pass
    import app.seat_picker as sp
    real, real_cap = sp.SeatPicker.open_reservation, sp.SeatPicker.capture_maps
    sp.SeatPicker.open_reservation = lambda self: None
    sp.SeatPicker.capture_maps = lambda self: [{"flight": "Flight 1 of 2 LIR to HOU", "plane": "Boeing 737 MAX 8",
                                                "seats": seats.example_maps()["Boeing 737 MAX 8"][:12]}]
    try:
        legs = Worker.lookup_booking(worker, wid, browser_factory=Browser)
    finally:
        sp.SeatPicker.open_reservation, sp.SeatPicker.capture_maps = real, real_cap
    assert [x["leg"] for x in legs] == ["out", "ret"]
    w = db.one("SELECT * FROM watches WHERE id=?", (wid,))
    assert (w["origin"], w["destination"], w["trip_type"]) == ("LIR", "HOU", "roundtrip")
    assert len(db.query("SELECT * FROM seat_jobs WHERE watch_id=?", (wid,))) == 2
    assert w["last_status"] == "Booking read: 2 flight(s)"
    maps = json.loads(w["seat_maps"])                                   # the plane, read at creation
    assert maps[0]["plane"] == "Boeing 737 MAX 8" and maps[0]["read"] and len(maps[0]["seats"]) == 12
    edit = client.get(f"/watches/{wid}/edit").text
    assert "Your flight: Flight 1 of 2 LIR to HOU · Boeing 737 MAX 8" in edit
    db.save_seat_maps(wid, [{"flight": "Flight 1 of 2 LIR to HOU", "plane": "Boeing 737-800", "seats": []}])
    assert [m["plane"] for m in json.loads(db.one("SELECT seat_maps FROM watches WHERE id=?", (wid,))["seat_maps"])] \
        == ["Boeing 737-800"]                                             # merged by flight: the newer one


def test_manage_link_prefills_the_lookup():
    from app import seat_picker
    assert seat_picker.manage_url("ABC123", "Mary Ann", "Lee") == (
        "https://www.southwest.com/air/manage-reservation/index.html"
        "?confirmationNumber=ABC123&passengerFirstName=Mary+Ann&passengerLastName=Lee")
    assert seat_picker.manage_url(None, "Pat", "Lee") == seat_picker.MANAGE_URL


def test_next_seat_check_like_a_person(worker):
    import random
    utc = dt.timezone.utc
    departs = dt.datetime(2026, 11, 20, 18, 0, tzinfo=utc)
    rng = random.Random(1)
    gaps, late = [], []
    for _ in range(200):
        now = departs - dt.timedelta(hours=rng.uniform(13, 47))
        n = worker.next_seat_visit(now, departs, rng)
        local = n.astimezone()
        assert not (local.hour >= 23 or local.hour + local.minute / 60 < 6.5) or n > departs - dt.timedelta(hours=2)
        assert n <= departs - dt.timedelta(hours=1)
        gaps.append((n - now).total_seconds() / 3600)
    worker.SEAT_QUIET = (24, 0)                                # no nights, to compare gaps alone
    for _ in range(200):
        now = departs - dt.timedelta(hours=rng.uniform(3, 11))
        late.append((worker.next_seat_visit(now, departs, rng) - now).total_seconds() / 3600)
    assert min(gaps) >= 2 and max(late) <= 2                   # more often in the last 12 hours
    assert worker.next_seat_visit(departs - dt.timedelta(minutes=80), departs) is None


def _run_visit(worker, job, run, report):
    import app.seat_picker as sp

    class Browser:
        def __enter__(self): return self
        def __exit__(self, *a): pass

    class Picker:
        def __init__(self, *a, **k): self.report = []
        def run(self, until, **k):
            self.report = report
            return run(until)
    real, sp.SeatPicker = sp.SeatPicker, Picker
    try:
        return worker.run_seat_job(dict(job), picker_factory=Browser)
    finally:
        sp.SeatPicker = real


def test_seat_watch_keeps_checking_until_perfect_then_sends_a_summary(client, worker, sent):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    opened = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)).isoformat(timespec="seconds")
    with db.tx() as con:                       # selection opened a minute ago
        con.execute("UPDATE seat_jobs SET opens_at=? WHERE watch_id=?", (opened, wid))
    job = worker.due_seat_jobs()[0]
    meh = [{"current": {"seat": "11F", "describe": "11F", "price": 0, "score": 40.0}, "options": [], "picked": None}]
    untils = []
    status, _, note = _run_visit(worker, job, lambda u: (untils.append(u), ([], "no better"))[1], meh)
    assert status == "watching" and not sent and untils[0] > 0              # first visit waits at the opening
    j = db.one("SELECT j.*, w.user_id FROM seat_jobs j JOIN watches w ON w.id=j.watch_id WHERE j.id=?", (job["id"],))
    assert worker.due_seat_jobs(dt.datetime.fromisoformat(j["next_at"]) - dt.timedelta(minutes=1)) == []
    assert worker.due_seat_jobs(dt.datetime.fromisoformat(j["next_at"]))[0]["id"] == job["id"]
    best = [{"current": meh[0]["current"], "picked": "1F",
             "options": [{"seat": "1F", "describe": "1F (Extra Legroom, Window)", "price": 0, "score": 100.0,
                          "priority": 1, "label": "Priority 1: Extra-legroom window"}]}]
    status, _, note = _run_visit(worker, j, lambda u: (untils.append(u), ([("11F", "1F (Extra Legroom, Window)")],
                                                                          "confirmed"))[1], best)
    assert untils[1] == 0                                                   # later visits look once
    assert status == "holding" and "top priority" in note and "once a day" in note and len(sent) == 1
    assert "Top seat reached" in sent[-1][1] and "1F (Extra Legroom, Window)" in sent[-1][2]
    j = db.one("SELECT j.*, w.user_id FROM seat_jobs j JOIN watches w ON w.id=j.watch_id WHERE j.id=?", (job["id"],))
    gap = dt.datetime.fromisoformat(j["next_at"]) - dt.datetime.now(dt.timezone.utc)
    assert j["held"] == 1 and dt.timedelta(hours=19) < gap < dt.timedelta(hours=29)          # about daily
    # the daily check: still held -> quiet; seat lost -> looking again, with an email
    top = {**best[0]["options"][0]}
    status, _, _ = _run_visit(worker, j, lambda u: ([], "no better"), [{"current": top, "options": [], "picked": None}])
    assert status == "holding" and len(sent) == 1
    j = db.one("SELECT j.*, w.user_id FROM seat_jobs j JOIN watches w ON w.id=j.watch_id WHERE j.id=?", (job["id"],))
    status, _, note = _run_visit(worker, j, lambda u: ([], "no better"), meh)
    assert status == "watching" and "lost" in note and "looking again" in sent[-1][1]
    assert db.one("SELECT held FROM seat_jobs WHERE id=?", (job["id"],))["held"] == 0


def test_seat_watch_gives_up_after_repeated_failures(client, worker, sent):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    job = worker.due_seat_jobs(seats.opens_at(future(10), "13:15", "LIR"))[0]

    def boom(u):
        raise RuntimeError("page changed")
    q = "SELECT j.*, w.user_id FROM seat_jobs j JOIN watches w ON w.id=j.watch_id WHERE j.id=?"
    for want in ("watching", "watching", "failed"):
        status, _, note = _run_visit(worker, db.one(q, (job["id"],)), boom, [])
        assert status == want
    assert "3 times in a row" in note and len(sent) == 1 and "needs you" in sent[-1][1]


def test_watch_page_shows_the_next_seat_check(client):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    opens = seats.opens_at(future(10), "13:15", "LIR")
    page = client.get(f"/watches/{wid}").text
    assert "Next check" in page and "seat selection opens" in page
    assert (opens - dt.timedelta(seconds=150)).astimezone().strftime("%a %b %-d, %H:%M") in page
    nxt = dt.datetime(2030, 1, 2, 15, 40, tzinfo=dt.timezone.utc)
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET status='watching', next_at=? WHERE watch_id=?", (nxt.isoformat(), wid))
    page = client.get(f"/watches/{wid}").text
    assert nxt.astimezone().strftime("%a %b %-d, %H:%M") in page and "checking for a better seat" in page
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET status='done', next_at=NULL WHERE watch_id=?", (wid,))
    assert "Nothing scheduled" in client.get(f"/watches/{wid}").text
    with db.tx() as con:
        con.execute("UPDATE watches SET active=0 WHERE id=?", (wid,))
    assert "Turn the watch back on" in client.get(f"/watches/{wid}").text


def test_restart_puts_interrupted_seat_checks_back_in_line(client, worker):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    opens = seats.opens_at(future(10), "13:15", "LIR")
    job = worker.due_seat_jobs(opens)[0]
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET status='running' WHERE id=?", (job["id"],))
    worker.close_interrupted_runs()
    assert worker.due_seat_jobs(opens)[0]["id"] == job["id"]                  # pending again
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET status='running', visits=2 WHERE id=?", (job["id"],))
    worker.close_interrupted_runs()
    j = db.one("SELECT * FROM seat_jobs WHERE id=?", (job["id"],))
    assert j["status"] == "watching" and worker.due_seat_jobs(dt.datetime.now(dt.timezone.utc))
    old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=47.5)).isoformat(timespec="seconds")
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET status='running', opens_at=? WHERE id=?", (old, job["id"]))
    worker.close_interrupted_runs()
    assert db.one("SELECT status FROM seat_jobs WHERE id=?", (job["id"],))["status"] == "failed"



def test_status_decides_what_is_free_when():
    assert seats.allowed("a_list_preferred", window=False) == {"extra", "preferred", "standard"}
    assert seats.allowed("a_list", window=False) == {"preferred", "standard"}
    assert seats.allowed("a_list") == {"extra", "preferred", "standard"}
    assert seats.allowed("plus") == {"standard"} and seats.allowed("plus", window=False) == set()
    assert seats.allowed("plus_premier") == {"preferred", "standard"}          # old setting = Premier
    assert seats.free_early("a_list_preferred") and not seats.window_gain("a_list_preferred")
    assert seats.free_early("a_list") and seats.window_gain("a_list") == {"extra"}
    assert not seats.free_early("premier") and not seats.free_early("none")
    legroom = seats.normalize({"priorities": {"extra_window": 1, "extra_aisle": 1, "middle": 1, "std_window": 2,
                                              "std_aisle": 2}, "tiebreak": ["legroom"]})
    early = seats.choose(MAP, legroom, "a_list", window=False)
    assert early["type"] != "extra" and seats.choose(MAP, legroom, "a_list")["type"] == "extra"


def test_a_list_preferred_watch_checks_right_away_and_about_daily(client, worker):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(20), status="a_list_preferred")
    now = dt.datetime.now(dt.timezone.utc)
    j = db.one("SELECT * FROM seat_jobs WHERE watch_id=?", (wid,))
    assert j["status"] == "watching" and worker.due_seat_jobs(now + dt.timedelta(seconds=5))
    meh = [{"current": {"seat": "11F", "describe": "11F", "price": 0, "score": 40.0}, "options": [], "picked": None}]
    untils, windows = [], []
    import app.seat_picker as sp
    real = sp.SeatPicker

    class Picker:
        def __init__(self, *a, window=True, **k):
            windows.append(window)
            self.report = meh
        def run(self, until, **k):
            untils.append(until)
            return [], "no better"

    class Browser:
        def __enter__(self): return self
        def __exit__(self, *a): pass
    sp.SeatPicker = Picker
    try:
        job = db.one("SELECT j.*, w.user_id FROM seat_jobs j JOIN watches w ON w.id=j.watch_id WHERE j.id=?", (j["id"],))
        status, _, note = worker.run_seat_job(dict(job), picker_factory=Browser)
    finally:
        sp.SeatPicker = real
    assert status == "watching" and untils == [0] and windows == [False]        # one look, booking seats
    nxt = dt.datetime.fromisoformat(db.one("SELECT next_at FROM seat_jobs WHERE id=?", (j["id"],))["next_at"])
    assert nxt - now >= dt.timedelta(hours=15)                                   # about a day later


def test_a_list_never_skips_the_48_hour_opening(worker):
    import random
    departs = dt.datetime(2027, 1, 10, 18, 0, tzinfo=dt.timezone.utc)
    opens = departs - dt.timedelta(hours=48, seconds=worker.SEAT_EARLY)
    now = opens - dt.timedelta(hours=10)
    assert worker.next_seat_visit(now, departs, random.Random(3), gain=True) == opens
    assert worker.next_seat_visit(now, departs, random.Random(3), gain=False) != opens



def test_international_flights_stop_earlier(worker):
    import random
    assert seats.international("LIR", "HOU") and not seats.international("AUS", "SJU")
    departs = dt.datetime(2027, 1, 10, 18, 0, tzinfo=dt.timezone.utc)
    now = departs - dt.timedelta(hours=3)
    worker.SEAT_QUIET = (24, 0)
    for seed in range(30):
        n = worker.next_seat_visit(now, departs, random.Random(seed), stop_before=worker.SEAT_STOP_BEFORE_INTL)
        assert n is None or departs - n > dt.timedelta(minutes=90)



def test_restart_replans_waiting_seat_jobs_for_new_rules(client, worker):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(20))
    with db.tx() as con:
        con.execute("UPDATE watches SET seat_status='a_list_preferred' WHERE id=?", (wid,))
    assert db.one("SELECT status FROM seat_jobs WHERE watch_id=?", (wid,))["status"] == "pending"
    worker.close_interrupted_runs()
    assert db.one("SELECT status FROM seat_jobs WHERE watch_id=?", (wid,))["status"] == "watching"



def test_broken_seat_check_retries_soon_and_right_after_a_restart(client, worker):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(20), status="a_list_preferred")
    j = db.one("SELECT j.*, w.user_id FROM seat_jobs j JOIN watches w ON w.id=j.watch_id WHERE w.id=?", (wid,))

    def boom(u):
        raise RuntimeError("seat 3A didn't stick (shows 7A)")
    now = dt.datetime.now(dt.timezone.utc)
    status, _, _ = _run_visit(worker, j, boom, [])
    nxt = dt.datetime.fromisoformat(db.one("SELECT next_at FROM seat_jobs WHERE id=?", (j["id"],))["next_at"])
    assert status == "watching" and nxt - now <= dt.timedelta(minutes=41)
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET next_at='2099-01-01T00:00:00+00:00' WHERE id=?", (j["id"],))
    worker.close_interrupted_runs()
    assert worker.due_seat_jobs(dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=5))


def test_watch_page_shows_the_current_seat_and_score(client, worker, sent):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(20), status="a_list_preferred")
    j = db.one("SELECT j.*, w.user_id FROM seat_jobs j JOIN watches w ON w.id=j.watch_id WHERE w.id=?", (wid,))
    rep = [{"flight": "", "passenger": "Dwight M.", "picked": None,
            "current": {"seat": "7A", "describe": "7A (Preferred, Window)", "price": 0, "score": 62.4},
            "options": [{"seat": "9F", "describe": "9F (Preferred, Window)", "price": 0, "score": 60.0}]}]
    _run_visit(worker, j, lambda u: ([], "no better"), rep)
    page = client.get(f"/watches/{wid}").text
    assert "7A (Preferred, Window)" in page and "score 62" in page and "9F (Preferred, Window)" in page
    rep2 = [{**rep[0], "picked": "3A", "options": [{"seat": "3A", "describe": "3A (Extra Legroom, Window)",
                                                     "price": 0, "score": 100.0}]}]
    j = db.one("SELECT j.*, w.user_id FROM seat_jobs j JOIN watches w ON w.id=j.watch_id WHERE w.id=?", (wid,))
    _run_visit(worker, j, lambda u: ([("7A", "3A (Extra Legroom, Window)")], "confirmed"), rep2)
    page = client.get(f"/watches/{wid}").text
    assert "<b>3A (Extra Legroom, Window)</b>" in page and "score 100" in page
    assert "3A · score 100" in client.get("/").text                        # and on the dashboard


def test_plane_change_emails_the_owner(client, worker, sent):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(20), status="a_list_preferred")
    w = db.one("SELECT * FROM watches WHERE id=?", (wid,))
    m = {"flight": "Flight 1 of 1 LIR to HOU", "seats": []}
    assert db.save_seat_maps(wid, [{**m, "plane": "Boeing 737-800"}]) == []          # first sighting: no alert
    assert db.save_seat_maps(wid, [{**m, "plane": None}]) == []                      # not named: keeps the last
    assert json.loads(db.one("SELECT seat_maps FROM watches WHERE id=?", (wid,))["seat_maps"])[0]["plane"] \
        == "Boeing 737-800"
    changes = db.save_seat_maps(wid, [{**m, "plane": "Boeing 737 MAX 8"}])
    assert changes == [("Flight 1 of 1 LIR to HOU", "Boeing 737-800", "Boeing 737 MAX 8")]
    worker.plane_changed(w, changes)
    assert "SWA plane change" in sent[-1][1] and "Boeing 737-800 → Boeing 737 MAX 8" in sent[-1][1]
    assert "manage-reservation/index.html?confirmationNumber=ABC123" in sent[-1][2]
    assert db.save_seat_maps(wid, [{**m, "plane": "Boeing 737 MAX 8"}]) == []        # told once


def test_seat_checks_use_their_own_signed_out_browser_and_poll_gently(client, worker):
    """Seat checks never use the fare-search browser (signed in to the search account), and the
    opening check reloads every 3-5 minutes."""
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    opened = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)).isoformat(timespec="seconds")
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET opens_at=? WHERE watch_id=?", (opened, wid))
    job = worker.due_seat_jobs()[0]
    made, polls = [], []
    import app.seat_picker as sp

    class Browser:
        def __enter__(self): return self
        def __exit__(self, *a): pass

    class Picker:
        def __init__(self, *a, **k): self.report = []
        def run(self, until, poll=None, **k):
            polls.append(poll)
            return [], "no better"
    real_factory, real = worker.searcher_factory, sp.SeatPicker
    worker.searcher_factory = lambda state, profile_key=None: made.append((state, profile_key)) or Browser()
    sp.SeatPicker = Picker
    try:
        worker.run_seat_job(dict(job))
    finally:
        worker.searcher_factory, sp.SeatPicker = real_factory, real
    uid = job["user_id"]
    assert made == [(None, f"{uid}-seats")] and polls == [(180, 300)]
    assert worker.SEAT_WINDOW // 300 >= 4 and worker.SEAT_WINDOW // 180 <= 7             # 4-6 reloads


def test_seat_history_is_recorded_and_shown_on_the_watch(client, worker, sent):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    opened = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)).isoformat(timespec="seconds")
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET opens_at=? WHERE watch_id=?", (opened, wid))
    q = "SELECT j.*, w.user_id FROM seat_jobs j JOIN watches w ON w.id=j.watch_id WHERE j.id=?"
    job = worker.due_seat_jobs()[0]
    cur = {"seat": "11F", "describe": "11F (Window)", "price": 0, "score": 40.0, "priority": 3, "label": "Priority 3: Window"}
    alt = {"seat": "20C", "describe": "20C (Aisle)", "price": 0, "score": 30.0, "priority": 4}
    meh = [{"passenger": "Pat Q", "current": cur, "options": [alt], "picked": None}]
    for _ in range(3):
        _run_visit(worker, db.one(q, (job["id"],)), lambda u: ([], "no better"), meh)
    top = {"seat": "1F", "describe": "1F (Extra Legroom, Window)", "price": 0, "score": 100.0, "priority": 1,
           "label": "Priority 1: Extra-legroom window"}
    _run_visit(worker, db.one(q, (job["id"],)), lambda u: ([("11F", top["describe"])], "confirmed"),
               [{"passenger": "Pat Q", "current": cur, "options": [top], "picked": "1F"}])
    ev = [r["event"] for r in db.query("SELECT event FROM seat_history WHERE watch_id=? ORDER BY id", (wid,))]
    assert ev == ["first", "kept", "kept", "moved", "held"]
    page = client.get(f"/watches/{wid}").text
    assert "Seat history" in page and "3 checks" in page and "from 11F (Window)" in page
    assert "best other free seat seen: 20C (Aisle)" in page and page.index("Top seat") < page.index("First check")
    log = page.split('class="card watch-log"')[1]
    assert "full log" in log and "seat selection" in log          # this watch's own log entries
    msgs = [r["message"] for r in db.query("SELECT message FROM logs WHERE source='seats' AND message LIKE '%seat selection%'")]
    assert any("Pat Q: kept 11F (Priority 3: Window); best other free seat 20C" in m for m in msgs)
    assert any("Pat Q: moved 11F → 1F" in m for m in msgs)
    assert db.one("SELECT COUNT(*) n FROM logs WHERE source='seats' AND watch_id IS NULL")["n"] == 0


def test_seat_watch_needs_a_receipt_email_and_the_picker_gets_it(client, worker):
    from tests.conftest import future
    from tests.test_web import admin_client
    t = admin_client(client)
    base = {"csrf": t, "kind": "seats", "booking_conf": "ABC123", "booking_first": "Pat", "booking_last": "Lee",
            "origin": "LIR", "destination": "HOU", "trip_type": "oneway", "out_date": future(10), "out_time": "13:15",
            "seat_status": "none", "active": "1"}
    from app import db
    with db.tx() as con:
        con.execute("UPDATE users SET email='me@example.com' WHERE username='admin'")
    assert 'value="me@example.com"' in client.get("/watches/new?kind=seats").text     # prefilled from Settings
    r = client.post("/watches", data={**base, "booking_email": "not-an-email"})
    assert r.status_code == 400 and "seat-change receipt" in r.text
    loc = client.post("/watches", data={**base, "booking_email": "trip@x.com"}, follow_redirects=False).headers["location"]
    wid = int(loc.split("?")[0].rstrip("/").split("/")[-1])
    assert db.one("SELECT booking_email FROM watches WHERE id=?", (wid,))["booking_email"] == "trip@x.com"
    got = {}

    class Browser:
        def __enter__(self): return self
        def __exit__(self, *a): pass

    class Picker:
        report = []
        def __init__(self, *a, receipt_email=None, **k): got["email"] = receipt_email
        def run(self, until, **k): return [], "no better"
    import app.seat_picker as sp
    real, sp.SeatPicker = sp.SeatPicker, Picker
    try:
        worker.run_seat_job(dict(worker.due_seat_jobs(seats.opens_at(future(10), "13:15", "LIR"))[0]),
                            picker_factory=Browser)
    finally:
        sp.SeatPicker = real
    assert got["email"] == "trip@x.com"


def test_search_now_on_a_seat_watch_queues_a_visit(client, worker):
    from tests.conftest import csrf, future
    wid, db = _seat_watch(client, future(10))
    page = client.get(f"/watches/{wid}").text
    assert f'action="/watches/{wid}/run"' in page and "Search now" in page
    t = csrf(page)
    r = client.post(f"/watches/{wid}/run", data={"csrf": t}, follow_redirects=False)
    assert "Seat+check+queued" in r.headers["location"]
    j = db.one("SELECT * FROM seat_jobs WHERE watch_id=?", (wid,))
    assert j["status"] == "watching" and [x["id"] for x in worker.due_seat_jobs()] == [j["id"]]
    # just visited: not again straight away
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET visits=1, updated=? WHERE id=?", (db.now(), j["id"]))
    r = client.post(f"/watches/{wid}/run", data={"csrf": t}, follow_redirects=False)
    assert "last+few+minutes" in r.headers["location"]
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET status='running' WHERE id=?", (j["id"],))
    assert "Checking seats" in client.get(f"/watches/{wid}").text


def test_search_now_reopens_a_finished_seat_watch_but_not_a_departed_flight(client, worker):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET status='done', next_at=NULL WHERE watch_id=?", (wid,))
    assert worker.seat_check_now(wid)[0] == 1
    later = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=11)
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET status='done' WHERE watch_id=?", (wid,))
    assert worker.seat_check_now(wid, now=later) == (0, "every flight is too close to departure")


def test_seat_check_result_is_logged():
    from app.worker import seat_results
    cur = {"seat": "9F", "describe": "9F (Window)", "score": 40.0, "priority": 3, "label": "Priority 3: Window"}
    top = {"seat": "3F", "describe": "3F", "score": 100.0, "priority": 1, "label": "Priority 1: Extra-legroom window"}
    alt = {"seat": "12C", "score": 30.4, "priority": 4}
    kept = seat_results([{"passenger": "Lisa F.", "current": cur, "options": [alt], "picked": None}], [])
    assert kept == "Lisa F.: kept 9F (Priority 3: Window); best other free seat 12C (score 30)"
    moved = seat_results([{"passenger": "Lisa F.", "current": cur, "options": [top], "picked": "3F"}], [("9F", "3F")])
    assert moved == ("Lisa F.: moved 9F → 3F (Priority 1: Extra-legroom window); "
                     "no other free seat that fits")
    assert seat_results([], []) == ""


def test_seat_watch_shows_free_and_taken_seats(client):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    s = lambda seat, typ, free, mine=False: {"seat": seat, "row": int(seat[:-1]), "col": seat[-1], "type": typ,
                                              "features": [], "available": free, "selected": mine}
    db.save_seat_maps(wid, [{"flight": "Flight 1 of 1", "plane": "Boeing 737-700", "seats": [
        s("1A", "Extra Legroom", True), s("2A", "Preferred", True), s("3A", "Standard", True),
        s("4A", "Standard", False), s("9F", "Standard", False, mine=True)]}])
    occ = seats.occupancy(db.one("SELECT * FROM watches WHERE id=?", (wid,)))
    assert occ[0] | {"read": ""} == {"flight": "Flight 1 of 1", "plane": "Boeing 737-700", "free": 3, "taken": 2,
                                     "total": 5, "full": 40, "read": "",
                                     "free_types": {"Extra Legroom": 1, "Preferred": 1, "Standard": 1}}
    page = client.get(f"/watches/{wid}").text
    assert "3 free · 2 taken of 5 (40% full)" in page and 'value="40"' in page and "1 Extra Legroom" in page
    assert "3 free · 2 taken (40% full)" in client.get("/").text


def test_remembered_map_shows_the_new_seat_after_a_move():
    from app.seat_picker import SeatPicker
    p = SeatPicker.__new__(SeatPicker)
    p.maps, p.map_labels = {}, {0: "Flight 1 of 1"}
    s = lambda code, free, mine=False: {"seat": code, "row": int(code[:-1]), "col": code[-1], "type": "standard",
                                         "features": ["window" if code[-1] in "AF" else "middle"],
                                         "available": free, "selected": mine}
    p.maps["Flight 1 of 1"] = {"flight": "Flight 1 of 1", "plane": None,
                               "seats": [s("2E", False), s("2F", True), s("8E", True), s("8F", False, mine=True)]}
    p.mark_moves([(0, 0, "8F", {"seat": "2F"})])
    by = {x["seat"]: x for x in p.maps["Flight 1 of 1"]["seats"]}
    assert by["2F"]["selected"] and not by["2F"]["available"]
    assert by["8F"]["available"] and not by["8F"]["selected"]
    assert seats.EMPTY_NEIGHBOR not in by["2F"]["features"]          # 2E is taken
    assert isinstance(by["2F"]["features"], list)
    p.mark_moves([(0, 0, "2F", {"seat": "8E"})], missing=["8E"])     # not confirmed on the trip page: unchanged
    assert by["2F"]["selected"]


def test_seat_emails_go_to_the_receipt_email_copying_owner_and_admins(client, monkeypatch):
    from app.config import settings
    from app.worker import seat_mail_to
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    with db.tx() as con:
        con.execute("UPDATE users SET email='owner@x.com' WHERE username='admin'")
        con.execute("INSERT INTO users(username, pw_hash, is_admin, active, email, created_at) "
                    "VALUES ('boss', 'x', 1, 1, 'boss@x.com', '2026-01-01')")
    w = db.one("SELECT * FROM watches WHERE id=?", (wid,))
    user = db.one("SELECT * FROM users WHERE username='admin'")
    assert seat_mail_to(w, user) == ("pat@x.com", ["owner@x.com", "boss@x.com"])
    monkeypatch.setattr(settings, "seat_cc_admins", False)
    assert seat_mail_to(w, user) == ("pat@x.com", ["owner@x.com"])
    with db.tx() as con:
        con.execute("UPDATE watches SET booking_email=NULL WHERE id=?", (wid,))
    assert seat_mail_to(db.one("SELECT * FROM watches WHERE id=?", (wid,)), user) == ("owner@x.com", [])


def test_top_priority_is_the_best_seat_type_this_plane_has(client, worker, sent):
    from tests.conftest import future
    prefs = seats.normalize({"priorities": {"exit_window_open": 1, "exit_window": 2, "std_window": 3}})
    s = lambda code, typ, feats: {"seat": code, "row": int(code[:-1]), "col": code[-1], "type": typ,
                                  "features": set(feats), "available": False, "selected": False}
    no_open = [s("12A", "extra", {"window", "exit row"}), s("20A", "standard", {"window"})]
    assert seats.best_on_plane(no_open, prefs, "a_list_preferred") == 2
    assert seats.best_on_plane(no_open + [s("13A", "extra", {"window", "exit row", seats.OPEN_FRONT})], prefs) == 1
    assert seats.best_on_plane(no_open, prefs, "plus") == 3          # can't get Extra Legroom free
    assert seats.best_on_plane([], prefs) is None
    # a watch whose passenger holds the plane's best (Priority 2) finishes
    wid, db = _seat_watch(client, future(10))
    opened = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=1)).isoformat(timespec="seconds")
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET opens_at=? WHERE watch_id=?", (opened, wid))
    job = worker.due_seat_jobs()[0]
    cur = {"seat": "12A", "describe": "12A", "score": 90.0, "priority": 2, "label": "Priority 2: Exit-row window"}
    _run_visit(worker, db.one("SELECT j.*, w.user_id FROM seat_jobs j JOIN watches w ON w.id=j.watch_id "
                              "WHERE j.id=?", (job["id"],)), lambda u: ([], "no better"),
               [{"passenger": "Pat Q", "current": cur, "options": [], "picked": None, "best_here": 2}])
    j = db.one("SELECT * FROM seat_jobs WHERE id=?", (job["id"],))
    assert j["status"] == "holding"
    assert "best seat type this plane has" in db.one("SELECT note FROM seat_history WHERE event='held'")["note"]


def test_watch_page_says_which_tie_breaker_won(client):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    now = [{"passenger": "Lisa F.", "flight": "", "checked": "2026-11-25T13:55:00+00:00", "edge": "a lower seat number",
            "seat": {"seat": "4F", "describe": "4F (Extra Legroom, Window)", "score": 100.0, "priority": 1,
                     "label": "Priority 1: Extra-legroom window"},
            "best": {"seat": "5A", "describe": "5A (Extra Legroom, Window)", "score": 100.0, "priority": 1,
                     "label": "Priority 1: Extra-legroom window"}}]
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET seats_now=? WHERE watch_id=?", (json.dumps(now), wid))
    assert "same priority; 4F wins on <b>a lower seat number</b>" in client.get(f"/watches/{wid}").text


def test_watches_finished_before_daily_checks_get_them(client, worker):
    from app.worker import Worker
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    with db.tx() as con:
        con.execute("UPDATE seat_jobs SET status='done', next_at=NULL, note=? WHERE watch_id=?",
                    ("Done: 2 seat changes. Everyone has a seat in your top priority.", wid))
    Worker.resume_seat_jobs()
    j = db.one("SELECT * FROM seat_jobs WHERE watch_id=?", (wid,))
    assert j["status"] == "holding" and j["held"] == 1 and j["next_at"]
    with db.tx() as con:   # finished for another reason (e.g. cut-off): left alone
        con.execute("UPDATE seat_jobs SET status='done', held=0, next_at=NULL, note='Online cut-off.' WHERE watch_id=?",
                    (wid,))
    Worker.resume_seat_jobs()
    assert db.one("SELECT status FROM seat_jobs WHERE watch_id=?", (wid,))["status"] == "done"


def test_watch_page_shows_the_heat_map_with_the_saved_priorities(client):
    from tests.conftest import future
    wid, db = _seat_watch(client, future(10))
    page = client.get(f"/watches/{wid}").text
    assert 'id="heat-grid"' in page and "seat-heat.js" in page and "this watch&#39;s priorities" in page
    data = json.loads(page.split('<script type="application/json" id="heat-data">')[1].split("</script>")[0])
    sp = seats.prefs_of(db.one("SELECT * FROM watches WHERE id=?", (wid,)))
    assert data["prefs"] == {"pri": sp["priorities"], "pos": sp["position"], "tie": sp["tiebreak"],
                             "fallback": sp["fallback"]} and data["maps"]
