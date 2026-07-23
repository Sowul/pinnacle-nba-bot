# NBA Elo rebuild plan

**Status:** accepted research direction
**Scope:** historical reconstruction, franchise continuity, season-phase policy,
roster-aware rating transitions, and validation
**Production betting scope:** regular-season games only

## Objective

Rebuild NBA Elo from canonical game results rather than importing FiveThirtyEight
ratings as truth. The rebuilt system must be reproducible from raw data, preserve every
rating transition, and support explicit research variants without mixing their state.

“Superior” means measurably better performance on later unseen seasons, not additional
complexity or a better in-sample fit. Promotion requires improvements in probability
calibration and market-relevant metrics without introducing lookahead.

The legacy formula and FiveThirtyEight data remain benchmarks. They are not authoritative
inputs to the new rating state.

## Historical boundaries

The available local artifacts have different starting points and purposes:

| Source | Earliest useful date | Role | Important limitation |
|---|---:|---|---|
| `GameResults1990-2003` | 1990-11-02 | Elo result history and warm-up | Provenance comes from archive context |
| `FourFactors1990-2003` | 1990-91 season | Historical team-game facts | Later workbooks include incomplete placeholders |
| `2/spread.csv` | 1993-11-05 | Earliest Covers-style line evaluation | Team-game grain; historical names are normalized; quote time unknown |
| Local `2/nbaallelo.csv` | 1993-11-05 | FiveThirtyEight comparison reference | Ends 2003-04-16 and contains regular season only |
| `NBA DB V2.xlsm` | 2007-10-30 | Covers lines, totals, scores, and results | Missing 2012-13 and 2013-14 despite the selector |
| `NBA DB V2.csv` | 2015-10-27 | Additional 2015-16 Covers season | Mostly empty padding; ends 2016-06-19 |

The first date in `2/spread.csv` contains 26 team-perspective rows representing 13
games. One example is Atlanta at home against Indiana: Atlanta -6, total 215, final
Atlanta 116-110.

The file is nominally 1993-94 through 2002-03. Fifty-one Charlotte rows have dates in
2006-07 but are labelled 2002-03. Raw values must remain unchanged; a separately
versioned correction may derive the canonical season.

Historical display names are not reliable identity. For example, “Brooklyn Nets”
appears in a 1993 row. Provider names and tickers may be modern labels applied
retroactively.

### Initial reconstruction window

1. Start canonical result reconstruction on 1990-11-02.
2. Treat 1990-91 through 1992-93 as Elo warm-up.
3. Begin odds-based evaluation on 1993-11-05.
4. Extend both result and market history forward from maintained sources.

Starting Elo before the first market evaluation prevents the 1993 comparison period
from being dominated by arbitrary equal initial ratings.

Historical Covers lines do not contain trustworthy observation timestamps. They may
support retrospective line comparisons, but they cannot prove a quote was available at
a specific pregame cutoff.

## Team and franchise identity

Elo continuity follows the competitive organization, not a ticker, city, nickname, or
retrospectively assigned league history.

Use one stable `franchise_id` for competitive continuity and effective-dated aliases
for each provider:

| Competitive lineage | Required treatment |
|---|---|
| Seattle SuperSonics → Oklahoma City Thunder | Continue the same rating |
| Vancouver Grizzlies → Memphis Grizzlies | Continue the same rating |
| New Jersey Nets → Brooklyn Nets | Continue the same rating |
| Charlotte Hornets → New Orleans Hornets/Pelicans | Continue the original organization’s rating |
| Charlotte Bobcats → current Charlotte Hornets | Initialize as a 2004 expansion team, then continue through the rename |

The Charlotte lineages must not be merged merely because official historical branding
was reassigned. Provider identifiers and aliases require validity ranges and source
lineage.

An expansion franchise receives an explicit versioned initialization rule. A renamed
or relocated franchise retains its existing state.

## Season-phase and betting policy

Raw data and canonical games retain:

- `preseason`
- `regular`
- `play_in`
- `playoffs`

Bet generation, model selection for production, and production execution initially
require:

```text
season_phase = regular
```

The NBA Cup championship requires a separate golden case because it does not behave
like an ordinary standings-counting regular-season game.

Rating updates and betting eligibility are separate decisions. Maintain at least two
research candidates:

| Version | Rating updates | Bet eligibility |
|---|---|---|
| `elo_regular_only` | Regular season only | Regular season only |
| `elo_all_competitive` | Regular season, play-in, and playoffs | Regular season only |

Preseason does not update the production rating initially. Play-in and playoff
K-factors, home advantage, and margin scaling are independent research parameters.
There is no assumed playoff bonus.

The production default remains `elo_regular_only` unless the all-competitive candidate
improves later regular-season predictions in leakage-safe validation.

## Rating decomposition

Keep persistent strength separate from temporary game context:

```text
effective_home_strength =
    base_home_elo
    + home_advantage
    + rest_travel_adjustment
    + active_roster_adjustment

effective_away_strength =
    base_away_elo
    + rest_travel_adjustment
    + active_roster_adjustment
```

The expected home win probability is derived from the effective rating difference:

```text
rating_difference = effective_home_strength - effective_away_strength

p_home = 1 / (1 + 10 ** (-rating_difference / probability_scale))
```

After the game, update persistent team strength:

```text
rating_delta =
    K_phase
    * margin_multiplier(final_margin)
    * (actual_home_result - p_home)
```

Store every pregame component, expected probability, rating delta, and postgame state.
Do not store only the final rating.

## Offseason transition

The transparent baseline is mean reversion:

```text
start_elo =
    league_mean
    + retention * (end_elo - league_mean)
```

The roster-aware candidate replaces one universal retention value:

```text
start_elo =
    league_mean
    + retention(roster_continuity) * (end_elo - league_mean)
    + incoming_player_value
    - outgoing_player_value
    + coaching_adjustment
```

The retention function and adjustment weights must be estimated on historical
development data. They are not manually assigned bonuses.

A stable team may retain most of its previous state. A team losing several high-minute
players should regress more aggressively. Expansion teams and teams with insufficient
history use explicit, shrinkage-heavy priors.

## Trades, signings, and availability

Team-composition adjustments require point-in-time data:

- stable player identity;
- effective-dated player/team stints;
- official transaction timestamp;
- active, inactive, suspended, or resting status known before prediction cutoff;
- starter and minutes history;
- player value calculated using only earlier games;
- coaching changes and their effective dates.

Keep three mechanisms separate:

1. **Structural roster shocks:** trades, offseason signings, departures, retirements.
2. **Temporary availability:** injuries, suspensions, scheduled rest.
3. **Realized team performance:** what completed games teach the base Elo state.

An in-season trade may create a temporary roster bridge adjustment. That adjustment
should decay as subsequent results teach the base rating about the new composition.

An injury or rest adjustment affects the pregame prediction but does not permanently
change the franchise’s base rating. Permanent and temporary adjustments must not both
count the same missing player contribution.

Roster-aware variants begin only where trustworthy point-in-time roster and transaction
data exist. The core team-only Elo may cover the longer historical window. Do not use
modern roster knowledge to reconstruct a prediction that would not have had that
information at the time.

## Required canonical data

The Elo pipeline consumes or eventually requires:

- `games`: canonical identity, phase, scheduled start, status, teams, and final scores;
- `team_game_facts`: one team perspective per completed game;
- `franchise_aliases`: provider identifiers and effective-dated names;
- `players`: stable player identity;
- `player_team_stints`: effective-dated membership;
- `transactions`: point-in-time structural roster changes;
- `player_game_availability`: information available before prediction cutoff;
- `team_rating_states`: pregame and postgame state by model version;
- `elo_predictions`: component-level pregame predictions and cutoff timestamps.

No row is eligible for evaluation unless every feature and adjustment was available
before `scheduled_start_utc`.

## Version sequence

Build and compare separate versions rather than one configurable model whose historical
meaning changes:

1. `elo_team_v1`
   - regular-season baseline;
   - fixed home advantage;
   - fixed K-factor;
   - explicit margin multiplier;
   - universal offseason regression.
2. `elo_phase_v2`
   - separate phase policies and K-factors;
   - compares regular-only and all-competitive rating streams.
3. `elo_roster_prior_v3`
   - offseason roster continuity;
   - incoming and outgoing player priors;
   - expansion and coaching transitions.
4. `elo_transactions_v4`
   - in-season trade shocks;
   - bridge adjustment that decays as games accumulate.
5. `elo_availability_v5`
   - game-specific active roster, injury, suspension, and rest adjustment.
6. Later candidates
   - dynamic home advantage;
   - travel, altitude, and back-to-back effects;
   - adaptive K-factor;
   - alternative margin-of-victory scaling;
   - separate offensive and defensive strength.

Each version is an independently reproducible transformation with immutable parameters
and a unique `model_version`.

## Validation and promotion

Use chronological, walk-forward evaluation:

- historical research/train window;
- later validation/model-selection window;
- most recent untouched forward-test window.

Do not select parameters on the forward-test period. All source joins, roster events,
injuries, and market observations must respect their real availability time.

Primary metrics:

- log loss;
- Brier score;
- calibration by probability bucket;
- margin prediction error;
- performance by season and phase;
- later, comparison against market-implied probability and spread.

Secondary diagnostics:

- home/away performance;
- expansion and relocation transitions;
- first 20 games after offseason;
- first 10 games after a major trade;
- back-to-back and travel regimes;
- stability across eras.

A candidate is promoted only if it improves validation and forward performance without
materially worsening calibration, reliability, or operational complexity. Strong
in-sample results are diagnostic only.

## Operational work before Elo research

Complete the ingestion foundation first:

1. Commit and push the current phase-aware pipeline, then require green Windows and
   Ubuntu checks.
2. Add sequential, rate-limited, resumable:
   - `backfill --start YYYY-MM-DD --end YYYY-MM-DD`
   - `coverage --season YYYY-YY`
3. Rebuild a complete recent season and validate postponed games, reschedules, phase
   classification, source corrections, empty dates, and NBA Cup treatment.
4. Add unattended daily collection that revisits:
   - yesterday;
   - today;
   - unresolved games;
   - a short correction window.
5. Build canonical historical results and `team_game_facts`.
6. Reproduce `elo_team_v1` before researching enhancements.

## Acceptance criteria

The foundation is ready for Elo when:

- every completed regular-season game in the target window has canonical identity and
  final scores;
- source coverage gaps and unmatched finals are reported explicitly;
- franchise aliases reconcile every historical name without merging competitive
  lineages;
- repeated backfills are idempotent;
- rating states can be regenerated from raw results;
- pregame predictions use only information known at their recorded cutoff;
- regular-season betting eligibility is enforced independently from rating-update
  policy;
- baseline output is comparable with the local FiveThirtyEight overlap without using
  FiveThirtyEight ratings as an input.

## Open research decisions

- Whether the long-term result history should begin in 1990 or be extended to the
  earliest NBA season supported by a reliable source.
- Whether postseason games improve next-season regular-season calibration.
- How the NBA Cup championship affects rating and betting eligibility.
- Which point-in-time roster, transaction, and availability sources are reliable enough
  for historical reconstruction and live operation.
- Whether player value is best represented through a player-level Elo contribution,
  adjusted plus-minus prior, minutes-weighted impact estimate, or a simpler continuity
  proxy.
- Whether Polymarket evaluation should optimize directly for calibrated win probability,
  expected value after fees, or a later portfolio-level objective.
