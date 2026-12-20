# polybtc — Polymarket BTC 5-minute Up/Down

Paper mode is the default. The bot watches public BTC 5-minute markets and can
place real orders only after you turn that on yourself, on the machine that
holds the keys. Nothing in this repository enables a funded account, and a
green week in the log does not turn live mode on.

Historical paper results in `logs/` are unreliable and incomplete. The earlier
paper run could buy both sides of one window, keep a partial size when the book
was thinner than $15, trade after a price-feed gap, and book a missing close as
`UNKNOWN` with a full loss. Those rows are not a track record. This change does
not alter the probability model in `model.py` and does not claim that model is
calibrated.

## What it trades

BTC 5-minute Up/Down markets only (`btc-updown-5m-<unix start>`).

| Rule | Value |
|---|---|
| Price floor | 0.30 per share. Exactly 0.30 is allowed. A best ask below 0.30 is skipped (`price_floor`) |
| Price cap | 0.65 per share. Exactly 0.65 is allowed. A best ask above 0.65 is skipped (`price_cap`) |
| Minimum net edge | 0.05 per share after the market's taker fee (`edge_threshold`; unchanged) |
| Stake | $15 of pUSD per entry, and only when the displayed book can fill all of it |
| Direction | one side per window |
| Default mode | paper |

Checked against public data on 2026-11-10 (no order was sent):

* The taker fee is `fee = shares × rate × price × (1 − price)` when `feeSchedule.exponent` is 1, rounded to 5 decimal pUSD (docs.polymarket.com/trading/fees). On 2026-11-10 Gamma reported `rate 0.07`. On 2026-12-04 the last v1 window (`btc-updown-5m-1796151300`) and current v2 windows both report `feeSchedule` `{rate: 0.05, exponent: 1, takerOnly: true, rebateRate: 0.2}`. 0.05 is the published BTC 5-minute and 15-minute taker rate. At 100 shares that is $1.25 at 0.50 and $1.20 at 0.60. Makers pay zero. This bot takes liquidity, so the taker fee applies. The edge check is `fair − (ask + fee per share)` with that schedule. `takerBaseFee`, CLOB `tbf`/`mbf`, and `GET /fee-rate` `base_fee` are 1000 on these markets and are not the rate. `rebateRate` 0.2 is a maker rebate fraction, not a reduction of the taker fee. The bot reads `feeSchedule` from Gamma and compares it to CLOB `fd.r` / `fd.e`. `fee_rate_default` in `config.toml` is used only when Gamma omits the rate.
* The order book on 2026-11-10 reported `tick_size` 0.01 and `min_order_size` 5, while CLOB market info reported `mts` 0.001 and `mos` 5. A live v2 book on 2026-12-04 (`btc-updown-5m-1796365500`) reported `tick_size` 0.01, `min_order_size` 5, and CLOB `mts` 0.01 / `mos` 5. Older resolved v1 and v2 windows still report `mts` 0.001. Prices must fit the coarsest of those ticks. If the tick sources disagree in a way that is not a multiple, the bot does not send an order.
* Market version `v1` is CTF (`clobTokenIds`). Version `v2` is Polymarket Protocol V2, which started for new crypto markets on 2026-12-01 at 2:00 PM ET (`btc-updown-5m-1796151600`). Trading ids for v2 are `positionIds`. On the BTC 5-minute markets fetched 2026-12-04 those ids matched `clobTokenIds`. A v2 market is traded only when it is still BTC, 5 minutes, 300 seconds, Chainlink BTC/USD TWAP60, with both outcome ids. Any other version, including `v3`, is not traded. A rules skip is logged as `market_rules:<check>`, for example `market_rules:version`.
* Resolution source: Chainlink BTC/USD 60-second TWAP (`https://data.chain.link/streams/btc-usd-twap-60s-streams`). Up if the final TWAP is greater than or equal to the TWAP at the start. Down otherwise. The bot reads that Chainlink spot and TWAP60 series from PolyBolt (`wss://ws-live-v2.polymarket.com/ws`). Coinbase prices are only a lag nowcast for the unchanged model. They are not the settlement price. A resolved v2 market still reports `closed`, `outcomePrices` of 0 and 1, and `eventMetadata.finalPrice` / `priceToBeat`. Its `resolutionStatus` is `resolved` and `umaResolutionStatus` is empty. Settlement keeps using the outcome prices and those two prices.

## What a live order actually does

The displayed book must already show asks at prices that are on the tick, at least 0.30, at most 0.65, and still have at least 0.05 of edge after the fee. Exactly 0.30 and exactly 0.65 are inside the band. The comparison is the ask itself, the same number `max_price` uses, not ask plus the fee. If the best ask is below 0.30, the bot skips that side with reason `price_floor` and does not buy a higher ask behind it. A marketable buy would take that cheaper ask. Above 0.65 the reason stays `price_cap`. Paper and live use this same check. If the book does not pass, the bot skips the window. It does not shrink the stake to whatever size is sitting there.

`[trader] depth_cushion_mult` (default 1.5, and it must be at least 1) applies in paper and in live. Asks that pass the floor, the cap, the tick, and the edge must cover `stake * depth_cushion_mult`, or the side is skipped with `insufficient_depth`. The order and the paper trade stay sized to the stake. A book that can fill $15 but not $22.50 is skipped in both modes, so they pick the same entries.

When the book passes, live mode sends one Fill-or-Kill (FOK) buy through the official `polymarket-client` (`AsyncSecureClient.create_market_order` then `post_order`) for the stake. `[live] order_type` defaults to `FOK`. Set it to `FAK` to keep fill-and-kill. `limit_price` starts at the last ask the stake would consume. `[trader] limit_price_extra_ticks` (default 1, a whole number of at least 0) may raise that cap by that many ticks, and only while each candidate stays at or below `max_price`, below 1, on the tick, and still clears `edge_threshold` after the fee. A missing tick does not raise the cap. Paper still fills the displayed asks at their prices, so the paper VWAP is the book, not the live cap. The extra tick is there so a one-tick flicker in flight does not miss a FOK the snapshot already cleared.

Unavoidable exchange behavior, from the current order docs:

* The book can move after the check. FOK buys the whole stake at or below `limit_price`, or it buys nothing. It does not leave a partial position. FAK, if you set it, buys the shares still available at or below the cap and cancels the rest. The bot keeps the actual fill and does not send a second order to top the position up.
* A zero fill that the API confirms (including a FOK miss, a validation reject, or a reconcile that proves the order never landed) may be retried once, on the same side only, and only when the gates still pass on a fresh check. `max_attempts_per_window` stays 2. The other side stays blocked for that window. A window still cannot hold more than one filled position.
* `live_submit` rows in `trades.jsonl` include `error_class` and `error_message` for a failed or ambiguous post. The message is truncated and stripped of known secrets. `reason` is `submit_timeout` only when `asyncio.wait_for` actually hits `submit_timeout_s`. An exception from `post_order` is `submit_error:<Class>`. A validation or user-input reject is `not_sent` with `validation:<Class>` and does not count as an ambiguous submit.
* After `submit_unknown`, the bot waits `reconcile_delay_s` (3 seconds) and reads open orders and account trades for that token. It tries up to `reconcile_attempts` (3) times. It does not post again during that lookup. A confirmed miss (`absent` / `confirmed_not_placed`) drops the reserved stake and the same side can be evaluated again, still under `max_attempts_per_window` and the time and edge gates. A fill or partial is locked and is not retried. If the lookup fails, or more than one trade could match, the intent stays `submit_unknown` and does not retry yet.
* If the HTTP response is lost, the intent is already on disk as `submit_unknown`. The bot looks up the order and account trades before it will send anything else. If the lookup fails, or more than one trade could match, it stays unresolved and does not retry.
* This market had taker delay enabled (`itode: true`). A `delayed` response is not a fill. The bot polls `get_order` and account trades. Amounts of zero on that response are not a position.
* A FOK or FAK order is not supposed to rest. If one is still live, the bot calls `cancel_all` for this account. Use an account that this bot is the only trader on.
* Each live intent records the planned fill (`planned_shares`, `planned_vwap`, `planned_cost_usd`, `planned_best_ask`, `planned_limit_price`, `planned_edge`, `order_type`, `depth_cushion_mult`) on the intent and in `trades.jsonl`. When the attempt fills, partially fills, or misses, that log also records `actual_shares`, `actual_vwap`, `actual_cost_usd`, `price_slippage` (`actual_vwap - planned_vwap`), `share_fill_ratio` (`actual_shares / planned_shares`), and the miss reason. The trade CSV and `trades.db` columns are unchanged.
* Each live intent also stores a `latency` dict, rounded to 2 decimal milliseconds: `book_age_ms` and `feed_age_ms` at intent creation, then `queue_wait_ms`, `prepare_ms`, `post_order_ms`, and `total_submit_ms` after submit. The same dict is written on `live_submit` and `live_fill_quality` rows. Timing uses `time.perf_counter()`. Raw perf-counter values stay in memory and are not written to `execution_state.json`, so a restart leaves missing `queue_wait_ms` and `total_submit_ms` as `None`. `execution_loop` wakes on an `asyncio.Event` when an intent is queued, with a 0.2 s timeout for eligibility and housekeeping.
* Until trade records arrive, a matched size can be valued at the limit price, which is the worst price the order was allowed to pay. Settlement PnL uses the trade cost once those records exist. `cost_basis` is `trades`, `human`/`e6`, or `limit_price_cap`.
* Fees are charged by Polymarket at match time in pUSD. They are not a field inside the signed order. Winning shares redeem for $1. Losing shares redeem for $0. The bot does not redeem; it accounts the resolution.

Open cost of unsettled fills, plus the stake reserved by an in-flight intent, cannot exceed `max_open_cost_usd` (250 in this `config.toml`). One window still cannot exceed the configured stake. Before a live order the bot also reads pUSD balance and allowance (`get_balance_allowance` for collateral, cached for `balance_max_age_s`, 15 seconds). If the lower of those is below the stake plus the taker-fee estimate, the side is skipped with `insufficient_balance`. That read does not place an order and does not change approvals.

A `submit_unknown` reserves its stake until a lookup says the order is absent, until a fill is booked at the actual cost, or until the reservation expires. On every startup, including a paper startup, those intents are cleaned before new entries. Paper mode still never posts. When a key and wallet are present and no proxy is set, startup does the same read-only order and trade lookup and then closes the client. When they are not present, an intent whose window ended more than `unknown_expire_s` (1 hour) ago is marked `expired` with reason `unresolved_after_window` and stops counting toward the cap. The event is `reservation_released` in `events.jsonl`. The same sweep runs while the process is up: once a window has ended, a lookup with no fill releases the stake immediately, and an unknown that is still unresolved an hour after the window drops off the cap.

## Compounded profits ladder

`ladder.py` defaults to off (`enabled = false`). While it is off, every entry uses the fixed `[trader] size_usd` stake ($15), and `python bot.py --check` prints `ladder: off`. This checkout's `config.toml` has `[ladder] enabled = true` and `[live] enabled = false`, so `--check` prints `ladder: on` and `mode: paper`. Turning the ladder on does not turn live trading on and does not send an order.

Enable it in paper first. Set `enabled = true` under `[ladder]`, leave `[live] enabled = false`, then check and run:

```text
python bot.py --check
python -u bot.py
```

`--check` then prints `ladder: on` with the starting bankroll, the risk, and the stake range. It still prints `mode: paper` and `orders: not sent`.

When the ladder is on, `ladder.py` replaces `size_usd` with a stake taken from the bankroll:

* bankroll = `start_bankroll` (2000) plus the realized PnL of official settlements entered at or after the ladder start
* official means `settlement.row_is_official`: result `WIN` or `LOSS`, and `settle_source` one of `gamma_official`, `gamma_outcome_prices`, or `gamma_final_price`. `UNKNOWN` rows and feed-only observations are not counted and are not a loss
* the stake is the highest rung whose bankroll threshold (rung / `risk_pct`) has been reached. `risk_pct` is 0.03. The rungs are 15, 20, 25, 30, 40, 50, 60, 75, 100, 125, 150, 200, and 250. The stake steps up as profits compound and steps back down when the bankroll falls below a rung
* the stake never exceeds `max_stake_usd` (250) and never exceeds the bankroll
* the open-cost cap stays the configured `max_open_cost_usd` (250 in this `config.toml`). The ladder does not raise it. If the rung is larger than that cap, the stake is clamped down to the cap and the clamp is written to `logs/events.jsonl`. If open cost plus that stake still does not fit, the window is skipped and logged. The stake is not cut down to the leftover room
* the gates still require the displayed book to cover the whole stake times `depth_cushion_mult`. A rung the book cannot cover skips the window (`insufficient_depth`) and is logged. The stake is not cut down to the size sitting on the book, and it is not increased by the cushion
* the first `warmup_trades` (30) official settlements use the minimum rung only
* on the last `window_trades` (50) settlements, a win rate below `target_win_rate` (0.70) halves the risk. A win rate below `probation_win_rate` (0.66), or a mean return that is not positive, drops the stake to the minimum rung until that window recovers. Risk never exceeds `kelly_fraction` (0.25) of the Kelly fraction measured on the window
* drawdown from the bankroll peak of `dd_half` (0.20) halves the risk. Drawdown of `dd_probation` (0.30) drops to the minimum rung

The bankroll uses only official rows whose `mode` is the mode the process is in. Paper uses paper PnL. Live, including `live_blocked`, uses live PnL. A row with mode `unknown`, or a blank mode, is excluded from both bankrolls. The decision records `unknown_excluded` and a reason that names the count. `bot.py` appends that decision to `logs/events.jsonl` when it changes, and the same sentence is in the ladder log.

The start time is `start_time` when that value is set. When it is empty, the first start is saved in `logs/ladder_start.json`. Delete that file to count again from `start_bankroll`. A change of ladder state or stake is appended to `logs/events.jsonl` with `type` `ladder`, and the latest decision is the `ladder` object in `logs/state.json`.

The ask band is unchanged: it is still `[trader] min_price`, `max_price`, and `edge_threshold`. The ladder only changes the stake size.

## Paper and live on each trade

Every settled trade and every open position records `mode` as exactly `paper` or `live`. The value is the path that created the row: `record_paper` writes `paper` and does not send an order, and `record_position_from_intent` writes `live` after a real fill. A new insert has no default that can turn a live fill into a paper row. `unknown` is only for a legacy row the backfill cannot prove.

`logs/trades.csv` gains `mode` as its last column (`settlement.CSV_FIELDS`). `logs/trades.db` is the SQLite copy. Both are updated together. The dashboard, `view.py`, `pnl_chart.py`, and `risk_report.py` read the column. They do not write it. The correction script below is the only other writer.

### Schema

```text
trades(
  id INTEGER PRIMARY KEY,
  entry_time_la TEXT, settle_time_la TEXT, slug TEXT, side TEXT,
  ask_vwap TEXT, best_ask TEXT, fee_usd TEXT, fee_per_share TEXT,
  fair_prob TEXT, edge TEXT, shares TEXT, cost_usd TEXT,
  price_to_beat TEXT, final_price TEXT, result TEXT, pnl_usd TEXT,
  settle_source TEXT, secs_left_at_entry TEXT, sigma_ann TEXT, partial TEXT,
  entry_ts TEXT, order_id TEXT, tx_hash TEXT,
  mode TEXT NOT NULL CHECK (mode IN ('paper', 'live', 'unknown')),
  UNIQUE (slug, side, entry_time_la, entry_ts)
)

positions(
  id INTEGER PRIMARY KEY,
  slug TEXT, side TEXT, entry_time_la TEXT, entry_ts TEXT,
  order_id TEXT, tx_hash TEXT, payload TEXT,
  mode TEXT NOT NULL CHECK (mode IN ('paper', 'live', 'unknown')),
  UNIQUE (slug, side, entry_time_la, entry_ts)
)
```

`mode` has no default. An insert that omits it fails the `NOT NULL` check instead of being stored as paper.

### Migration

`bot.py` calls `trade_store.migrate_log_dir` on startup, before it settles or enters. The migration is idempotent. It creates `logs/trades.db` if needed, rebuilds a `trades` or `positions` table that has no `mode` column, and adds `mode` to an existing `logs/trades.csv`. A value that is already `paper`, `live`, or `unknown` is left alone. Only a blank or unrecognized cell is labeled.

Run it without starting the bot, from the checkout:

```text
.\.venv\Scripts\python.exe -c "import trade_store; print(trade_store.migrate_log_dir('logs'))"
```

The same command on Linux is `python -c "import trade_store; print(trade_store.migrate_log_dir('logs'))"`. It does not read `.env` and it does not send an order.

### Backfill rule

A legacy row is labeled only from evidence that distinguishes the two paths. The CSV columns that existed before `mode` (prices, fees, result, `settle_source`) are the same for paper and live, so a CSV row by itself is not proof.

Live, when nothing below also says paper: a non-empty `order_id`, `tx_hash`, `transaction_hash`, or `intent_id` on the row, on a matching `trades.jsonl` line, or on a matching filled intent or position in `execution_state.json`. `intent_id` is set only when a live fill is locked in. Paper rows never receive those fields. A `live_entry`, `live_settle`, or `live_submit` line counts as live only when it carries one of those ids.

Paper, when there is no live marker: a matching `paper_entry` or `paper_settle` in `trades.jsonl` for the same `slug`, `side`, and `entry_time_la`, or a position stored with `mode` `paper` and no exchange id.

Unknown: no evidence either way, a live log line with no exchange id (the order may never have been placed), or both a paper log and a live marker. A CSV row with no matching jsonl line and no exchange id is unknown. It is not guessed to be paper.

An explicit `paper` or `live` that conflicts with the other side is unknown when the classifier is asked to decide. The startup migration does not rewrite a cell that is already `paper`, `live`, or `unknown`. Use the correction script to change one.

### Correction CLI

Dry-run is the default. `--apply` writes `logs/trades.db` and the matching `logs/trades.csv` rows. At least one of `--before`, `--after`, or `--ids` is required. `--before` is exclusive and `--after` is inclusive. A date with no time is midnight America/New_York. Printed entry times are Eastern Time. `--ids` accepts database ids and `slug|side|entry_time_la` keys.

```text
.\.venv\Scripts\python.exe tools\set_trade_mode.py --mode paper --before 2026-12-01
.\.venv\Scripts\python.exe tools\set_trade_mode.py --mode paper --before 2026-12-01 --apply
.\.venv\Scripts\python.exe tools\set_trade_mode.py --mode live --ids 4,5 --apply
```

A later bot start does not overwrite the label this script wrote.

## Settlement

A position stays open until Gamma reports an official result: a closed market whose `outcomePrices` are 0 and 1, and/or `eventMetadata.finalPrice` compared with `priceToBeat`. If those two official signals disagree, the position stays open. A missing close is not a loss. The Chainlink print at the end of the window is logged as a provisional observation and is not the PnL.

On startup the bot reloads every unresolved position, including ones older than 15 minutes, and keeps asking Gamma. Official results are retried every 15 seconds for the first 30 minutes after the window, then every 60 seconds, with no cutoff. `UNKNOWN` and feed-only rows already in `trades.csv` are not counted as realized PnL.

The price-to-beat used for a new entry must have been received live from the PolyBolt Chainlink TWAP60 at the start second. A late backfill does not make the window tradable. A hole in the Chainlink spot series longer than `max_feed_lag_s` (6 seconds) blocks that window for the rest of the window. A book older than `[trader] max_book_age_s` (8 seconds) blocks entry (`book_stale`). Quiet books are REST-resynced from `[trader] book_resync_s` (3 seconds). The loop checks about once a second, so a book is fetched within about a second of crossing that age, and only when it is at least that old. That covers the current window's Up and Down tokens and the next window's tokens once they are subscribed. Each of those tokens is requested at most about once per `book_resync_s`. Startup raises a config error when `book_resync_s` is not less than `max_book_age_s`. The CLOB `clob-markets` refresh stays at 30 seconds. Set `[feed] source = "rtds"` only to use the legacy public socket; the default is `polybolt`.

## Install and run with Python

Use Python 3.12 from python.org (3.11 or newer; `polymarket-client` requires it). Open `D:\python\Grok_Polymarket` in VS Code if you want that editor, then use Terminal → New Terminal. The commands call `python` directly. Do not activate the virtual environment and do not run a shell setup script.

Create the folder and clone once:

```text
cd D:\python
git clone https://github.com/AlgoTrader007/Grok_PolymarketBot.git Grok_Polymarket
cd D:\python\Grok_Polymarket
```

Install:

```text
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -c "import shutil; shutil.copyfile('.env.example', '.env')"
```

Skip the copy command if `.env` already exists. Live trading is still off. On a machine where `py` is not the launcher, use `python -m venv .venv` and then `.venv\Scripts\python.exe` the same way. The Linux form of the same steps is `python3 -m venv .venv` and `.venv/bin/python`.

Fill in the PolyBolt placeholders in `.env` before expecting prices. These are not the signer private key and not the builder key:

* `POLYMARKET_CLOB_API_KEY`, `POLYMARKET_CLOB_SECRET`, and `POLYMARKET_CLOB_PASSPHRASE` are the CLOB L2 API key, secret, and passphrase.
* `POLYMARKET_CHAINLINK_API_KEY` is the Chainlink Data Streams username (the value labeled Username in the Chainlink app). PolyBolt requires it on the auth frame for Chainlink spot and TWAP60.

Leave the values blank until you have them. Do not commit `.env`.

Check the local configuration. This does not contact the exchange and does not send an order:

```text
cd D:\python\Grok_Polymarket
.\.venv\Scripts\python.exe bot.py --check
```

A default checkout prints `mode: paper` and `orders: not sent`. Until the four PolyBolt variables are set it also prints `feed.source: polybolt` and `feed.creds: no`, names the missing variables, and exits non-zero. It still does not print secret values and does not send an order. With the variables set, the same command prints `feed.creds: yes` and exits zero while paper mode is still the default.

Verify the feed from that checkout. `python bot.py --check` is the same check as the Windows command above. Then start the bot and, in a second terminal, open the viewer. Spot, TWAP60, and to-beat fill in once PolyBolt is delivering Chainlink prices. The feed line shows `polybolt` and `live`. Feed lag stays on that same line. If the variables are missing, the process stays up, shows the missing names in that feed status, and waits. It does not tight-loop reconnects and it does not send an order.

```text
python bot.py --check
python -u bot.py
```

```text
python view.py
python view.py --mode paper
python view.py --mode live
```

On this VPS the same three commands are `.\.venv\Scripts\python.exe bot.py --check`, `.\.venv\Scripts\python.exe -u bot.py`, and `.\.venv\Scripts\python.exe view.py`.

Run in the foreground. This is the supported way to run it. Leave the terminal open.

```text
cd D:\python\Grok_Polymarket
.\.venv\Scripts\python.exe -u bot.py
```

Stop that process with Ctrl+C in the same terminal. The process saves `logs\execution_state.json`, and if a live client was connected it requests cancellation of resting orders, then exits. Ctrl+C does not turn live mode on and does not delete logs or `.env`. A hard close of the terminal can skip that cancel request; use Ctrl+C when you want the graceful stop. The process does not restart itself.

This repository does not register a Windows service, a Task Scheduler job, or a restart loop. Closing the terminal stops the bot until you start `bot.py` again yourself.

Status and logs, from a second terminal while `bot.py` is running:

```text
cd D:\python\Grok_Polymarket
.\.venv\Scripts\python.exe view.py
.\.venv\Scripts\python.exe -c "print(open(r'logs\state.json', encoding='utf-8').read())"
```

`view.py` reads `logs\state.json` beside `view.py`, not whatever directory the shell happens to be in. Ctrl+C stops only the viewer. `bot.py` keeps running. The clock is the `timezone` in `config.toml` (currently America/New_York, Eastern Time) and is shown with that timestamp's numeric UTC offset. It is not relabeled ET or converted to the Windows time zone. Windows does not ship that zone database; `tzdata` in `requirements.txt` supplies it.

If the picture stops changing, check the file from a new terminal:

```text
py view.py --diag
```

`writer: advancing` means `bot.py` is still updating the file, so a frozen window is the viewer or a paused console. `writer: mtime did not change` together with `pid_alive: True` means that process is up but its state writer is not updating the file. `pid_alive: False` means that process is gone. The command prints the absolute path, the pid inside the file, and the file's age. It does not read environment variables and does not send an order.

Selecting text in a Windows console can pause the program that owns that window until you press Esc or Enter. `--diag` is a separate process, so it can still see the file while the viewer window is paused. A screenshot of a still frame does not by itself show which of these happened.

Report, using a calendar day in America/Los_Angeles:

```text
.\.venv\Scripts\python.exe risk_report.py --day 2026-11-10
.\.venv\Scripts\python.exe risk_report.py --day 2026-11-10 --mode paper
```

The report prints each row's mode and the paper, live, and unknown totals. `--mode` limits the day and the green-week check to that mode. Rows with mode unknown are called out as excluded from the ladder bankroll. The day key is still the date prefix of `entry_time_la`.

The report is also written to `reports\2026-11-10.md`. It does not place orders and does not enable live mode.

Skip counts, from the same checkout. This reads `logs\events\skips.jsonl` and does not send an order:

```text
.\.venv\Scripts\python.exe skip_report.py
.\.venv\Scripts\python.exe skip_report.py --day 2026-11-10
```

`price_floor` is a best ask below `min_price`. `price_cap` is a best ask above `max_price`. `market_rules:version` is a market version this bot does not trade. `insufficient_balance` is a live skip when pUSD balance or allowance is below the stake plus the fee estimate. A repeated evaluation of the same window, side, and reason set is one line.

## Live PnL chart

Run this in a third terminal while `bot.py` is running. It only reads `logs\trades.csv` and `logs\state.json` next to the script. It does not read `.env` and it does not send orders. Ctrl+C closes the chart and leaves the bot running. Times follow `timezone` in `config.toml` (currently America/New_York, Eastern Time), not the Windows clock.

```text
.\.venv\Scripts\python.exe pnl_chart.py
.\.venv\Scripts\python.exe pnl_chart.py --day
.\.venv\Scripts\python.exe pnl_chart.py --mode paper
.\.venv\Scripts\python.exe pnl_chart.py --mode live --since 2026-11-01 --interval 5
.\.venv\Scripts\python.exe pnl_chart.py --png pnl.png
.\.venv\Scripts\python.exe pnl_chart.py --web
```

`--mode` is `all` (the default), `paper`, `live`, or `unknown`. The chart title shows which one is drawn. A missing mode on an old row is unknown.

`--day` with no date is today in the config timezone. `--png` writes one image and exits. `--web` serves the same image at `http://127.0.0.1:8765/` on that machine only; open it in a browser on the Remote Desktop session. If the desktop window cannot open, use `--web`. A state file older than 5 seconds is marked STALE. A locked or half-written file is retried, and the chart keeps the last read that succeeded. Official settlements are the only rows on the realized line. Open positions are marked only when the state file has a bid or an explicit mark for them.

## Dashboard

The dashboard is the main analysis view. It shows the live picture from `view.py`, the official PnL from `pnl_chart.py`, skip reasons, breakdowns, and a trade table. It is read-only. It does not read `.env`, it does not import the trading loop, and it does not send orders.

The header Mode control is All, Paper, Live, Unknown, or Paper vs live. It opens on the bot's current mode from `logs/state.json` (`live_blocked` counts as live). If that file is missing, or the mode is neither paper nor live, it opens on All. Every KPI, chart, breakdown, heatmap, and the trade table uses that filter. Unknown rows are left out of Paper, Live, and the comparison, and the page says so. The trade table has a mode badge. Export CSV includes the `mode` column. Paper vs live draws both cumulative lines and a side-by-side net, trade count, and win rate.

The API accepts `mode` on `/api/analytics`, `/api/trades`, `/api/trades.csv`, and `/api/skips`. Omit it, or pass `all`, to include every row. `compare` is the paper-versus-live view. `/api/meta` returns `default_mode` for the page.

Times and date ranges are America/New_York (Eastern Time). Realized PnL counts only rows that pass `settlement.row_is_official`.

From the checkout, in a terminal of its own:

```text
python dashboard.py
```

That binds `127.0.0.1:8766` and serves `http://127.0.0.1:8766/` on that machine only. Ctrl+C stops the dashboard and leaves `bot.py` running.

```text
python dashboard.py --port 8766
python dashboard.py --host 127.0.0.1
```

On this VPS the same command is `.\.venv\Scripts\python.exe dashboard.py`.

`--host` other than localhost prints a warning. The page is still read-only, but the logs would then be reachable on that interface. Leave the host at `127.0.0.1` unless you mean to share it.

The chart library is the file `static/vendor/echarts.min.js` in this repository (Apache-2.0). The page is plain JavaScript. Node.js is not required, and the browser does not load a CDN.

Open it while `bot.py` is running to fill the live panel. A state file older than 5 seconds is marked stale. Missing logs show an empty state. Turn off Live in the header to stop the refresh. Pick a date range and group by hour, day, week, or month. Max win and max loss open that trade. Each market links to `https://polymarket.com/event/<slug>`.

## Environment names

Secrets are read from the process environment and, if present, from a local `.env` file. Existing process variables win over `.env`. The file is gitignored. Do not commit it, and do not paste key values into the repository, a pull request, or a chat.

| Name | Purpose |
|---|---|
| `POLYBTC_LIVE_CONFIRM` | Must be exactly `YES` or live mode stays off |
| `POLYMARKET_PRIVATE_KEY` | Signer private key for the official SDK |
| `POLYMARKET_WALLET_ADDRESS` | Polymarket account wallet that holds pUSD |
| `POLYMARKET_RELAYER_API_KEY` | Optional. Gasless relayer only |
| `POLYMARKET_RELAYER_API_KEY_ADDRESS` | Optional. Relayer key address |
| `POLYMARKET_BUILDER_API_KEY` | Optional. Builder wallet deployment only |
| `POLYMARKET_BUILDER_SECRET` | Optional. Builder secret |
| `POLYMARKET_BUILDER_PASSPHRASE` | Optional. Builder passphrase |
| `POLYBTC_KILL` | Set to `1` to latch the kill switch |
| `POLYMARKET_CLOB_API_KEY` | PolyBolt CLOB API key. Not the signer and not the builder key |
| `POLYMARKET_CLOB_SECRET` | PolyBolt CLOB API secret |
| `POLYMARKET_CLOB_PASSPHRASE` | PolyBolt CLOB API passphrase |
| `POLYMARKET_CHAINLINK_API_KEY` | Chainlink Data Streams username, sent as `chainlink_api_key` |

Wallet types are chosen by the SDK, not by a hard-coded signature number. Accounts created on polymarket.com on or after 2026-05-04 use a deposit wallet (signature type 3, POLY_1271). Older email or Google accounts use a proxy wallet (type 1). MetaMask or Rabby accounts use a Safe (type 2). `POLYMARKET_WALLET_ADDRESS` is that account wallet, copied from the Polymarket profile, not a newly guessed address. The private key is the signer for that wallet. Relayer and builder keys are not required to place CLOB orders for an existing wallet. This bot will not deploy a wallet for you.

Logs pass through redaction for those secret values. Do not point the SDK at a custom host. The geoblock URL is fixed at `https://polymarket.com/api/geoblock`.

## Turn live mode on

Both of these are required. Either one alone does nothing.

1. In `config.toml`, set `enabled = true` under `[live]`.
2. In the local `.env`, set `POLYBTC_LIVE_CONFIRM=YES` and the key and wallet variables.

Then start `bot.py` in the foreground, as above. Before any order the bot also requires:

* no `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, or SOCKS proxy variables (a proxy is a failed closed check, not something the bot routes around)
* `GET https://polymarket.com/api/geoblock` returns `blocked: false` and a country other than `US` or `UM`
* `get_closed_only_mode()` is false
* the kill file `logs\KILL` is absent and `POLYBTC_KILL` is unset

If any check fails, no new order is sent. The process can still settle positions and cancel. A refused geoblock check is final for new entries until a later check passes. This host used while writing the code was geoblocked (`blocked: true`, country `US`); that is expected and is not bypassed.

There is no paper fill while live mode was requested but blocked. That avoids a paper position that looks like an order.

## Stop, cancel, and limits

Ctrl+C in the `bot.py` terminal is the stop command. To refuse new entries even after the next start, latch the kill file from any terminal. This does not start the bot and does not send an order:

```text
cd D:\python\Grok_Polymarket
.\.venv\Scripts\python.exe bot.py --kill
```

A running `bot.py` sees `logs\KILL` and stops new entries. It still exits only when that terminal gets Ctrl+C. Ctrl+C then saves state and, when a live client is connected, requests cancellation of resting orders.

Cancel resting orders without starting a trading loop. This needs the local key and wallet, places nothing, and also writes `logs\KILL`. If those variables are missing it exits without sending a cancel:

```text
.\.venv\Scripts\python.exe bot.py --cancel-all
```

Allow entries on a later start only when you mean to. This does not start the bot and does not set `POLYBTC_LIVE_CONFIRM`:

```text
.\.venv\Scripts\python.exe bot.py --clear-kill
```

Risk limits in `config.toml`: price floor `min_price` 0.30, price cap `max_price` 0.65, edge `edge_threshold` 0.05 after fees, $15 stake, one side per window, at most two attempts and only after a confirmed zero fill, and $75 of open cost. Exactly 0.30 and exactly 0.65 are allowed. The probability model is not a risk limit and was not refit.

## Update from GitHub without losing logs or secrets

`logs\`, `reports\`, `.env`, and `.venv\` are gitignored.

```text
cd D:\python\Grok_Polymarket
.\.venv\Scripts\python.exe bot.py --kill
```

Press Ctrl+C in the terminal that is running `bot.py`. Then:

```text
git status
git pull
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe bot.py --check
.\.venv\Scripts\python.exe -u bot.py
```

Leave the kill file in place if the next start must not enter. Remove it first with `python bot.py --clear-kill` only when you want entries again. `git pull` does not delete ignored logs or `.env`. If `git status` shows local edits to tracked files, resolve those before pulling. Do not copy `.env` into a commit. After a pull, `--check` should still show `mode: paper` unless you set live mode yourself. A pulled `config.toml` keeps `enabled = false`.

## Layout

| Piece | Role |
|---|---|
| `model.py` | Unchanged fair P(Up). Driftless GBM with a 60-second TWAP. |
| `bot.py` | Public feeds, gates, paper entries, official settlement, live submit loop |
| `ladder.py` | Compounded stake from official settlements. Off unless `[ladder] enabled` is true |
| `feed.py` | PolyBolt Chainlink BTC/USD spot and TWAP60. Legacy RTDS stays selectable |
| `gates.py` | Edge, ask floor, ask cap, tick, depth, staleness, one-side, and geoblock decisions |
| `live_exec.py` | Official SDK adapter, durable intents, reconcile, cancel |
| `settlement.py` | Official outcome and restart restore |
| `view.py` | Reads `logs/state.json`. Open positions show mode. `--mode` filters them. The header shows open fill cost, reserved stake, and the cap |
| `risk_report.py` | Official rows only, with mode. `--mode` filters the day. Green week does not enable live mode |
| `skip_report.py` | Counts `price_floor`, `price_cap`, and other reasons in `logs/events/skips.jsonl` |
| `dashboard.py` | Read-only browser dashboard on 127.0.0.1:8766. Mode filter. Does not send orders |
| `trade_store.py` | SQLite `logs/trades.db` and the startup migration for `mode` |
| `tools/set_trade_mode.py` | Dry-run correction of legacy modes. `--apply` writes. Does not send orders |

Logs in `logs/`: `signals.jsonl`, `trades.jsonl`, `trades.csv` (with `mode`), `trades.db` (the same rows, `mode` constrained to paper, live, or unknown), `ticks.jsonl`, `events.jsonl`, `events/skips.jsonl` (entry skips, including `price_floor` and `price_cap`), `state.json`, and `execution_state.json` (intents and open positions). Timestamps are America/New_York (Eastern Time), the `timezone` in `config.toml`, shown with the numeric UTC offset.

## Tests

`python -m pytest -q` covers config and geoblock refusal, the 0.30 ask floor, the 0.65 ask cap, the unchanged 0.05 edge, stake, stale data, the 8 second book-age gate, REST resync from `book_resync_s`, both-side blocking, partial and rejected and ambiguous submits, real `post_order` error labels, bounded unknown-submit reconcile, stuck-reservation cleanup, the pUSD balance check, duplicate prevention across a restart, official settlement retry, skip-reason counts, the compounded profits ladder (official rows, per-mode bankroll, unknown rows excluded, stake cap, and open-cost cap), the trade-mode migration, insert, and backfill, the dashboard data layer (Eastern Time ranges, the official filter, the mode filter, drawdown, redaction, and missing logs), and the Python-only command docs. The order API is mocked. No test places a real order. GitHub Actions runs that suite on `windows-latest` and `ubuntu-latest` with Python 3.12.

Not tested, on purpose: no funded account, no real order, no cancel against the production CLOB, no live geoblock pass from an allowed country, and no claim that the model would have made money. A FOK miss and a FAK partial caused by the book moving are implemented and mocked; the production matching engine was not exercised.
