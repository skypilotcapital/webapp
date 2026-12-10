# Webapp Development Notes

## Deployment Architecture

**Frontend** — Next.js, hosted on Vercel.
- Auto-deploys on every push to `main` branch on GitHub.
- No manual step needed after `git push`.

**Backend** — FastAPI, running as `skypilot-api` systemd service on the DigitalOcean droplet (165.22.47.36) at `/root/webapp/`.
- Does **NOT** auto-deploy. Must be updated manually after any changes to `api/`.
- After pushing to GitHub, run:
  ```bash
  ssh droplet "cd /root/webapp && git pull origin main && systemctl restart skypilot-api && systemctl is-active skypilot-api"
  ```
- If the site shows stale API behaviour or missing endpoints after a push, this is always the first thing to check.

## Authentication ([08-APIAUTH], F-039 — 2026-10-06)

- **The door is `frontend/proxy.ts` (Next 16 name for middleware).** Every path except static assets needs a valid login token —
  INCLUDING `/api-proxy/*` (401 JSON without one). The old matcher excluded everything starting with
  `api`, which left the proxy, and so the whole FastAPI, open with no cookie. There is no `app/api/` here,
  so nothing legitimate needs that exclusion — do not re-add it.
- **The token is signed and expires** (`lib/authToken.ts`: `<exp>.<HMAC-SHA256>`, key = `AUTH_SECRET`
  or derived from `DASHBOARD_PASSWORD`). The old cookie was the fixed word `authenticated`, checked for
  presence only — forgeable from memory. `verifyToken` never throws; unverifiable = logged out.
- **The API trusts one header.** Middleware SETS `X-Skypilot-Proxy: $API_PROXY_SECRET` on forwarded
  requests (overriding any client copy); `api/proxy_guard.py` is the OUTERMOST middleware and refuses
  without it (401). With `PROXY_SECRET` empty it refuses everything except `/health` (503) — fail
  closed on purpose; `/health` reports `proxy_guard` state. Keep it the LAST `add_middleware` call.
- **Deploy order matters:** the frontend auto-deploys with no secret → header simply absent → old API
  keeps working. Pull the API on the droplet ONLY after `PROXY_SECRET` is in `/root/webapp/api/.env`
  (no inline comment — `EnvironmentFile=` does not strip them) AND `API_PROXY_SECRET` is in Vercel with
  a redeploy. Then re-enable the three write logins (`HALT_/APPROVE_/REQUEST_DB_*`, commented out
  2026-10-05 as the interim).
- Verified locally end to end against an echo server (unauth 401 · forged legacy cookie 401 · header
  forwarded through the rewrite on GET+POST, client copy overridden). Tests: `node
  frontend/scripts/test-authToken.mts` (Node type stripping); `python -m api.tests.test_proxy_guard`.
- Still paper-grade: per-user auth (Q1) and live access control (Q3) remain pre-live requirements;
  approve/execute record the operator name as CLAIMED.

## Navigation — `frontend/lib/nav.ts` is the ONE menu definition (reorganised 2026-10-16, owner)

- Four groups in workflow order, named for the THING each is about: **Strategy** (Factors · Alpha Models ·
  Backtests · Macro Overlay) · **Portfolio** (Today · Overview · Paper Account · Holdings · Exposures · Reports) ·
  **Trading** (Rebalance · Trade Blotter) · **System Health** (Data Pipeline · Model Health). Flat within a
  group; Settings pinned at the bottom, disabled.
- The sidebar (`components/shell/Sidebar.tsx`) and the home page (`app/(app)/page.tsx`, one card per item
  with its `blurb`) BOTH render `NAV_GROUPS`. Add a page by adding an item there — never hand-write a
  card or a link in either file (the old home cards described "two production finalists" months after
  one book went to production).
- Rules: one word, one meaning ("Portfolio" = the book we hold; research books are "Backtests";
  "Factors" is research, the live model's view is "Model Health"); no internal codes in labels (P01 /
  P02 / L2 / te6 / N014 stay inside the pages); routes UNCHANGED (phase 1 was labels + grouping only).
- `activeHref()` picks the MOST SPECIFIC matching item so exactly one lights up where prefixes overlap
  (Overview `/portfolios` is `exact`; Rebalance matches `/trading/paper` but Trade Blotter wins under
  `/orders`). Verified on `/portfolios/sp500-ext-te6/ibkr`, `/trading/paper/orders`,
  `/research/r2500-models`.
- Still hard-coded to `paper` in the Portfolio and Trading routes (the only configured env; `live`
  404s). Phase 2 = one account selector per group. Phase 3 (optional) = move holdings/exposures under
  `/portfolios/...` with redirects and retire the unlinked legacy `/reports` + `/backtests` routes.
- In-page tabs keep their own vocabulary where it is the page's (the research layer switch still
  says P01 / P02 / L2 as tags).

## Research Schema Access

- DB user for the API: `skypilot_app` (not `skypilot_user`)
- Has `USAGE + SELECT` on the `research` schema only
- New `research.*` tables need an explicit `GRANT SELECT ON <table> TO skypilot_app`
- The compute scripts (`compute_research_tables.py`, `compute_ic_correlation.py`, etc.) handle grants automatically

## Key Endpoints

### Macro Beta Signal — router prefix `/api/v1/macro-beta`
All endpoints take `?universe=sp500|smid` (default sp500; smid = Russell 2000 variant,
identical rules with the credit latch on HY OAS — model doc §3.4):
- `latest` — current state + component readings (credit label per universe)
- `timeline` — weekly-downsampled 1973+ state + index level (the universe's own index)
- `components-history?months=` — daily component series for sparklines
- `episodes` — drawdown report card (dd_threshold 0.15 sp500 / 0.20 smid)
- `stats` — cost-of-insurance stats by window + dial_* summary rows
- `dial-sim` — hypothetical dial portfolios (0.4/0.5/0.7), monthly-downsampled
- `health` — input freshness (universal) + recent pipeline runs
The /macro-beta page has a universe toggle; backed by `macro_signal.*` tables keyed by
`universe`. API changes need the manual droplet `git pull + restart skypilot-api`.

All under `/api/v1/research/`:

### P01 Factor Quintile Analysis
- `p01/scorecard?universe=sp500|russell2500` — P01 factor scorecard (64 factors; default: sp500)
- `p01/factor/{name}/detail?universe=sp500|russell2500` — rolling IC + quintile returns for one factor

### P02 Alpha Models
- `models/scorecard?universe=sp500|russell2500` — alpha model scorecard (sp500: N* only; russell2500: NR* only). The legacy M*/MR* zoo was built on bad/pre-audit data and has been purged from the DB.
- `models/ic-correlation` — pairwise IC correlation matrix (base models only, S&P 500)
- `models/{id}/ic` — monthly IC series
- `models/{id}/quintiles` — quintile returns
- `models/{id}/stability` — rank autocorr + transition matrices
- `models/{id}/feature-importance` (+ `feature-importance-by-sector?sector=`) — what the model leans
  on. Two sources, labelled per row by `method`: **`panel` / `panel_blend`** = the monthly SHAP record
  (`research.fmon_feature_importance`: average share of attention 2015–2023, per sector; written by the
  alpha chain step `fmon`) for the four production components and every ensemble built only from them
  (N012–N015, NR012–NR015 — blended at registry weights); **`snapshots`** = the older six-snapshot
  aggregate (`research.model_feature_importance[_by_sector]`) for every other model, which the page
  shows under an "older method" warning (shap_reliance_panel.md §2.2 measured why it is weaker).
  Quarantined features carry a `note` (shap_reliance_panel.md §2.3).
- `models/{id}/sector-summary` — per-sector IC breakdown

### L2 Portfolios (optimized backtests) — router prefix `/api/v1/portfolio` (NOT `/research`)
- `portfolio/backtests?universe=&strategy=&variant=&model=` — filterable registry (meta + summary).
  **Defaults to the v2 risk model only** (risk_model_v2 adoption); the spent-holdout `_full` books are
  excluded from this list (they're fetched by-label on the Portfolios tracking pages). `include_v1=true`
  restores the retired v1 twins; `production=true` returns the `is_production` label(s) — exactly ONE
  since 2026-08-02, the traded extension's research (`_full`) label; "production" = the strategy we trade
  (`[10-TRKR]` D3, 2026-12-08), and that label's numbers are SIMULATED, never the account's record. NB: v2
  labels carry the version tag AFTER the variant (`..._sweep_hard_v2_...`); the alpha registry's
  `parse_label` lifts the single-digit `v\d` token (like `rc{aum}`) so variant/experiment/is_hard/ab_twin
  parse correctly — if v2 rows ever show variant='bare' with a `*_hard_v2` experiment, that parser
  regressed and the hub's hard-keyed views (Sweep/Compare/A-B) will be empty.
- `portfolio/backtests/{label}` — one backtest: meta + monthly series (cum return, drawdown)
- `portfolio/backtests/{label}/holdings` — latest-rebalance holdings (weight + trade). Long-only rows
  also carry `benchmark_weight` (cap-weight in the universe) + `active_weight` (weight − benchmark);
  L/S leaves them null (market-neutral vs cash).
- `portfolio/backtests/{label}/sector-allocation` — latest portfolio weight by sector; long-only also
  returns `benchmark_weight` + `active_weight` per sector (portfolio-vs-benchmark bars on the report).
  Benchmark = cap-weighted universe at the rebalance date (SP500 = live `secmaster.constituents`,
  R2500 = `research.r2500_band` mcap-rank 501–3000), market cap from `clean.prices`. The date bind is
  split into distinct param names so it survives the Windows pg8000 dev driver (repeated-param bug).
- `portfolio/backtests/{label}/attribution` — factor attribution: time-aggregated summary per factor
  (avg active exposure, annualized return contribution, % of active return, t-stat, % of active risk)
  incl. `specific` (stock selection) + `total`, plus the latest-rebalance active exposures. Reads
  `portfolio.attribution_summary` + `portfolio.attribution`. 404 (section hidden) for labels without
  attribution or whose stored weights don't reconcile (stale pre-shorts-fix L/S).
- `portfolio/backtests/{label}/attribution/timeseries` — cumulative (arithmetic) return contribution by
  group (Specific / Style / Sector / Market) for the stacked cumulative chart.
- `portfolio/backtests/{label}/cost-attribution?aum=5` — the NET-OF-COST return bridge: gross active
  return minus each realistic cost component (bid–ask spread / market impact / IBKR-Fixed commission /
  borrow) = net active, under the per-name trading cost model at `aum` $M (site default 5). Returns a
  summary row (annualized drags, gross/net IR, avg one-way bps by component, % of gross kept) + a
  monthly cumulative gross-vs-net series. Reads `portfolio.cost_attribution(_summary)`. 404 (section
  hidden) for labels not re-priced at that AUM. DISTINCT from `/attribution` (factor / source-of-alpha).

**Realistic-cost numbers (2026-07-08):** the browse grid + report NET return/IR now reflect the
**realistic per-name trading cost model at $5M AUM** (not flat 5bps). The registry summary reads
`COALESCE(portfolio_net_rc, portfolio_net)` — flat-cost `portfolio_net`/`tc_cost` are retained in the
DB, just not displayed. Rebuild via `alpha/scripts/build_cost_attribution.py --aum 5`. The `_rc25`
Stage-2 analysis labels were retired from the browse grid.

Backed by `portfolio.*` + `optimizer.*` DB tables. Needs `GRANT SELECT ... TO skypilot_app` in prod;
`api/routers/portfolio.py` is a NEW router, so the droplet needs the manual `git pull + restart
skypilot-api` for these endpoints to exist.

## Research UI (decision hub)

The whole authenticated app lives under the route group `app/(app)/` — the app shell (fixed
sidebar + top bar; only `<main>` scrolls). `/login` sits on the bare root layout (no chrome). The
research section is a decision hub with a persistent layer switch (Factors P01 · Alpha Models P02 ·
Portfolios L2) + a universe toggle (S&P 500 / Russell 2500), rendered by `research/ResearchNav.tsx`.

Pages:
- `/research/factors` · `/research/r2500-factors` — Factor Quintile Analysis (P01)
- `/research/models` · `/research/r2500-models` — Alpha Models (P02)
- `/research/portfolios?u=sp500|r2500` — Layer-2 optimized-backtest hub (Sweep Explorer / Browse /
  Compare Models tabs), with a per-backtest drill-down report at `/research/portfolios/[label]`. The
  report includes a **Factor Attribution** section (`AttributionSection`): the source-of-alpha
  decomposition — how much of the active return is stock selection (specific) vs factor/sector tilts —
  built from `portfolio.attribution*`, AND a **Net-of-Cost Bridge** section (`CostBridgeSection`): the
  gross→net waterfall (gross active − spread − impact − commission − borrow = net) at $5M AUM, built
  from `portfolio.cost_attribution*` via `/cost-attribution`. Long-only shows per-name/-sector
  benchmark active weights in Top Holdings + Sector Allocation; L/S shows Top Longs/Shorts + net
  sector exposure.

Scroll architecture (LOCKED — do not revert to whole-page scroll): fixed-height frame via
`h-screen overflow-hidden` → `flex-1 min-h-0 overflow-y-auto`, with `min-h-0` at EVERY flex level.
On the master-detail pages the chrome (condensed one-line page header + info bars) is frozen; the
list pane and the detail pane each scroll independently — never the whole page. Density is
"Balanced": tight spacing/headings, data numbers kept ≥11px, charts ~240–250px tall.

Compare Models tab: holds ONE standard config fixed (no dropdown — S&P 500 hard/te5/sec5/turn30%,
R2500 …/turn60%, picked by `defaultCompareConfig`) and compares every model that ran that config:
a "Models compared" description key (from `models/scorecard` — the P02 descriptions are the single
source of truth), a metrics table, a metric-vs-metric scatter with Y/X axis pickers, and interactive
rolling IR / batting / excess-return charts (12/24/36M) + a cumulative reference, all driven by
shared model-visibility chips. TO ADD A MODEL to the comparison: run its Layer-2 optimizer backtest
at the standard config ONLY — `Code_Repo/alpha/backtest_configs/<model>_<uni>_sweep_hard.yaml` with
a single `max_turnover` (0.30 SP500 / 0.60 R2500), then `python -m scripts.run_optimizer_backtest
--config … --persist` self-registers it and it appears automatically (Compare groups by
variant|strategy|te|sec|to; needs the model's `optimizer.expected_returns` to exist first).

Model naming: S&P 500 generation = M*/N*; Russell 2500 generation = the same IDs R-prefixed
(MR*/NR*). Current production generation = N*/NR* (53-factor superset + new-data block).
The `models/scorecard` universe filter: `russell2500` = NR* only, `sp500` = neither MR* nor NR*
(i.e. M* + N*). Legacy MR* are hidden — never rebuilt on corrected data (built_from=
'legacy-pre-audit'), superseded by NR*. M* WERE rebuilt on clean data so they stay on SP500.

## Portfolios (production tracking) — `/portfolios` (2026-07-21)

Strategy-centric **tracking** surface, separate from the in-sample Research hub (Research = choose ·
Portfolios = track). New top-level sidebar item `/portfolios` → landing with one card per `is_production`
finalist (SP500 N014 LO · R2500 NR012 L/S — the SP500 core gained EWMA 0.6 smoothing on
2026-09-15, `[05-EWMA]`; the signal stayed the N014 blend): in-sample 2005–2023 headline + labeled OOS live-to-date +
full-track spark with an in-sample/OOS boundary. Card → `/portfolios/[strategy]` (`sp500` | `r2500-ls`),
which renders the **modeled-paper track** = the `*_LOCKED_v2_full` label (the book continued out-of-sample
to 2026-03) with a track selector (Modeled paper now; IBKR paper / Live = "soon"). `lib/products.ts` = the
2-product config (slug / universe / strategy + `fullLabelOf` / `slugForRow` helpers; `INSAMPLE_END` boundary).

- **Report component extracted:** the per-backtest report body now lives in
  `components/portfolio/BacktestReport.tsx` (props: `label, backHref, backLabel, periodLabel, boundaryDate,
  topSlot`). BOTH the research drill-down (`research/portfolios/[label]`, a thin wrapper) and the portfolios
  strategy pages reuse it. Charts (`charts.tsx`) gained an optional `boundaryDate` marker.
- **New API (`api/routers/portfolio.py`):** `?production=true` filter on `/backtests`;
  `/backtests/{label}/neutrality` (F2 — net dollar Σwᵢ + net beta Σwᵢ·βᵢ from `portfolio.weights` ⋈
  `factor.risk_exposures.beta_60m`; full window); `/backtests/{label}/credited-return?haircut_bps=50` (T9 —
  collateral-credited investor excess vs net-vs-cash; long-short only, 404 otherwise).
- **L/S report adds** (in `BacktestReport`, `isLS`-gated): **Collateral-Credited Return** (T9, 50bps
  surfaced haircut) + **Market-Neutrality** (F2, net-dollar & net-beta small-multiple).
- **Data:** modeled-paper `_full` labels got $5M cost-attribution (`build_cost_attribution --like
  '%LOCKED_v2_full%' --exec-cap 0.20 --min-trade 2000`); the 2 production labels got in-sample
  factor-attribution (`build_attribution --label … --end 2023-12-31` → CSV → droplet psql load), restoring
  the AttributionSection for the v2 finalists (factor_returns stops at 2023 → attribution is in-sample only).
- Ongoing auto-update of the paper track + the IBKR track = the deferred production/live-ops phase (B).
  Plan: `Main/Planning/technical/website_research_hub_IA_2026-07.md` 2026-07-20 addendum.

## Theme — "Warm Ivory" (light)

Whole-site theme defined in `app/globals.css` as CSS variables on `:root` (used via Tailwind
arbitrary values like `bg-[var(--panel)]` and the semantic classes `.panel/.kpi/.pill*/.dtable/
.takeaway/.chip-btn`). Switched from the old dark "Institutional Blue" to a light warm-ivory palette
(2026-07): `--bg #f3eee4` (ivory canvas), `--panel #fffdf9` (warm-white cards), `--border-soft
#e7ddcd`, `--tx #26303c` (charcoal-navy text), `--tx-mut #5f5a50`, `--tx-dim #857c6d`, `--teal
#0e7c6f` (brand accent), `--cyan #1e40af` (navy secondary), `--pos #15803d`, `--neg #b91c1c`,
`--amber #b45309`. Hand-rolled SVG charts read these variables (stroke/fill = `var(--…)`) so they
follow the theme automatically; the quintile ramp is `#dc2626/#ea580c/#64748b/#0d9488/#16a34a`
(red→green, light-legible). To re-theme, swap the variable VALUES — layout/components are
palette-agnostic. Text on the teal accent is `#fffdf9` (cream), never near-black.

## IBKR paper track page — `/portfolios/sp500-ext-te6/ibkr` (reorganised 2026-09-10)

`components/portfolio/PaperTrack.tsx` + `api/routers/paper.py` (prefix `/api/v1/paper/{env}`, env=`paper`
only). Five bands with a sticky sub-nav, each answering ONE question: **Status** (book at a glance,
tie-out with break composition, since-first-trade vs S&P) · **Performance** (ONE period selector —
1d / wtd / mtd / since_reb / incep — shared by the NAV chart, the engine split and the contributors)
· **Book** (gross/net/names + `BookRisk` exposures/TE) · **Last rebalance** (fidelity + shortfall for the
SAME rebalance id, links to the post-rebalance report `reports/rebalance/r{id}`) · **Integrity**
(recon breaks + corporate actions, read from their tables; "not yet available" rows are DATA-DRIVEN).

- **Performance inception = first TRADED close (2026-08-07), not the funding date (07-30)** — owner
  decision 2026-09-10. `/nav` rebases there and publishes `inception_funded` + `perf_inception` +
  `periods` (the window boundaries; a window is `(start, end]` on book dates).
- `/engines?period=` — core vs sleeve over the window + daily cumulative series in bp of start NAV,
  PLUS a `cash_other` line (dividends, interest, commission) so engines + cash = the NAV move.
- `/contributors?period=&top=` — per-engine top/bottom with held / benchmark (month-end
  `optimizer.benchmark_weights`, core only) / active weight, stock return, `approx_bps` (w×r) beside
  the EXACT contribution. The sleeve is vs cash: no benchmark column, held = blend weight (0.5×).
- `/recon?days=` reads `trading.reconciliation_log`; `/corporate-actions?days=` reads `clean.actions`
  for held names + feed freshness. `/shortfall?rebalance_id=&strategy=` returns `latest_computed`
  when the requested rebalance has no window (never silently answers with a different trade).
- Charts: `charts.tsx xTicks()` picks weekly / monthly / yearly x-labels by span (the old rule labelled
  only years divisible by 3 → a blank axis on a 5-week series).

## Portfolio Monitor — `/portfolio-monitor/paper/{holdings,exposures}` ([08-PMON], 2026-10-12)

Top-level section (sidebar, under Model Monitor): the STATE of the book we hold on the live IBKR paper
account (Portfolios = performance; this = state). Design: `Main/Planning/08_website_and_tooling/
portfolio_monitor_IA.md`. Two pages (owner: too much for tabs), `[env]` is a route (`live` 404s).

- **API `api/routers/portfolio_monitor.py`** (prefix `/api/v1/portfolio-monitor/{env}`): `holdings`,
  `holdings.csv?side=&mandate=&sector=`, `exposures`. Reads only. `exposures` CALLS `paper.exposures()`
  for the held side + risk rows and merges `trading.book_exposure_refs(_factors)` (Target + Benchmark,
  written nightly by the trading repo's `jobs.book_exposures`); `holdings` reuses `paper._period_starts`
  for the since-rebalance window.
- **Target = the LIVE book** (frozen Track B target of the rebalance the ledger recorded in
  `position_attribution.rebalance_id` for that date) — never the research `*_full` book, and never
  re-derived from today's rebalance statuses (that claims the days before a rebalance traded).
- **No flags** (owner): the payload has no `breach`/`headroom`; nothing on either page is coloured by
  drift or band distance. The risk lines reuse `RiskRow`/`FundLine` from `BookRisk.tsx` with
  `plain` (drops their amber cues); the paper page is unchanged.
- **Shading is allowed, flags are not** (owner, 2026-10-31): the Exposures tables tint each Target /
  Today / Change cell by SIGN and SIZE only (blue +, orange −, deeper = larger). Rules in ONE place,
  `lib/shading.tsx` (`tint`/`scaleOf`/`ShadingKey`). Scale per unit within one table, Change on its own,
  with a per-unit floor (`SCALE_FLOOR`) so near-zero groups stay pale. Never green/red on a bet, never
  by band distance. **Holdings** chooses per column: Active shaded (scale over ALL core rows, so a filter
  never repaints); Day P&L / Since rebal. text green/red by sign only; Drift, market value, weight,
  target, borrow stay plain (Drift is exactly what the no-flags rule is about).
- **Holdings columns are GROUPED** (owner, 2026-11-23): a title row (Position · vs target · vs S&P 500 ·
  P&L · Borrow) above the labels and a thin `--border` line at each group's left edge. Every `Col` names
  its `group` and its own `total` cell; list columns group by group in `GROUPS` order (the title row spans
  consecutive columns). The Borrow and vs-S&P-500 groups hide when every cell is empty for the rows shown
  (longs-only filter, sleeve filter); the CSV keeps every column. The three header rows sit in a sticky
  `<thead>`, so the cells set `position: static` (`.dtable th` is sticky on its own and would stack them).
- **Two benchmark bases, each page says which** (`[10-BDRF]`, wording 2026-12-09): Exposures reads stored
  rows measured against the month-end index MOVED WITH PRICES to the book date — the payload's
  `benchmark_px_date` (= `min(bench_px_date)` on `trading.book_exposures`) is printed in the caption;
  its Target column is against the month-end index. Holdings and Today still read per-name weights from
  `optimizer.benchmark_weights` at the month-end and say "not moved with prices". Changing those numbers
  is a separate, unapproved change.
- Holdings rows = held ∪ target joined on `conid`; `target_positions` read with `mandate='composite'`
  for weights and `core`/`sleeve` only for a target-only name's mandate. Borrow = latest row with
  `available_date <= book date` (`DISTINCT ON (isin)`), never joined on `date`.
- Local check needs a proxy secret on BOTH sides: the API fails closed without `PROXY_SECRET`, and the
  local frontend has no `API_PROXY_SECRET`. Add the same throwaway value to `api/.env` and
  `frontend/.env.local` (+ `API_URL=http://localhost:8000`), back both files up first, restore by checksum.

## Model Monitor › Factors — `/model-monitor/factors` ([08-FMON], 2026-10-07)

Its own top-level section (sidebar, beside Data Monitor), internal, full history. Answers three
DIFFERENT questions per production component model (N005/N010 = N014 the S&P 500 core's signal;
NR002/NR010 = NR012 the R2500 sleeve's): what it leans on (RELIANCE), what each factor itself paid
(FACTOR PAYOFF, P01 IC), what its use of each factor earned (CONTRIBUTION). Order is DIAGNOSIS FIRST:
universe toggle + component tabs (each labelled with its blend weight) + three data edges → caveat
strip → three percentile tiles → panel 5 (factor broken or our use?) → quadrant | named features →
history 2015→now → per-family drill-down (≤14 features).

- **API `api/routers/model_monitor.py`** (prefix `/api/v1/model-monitor`): `factors/models`,
  `factors/{model}` (summary + families + history + movers), `factors/{model}/family/{family}`.
  **It reads ONLY `research.fmon_*`** and does no arithmetic — the API has no pandas by design. The
  tables are written monthly by the alpha chain step `fmon` (`alpha scripts/build_factor_monitor.py`,
  which calls the reference implementation `research/shap/fmon_panels.py`). Grants are applied by the
  builder.
- **Contribution can be WITHHELD** (`contribution_valid=false`, NULL contribution everywhere, reason in
  `contribution_note`). The 3M models are withheld until `[04-SWIN]` rebuilds the SHAP panel on
  production's training window (the old window leaked the 3M label — shap_reliance_panel.md §9.9).
  The page must never fill a withheld number from anything else.
- Edges are monitored by the data repo's coverage check (`DERIVED_KEYED`): SHAP panel, P01 IC series,
  and the fmon tables' own panel/payoff edges.

## Portfolio › Today — `/portfolio-monitor/paper/today` ([08-TODAY], 2026-10-22)

The paper book DURING the trading day. Design: `Main/Planning/08_website_and_tooling/today_page.md`.
First item of the Portfolio group; also a tab beside Holdings/Exposures (`MonitorTabs`).

- **Data:** the trading repo's `jobs.intraday_poll` (droplet timer, every 15 min in US hours) writes
  `trading.intraday_polls` / `intraday_positions` and computes every P&L figure there. The API
  (`/api/v1/portfolio-monitor/{env}/today`, `/today/orders`) only sums and divides stored rows and
  NEVER calls the broker.
- **One number per day:** `phase` = `open` / `closed_preliminary` (latest poll) → `closed_official`
  (book_daily for today exists, ~02:00 UTC) → `preopen` (no poll yet: last official day). Never two
  headlines; after the close the polls are only the intraday path.
- **"Now" comes from Postgres** (`now() AT TIME ZONE 'America/New_York'`), not `zoneinfo`: Windows
  Python has no tz database, so `ZoneInfo('America/New_York')` crashes the router on import locally.
- Headline P&L is always ours (`nav − book_daily.nav`), correct in total even before a trade day's
  fills are captured; uncaptured names sit in "cash and other" with their count (D3, amended).
- **Relative to the S&P 500** (added 2026-10-23): `relative` in the `/today` payload, computed in the API
  by `_relative` for BOTH phases from stored per-name rows — by ACTIVE weight `(w − b)(r − r_b)`, never
  "P&L minus the market move" (gets the sign of large index names wrong). Rows: core held-name
  over/underweights · S&P names we don't hold (implied, = NAV₀·Σ_held b(r − r_b)) · core invested level ·
  sleeve legs + cash/other at full P&L. Publishes `residual` (must be ~0). `b` = month-end
  `optimizer.benchmark_weights`, not drifted.
- **Names** (2026-11-25, `8c00717`): every row with a conid (movers, sleeve, orders, fills) carries a
  short company `name` from `_short_names` (security master via the conid bridge, else the broker's
  description); `short_name()` trims the legal ending / share class and KEEPS the capitals (owner).
  Rendered by `NameCell` under the bold ticker.
- Every block prints its data time (ET with UTC beside it, `clock()` in `lib/portfolioMonitor.ts`).
  Auto-refreshes every 60 s only while `phase === 'open'`.
- **Layout (owner review, 2026-11-23):** four bands — Today so far (Dollars cluster | Returns cluster,
  all returns in % of yesterday's NAV, 2 decimals, no bp) · **Return by engine** (one table, three
  column pairs Actual | S&P 500 | Excess, so **actual − S&P 500 = excess on every row**; separate blocks
  for Long-only core (LO: total + "S&P names we hold" / "we don't hold", from `relative.held` /
  `relative.not_held`), Long/short sleeve (LS: total + legs, benchmark zero) and Outside both engines;
  replaces the old "Relative to the S&P 500" + "Core vs sleeve" bands. The older active-weight split
  `parts.core_selection|core_not_held|core_invested` is still in the payload, no longer displayed) · **Movers** split by
  mandate (Core ranked by excess OR actual — `relative.core_movers.by_excess|by_actual`; Sleeve once —
  `relative.sleeve_movers`, its excess IS its P&L) · Exposure / Rebalance unchanged. "Excess vs S&P 500"
  is the one name; "Core (LO)" / "Sleeve (LS)" everywhere. `relative.core_actual` /
  `core_excess` (= the three core parts exactly) and `nav0` come from `_relative`; `data.movers` /
  `data.mandates` remain only as the fallback when no index move exists.
- **Colour = money made or lost** (`signColor` in `lib/shading.tsx`, shared with Holdings): P&L, book
  return, excess ($ and %) green/red text by sign. NAV, the index's own move, every stock move and
  weight stay plain (a short's rising price is a loss); exposure is never coloured (no-flags rule).
- **Skipped-session base** (2026-11-24, `12c7db5`): a poll measures from the last `book_daily` row
  (`prev_date`) but SPY's prior close is always the previous session. When a session has no book,
  `_poll_base` chains the S&P 500 TR (`clean.beta_sp500_daily`) across the skipped day(s) and
  `_chained` applies it (`headline.base`); no TR level for a skipped weekday → excess not computed. The
  page shows "Not a one-day view". Each core row also carries a grey **own-return** line (P&L ÷ money in
  the names, ours vs the index's) — these do not add up; the % of NAV columns do. today_page.md §4.6.


## Rebalance review — the Exposures panel reads the FROZEN book ([10-S3LB], 2026-12-08)

`/trading/paper/rebalance/{id}` → `ExposuresSection` → `GET /api/v1/trading/{env}/rebalances/{id}/exposures`.

- For every rebalance frozen with core and sleeve rows (13 and later) the panel shows the exposures of
  **the frozen target itself**, read from `trading.rebalance_exposures` + `trading.rebalance_exposure_factors`
  (written by the trading repo's `jobs.rebalance_exposures`, called at the freeze; `--backfill` for past
  ones). Payload carries `book: "frozen"`, `book_label`, `track`; the page prints which book it measured.
- **It never falls back to the research book.** Rows missing → each sleeve returns a "not computed" note
  and no factors. Only rebalances 1–12 (composite rows only) still read `portfolio.attribution`, and say
  `book: "research"` in amber.
- The "what changes" column (`/diff`) takes BOTH sides from the frozen rows when either side is a
  ledger-era book (`exposures.book = "frozen"`); predicted TE and specific share are then null, because
  the stored rows hold exposures, not variance.
- NOT changed: the per-sleeve gross-exposure chain (`/gross-exposure`) and the diff's risk chain still
  read the research component labels (`portfolio.risk_diagnostics`).
- **Frozen target rows are read through `trading.target_positions_keyed`, never the bare table, whenever
  the row is joined to data by `isin`** (`[02-LINK]` Stage 3, 2026-12-10; webapp `5c3f25d`). The frozen
  table is immutable and keeps the key a book was frozen with; the view returns the same rows with `isin`
  translated through applied `secmaster.lineage_links` rows (`isin_frozen` = the stored value). Five
  queries in `api/routers/trading.py` and one in `portfolio_monitor.py` use it (Everpure in rebalances
  34 / 36). A new query that joins on the bare table would show such a name with no sector, price or name.
- Known local-only noise: `run-requests` 500s under the Windows pg8000 dev driver
  (`:r IS NULL OR rebalance_id = :r`); production (psycopg2) is unaffected.

## Words for the two records ([10-TRKR] D1/D3, 2026-12-08)

- **Simulated** = the research book (`*_full` labels): one optimizer run from 2005, including its
  2024+ out-of-sample years. Never call any part of it "live" — the modeled pages say
  "out-of-sample (simulated)" and "simulated to YYYY-MM".
- **Actual (paper)** = the IBKR paper account's own record from its first traded close (2026-08-07),
  on the `/ibkr` page and the paper band of the landing card.
- The two are shown side by side and labelled; they are never joined into one line.
- Reconciliation wording (`/recon`, PaperTrack legend): a price break is a gap over 5%, the same
  way, on two book days running (`[10-PXCAL]`, calibrated 2026-12-08). The old "thin-name marks,
  expected noise" text described a threshold that no longer exists.
