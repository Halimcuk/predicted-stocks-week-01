#!/usr/bin/env python3
"""Kapuas Week Conviction: live paper-trading bot for predicted-stocks-week-01.

Strategy (from the prose brief, written fresh for this entry):
  Universe SPY/QQQ/AAPL/NVDA/MSFT/AMZN. Each NYSE session, score every symbol
  by (return since the session open + return over the last 60 minutes),
  divided by intraday volatility (mean 5-minute bar range). Hold only the
  top three positive scores. Total exposure is capped at 60% of equity,
  30% per symbol (35% for the ETFs SPY/QQQ). Entries go in two tranches:
  60% of target first, the remaining 40% only after price rises 0.4% above
  the entry (pyramid into a confirmed runner). Per-symbol stop at -0.9%,
  trim half at +1.8%, and a hard daily portfolio stop at -1.2% that flattens
  everything until the next session. Everything is flattened 15 minutes
  before the NYSE close (13:00 ET early close on 24 Dec included); nothing
  is held overnight.

Prices come from the public Yahoo Finance chart feed (5-minute bars) with a
Stooq last-quote fallback, using only the standard library. Orders never
touch an API key in this process: they go through a vault helper process
(see README.md). The helper path comes from the environment variables
PREDICTED_CONNECTOR (connector name, passed through for the helper's own
configuration) and PREDICTED_HELPER (path to a Python helper script). The
helper receives subcommands: account, positions, fills, and
order --symbol S --side buy|sell --notional USD --client-order-id ID
--asset-class stock --type market --time-in-force day, and prints JSON.

Every stock order carries client_order_id mf1.<commit8>.<n>, where commit8
comes from the RACE_COMMIT8 environment variable and n is a counter kept in
a JSON state file next to this bot, so ids stay unique across restarts.

BOT_MODE=dry is the default: the bot prints its plan and sends no orders.
BOT_MODE=live sends orders through the helper. The loop polls every
300 seconds. Network and helper errors are logged and the next cycle
retries; HTTP 429 responses are honoured with a longer backoff. Sells are
capped at 98% of the current position value so a sell can never exceed
the holding. Only asset_class "stock" orders are ever placed.
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

UNIVERSE = ["SPY", "QQQ", "AAPL", "NVDA", "MSFT", "AMZN"]
ETFS = {"SPY", "QQQ"}
MAX_TOTAL_EXPOSURE = 0.60
MAX_PER_SYMBOL = 0.30
MAX_PER_ETF = 0.35
TOP_N = 3
FIRST_TRANCHE_FRACTION = 0.60
PYRAMID_TRIGGER = 0.004        # +0.4% above entry before tranche two
STOP_PER_SYMBOL = -0.009       # -0.9%
TRIM_TRIGGER = 0.018           # +1.8% trim half
DAILY_STOP = -0.012            # -1.2% portfolio stop for the day
SELL_CAP_FRACTION = 0.98       # never sell more than 98% of a position
POLL_SECONDS = 300
FLATTEN_MINUTES_BEFORE_CLOSE = 15
MIN_ORDER_NOTIONAL = 25.0      # skip dust orders
ET = ZoneInfo("America/New_York")

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.environ.get("BOT_STATE_PATH", os.path.join(HERE, "bot_state.json"))


def log(message):
    stamp = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"[{stamp}] {message}", flush=True)


# --------------------------------------------------------------------------
# Persistent state (order counter, day anchor, per-symbol trade memory)
# --------------------------------------------------------------------------

def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        if isinstance(state, dict):
            state.setdefault("counter", 0)
            state.setdefault("day", None)
            state.setdefault("day_start_equity", None)
            state.setdefault("daily_stopped", False)
            state.setdefault("symbols", {})
            return state
    except (OSError, ValueError):
        pass
    return {
        "counter": 0,
        "day": None,
        "day_start_equity": None,
        "daily_stopped": False,
        "symbols": {},
    }


def save_state(state):
    tmp_path = STATE_PATH + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True)
    os.replace(tmp_path, STATE_PATH)


def next_client_order_id(state):
    """Allocate mf1.<commit8>.<n> and persist the counter before any send."""
    commit8 = (os.environ.get("RACE_COMMIT8") or "pending0").strip()[:8]
    state["counter"] = int(state.get("counter", 0)) + 1
    save_state(state)
    return f"mf1.{commit8}.{state['counter']}"


# --------------------------------------------------------------------------
# Public price feed: Yahoo chart 5m bars, Stooq last-quote fallback
# --------------------------------------------------------------------------

class FeedError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def http_get(url, timeout=20):
    request = urllib.request.Request(
        url, headers={"User-Agent": "Mozilla/5.0 (kapuas-week-conviction)"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raise FeedError(f"HTTP {exc.code} for {url}", status=exc.code) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise FeedError(f"network error for {url}: {exc}") from exc


def fetch_yahoo_bars(symbol):
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
        "?interval=5m&range=1d&includePrePost=false"
    )
    payload = json.loads(http_get(url))
    result = payload["chart"]["result"][0]
    quote = result["indicators"]["quote"][0]
    bars = []
    for open_, high, low, close in zip(
        quote.get("open") or [],
        quote.get("high") or [],
        quote.get("low") or [],
        quote.get("close") or [],
    ):
        if None in (open_, high, low, close) or close <= 0:
            continue
        bars.append(
            {"open": float(open_), "high": float(high),
             "low": float(low), "close": float(close)}
        )
    if len(bars) < 3:
        raise FeedError(f"too few Yahoo bars for {symbol}: {len(bars)}")
    return bars


def fetch_stooq_bars(symbol):
    """Fallback: Stooq last quote as a flat two-bar series.

    With no intraday history the score collapses to the move since the
    quoted open, which is still a usable (if weaker) signal for one cycle.
    """
    url = f"https://stooq.com/q/l/?s={symbol.lower()}.us&f=sd2t2ohlcv&h&e=csv"
    lines = [line for line in http_get(url).strip().splitlines() if line.strip()]
    if len(lines) < 2:
        raise FeedError(f"empty Stooq response for {symbol}")
    fields = lines[1].split(",")
    # Symbol,Date,Time,Open,High,Low,Close,Volume
    open_, high, low, close = (float(fields[3]), float(fields[4]),
                               float(fields[5]), float(fields[6]))
    if close <= 0 or open_ <= 0:
        raise FeedError(f"bad Stooq quote for {symbol}")
    bar = {"open": open_, "high": max(high, close),
           "low": min(low, close), "close": close}
    return [dict(bar), dict(bar)]


def fetch_bars(symbol):
    try:
        return fetch_yahoo_bars(symbol)
    except (FeedError, KeyError, IndexError, TypeError, ValueError) as exc:
        if isinstance(exc, FeedError) and exc.status == 429:
            raise
        log(f"Yahoo feed failed for {symbol} ({exc}); trying Stooq")
        return fetch_stooq_bars(symbol)


def score_symbol(bars):
    """(return since open + last-60m return) / intraday volatility."""
    session_open = bars[0]["open"]
    last = bars[-1]["close"]
    hour_ago = bars[-13]["close"] if len(bars) >= 13 else bars[0]["close"]
    ret_open = last / session_open - 1.0
    ret_hour = last / hour_ago - 1.0
    ranges = [
        (bar["high"] - bar["low"]) / bar["close"]
        for bar in bars if bar["close"] > 0
    ]
    volatility = sum(ranges) / len(ranges) if ranges else 0.0
    # Floor the denominator so a dead-quiet symbol cannot win on noise.
    score = (ret_open + ret_hour) / max(volatility, 0.0008)
    return {
        "price": last,
        "ret_open": ret_open,
        "ret_hour": ret_hour,
        "volatility": volatility,
        "score": score,
    }


# --------------------------------------------------------------------------
# Vault helper interface (account / positions / fills / order)
# --------------------------------------------------------------------------

class HelperError(Exception):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def helper_path():
    return os.environ.get("PREDICTED_HELPER") or None


def run_helper(args, timeout=60):
    path = helper_path()
    if not path:
        raise HelperError("PREDICTED_HELPER is not set")
    env = dict(os.environ)
    # The connector name is configuration for the helper, never a secret.
    env.setdefault("PREDICTED_CONNECTOR", "")
    try:
        proc = subprocess.run(
            [sys.executable, path] + args,
            capture_output=True, text=True, timeout=timeout, env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HelperError(f"helper call {args[0]} failed to run: {exc}") from exc
    output = (proc.stdout or "").strip()
    if "429" in output or "429" in (proc.stderr or ""):
        raise HelperError(f"helper rate limited on {args[0]}", status=429)
    if proc.returncode != 0:
        raise HelperError(
            f"helper {args[0]} exited {proc.returncode}: "
            f"{(proc.stderr or output)[:300]}"
        )
    if not output:
        return {}
    try:
        return json.loads(output)
    except ValueError as exc:
        raise HelperError(f"helper {args[0]} returned non-JSON: {output[:200]}") from exc


def get_account():
    data = run_helper(["account"])
    if isinstance(data, dict) and isinstance(data.get("account"), dict):
        data = data["account"]
    equity = float(data.get("equity") or data.get("portfolio_value") or 0.0)
    cash = float(data.get("cash") or 0.0)
    return {"equity": equity, "cash": cash}


def get_positions():
    data = run_helper(["positions"])
    rows = data.get("positions") if isinstance(data, dict) else data
    positions = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if (row.get("asset_class") or "stock") != "stock":
            continue  # race orders are stock-only; ignore anything else
        symbol = str(row.get("symbol") or "").upper()
        if not symbol:
            continue
        qty = float(row.get("qty") or 0.0)
        market_value = float(row.get("market_value") or 0.0)
        avg_entry = float(
            row.get("avg_entry_price") or row.get("avg_entry") or 0.0
        )
        if qty > 0 and market_value > 0:
            positions[symbol] = {
                "qty": qty,
                "market_value": market_value,
                "avg_entry": avg_entry,
            }
    return positions


def place_order(state, mode, symbol, side, notional):
    """Send (live) or print (dry) one stock market order. Returns True if sent/planned."""
    notional = round(float(notional), 2)
    if notional < MIN_ORDER_NOTIONAL:
        log(f"skip {side} {symbol}: notional ${notional:.2f} below minimum")
        return False
    client_order_id = next_client_order_id(state)
    if mode != "live":
        log(f"DRY plan: {side} {symbol} ${notional:.2f} "
            f"client_order_id={client_order_id} asset_class=stock")
        return True
    result = run_helper([
        "order",
        "--symbol", symbol,
        "--side", side,
        "--notional", f"{notional:.2f}",
        "--client-order-id", client_order_id,
        "--asset-class", "stock",
        "--type", "market",
        "--time-in-force", "day",
    ])
    log(f"LIVE order sent: {side} {symbol} ${notional:.2f} "
        f"client_order_id={client_order_id} -> {str(result)[:200]}")
    return True


def sell_capped(state, mode, symbol, desired_notional, position):
    """Sell at most 98% of the position value, never more than held."""
    cap = SELL_CAP_FRACTION * position["market_value"]
    return place_order(state, mode, symbol, "sell", min(desired_notional, cap))


# --------------------------------------------------------------------------
# NYSE session clock
# --------------------------------------------------------------------------

def session_close(day):
    """NYSE close time (ET) for a date; 13:00 on known early-close days."""
    early = (day.month, day.day) in {(12, 24), (7, 3)}
    # Day after Thanksgiving: the Friday after the fourth Thursday of Nov.
    if day.month == 11 and day.weekday() == 4 and 23 <= day.day <= 29:
        early = True
    return dtime(13, 0) if early else dtime(16, 0)


def session_phase(now_et):
    """Return 'pre', 'open', 'flatten', or 'closed' for an ET datetime."""
    if now_et.weekday() >= 5:
        return "closed"
    close_dt = datetime.combine(now_et.date(), session_close(now_et.date()), ET)
    open_dt = datetime.combine(now_et.date(), dtime(9, 30), ET)
    flatten_dt = close_dt - timedelta(minutes=FLATTEN_MINUTES_BEFORE_CLOSE)
    if now_et < open_dt:
        return "pre"
    if now_et < flatten_dt:
        return "open"
    if now_et < close_dt:
        return "flatten"
    return "closed"


# --------------------------------------------------------------------------
# One decision cycle
# --------------------------------------------------------------------------

def run_cycle(mode, now_et=None):
    now_et = now_et or datetime.now(ET)
    phase = session_phase(now_et)
    state = load_state()
    today = now_et.date().isoformat()
    if state.get("day") != today:
        state["day"] = today
        state["day_start_equity"] = None
        state["daily_stopped"] = False
        state["symbols"] = {}
        save_state(state)
        log(f"new session day {today}; per-symbol memory reset")

    # Account and positions: read through the helper when configured. In dry
    # mode without a helper, assume a fresh $100k paper account so the plan
    # is still printable; in live mode a helper is mandatory.
    if helper_path():
        account = get_account()
        positions = get_positions()
    elif mode == "live":
        raise HelperError("live mode requires PREDICTED_HELPER")
    else:
        account = {"equity": 100000.0, "cash": 100000.0}
        positions = {}
    equity = account["equity"]
    if equity <= 0:
        log("account equity is zero or missing; skipping cycle")
        return
    if state.get("day_start_equity") is None:
        state["day_start_equity"] = equity
        save_state(state)

    log(f"phase={phase} mode={mode} equity=${equity:,.2f} "
        f"positions={ {s: round(p['market_value'], 2) for s, p in positions.items()} }")

    if phase in ("pre", "closed"):
        if positions:
            log("outside session with open positions; will flatten at next open")
        return

    # Flatten window, or a tripped daily stop: sell everything (98% cap).
    day_return = equity / state["day_start_equity"] - 1.0
    if phase == "open" and day_return <= DAILY_STOP and not state["daily_stopped"]:
        state["daily_stopped"] = True
        save_state(state)
        log(f"DAILY STOP: day return {day_return:+.2%} <= {DAILY_STOP:.2%}; flattening")
    if phase == "flatten" or state["daily_stopped"]:
        for symbol, position in sorted(positions.items()):
            sell_capped(state, mode, symbol, position["market_value"], position)
            state["symbols"].pop(symbol, None)
        save_state(state)
        if phase == "flatten":
            log("flatten complete; flat overnight")
        return

    # Score the universe from the public feed.
    scored = {}
    for symbol in UNIVERSE:
        try:
            scored[symbol] = score_symbol(fetch_bars(symbol))
        except FeedError as exc:
            if exc.status == 429:
                raise
            log(f"feed error for {symbol}: {exc}; skipping symbol this cycle")
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            log(f"feed parse error for {symbol}: {exc}; skipping symbol")
    if not scored:
        log("no symbols scored this cycle; holding current positions")
        return
    for symbol in UNIVERSE:
        if symbol in scored:
            info = scored[symbol]
            log(f"{symbol}: price={info['price']:.2f} "
                f"ret_open={info['ret_open']:+.2%} ret_60m={info['ret_hour']:+.2%} "
                f"vol={info['volatility']:.3%} score={info['score']:.2f}")

    ranked = sorted(
        ((s, i) for s, i in scored.items() if i["score"] > 0),
        key=lambda pair: pair[1]["score"], reverse=True,
    )[:TOP_N]
    targets = {}
    if ranked:
        total_score = sum(info["score"] for _, info in ranked)
        for symbol, info in ranked:
            cap = MAX_PER_ETF if symbol in ETFS else MAX_PER_SYMBOL
            weight = MAX_TOTAL_EXPOSURE * info["score"] / total_score
            targets[symbol] = min(weight, cap) * equity
    log(f"targets: { {s: round(v, 2) for s, v in targets.items()} } "
        f"(total cap {MAX_TOTAL_EXPOSURE:.0%} of equity)")

    # Exits first: per-symbol stop, trim, and names that fell out of top 3.
    # A name sold this cycle is never re-entered in the same cycle, and its
    # value no longer counts against the exposure cap for new entries.
    exited = set()
    sold_value = 0.0
    for symbol, position in sorted(positions.items()):
        info = scored.get(symbol)
        memory = state["symbols"].setdefault(symbol, {})
        entry = position["avg_entry"] or memory.get("entry_price") or 0.0
        if info and entry > 0:
            move = info["price"] / entry - 1.0
            if move <= STOP_PER_SYMBOL:
                log(f"STOP {symbol}: {move:+.2%} from entry {entry:.2f}")
                sell_capped(state, mode, symbol, position["market_value"], position)
                state["symbols"].pop(symbol, None)
                exited.add(symbol)
                sold_value += SELL_CAP_FRACTION * position["market_value"]
                continue
            if move >= TRIM_TRIGGER and not memory.get("trimmed"):
                log(f"TRIM {symbol}: {move:+.2%} from entry {entry:.2f}; selling half")
                if sell_capped(state, mode, symbol,
                               0.5 * position["market_value"], position):
                    memory["trimmed"] = True
                    sold_value += 0.5 * position["market_value"]
                continue
        if symbol not in targets:
            log(f"EXIT {symbol}: no longer in top {TOP_N} positive scores")
            sell_capped(state, mode, symbol, position["market_value"], position)
            state["symbols"].pop(symbol, None)
            exited.add(symbol)
            sold_value += SELL_CAP_FRACTION * position["market_value"]
    save_state(state)

    # Entries: tranche one now, tranche two only on a +0.4% pyramid trigger.
    held_value = max(
        0.0, sum(p["market_value"] for p in positions.values()) - sold_value
    )
    for symbol, target_value in sorted(targets.items()):
        if symbol in exited:
            log(f"SKIP {symbol}: exited this cycle, no same-cycle re-entry")
            continue
        info = scored[symbol]
        position = positions.get(symbol)
        current_value = position["market_value"] if position else 0.0
        memory = state["symbols"].setdefault(symbol, {})
        if current_value <= 0:
            first = FIRST_TRANCHE_FRACTION * target_value
            if held_value + first > MAX_TOTAL_EXPOSURE * equity:
                first = MAX_TOTAL_EXPOSURE * equity - held_value
            log(f"ENTER {symbol}: tranche 1 ${first:,.2f} of target ${target_value:,.2f}")
            if place_order(state, mode, symbol, "buy", first):
                memory["entry_price"] = info["price"]
                memory["tranche"] = 1
                memory["trimmed"] = False
                held_value += first
        elif memory.get("tranche", 1) < 2:
            entry = (position["avg_entry"] or memory.get("entry_price")
                     or info["price"])
            move = info["price"] / entry - 1.0
            remaining = target_value - current_value
            if move >= PYRAMID_TRIGGER and remaining > 0:
                if held_value + remaining > MAX_TOTAL_EXPOSURE * equity:
                    remaining = MAX_TOTAL_EXPOSURE * equity - held_value
                log(f"PYRAMID {symbol}: {move:+.2%} from entry; "
                    f"tranche 2 ${remaining:,.2f}")
                if place_order(state, mode, symbol, "buy", remaining):
                    memory["tranche"] = 2
                    held_value += remaining
            else:
                log(f"HOLD {symbol}: awaiting pyramid trigger "
                    f"({move:+.2%} vs +{PYRAMID_TRIGGER:.2%} needed)")
        else:
            log(f"HOLD {symbol}: both tranches in, value ${current_value:,.2f}")
    save_state(state)


def main(argv):
    mode = (os.environ.get("BOT_MODE") or "dry").strip().lower()
    if mode not in ("dry", "live"):
        log(f"unknown BOT_MODE={mode!r}; falling back to dry")
        mode = "dry"
    once = "--once" in argv
    log(f"Kapuas Week Conviction starting in {mode} mode "
        f"(poll {POLL_SECONDS}s, universe {','.join(UNIVERSE)})")
    while True:
        backoff = POLL_SECONDS
        try:
            run_cycle(mode)
        except (FeedError, HelperError) as exc:
            if exc.status == 429:
                backoff = POLL_SECONDS * 3
                log(f"rate limited (429): {exc}; backing off {backoff}s")
            else:
                log(f"cycle error: {exc}; retrying next cycle")
        except Exception as exc:  # never let one bad cycle kill the bot
            log(f"unexpected cycle error: {exc!r}; retrying next cycle")
        if once:
            return 0
        time.sleep(backoff)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
