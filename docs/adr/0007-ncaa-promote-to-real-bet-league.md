# Promote NCAA from a paper-data-only league to a full real-bet league

Follows the NCAA arc begun in ADR-0002 (paper-only) and parallels ADR-0006
(EuroLeague, which stays paper-only). This ADR records the agreed design —
grilled round-by-round on 2026-11-29 — by which NCAA becomes a real-bet league
alongside NBA.

## Context

Today NCAA is `notify: False` (ADR-0002): the heartbeat harvests NCAA
Danske+Pinnacle odds into `paper_bets` tagged `league='NCAA'` and settles paper
bets to final scores via the `ncaa` connector (ADR-0003), but touches nothing
live. The whole scanner — NBA included — is **prematch** (`event_type:
prematch`); there is no live/in-play margin engine for any league.

Promoting NCAA therefore means pushing it through the *existing* real-bet
workflow. Grounded facts that bound the design:

- The real `bets` table has **no `league` column** (main.py ~1800). `place_bet`
  hardcodes `"NBA"` when arming the near-close pulse (~2438). `settle_bets`
  grades real bets via `grade_bet`, which already reads `bet_row.get('league')`
  → so once a league is stored, NCAA settlement routing **works with no further
  grading changes** (the `ncaa` connector is already dispatched by `score_source`).
- `/api/opportunities` (~2367) is NBA-wholly-hardcoded: it pins `nba_league`,
  then fetch/pull/analyze/log all on it. This is the only real-bet surface that
  does not already know how to be league-driven.
- `notification_rules` is a **single global rule store** (market_types, min/max
  EV, min/max odds); `ntfy_topic` is a single global KV. `bankroll_config` +
  `bankroll_transactions` are **global**.
- Near-close CLV pulse and strategy analysis are already league-scoped
  (ADR-0004/0005/0006).
- NCAA already settles paper bets, has a working `score_source: "ncaa"` score
  connector, a full-string match strategy, and team alias coverage (commit
  `e17f244`). All the correctness machinery for NCAA grading exists.

## Decisions (grilled + agreed)

- **D1 — Scope is a promotion, not a new engine.** NCAA goes live through the
  existing prematch pipeline (`notify: True`). No live/in-play margin engine.
- **D2 — All four NBA-scoped surfaces open to NCAA:** home opportunities view,
  real-bet near-close pulse arming, strategy analysis (already league-scoped),
  real-bet settlement routing.
- **D3 — Real `bets` gains a `league` column.** Migration default/backfill
  `'NBA'`; stamped on insert by `place_bet`. Settlement and near-close route by
  it. `grade_bet` already reads it.
- **D4 — Shared notification rules (not per-league).** One rule set, one
  `ntfy_topic`, one cooldown — NBA and NCAA alike. Re-evaluate once NCAA has a
  live track record.
- **D5 — Shared bankroll.** Same wallet for NBA and NCAA, existing global
  `bankroll_config`/`bankroll_transactions`.
- **D6 — `place-bet` takes its league from the frontend.** `BetRequest` gains a
  `league` field; the home view already holds it from the opportunity row.
- **D7 — Combined home feed.** `/api/opportunities` iterates all real-bet
  leagues (NBA + NCAA) and returns one list, each opportunity tagged with its
  `league`; the home page shows a league badge per edge.
- **D8 — Same notification channel and rules initially** (per D4/D8).
- **D9 (agreed default) — `place-bet` only accepts real-bet leagues** (`notify:
  True`): NBA and NCAA placeable; EuroLeague (paper-only) rejected with a clear
  error.
- **D10 (agreed default) — NCAA paper logging continues alongside real
  betting**, exactly as NBA already does (every scan logs paper bets), so
  strategy analysis keeps growing on NCAA data.

## Implementation plan (backend `main.py`)

1. **Bets migration** — in the existing schema/migrations block, add
   `ALTER TABLE bets ADD COLUMN league TEXT DEFAULT 'NBA'` guarded by the same
   `PRAGMA table_info` pattern used elsewhere; backfill existing rows by default
   (DEFAULT 'NBA' does that).
2. **`BetRequest`** — add `league: str = "NBA"` to the Pydantic model (~2322).
3. **`place_bet`** (~2410) —
   - resolve league via `_league_by_name`; if absent or `notify` is False →
     `HTTPException(400, ...)` (D9).
   - stamp `bets.league` (add to the INSERT columns/values).
   - arm the near-close pulse with the bet's league instead of the literal
     `"NBA"` (D2/D6).
4. **`/api/opportunities`** (~2362) — de-single-league (D2/D7):
   - iterate `[l for l in LEAGUES if l.get("notify", True)]` (NBA, NCAA); for
     each: `fetch_danske_spil`, `fetch_pinnacle_for_league`, `run_analysis`;
     stamp `opp["league"] = league_name` on each opportunity; `log_paper_bets`.
   - rely on the shared pinnapi `sport_id=3` cache (single pull serves all
     leagues — no quota increase), same freshness semantics as the heartbeat;
     keep a single `PURPOSE_MANUAL` pull for the explicit `refresh=true` path.
   - aggregate all opportunities into one `data` list; `count = len(all)`.
   - after the loop call `update_clv_for_placed_bets` once with the combined
     data (it is league-scoped internally by bet league).
5. **Near-close re-arm** (~355) — in the startup `rearm_near_close` real-rows
   loop, use `row['league'] or "NBA"` instead of the literal `"NBA"` so real
   NCAA bets get their closing-line pulse (D2). `perform_clv_snapshot` already
   routes by bet league — no change.
6. **No changes:** `settle_bets` (grading already league-driven via
   `grade_bet` + `_score_source_for_league`), `check_and_notify` (operates on
   opportunities generically — D4/D8 shared rules/topic), bankroll (global —
   D5), paper settlement (already league-scoped).

## Implementation plan (frontend)

7. **`Opportunity` interface** (`frontend/app/page.tsx` ~11) — add
   `league?: string`.
8. **`handleConfirmBet`** (~168) — include `league: selectedBet.league` in the
   POST body.
9. **Home view** — render a league badge/label on each opportunity card from
   `op.league` (D7); the combined feed returns both leagues. Optional: a league
   filter dropdown mirroring the paper-trading filter. No change needed to the
   `LEAGUE_OPTIONS` list (already has NCAA in the strategy tab).

## Out of scope

- No live/in-play data (prematch only, unchanged for every league).
- No per-league notification rules or per-league bankrolls (D4/D5 — revisit
  later if wanted).
- EuroLeague stays paper-only.

## Consequences

- NCAA becomes the second real-bet league. `place_bet` stamps league, the home
  view shows NBA + NCAA edges, real NCAA bets settle via the existing `ncaa`
  connector, and near-close CLV covers them.
- Shared notification rules and bankroll now drive two sports; acceptable while
  NCAA is young, re-evaluate after a live track record.
- No new env vars (PINNAPI_KEY already present). No new dependencies.

## Verification

Production is the only environment and is shared. Only these are safe to call
against it: `docker compose ps`, `GET /api/health`, and backend logs. Do **not**
hit `/api/opportunities`, `/api/place-bet`, `/api/settle-bets`,
`/api/force-scan`, or `test-notification` to verify — they are side-effecting
and would scrape Pinnacle / Danske Spil and mutate the production DB. To probe
side-effecting paths, use a throwaway scratch container that touches neither
production data nor the production network.

Deploy per the repo's `dsh/dev` → `./deploy.sh` pipeline (build both images,
restart, smoke-check `/api/health`).
