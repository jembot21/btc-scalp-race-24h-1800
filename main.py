"""Deterministic CBBTC long-only bot for the bars-replay protocol."""

import json
import sys
from collections import deque


SYMBOL = "CBBTC"
BPS = 10_000
CORE_SIZE_BPS = 8_800
CORE_TRIGGER_BPS = 15
CORE_STOP_BPS = 90
SCALP_USDC = 110
SCALP_TARGET_BPS = 45
SCALP_HOLD_BARS = 4
PACE_TARGET = 20
PACE_RETRY_MARGIN = 7


class Bot:
    def __init__(self, hello):
        self.warmup = int(hello.get("warmup_bars", 0))
        self.quote_unit = 10 ** int(hello["capital"]["quote_scale"])
        spec = next(item for item in hello["symbols"]
                    if item["symbol"] == SYMBOL)
        self.value_scale = 10 ** (int(spec["qty_scale"])
                                  + int(spec["price_scale"]))
        self.min_notional = max(
            100 * self.quote_unit,
            int(hello["fees"]["min_notional_quote_units"]),
        )
        self.fast_ema = None
        self.slow_ema = None
        self.qty = {"core": 0, "scalp": 0}
        self.entry = {"core": 0, "scalp": 0}
        self.entry_seq = {"core": 0, "scalp": 0}
        self.core_ready = True
        self.core_peak = 0
        self.filled_at = deque(
            self.warmup - 240 + 12 * index for index in range(PACE_TARGET)
        )
        self.seq = 0

    def market_value(self, quantity, price):
        return quantity * price * self.quote_unit // self.value_scale

    def process_fills(self, batch):
        for fill in batch["fills"]:
            if fill["symbol"] != SYMBOL or fill["status"] != "filled":
                continue
            client_id = fill["client_id"]
            if not client_id.startswith("_"):
                self.filled_at.append(self.seq)
            lot = client_id.split("-", 1)[0]
            if lot == "all":
                if self.qty["core"]:
                    self.core_ready = False
                self.qty = {"core": 0, "scalp": 0}
                continue
            if lot not in self.qty:
                continue
            quantity = int(fill["qty"])
            if fill["side"] == "buy":
                self.qty[lot] += quantity
                self.entry[lot] = int(fill["price"])
                self.entry_seq[lot] = self.seq
                if lot == "core":
                    self.core_peak = 0
            else:
                self.qty[lot] = max(0, self.qty[lot] - quantity)
                if lot == "core" and self.qty[lot] == 0:
                    self.core_ready = False
        while self.filled_at and self.filled_at[0] <= self.seq - 240:
            self.filled_at.popleft()

    def buy_order(self, lot, amount, cash, urgent=False):
        if amount < self.min_notional or cash < amount:
            return []
        slippage = 10_000 if urgent else 500
        return [{
            "side": "buy",
            "symbol": SYMBOL,
            "client_id": f"{lot}-buy-{self.seq}",
            "notional_quote_units": str(amount),
            "max_slippage_bps": slippage,
        }]

    def sell_order(self, lot, total_qty, close):
        quantity = min(self.qty[lot], total_qty)
        if quantity <= 0:
            return []
        order_lot = lot
        if quantity < total_qty and self.market_value(quantity, close) < self.min_notional:
            quantity = total_qty
            order_lot = "all"
        return [{
            "side": "sell",
            "symbol": SYMBOL,
            "client_id": f"{order_lot}-sell-{self.seq}",
            "qty": str(quantity),
            "max_slippage_bps": 10_000,
        }]

    def pace_is_due(self):
        latest = list(self.filled_at)[-PACE_TARGET:]
        if len(latest) < PACE_TARGET:
            return True
        for needed, fill_seq in enumerate(latest, 1):
            cycles, odd_trade = divmod(needed, 2)
            service_bars = cycles * 6 + (1 if odd_trade else 0)
            remaining = fill_seq + 240 - self.seq
            if remaining <= service_bars + PACE_RETRY_MARGIN:
                return True
        return False

    def on_batch(self, batch):
        self.seq = int(batch["seq"])
        self.process_fills(batch)
        bar = next((item for item in batch["bars"]
                    if item["symbol"] == SYMBOL), None)
        if bar is None:
            return []

        close = int(bar["c"])
        if self.fast_ema is None:
            self.fast_ema = self.slow_ema = float(close)
        else:
            self.fast_ema += (close - self.fast_ema) * (2 / 16)
            self.slow_ema += (close - self.slow_ema) * (2 / 41)
        spread_bps = (self.fast_ema / self.slow_ema - 1) * BPS
        if spread_bps <= 0:
            self.core_ready = True
        if self.qty["core"]:
            self.core_peak = max(self.core_peak, close)
        if self.seq < self.warmup:
            return []

        account = batch["account"]
        cash = int(account["cash_quote_units"])
        equity = int(account["equity_quote_units"])
        total_qty = sum(
            int(position["qty"])
            for position in account["positions"]
            if position["symbol"] == SYMBOL
        )
        pace_due = self.pace_is_due()
        scalp_notional = SCALP_USDC * self.quote_unit
        funding_exit = (
            self.qty["core"]
            and not self.qty["scalp"]
            and cash < scalp_notional
            and pace_due
        )

        if self.qty["core"] and (
            spread_bps < -CORE_TRIGGER_BPS
            or close * BPS <= self.core_peak * (BPS - CORE_STOP_BPS)
            or close * BPS <= self.entry["core"] * (BPS - CORE_STOP_BPS)
            or funding_exit
        ):
            return self.sell_order("core", total_qty, close)

        if self.qty["scalp"] and (
            self.seq - self.entry_seq["scalp"] >= SCALP_HOLD_BARS
            or close * BPS >= self.entry["scalp"] * (BPS + SCALP_TARGET_BPS)
        ):
            return self.sell_order("scalp", total_qty, close)

        if not self.qty["core"] and self.core_ready and spread_bps > CORE_TRIGGER_BPS:
            amount = equity * CORE_SIZE_BPS // BPS
            can_preserve_scalp_cash = self.qty["scalp"] or cash - amount >= scalp_notional
            if can_preserve_scalp_cash:
                orders = self.buy_order("core", amount, cash)
                if orders:
                    return orders

        if not self.qty["scalp"] and pace_due:
            return self.buy_order("scalp", scalp_notional, cash, urgent=pace_due)
        return []


def main():
    bot = None
    for line in sys.stdin:
        message = json.loads(line)
        message_type = message["type"]
        if message_type == "hello":
            if bot is not None or message["protocol"] != "agent-fun/bars-replay/v1":
                raise ValueError("invalid hello")
            bot = Bot(message)
        elif message_type == "batch" and bot is not None:
            response = {
                "type": "reply",
                "seq": message["seq"],
                "orders": bot.on_batch(message),
            }
            print(json.dumps(response, separators=(",", ":")), flush=True)
        elif message_type == "done" and bot is not None:
            return
        else:
            raise ValueError("unexpected protocol message")
    raise ValueError("input ended before done")


if __name__ == "__main__":
    main()
