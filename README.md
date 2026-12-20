# odds-anomaly-bot

Telegram bot that watches Spanish bookmakers and alerts when one of them prices a
**player or team statistics market** (fouls, tackles, shots, shots on target, corners)
far above what the rest of the market says it is worth.

It reads four independent price sources every few minutes, links the same match and the
same player across them, removes each bookmaker's margin to get a *fair* probability,
and flags prices with a large expected value (EV).

| Source | How it is read | Player markets | Team / match markets |
|---|---|---|---|
| Codere (+ Sportium / Marcaapuestas, same feed) | public JSON API | fouls won/committed, tackles, shots, shots on target | shots, shots on target, fouls, tackles, corners |
| Paf (Kambi) | public offering API | fouls committed, shots, shots on target (Opta) | shots, shots on target, fouls, corners |
| Winamax | Socket.IO API (`tournament:<id>` / `match:<id>` routes) | fouls won/committed, shots, shots on target | shots, shots on target, fouls, corners |
| bwin | CDS API (needs the site's public access id) | fouls committed, tackles, shots, shots on target | shots, shots on target, corners |
| 888sport | Spectate JSON API (cookies from the website) | shots, shots on target | shots, shots on target, corners |

## How the fair price is computed

For every market (match + statistic + player/team) each bookmaker group gives an
independent opinion:

1. **Two-way markets** (over/under at the same line) are de-vigged:
   `p_over = (1/odds_over) / (1/odds_over + 1/odds_under)`.
2. **One-sided ladders** (`1+`, `2+`, `3+`…) are fitted with a Poisson distribution plus a
   multiplicative margin. The fair probability at a line is the priced probability divided
   by the fitted margin, or the Poisson tail when that exact line is not priced
   (only one step beyond the priced range).
3. The fair probability is the **median** over the *other* bookmaker groups, never the one
   being evaluated. `EV = odds × p_fair − 1`.

Alert levels (configurable in `config.yaml`):

* **VALOR** — EV ≥ 10 % with two or more sources, or EV ≥ 25 % with one.
* **ERROR PROBABLE** — EV ≥ 60 %. Large gaps can be voided by the bookmaker as a
  *palpable error*.

Example (13/12/2026, Real Madrid - Osasuna): Codere paid **2.00** for Aimar Oroz to win
2+ fouls. Winamax's ladder (1.03 / 1.32 / 1.98 / 3.4 / 7 / 15) fits Poisson λ ≈ 2.66 with a
5 % margin, giving a fair price of **1.39** → **EV +44 %**.

## Quick start

```bash
cp .env.example .env          # fill in TELEGRAM_* and BWIN_ACCESS_ID
pip install -r requirements.txt
python -m oddsbot check       # can this machine reach every bookmaker?
python -m oddsbot once        # one cycle, prints alerts instead of sending them
python -m oddsbot run         # loop forever and send alerts to Telegram
python -m oddsbot report      # closing-line value (CLV) of past alerts
```

### Docker (VPS)

```bash
mkdir -p data && chown -R 1000:1000 data   # the container runs as UID 1000
docker compose up -d --build
docker compose logs -f
```

Alert history lives in `./data/oddsbot.sqlite`.

## Picks (`/rachas`)

Leagues: LaLiga, Premier League, Serie A, Bundesliga and Ligue 1 (`leagues:` in `config.yaml`,
each with its ESPN code and its id in every bookmaker; `enabled: false` pauses one). The bot keeps
two seasons of every league from ESPN's public API in `data/history.sqlite` (SofaScore blocks
data-centre IPs) and, for every over line the bookmakers offer, estimates the probability and
compares it with the best price: `EV = best_odds × p − 1`.

* Markets — team: shots, shots on target, corners, cards, fouls committed, goalkeeper saves.
  Player: shots, shots on target, fouls won, fouls committed, **total fouls** (committed + won:
  bwin's "Jugador - Total de faltas"), goalkeeper saves (only matches of 60+ minutes).
* **Model** (`oddsbot/model.py`): `league average at that venue × team "for" rating × opponent
  "against" rating`, one set of ratings per league, recent matches weigh more, few matches are
  pulled toward the average. Players: rate per 90 min (pulled toward their own long-run rate) ×
  usual minutes × how this opponent and venue change the count.
* **Recalibration** (`oddsbot/calibration.py`): once a day the bot backtests itself and fits a
  two-number correction per market (Platt scaling), fitted on the older half of past matches and
  kept only where it improves the newer half. `python -m oddsbot calibrate` does it on demand.
* **Market mix**: `market_weight: 0.4` mixes the model (60 %) with the other bookmakers' own
  probability (40 %, margin removed, two-way when an under price exists).
* The **streak** (hits in the last 20 matches) is shown with every pick; `require_streak` filters.
* **Line-ups**: about an hour before kick-off player picks are marked ✅ starter / 🪑 not
  starter, and you are warned if a player you were alerted about does not start.
* **Telegram**: alerts for picks above `alert_min_ev` (and `alert_max_est_odds`), each with a
  suggested stake (a quarter of Kelly, `staking:`) and a **💸 Apostado** button that records your
  real bets. `/rachas`, `/manana`, `/balance`, `/resumen`, `/estado`; a morning summary at 10:00.
* **Anomalies** between bookmakers are only sent when 2+ other bookmakers agree, the odds are at
  most 5.00 and the model also sees value (`anomaly_filters:`).

```bash
python -m oddsbot sync              # download the history (first time with 5 leagues: ~10 minutes)
python -m oddsbot rachas            # print today's / tomorrow's picks without sending anything
python -m oddsbot backtest          # model vs pure streak on past matches (each predicted from earlier ones)
python -m oddsbot backtest --tune   # try several half-lives / prior strengths, prints the best
python -m oddsbot calibrate         # fit the recalibration now (the bot also does it daily)
python -m oddsbot balance           # hit rate, profit and CLV of the picks already played
```

### Results tracking (`/balance`)

Every pick listed and every pick alerted is stored the first time it appears, with its price;
its line is then followed until kick-off (closing price). After the match the ESPN result
settles it (a player who did not play = void). `/balance` shows hit rate vs the model's
expectation, profit at 1 unit per pick, **CLV** (price taken vs closing price: positive and
frequent means the bot finds real value, and it shows up long before profit does), a breakdown
by teams / players / estimated odds, and your own bets (button) separately.

Not available: the referee for card markets (ESPN does not publish LaLiga referees) and
888sport (its API needs a session that only a real browser creates).

If another program reads the same Telegram bot (e.g. a second bot using the same token with
polling), Telegram answers 409 and commands stop working: use a separate bot token.

## Measuring whether it works

Every alert is stored with the price taken. Until kick-off the bot keeps updating the latest
price of that selection, so `report` shows the **closing line value**: if the prices you take
are consistently better than the closing prices, the edge is real — a much faster signal than
waiting for hundreds of results.

## Adding a league

Each league needs one id per bookmaker in `config.yaml`:

* **Codere**: open the league in `m.apuestas.codere.es`, DevTools → Network →
  `Event/GetEvents?parentId=<id>`.
* **Paf**: the Kambi path, e.g. `football/england/premier_league`.
* **Winamax**: the URL `/apuestas-deportivas/sports/<sport>/<category>/<tournament>`.
* **bwin**: the `competitionIds` value in the `cds-api/bettingoffer/fixtures` request.

## Tests

```bash
pip install pytest && python -m pytest -q
```

## Notes

* For personal use. Requests are light (one cycle every 3 minutes) and only read public pages.
* Requests impersonate Chrome's TLS fingerprint (curl_cffi): several bookmakers reject plain HTTP clients even from Spanish IPs.
* Bookmakers change their front-ends; if a source starts failing, `check` shows which one.
* Betting involves risk of loss. +18. [juegoseguro.es](https://www.juegoseguro.es)
