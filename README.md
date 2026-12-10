# qrsearch: a Qatar Airways Avios saver award indexer

`qrsearch` logs in to your Qatar Airways Privilege Club account in a real browser window and
keeps an index of **saver award availability** for whole route networks: every date in the
booking window, every route in your groups. Out of the box it covers **every North American
gateway to every Asian destination**, including connections through Doha (for example JFK→BKK
or SEA→MLE), not just flights into Doha. You can add any other routes.

Then it answers questions like "which dates have two business saver seats from any US gateway to
Bangkok in March?" in a second, from the local index, without touching the website.

```
qrsearch find --from NA --to SOUTHEAST_ASIA --start 2027-03-01 --end 2027-03-31 --min-seats 2
```

> [!WARNING]
> **Read this first.**
> - **It can't log in to the live site right now (tested December 2026).** Qatar's login page
>   checks visitors with Akamai bot detection (alongside Cloudflare and reCAPTCHA). Akamai flags
>   the browser that qrsearch controls, and the page then silently withholds the login: you click
>   "Log in", the page greys out and nothing else happens. qrsearch does not try to get around
>   bot protection, so until Qatar's login accepts it, it can't log in or search.
> - Automated searching may break Qatar Airways' terms of use. Your Privilege Club account and
>   your IP address could be restricted or closed. You use this tool at your own risk. It runs
>   at a slow, human pace by default (about 1,500 searches a day, with breaks), it does not try
>   to hide that it is automated, and it stops when the site starts refusing it. Don't raise the
>   limits much.
> - This project has nothing to do with Qatar Airways.
> - Its searching was built and tested against a mock copy of the booking flow, because the live
>   site's search couldn't be tested past the blocked login. Run the sanity checks under
>   [First run](#first-run) before you trust the index. The site's internal requests change
>   from time to time; see [When results look wrong](#when-results-look-wrong).
> - Award space changes all the time. Always re-check on qatarairways.com before you transfer
>   points. Transfers into Avios usually can't be reversed.

## How it works

- **A real, logged-in browser.** `qrsearch` drives Google Chrome (or Chromium) with its own
  saved profile, so you log in once and the session is kept. With your login in a `.env` file it
  can also log back in by itself when the session expires.
- **It searches the way the website does.** The first search loads the real award booking page
  and records the site's own API request. Later searches replay that request inside the
  page (`mode = "auto"`), which is faster and lighter than loading the page each time. Every 40th
  search still loads the real page, to keep the learned request current.
- **Saver vs Flexi.** Qatar's 2026 award pricing has saver tiers (Off-Peak and Peak, plus
  occasional Privilege Deals at up to 25% off) and Flexi fares at twice the Off-Peak price. Only
  saver fares count as availability. The fare's own label decides when there is one; otherwise
  the price is compared with the route's saver baseline. `find --all-tiers` shows Flexi too.
- **Connections through Doha, at a tenth of the searches.** Searching every origin-destination
  pair is 14 × 50 = 700 searches per date. Instead, the `na-asia` group indexes the 14 legs
  into Doha and the 50 legs out of it (64 searches per date) and stitches legs that connect at
  DOH (60 minutes to 24 hours) into itineraries. Then it spends a daily budget of end-to-end
  searches confirming the best stitched itineraries, because a saver seat on each leg doesn't
  always mean the through itinerary prices as one saver award. Results carry a status:

  | Status      | Meaning |
  |-------------|---------|
  | `confirmed` | An end-to-end search offered this itinerary as a saver award. Its Avios price is the real through price. |
  | `likely`    | Both legs show saver space, but no end-to-end search has checked it yet (or the check is older than the legs). The price shown is the two legs added up, marked `~`. The through price is usually lower. |
  | `split`     | An end-to-end search did not offer it as one saver award. You might still book the legs separately. Hidden unless you ask (`--include-split`). |

- **Most overdue first.** The indexer always searches whatever is most overdue against its
  refresh target: dates never searched count as very overdue, dates in the next three weeks are
  due daily, and the rest weekly. It pauses between searches, takes breaks, waits at the hourly
  limit and stops at the daily one, and picks up where it left off. You can stop it at any
  time.
- **Optional: the award calendar.** If you teach it the award calendar request
  (`qrsearch learn calendar`), it uses the monthly calendar to skip dates with no award seats
  at all.

## Install

You need Python 3.11 or newer, and Google Chrome (or Playwright's Chromium). Check your Python
with `python3 --version`. On a Mac, the built-in `python3` is usually 3.9, which is too old (pip
then fails with `File "setup.py" or "setup.cfg" not found`). Install Python 3.13 from
[python.org](https://www.python.org/downloads/macos/) or with Homebrew (`brew install python@3.13`),
and use `python3.13` instead of `python3` below.

```bash
git clone https://github.com/mks9467/points.git
```

```bash
cd points
```

```bash
python3 -m venv .venv
```

```bash
source .venv/bin/activate
```

```bash
pip install -e .
```

`qrsearch` uses your installed Google Chrome by default (`[browser] channel = "chrome"`). To
use Playwright's own Chromium instead, set `channel = ""` in `config.toml` and run:

```bash
playwright install chromium
```

## First run

Do these in an empty folder for your data (or in the repository folder: `config.toml`, `.env`
and `data/` are git-ignored).

1. **Create the config:**

   ```bash
   qrsearch init
   ```

   This writes `config.toml` and a `.env` template. Putting your Privilege Club email (or
   membership number) and password into `.env` is optional. It lets `qrsearch` log back in when
   the session expires, so long runs don't stop. The file is created readable only by you; never
   commit or share it. Without it, you log in by hand.

2. **Log in once:**

   ```bash
   qrsearch login
   ```

   A Chrome window opens on the Privilege Club login page. Log in, and complete any captcha or
   one-time code in the window. The session is saved in `data/browser-profile`.

3. **Sanity-check one search** against the website:

   ```bash
   qrsearch search JFK-BKK +45
   ```

   It loads the award booking page for JFK→BKK 45 days from today and prints every award fare
   it found, with tier, Avios, taxes, seats and flights. Search the same route and date on
   qatarairways.com yourself and compare. Then check that the replayed API request agrees with
   the page:

   ```bash
   qrsearch learn offers --route JFK-BKK
   ```

4. **Optional: learn the award calendar**, so the index can skip empty dates:

   ```bash
   qrsearch learn calendar --route JFK-DOH
   ```

   The browser opens the Privilege Club award flight finder. Search one way JFK to Doha for
   any month there; `qrsearch` records the calendar request and checks that it can replay it.

5. **See the plan:**

   ```bash
   qrsearch plan
   ```

   For the default group this prints something like:

   ```
   Group na-asia: 700 origin-destination pairs, legs via DOH + end-to-end checks; business
     64 routes x 356 days = 22,784 route-dates; refresh targets need ~4,462 searches/day
   22,834 searches due. At your [rate_limit] settings qrsearch runs ~1,500 a day, so this takes ~15.2 days.
   ```

   So the first full pass over a year of dates takes about two weeks at the default pace. After
   that, refreshing everything at its target interval would need about three times the daily
   limit, so the most overdue dates go first and each date is re-checked about every three times
   its target (near-term dates about every three days, the rest about every three weeks).
   Narrow the groups (fewer destinations, a shorter date range) to refresh faster.

6. **Build the index:**

   ```bash
   qrsearch index
   ```

   Keep the browser window open; you can minimise it. Stop with Ctrl-C and run the command
   again to continue. To keep the index fresh around the clock, waiting out the daily limit
   instead of stopping:

   ```bash
   qrsearch index --forever
   ```

   Other options: `--hours 6`, `--max-searches 200`, `--group NAME`, and `--non-interactive`
   (never wait for you at the keyboard: log in from `.env` or stop).

## Using the index

Saver dates on one route, best option per day:

```bash
qrsearch find JFK-BKK
```

Everything from North America to Southeast Asia in March 2027 with two seats, under 120,000
Avios:

```bash
qrsearch find --from NA --to SOUTHEAST_ASIA --start 2027-03-01 --end 2027-03-31 --min-seats 2 --max-avios 120000
```

`--from` and `--to` take airport codes or regions, comma-separated (`JFK,BOS`, `SOUTH_ASIA,-KHI`).
Other options: `--cabin`, `--confirmed-only`, `--include-split`, `--all-tiers`,
`--all-options`, `--format csv|json`, `--limit 0` (show all rows).

Month grids for one route (● confirmed saver, ◐ both legs saver, ○ legs saver but not as one
award, · searched with no saver, blank: not searched yet):

```bash
qrsearch calendar SEA-MLE --months 6
```

Saver space that opened or closed recently:

```bash
qrsearch changes --since 7d --kind opened
```

An HTML overview with a heat map of every destination by date, a table view with CSV download,
and recent openings:

```bash
qrsearch report
```

It writes `data/report.html`, which you open in your browser. Hover over a day for the options,
click it to list them, or use the arrow keys.

Login state, learned requests, recent searches and coverage per group:

```bash
qrsearch status
```

### Notifications

Set a webhook in `config.toml` to be told when saver space opens while the indexer runs:

```toml
[notify]
webhook_url = "https://ntfy.sh/your-private-topic-name"
kind = "ntfy"                   # ntfy | discord | slack | json
cabins = ["business"]
min_seats = 2
destinations = ["SOUTHEAST_ASIA", "MLE"]   # empty = everywhere in your groups
```

You get a message when a route's saver space opens after an earlier search found none, and when
a newly opened leg completes a connection through Doha. A leg into or out of Doha alone is only
reported when your filters name DOH. Send a test message with:

```bash
qrsearch notify-test
```

## Searching other routes

Groups in `config.toml` say what to index. The default:

```toml
[[groups]]
name = "na-asia"
origins = ["NORTH_AMERICA"]
destinations = ["ASIA"]
mode = "legs"           # legs via the hub, stitched, plus end-to-end checks
hub = "DOH"
cabins = ["business"]   # economy, premium, business, first
directions = "outbound" # outbound | inbound | both
verify = true
```

Add as many as you like. `qrsearch index` runs every enabled group;
`qrsearch index --group us-europe` runs just one. Two examples:

```toml
# Every date, every pair searched end to end (no stitching).
[[groups]]
name = "us-europe"
origins = ["JFK", "BOS", "IAD"]
destinations = ["EUROPE"]
mode = "od"
cabins = ["business"]

# Both directions, a fixed date range, economy, and only when named on the command line.
[[groups]]
name = "japan-summer"
origins = ["NA"]
destinations = ["NRT", "HND", "KIX"]
mode = "legs"
verify = true
cabins = ["economy"]
directions = "both"
start = "2027-06-15"
end = "2027-08-31"
enabled = false
```

Use `mode = "od"` for a few pairs, or for routes that don't connect through Doha. Use
`mode = "legs"` for many-to-many networks through Doha.

Built-in regions: `NORTH_AMERICA` (`NA`), `ASIA` (East, Southeast, South and Central Asia),
`EAST_ASIA`, `SOUTHEAST_ASIA`, `SOUTH_ASIA`, `CENTRAL_ASIA`, `MIDDLE_EAST`, `EUROPE`, `AFRICA`,
`OCEANIA` and `SOUTH_AMERICA`. List them, or the airports in one:

```bash
qrsearch regions
```

```bash
qrsearch regions SOUTH_ASIA
```

Define your own in `config.toml`. A region can mix codes and other regions, and `-XXX` leaves
an airport out:

```toml
[regions]
FAVOURITES = ["BKK", "HKT", "SIN", "HKG", "NRT", "HND", "ICN", "MLE"]
ASIA_NO_PK = ["ASIA", "-KHI", "-LHE", "-ISB", "-PEW", "-MUX", "-SKT"]
```

Any IATA code works in a group, even one that isn't in a built-in region.

## Pace and limits

The `[rate_limit]` defaults: 8–15 seconds between searches, at most 240 an hour and 1,500 a
day, a two-minute break every 40 searches, and exponential backoff after errors. The indexer
stops after 6 errors in a row, when it can't log back in, or when the site shows an "access
denied" page. With `--forever` it cools down for three hours and tries again instead, and stops
after three blocks in a row.

`[index]` sets the refresh targets: dates within 21 days are re-checked every 24 hours, others
every 7 days, and `verify_per_day = 200` end-to-end confirmations a day are spent on stitched
connections. `qrsearch plan` shows what any change does to the schedule.

## When results look wrong

- **Compare one search with the website**: `qrsearch search ROUTE DATE --mode ui` loads the
  real page, and `--mode api` uses the learned request. `--json` prints everything parsed.
- **Save what the site sent**: `qrsearch capture ROUTE DATE` loads the booking page and saves
  every API response (with cookies and auth headers redacted) under `data/captures/`. Check them
  before sharing; they can contain your name and member details.
- **Learn requests again**: after the site changes, `qrsearch forget offers` (or `calendar`, or
  `all`) drops a learned request so the next search learns it from the real page again.
- **Re-read stored responses**: after updating `qrsearch`, run `qrsearch reparse` to run the
  new parsers over the stored raw responses (`[index] keep_raw`) without searching again.
- **When the site moves pages**: the URLs `qrsearch` uses are settings in `[site]`
  (`login_url`, `member_check_url`, `award_calendar_url`, `search_url`, and the patterns that
  recognise the API responses), so you can fix them without code changes.
- **Saver or Flexi wrong?** Adjust the label patterns and price ratios in `[classify]`, then run
  `qrsearch reparse`.

## Commands

| Command | What it does |
|---------|--------------|
| `init` | Write `config.toml` and a `.env` template in the current folder |
| `login [--check]` | Log in to Privilege Club in the browser window (once; the session is kept) |
| `learn offers\|calendar` | Learn the site's search or award calendar request |
| `search ROUTE DATE` | Search one route now and print every award fare (`DATE`: `2027-03-15`, `2027-03-01..2027-03-07` or `+45`) |
| `capture ROUTE DATE` | Save every API response the booking page makes, for debugging |
| `plan` | Show what `index` would search next and how long it will take |
| `index` | Build and refresh the index (resumable) |
| `find` | Query saver availability |
| `calendar ROUTE` | Month grids of saver availability for one route |
| `changes` | Saver space that opened or closed recently |
| `report` | Write the HTML overview |
| `status` | Login, learned requests, recent searches, coverage |
| `reparse` | Re-run the parsers over stored responses |
| `forget offers\|calendar\|all` | Drop a learned request |
| `regions [NAME]` | List regions, or the airports of one |
| `notify-test` | Send a test notification |

Global options: `--config PATH` (or `$QRSEARCH_CONFIG`), `-v` for debug logging.

## Files and privacy

Everything stays on your computer, under `data_dir` (default `data/` next to `config.toml`):

- `qrsearch.db`: searches, fares, saver state per route and date, and change events (SQLite)
- `browser-profile/`: the browser profile with your logged-in session; treat it like a password
- `captures/`: responses saved by `qrsearch capture`
- `report.html`: the latest report

Your password is read only from the environment or `.env`, and is typed only into the
qatarairways.com login form. Notifications go only to the webhook you configure.

## Development

```bash
pip install -e '.[dev]'
```

```bash
python -m pytest
```

The end-to-end tests run the real indexer against a local mock of the login, booking page and
award APIs in `tests/mock_site/`. They need Chromium; point `QRSEARCH_TEST_BROWSER` at a
Chromium or Chrome binary if it isn't at `/opt/pw-browsers/chromium`, otherwise they are skipped.
