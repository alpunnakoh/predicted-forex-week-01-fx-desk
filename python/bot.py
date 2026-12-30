"""Live forex bot for predicted-forex-week-01 (stdlib only).

Paper trading on predicted.gg across five forex trading days (each ends
17:00 New York), scored by annualized MPPM at gamma=10. That measure
punishes variance hard and a liquidation scores the -100 floor, so this
bot keeps gross exposure well under 1x equity (margin is only 5% on the
majors, so liquidation is nowhere near), trades both directions in
small size, and protects each day's split once it is ahead.

Universe: the USD-sided majors predicted.gg lists, preferring the
MASSIVE_FX venue and falling back to KRAKEN where a pair exists on both
(EUR-USD, GBP-USD, AUD-USD, USD-JPY, USD-CAD, USD-CHF). The eligible
list is read from GET /v1/instruments?asset_class=fx every cycle; a
held pair that leaves the list is only ever reduced toward flat.

predicted.gg sends no quotes, so prices come from Yahoo Finance's
public chart API (hourly bars for the fast trend, daily bars for the
slow trend and realized volatility), while equity, positions and the
instrument list are read from predicted.gg itself.

Signal per pair, signed in [-1, 1]:
  - hourly EMA(12) vs EMA(48) trend (weight 0.5),
  - daily EMA(5) vs EMA(20) trend (weight 0.3),
  - 24-hour momentum (weight 0.2),
  each squashed with tanh so one wild reading cannot dominate, plus an
  RSI(14) guard that halves a signal chasing an extreme hourly RSI.
Sizing is volatility-targeted: per-pair cap 14% of equity, gross cap
65%, scaled by signal strength and inverse daily realized volatility
(reference 0.45%/day). A near-zero signal means flat for that pair.

Risk guards, checked every cycle against the trading-day split that
ends at 17:00 New York:
  - day loss of 0.25%  -> flatten everything, halt until the next split,
  - drawdown of 0.40% from the equity peak -> same,
  - day gain of 0.35%  -> targets cut to a third (protect the split),
  - day gain of 0.50%  -> flatten and halt for the split.
No orders in the 16:55-17:15 New York rollover pause, none while the
market is shut for New Year / the weekend (Thu Dec 31 17:00 to Sun
Jan 3 17:00 New York), and no new opening orders in the last hour of
the race (Mon Jan 4 after 16:00 New York); reductions still allowed.

Every race order is tagged client_order_id "mf1.<commit8>.<n>" with a
counter persisted before the POST, so an id is never reused. Orders are
target-based and reconciled against live positions: on an ambiguous
failure (timeout, connection drop -- the API does this) the bot looks
the order up by client_order_id and never blindly resends; the next
cycle reads the actual position and tops up only what is missing.
Opening orders are capped at 7% of equity per cycle, so a position is
built in tranches over a few cycles (which also clears the fills gate)
and stays far under the venue's 25%-of-equity single-order rule.
A sign flip closes the old side first and opens the new side next
cycle; a pair is never long and short at once.

Required env (never commit keys):
  CT_API_KEY     predicted.gg agent API key
  RACE_COMMIT8   first 8 hex chars of the submitted commit SHA
Optional env:
  PREDICTED_API_URL / CT_API_URL   default https://api.predicted.gg
  POLL_INTERVAL_SEC  default 180
  STATE_PATH     default ../predicted-forex-week-01-live/state.json
                 relative to the repository root
  ONCE=1         run one cycle and exit
  DRY_RUN=1      compute signals and targets, print them, send no orders
"""
from __future__ import annotations

import http.client
import json
import math
import os
import re
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

ASSET_CLASS = "fx"
USER_AGENT = "predicted-forex-week-01-fx-desk"
NY = ZoneInfo("America/New_York")

# (pair, yahoo symbol, venues in preference order)
PAIRS = [
    ("EUR-USD", "EURUSD=X", ("MASSIVE_FX", "KRAKEN")),
    ("GBP-USD", "GBPUSD=X", ("MASSIVE_FX", "KRAKEN")),
    ("AUD-USD", "AUDUSD=X", ("MASSIVE_FX", "KRAKEN")),
    ("USD-JPY", "USDJPY=X", ("MASSIVE_FX",)),
    ("USD-CAD", "USDCAD=X", ("MASSIVE_FX", "KRAKEN")),
    ("USD-CHF", "USDCHF=X", ("MASSIVE_FX",)),
]

SYMBOL_CAP = 0.14       # max |weight| per pair, fraction of equity
GROSS_CAP = 0.65        # max sum of |weights|
ORDER_CAP = 0.07        # max opening delta per pair per cycle (tranche)
VOL_REFERENCE = 0.0045  # reference daily vol for inverse-vol scaling
DEADBAND = 0.10         # |signal| below this -> flat for the pair
RECONCILE_BAND = 0.012  # min weight drift worth correcting
DAY_STOP = 0.0025       # flatten + halt at -0.25% on the split
PEAK_DD_STOP = 0.0040   # flatten + halt at 0.40% drawdown from peak
PROFIT_PROTECT = 0.0035  # cut targets to a third at +0.35% on the split
PROFIT_HALT = 0.0050    # flatten + halt at +0.50% on the split
MIN_NOTIONAL = 25.0     # skip dust orders below this many dollars

# Market shut for New Year + weekend, and the race's last opening hour.
CLOSED_FROM = datetime(2026, 12, 31, 17, 0, tzinfo=NY)
CLOSED_UNTIL = datetime(2027, 1, 3, 17, 0, tzinfo=NY)
NO_OPEN_AFTER = datetime(2027, 1, 4, 16, 0, tzinfo=NY)


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat()}] {msg}", flush=True)


def fetch_json(url: str, api_key: str | None = None,
               payload: dict | None = None, timeout: int = 30,
               retries: int = 0) -> dict:
    """One HTTP JSON call. GETs may retry with backoff; a POST never
    retries here -- order ambiguity is resolved by lookup, not resend."""
    headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    attempt = 0
    while True:
        req = Request(url, data=data, headers=headers,
                      method="POST" if payload is not None else "GET")
        try:
            with urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode())
        except HTTPError as exc:
            raise RuntimeError(
                f"HTTP {exc.code} {url}: "
                f"{exc.read().decode(errors='replace')[:300]}") from exc
        except (URLError, TimeoutError, ConnectionError,
                http.client.HTTPException):
            attempt += 1
            if payload is not None or attempt > retries:
                raise
            time.sleep(min(2 ** attempt, 10))


def ema(xs: list[float], span: int) -> float:
    k, cur = 2.0 / (span + 1), xs[0]
    for x in xs:
        cur = x * k + cur * (1 - k)
    return cur


def rsi(closes: list[float], period: int = 14) -> float:
    if len(closes) <= period:
        return 50.0
    gains = losses = 0.0
    for j in range(len(closes) - period, len(closes)):
        diff = closes[j] - closes[j - 1]
        gains += max(diff, 0.0)
        losses += max(-diff, 0.0)
    if losses == 0:
        return 100.0
    rs = (gains / period) / (losses / period)
    return 100.0 - 100.0 / (1.0 + rs)


def unit_value_usd(pair: str, price: float) -> float:
    """USD value of one unit of the base currency."""
    base, _, quote = pair.partition("-")
    if quote == "USD":
        return price
    if base == "USD":
        return 1.0
    raise RuntimeError(f"{pair} has no USD side")


def split_label(now_ny: datetime) -> date:
    """The trading day a moment belongs to: the date of its 17:00 end."""
    if now_ny.time() >= dtime(17, 0):
        return now_ny.date() + timedelta(days=1)
    return now_ny.date()


def market_open(now_ny: datetime) -> tuple[bool, str]:
    if CLOSED_FROM <= now_ny < CLOSED_UNTIL:
        return False, "New Year / weekend closure"
    # Generic weekend: Friday 17:00 to Sunday 17:00 New York.
    wd, t = now_ny.weekday(), now_ny.time()
    if (wd == 4 and t >= dtime(17, 0)) or wd == 5 or \
            (wd == 6 and t < dtime(17, 0)):
        return False, "weekend"
    if dtime(16, 55) <= t < dtime(17, 15):
        return False, "daily rollover pause"
    return True, ""


class Bot:
    def __init__(self) -> None:
        self.base = (os.environ.get("PREDICTED_API_URL")
                     or os.environ.get("CT_API_URL")
                     or "https://api.predicted.gg").rstrip("/")
        self.key = os.environ.get("CT_API_KEY", "").strip()
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        self.dry = os.environ.get("DRY_RUN") == "1"
        if not self.dry and not self.key:
            raise RuntimeError("CT_API_KEY required (or DRY_RUN=1)")
        if not re.fullmatch(r"[0-9a-f]{8}", self.commit8):
            raise RuntimeError(
                "RACE_COMMIT8 must be 8 hex chars of the submitted commit")
        default_state = (Path(__file__).resolve().parent.parent.parent
                         / "predicted-forex-week-01-live" / "state.json")
        self.state_path = Path(os.environ.get("STATE_PATH",
                                              str(default_state)))
        self.state = self._load_state()
        self.prices: dict[str, float] = {}
        self._yahoo_cache: dict[str, tuple[float, list[float]]] = {}

    # -- persistent state -------------------------------------------------
    def _load_state(self) -> dict:
        try:
            return json.loads(self.state_path.read_text())
        except (OSError, ValueError):
            return {}

    def _save_state(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.state, indent=2) + "\n")
        tmp.replace(self.state_path)

    # -- predicted.gg -----------------------------------------------------
    def instruments(self) -> dict[str, dict]:
        """Eligible fx instruments by symbol ({} if the read fails)."""
        out: dict[str, dict] = {}
        cursor = None
        for _ in range(10):
            url = f"{self.base}/v1/instruments?asset_class=fx&limit=100"
            if cursor:
                url += f"&cursor={cursor}"
            doc = fetch_json(url, self.key, retries=3)
            for item in doc.get("items", []):
                out[str(item["symbol"])] = item
            cursor = doc.get("next_cursor")
            if not cursor or not doc.get("has_more"):
                break
        return out

    def account_state(self) -> tuple[float, dict[str, tuple[float, str]]]:
        acct = fetch_json(f"{self.base}/v1/account", self.key, retries=3)
        equity = float(acct.get("equity") or 0.0)
        if not math.isfinite(equity) or equity <= 0:
            raise RuntimeError("equity unavailable or non-positive")
        pos: dict[str, tuple[float, str]] = {}
        items = fetch_json(f"{self.base}/v1/positions", self.key,
                           retries=3).get("items", [])
        for item in items:
            if str(item.get("asset_class")) == ASSET_CLASS:
                pos[str(item["symbol"])] = (float(item.get("qty") or 0.0),
                                            str(item.get("qty") or "0"))
        return equity, pos

    def order(self, symbol: str, side: str, qty_text: str) -> bool:
        """Place one tagged market order in base-currency qty.

        The counter is persisted before the POST. An explicit refusal is
        logged and skipped; an ambiguous failure is looked up by
        client_order_id and never resent -- reconciliation against live
        positions on a later cycle decides what is still missing.
        """
        self.state["counter"] = int(self.state.get("counter", 0)) + 1
        if not self.dry:
            self._save_state()
        cid = f"mf1.{self.commit8}.{self.state['counter']}"
        req = {"client_order_id": cid, "symbol": symbol,
               "asset_class": ASSET_CLASS, "side": side, "type": "market",
               "qty": qty_text, "time_in_force": "gtc"}
        if self.dry:
            log(f"DRY {side} qty {qty_text} {symbol} id={cid}")
            return True
        try:
            resp = fetch_json(f"{self.base}/v1/orders", self.key, req)
        except RuntimeError as exc:  # explicit refusal: not a fill
            log(f"{symbol} order refused: {exc}")
            return False
        except (URLError, TimeoutError, ConnectionError,
                http.client.HTTPException) as exc:
            found = self._lookup(cid)
            log(f"{symbol} order outcome unknown ({exc}); lookup "
                f"{'found it' if found else 'found nothing'} id={cid}; "
                f"not resending, will reconcile from positions")
            return found
        order = resp.get("order") or {}
        oid = (resp.get("receipt") or {}).get("order_id") or order.get("id", "")
        log(f"{side} qty {qty_text} {symbol} id={cid} order={oid} "
            f"status={order.get('status')} filled={order.get('filled_qty')}")
        return True

    def _lookup(self, cid: str) -> bool:
        try:
            doc = fetch_json(
                f"{self.base}/v1/orders?client_order_id={cid}",
                self.key, retries=3)
            return bool(doc.get("items"))
        except Exception:
            return False

    # -- prices and signal --------------------------------------------------
    def yahoo_closes(self, symbol: str, interval: str, range_: str,
                     ttl: float) -> list[float]:
        key = f"{symbol}|{interval}"
        hit = self._yahoo_cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
               f"?interval={interval}&range={range_}")
        doc = fetch_json(url, timeout=20, retries=2)
        result = (doc.get("chart") or {}).get("result") or []
        if not result:
            raise RuntimeError(f"Yahoo {symbol} {interval}: no result")
        closes = [float(c) for c in
                  result[0]["indicators"]["quote"][0]["close"]
                  if c is not None]
        if len(closes) < 30:
            raise RuntimeError(f"Yahoo {symbol} {interval}: short history")
        self._yahoo_cache[key] = (time.time(), closes)
        return closes

    def signal(self, pair: str, yahoo: str) -> tuple[float, float, str]:
        """(signed target weight, last price, reason) for one pair."""
        hourly = self.yahoo_closes(yahoo, "60m", "1mo", ttl=600)
        daily = self.yahoo_closes(yahoo, "1d", "3mo", ttl=3600)
        price = hourly[-1]
        self.prices[pair] = price
        h_trend = (ema(hourly, 12) - ema(hourly, 48)) / price
        d_trend = (ema(daily, 5) - ema(daily, 20)) / daily[-1]
        mom24 = price / hourly[-25] - 1.0 if len(hourly) > 25 else 0.0
        score = (0.5 * math.tanh(h_trend / 0.0015)
                 + 0.3 * math.tanh(d_trend / 0.004)
                 + 0.2 * math.tanh(mom24 / 0.003))
        r = rsi(hourly)
        if (r >= 75 and score > 0) or (r <= 25 and score < 0):
            score *= 0.5
        rets = [math.log(daily[j] / daily[j - 1])
                for j in range(len(daily) - 20, len(daily))]
        vol = math.sqrt(sum(x * x for x in rets) / len(rets))
        vol_scale = max(0.5, min(1.2, VOL_REFERENCE / max(vol, 1e-6)))
        if abs(score) < DEADBAND:
            weight = 0.0
        else:
            weight = (math.copysign(1.0, score) * SYMBOL_CAP
                      * min(1.0, abs(score) * 1.4) * vol_scale)
            weight = max(-SYMBOL_CAP, min(SYMBOL_CAP, weight))
        why = (f"score {score:+.2f} h {h_trend:+.3%} d {d_trend:+.3%} "
               f"mom24 {mom24:+.3%} vol {vol:.3%} rsi {r:.0f}")
        return weight, price, why

    def resolve_symbols(self, eligible: dict[str, dict]) -> dict[str, dict]:
        """pair -> instrument for the preferred eligible venue."""
        chosen: dict[str, dict] = {}
        for pair, _yahoo, venues in PAIRS:
            for venue in venues:
                sym = f"{pair}.{venue}"
                if not eligible or sym in eligible:
                    # Fallback steps if the instrument read failed:
                    # MASSIVE_FX trades whole base units, KRAKEN fine.
                    fallback = {"symbol": sym,
                                "qty_increment": "1" if venue == "MASSIVE_FX"
                                else "0.00000001",
                                "min_qty": "1" if venue == "MASSIVE_FX"
                                else "7"}
                    chosen[pair] = eligible.get(sym, fallback)
                    break
        return chosen

    def compute_targets(self, chosen: dict[str, dict]) -> dict[str, float]:
        targets: dict[str, float] = {}
        for pair, yahoo, _venues in PAIRS:
            if pair not in chosen:
                log(f"signal {pair}: no eligible venue, skipped")
                continue
            try:
                weight, price, why = self.signal(pair, yahoo)
            except Exception as exc:
                log(f"signal {pair} failed: {exc}")
                continue
            targets[pair] = weight
            log(f"signal {pair} price {price:.5f} target {weight:+.3f} ({why})")
        gross = sum(abs(w) for w in targets.values())
        if gross > GROSS_CAP:
            targets = {p: w * GROSS_CAP / gross for p, w in targets.items()}
            log(f"targets scaled to gross cap {GROSS_CAP:.2f}")
        return targets

    # -- order sizing -------------------------------------------------------
    @staticmethod
    def qty_text(qty: float, instrument: dict) -> str | None:
        """Floor qty to the instrument's step; None below its minimum."""
        step = float(instrument.get("qty_increment") or 1)
        min_qty = float(instrument.get("min_qty") or step)
        floored = math.floor(qty / step + 1e-9) * step
        if floored < min_qty - 1e-12 or floored <= 0:
            return None
        decimals = max(0, -int(math.floor(math.log10(step)))) \
            if step < 1 else 0
        return f"{floored:.{decimals}f}"

    def rebalance(self, equity: float, positions, chosen, targets,
                  allow_open: bool = True) -> None:
        for pair, _yahoo, _venues in PAIRS:
            instrument = chosen.get(pair)
            price = self.prices.get(pair, 0.0)
            if instrument is None or price <= 0:
                continue
            symbol = str(instrument["symbol"])
            qty, qty_text = positions.get(symbol, (0.0, "0"))
            unit = unit_value_usd(pair, price)
            current_w = qty * unit / equity
            target_w = targets.get(pair, 0.0)
            delta_w = target_w - current_w
            closing = target_w == 0.0 and qty != 0.0
            flipping = qty != 0.0 and target_w != 0.0 and \
                (qty > 0) != (target_w > 0)
            if flipping or closing:
                # Close the whole side first; a flip reopens next cycle.
                side = "sell" if qty > 0 else "buy"
                close_qty = qty_text.lstrip("-")
                log(f"{pair} {'flip: close first' if flipping else 'close'} "
                    f"current {current_w:+.3f} target {target_w:+.3f}")
                self.order(symbol, side, close_qty)
                continue
            if abs(delta_w) < RECONCILE_BAND:
                continue
            opening = abs(target_w) > abs(current_w)
            if opening and not allow_open:
                continue
            step_w = max(-ORDER_CAP, min(ORDER_CAP, delta_w)) \
                if opening else delta_w
            notional = abs(step_w) * equity
            if notional < MIN_NOTIONAL:
                continue
            text = self.qty_text(notional / unit, instrument)
            if text is None:
                log(f"{pair} delta ${notional:.0f} below min qty, skipped")
                continue
            side = "buy" if step_w > 0 else "sell"
            self.order(symbol, side, text)

    def flatten(self, positions, chosen) -> None:
        for pair, _yahoo, _venues in PAIRS:
            instrument = chosen.get(pair)
            if instrument is None:
                continue
            symbol = str(instrument["symbol"])
            qty, qty_text = positions.get(symbol, (0.0, "0"))
            if qty != 0.0:
                self.order(symbol, "sell" if qty > 0 else "buy",
                           qty_text.lstrip("-"))
        # Anything held outside the chosen venues still gets closed.
        chosen_syms = {str(i["symbol"]) for i in chosen.values()}
        for symbol, (qty, qty_text) in positions.items():
            if symbol not in chosen_syms and qty != 0.0:
                self.order(symbol, "sell" if qty > 0 else "buy",
                           qty_text.lstrip("-"))

    # -- one poll cycle -------------------------------------------------------
    def cycle(self) -> None:
        now_ny = datetime.now(NY)
        if self.dry:
            equity, positions, eligible = 100000.0, {}, {}
            if self.key:
                try:
                    equity, positions = self.account_state()
                    eligible = self.instruments()
                except Exception as exc:
                    log(f"dry-run account read failed ({exc}); "
                        f"using equity {equity:.0f}")
            chosen = self.resolve_symbols(eligible)
            targets = self.compute_targets(chosen)
            log(f"DRY equity {equity:.2f} gross "
                f"{sum(abs(w) for w in targets.values()):.3f} targets " +
                " ".join(f"{p}={targets.get(p, 0.0):+.3f}"
                         for p, _y, _v in PAIRS))
            self.rebalance(equity, positions, chosen, targets)
            return

        equity, positions = self.account_state()
        try:
            eligible = self.instruments()
        except Exception as exc:
            log(f"instruments read failed ({exc}); using preferred venues")
            eligible = {}
        chosen = self.resolve_symbols(eligible)

        label = split_label(now_ny).isoformat()
        if self.state.get("split") != label:
            self.state.update(split=label, split_start_equity=equity,
                              halted=False)
            log(f"split {label} start equity {equity:.2f}")
        peak = max(float(self.state.get("peak_equity") or equity), equity)
        self.state["peak_equity"] = peak
        self._save_state()
        start_equity = float(self.state.get("split_start_equity") or equity)
        split_ret = equity / start_equity - 1.0
        drawdown = 1.0 - equity / peak if peak > 0 else 0.0

        open_now, why_closed = market_open(now_ny)
        held = {s: q for s, (q, _t) in positions.items() if q != 0.0}
        if not open_now:
            log(f"market closed ({why_closed}, {now_ny:%a %H:%M} ET) "
                f"equity {equity:.2f} split {split_ret:+.3%} "
                f"positions {held or 'flat'}; waiting")
            return

        # Risk guards first: they outrank the signal.
        if not self.state.get("halted"):
            if split_ret <= -DAY_STOP or drawdown >= PEAK_DD_STOP \
                    or split_ret >= PROFIT_HALT:
                log(f"guard halt: split {split_ret:+.3%} "
                    f"drawdown {drawdown:.3%}: flatten + halt split {label}")
                self.state["halted"] = True
                self._save_state()
        if self.state.get("halted"):
            if held:
                self.flatten(positions, chosen)
            else:
                log(f"halted for split {label}, flat, equity {equity:.2f} "
                    f"split {split_ret:+.3%}")
            return

        targets = self.compute_targets(chosen)
        if split_ret >= PROFIT_PROTECT:
            targets = {p: w / 3.0 for p, w in targets.items()}
            log(f"profit protect at split {split_ret:+.3%}: "
                f"targets cut to a third")
        allow_open = now_ny < NO_OPEN_AFTER
        self.rebalance(equity, positions, chosen, targets,
                       allow_open=allow_open)
        weights = " ".join(
            f"{p}={positions.get(str(chosen[p]['symbol']), (0.0,))[0] * unit_value_usd(p, self.prices.get(p, 0.0)) / equity:+.3f}"
            if p in chosen and self.prices.get(p) else f"{p}=?"
            for p, _y, _v in PAIRS)
        log(f"equity {equity:.2f} split {split_ret:+.3%} "
            f"drawdown {drawdown:.3%} weights {weights}")


def main() -> int:
    bot = Bot()
    poll = max(30, int(os.environ.get("POLL_INTERVAL_SEC", "180")))
    log(f"bot start commit8={bot.commit8} dry={bot.dry} poll={poll}s "
        f"pairs={','.join(p for p, _y, _v in PAIRS)}")
    backoff = poll
    while True:
        try:
            bot.cycle()
            backoff = poll
        except Exception as exc:
            log(f"cycle error: {exc}; backing off {backoff}s")
            if os.environ.get("ONCE") == "1":
                return 1
            time.sleep(backoff)
            backoff = min(backoff * 2, 600)
            continue
        if os.environ.get("ONCE") == "1":
            return 0
        time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(main())
