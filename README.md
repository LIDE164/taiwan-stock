# Taiwan Stock Quant Radar

Streamlit-based Taiwan equity scanner with scheduled post-close ranking, technical analysis, and strategy backtesting.

## Run locally

1. Use Python 3.14, matching CI and the generated dependency lock.
2. Copy `.streamlit/secrets.example.toml` to `.streamlit/secrets.toml` and fill in the required credentials.
3. Install pinned dependencies with `python -m pip install -r requirements.lock`.
   For the optional Shioaji futures quote source, also install
   `python -m pip install -r requirements-broker.txt`.
4. Start the app with `streamlit run test.py`.

Never commit `.streamlit/secrets.toml`; it is intentionally ignored by Git.

## Daily scan

### Local primary and free GitHub backup

Windows Task Scheduler can run the existing scan and price-notification CLIs
while this computer is on, online and signed in. GitHub's existing schedules
remain an independent backup when the PC is unavailable. See
[local scheduling setup and limitations](docs/local_schedule.md).
No new paid scheduler, AI API, cloud billing, or external credential-sharing
service is introduced. Existing Firebase/account quotas still apply.
The cloud backup remains best-effort: it cannot guarantee hourly delivery while
the PC is off, and missed intraday observations are never backfilled with later
prices. Both execution paths use the same calendar and delivery ledger.
`python local_schedule.py --check` only checks local prerequisites; it does not
send Telegram or write Firestore. Local logs contain bounded status metadata,
not raw provider responses or secrets. A process exit code is not proof of delivery.

Cloud failure alerts distinguish a failed workflow from the dated scan/delivery
state. When dependencies, settings and Firestore are usable, they verify the
saved scan and receipts before saying that the relevant analysis day completed;
otherwise completion remains explicitly unverified. Scan alerts deduplicate by
analysis day (including after-midnight recovery); price alerts keep their existing
per-Taipei-day ledger. Neither resends delivered ranking/price messages. If the
environment or ledger is unavailable, only a safe GitHub log/step summary is
written, with Telegram delivery marked unconfirmed; there is no untracked POST
fallback. GitHub failure emails and Actions remain the diagnostic path for
installation failures, not a guarantee of Telegram delivery.

`.github/workflows/daily_scan.yml` targets 15:17 Asia/Taipei on weekdays, with 16:17 and 22:17 recovery runs (GitHub may delay execution). Monday through Thursday use the top 300 stocks by daily trading volume; Friday expands the same run to 500. `SCAN_LIMIT=300` or `SCAN_LIMIT=500` can explicitly override this for a manual run. The scanner requires the latest TWII bar to match the calendar-verified completed trading date, rejects stock bars from a different date, and uses a 45-minute Firestore lease plus a 40-minute job timeout so a crashed primary run cannot block the recovery schedule.

The configured `CORE_TICKERS` (default `2330,2317,2454`) are always retained without increasing the selected universe size. The Streamlit app only reads `market_data/daily_scan`; it never starts a broad scan from a user session. Large scan rows and tracker positions use schema-v2 manifests with bounded documents in `daily_scan_chunks` and `top10_tracker_chunks`; all readers remain compatible with legacy inline documents and reject missing/partial chunks instead of calculating from incomplete data.

Each daily Top-10 ranking is stored with its complete scan fields in `top10_history/{date}`. Position tracking writes an idempotent OHLC, daily return, holding return, MFE/MAE, rank, score, and action snapshot to `top10_tracking_history/{date}`. New signals can fill only when the current TAIEX bar confirms the signal date as its preceding market session, so exchange holidays do not become false expirations; missing next-session data is never replaced by a later bar. Same-bar exits are resolved only when the daily path makes them observable. An ambiguous entry/exit ordering is frozen as unresolved, not carried as a hypothetical position, and excluded from performance. Each history document also freezes separate schema-v2 and legacy cumulative summaries, so a later exit cannot rewrite an older report.

After a completed ranking, the official daily Top-10 is selected only from records whose saved `Entry_Status` is `現在可執行`, preserving quantitative-score order and assigning a fresh actionable rank from 1 to 10. Score ties prefer validation evidence and lower overheat instead of the largest same-day jump, and each known industry is capped at two names. Execution now separately records source completeness and model reliability, requires minimum backtest/validation evidence, checks official current-snapshot quarterly financial risk and multi-day institutional selling, and rejects bearish-market, weak effective reward/risk, and over-concentrated positions. Waiting-pullback, waiting-volume, and insufficient-condition records never fill an empty slot, so the list can honestly contain fewer than ten stocks. The scanner sends a ranking overview and a detailed execution sheet with entry zone, stop, target, technical win rate, sample/model credibility, and odd-lot position size. Sizing uses the entry-zone high and finds the largest integer share count whose modeled loss is at most NT$5,000 after full-rate buy/sell commissions, minimum commissions, sell tax, and stop slippage; gaps and liquidity can still exceed that estimate. Starting on 2026-08-28, the workflow also sends a daily tracking-performance image built only from saved authentic OHLC records. Independent delivery state records pending, failed, and sent attempts. All three artifacts are attempted even if one fails, and a multi-page performance retry resumes only unsent pages; `python scanner.py --resend-telegram` intentionally sends them again.

The Telegram link bot accepts a Taiwan stock code, name, or `/stock <code>` from the allow-listed `TELEGRAM_CHAT_ID` and replies with a button linking directly to that stock's Streamlit analysis page. The webhook uses a transactional processing lease with bounded retries and 30-day TTL metadata. The five-minute GitHub Actions poller remains a fallback, checkpoints each handled update, and safely exits without deleting an active webhook. The production Streamlit URL is the default, and the optional repository variable `ANALYSIS_BASE_URL` can override it after an app-domain change. The app resolves both `?stock=2330` and URL-encoded `?query=台積電`, while ambiguous names request a ticker instead of silently opening the wrong stock.

Historical gaps can be audited with `python backfill_top10.py` and applied only after reviewing the dry-run with `python backfill_top10.py --apply`. The tool backs up the current tracker, enriches archived rankings only with matching historical OHLC, and creates explicit `missing`, `partial`, or `unverified` date records when the original ranking cannot be recovered. It never recalculates a past ranking with present-day fundamentals.

## Data integrity

The app does not generate substitute market values when a required source fails. Missing revenue, institutional flow, quotes, and backtest samples remain missing in storage and display as `--` or `資料不足`, rather than `0`. A score is emitted only when every required technical field is present and finite. Historical snapshot mode truncates OHLCV to the requested date, uses a date-scoped cache, and does not reuse current macro, revenue, or institutional data. Rule-based risk and valuation indicators are labeled as heuristics, not probabilities or market consensus.

## Independent trading research workspace

### Automatic daily Telegram research

After the existing ranking and performance images, the same completed scan now
also produces a **separate three-facet pros/cons summary**. It takes the saved new/legacy
comparison list (up to 20 names), explicitly labels each version, independently
checks cost-aware sizing and risk/reward, and reports daily/completed-week
technicals, current-model research backtests, dated official announcements,
candidate concentration and a manual session checklist. Legacy candidates never
become current-rule approvals, and the existing tracking rules are unchanged.
An empty list remains empty. Below 30 completed research trades, the report does
not publish a precise headline win rate; original image metrics remain unchanged.

Telegram retains the existing conditional buy/no-buy conclusion but replaces
generic reasons with **技術面、籌碼面、基本面** advantages and limitations,
one short line for each facet, plus dates, version labels and the analysis link.
Only aligned, dated technical
observations and complete current institutional totals are interpreted; missing
or stale inputs stay explicitly unknown, not zero or bearish. Revenue changes
require the expected reporting period; quarterly financial risks remain separate
from revenue growth. Positive EPS without a usable period is not treated as an
advantage. No unsupported advantages or disadvantages are invented to balance
the presentation. A favorable fact is not a new-rule execution approval.

The full six-part calculations and `format_detailed_research_messages()` remain
available for audit; Telegram does not repeat the full indicators or session
checklist. The independent `research_decision.py` rule checks still determine
the conclusion; favorable facet facts never override those checks.
The summary changes neither ranking
and tracking rules nor the existing ranking/performance images. Historical or
undated reports are explicitly marked, and no order quantities are issued here.

Technical inputs stop at the analysis date. Newly queried announcements have a
separate retrieval/publication time and are never inserted into historical tests.
The candidate list is **not** the user's portfolio: personal weights, portfolio
stress loss and hedge quantities remain unavailable without actual holdings.
No paid AI API or broker orders are used. Prices are not intraday approvals.

The fourth artifact has its own `notifications/daily_research_<date>` state,
transactional lease, frozen message parts and confirmed Telegram message IDs.
Scheduled retries skip confirmed parts without recomputing the news or report.
An ambiguous POST/timeout stops automatic resends and requires confirmation;
an explicit `--resend-telegram` intentionally requests another delivery.
Research failures do not prevent the original three artifacts from being tried.

### Prediction-list hourly Telegram prices

`prediction_prices.yml` tracks the same new/legacy union used in the prediction
image, frozen on first use in `prediction_watchlists/<forecast-date>`. It never
re-scores stocks, replaces them intraday, changes entry approval, or writes to
ranking/performance records. The prior scan must be completed and its next
verified trading session must be today; stale lists and unknown calendar years
are rejected. Empty prediction lists do not generate hourly empty messages.

Taipei-time targets are **09:05 opening**, **10:05 / 11:05 / 12:05 / 13:05**
intraday and **13:35 closing**. The :20 attempts are deduplicated backups, not
additional notifications. A 09:35 opening retry covers the public quote source's
roughly twenty-minute delay; before then an entirely missing opening report
waits. Closing data is retried at 13:50, 14:05 and 14:20;
before 14:05 an unconfirmed close waits, then remaining missing closes are
explicitly reported as unconfirmed. GitHub Actions may queue/delay scheduled
runs, and public quotes can also lag; exact on-the-minute delivery is not
guaranteed. Messages carry actual quote and retrieval times. Holidays/weekends
are skipped; emergency closures yield no fabricated prices.

Each stock shows that day's reported open, latest/confirmed closing price,
change from open and (when verified) previous close, with its source and timestamp.
Each message page also shows TAIEX (`^TWII`): its reported open, latest or
confirmed closing index, and point/percentage change from the verified previous
session. The free public source can be delayed (around twenty minutes was
observed); the index has its own timestamp and delay label. An unavailable index
is shown as missing without blocking stock notices. It is not a selected stock,
does not change rankings or entry conditions, and does not generate a separate
notice when the prediction list is empty. Existing sent slots are not resent.
No prior close, bid/ask midpoint, or predicted price substitutes for missing
market data. Delayed observations are labeled. Each day/slot has a separate
`notifications/prediction_prices_<date>_<slot>` receipt record and transactional
lease; changing prices never bypass deduplication. Ambiguous POST results stop
automatic repeats. Failed explicit rejections resume only unsent message parts.

`python prediction_notifications.py` is a read-only preview; `--send` delivers
the current slot using the existing Firebase and Telegram secrets. Missed hours
are not reconstructed using later prices. New scheduling needs no new data or
AI subscription; the existing hosting/Actions account's limits still apply.

Scheduled runs that miss an eligible delivery window now fail visibly instead
of reporting a successful `outside_session` skip (normal holidays and manual
previews still skip). The failure step sends a separate operational warning at
most once per Taipei date, using `notifications/prediction_health_<date>` and
the same confirmed-receipt/uncertain-delivery safeguards. If Firestore is down,
the warning also fails closed; check the failed Actions run rather than assume
Telegram was notified. No warning means no guarantee that a scheduler fired.
Original prediction images remain analysis-day snapshots; hourly prices arrive
as separate messages, not edits of the original image.

### Delayed post-close recovery

A daily scan that reaches the runner after midnight can start a recovery run
from **00:00 through 08:29 Taipei time**, for the previous verified scheduled
session only. Normal post-close scans start at 14:30 on a trading day. The
benchmark's latest authentic daily bar must match the expected completed date;
stale provider data is an error, not a successful unchanged scan. Recovery
writes stop before 09:00 on the recovery day; a normal post-close job crossing
midnight also expires at 09:00 the following calendar day. Notifications are
checked against the same deadline before the delivery sequence starts.
Before fetching fresh market data, a normal backup checks whether the exact
calendar-target scan and all four notification outcomes already completed.
The research receipt must match the current saved rows' fingerprint; a
same-date receipt for an older forced rescan cannot suppress the new report.
Confirmed backups skip without downloading quotes, rewriting rankings, or
re-sending Telegram, including pre-open recovery and same-day post-close retries.
Missing/ambiguous receipts do not count as success; a missing performance
history is not an empty report. Explicit force/resend requests bypass this
shortcut, while normal source-date and publication-window protections remain.
Saved scan/history records retain real generation timestamps and recovery
metadata; recovered prediction captions explicitly disclose delayed publication.
An already-open market cannot be used to manufacture yesterday's prediction.

These safeguards prevent silent cross-midnight loss and fabricated catch-up,
but do not make GitHub's best-effort scheduler punctual. A dedicated scheduler
is a separate deployment decision; no additional paid service is provisioned
by these changes.

Prediction titles use the verified 2026 TWSE scheduled-session calendar, including
settlement-only closures; for example, the September 24 scan predicts September
29. Unknown calendar years are labeled without guessing a date. Temporary weather
closures still require confirmation from dated market data.

### On-demand research workspace

The sidebar **交易研究工作台** combines the six research prompts in
[`docs/trading_research_prompt.md`](docs/trading_research_prompt.md). It is opt-in,
read-only, and does not change the existing daily rankings, new/legacy evidence,
performance images, scanner thresholds, or historical entries. The independent
daily text delivery described above is enabled separately by the scanner.
No paid AI API, new scheduler, or automated broker orders are introduced.

- Up to five current-rule candidates from the dated saved scan; insufficient or
  stale evidence never creates replacement picks. Entry, invalidation, gross/net
  reward/risk, and NT$5,000 modeled-loss share sizing are research-only outputs.
- Daily and completed-week technical checks, timestamped observations, rolling
  support/resistance and explicitly defined moving averages/momentum.
- On-demand [TWSE](https://openapi.twse.com.tw/) and
  [TPEx](https://www.tpex.org.tw/openapi/) official material announcements. This is
  not a complete media-news or historical news service. Publication and event
  dates are separate; source failures stay unavailable. Keyword-based review
  questions are conditional, never a forecast generated from a headline.
- Read-only current-model, MA-cross and RSI-rebound research backtests. RSI
  rebound is not divergence. Costs, completed/non-overlapping trades, chronological
  splits and limitations are disclosed. Below 30 trades headline rates are hidden;
  raw proportions remain in the research appendix. The original daily image
  evidence display is deliberately unchanged. Drawdown is a closed-trade return
  sequence, not a fully marked-to-market capital-account drawdown.
- User-entered real portfolio allocations only, with cash, stock/sector
  concentration, common-date correlation samples, and an explicitly hypothetical
  all-stocks-minus-20% stress test. Reduction/cash proposals are illustrative and
  execute no trades. Entries stay session-local unless manually exported.
- A time-stamped **manual** checklist. The exchange holiday calendar still needs
  confirmation; the checklist neither schedules jobs nor assumes a next session.

Cash flow, receivables/inventory quality, complete media coverage, event-study
price forecasts and derivative hedge sizing are not silently inferred when their
data is absent. These remain explicitly disclosed research gaps. The workspace
supports Taiwan equities; index technical analysis is available, but stock taxes
are not misapplied to an untradeable index backtest.

## Tests

Run the deterministic unit tests without contacting market-data services:

```powershell
python -B -m unittest discover -s tests -v
```

The tests cover trading-date resolution, same-day scan idempotency, confidence penalties, institutional-score integration, and trailing-stop bar ordering.

The backtest is explicitly a walk-forward technical-signal test. It does not claim to
reconstruct historical EPS, monthly revenue, or institutional data. Returns include
buy/sell commission, stock transaction tax, minimum commission, and stop-execution slippage;
the most recent 30% of trades is reported separately as a validation segment.
Current `executable_v3` records explicitly preserve overall, training, and validation
counts. Its canonical rate and analysis-laboratory rate are the adjusted training
rate, not the overall or realized tracking win rate; the separate legacy headline
display is described below. A legacy record without a known split stays labeled
as legacy; its validation count is not subtracted or added again. Signal-date plans
must pass the same price, daily-change anti-chase, volume, and cost controls before
next-session fills count. Per-stage diagnostics explain rejected plans, unfilled
orders, unresolved execution, and incomplete trades without inventing samples.

The homepage's **條件符合，待驗證** view is a separate, read-only paper-observation
list: only historical-evidence gates are removed for this diagnostic view, while
price, data and risk checks remain in force. Every row is explicitly non-executable
and is never supplied to the official Top-10, Telegram prediction sheets or position
tracker. An empty executable list is allowed; current thresholds are not lowered
to force ten names. Daily performance rows label legacy versus next-session zone
execution, and retain entry-time sample/rate metadata rather than today's values.

The homepage defaults to **新舊制可執行** and the detailed Telegram prediction sheet
shows the deduplicated union of each version's top ten. Names carry **新制**,
**舊制**, or **新制・舊制** labels. The legacy comparison freezes the September 9
entry rules and uncapped-industry selector from `027f459`; the new selector keeps
its two-per-industry limit and all current risk/evidence gates. Both use today's
saved quantitative scores. Legacy-only
cards show legacy entry prices and the reason the current rules reject them;
overlaps use current prices. A separate rendering copy prevents legacy prices
from becoming the canonical analysis plan. Intraday legacy checks require a
saved legacy post-close plan and a valid realtime quote; they never move its
levels. Only current approvals enter the official Top-10 history and automatic
performance tracker; the overview image is explicitly labeled **新制**.

The headline win rate/sample/credibility in homepage cards and prediction images
now uses **舊制技術回測**, independently replayed from the model used on September 15
(`027f459`, frozen core, scoring and pattern modules). It uses 380 signal sessions,
a score threshold of 60, next-open entry, 1.5 ATR target / 1 ATR stop, nine-session
non-overlapping holding windows, completed trades only, and the original trading
costs. The primary sample is **all completed old-model trades**, not the current
model's training subset. The old rate retains its original small-sample adjustment;
credibility labels are sample-count heuristics, not out-of-sample guarantees.

`Legacy_Backtest` has its own schema, source commit and as-of date. Missing/stale
legacy evidence displays **舊制待回補**, never the current rate disguised as old.
Current `WinRate`, `Backtest_Samples`, validation evidence, execution gates and
tracking accumulation are unchanged. Secondary **新制 全/訓/驗** text reports
current overall/training/validation counts. The analysis laboratory explicitly
remains current/custom-model evidence. Neither rate is an actual profit probability.
Intraday displays retain the previous completed-close evidence and its date.

For existing latest scans, `backfill_legacy_backtest.py --prepare OUTPUT_JSON`
downloads real history and creates a local review bundle plus PNG without cloud
writes. `--apply OUTPUT_JSON` adds only same-date legacy evidence and verified
mini-K bars, with transactional scan-lock/date/revision checks. It preserves scan
metadata and all canonical current fields; old chunks remain recoverable. It does
not rewrite entry, position or performance histories, and does not send Telegram.

The default stock commission/tax assumptions follow the
[TWSE investing guide](https://www.twse.com.tw/zh/about/company/guide.html); broker-specific discounts and minimum fees can differ.

For public deployments, configure Streamlit authentication or set a private
`USER_DATA_NAMESPACE`. Favorites and simulated orders are stored in hashed, revisioned
documents so users and concurrent tabs cannot silently overwrite one another. Without
either setting, those items are isolated to the anonymous Streamlit session.

## Manual trade journal analyst

The **交易日誌分析師** page keeps manually confirmed real trades and explicitly
recorded missed decisions separate from simulated orders and the Top-10 hypothetical
tracker. Enter an actual entry and share count, then either enter an actual exit or
close the open record later. Actual buy/sell fees and tax are optional, but when
missing the journal reports gross P/L only and leaves net P/L unknown. A missed
decision requires both its decision date and a manually observed date/price
(which may be later on the same day). The observed change is never treated as
an executable trade or missed profit.

The page reviews the latest 30 records for repeated plan deviations, stop execution,
planned risk above NT$5,000, early profitable exits needing review, self-reported
emotion tags, and explicitly recorded missed opportunities. It always shows three
discipline rules, marking rules as personalized only after sufficient comparable
evidence. These are audit prompts, not psychological diagnoses or promises of profit.

Journal cloud persistence requires a Streamlit-authenticated user. Anonymous
sessions are kept only in memory; export a JSON backup and import it after logging
in or in a later session. A static `USER_DATA_NAMESPACE` is not used for the journal,
because it could expose one person's real trades to other visitors on a public app.
Cloud reads must succeed and their revision must be known before a journal write;
an outage cannot replace the saved journal with an empty list.

Development checks:

```powershell
python -m pip install -r requirements-dev.txt
ruff check . --select E9,F63,F7,F82
mypy app_security.py scan_state.py top10_tracker.py
coverage run -m unittest discover -s tests -v
coverage report
```

Regenerate the core transitive production lock after reviewing upgrades:

```powershell
python -m piptools compile requirements-runtime.txt --output-file requirements.lock --strip-extras
```

`requirements.txt` includes the core and optional broker requirements so the
Streamlit deployment retains its existing futures-quote option. Scheduled scans,
price notices, CI and the webhook use `requirements.lock` without Shioaji: none
of those paths needs broker login. Shioaji's published retention policy keeps
only the latest two patches of each release line, so an exact old patch can stop
installing even with unchanged application code. `requirements-broker.txt`
follows the original `1.5.*` API line; no trading credentials are used in tests.
See the [publisher's installation policy](https://pypi.org/project/shioaji/).
