#!/usr/bin/env python3
"""Crocodile Binary Week: conservative diversified binary-contract basket.

Live bot for predicted.gg prediction contracts (YES side only).
Pure standard library. Runs outside the sandbox on the entrant's machine.

Strategy summary
----------------
- Hold 10-12 liquid binary contracts (YES or NO side, whichever backs
  the likely outcome) priced 0.62-0.90. The listed universe comes
  from predicted.gg itself (GET /v1/instruments, cursor-paged);
  reference prices come from Polymarket's public gamma API matched
  by market question. Most listed YES sides are long shots, so the
  high-probability side is usually NO.
- Per-position notional ~1.2% of equity, total exposure cap 15% of
  equity, every single order far below the 25%-of-equity rule cap.
- Entries are resting limit buys ~0.02 below the reference price;
  stale orders are cancelled. If fills are still < 10 by day 3,
  limits step up toward the reference price to complete the basket.
- Take profit at price >= 0.97 or +8% vs average cost; stop loss at
  -14% vs average cost.
- Portfolio guards: equity <= start -2% -> flatten and halt;
  equity >= start +3% -> halve exposure; equity >= start +5% ->
  flatten and lock profit (keeping only minimal fills top-ups).
- No new buys in the last 6 hours; flatten everything in the last
  30 minutes before the deadline.

Environment
-----------
CT_API_KEY     predicted.gg agent key (required, never logged)
COMMIT8        first 8 hex chars of the submitted commit (required)
BOT_STATE_DIR  state directory outside the repo
               (default ~/croc-binary-week-state)
DRY_RUN        "1" prints decisions without placing orders
DEADLINE_ISO   override the race deadline (default below)
TICK_SECONDS   seconds between ticks (default 300)
MAX_TICKS      stop after N ticks (default 0 = run until deadline)
CT_API_URL     predicted.gg API base (default https://api.predicted.gg)
"""
import fcntl
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

API_BASE = os.environ.get("CT_API_URL") or os.environ.get(
    "PREDICTED_API_URL", "https://api.predicted.gg")
GAMMA_BASE = "https://gamma-api.polymarket.com"
USER_AGENT = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
DEADLINE_DEFAULT = "2027-01-02T23:47:00Z"
START_ISO = "2026-12-26T23:47:00Z"

TARGET_POSITIONS = 12
MIN_POSITIONS = 10
PRICE_LOW = 0.62
PRICE_HIGH = 0.90
PER_POSITION_FRAC = 0.012
EXPOSURE_CAP_FRAC = 0.15
ORDER_CAP_FRAC = 0.25
TAKE_PROFIT_PRICE = 0.97
TAKE_PROFIT_FRAC = 0.08
STOP_LOSS_FRAC = 0.14
PORTFOLIO_STOP_FRAC = 0.98
DE_RISK_FRAC = 1.03
PROFIT_LOCK_FRAC = 1.05
MIN_VOLUME_24H = 5000.0
MIN_LIQUIDITY = 5000.0
STALE_ORDER_SECONDS = 6 * 3600


def parse_iso(text):
    if not text:
        return None
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None


def now_utc():
    return datetime.now(timezone.utc)


def iso_z(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg):
    print("%s %s" % (iso_z(now_utc()), msg), flush=True)


def fnum(value, default=None):
    try:
        if value is None:
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _dec(value):
    return Decimal(str(value))


def floor_to_increment(value, increment):
    """Largest multiple of increment that is <= value (Decimal)."""
    inc = _dec(increment)
    if inc <= 0:
        inc = Decimal("0.01")
    steps = (_dec(value) / inc).to_integral_value(rounding=ROUND_FLOOR)
    return steps * inc


def ceil_to_increment(value, increment):
    """Smallest multiple of increment that is >= value (Decimal)."""
    inc = _dec(increment)
    if inc <= 0:
        inc = Decimal("0.01")
    steps = (_dec(value) / inc).to_integral_value(rounding=ROUND_CEILING)
    return steps * inc


def fmt_decimal(value):
    """Exact decimal string without redundant trailing zeros."""
    dec = _dec(value)
    if dec == 0:
        return "0"
    return format(dec.normalize(), "f")


def atomic_write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


class Api:
    """predicted.gg client: explicit UA, timeouts, retry with backoff.

    A truncated chunked body (http.client.IncompleteRead) is retried;
    the partial body is only used as a last resort for list salvage.
    """

    def __init__(self, key, dry_run):
        self.key = key
        self.dry_run = dry_run

    def _request(self, method, url, payload=None, auth=True, retries=3):
        last_err = None
        for attempt in range(retries):
            headers = {"User-Agent": USER_AGENT,
                       "Accept-Encoding": "identity",
                       "Connection": "close"}
            if auth:
                headers["Authorization"] = "Bearer " + self.key
            data = None
            if payload is not None:
                data = json.dumps(payload).encode("utf-8")
                headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=data, method=method,
                                         headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    raw = resp.read()
                    return resp.status, self._parse(raw)
            except urllib.error.HTTPError as exc:
                raw = exc.read() if hasattr(exc, "read") else b""
                return exc.code, self._parse(raw)
            except (http.client.IncompleteRead,
                    http.client.RemoteDisconnected,
                    urllib.error.URLError,
                    TimeoutError, ConnectionError, OSError) as exc:
                last_err = exc
                partial = getattr(exc, "partial", None)
                if partial and method == "GET" and attempt == retries - 1:
                    parsed = self._parse(partial)
                    if parsed is not None:
                        return 206, parsed
                time.sleep(min(2 ** attempt, 8))
        log("api %s %s failed: %s" % (method, url.split("?")[0],
                                      type(last_err).__name__))
        return 0, None

    @staticmethod
    def _parse(raw):
        if not raw:
            return None
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return None

    def get(self, path, retries=3):
        return self._request("GET", API_BASE + path, retries=retries)

    def gamma_get(self, path):
        return self._request("GET", GAMMA_BASE + path, auth=False)

    def delete(self, path):
        if self.dry_run:
            log("DRY cancel %s" % path)
            return 200, {}
        return self._request("DELETE", API_BASE + path, retries=2)

    def post_order(self, payload):
        """Place one order. Any 2xx (incl. 202) counts as accepted.

        On a network error the outcome is ambiguous, so we never blindly
        re-POST: we look the client_order_id up in the order list first.
        """
        if self.dry_run:
            log("DRY order %s" % json.dumps(payload, sort_keys=True))
            return True
        status, body = self._request("POST", API_BASE + "/v1/orders",
                                     payload=payload, retries=1)
        if 200 <= status < 300:
            return True
        if status == 0:
            found = self.find_order(payload.get("client_order_id"))
            if found:
                log("order %s confirmed via order list after error"
                    % payload.get("client_order_id"))
                return True
            log("order %s outcome unknown, not retrying this tick"
                % payload.get("client_order_id"))
            return False
        log("order rejected status=%s body=%s"
            % (status, json.dumps(body)[:300] if body else None))
        return False

    def find_order(self, client_order_id):
        status, body = self.get("/v1/orders")
        if status != 200 or not isinstance(body, dict):
            return None
        for item in body.get("items", []):
            if item.get("client_order_id") == client_order_id:
                return item
        return None


class Bot:
    def __init__(self):
        self.key = os.environ.get("CT_API_KEY", "")
        self.commit8 = os.environ.get("COMMIT8", "")
        if not self.key:
            sys.exit("CT_API_KEY is required")
        if not re.fullmatch(r"[0-9a-f]{8}", self.commit8 or ""):
            sys.exit("COMMIT8 must be 8 lowercase hex chars")
        self.dry_run = os.environ.get("DRY_RUN") == "1"
        self.state_dir = os.path.expanduser(
            os.environ.get("BOT_STATE_DIR", "~/croc-binary-week-state"))
        os.makedirs(self.state_dir, exist_ok=True)
        self.deadline = parse_iso(
            os.environ.get("DEADLINE_ISO", DEADLINE_DEFAULT))
        self.race_start = parse_iso(START_ISO)
        self.tick_seconds = int(os.environ.get("TICK_SECONDS", "300"))
        self.max_ticks = int(os.environ.get("MAX_TICKS", "0"))
        self.api = Api(self.key, self.dry_run)
        self.state_path = os.path.join(self.state_dir, "bot-state.json")
        self.heartbeat_path = os.path.join(self.state_dir, "heartbeat.json")
        self.state = self._load_state()
        self.orders_sent = int(self.state.get("orders_sent", 0))
        # (symbol, side, price) rejected in the current tick: never
        # re-send the same price for the same symbol within one tick.
        self.rejected_this_tick = set()

    def _load_state(self):
        try:
            with open(self.state_path, encoding="utf-8") as fh:
                state = json.load(fh)
            if isinstance(state, dict):
                return state
        except (OSError, ValueError):
            pass
        return {"order_counter": 0, "orders_sent": 0, "halted": False,
                "halt_reason": "", "peak_equity": 0.0, "de_risked": False,
                "filled_symbols": [], "first_seen": {}, "order_meta": {}}

    def save_state(self):
        self.state["orders_sent"] = self.orders_sent
        atomic_write_json(self.state_path, self.state)

    def heartbeat(self, equity, n_positions, note):
        atomic_write_json(self.heartbeat_path, {
            "ts": iso_z(now_utc()), "equity": equity,
            "positions": n_positions, "orders_sent": self.orders_sent,
            "halted": bool(self.state.get("halted")), "note": note,
            "dry_run": self.dry_run})

    # ---- account / positions -------------------------------------------
    def read_account_positions(self):
        status, account = self.api.get("/v1/account")
        if status != 200 or not isinstance(account, dict):
            return None, None
        status, positions = self.api.get("/v1/positions")
        if status != 200 or not isinstance(positions, dict):
            return None, None
        items = positions.get("items")
        if not isinstance(items, list):
            items = positions.get("positions", [])
        return account, [p for p in items if isinstance(p, dict)]

    @staticmethod
    def position_qty(pos):
        for field in ("qty", "quantity", "shares", "size"):
            qty = fnum(pos.get(field))
            if qty is not None:
                return qty
        return 0.0

    @staticmethod
    def position_mark(pos):
        for field in ("mark_price", "market_price", "price", "last_price"):
            mark = fnum(pos.get(field))
            if mark is not None and mark > 0:
                return mark
        qty = Bot.position_qty(pos)
        value = fnum(pos.get("market_value"))
        if value is not None and qty:
            return value / qty
        return None

    # ---- reference prices (Polymarket public gamma API) ----------------
    def gamma_markets(self):
        """Page the most-traded active markets (gamma caps pages at
        100; sports books crowd the top, so scan deep)."""
        markets = []
        seen = set()
        for offset in range(0, 2100, 100):
            query = urllib.parse.urlencode({
                "limit": 100, "offset": offset, "active": "true",
                "closed": "false", "order": "volume24hr",
                "ascending": "false"})
            status, body = self.api.gamma_get("/markets?" + query)
            if status != 200 or not isinstance(body, list):
                break
            for market in body:
                slug = market.get("slug")
                if slug and slug not in seen:
                    seen.add(slug)
                    markets.append(market)
            if len(body) < 100:
                break
        return markets or None

    def fetch_instruments(self):
        """The full listed prediction universe, cursor-paged with
        limit=5 (larger pages die mid-chunk on this API). Cached in
        the state dir for 12 hours; symbols here are exact, including
        truncated+hash forms that cannot be constructed from slugs."""
        cache_path = os.path.join(self.state_dir, "instruments.json")
        try:
            with open(cache_path, encoding="utf-8") as fh:
                cached = json.load(fh)
            age = time.time() - float(cached.get("ts", 0))
            if age < 12 * 3600 and cached.get("items"):
                return cached["items"]
        except (OSError, ValueError, TypeError):
            cached = None
        # Resume an interrupted scan: this endpoint drops connections
        # often enough that one tick may not finish all ~21 pages.
        progress_path = os.path.join(self.state_dir,
                                     "instruments-progress.json")
        items, cursor = [], None
        try:
            with open(progress_path, encoding="utf-8") as fh:
                progress = json.load(fh)
            if time.time() - float(progress.get("ts", 0)) < 12 * 3600:
                items = progress.get("items", [])
                cursor = progress.get("cursor")
        except (OSError, ValueError, TypeError):
            pass
        for _ in range(80):
            query = {"asset_class": "prediction",
                     "resolution_status": "open", "limit": 5}
            if cursor:
                query["cursor"] = cursor
            status, body = self.api.get(
                "/v1/instruments?" + urllib.parse.urlencode(query),
                retries=8)
            if status != 200 or not isinstance(body, dict):
                log("instruments page failed status=%s "
                    "(%d collected, will resume)" % (status, len(items)))
                atomic_write_json(progress_path, {
                    "ts": time.time(), "items": items, "cursor": cursor})
                # Never trade a partial (alphabetical-prefix) universe.
                return cached["items"] if cached else None
            items.extend(body.get("items", []))
            cursor = body.get("next_cursor")
            if not body.get("has_more") or not cursor:
                break
        try:
            os.remove(progress_path)
        except OSError:
            pass
        if items:
            atomic_write_json(cache_path,
                              {"ts": time.time(), "items": items})
            log("instruments universe: %d contracts" % len(items))
            return items
        return cached["items"] if cached else None

    @staticmethod
    def gamma_yes_price(market):
        try:
            outcomes = json.loads(market.get("outcomes") or "[]")
            prices = json.loads(market.get("outcomePrices") or "[]")
        except (ValueError, TypeError):
            return None
        if [str(o).lower() for o in outcomes] != ["yes", "no"]:
            return None
        if len(prices) != 2:
            return None
        return fnum(prices[0])

    def universe_prices(self, markets, instruments):
        """Map every listed symbol to its side price via gamma.

        Instruments carry the market question as `name`; gamma markets
        carry the same text as `question` plus YES/NO outcome prices.
        Returns {symbol: {price, volume, liquidity, end, question}}.
        """
        by_question = {}
        for market in markets:
            question = str(market.get("question") or "").strip().lower()
            if question and question not in by_question:
                by_question[question] = market
        prices = {}
        for inst in instruments:
            if inst.get("asset_class") != "prediction":
                continue
            if inst.get("resolution_status") != "open":
                continue
            if inst.get("tradable") is False or inst.get("close_only"):
                continue
            side = str(inst.get("outcome_side") or "").lower()
            if side not in ("yes", "no"):
                continue
            # Seed the increment cache from the universe listing when
            # present; place() still verifies via single lookup for
            # symbols not covered here.
            price_inc = inst.get("price_increment")
            qty_inc = inst.get("qty_increment")
            if (inst.get("symbol") and fnum(price_inc, 0) > 0
                    and fnum(qty_inc, 0) > 0):
                cache = self.state.setdefault("instrument_increments", {})
                cache[inst["symbol"]] = {
                    "price_increment": str(price_inc),
                    "qty_increment": str(qty_inc)}
            market = by_question.get(
                str(inst.get("name") or "").strip().lower())
            if market is None:
                continue
            yes_price = self.gamma_yes_price(market)
            if yes_price is None:
                continue
            prices[inst["symbol"]] = {
                "price": yes_price if side == "yes" else 1.0 - yes_price,
                "side": side,
                "volume": fnum(market.get("volume24hr"), 0.0),
                "liquidity": fnum(market.get("liquidity"), 0.0),
                "end": parse_iso(market.get("endDate")),
                "question": market.get("question")}
        return prices

    def candidates(self, prices):
        """Liquid contracts in the price band, best volume first.

        One contract per market question: never hold both sides.
        """
        out = []
        for symbol, info in prices.items():
            price = info["price"]
            if not (PRICE_LOW <= price <= PRICE_HIGH):
                continue
            if info["volume"] < MIN_VOLUME_24H:
                continue
            if info["liquidity"] < MIN_LIQUIDITY:
                continue
            end = info["end"]
            if end is None:
                continue
            late_enough = end >= self.deadline + timedelta(days=2)
            high_certainty = end > now_utc() and price >= 0.85
            # Tier 0 settles after the window (or near-certain inside
            # it); tier 1 is the in-band remainder, used only to reach
            # the >=10 fills gate when tier 0 is too small.
            if late_enough or high_certainty:
                tier = 0
            elif end > now_utc() + timedelta(hours=12):
                tier = 1
            else:
                continue
            out.append({"symbol": symbol, "price": price, "tier": tier,
                        "question": info["question"],
                        "volume": info["volume"], "end": end})
        out.sort(key=lambda c: (c["tier"], -c["volume"]))
        deduped = []
        seen_questions = set()
        for cand in out:
            key = str(cand["question"] or cand["symbol"]).lower()
            if key in seen_questions:
                continue
            seen_questions.add(key)
            deduped.append(cand)
        return deduped

    # ---- orders ---------------------------------------------------------
    def next_client_order_id(self):
        counter = int(self.state.get("order_counter", 0)) + 1
        self.state["order_counter"] = counter
        self.save_state()  # persist before sending: ids never repeat
        return "mf1.%s.%d" % (self.commit8, counter)

    def instrument_increments(self, symbol):
        """(price_increment, qty_increment) for a symbol, as strings.

        Cached in state after a successful lookup. On any lookup
        failure fall back to conservative 0.01/0.01 (never send an
        unrounded price); the fallback is not cached, so the next
        order retries the lookup.
        """
        cache = self.state.setdefault("instrument_increments", {})
        cached = cache.get(symbol)
        if isinstance(cached, dict):
            price_inc = cached.get("price_increment")
            qty_inc = cached.get("qty_increment")
            if price_inc and qty_inc:
                return str(price_inc), str(qty_inc)
        path = "/v1/instruments/" + urllib.parse.quote(str(symbol),
                                                       safe="")
        status, body = self.api.get(path, retries=3)
        inst = body if isinstance(body, dict) else None
        if inst is not None and isinstance(inst.get("instrument"), dict):
            inst = inst["instrument"]
        if status == 200 and isinstance(inst, dict):
            price_inc = inst.get("price_increment")
            qty_inc = inst.get("qty_increment")
            if fnum(price_inc, 0) > 0 and fnum(qty_inc, 0) > 0:
                cache[symbol] = {"price_increment": str(price_inc),
                                 "qty_increment": str(qty_inc)}
                self.save_state()
                return str(price_inc), str(qty_inc)
        log("increments lookup failed for %s status=%s; "
            "using conservative 0.01/0.01" % (symbol, status))
        return "0.01", "0.01"

    def place(self, symbol, side, qty, limit_price, note):
        # Round to the instrument's own increments before sending:
        # some contracts use price_increment=0.01 and refuse 3-decimal
        # limits (422 order_refused price_increment). Buys round down
        # (never above target), sells round up (never below target),
        # qty always rounds down.
        price_inc, qty_inc = self.instrument_increments(symbol)
        qty_dec = floor_to_increment(qty, qty_inc)
        if side == "sell":
            price_dec = ceil_to_increment(limit_price, price_inc)
            if price_dec >= 1:
                price_dec = Decimal(1) - _dec(price_inc)
        else:
            price_dec = floor_to_increment(limit_price, price_inc)
        if qty_dec <= 0 or not (0 < price_dec < 1):
            log("skip %s %s: rounded qty=%s price=%s out of range"
                % (side, symbol, fmt_decimal(qty_dec),
                   fmt_decimal(price_dec)))
            return False
        qty_str = fmt_decimal(qty_dec)
        price_str = fmt_decimal(price_dec)
        reject_key = (symbol, side, price_str)
        if reject_key in self.rejected_this_tick:
            log("skip %s %s @%s: already rejected this tick"
                % (side, symbol, price_str))
            return False
        client_order_id = self.next_client_order_id()
        payload = {"symbol": symbol, "asset_class": "prediction",
                   "side": side, "type": "limit",
                   "qty": qty_str,
                   "limit_price": price_str,
                   "time_in_force": "gtc",
                   "client_order_id": client_order_id}
        log("%s %s %s qty=%s limit=%s inc=%s/%s (%s)"
            % ("DRY" if self.dry_run else "ORDER", side, symbol,
               qty_str, price_str, price_inc, qty_inc, note))
        accepted = self.api.post_order(payload)
        if accepted:
            self.orders_sent += 1
            meta = self.state.setdefault("order_meta", {})
            meta[client_order_id] = {"symbol": symbol, "side": side,
                                     "price": float(price_dec),
                                     "ts": iso_z(now_utc())}
            self.save_state()
        else:
            self.rejected_this_tick.add(reject_key)
        return accepted

    def open_orders(self):
        status, body = self.api.get("/v1/orders")
        if status != 200 or not isinstance(body, dict):
            return None
        items = [o for o in body.get("items", []) if isinstance(o, dict)]
        open_states = {"open", "pending", "new", "accepted",
                       "partially_filled", "working", "resting"}
        return [o for o in items
                if str(o.get("status", "")).lower() in open_states]

    def cancel_stale_orders(self, open_orders, ref_prices=None):
        """Cancel buys that are old, or priced too far under the market
        to ever fill (repricing: the entry loop re-places them closer)."""
        meta = self.state.get("order_meta", {})
        ref_prices = ref_prices or {}
        for order in open_orders:
            if str(order.get("side", "")).lower() != "buy":
                continue
            info = meta.get(order.get("client_order_id"), {})
            placed = parse_iso(info.get("ts"))
            if placed is None:
                continue
            age = (now_utc() - placed).total_seconds()
            limit = fnum(info.get("price"))
            ref = ref_prices.get(order.get("symbol"))
            too_far = (ref is not None and limit is not None
                       and ref - limit > 0.04 and age > 3600)
            if age < STALE_ORDER_SECONDS and not too_far:
                continue
            order_id = order.get("order_id") or order.get("id")
            if not order_id:
                continue
            status, _ = self.api.delete(
                "/v1/orders/" + urllib.parse.quote(str(order_id), safe=""))
            log("cancel %s %s %s -> %s"
                % ("repricing" if too_far else "stale",
                   order.get("symbol"), order_id, status))

    def fills_count(self, positions):
        filled = set(self.state.get("filled_symbols", []))
        for pos in positions:
            if self.position_qty(pos) > 0:
                filled.add(pos.get("symbol"))
        self.state["filled_symbols"] = sorted(s for s in filled if s)
        return len(self.state["filled_symbols"])

    # ---- one tick --------------------------------------------------------
    def tick(self):
        self.rejected_this_tick = set()
        account, positions = self.read_account_positions()
        if account is None:
            self.heartbeat(None, 0, "account/positions unreadable, waiting")
            log("account/positions unreadable; no orders this tick")
            return
        equity = fnum(account.get("equity"))
        start_equity = fnum(account.get("starting_cash"), 100000.0)
        if equity is None or equity <= 0:
            self.heartbeat(equity, len(positions), "bad equity, waiting")
            return
        peak = max(float(self.state.get("peak_equity", 0.0)), equity)
        self.state["peak_equity"] = peak
        held = {p.get("symbol"): p for p in positions
                if self.position_qty(p) > 0 and p.get("symbol")}
        fills = self.fills_count(positions)
        now = now_utc()
        note = "ok"
        log("tick equity=%.2f start=%.2f positions=%d fills~%d halted=%s"
            % (equity, start_equity, len(held), fills,
               self.state.get("halted")))

        # Universe + reference prices (instruments cached, gamma live).
        instruments = self.fetch_instruments()
        markets = self.gamma_markets() if instruments else None
        prices = (self.universe_prices(markets, instruments)
                  if markets and instruments else {})
        if prices:
            self.state["last_prices"] = {
                s: i["price"] for s, i in prices.items()}
        # Reference prices for held symbols: position mark first,
        # then the gamma side price, then the last known price.
        marks = {}
        for symbol, pos in held.items():
            mark = self.position_mark(pos)
            if mark is None and symbol in prices:
                mark = prices[symbol]["price"]
            if mark is None:
                mark = fnum(self.state.get("last_prices", {}).get(symbol))
            if mark is not None:
                marks[symbol] = mark
            first_seen = self.state.setdefault("first_seen", {})
            if symbol not in first_seen:
                first_seen[symbol] = iso_z(now)

        exposure = sum(self.position_qty(p) * marks.get(s, 0.0)
                       for s, p in held.items())
        flatten = False
        if equity <= start_equity * PORTFOLIO_STOP_FRAC:
            flatten, note = True, "portfolio stop -2%"
            self.state["halted"] = True
            self.state["halt_reason"] = "portfolio_stop"
        elif equity >= start_equity * PROFIT_LOCK_FRAC:
            flatten, note = True, "profit lock +5%"
            self.state["halted"] = True
            self.state["halt_reason"] = "profit_lock"
        elif now >= self.deadline - timedelta(minutes=30):
            flatten, note = True, "deadline flatten"
        de_risk = (not flatten and not self.state.get("de_risked")
                   and equity >= start_equity * DE_RISK_FRAC)
        if equity < start_equity * 1.02:
            self.state["de_risked"] = False

        # Exits first; re-read positions after every accepted order.
        sold_any = False
        for symbol, pos in list(held.items()):
            qty = self.position_qty(pos)
            mark = marks.get(symbol)
            avg_cost = fnum(pos.get("avg_cost"))  # per-share cost
            cost_basis = fnum(pos.get("cost_basis"))  # total cost
            unrealized = fnum(pos.get("unrealized_pnl"))
            if mark is None or qty <= 0:
                continue
            seen_at = parse_iso(self.state["first_seen"].get(symbol))
            fresh = seen_at and (now - seen_at) < timedelta(minutes=30)
            if fresh and unrealized is not None and cost_basis:
                if abs(unrealized) / abs(cost_basis) > 0.35:
                    log("anomaly: fresh %s pnl %.1f%% of cost; holding"
                        % (symbol, 100 * unrealized / cost_basis))
                    continue
            sell_qty = None
            reason = ""
            if flatten:
                sell_qty, reason = qty, note
            elif de_risk:
                sell_qty, reason = qty / 2.0, "de-risk +3% halve"
            elif mark >= TAKE_PROFIT_PRICE:
                sell_qty, reason = qty, "take profit price>=0.97"
            elif avg_cost and mark >= avg_cost * (1 + TAKE_PROFIT_FRAC):
                sell_qty, reason = qty, "take profit +8%"
            elif avg_cost and mark <= avg_cost * (1 - STOP_LOSS_FRAC):
                sell_qty, reason = qty, "stop loss -14%"
            if sell_qty:
                limit = max(0.01, mark - (0.05 if flatten else 0.01))
                if self.place(symbol, "sell", sell_qty, limit, reason):
                    sold_any = True
                    _, fresh_positions = self.read_account_positions()
                    if fresh_positions is not None:
                        held = {p.get("symbol"): p
                                for p in fresh_positions
                                if self.position_qty(p) > 0
                                and p.get("symbol")}
        if de_risk and sold_any:
            self.state["de_risked"] = True

        # Entries.
        halted = bool(self.state.get("halted"))
        fills_topup_only = (halted
                            and self.state.get("halt_reason") == "profit_lock"
                            and fills < MIN_POSITIONS)
        may_enter = (not flatten and now < self.deadline - timedelta(hours=6)
                     and (not halted or fills_topup_only))
        if may_enter and len(held) < TARGET_POSITIONS:
            if not prices:
                note = "price source down, no entries"
                log("universe/prices unavailable; no entries this tick")
            else:
                self.enter(held, exposure, equity, fills,
                           fills_topup_only, prices)
        self.save_state()
        self.heartbeat(equity, len(held), note)

    def enter(self, held, exposure, equity, fills,
              fills_topup_only, prices):
        open_orders = self.open_orders()
        if open_orders is None:
            log("orders unreadable; no entries this tick")
            return
        cands = self.candidates(prices)
        log("candidates in band: %d" % len(cands))
        self.cancel_stale_orders(
            open_orders, {s: i["price"] for s, i in prices.items()})
        pending_buys = {o.get("symbol") for o in open_orders
                        if str(o.get("side", "")).lower() == "buy"}
        elapsed_days = (now_utc() - self.race_start).total_seconds() / 86400
        # Discount ladder: wait for a dip early, then step toward the
        # reference price so the >=10 fills gate is met by day 3.
        if fills >= MIN_POSITIONS:
            discount = 0.02
        elif elapsed_days >= 3:
            discount = 0.002
        elif elapsed_days >= 2:
            discount = 0.01
        else:
            discount = 0.02
        if fills_topup_only:
            discount = 0.002
        wanted = TARGET_POSITIONS - len(held) - len(pending_buys)
        if fills_topup_only:
            wanted = min(wanted, MIN_POSITIONS - fills)
        for cand in cands:
            if wanted <= 0:
                break
            symbol = cand["symbol"]
            if symbol in held or symbol in pending_buys:
                continue
            if exposure >= equity * EXPOSURE_CAP_FRAC:
                log("exposure cap reached; no more entries")
                break
            limit = round(cand["price"] - discount, 3)
            if limit < 0.05:
                continue
            notional = equity * PER_POSITION_FRAC
            if fills_topup_only:
                notional = min(notional, 5.5 * limit)  # minimum-size fill
            notional = min(notional, equity * ORDER_CAP_FRAC,
                           equity * EXPOSURE_CAP_FRAC - exposure)
            qty = notional / limit
            if qty < 5:  # instrument min_qty
                qty = 5.0
            if self.place(symbol, "buy", qty, limit,
                          "basket entry ref=%.3f vol=%.0f"
                          % (cand["price"], cand["volume"])):
                exposure += qty * limit
                wanted -= 1
                pending_buys.add(symbol)
                # Reconcile before the next order to avoid double-adding.
                _, positions = self.read_account_positions()
                if positions is None:
                    log("positions unreadable after order; stopping entries")
                    break
                held.update({p.get("symbol"): p for p in positions
                             if self.position_qty(p) > 0
                             and p.get("symbol")})

    def run(self):
        lock_path = os.path.join(self.state_dir, "bot.lock")
        lock_fh = open(lock_path, "w")
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("another instance holds the lock; exiting")
            return 1
        log("start dry_run=%s deadline=%s state=%s"
            % (self.dry_run, iso_z(self.deadline), self.state_dir))
        ticks = 0
        while True:
            if now_utc() >= self.deadline:
                log("deadline reached; exiting")
                self.heartbeat(None, 0, "deadline reached")
                return 0
            try:
                self.tick()
            except Exception as exc:  # keep the loop alive on surprises
                log("tick error %s: %s" % (type(exc).__name__, exc))
                self.heartbeat(None, 0, "tick error %s" % type(exc).__name__)
            ticks += 1
            if self.max_ticks and ticks >= self.max_ticks:
                log("MAX_TICKS reached; exiting")
                return 0
            time.sleep(self.tick_seconds)


if __name__ == "__main__":
    sys.exit(Bot().run())
