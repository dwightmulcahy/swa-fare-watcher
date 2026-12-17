"""Pick seats on a booked Southwest flight when seat selection opens (48 h before departure).

The flow is the one a person clicks through, on the pages Southwest serves:
  Manage reservation lookup (confirmation # + name) -> trip page -> "Upgrade or modify seats"
  -> seat map (one tab per flight, one radio per passenger, a button per seat whose aria-label
  carries its type, position, price and availability) -> "Continue to payment" -> review page
  ("Amount due" and "Confirm seat change").
Nothing is ever paid for: seats must be priced $0 on the map, the map's total must be $0, and
the review page's amount due must read 0.00, or it stops before confirming.
"""
import random
import re
import time

from . import applog, pagewatch, seats

MANAGE_URL = "https://www.southwest.com/air/manage-reservation/"
LOOKUP = {
    "conf": '[id="reservationForm.record_locator"]',
    "first": '[id="reservationForm.first_name"]',
    "last": '[id="reservationForm.last_name"]',
    "submit": "#lookupReservation",
}
def manage_url(conf, first, last):
    """The manage-reservation page with the lookup form filled in (the same query Southwest's own
    emails use); the plain page if anything is missing."""
    from urllib.parse import urlencode
    base = "https://www.southwest.com/air/manage-reservation/index.html"
    if not (conf and first and last):
        return MANAGE_URL
    return base + "?" + urlencode({"confirmationNumber": conf, "passengerFirstName": first,
                                   "passengerLastName": last})


SEATS_LINK = 'a[href*="/air/seat/select-seats"]'
SEAT_BUTTON = 'button[aria-label^="Seat "]'
PASSENGER = '[role=radio][aria-label*="Seat:"]'
FLIGHT_TAB = '[role=tab][aria-label^="Flight "]'
SEATS_TOTAL = '[aria-label="Seat pricing summary"]'
CONTINUE = 'button:has-text("Continue to payment")'
# The bottom bar's Select and the "Please Note! ... no refunds ..." notice's Ok are <button
# aria-label=""> with the word in nested <span>s, which :text-is() doesn't match: find them by
# role and accessible name (from the content) instead.
NOTE_OK = ':is(button, a, [role=button], input[type=button], span, div):text-is("Ok"):visible'
CONFIRM = "#confirmSeatChange"
# The review page's "Modify" (back to the seat map). The seat link can land here when Southwest kept an
# unfinished seat change from an earlier visit.
MODIFY = 'a[aria-label="Modify seat selection"], a[href*="select-seats"]:has-text("Modify")'
# A checked-in booking: "You must check in again. After confirming your changes on this page please
# check in and retrieve your boarding passes." with an OK button.
CHECKIN_AGAIN = re.compile(r"must check in again|please check in and retrieve", re.I)
CONFIRM_WAIT = (45_000, 15_000)   # ms: for the next page, then for the button to go
# required field on the review page (since 2026-11): <label>Email receipt to</label>, but the input's
# own aria-label "Email for receipt" is its accessible name
RECEIPT_FIELD = '#emailReceiptTo, input[name="emailReceiptTo"], [data-test="emailReceiptToField"]'
RECEIPT_EMAIL = re.compile(r"email\b.*\breceipt", re.I)


class NotFree(Exception):
    """The checkout asked for money: nothing was confirmed."""


class SeatPicker:
    def __init__(self, browser, conf, first, last, prefs, status, user_id=None, window=True, receipt_email=None,
                 hold=False):
        self.b, self.page = browser, browser.page
        self.receipt_email = receipt_email
        self.hold = hold   # top seats already held: only move someone who lost theirs
        self.conf, self.first, self.last = conf, first, last
        self.prefs, self.status, self.uid = prefs, status, user_id
        self.window = window     # within 48 h of departure: the status's upgrade seats count too
        self.rng = browser.human.rng if browser.human else random
        self.report = []     # per flight and passenger: current seat and the best free seats, scored
        self.plane = None    # e.g. "Boeing 737 MAX 8", read from the seat map
        self.maps = {}       # flight tab label -> {"flight", "plane", "seats"} as last seen (no personal data)
        self.map_labels = {}  # flight index in the plan -> its label in self.maps
        self.recheckin = False   # Southwest said the change undoes check-in ("You must check in again")

    def log(self, msg, level="info", **kw):
        getattr(applog, level)(msg, source="seats", user_id=self.uid, **kw)

    # ----- getting there
    def open_reservation(self):
        """Look the booking up like a person and wait for its trip page."""
        page = self.page
        resp = page.goto(MANAGE_URL, wait_until="domcontentloaded", timeout=60_000)
        self.b.check_blocked("manage reservation", resp)
        self.b._dismiss_cookie_banner()
        page.locator(LOOKUP["conf"]).wait_for(state="visible", timeout=30_000)
        pagewatch.check_elements(self.b, "manage reservation lookup", LOOKUP, self.uid)
        pagewatch.check_structure(self.b, "manage reservation lookup", self.uid)
        for key, value in (("conf", self.conf), ("first", self.first), ("last", self.last)):
            el = page.locator(LOOKUP[key]).first
            self.b._click(el)
            self.b._type(el, value)
            self.b._beat(0.3, 0.9)
        self.b._click(page.locator(LOOKUP["submit"]).first)
        page.locator(SEATS_LINK).first.wait_for(state="visible", timeout=45_000)
        self.b.check_blocked("trip page")
        if self.b.humanize:
            self.b.human.read()

    def open_seat_map(self):
        link = self.page.locator(f"{SEATS_LINK}:visible").first
        before = self.page.url
        self.b._click(link)
        if not self._wait_url(before, 20_000) and self.page.locator(f"{SEATS_LINK}:visible").count():
            # still on the trip page (the click didn't take): try again, like a person would
            self.log("The seat link didn't open the seat map; clicking it again")
            self.b._click(self.page.locator(f"{SEATS_LINK}:visible").last)
        self._wait_for_map()
        self.b.check_blocked("seat map")
        self.b._beat(1.0, 2.5)
        self.read_plane()
        pagewatch.check_elements(self.b, "seat map", {"seat buttons": SEAT_BUTTON, "passengers": PASSENGER,
                                                      "seats total": SEATS_TOTAL}, self.uid)
        pagewatch.check_structure(self.b, "seat map", self.uid)

    def reload_seat_map(self):
        self.page.reload(wait_until="domcontentloaded", timeout=60_000)
        self._wait_for_map()
        self.b.check_blocked("seat map")
        self.read_plane()
        self.b._beat(0.8, 2.0)

    def _wait_for_map(self):
        """Wait for the seat map. If Southwest shows the review page of an unfinished seat change
        instead (left from an earlier visit), go back to the map with its Modify link, like a person."""
        self.page.locator(f"{SEAT_BUTTON}, {CONFIRM}").first.wait_for(state="attached", timeout=45_000)
        if self.page.locator(SEAT_BUTTON).count() or not self.page.locator(CONFIRM).count():
            return
        self._ok_checkin_notice()
        self.log("Southwest opened the review page of an unfinished seat change; back to the seat map")
        self.b._click(self.page.locator(f"{MODIFY}").first)
        self.page.locator(SEAT_BUTTON).first.wait_for(state="attached", timeout=45_000)

    def _ok_checkin_notice(self):
        """Press OK on Southwest's "You must check in again" notice if it's up; True if it was."""
        try:
            if not CHECKIN_AGAIN.search(self.page.inner_text("body")):
                return False
            btn = self.page.get_by_role("button", name=re.compile(r"^\s*ok\s*$", re.I))
            btn = btn.last if btn.count() else self.page.locator(NOTE_OK).last
            if btn.count() and btn.is_visible():
                self.b._click(btn)
                self.b._beat(0.6, 1.2)
            self.recheckin = True
            return True
        except Exception:
            return False

    # ----- reading the map
    def seat_map(self):
        labels = self.page.eval_on_selector_all(SEAT_BUTTON, "els => els.map(e => e.getAttribute('aria-label'))")
        return seats.add_plane_facts(seats.annotate([s for s in map(seats.parse_seat, labels) if s]), self.plane)

    def remember_map(self, tab, smap):
        """Keep the flight's seat map (plane, seat types, features, which are taken) for the form's heat map."""
        label = (tab.get_attribute("aria-label") or "").split(" hours")[0] if tab is not None else "Flight"
        label = re.sub(r"\s+\d+$", "", label).strip() or "Flight"
        self.maps[label] = {"flight": label, "plane": self.plane, "seats": [
            {"seat": s["seat"], "row": s["row"], "col": s["col"], "type": s["type"],
             "features": sorted(s["features"]), "available": s["available"], "selected": s["selected"]}
            for s in smap]}
        return label

    def _edge(self, seat, options):
        """The tie-breaker that puts the seat above the best other free seat of the same priority."""
        other = next((o for o in options if seat is None or o["seat"] != seat["seat"]), None)
        return seats.edge(seat, other, self.prefs)

    def mark_moves(self, plan, missing=()):
        """After a confirmed change, make the remembered maps show it (the map was read before the move):
        the new seat is yours and taken, the old one free again; empty-neighbour marks are redone."""
        for fi, _pi, cur_code, new in plan:
            m = self.maps.get(self.map_labels.get(fi))
            if not m or new["seat"] in missing:
                continue
            for s in m["seats"]:
                if s["seat"] == new["seat"]:
                    s["available"], s["selected"] = False, True
                elif cur_code and s["seat"] == cur_code:
                    s["available"], s["selected"] = True, False
            fresh = seats.annotate([{**s, "features": set(s["features"]) - {seats.EMPTY_NEIGHBOR, seats.EMPTY_SIDE}} for s in m["seats"]])
            for s, f in zip(m["seats"], fresh):
                s["features"] = sorted(f["features"])

    def capture_maps(self):
        """Open the seat map from the trip page and remember every flight's map (no seat is clicked)."""
        self.open_seat_map()
        for tab in self.flights():
            if tab is not None and tab.get_attribute("aria-selected") != "true":
                self.b._click(tab)
                self.b._beat(0.8, 1.8)
            self.read_plane()
            self.remember_map(tab, self.seat_map())
        return list(self.maps.values())

    def read_plane(self):
        """The plane the seat map is for ('Boeing 737 MAX8 (subject to change)'), or None."""
        try:
            self.plane = seats.plane_name(self.page.inner_text("body"))
        except Exception:
            self.plane = None
        return self.plane

    def passengers(self):
        return self.page.locator(PASSENGER).all()

    @staticmethod
    def current_seat(label):
        m = re.search(r"Seat:\s*(\d+[A-K])", label or "")
        return m.group(1) if m else None

    def flights(self):
        tabs = self.page.locator(FLIGHT_TAB).all()
        return tabs or [None]

    # ----- choosing
    def plan(self):
        """[(flight index, passenger index, current seat, new seat dict)] for every passenger on
        every flight shown where a better free seat is available now. Clicks only tabs and
        passengers (no seat yet)."""
        out, report = [], []
        for fi, tab in enumerate(self.flights()):
            if tab is not None and tab.get_attribute("aria-selected") != "true":
                self.b._click(tab)
                self.b._beat(0.8, 1.8)
            taken = set()
            for pi, pax in enumerate(self.passengers()):
                if pax.get_attribute("aria-checked") != "true":
                    self.b._click(pax)
                    self.b._beat(0.4, 1.0)
                if pi == 0:
                    self.read_plane()
                smap = self.seat_map()
                if pi == 0:
                    self.map_labels[fi] = self.remember_map(tab, smap)
                cur_code = self.current_seat(pax.get_attribute("aria-label"))
                cur = next((s for s in smap if s["seat"] == cur_code), None)
                options = seats.ranked(smap, self.prefs, self.status, taken, self.window)
                new = options[0] if options else None
                top = seats.best_on_plane(smap, self.prefs, self.status) or seats.best_priority(self.prefs)
                if self.hold and cur is not None and (seats.priority(cur, self.prefs)[0] or 99) <= (top or 0):
                    new = None          # still a top seat: no tie-breaker shuffles while holding
                report.append({
                    "flight": (tab.get_attribute("aria-label") or "").split(" hours")[0] if tab is not None else "",
                    "passenger": (pax.get_attribute("aria-label") or "").split(" Seat:")[0],
                    "current": _scored(cur, self.prefs),
                    "options": [_scored(x, self.prefs) for x in options[:6]],
                    "picked": new["seat"] if seats.better(new, cur, self.prefs) else None,
                    "best_here": top,
                    "edge": self._edge(new if seats.better(new, cur, self.prefs) else cur, options),
                    "why": seats.why_moved(new, cur, self.prefs) if seats.better(new, cur, self.prefs) else None,
                    "explanation": seats.explain(new, self.prefs) if self.prefs.get("explain", True) and new
                    and seats.better(new, cur, self.prefs) else ""})
                if seats.better(new, cur, self.prefs):
                    out.append((fi, pi, cur_code, new))
                    taken.add(new["seat"])
                elif cur_code:
                    taken.add(cur_code)
        self.report = report
        return out

    def apply(self, plan):
        """Click the planned seats, then check the map's total is $0."""
        tabs = self.flights()
        for fi, pi, _, new in plan:
            tab = tabs[fi]
            if tab is not None and tab.get_attribute("aria-selected") != "true":
                self.b._click(tab)
                self.b._beat(0.8, 1.8)
            pax = self.passengers()[pi]
            if pax.get_attribute("aria-checked") != "true":
                self.b._click(pax)
                self.b._beat(0.4, 1.0)
            btn = self.page.locator(f'{SEAT_BUTTON}[aria-label^="Seat {new["seat"]} "]').first
            self.b._click(btn)
            self.b._beat(0.8, 1.6)
            self.confirm_seat(pi, new["seat"], btn)
        total = self.page.locator(SEATS_TOTAL).first.inner_text(timeout=10_000)
        if money(total) != 0:
            raise NotFree(f"the seat map's total is {total.strip()}")

    def _note_ok(self):
        """The Ok of the no-refund notice if it's showing (innermost match), else None."""
        if not re.search(r"no refunds", self.page.inner_text("body"), re.I):
            return None
        btn = self.page.get_by_role("button", name=re.compile(r"^\s*ok\s*$", re.I))
        if btn.count():
            return btn.last
        loc = self.page.locator(NOTE_OK)
        return loc.last if loc.count() else None

    def _select(self):
        """The bottom bar's enabled Select button, or None."""
        btn = self.page.get_by_role("button", name=re.compile(r"^\s*select\s*$", re.I))
        for b in reversed(btn.all()):
            if b.is_visible() and b.get_attribute("aria-disabled") != "true" and b.is_enabled():
                return b
        return None

    def confirm_seat(self, pi, code, btn=None, timeout=15):
        """A seat click opens its details panel: press Select, then Ok on the "no refunds if you
        paid for your original seat" notice, until the passenger shows the seat. Never presses
        Select while the bar's seats total isn't $0, and never again while the notice is up."""
        end = time.monotonic() + timeout
        retry_at = time.monotonic() + timeout / 3   # nothing opened by then: the click missed, try once more
        oks = 0
        while True:
            got = self.current_seat(self.passengers()[pi].get_attribute("aria-label"))
            if got == code:
                return
            ok = self._note_ok()
            if ok is not None:
                oks += 1
                if oks > 1 and self.page.keyboard:            # a click that didn't take: try the keyboard
                    ok.focus()
                    self.page.keyboard.press("Enter")
                else:
                    self.b._click(ok)
                self.b._beat(1.0, 1.8)
            elif re.search(r"no refunds", self.page.inner_text("body"), re.I):
                raise RuntimeError(f"seat {code}: the 'no refunds' notice has no Ok button I can find")
            elif (select := self._select()) is not None:
                total = self.page.locator(SEATS_TOTAL)
                text = total.first.inner_text(timeout=5_000) if total.count() else self.page.inner_text("body")
                m = re.search(r"Seats total:\s*\$\s*([\d,]+(?:\.\d+)?)", text)
                if m and money(m.group(1)) != 0:
                    raise NotFree(f"seat {code} would cost ${m.group(1)}")
                self.b._click(select)
                self.b._beat(0.8, 1.4)
            elif btn is not None and time.monotonic() > retry_at:
                self.b._click(btn)
                btn = None
                self.b._beat(0.8, 1.6)
            else:
                self.b._beat(0.5, 1.0)
            if time.monotonic() > end:
                raise RuntimeError(f"seat {code} didn't stick (shows {got})")

    def checkout(self):
        """Continue to the review page and confirm only if the amount due is 0.00."""
        self.b._click(self.page.locator(CONTINUE).first)
        confirm = self.page.locator(CONFIRM).first
        confirm.wait_for(state="visible", timeout=45_000)
        self.b.check_blocked("seat review")
        body = self.page.inner_text("body")
        due = re.search(r"Amount due.*?\$\s*([\d,]+\.\d{2})", body, re.S)
        if not due or money(due.group(1)) != 0:
            raise NotFree(f"the review page shows amount due {due.group(1) if due else 'unknown'}")
        self._ok_checkin_notice()
        self._fill_receipt()
        if self.b.humanize:
            self.b.human.pause(1.0, 2.5)
        self._confirm(confirm)

    def _confirm(self, confirm):
        before = self.page.url
        self.b._click(confirm)
        if self._wait_url(before, 5_000) is False and self._ok_checkin_notice() and confirm.count():
            self.b._click(confirm)       # the notice took the click: confirm again
        try:
            self.page.wait_for_url(lambda u: u != before, timeout=CONFIRM_WAIT[0])
        except Exception:
            try:
                confirm.wait_for(state="detached", timeout=CONFIRM_WAIT[1])
            except Exception:
                errs = self.page.get_by_text(re.compile(r"^(Enter|Please enter|Required)\b", re.I))
                msg = "; ".join(e.inner_text().strip() for e in errs.all()[:3] if e.is_visible())
                raise RuntimeError("Southwest didn't accept Confirm seat change"
                                   + (f": the page says {msg!r}" if msg else " (the page didn't move on)")) from None

    def _wait_url(self, before, ms):
        try:
            self.page.wait_for_url(lambda u: u != before, timeout=ms)
            return True
        except Exception:
            return False

    def _fill_receipt(self):
        """The review page won't confirm with 'Email receipt to' empty: fill in the watcher's email."""
        box = self.page.locator(RECEIPT_FIELD)
        for alt in (lambda: self.page.get_by_label(RECEIPT_EMAIL), lambda: self.page.locator('input[type="email"]')):
            if box.count():
                break
            box = alt()
        box = box.first
        if not box.count() or not box.is_visible() or box.input_value().strip():
            return
        if not self.receipt_email:
            raise RuntimeError("the review page needs an email for the receipt; add it to the seat watch")
        self.b._type(box, self.receipt_email)
        self.b._beat(0.3, 0.8)
        if box.input_value().strip() != self.receipt_email:
            box.fill(self.receipt_email)   # typing was swallowed (re-render): set it outright

    def verify(self, codes):
        """Look the booking up again and check each new seat is on it."""
        self.open_reservation()
        text = self.page.inner_text("body")
        return [c for c in codes if not re.search(rf"\bSeat {c}\b", text)]

    # ----- the whole job
    def run(self, until, poll=(180, 300), sleep=time.sleep, stop=lambda: False):
        """Open the booking, then keep checking the seat map until a better free seat shows up
        (selection opening) or `until` (epoch seconds). Returns (changes, note). A failure carries
        a screenshot of the page (e.screenshot) for the log."""
        try:
            return self._run(until, poll, sleep, stop)
        except Exception as e:
            if not getattr(e, "screenshot", None) and hasattr(self.b, "capture"):
                e.screenshot = self.b.capture("seat-error")
            self._save_page()
            if not isinstance(e, NotFree) and e.__class__.__name__ != "Blocked":
                pagewatch.flow_failed("seat selection", e, self.b, self.uid)
            raise

    def _save_page(self):
        """The page's HTML next to the screenshots (stays on this server), to see what a control
        that couldn't be found really is."""
        try:
            import datetime as dt

            from .config import settings
            d = settings.debug_dir / "pages"
            d.mkdir(parents=True, exist_ok=True)
            p = d / f"{dt.datetime.now():%Y%m%d-%H%M%S}-seat-error.html"
            p.write_text(self.page.content())
            self.log(f"Seat map page saved for debugging: {p}", "warn")
        except Exception:
            pass

    def _run(self, until, poll, sleep, stop):
        self.b.warm_up()
        self.open_reservation()
        self.open_seat_map()
        while True:
            plan = self.plan()
            if plan:
                self.apply(plan)
                self.checkout()
                missing = self.verify([new["seat"] for *_, new in plan])
                self.mark_moves(plan, missing)
                changes = [(cur, seats.describe(new)) for _, _, cur, new in plan]
                if missing:
                    return changes, f"confirmed, but the trip page doesn't show seat(s) {', '.join(missing)} yet"
                return changes, "confirmed"
            if time.time() >= until or stop():
                return [], "no better free seat was offered"
            sleep(self.rng.uniform(*poll))
            self.reload_seat_map()


def parse_trip(text):
    """Flights on a trip page's text: [{"leg", "date", "time", "from", "to", "flights"}].
    Each trip block starts "Departing"/"Returning" + "Sat, November 14, 2026" and lists
    "Flight / WN567", "Departs / <city> / 1:15 / PM / <city>, <region> - LIR" and "Arrives ... - HOU"
    (a connection has several; the first departure and last arrival count)."""
    import datetime as dt
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    legs, cur = [], None
    for i, line in enumerate(lines):
        nxt = lines[i + 1] if i + 1 < len(lines) else ""
        if line in ("Departing", "Returning"):
            try:
                day = dt.datetime.strptime(nxt, "%a, %B %d, %Y").date()
            except ValueError:
                continue
            if len(legs) == 2:
                break
            cur = {"leg": "ret" if legs else "out", "date": day.isoformat(), "time": None, "from": None,
                   "to": None, "flights": []}
            legs.append(cur)
        elif cur is None:
            continue
        elif line == "Flight":
            m = re.match(r"WN\s*(\d+)", nxt)
            if m:
                cur["flights"].append(m.group(1))
        elif line in ("Departs", "Arrives"):
            window = lines[i + 1:i + 7]
            code = next((m.group(1) for x in window for m in [re.search(r" - ([A-Z]{3})$", x)] if m), None)
            if line == "Departs" and cur["from"] is None:
                cur["from"] = code
                for j, x in enumerate(window):
                    t = re.fullmatch(r"(\d{1,2}):(\d{2})\s*([AP]M)?", x)
                    if t:
                        ampm = t.group(3) or (window[j + 1] if j + 1 < len(window) else "")
                        h = int(t.group(1)) % 12 + (12 if ampm.upper() == "PM" else 0)
                        cur["time"] = f"{h:02d}:{t.group(2)}"
                        break
            elif line == "Arrives":
                cur["to"] = code
    out = []
    for leg in legs:
        if leg["from"] and leg["to"] and leg["time"]:
            out.append({**leg, "flights": "/".join(leg["flights"])})
    return out


def _scored(seat, prefs):
    if seat is None:
        return None
    p, cat = seats.priority(seat, prefs)
    return {"seat": seat["seat"], "describe": seats.describe(seat), "price": seat["price"],
            "score": seats.fit(seat, prefs), "priority": p, "category": cat, "label": seats.label(seat, prefs)}


def money(text):
    m = re.search(r"([\d,]+(?:\.\d+)?)", text or "")
    return float(m.group(1).replace(",", "")) if m else None
