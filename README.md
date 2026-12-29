# SWA Fare Watcher

[![CI](https://github.com/dwightmulcahy/swa-fare-watcher/actions/workflows/ci.yml/badge.svg)](https://github.com/dwightmulcahy/swa-fare-watcher/actions/workflows/ci.yml)
[![Release](https://github.com/dwightmulcahy/swa-fare-watcher/actions/workflows/release.yml/badge.svg)](https://github.com/dwightmulcahy/swa-fare-watcher/actions/workflows/release.yml)
[![Releases](https://img.shields.io/badge/releases-latest-blue?logo=github)](https://github.com/dwightmulcahy/swa-fare-watcher/releases/latest)
[![Dependabot](https://img.shields.io/badge/dependabot-enabled-025e8c?logo=dependabot)](.github/dependabot.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

A small multi-user web app that searches Southwest fares once a day for each user's saved watches, filters by stops, duration, departure time, cash price and points, scores points fares in cents per point, and emails new or lower matches through Gmail. An admin panel creates and revokes users and sets per-user limits.

> [!WARNING]
> Southwest has no public fare API. Fares are read from the JSON its booking page loads, which can change without notice, and automated access may conflict with Southwest's terms of use. Keep the number of users and searches small.

## Features

**Users**
- Sign in with a username and password; a temporary password from the admin must be changed at first sign-in.
- Create, edit, pause and delete watches: route, specific dates or a rolling window (e.g. next 14–45 days, Fridays and Saturdays), adults, max stops, max duration, departure window, max cash, max points, minimum ¢/point.
- **Emails: first search, then only better deals.** A watch's first search that finds matches emails the cheapest (up to 5, plus the cheapest in points). After that it emails only fares cheaper, in cash or in points, than anything it has already sent you; the same prices, or new dates at the same price, stay quiet.
- **Price targets are optional.** Leave both empty and the watch emails the single cheapest fare (or round trip) it finds, whenever that drops below the last one sent.
- **Three ways to pick departure dates.** Specific dates; *Between dates* (a fixed first and last day, every day in between, optionally on chosen weekdays; past days drop off); or a *Rolling window* that moves forward daily.
- **Date pickers.** Specific departure and return dates are picked as single days or ranges (first day through last day), shown as removable chips with runs of days grouped; a rolling window is picked as start and end dates and kept as days ahead, so it moves forward daily.
- **Several airports.** From and To each take up to 3 airports (e.g. `SJO, LIR` → `HOU, AUS`), with suggestions as you type a code, city or airport name (Southwest airports first) and each airport's name shown underneath; every pair is searched, and the cheapest wins. Round trips may fly into one airport and back from another unless *Return between the same airports* is ticked; booking links are then one per direction.
- **Calendar first.** Each run reads Southwest's low-fare calendar (one page per month, cash and points, each direction) and fully searches only the days whose lowest fare can beat your target, cheapest first. A day whose calendar low already misses the target can't match, since filters only remove cheaper flights. Far fewer searches per run, and closer to how a person shops.
- **One-way or round trip.** Round trips take return dates, or a stay length (e.g. 3–5 nights after each departure), and an optional return departure window. Southwest prices each direction on its own, so a round trip always costs exactly two one-ways: the watcher searches each direction once and pairs them, giving the cheapest round trip for every date pair. Price targets are per person and apply to the round-trip total. With **Book as two one-ways** on, it also picks the best payment per direction, e.g. *cash out, points back* when one leg's ¢/pt clears your minimum and the other doesn't.
- See the latest fares per date (matches highlighted, with a Cash/Points recommendation), price history and recent runs; trigger **Search now**, and **Cancel** a running search (it stops after the search in flight and keeps everything found so far).
- **Three kinds of watch.** *New watch* asks what you want: a **fare watch** (search a route over dates for deals), a **rebook watch** (a flight you bought: emailed when it's cheaper than you paid) or a **seat watch** (a booking to pick seats on when selection opens: just the confirmation # and name; the flights, dates and departure times are read from the booking). Each has its own short form.
- **Seats picked for you.** Give a seat watch the booking's confirmation number, passenger name, departure time and a receipt email (Southwest requires one to confirm a seat change; prefilled from your Settings email), your Rapid Rewards status/card and your **Seat Selection Priorities**: ten seat combinations (Exit-row window with no seat in front, Exit-row window, Extra-legroom window, Bulkhead window, Exit-row aisle, Extra-legroom aisle, Bulkhead aisle, Standard window, Standard aisle, Middle seat), each given a priority 1-10 (equal allowed) or Off, by drag-and-drop or the menus; it saves as you go. Start from a ready-made preset (Window first, Aisle first, Most legroom, Extra legroom only) or save your own under a name and reuse it on other seat watches (up to 20 per user; a preset keeps the priorities, window/aisle, tie-breakers, fallback and explanation). Save the passenger as a **traveler** (first and last name, receipt email, status and all those seat settings, up to 30 per user) and pick them on the next seat watch to fill it all in. A seat takes the best priority it matches and a lower-priority seat never beats a higher-priority one; ties go to your tie-breakers (window/aisle, legroom, empty seats beside it (the rest of its side of the row free beats just the seat next to it), cabin position, window view, recline, then seat number; an empty neighbour is only known for now, so a later check can move to an equal seat whose neighbour is free; rows that barely recline are known per plane: 737 MAX 8/-800 rows 13-15 and 30, 737-700 rows 14, 15 and 27, and every last row). Off categories are never taken unless *Allow fallback seats* is on, and emails explain each choice ("Selected: 21A. Matched Priority 3: Extra-legroom window ..."). A heat map on the form shows how an example plane ranks. It moves each passenger to the best **$0** seat that beats theirs, following what the status gets free and when (southwest.com/seats): A-List Preferred gets any seat at booking, A-List and the Priority card get Preferred/Standard at booking and Extra Legroom from 48 h out, the Premier card Preferred/Standard and the Plus card Standard from 48 h out. A status with free seats at booking is checked right away and about once a day; one that gains seats at 48 h is on the seat map as that window opens. Seat checks, check-in and the booking lookup run in their own Chrome profile, never signed in to Southwest and sharing no cookies with the fare searches, so the account used for searching isn't tied to your real reservation; the check as the window opens reloads the map every 3-5 minutes for 20 minutes. Seats keep freeing up, so inside the 48 hours it checks back like a person would: every 2-6 hours, every 45 min-2 h in the last 12, never between 23:00 and 06:30, until everyone has a top seat (your best priority, or the best seat type this plane has when it lacks that one, e.g. no exit row without a seat in front) or Southwest's online cut-off; with top seats it makes no more moves and only checks about once a day that the seat and plane still hold, emailing if one was lost (stops 60 min before domestic and 120 min before international flights; Southwest closes changes at 60/90 min). A seat change on a booking that's already checked in undoes check-in (Southwest: "You must check in again"), so it checks in again straight away and emails the new boarding position. It never pays: the map's total and the review page's amount due must both be $0 or it stops. An email for each seat change and a summary at the end, with the scored free seats it chose from.
- **Automatic check-in.** Tick *Check in automatically* on a seat or rebook watch (rebook watches also need the confirmation #, name and each flight's departure time). Right as check-in opens, 24 h before departure, it fills in Southwest's Check In page, presses Check in (never paid extras like EarlyBird), and emails the boarding group or position and seat with a link to the boarding pass. While Southwest says it's too early it keeps trying for 20 minutes; other failures are retried twice, 3-6 minutes apart, then you're emailed to check in yourself.
- Upload their own Southwest session so searches run as their Rapid Rewards account. Stored encrypted.

**Admin**
- Create users (temporary password shown once), reset passwords, revoke and restore access, delete users.
- Per-user limits: **max active watches**, **max searches per day**, **account expiry date**. Blank means no limit.
- See each user's status, usage today, Southwest session health and last sign-in; run everyone's watches now.
- **Site health**: per user and day, searches, seat checks, blocks, challenge pages, sign-ins and verification codes, with the block rate (blocks + challenges per 100 page visits), to see early whether the human-like browsing holds up.

**Live status and log**
- While a search runs, every page shows what it's doing right now: starting the browser, opening southwest.com, each sign-in step, waiting for a verification code, which date and fare type is being searched ("search 3 of 8") and pauses between searches. The watch's row shows **Running now**, and the dashboard and watch pages reload with the results when it finishes.
- The **Log** tab lists everything the watcher did, newest first, with live updates and filters (level, watch, text; admins also filter by user, including system events). Users see their own entries; admins see everything, including scheduler, email and errors with tracebacks. Entries are kept for 14 days and never contain passwords, codes or cookies.
- **Screenshots of what went wrong:** when a search returns no fares or data the parser doesn't recognise, a sign-in fails or is blocked, the home page won't load, or an error stops a run, the log entry carries a screenshot of the browser at that moment (open it from the Log tab; visible to the user it belongs to and admins). They're deleted with the log after 14 days.
- Runs can't get stuck on "Running…": an error mid-run closes the run with the error as its result, and runs cut off by a restart are marked *Interrupted*.

**How limits work**
- Each date in a watch costs 2 searches (cash + points). Creating or resuming a watch is refused if the user's active watches would need more searches per day than their limit.
- The worker also stops a user's run when the daily count is reached ("Daily search limit reached"), which covers **Search now**.
- Revoked or expired users are signed out immediately, can't sign in, and their watches don't run.

## How it works

One container runs the web app, a single background worker and a daily scheduler. Each user has their own usual time around `SWA_DAILY_AT` (fixed within ±`SWA_USER_SPREAD_MINUTES`) plus a new ±`SWA_DAILY_JITTER_MINUTES` each day, users start at least 20 minutes apart, and now and then a user takes a day off (`SWA_SKIP_DAY_CHANCE`); the worker processes one user at a time in one browser, with a random 8–20 s pause between page loads. A flight matches when it passes the stops, duration and time filters **and** either cash ≤ max cash, or points ≤ max points with ¢/pt ≥ the minimum. ¢/pt = (cash fare − points taxes) ÷ points × 100. Each user gets one email per run listing only flights that are new or cheaper than last alerted, plus a points fare whose ¢/pt beats the best that watch has seen by 0.1¢ or more (a good time to spend points, even when it isn't the cheapest). If all of a user's searches fail, they get an email asking them to upload a fresh session.

### Looking like a person, not a bot

Southwest's bot detection looks at the browser fingerprint and at how the page is used. The watcher:

- **Runs real Google Chrome** (amd64 image; arm64 falls back to Chromium, as Chrome has no Linux arm64 build), **headed** in a private Xvfb display, never headless.
- **Hides automation:** launches without `--enable-automation` and with `AutomationControlled` disabled, so `navigator.webdriver` is `false` natively (no injected script that could itself be detected).
- **Keeps a consistent fingerprint per user:** a persistent Chrome profile in `/data/profiles/<user id>` (Southwest's device cookies, cache and storage survive between runs, so it's the same "returning device" and less likely to trigger verification), a fixed real window size per user, real `en-US` language and the container's time zone (`TZ`, or `SWA_TIMEZONE`).
- **Behaves like a visitor** (`app/human.py`): lands on the home page first and looks around; after each result page loads, moves the mouse along curved, eased paths with tremor and occasional overshoot, scrolls with uneven wheel notches, and dwells a few seconds. Clicks land at a random point inside the target after a short hover, with a realistic press duration. Typing uses varied (log-normal) key gaps, slower at word boundaries, occasional hesitations, and neighbouring-key typos fixed with Backspace (off for passwords). All input goes through real trusted mouse/keyboard events.

**Patterns removed after an audit** (measured from a page's point of view in real Chrome):

| A page/server could see | Now |
|---|---|
| Keys held ~2 ms; capitals typed with no Shift | Keys held ~85 ms (log-normal); Shift pressed for capitals/symbols; shortcuts use the platform modifier |
| Wheel steps of mixed sizes | One fixed notch (100 px); speed shows as bursts and pauses |
| Mouse jitter identical on both axes; pointer appearing mid-page | Independent jitter per axis; pointer enters from the top edge |
| Select-all before typing into an empty field | Only clears fields that have text |
| `Referer` on address-bar navigations (`Sec-Fetch-Site: none`) | No Referer on direct search URLs |
| `navigator.languages = ["en-US"]`, `Accept-Language: en-US` | Normal Chrome values: `["en-US","en"]`, `en-US,en;q=0.9` |
| Playwright flags: popup blocker off, back/forward cache off, forced colour profile | Removed |
| Searches always earliest date first, cash before points, evenly spaced | Date order varies, cash/points order random, log-normal gaps with occasional 1–3 min breaks |
| Every account searching back to back at the same minute | Each user gets their own random start inside the daily window; window moves daily |

**Known residual signals** (can't be fixed in code):

- **WebGL reports SwiftShader** (software rendering) in the server's virtual display; sites can tell there's no GPU. Running the browser on a machine with a GPU removes it.
- **Linux desktop + datacenter IP** is a common bot profile; a residential connection looks more normal.
- **Several Rapid Rewards accounts from one IP** is still visible even when spread out.
- **Chrome version** is fixed when the image is built; rebuild regularly so it doesn't fall behind real users. The arm64 image uses Chromium (no "Google Chrome" brand).
- Two page loads per date (cash, then points) is more traffic than a person toggling the price display.

`python -m app selftest` launches the browser exactly as searches do and checks the result: Chrome in use, `navigator.webdriver` false, no "Headless" in the user agent, all events trusted, and text typed with typos ends up exact. CI runs it inside the built image.

None of this guarantees Southwest won't block requests; it lowers the odds. Fewer searches per day help more than anything.

State lives in `/data`: `app.db` (SQLite), `secret.key` (encrypts Southwest sessions; back it up with the DB), `profiles/` (one Chrome profile per user; removed when the user clears their Southwest session or is deleted) and `debug/` (screenshots and raw JSON of failed searches).

## Run with Docker

```bash
cp .env.example .env        # set ADMIN_PASSWORD, GMAIL_*, BASE_URL, TZ
mkdir -p data && sudo chown 1000 data
docker compose up -d --build
open http://localhost:8080   # sign in as admin
```

If `ADMIN_PASSWORD` is blank, a temporary admin password is printed once in `docker compose logs`. `ADMIN_PASSWORD` is only used on that first start; to reset a forgotten password later run `docker exec -it <container> python -m app reset-password <username>` (prints a temporary password, signs the user out, and asks for a new one at sign-in).

On the sign-in page, **Reset password** lets a user request a one-time code sent to their saved account email (requires working Gmail SMTP). Paste the code into the reset form and choose a new password. Codes expire in 15 minutes, cannot be reused, and are invalidated by changes to the account email or password, revocation, or account expiry settings. Resetting signs out existing sessions and leaves two-step sign-in enabled. Changing your email in Settings now requires your current password because it is also used for recovery. If no email is saved or email delivery is unavailable, use the administrator or server reset command above.

Put it behind an HTTPS reverse proxy (Caddy, Traefik, nginx, Cloudflare Tunnel) before giving others access, then set `COOKIE_SECURE=true` and `BASE_URL=https://…`.

QNAP: `docker compose -f compose.qnap.yaml pull && docker compose -f compose.qnap.yaml up -d` (uses the published image and `QNAP_DATA_DIR`).

Both Compose files run with a read-only root filesystem, dropped capabilities, `no-new-privileges`, bounded memory and PIDs, an init process and rotated logs.

## Two-step sign-in

Under **Settings → Set up two-step sign-in**, any account can require a 6-digit code from an authenticator app (Google Authenticator, Microsoft Authenticator, 1Password, Authy…) after the password: scan the QR code, enter a code, and save the 8 one-time recovery codes. Admins are reminded on the Admin page until it's on. The secret is stored encrypted, codes can't be reused, and 3 wrong codes send you back to the password. Lost phone: use a recovery code, ask another admin (**Admin → user → Turn off two-step sign-in**), or on the NAS run `docker compose exec watcher python -m app reset-2fa <username>`.

## Southwest sessions

Each user uploads their own signed-in session under **Settings → Southwest session**, either:

- **Cookie export:** sign in at southwest.com, export cookies as JSON with a browser extension such as Cookie-Editor, and paste it; or
- **Helper script:** `python -m app swa-login` on a desktop with this repo and Playwright installed opens a browser, you sign in, and it writes `storage_state.json` to upload.

Only `southwest.com` cookies are kept. Sessions are encrypted with a key derived from `SECRET_KEY` (or `/data/secret.key`). Refreshed cookies are saved after each successful run. Without a session, searches run signed out (prices still show, but points prices are not account-specific).

### Automatic sign-in (optional)

Instead of re-uploading a session when it expires, users can save their Rapid Rewards username and password under **Settings → Automatic sign-in**. Before each run the worker opens Southwest's home page in that user's own browser profile (this is also the warm-up visit):

- **Still signed in:** nothing more to do. Thanks to the persistent profile and **Remember me**, this should be the usual case.
- **Signed out:** it signs in with the same human-like flow as `login-test`, then searches as that user and saves the refreshed session.
- **Verification code:** the user gets an email and a banner in the app, enters the code on the **Verify** page within `SWA_CODE_WAIT_SECONDS` (10 minutes), and the waiting browser finishes signing in. If no code arrives, it stops cleanly and asks again on the next day's run. Codes are deleted once used.

Guard rails, so automation never locks an account:

- At most **one** automatic attempt per user per day; **Try sign-in now** in Settings allows up to three a day and runs no searches.
- A **rejected password turns it off immediately** and emails the user; **two other failures in a row** (blocked, page not recognised, timeout) turn it off too.
- Credentials are encrypted like sessions (key from `SECRET_KEY` / `/data/secret.key`) and never shown back; users should use a password unique to Southwest.
- `SWA_AUTO_LOGIN=false` turns the feature off for everyone. Each attempt's screenshots and logs are kept under `/data/debug/signin/`.

While a sign-in waits for a code, the worker holds that user's browser open, so other users' runs wait too (at most the code timeout).

## Time zone check

Every site can read the browser's time zone, and bot detection compares it with the location of the IP address the request comes from. A server in Texas whose browser says `UTC` (Docker's default) looks like a bot or a proxy.

On start, `serve` and `login-test` look up this machine's public IP time zone (ipinfo.io, falling back to ipapi.co and worldtimeapi.org) and compare it with the browser's time zone (`SWA_TIMEZONE`, else `TZ`, else the system zone). The UTC offsets must match now and six months from now, so both standard and daylight time agree; a different zone name with identical offsets is fine.

- **Mismatch:** the app refuses to start and prints the fix, e.g. `Set TZ=America/Chicago`. The container waits 60 s before exiting so a restart policy doesn't hammer the lookup services.
- **Lookup unavailable:** a warning; the app starts.
- **Admin page** shows the result. `python -m app check-tz` runs the check on its own (exit code 2 on a mismatch).
- `SWA_SKIP_TZ_CHECK=true` turns it off.

## Version and About

The header shows the build next to the app name: `v1.2.3` for releases, `dev <commit>` for local builds. Clicking it opens the **What's new** dialog (release notes bundled at release time, the same dialog as password-lab); the **About** link in the nav opens the About dialog (version, commit, build time, server start time, release notes, "Report a problem", Copy details). Builds without release notes (and the sign-in page) keep the label opening About. The release workflow passes `APP_VERSION`, `GIT_SHA` and `REPOSITORY` to the Docker build; local `docker compose` builds read the commit from `.git`.

## Test automated sign-in on your machine

`python -m app login-test` signs in to southwest.com with your credentials using exactly what the app uses: real Chrome with the hardened launch settings, a persistent profile, and human-like mouse, typing and reading behaviour. Run it on your own computer to see whether Southwest lets an automated sign-in through.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
playwright install chrome        # or: playwright install chromium (Linux arm64)
cp .env.example .env             # set SWA_USERNAME and SWA_PASSWORD (or omit SWA_PASSWORD to be prompted)
python -m app login-test
```

A Chrome window opens and you can watch it:

1. Opens southwest.com and looks around for a few seconds.
2. Clicks **Log in**, types your username (with the occasional corrected typo) and password (no typos), and submits with the form's own button.
3. Reports one of: `SUCCESS`, `ALREADY_SIGNED_IN` (the saved profile still has a session), `MFA_REQUIRED`, `BAD_CREDENTIALS`, `BLOCKED`, `NOT_FOUND` or `TIMEOUT`. The exit code is 0, 2, 3, 4 or 5 respectively.

- **Verification code:** if Southwest asks for one, the script prompts for it in the terminal and types it in. If Southwest first asks *how* to send the code, pick in the window and press Enter in the terminal.
- **On success** it saves `storage_state.json`, which you can upload in the app under **Settings → Southwest session**.
- **Every step is recorded** in `data/login-test/<timestamp>/`: numbered screenshots, `steps.log`, and `network.log` (Southwest request paths and status codes only; no bodies, query strings or credentials). If it fails, those files show exactly where.
- **The profile persists** in `data/profiles/login-test`, so a second run is a returning device and may skip the verification code. `--fresh` starts over as a new device.

| Option | Effect |
|---|---|
| `--fresh` | Empty profile (new device) |
| `--server` | Hidden virtual display like the container (Linux, needs `xvfb`) |
| `--keep-open` | Leave the window open at the end |
| `--no-assist` / `--no-prompt` | Never pause for help / never ask for a code (unattended behaviour) |
| `--save-state FILE` | Where to save the session on success |

Don't run it over and over if it fails: repeated failed sign-ins can lock the account. Element detection uses several strategies per field (accessible labels and roles first, then CSS) because Southwest's markup isn't documented; it's tested against a local fake airline site (`tests/fake_swa/`) for success, saved-profile, verification-code, wrong-password and blocked flows.

## Configuration

Admins can edit every setting under **Admin → Settings (.env)**. It saves the `.env` file the container starts with, rewriting it with every setting grouped and explained (unchanged defaults stay as commented lines; settings it doesn't know are kept at the end), so it's still easy to edit by hand. The compose files mount that file into the container at `/config/.env` (`ENV_FILE`, default `./.env`); the app's user (uid 1000) needs write access to it (on the NAS: `chmod 666 .env`). Secrets are never shown: leave them blank to keep them. Changes apply after **Restart app** on that page (the container's restart policy brings it back); the *Docker* settings (image, port, folders) are shown read-only: change them in the `.env` on the NAS and run `docker compose up -d`, so a stolen admin sign-in can't switch the image the NAS runs.

| Variable | Default | Purpose |
|---|---|---|
| `ADMIN_USERNAME` / `ADMIN_PASSWORD` | `admin` / random | First admin, created on first start only |
| `BASE_URL` | `http://localhost:8080` | Used in email links |
| `COOKIE_SECURE` | `false` | Set `true` behind HTTPS (also sends HSTS, so browsers stop using plain HTTP for a year) |
| `FORWARDED_ALLOW_IPS` | `127.0.0.1` | Reverse proxy address(es) whose `X-Forwarded-For` is trusted, so sign-in limits (10 failures per address, 5 per username, per 15 min) see each visitor's real address. A warning is logged when an untrusted proxy is seen |
| `SECRET_KEY` | auto (`/data/secret.key`) | Encrypts stored Southwest sessions; keep stable |
| `GMAIL_USER`, `GMAIL_APP_PASSWORD` | — | Alert sender ([app password](https://myaccount.google.com/apppasswords), needs 2FA) |
| `SWA_DAILY_AT`, `TZ` | `07:20`, `UTC` | Daily run time. **`TZ` must match where the server's internet connection is** (checked at start) |
| `SWA_SKIP_TZ_CHECK` | `false` | Skip the start-up time zone check (e.g. behind a VPN you trust) |
| `SWA_DAILY_JITTER_MINUTES` | `45` | Each day starts at a random time within ± this of `SWA_DAILY_AT`; users run in a shuffled order |
| `SWA_ROTATE_DATES` | `true` | Scheduled runs search dates by how far away they are: within 2 weeks daily, within 45 days every 2 days, within 4 months every 3, further every 5 (watches with 8 or fewer dates: all daily). Dates whose calendar price hasn't changed and that were searched in the last 3 days are skipped. Interest follows the prices: a date whose cheapest fare hasn't moved for 7 days is searched half as often (14 days: a third; dates within 10 days stay daily), and the dates of a new deal are looked at again at the next check-in (at least 4 h later) for 36 h. *Search now* always searches everything |
| `SWA_DAILY_PAGE_BUDGET` | `12,24` | Page loads per account per day (a random number in the range, fixed for the day); the nearest dates are kept when a run wouldn't fit. Also capped by the user's daily search limit. `0,0` = no budget |
| `SWA_VISIT_SEARCHES` | `4,9` | A run is split into visits of this many page loads (random each visit); the browser closes between them. `0,0` = one visit per run |
| `SWA_VISIT_BREAK` | `45,150` | Minutes between visits; the next one starts at the home page with the same browser profile. Long watches take hours this way |
| `SWA_HABIT_SLOTS` | `true` | Each user checks at 2–3 habitual times of day, fixed per user (weekdays: morning 6:30–8:45, lunch 12:00–13:30, evening 19:00–21:45; weekends later), moved ±20 min each day. Each check-in is one visit; what's left continues at the next one. Users start at least 20 min apart. With `false`, `SWA_DAILY_AT`, `SWA_DAILY_JITTER_MINUTES` and `SWA_USER_SPREAD_MINUTES` schedule one run a day instead |
| `SWA_USER_SPREAD_MINUTES` | `120` | Each user gets their own usual time within ± this of `SWA_DAILY_AT` (fixed per user), plus the daily jitter; users start at least 20 min apart |
| `SWA_SKIP_DAY_CHANCE` | `0.12` | Chance a user takes a day off from searching (never two days running, never with a booked flight to watch); `0` = every day |
| `SWA_SCHEDULER` | `true` | `false` disables the daily run (manual runs still work) |
| `DEFAULT_MAX_WATCHES`, `DEFAULT_MAX_SEARCHES_PER_DAY` | `5`, `24` | Pre-filled limits for new users |
| `MAX_DATES_PER_WATCH` | `31` | Hard cap on dates per watch |
| `SWA_SEARCH_DELAY` | `15,40` | Random pause range between searches (seconds) |
| `SWA_BLOCK_PAUSE_HOURS` | `36` | If Southwest shows a block or challenge page, or refuses a request with code 403050700 (its bot detection), the run stops immediately and that user's scheduled runs pause this long (they're emailed; *Search now* and a *Resume* button still work). After two 403050700 refusals in a row (no finished run between) the search browser's profile (cache, cookies, history) is also wiped before the next run; one refusal keeps it, since its cookies are how Southwest recognises a returning browser. **Settings → Remove Southwest session** wipes it on demand Each block also logs a **Debug files (zip)** entry: the pages before it, the page at the block, Southwest's answer and every setting with the version (secrets only as set/blank) |
| `SWA_SEARCH_SIGNED_IN` | `false` | Search fares signed in to Southwest (the uploaded session / automatic sign-in). Off: searches run signed out, as a fresh visitor; cash and points prices are the same for anyone, and a signed-out browser is less likely to trip Southwest's bot check (403050700). Turn it on only if your Rapid Rewards account gets targeted offers (account-only promo fares or cardmember discounts) that a signed-out search wouldn't show. Seat checks, check-in and booking lookups never sign in either way. The saved session is kept for when you turn it back on |
| `SWA_FORM_SHARE` | `0.5` | Share of flight-search page loads started from the *Book a Flight* page's form (reached via FLIGHT → Book a Flight; `SWA_BOOK_URL`) (typing airports, date, passengers, ticking *Show fares in points*) like a person, instead of the search address like a bookmark. Falls back to the address for the session if the form doesn't work. `0` turns it off |
| `SWA_CALENDAR` | `true` | Read the low-fare calendar first; search only days whose low can beat the target. Falls back to every date if the calendar can't be read; raw calendar data is saved under `debug/calendar/` |
| `SWA_CALENDAR_DETAIL_DATES` | `6` | Most days (round trip: date pairs) given a full search after the calendar |
| `SWA_HEADLESS` | `false` | `true` runs the browser headless (no Xvfb; more likely blocked) |
| `SWA_BROWSER_CHANNEL` | `auto` | `auto` = Google Chrome if installed, else Chromium; or `chrome`, `chromium`, `msedge` |
| `SWA_HUMANIZE` | `true` | Home-page warm-up and mouse/scroll/dwell behaviour around searches |
| `SWA_GPU` | `false` | Render with the host's Intel/AMD GPU (Mesa Vulkan through ANGLE) instead of Chrome's software renderer, which sites can recognise. Pass the device in (`devices: [/dev/dri:/dev/dri]`) and make it usable by the container's user (QNAP: `chmod 666 /dev/dri/renderD128`, again after each reboot). `python -m app selftest` prints the WebGL renderer it got |
| `SWA_GPU_DEVICE` | `/dev/dri/renderD128` | The GPU render node used with `SWA_GPU` |
| `SWA_TIMEZONE` | container `TZ` | Browser time zone; match where the server's IP is |
| `SWA_AUTO_LOGIN` | `true` | Allow users to turn on automatic sign-in |
| `SWA_CODE_WAIT_SECONDS` | `600` | How long a sign-in waits for a verification code |
| `SWA_EMAIL_WARNINGS` | `off` | `warnings` emails the admins about every log warning and error, `errors` only errors, with the browser screenshot and any raw JSON the entry mentions attached (files over 5 MB are left on the Log tab). The same message goes out at most once an hour, and at most 12 such emails an hour |
| `SWA_SEAT_CC_ADMINS` | `true` | Seat watch emails (each seat change, the summary, plane changes) go to the watch's receipt email, copying the watch's owner and, when this is on, the admins |
| `SWA_PAGE_WATCH` | `true` | Email the admins when a Southwest page the app works on changes: an element it relies on is missing (form fields, seat buttons, the trip page's seat link), the page's form controls/landmarks differ from the last time (a heads-up for a redesign), or a step didn't go as expected (a seat that didn't stick, fare data the parser doesn't know). Screenshot and the page's HTML attached; once per change, again after a week if it persists |
| `SWA_STALE_HOURS` | `26` | Email the admins (once) when no search run has finished for this long while watches are active; `0` turns it off. `/health` (also `/healthz`, used by the container's health check) returns 503 if a worker thread has stopped or a worker loop has hung (no tick for 10 min seats / 40 min housekeeping). A hung loop also makes the app exit, when no search or seat check is running, so `restart: unless-stopped` brings up a fresh one (Docker doesn't restart merely unhealthy containers) |
| `SWA_DIGEST_AT` | `18:00` | When daily/weekly digests are emailed (each user picks *each deal*, *daily digest* or *weekly digest* under Settings → Alerts) |
| `SWA_BACKUP_KEEP` | `7` | Copy the database to `data/backups/app-YYYY-MM-DD.db` once a day (taken safely while the app runs) and keep this many; `0` turns it off. Restore: stop the container, copy a backup over `data/app.db`, start it |
| `SWA_BACKUP_COPY_DIR` | *(blank)* | Also copy each daily backup to this folder **inside the container**, so a NAS failure doesn't take the history with it. Mount a second disk or a cloud-synced share there (e.g. `- /share/USBDisk1/swa-backup:/backup` in `volumes:` and `SWA_BACKUP_COPY_DIR=/backup`; writable by uid 1000). Copies missed while it was unmounted catch up on the next check; errors are logged (and emailed with `SWA_EMAIL_WARNINGS`). Restoring on another machine also needs `data/secret.key` (or `SECRET_KEY`), kept somewhere safe separately |
| `SWA_BACKUP_COPY_KEEP` | `30` | Backups kept in `SWA_BACKUP_COPY_DIR` |
| `SESSION_DAYS` | `14` | Web sign-in lifetime |

## Run without Docker

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt && playwright install --with-deps chromium
cp .env.example .env && set -a && . ./.env && set +a
SWA_DATA_DIR=./data python -m app serve
```

On a desktop, Chromium opens in a visible window; on a headless Linux server the app starts Xvfb itself (`apt install xvfb`).

## When searches fail

- Users see "Searches failed" on their dashboard and get an email; the usual fix is uploading a fresh session.
- `unrecognized response shape` in the logs means Southwest changed its page data: inspect `/data/debug/*.json` and adjust `parse_flights()` / `lowest_fare()` in `app/swa.py`.

## Development

```bash
pip install -r requirements-dev.txt
ruff check . --select F && pyflakes app scripts tests
pytest -q
```

Tests cover parsing, filters, ¢/pt, scheduling, the worker (with a fake browser), sign-in, password change, watch CRUD and ownership, limits, revoke/restore/expiry, CSRF, session encryption and login rate limiting.

CI runs the tests, validates both Compose files, builds the image, starts it hardened, checks `/health`, signs in to the admin panel, launches Chromium inside the container, and fails on fixable high or critical vulnerabilities (Trivy). Actions and the base image are pinned by SHA/digest; Dependabot keeps them current.

## Releasing

1. Merge to `main`.
2. `git tag v1.2.3 && git push origin v1.2.3`
3. The Release workflow checks the tag is on `main`, reruns CI, publishes a multi-arch image (`ghcr.io/dwightmulcahy/swa-fare-watcher` by default, or Docker Hub when `DOCKERHUB_USERNAME` and `DOCKERHUB_TOKEN` are set) and creates a GitHub Release with Conventional Commit notes.

## License

[MIT](LICENSE)

## Email trouble

Run `python -m app test-email` (Docker: `docker compose exec watcher python -m app test-email`). It checks both Gmail ports (465 SSL and 587 STARTTLS), logs in, and sends a test message, saying exactly what failed. Alerts try 465 first and fall back to 587 automatically.

## Airport data

`app/static/airports.json` (airport names and the Southwest network, for names and suggestions in the form) is built from [OurAirports](https://ourairports.com/data/) (public domain) by `python scripts/build_airports.py`. Rerun it to refresh; edit `SOUTHWEST` in that script when Southwest adds or drops airports.
