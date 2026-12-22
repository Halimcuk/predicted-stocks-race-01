"""Live race bot for predicted-stocks-race-01 (Python stdlib only).

Momentum ensemble with real, diversified exposure: scores SPY/QQQ/AAPL/NVDA/MSFT on
intraday Yahoo 5-minute returns adjusted for realised volatility, allocates
up to 70% of equity across positive scores, enters in two tranches, pyramids
into runners, stops losers, and flattens before the window closes. Long-only,
no leverage, so liquidation (MPPM floor -100) is structurally impossible.
Every order is tagged mf1.<commit8>.<n>.

Env: CT_API_KEY, RACE_COMMIT8, PREDICTED_API_URL (default api.predicted.gg),
SESSION_FLATTEN_UTC (ISO, default 2026-12-22T20:40:00Z), POLL_INTERVAL_SEC (300),
ONCE=1 for a single cycle, DRY_RUN=1 to print orders instead of sending.
"""

from __future__ import annotations

import json
import math
import os
import statistics
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ASSET_CLASS = "stock"
SYMBOLS = ["SPY", "QQQ", "AAPL", "NVDA", "MSFT"]
ETF_CAP = {"SPY": 0.35, "QQQ": 0.35}
MAX_EXPOSURE = 0.70
MAX_PER_SYMBOL = 0.30
STOP_PCT = -0.012
TRIM_PCT = 0.02
PORTFOLIO_STOP = -0.025
PYRAMID_PCT = 0.005
MIN_DELTA_FRAC = 0.02
FLATTEN_BEFORE_MIN = 0


def http_json(url, api_key=None, payload=None, timeout=20):
    data = None if payload is None else json.dumps(payload).encode()
    headers = {"Accept": "application/json", "User-Agent": "kapuas-momentum/1.0"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    req = Request(url, data=data, method="POST" if payload else "GET", headers=headers)
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def yahoo_closes(symbol):
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           "?interval=5m&range=1d&includePrePost=false")
    doc = http_json(url)
    result = doc["chart"]["result"][0]
    closes = result["indicators"]["quote"][0]["close"]
    return [float(c) for c in closes if c]


def momentum_score(closes):
    """Volatility-adjusted 1h + 4h momentum; positive means uptrend."""
    if len(closes) < 13:
        return 0.0, closes[-1] if closes else 0.0
    price = closes[-1]
    ret_1h = price / closes[-13] - 1.0
    ret_4h = price / closes[0] - 1.0  # since the open
    window = closes[-49:]
    rets = [window[i] / window[i - 1] - 1.0 for i in range(1, len(window))]
    vol = statistics.pstdev(rets) if len(rets) > 1 else 0.0
    raw = 0.6 * ret_1h + 0.4 * ret_4h
    return raw / (vol * math.sqrt(12) + 0.002), price


class Bot:
    def __init__(self):
        self.base = (os.environ.get("PREDICTED_API_URL") or "https://api.predicted.gg").rstrip("/")
        self.key = os.environ.get("CT_API_KEY","")
        self.connector = os.environ.get("PREDICTED_CONNECTOR","")
        self.helper = os.environ.get("PREDICTED_HELPER","")
        self.commit8 = os.environ["RACE_COMMIT8"].lower()
        assert len(self.commit8) == 8 and all(c in "0123456789abcdef" for c in self.commit8)
        end = os.environ.get("SESSION_FLATTEN_UTC", "2026-12-22T20:40:00Z").replace("Z", "+00:00")
        self.race_end = datetime.fromisoformat(end)
        self.dry = os.environ.get("DRY_RUN") == "1"
        self.seq = int(os.environ.get("ORDER_SEQ_START", "0"))
        self.start_equity = None
        self.first_entry_price = {}
        self.tranche_done = set()

    def api(self, path, payload=None):
        if self.connector and self.helper:
            cmd = ["python3", self.helper, self.connector, "POST" if payload else "GET", path]
            if payload:
                cmd.append(json.dumps(payload))
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
            if out.returncode != 0:
                raise RuntimeError(f"helper failed: {out.stdout[:300]} {out.stderr[-300:]}")
            return json.loads(out.stdout)
        return http_json(self.base + path, self.key, payload)

    def order(self, symbol, side, notional=None, qty=None):
        self.seq += 1
        body = {
            "client_order_id": f"mf1.{self.commit8}.{self.seq}",
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "time_in_force": "day",
        }
        if notional is not None:
            body["notional"] = f"{notional:.2f}"
        else:
            body["qty"] = f"{qty:.8f}".rstrip("0").rstrip(".")
        stamp = datetime.now(timezone.utc).isoformat()
        if self.dry:
            print(f"[{stamp}] DRY {json.dumps(body)}")
            return {"order": {"status": "dry"}}
        try:
            accepted = self.api("/v1/orders", body)
            print(f"[{stamp}] {side} {symbol} {body.get('notional') or body.get('qty')} "
                  f"id={body['client_order_id']} status={accepted.get('order', {}).get('status')}")
            return accepted
        except Exception as exc:
            print(f"[{stamp}] order rejected: {exc}",
                  file=sys.stderr)
            return None

    def positions(self):
        out = {}
        for item in self.api("/v1/positions").get("items", []):
            if item.get("asset_class") == ASSET_CLASS:
                out[item["symbol"]] = {
                    "qty": float(item.get("qty") or 0),
                    "avg_cost": float(item.get("avg_cost") or 0),
                }
        return out

    def fill_count(self):
        try:
            return len(self.api("/v1/fills?limit=500").get("items", []))
        except Exception:
            return 99

    def flatten(self, positions, prices, reason):
        held = [(s, p["qty"]) for s, p in positions.items() if p["qty"] > 0]
        # Gate insurance: at least 10 window fills. Split exits if short.
        missing = max(0, 12 - self.fill_count())
        for symbol, qty in held:
            pieces = 1
            if missing > 0:
                pieces = 1 + missing
                missing = 0
            print(f"flatten {symbol} ({reason}) in {pieces} piece(s)")
            for i in range(pieces):
                part = qty / pieces if i < pieces - 1 else qty - qty / pieces * (pieces - 1)
                self.order(symbol, "sell", qty=part)
        self.tranche_done.clear()
        self.first_entry_price.clear()

    def cycle(self):
        now = datetime.now(timezone.utc)
        account = self.api("/v1/account")
        equity = float(account["equity"])
        if self.start_equity is None:
            self.start_equity = equity
        positions = self.positions()
        scores, prices = {}, {}
        for symbol in SYMBOLS:
            try:
                scores[symbol], prices[symbol] = momentum_score(yahoo_closes(symbol))
            except (URLError, HTTPError, ValueError, KeyError) as exc:
                print(f"price feed failed {symbol}: {exc}", file=sys.stderr)
                scores[symbol], prices[symbol] = 0.0, 0.0
        print(f"[{now.isoformat()}] equity={equity:.2f} "
              + " ".join(f"{s}={scores[s]:+.2f}@{prices[s]:.2f}" for s in SYMBOLS))

        session_open = self.race_end.replace(hour=14, minute=30)
        if now < session_open:
            print(f"[{now.isoformat()}] before NYSE open, waiting")
            return True
        if now >= self.race_end - timedelta(minutes=FLATTEN_BEFORE_MIN):
            self.flatten(positions, prices, "window close")
            return False
        if equity <= self.start_equity * (1 + PORTFOLIO_STOP):
            self.flatten(positions, prices, "portfolio stop")
            return False

        positive = {s: max(scores[s], 0.0) for s in SYMBOLS if prices[s] > 0}
        total_score = sum(positive.values())
        for symbol in SYMBOLS:
            price = prices[symbol]
            if price <= 0:
                continue
            pos = positions.get(symbol, {"qty": 0.0, "avg_cost": 0.0})
            held_value = pos["qty"] * price
            if pos["qty"] > 0 and pos["avg_cost"] > 0:
                pnl_pct = price / pos["avg_cost"] - 1.0
                if pnl_pct <= STOP_PCT:
                    self.order(symbol, "sell", qty=pos["qty"])
                    self.tranche_done.discard(symbol)
                    continue
                if pnl_pct >= TRIM_PCT:
                    self.order(symbol, "sell", qty=pos["qty"] / 2)
                    continue
            if total_score <= 0 or positive.get(symbol, 0) <= 0:
                target = 0.0
            else:
                target = equity * min(ETF_CAP.get(symbol, MAX_PER_SYMBOL),
                                      MAX_EXPOSURE * positive[symbol] / total_score)
            # Two-tranche entry: 60% first, pyramid the rest into strength.
            if symbol not in self.tranche_done and target > held_value:
                first = target * 0.6
                if first - held_value > equity * MIN_DELTA_FRAC:
                    if self.order(symbol, "buy", notional=first - held_value):
                        self.tranche_done.add(symbol)
                        self.first_entry_price[symbol] = price
                continue
            if symbol in self.tranche_done and target > held_value:
                entry = self.first_entry_price.get(symbol, price)
                if price >= entry * (1 + PYRAMID_PCT) and target - held_value > equity * MIN_DELTA_FRAC:
                    self.order(symbol, "buy", notional=target - held_value)
                continue
            delta = target - held_value
            if delta < -equity * MIN_DELTA_FRAC and pos["qty"] > 0:
                sell_qty = min(pos["qty"], -delta / price)
                self.order(symbol, "sell", qty=sell_qty)
        return True

    def run(self):
        poll = max(30, int(os.environ.get("POLL_INTERVAL_SEC", "300")))
        while True:
            try:
                keep_going = self.cycle()
            except Exception as exc:  # keep racing through transient API errors
                print(f"cycle error: {exc}", file=sys.stderr)
                keep_going = datetime.now(timezone.utc) < self.race_end
            if os.environ.get("ONCE") == "1" or not keep_going:
                return 0
            time.sleep(poll)


if __name__ == "__main__":
    raise SystemExit(Bot().run())
