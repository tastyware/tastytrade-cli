from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from itertools import islice
from typing import Annotated, Any

from anyio import Semaphore, gather
from rich.console import Console
from rich.table import Table
from tastytrade import Account
from tastytrade.account import CurrentPosition
from tastytrade.instruments import Equity, FutureMonthCode, FutureProduct
from tastytrade.market_data import MarketData, get_market_data_by_type
from tastytrade.metrics import MarketMetricInfo, get_market_metrics
from tastytrade.order import (
    InstrumentType,
    Leg,
    MarketOrder,
    NotionalOrder,
    OrderAction,
)
from tastytrade.utils import TastytradeError, today_in_new_york
from tastytrade.watchlists import PrivateWatchlist, PublicWatchlist
from typer import Option
from yaspin import yaspin

from ttcli.portfolio import get_indicators
from ttcli.utils import (
    ZERO,
    AsyncTyper,
    RenewableSession,
    conditional_color,
    get_confirmation,
    print_error,
    volfmt,
)

watchlist = AsyncTyper(
    help="Show prices and metrics for symbols in a watchlist.", no_args_is_help=True
)


def infer_futures_postfix(active_code: FutureMonthCode) -> str:
    today = today_in_new_york()
    current = list(FutureMonthCode)[today.month - 1]
    if current < active_code:
        year = today.year
    else:
        year = today.year + 1
    return f"{active_code.value}{year % 10}"


def batched(iterable: Iterable[Any], n: int):
    it = iter(iterable)
    while batch := list(islice(it, n)):
        yield batch


async def _get_index_market_data(
    sesh: RenewableSession, symbols: list[str]
) -> tuple[dict[str, MarketMetricInfo], dict[str, MarketData]]:
    limiter = Semaphore(2)

    async def fetch_batch(batch: list[str]):
        async with limiter:
            return await gather(
                get_market_metrics(sesh, batch),
                get_market_data_by_type(sesh, equities=batch),
            )

    results = await gather(*[fetch_batch(batch) for batch in batched(symbols, 100)])
    metrics = {m.symbol: m for batch, _ in results for m in batch}
    quotes = {q.symbol: q for _, batch in results for q in batch}
    return metrics, quotes


def _allocate_index_investment(
    market_caps: dict[str, Decimal],
    current_values: dict[str, Decimal],
    amount: Decimal,
) -> dict[str, Decimal]:
    allocations = dict.fromkeys(market_caps, ZERO)
    active = list(market_caps)
    while active:
        total_value = amount + sum((current_values[s] for s in active), ZERO)
        total_cap = sum((market_caps[s] for s in active), ZERO)
        underweight = [
            s
            for s in active
            if total_value * market_caps[s] > current_values[s] * total_cap
        ]
        if len(underweight) == len(active):
            for symbol in active:
                allocations[symbol] = (
                    (
                        total_value * market_caps[symbol]
                        - current_values[symbol] * total_cap
                    )
                    / total_cap
                ).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
            break
        # freeze overweight positions & redistribute among the rest
        active = underweight
    return allocations


def _plan_index_purchases(
    allocations: dict[str, Decimal], prices: dict[str, Decimal]
) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    purchases: dict[str, Decimal] = {}
    shares: dict[str, Decimal] = {}
    for symbol, allocation in allocations.items():
        price = prices[symbol]
        if price < Decimal(5):
            shares[symbol] = (allocation / price).to_integral_value(rounding=ROUND_DOWN)
            purchases[symbol] = shares[symbol] * price
        else:
            purchases[symbol] = allocation if allocation >= Decimal(5) else ZERO
            shares[symbol] = purchases[symbol] / price
    return purchases, shares


async def _sell_outside_index(
    sesh: RenewableSession,
    acc: Account,
    symbols: set[str],
    positions: list[CurrentPosition],
    name: str,
) -> None:
    candidates = [
        p
        for p in positions
        if p.instrument_type == InstrumentType.EQUITY
        and p.symbol not in symbols
        and p.quantity_direction == "Long"
        and p.quantity > ZERO
    ]
    if not candidates:
        return

    table = Table(title=f"{name} — Liquidations", header_style="bold")
    table.add_column("Symbol")
    table.add_column("Shares Held", justify="right")
    for position in sorted(candidates, key=lambda p: p.symbol):
        table.add_row(
            position.symbol, conditional_color(position.quantity, dollars=False)
        )
    console = Console()
    console.print(table)
    if not get_confirmation("Validate orders? Y/n ", default=True):
        return
    limiter = Semaphore(16)

    async def place_order(position: CurrentPosition, dry_run: bool = True):
        leg = Leg(
            instrument_type=InstrumentType.EQUITY,
            symbol=position.symbol,
            quantity=position.quantity,
            action=OrderAction.SELL_TO_CLOSE,
        )

        order = MarketOrder(legs=[leg])
        async with limiter:
            try:
                response = await acc.place_order(sesh, order, dry_run=dry_run)
                return (
                    response.fee_calculation.total_fees
                    if response.fee_calculation
                    else Decimal(0)
                )
            except TastytradeError as e:
                print_error(f"Failed to sell {position.symbol} position: {e}")
                return Decimal(0)

    with yaspin(color="green", text="Validating orders..."):
        results = await gather(*(place_order(p) for p in candidates))
    total_fees = sum(results)
    console.print("Orders validated successfully.")
    console.print(f"Estimated fees: ${total_fees:.2f}")
    if not get_confirmation("Liquidate shares? y/N ", default=False):
        return
    with yaspin(color="green", text="Placing orders..."):
        await gather(*(place_order(p, dry_run=False) for p in candidates))


@watchlist.command(
    help="Use fractional shares to direct index into a watchlist.",
    no_args_is_help=True,
)
async def index(
    name: str,
    sell: Annotated[
        bool,
        Option("--sell", help="Sell existing positions no longer in the index first."),
    ] = False,
):
    sesh = await RenewableSession()
    acc = sesh.get_account()
    with yaspin(color="green", text="Fetching watchlist and account..."):
        wl, balances, positions = await gather(
            PrivateWatchlist.get(sesh, name),
            acc.get_balances(sesh),
            acc.get_positions(sesh),
        )
    entries = wl.watchlist_entries
    if not entries:
        print_error("Watchlist is empty.")
        return
    if any(e["instrument-type"] != InstrumentType.EQUITY for e in entries):
        print_error("Only equities are currently supported!")
        return
    symbols = sorted({e["symbol"] for e in entries})
    if sell:
        await _sell_outside_index(sesh, acc, set(symbols), positions, wl.name)
    quantities: dict[str, Decimal] = defaultdict(lambda: ZERO)
    # calculate existing quantities for symbols
    for position in positions:
        if position.instrument_type != InstrumentType.EQUITY:
            continue
        if position.symbol not in symbols:
            continue
        if position.quantity_direction == "Short" and position.quantity:
            print_error(
                f"Short position in {position.symbol}, can't weight this basket!"
            )
            return
        quantities[position.symbol] += position.quantity
    with yaspin(color="green", text="Fetching market metrics..."):
        metrics, quotes = await _get_index_market_data(sesh, symbols)
    prices = {
        symbol: quote.mark or quote.last or ZERO for symbol, quote in quotes.items()
    }
    invalid = [
        symbol
        for symbol in symbols
        if symbol not in metrics
        or not metrics[symbol].market_cap.is_finite()
        or metrics[symbol].market_cap <= ZERO
        or not prices.get(symbol, ZERO).is_finite()
        or prices.get(symbol, ZERO) <= ZERO
    ]
    if invalid:
        print_error(
            "Missing/invalid market cap or quote for symbols: " + ", ".join(invalid)
        )
        return
    # default to entire cash balance
    cash = balances.cash_balance
    console = Console()
    raw = input(f"Amount to invest (default ${cash:.2f}): ").strip()
    try:
        amount = Decimal(raw) if raw else cash
    except InvalidOperation:
        print_error("Invalid dollar amount!")
        return
    if not amount.is_finite() or amount <= ZERO:
        print_error("Invalid dollar amount!")
        return
    if amount > balances.equity_buying_power:
        print_error("Not enough buying power for investment!")
        return
    # calculate [weighted] market caps
    market_caps = {s: metrics[s].market_cap for s in symbols}
    current_values = {s: quantities[s] * prices[s] for s in symbols}
    allocations = _allocate_index_investment(market_caps, current_values, amount)
    purchases, share_changes = _plan_index_purchases(allocations, prices)
    total_cap = sum(market_caps.values(), ZERO)
    current_total = sum(current_values.values(), ZERO)
    invested = sum(purchases.values(), ZERO)
    title = f"{wl.name} — Planned Investments"
    table = Table(title=title, header_style="bold")
    table.add_column("Symbol")
    table.add_column("Target %", justify="right")
    table.add_column("Buy", justify="right")
    table.add_column("Δ Shares", justify="right")
    for symbol in sorted(symbols, key=lambda s: purchases[s], reverse=True):
        buy = purchases[symbol]
        target = f"{market_caps[symbol] / total_cap:.2%}"
        # current weights within this watchlist before buys
        current = current_values[symbol] * total_cap
        desired = market_caps[symbol] * current_total
        if current > desired:
            target = f"[green]{target}[/green]"
        elif current < desired or current_total == ZERO:
            target = f"[red]{target}[/red]"
        table.add_row(
            symbol,
            target,
            f"${buy:.2f}",
            f"{share_changes[symbol]:+.2f}",
        )
    console.print(table)
    console.print(f"Existing equity: ${current_total:.2f}")
    console.print(f"Planned investment: ${invested:.2f}")
    if not invested:
        print_error("No purchases meet the minimum order size of $5!")
        return
    if not get_confirmation("Validate orders? Y/n ", default=True):
        return
    buy_symbols = [s for s in symbols if purchases[s] > ZERO]
    with yaspin(color="green", text="Fetching equities..."):
        equity_batches = await gather(
            *[
                Equity.get(sesh, batch, page_offset=None)
                for batch in batched(buy_symbols, 100)
            ]
        )
    equities = {equity.symbol: equity for batch in equity_batches for equity in batch}
    if any(
        invalid := e.symbol
        for e in equities.values()
        if not e.is_fractional_quantity_eligible
    ):
        print_error(f"Symbol {invalid} is not valid for fractional trades!")
        return
    limiter = Semaphore(16)

    async def place_order(symbol: str, dry_run: bool = True):
        equity = equities[symbol]
        leg = equity.build_leg(None, OrderAction.BUY_TO_OPEN)
        order = NotionalOrder(legs=[leg], value=-purchases[symbol])
        async with limiter:
            try:
                response = await acc.place_order(sesh, order, dry_run=dry_run)
                return (
                    response.fee_calculation.total_fees
                    if response.fee_calculation
                    else Decimal(0)
                )
            except TastytradeError as e:
                print_error(
                    f"Failed to invest ${abs(order.value):.2f} in {symbol}: {e}"
                )
                return Decimal(0)

    with yaspin(color="green", text="Validating orders..."):
        results = await gather(*(place_order(s) for s in buy_symbols))
    total_fees = sum(results)
    console.print("Orders validated successfully.")
    console.print(f"Estimated fees: ${total_fees:.2f}")
    if not get_confirmation("Place orders? y/N ", default=False):
        return
    with yaspin(color="green", text="Placing orders..."):
        await gather(*(place_order(s, dry_run=False) for s in buy_symbols))


@watchlist.command(help="Show prices and metrics for symbols in a public watchlist.")
async def public():
    sesh = await RenewableSession()
    watchlists = await PublicWatchlist.get(sesh)
    watchlists.sort(key=lambda w: w.name)
    # have user choose a watchlist
    chosen = watchlists[0]
    for i, wl in enumerate(watchlists):
        if wl.name == "tasty default":
            print(f"{i + 1}) {wl.name} (default)")
            chosen = wl
        else:
            print(f"{i + 1}) {wl.name}")
    choice = 0
    while choice not in range(1, len(watchlists) + 1):
        try:
            raw = input("Choose a watchlist: ")
            choice = int(raw)
        except ValueError:
            break
    else:
        chosen = watchlists[choice - 1]
    if not chosen.watchlist_entries:
        return
    # table settings
    console = Console()
    table = Table(header_style="bold", title_style="bold", title=chosen.name)
    table.add_column("Symbol", justify="left")
    table.add_column("Last", justify="right")
    table.add_column("Change", justify="right")
    table.add_column("IV Rank", justify="right")
    table.add_column("Volume", justify="right")
    table_show_beta = sesh.config.getboolean("watchlist", "show-beta", fallback=False)
    table_show_yield = sesh.config.getboolean(
        "watchlist", "show-dividend-yield", fallback=False
    )
    table_show_indicators = sesh.config.getboolean(
        "watchlist", "show-indicators", fallback=False
    )
    if table_show_beta:
        table.add_column("Beta", justify="right")
    if table_show_yield:
        table.add_column("Yield %", justify="right")
    if table_show_indicators:
        table.add_column("Indicators", justify="center")
    future_symbols = {
        s["symbol"]
        for s in chosen.watchlist_entries
        if s["instrument-type"] == InstrumentType.FUTURE
    }
    products = [
        fp for fp in await FutureProduct.get(sesh) if fp.root_symbol in future_symbols
    ]
    futures = [
        p.root_symbol + infer_futures_postfix(p.active_months[0]) for p in products
    ]
    equities = [
        s["symbol"]
        for s in chosen.watchlist_entries
        if s["instrument-type"] == InstrumentType.EQUITY
    ]
    cryptos = [
        s["symbol"]
        for s in chosen.watchlist_entries
        if s["instrument-type"] == InstrumentType.CRYPTOCURRENCY
    ]
    all_symbols = (
        [("future", f) for f in futures]
        + [("equity", e) for e in equities]
        + [("crypto", c) for c in cryptos]
    )
    with yaspin(color="green", text="Fetching metrics..."):
        data_dict: dict[str, MarketData] = {}
        for batch in batched(all_symbols, 100):
            data = await get_market_data_by_type(
                sesh,
                cryptocurrencies=[s for t, s in batch if t == "crypto"],
                equities=[s for t, s in batch if t == "equity"],
                futures=[s for t, s in batch if t == "future"],
            )
            data_dict.update({d.symbol: d for d in data})
        metrics = await get_market_metrics(sesh, list(data_dict.keys()))
        metrics_dict = defaultdict(
            lambda: MarketMetricInfo(
                symbol="", market_cap=ZERO, updated_at=datetime.now()
            )
        )
        metrics_dict.update({m.symbol: m for m in metrics})
    for key in sorted(data_dict):
        item = data_dict[key]
        metric = metrics_dict[key]
        row = [
            key,
            f"${item.last:.2f}",
            conditional_color(item.last - item.prev_close)
            if item.last and item.prev_close
            else "ERROR",
            str(round(100 * Decimal(metric.implied_volatility_index_rank)))
            if metric.implied_volatility_index_rank
            else "",
            volfmt(round(item.volume or 0)),
        ]
        if table_show_beta:
            row.append(f"{metric.beta:.2f}" if metric.beta else "")
        if table_show_yield:
            row.append(
                f"{metric.dividend_yield * 100:.2f}" if metric.dividend_yield else ""
            )
        if table_show_indicators:
            indicators = get_indicators(today_in_new_york(), metric)
            row.append(indicators)
        table.add_row(*row)

    console.print(table)


@watchlist.command(help="Show prices and metrics for symbols in a private watchlist.")
async def private():
    sesh = await RenewableSession()
    watchlists = await PrivateWatchlist.get(sesh)
    watchlists.sort(key=lambda w: w.name)
    # have user choose a watchlist
    chosen = watchlists[0]
    if len(watchlists) > 1:
        for i, wl in enumerate(watchlists):
            if wl == chosen:
                print(f"{i + 1}) {wl.name} (default)")
                chosen = wl
            else:
                print(f"{i + 1}) {wl.name}")
        choice = 0
        while choice not in range(1, len(watchlists) + 1):
            try:
                raw = input("Choose a watchlist: ")
                choice = int(raw)
            except ValueError:
                break
        else:
            chosen = watchlists[choice - 1]
    if not chosen.watchlist_entries:
        return
    # table settings
    console = Console()
    table = Table(header_style="bold", title_style="bold", title=chosen.name)
    table.add_column("Symbol", justify="left")
    table.add_column("Last", justify="right")
    table.add_column("Change", justify="right")
    table.add_column("IV Rank", justify="right")
    table.add_column("Volume", justify="right")
    table_show_beta = sesh.config.getboolean("watchlist", "show-beta", fallback=False)
    table_show_yield = sesh.config.getboolean(
        "watchlist", "show-dividend-yield", fallback=False
    )
    table_show_indicators = sesh.config.getboolean(
        "watchlist", "show-indicators", fallback=False
    )
    if table_show_beta:
        table.add_column("Beta", justify="right")
    if table_show_yield:
        table.add_column("Yield %", justify="right")
    if table_show_indicators:
        table.add_column("Indicators", justify="center")
    future_symbols = {
        s["symbol"]
        for s in chosen.watchlist_entries
        if s["instrument-type"] == InstrumentType.FUTURE
    }
    products = [
        fp for fp in await FutureProduct.get(sesh) if fp.root_symbol in future_symbols
    ]
    futures = [
        p.root_symbol + infer_futures_postfix(p.active_months[0]) for p in products
    ]
    equities = [
        s["symbol"]
        for s in chosen.watchlist_entries
        if s["instrument-type"] == InstrumentType.EQUITY
    ]
    cryptos = [
        s["symbol"]
        for s in chosen.watchlist_entries
        if s["instrument-type"] == InstrumentType.CRYPTOCURRENCY
    ]
    indices = [
        s["symbol"]
        for s in chosen.watchlist_entries
        if s["instrument-type"] == InstrumentType.INDEX
    ]
    all_symbols = (
        [("future", f) for f in futures]
        + [("equity", e) for e in equities]
        + [("crypto", c) for c in cryptos]
        + [("index", i) for i in indices]
    )
    with yaspin(color="green", text="Fetching metrics..."):
        data_dict: dict[str, MarketData] = {}
        for batch in batched(all_symbols, 100):
            data = await get_market_data_by_type(
                sesh,
                cryptocurrencies=[s for t, s in batch if t == "crypto"],
                equities=[s for t, s in batch if t == "equity"],
                futures=[s for t, s in batch if t == "future"],
                indices=[s for t, s in batch if t == "index"],
            )
            data_dict.update({d.symbol: d for d in data})
        metrics = await get_market_metrics(sesh, list(data_dict.keys()))
        metrics_dict = defaultdict(
            lambda: MarketMetricInfo(
                symbol="", market_cap=ZERO, updated_at=datetime.now()
            )
        )
        metrics_dict.update({m.symbol: m for m in metrics})
    for key in sorted(data_dict):
        item = data_dict[key]
        metric = metrics_dict[key]
        row = [
            key,
            f"${item.last or 0:.2f}",
            conditional_color(item.last - item.prev_close)
            if item.last and item.prev_close
            else "ERROR",
            str(round(100 * Decimal(metric.implied_volatility_index_rank)))
            if metric.implied_volatility_index_rank
            else "",
            volfmt(round(item.volume or 0)),
        ]
        if table_show_beta:
            row.append(f"{metric.beta:.2f}" if metric.beta else "")
        if table_show_yield:
            row.append(
                f"{metric.dividend_yield * 100:.2f}" if metric.dividend_yield else ""
            )
        if table_show_indicators:
            indicators = get_indicators(today_in_new_york(), metric)
            row.append(indicators)
        table.add_row(*row)

    console.print(table)


@watchlist.command(help="Add a symbol to a private watchlist.", no_args_is_help=True)
async def add(
    name: str,
    symbol: str,
    type: Annotated[
        InstrumentType,
        Option("--type", "-t", help="Type of instrument, defaults to 'Equity'"),
    ] = InstrumentType.EQUITY,
):
    sesh = await RenewableSession()
    wl = await PrivateWatchlist.get(sesh, name)
    wl.add_symbol(symbol, type)
    await wl.update(sesh)


@watchlist.command(
    help="Remove a symbol from a private watchlist.", no_args_is_help=True
)
async def remove(
    name: str,
    symbol: str,
    type: Annotated[
        InstrumentType,
        Option("--type", "-t", help="Type of instrument, defaults to 'Equity'"),
    ] = InstrumentType.EQUITY,
):
    sesh = await RenewableSession()
    wl = await PrivateWatchlist.get(sesh, name)
    wl.remove_symbol(symbol, type)
    await wl.update(sesh)


@watchlist.command(help="Create a new private watchlist.", no_args_is_help=True)
async def create(name: str):
    sesh = await RenewableSession()
    wl = PrivateWatchlist(name=name)
    wl.add_symbol("VIX", InstrumentType.INDEX)
    await wl.upload(sesh)


@watchlist.command(help="Delete a private watchlist.", no_args_is_help=True)
async def delete(name: str):
    sesh = await RenewableSession()
    await PrivateWatchlist.remove(sesh, name)
