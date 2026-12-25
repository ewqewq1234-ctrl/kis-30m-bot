# KIS 30-minute bot

## Trading safeguards

- The code defaults to disabled live execution. The production workflow is
  configured for `KIS_ENV=real`, `DRY_RUN=N`, `ENABLE_LIVE_ORDERS=YES`, and
  `FORCE_BAA=N`. The one-time live-start date guard was `2026-10-20` and has
  elapsed; it is not a current safeguard. Merging changes to the production
  workflow can therefore activate real orders at its next scheduled run.
- Production explicitly sets `BAA_MODE=ATTACK`. This evaluates and selects
  only the existing `ATTACK_UNIVERSE`; Canary signals do not switch it to
  `DEFENSE_UNIVERSE`. `AUTO` is the compatibility default for other invocations.
  Invalid mode values fail closed. If no attack candidate passes its existing
  trend filters, BAA records the skipped selection and reason, sends an alert,
  and does not buy a defensive substitute or automatically liquidate existing
  holdings.
- Portfolio targets are defined once in `portfolio.json`: aggressive BAA 60%
  and dividend/value 40%. Dividend/value entries run once on Tuesday using a
  complete current scan; trailing exits are checked on every trading invocation.
  See [automatic trading rules](dividend_value/AUTOTRADING.md).
- KODEX 200 SWING has been removed from runtime and its executable trading
  implementation deleted. All new SWING and `069500` automatic buy/sell orders
  are rejected. Historical state/journal reconciliation remains so prior fills
  and unresolved orders are not forgotten. A remaining KODEX holding or nonzero
  legacy state stops trading for manual reconciliation; it is never sold or
  reallocated automatically.
- The four BAA Canary assets are `360750` TIGER 미국S&P500, `251350` KODEX
  MSCI선진국, `195980` PLUS 신흥국MSCI(합성 H), and `437080` KODEX
  미국종합채권ESG액티브(H). KODEX 200 (`069500`) remains excluded from both
  Canary scoring and aggressive BAA ranking.
- `251350` follows a developed-markets index that includes US stocks, so it is
  not an exact equivalent of VEA (developed markets excluding the US).
  `437080` is an ESG-screened US total-bond product and may differ in holdings
  and exclusions from BND. The requested `195980` label uses the current PLUS
  brand. The configured daily-history request uses unadjusted closes
  (`FID_ORG_ADJ_PRC=0`), so corporate actions and distributions may affect
  comparisons. Daily-history parsing and read-only request restrictions remain
  covered by the offline regression suite.
- Defensive BAA ticker codes remain `423160`, `449170`, `453850`, and `411060`.
  `449170` is labeled TIGER KOFR금리액티브(합성), not a USD SOFR fund;
  `453850` is labeled ACE 미국30년국채액티브(H). `423160` and `449170` may
  provide overlapping KOFR-related exposure. Display-name updates do not
  modify historical transactions, holdings, strategy ownership, or state.
- The aggressive BAA candidate set remains three ETFs, with `069500` excluded.
  The 60% target allocation, 13-day rebalance interval, momentum calculation,
  trend filters, defensive allocation, and 96% cash buffer remain unchanged.
- With `BAA_MODE=ATTACK`, only `133690`, `122630`, and `381180` are evaluated
  as BAA targets. Canary data/signals do not trigger defensive selection. No
  eligible attack target or unusable required candidate data blocks new BAA
  purchases; the skip reason is persisted in BAA state and alerted. `FORCE_BAA`
  remains a dry-run diagnostic override and is not the operating-mode switch.
- BAA uses a configured target of 60% of total assets in an uptrend and retains
  the existing 50% reduction in a downtrend. Actual post-sale cash is checked
  before a follow-up purchase.
- The trading workflow has 12 staggered UTC cron slots daily. The KST gate
  admits weekdays at any hour so delayed runs can still evaluate strategies;
  weekends are skipped. The single account concurrency group remains serialized
  with `cancel-in-progress: false`.
- BAA evaluates its existing daily closing-price signals whenever a weekday run
  starts, with no 11:00–11:25 time restriction. Orders are still permitted only
  during an open KRX regular session (`09:00`–`15:20` KST); off-hours and holiday
  runs evaluate without quoting for order sizing or submitting orders. A
  persistent same-day attempt marker prevents a second rebalance attempt.
  Dividend exits and entries likewise run only in the open-market order window.
- Hourly status reports can be delivered at any weekday run time. A KST-date
  claim is persisted before Telegram delivery, so there is at most one attempt
  per day, including when a send's outcome is ambiguous.

| UTC cron | KST time | Behavior |
| --- | --- | --- |
| `17 0 * * *` | 09:17 | Weekday evaluation; dividend entry window open |
| `19 2 * * *` | 11:19 | Weekday evaluation; order window open |
| `43 4 * * *` | 13:43 | Weekday evaluation; order window open |
| `53 5 * * *` | 14:53 | Weekday evaluation; dividend entry window open until 15:00 |
| `37 8 * * *` | 17:37 | Off-hours evaluation; no orders |
| `53 10 * * *` | 19:53 | Off-hours evaluation; no orders |
| `23 12 * * *` | 21:23 | Off-hours evaluation; no orders |
| `47 14 * * *` | 23:47 | Off-hours evaluation; no orders |
| `17 16 * * *` | 01:17 (next KST day) | Off-hours evaluation; no orders |
| `41 18 * * *` | 03:41 (next KST day) | Off-hours evaluation; no orders |
| `29 20 * * *` | 05:29 (next KST day) | Off-hours evaluation; no orders |
| `59 22 * * *` | 07:59 (next KST day) | Off-hours evaluation; no orders |

Cron triggers are configured in UTC. The workflow evaluates the actual KST
weekday when the job starts, so cron invocations that land on a KST weekend
are skipped. GitHub may delay or drop cron events; the schedule does not
guarantee punctual execution or real-time stop monitoring.

## Dividend/value strategy (40% allocation)

The scanner reads official KIS/OpenDART data without orders. The trading bot
places Tuesday-through-Friday entries from a valid published screen and checks
trailing exits during each open-market invocation.
A complete Monday or Tuesday scan within the 14-day freshness bound remains
eligible through the Tue-Fri entry cycle, including delayed Tuesday publication.
The automated screen uses reported cash dividends and KIS valuation fields
without separate ordinary/special, split, share-class, metric-period, audit or
accounting-scope verification. Missing required numeric fields remain REVIEW.
Thresholds and future order rules are in `dividend_value/config.json`. No current
market PASS count is claimed without a completed credentialed scan.

Run `python -m dividend_value.screen`; required research secrets are only
`KIS_APP_KEY`, `KIS_APP_SECRET`, and `DART_API_KEY`. Account numbers are not used.
The weekly read-only workflow runs Monday UTC evening / Tuesday KST morning and
computes its actual latest completed exchange-session cutoff. Its downloadable artifacts
include HTML, all four result CSVs, detailed evidence, metadata and logs.

The scheduled run scans the full verified universe and publishes signals only when
all securities are processed, official requests have no failures, and REVIEW is
zero. An otherwise complete scan containing REVIEW results finishes without
publishing a new signal snapshot; this is an intentional safe skip, not a
workflow failure. Manual dispatch defaults to a 500-symbol resumable batch
(set `max_symbols=0` for a full scan). Screening progress is atomically saved
after each completed symbol and published to the partial checkpoint branch every
25 attempts; successful partial batches may continue automatically within the
configured batch, no-progress, and runtime limits. `max_chain_count` limits
automatic continuation batches after the initial batch (so `1` permits one
continuation). Cancelled or interrupted
runs preserve their latest checkpoint but do not automatically restart. Editing
or pushing code does not start a screening run; scans start only by manual
dispatch or the weekly schedule. The
Telegram report may be delivered whenever a delayed workflow run starts; it
uses the latest complete successful screen artifact from the previous 72 hours,
including workflow-dispatch continuation runs, and rejects scan metadata older
than 14 days. Its independent ledger claims both scan date and KST delivery date
before sending, preventing duplicate reports after retries or ambiguous Telegram
outcomes.

## Aggressive BAA universe review (2026-10-19 KST)

The requested fourth candidate is **not enabled**. Three possible replacements
were screened using public Yahoo Finance chart history (`range=5y`, daily
interval). For each, the retrieved response contained 1,200 non-null daily
closing prices, exceeding 252 observations. Daily volumes below are share
counts; the 20-day average is calculated from that response. This verifies
public ticker/history data, **not** ticker or history access through the KIS
API. No KIS API requests were made for this review.

| Candidate | Underlying/objective | First-trade date | 20-session average volume | 2026-10-19 volume | Overlap / key risks |
|---|---|---:|---:|---:|---|
| 241180 TIGER Nikkei225 | Nikkei 225 Japanese large-cap equities | 2016-03-31 | 42,980 | 41,307 | Best geographic diversification from the current US growth/semi and Korean index exposure; Japan concentration and JPY currency risk. |
| 132030 KODEX Gold Futures(H) | Gold exposure via futures, currency-hedged product | 2010-10-01 | 87,635 | 31,558 | Low equity overlap and adequate history; futures roll, hedge, and commodity risks; less aligned with an equity-growth aggressive sleeve. |
| 091160 KODEX Semicon | Korean semiconductor-sector equities (KRX Semiconductor index) | 2007-01-29 | 2,144,297 | 2,306,992 | Highest observed liquidity; substantial sector overlap with 381180 TIGER US PHLX Semiconductor Nasdaq and high industry concentration. |

241180 is the **research shortlist**, not an approved or implemented replacement.
Its public daily history and reported volumes satisfy the screening data
thresholds and it offers the clearest geographic diversification. Its
availability and sufficient historical data via the KIS API remain unverified;
therefore the safe interim choice is to use the existing three aggressive
candidates:

- 133690 TIGER US Nasdaq 100
- 122630 KODEX Leverage
- 381180 TIGER US PHLX Semiconductor Nasdaq

The explicit request only removes 069500. **122630 KODEX Leverage remains in
the aggressive candidate set**; its leveraged KOSPI 200 exposure and amplified
losses remain material risks.

Public chart data sources:

- [241180 daily chart data](https://query1.finance.yahoo.com/v8/finance/chart/241180.KS?range=5y&interval=1d)
- [132030 daily chart data](https://query1.finance.yahoo.com/v8/finance/chart/132030.KS?range=5y&interval=1d)
- [091160 daily chart data](https://query1.finance.yahoo.com/v8/finance/chart/091160.KS?range=5y&interval=1d)

## Verification

Run the offline safety suite with:

```sh
python ci/run_offline_tests.py
```

The Ubuntu regression workflow runs the proposed suite with outbound socket
connections blocked. These tests do not submit KIS order requests.
The `ci/verify_kis_market_data.py` module is retained because the offline
regression suite imports its data-validation and request-allowlist helpers.
Obsolete one-time patch workflows, manual diagnostic workflow and saved test
output have been removed.

The trading workflow is live-capable and must not be manually dispatched for
testing. Review its diff and offline checks, then obtain explicit approval
before merging; merging can enable `BAA_MODE=ATTACK` and the schedule above.
