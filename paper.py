"""Replay daily stock signals against historical opens in a cash-only portfolio."""

import argparse
import csv
import json
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen

CENT = Decimal("0.01")


def money(value):
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def positive(value):
    number = Decimal(str(value))
    if not number.is_finite() or number <= 0:
        raise ValueError(f"Expected a positive price, got {value!r}")
    return number


def read_prices(path):
    with path.open(encoding="utf-8", newline="") as source:
        for row in csv.DictReader(source):
            yield date.fromisoformat(row["date"]), positive(row["open"]), positive(row["close"]), positive(row["benchmark_close"])


def history(market, ticker, start, end, board=None):
    route = f"{market}/boards/{board}" if board else market
    base = f"https://iss.moex.com/iss/history/engines/stock/markets/{route}/securities/{ticker}.json"
    offset = 0
    while True:
        query = urlencode({"from": start, "till": end, "start": offset, "iss.meta": "off"})
        with urlopen(f"{base}?{query}", timeout=15) as response:
            document = json.load(response, parse_float=Decimal)
        table = document["history"]
        rows = table["data"]
        if not rows:
            return
        for row in rows:
            yield dict(zip(table["columns"], row, strict=True))
        offset += len(rows)


def exchange_prices(ticker, start, end):
    benchmark = {
        row["TRADEDATE"]: positive(row["CLOSE"])
        for row in history("index", "IMOEX", start, end)
        if row["CLOSE"] is not None
    }
    for row in history("shares", ticker, start, end, board="TQBR"):
        day = row["TRADEDATE"]
        if row["OPEN"] is not None and row["CLOSE"] is not None:
            if day not in benchmark:
                raise ValueError(f"No IMOEX close for {day}")
            yield date.fromisoformat(day), positive(row["OPEN"]), positive(row["CLOSE"]), benchmark[day]


def replay(prices, cash, lot_size, fee_rate, window, position_fraction):
    if len(prices) <= window:
        raise ValueError(f"Need at least {window + 1} sessions")
    days = [row[0] for row in prices]
    if any(left >= right for left, right in zip(days, days[1:])):
        raise ValueError("Sessions must be unique and sorted by date")

    initial_cash = cash
    peak = cash
    max_drawdown = Decimal(0)
    held_lots = 0
    journal = []
    equity_curve = []
    first_benchmark = prices[0][3]
    for index, (day, opening, closing, benchmark) in enumerate(prices):
        if index >= window:
            previous_closes = [row[2] for row in prices[index - window:index]]
            average = sum(previous_closes) / window
            signal = previous_closes[-1] > average
            available = min(cash, cash * position_fraction)

            if signal and held_lots == 0:
                lot_cost = opening * lot_size
                quantity = int(available / (lot_cost * (1 + fee_rate)))
                if quantity:
                    gross = money(lot_cost * quantity)
                    fee = money(gross * fee_rate)
                    if gross + fee <= available:
                        cash -= gross + fee
                        held_lots = quantity
                        journal.append({"date": day, "side": "BUY", "lots": quantity,
                                        "price": opening, "fee_rub": fee, "cash_rub": cash})
            elif not signal and held_lots:
                gross = money(opening * lot_size * held_lots)
                fee = money(gross * fee_rate)
                cash += gross - fee
                journal.append({"date": day, "side": "SELL", "lots": held_lots,
                                "price": opening, "fee_rub": fee, "cash_rub": cash})
                held_lots = 0

        equity = money(cash + closing * lot_size * held_lots)
        peak = max(peak, equity)
        max_drawdown = max(max_drawdown, (peak - equity) / peak)
        equity_curve.append({"date": day, "equity_rub": equity,
                             "imoex_equity_rub": money(initial_cash * benchmark / first_benchmark)})

    return {
        "from": days[0],
        "to": days[-1],
        "initial_cash_rub": initial_cash,
        "final_cash_rub": cash,
        "final_equity_rub": equity,
        "return_pct": money((equity / initial_cash - 1) * 100),
        "imoex_return_pct": money((prices[-1][3] / first_benchmark - 1) * 100),
        "max_drawdown_pct": money(max_drawdown * 100),
        "open_lots": held_lots,
        "trades": journal,
        "equity_curve": equity_curve,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--csv", type=Path)
    source.add_argument("--ticker")
    parser.add_argument("--from", dest="start", type=date.fromisoformat)
    parser.add_argument("--to", dest="end", type=date.fromisoformat)
    parser.add_argument("--lot-size", type=int, required=True)
    parser.add_argument("--cash", type=Decimal, default=Decimal("1000000"))
    parser.add_argument("--fee-bps", type=Decimal, default=Decimal("5"))
    parser.add_argument("--window", type=int, default=20)
    parser.add_argument("--position-pct", type=Decimal, default=Decimal("25"))
    args = parser.parse_args()
    if args.lot_size < 1 or args.window < 2:
        parser.error("lot size must be positive and window must be at least 2")
    if not all(item.is_finite() for item in (args.cash, args.fee_bps, args.position_pct)):
        parser.error("numeric settings must be finite")
    if money(args.cash) <= 0 or not 0 <= args.fee_bps < 10000 or not 0 < args.position_pct <= 100:
        parser.error("invalid cash, fee or position limit")

    if args.ticker:
        if not args.ticker.isascii() or not args.ticker.isalnum():
            parser.error("ticker must contain only ASCII letters and digits")
        if not args.start or not args.end or args.start > args.end:
            parser.error("provide valid --from and --to dates")
        rows = exchange_prices(args.ticker.upper(), args.start, args.end)
    else:
        if args.start or args.end:
            parser.error("--from and --to require --ticker")
        rows = read_prices(args.csv)

    try:
        report = replay(list(rows), money(args.cash), args.lot_size,
                        args.fee_bps / 10000, args.window, args.position_pct / 100)
    except (OSError, ValueError, KeyError, ArithmeticError) as error:
        parser.exit(1, f"Replay failed: {error}\n")
    report["settings"] = {
        "ticker": args.ticker.upper() if args.ticker else None,
        "lot_size": args.lot_size,
        "fee_bps": args.fee_bps,
        "window": args.window,
        "position_pct": args.position_pct,
    }
    print(json.dumps(report, default=str, indent=2))


if __name__ == "__main__":
    main()
