import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
from itertools import pairwise
from typing import Annotated, Any

import httpx2
from anyio import create_task_group, gather
from bs4 import BeautifulSoup
from rich.console import Console
from rich.table import Table
from tastytrade import DXLinkStreamer
from tastytrade.dxfeed import Greeks, Quote, Summary, Trade
from tastytrade.instruments import (
    Equity,
    Future,
    FutureOption,
    NestedFutureOptionChain,
    NestedFutureOptionChainExpiration,
    NestedOptionChain,
    NestedOptionChainExpiration,
)
from tastytrade.instruments import Option as TastytradeOption
from tastytrade.market_data import get_market_data, get_market_data_by_type
from tastytrade.order import (
    InstrumentType,
    Leg,
    LimitOrder,
    OrderAction,
    OrderTimeInForce,
)
from tastytrade.utils import TastytradeError, get_tasty_monthly
from typer import Option
from yaspin import yaspin

from ttcli.utils import (
    ZERO,
    AsyncTyper,
    RenewableSession,
    conditional_color,
    get_confirmation,
    listen_events,
    print_error,
    print_warning,
    round_to_tick_size,
    volfmt,
)


def choose_expiration(
    chains: list[NestedOptionChain],
    dte: int | None,
    weeklies: bool,
    rates: dict[Any, Any] | None = None,
) -> NestedOptionChainExpiration:
    weeklies = weeklies or dte is not None
    exps = [
        e
        for chain in chains
        for e in chain.expirations
        if (weeklies or e.expiration_type != "Weekly")
        and (not rates or e.expiration_date in rates)
    ]
    if dte is not None:
        today = datetime.now().date()
        distance = lambda exp: abs((exp.expiration_date - today).days - dte)
        closest = min(map(distance, exps))
        exps = [exp for exp in exps if distance(exp) == closest]
        if len(exps) == 1:
            return exps[0]
    exps.sort(key=lambda e: e.expiration_date)
    tasty_monthly = get_tasty_monthly()
    default = next(
        (exp for exp in reversed(exps) if exp.expiration_date == tasty_monthly),
        exps[0],
    )
    roots = {
        id(exp): chain.root_symbol for chain in chains for exp in chain.expirations
    }
    show_root = len({roots[id(exp)] for exp in exps}) > 1
    for i, exp in enumerate(exps):
        root = f" [{roots[id(exp)]}]" if show_root else ""
        if rates:
            root += f": {rates[exp.expiration_date]['yield']:.2f}%"
        if exp is default:
            print(f"{i + 1}) {exp.expiration_date}{root} (default)")
        else:
            print(f"{i + 1}) {exp.expiration_date}{root}")
    choice = 0
    while choice not in range(1, len(exps) + 1):
        try:
            raw = input("Please choose an expiration: ")
            choice = int(raw)
        except ValueError:
            return default

    return exps[choice - 1]


def choose_futures_expiration(
    chain: NestedFutureOptionChain,
    dte: int | None,
    weeklies: bool,
) -> NestedFutureOptionChainExpiration:
    subchain = chain.option_chains[0]
    weeklies = weeklies or dte is not None
    if weeklies:
        exps = subchain.expirations
    else:
        exps = [e for e in subchain.expirations if e.expiration_type != "Weekly"]
    if dte is not None:
        return min(
            exps,
            key=lambda exp: abs(exp.days_to_expiration - dte),
        )
    exps.sort(key=lambda e: e.expiration_date)
    # find closest to 45 DTE
    default = min(exps, key=lambda e: abs(e.days_to_expiration - 45))
    for i, exp in enumerate(exps):
        if exp == default:
            print(f"{i + 1}) {exp.expiration_date} [{exp.underlying_symbol}] (default)")
        else:
            print(f"{i + 1}) {exp.expiration_date} [{exp.underlying_symbol}]")
    choice = 0
    while choice not in range(1, len(exps) + 1):
        try:
            raw = input("Please choose an expiration: ")
            choice = int(raw)
        except ValueError:
            return default

    return exps[choice - 1]


option = AsyncTyper(help="Buy, sell, and analyze options.", no_args_is_help=True)


async def _boxtrades_yields():
    async with httpx2.AsyncClient(timeout=10, follow_redirects=True) as client:
        response = await client.get("https://boxtrades.com/")
        response.raise_for_status()
    data = BeautifulSoup(response.text, "html.parser").select_one("#__NEXT_DATA__")
    props = json.loads(data.string)["props"]["pageProps"]  # type: ignore
    return {
        datetime.fromtimestamp(row["expiry"] / 1000, tz=UTC).date(): row
        for row in props["synthYields"]
        if row.get("yield") is not None
    }


@option.command(
    help="Buy or sell SPX box spreads with the given parameters.",
    context_settings={"ignore_unknown_options": True},
    no_args_is_help=True,
)
async def box(amount: Decimal):
    if not amount.is_finite() or amount == 0:
        print_error("Amount must be a nonzero finite number.")
        return
    with yaspin(color="green", text="Fetching options chain..."):
        sesh = await RenewableSession()
        chains, rates, data = await gather(
            NestedOptionChain.get(sesh, "SPX"),
            _boxtrades_yields(),
            get_market_data(sesh, "SPX", InstrumentType.INDEX),
        )
    console = Console()
    console.print(
        f"Estimated yields for {'invest' if amount > 0 else 'borrow'}ing {conditional_color(amount)}:"
    )
    exp = choose_expiration(chains, None, False, rates=rates)
    rate = Decimal(rates[exp.expiration_date]["yield"]) / 100
    strikes = sorted(exp.strikes, key=lambda s: s.strike_price)
    width = min(abs(b.strike_price - a.strike_price) for a, b in pairwise(strikes))
    payoff = width * 100
    cost_per_increment = round(payoff / (1 + rate * exp.days_to_expiration / 365), 2)
    quantity = abs(amount) // cost_per_increment
    total_width = quantity * width
    max_width_quantity = total_width // 1000
    remainder_width = total_width % 1000
    assert data.mark
    underlying_price = data.mark
    by_price = {s.strike_price: s for s in strikes}

    def centered_pair(box_width: Decimal):
        pairs = (
            (lower, by_price[lower.strike_price + box_width])
            for lower in strikes
            if lower.strike_price + box_width in by_price
        )
        return min(
            pairs,
            key=lambda pair: abs(
                (pair[0].strike_price + pair[1].strike_price) / 2 - underlying_price
            ),
            default=None,
        )

    max_pair = centered_pair(Decimal(1000)) if max_width_quantity else None
    other_pair = centered_pair(remainder_width) if remainder_width else None
    max_options, other_options = [], []
    if max_pair:
        max_options = [
            symbol for strike in max_pair for symbol in (strike.call, strike.put)
        ]
    if other_pair:
        other_options = [
            symbol for strike in other_pair for symbol in (strike.call, strike.put)
        ]
    is_long = amount > 0
    orders = []
    ticks = chains[0].tick_sizes
    fmt = lambda x: round_to_tick_size(x, ticks)
    max_legs, other_legs = [], []
    if max_pair:
        max_legs = [
            Leg(
                instrument_type=InstrumentType.EQUITY_OPTION,
                symbol=symbol,
                action=OrderAction.BUY_TO_OPEN
                if (i in (0, 3)) == is_long
                else OrderAction.SELL_TO_OPEN,
                quantity=max_width_quantity,
            )
            for i, symbol in enumerate(max_options)
        ]
        max_price = cost_per_increment * 10 / width
        max_price = fmt(-max_price if is_long else max_price)
        max_order = LimitOrder(legs=max_legs, price=max_price)
        orders.append(max_order)
    if other_pair:
        other_legs = [
            Leg(
                instrument_type=InstrumentType.EQUITY_OPTION,
                symbol=symbol,
                action=OrderAction.BUY_TO_OPEN
                if (i in (0, 3)) == is_long
                else OrderAction.SELL_TO_OPEN,
                quantity=1,
            )
            for i, symbol in enumerate(other_options)
        ]
        other_price = cost_per_increment * remainder_width / width / 100
        other_price = fmt(-other_price if is_long else other_price)
        other_order = LimitOrder(legs=other_legs, price=other_price)
        orders.append(other_order)
    # validate the orders
    acc = sesh.get_account()
    try:
        responses = await gather(
            *[acc.place_order(sesh, o, dry_run=True) for o in orders]
        )
    except* TastytradeError as e:
        for exc in e.exceptions:
            print_error(str(exc))
        sys.exit(1)

    table = Table(header_style="bold", title_style="bold", title="Order Review")
    table.add_column("Quantity", justify="center")
    table.add_column("Symbol", justify="center")
    table.add_column("Strike", justify="center")
    table.add_column("Type", justify="center")
    table.add_column("Expiration", justify="center")
    table.add_column("Price", justify="center")
    table.add_column("Fees", justify="center")
    fees = sum(
        res.fee_calculation.total_fees if res.fee_calculation else 0
        for res in responses
    )
    for i, leg in enumerate(max_legs):
        table.add_row(
            f"{leg.multiplier:+}",
            leg.symbol,
            f"${max_pair[i // 2].strike_price}",  # type: ignore
            "CALL" if i % 2 == 0 else "PUT",
            f"{exp.expiration_date}" if i == 0 else "-",
            conditional_color(fmt(max_price), round=False) if i == 0 else "-",  # type: ignore
            conditional_color(fees) if i == 0 else "-",  # type: ignore
        )
    if max_pair and other_pair:
        table.add_section()
    for i, leg in enumerate(other_legs):
        table.add_row(
            f"{leg.multiplier:+}",
            leg.symbol,
            f"${other_pair[i // 2].strike_price}",  # type: ignore
            "CALL" if i % 2 == 0 else "PUT",
            f"{exp.expiration_date}" if i == 0 else "-",
            conditional_color(fmt(other_price), round=False) if i == 0 else "-",  # type: ignore
            "-",
        )
    console.print(table)

    for res in responses:
        for warning in res.warnings or []:
            print_warning(warning.message)
    if get_confirmation("Send order(s)? Y/n "):
        await gather(*[acc.place_order(sesh, o, dry_run=False) for o in orders])


@option.command(
    help="Buy or sell calls with the given parameters.",
    context_settings={"ignore_unknown_options": True},
    no_args_is_help=True,
)
async def call(
    symbol: str,
    quantity: int,
    strike: Annotated[
        Decimal | None,
        Option(
            "--strike",
            "-s",
            help="The chosen strike for the option.",
        ),
    ] = None,
    width: Annotated[
        int | None,
        Option(
            "--width", "-w", help="Turns the order into a spread with the given width."
        ),
    ] = None,
    gtc: Annotated[
        bool, Option("--gtc", help="Place a GTC order instead of a day order.")
    ] = False,
    delta: Annotated[
        int | None, Option("--delta", "-d", help="The chosen delta for the option.")
    ] = None,
    weeklies: Annotated[
        bool, Option("--weeklies", help="Show all expirations, not just monthlies.")
    ] = False,
    dte: Annotated[
        int | None, Option("--dte", help="Days to expiration for the option.")
    ] = None,
):
    if strike is not None and delta is not None:
        print_error("Must specify either delta or strike, but not both.")
        return
    elif not strike and not delta:
        print_error("Please specify either delta or strike for the option.")
        return
    elif delta is not None and abs(delta) > 99:
        print_error("Delta value is too high, -99 <= delta <= 99")
        return

    sesh = await RenewableSession()
    if dte is None:
        dte = sesh.config.getint("option", "default-dte", fallback=None)
    symbol = symbol.upper()
    is_future = symbol[0] == "/"
    if is_future:  # futures options
        chain = await NestedFutureOptionChain.get(sesh, symbol)
        subchain = choose_futures_expiration(chain, dte, weeklies)
        ticks = subchain.tick_sizes
    else:
        chains = await NestedOptionChain.get(sesh, symbol)
        subchain = choose_expiration(chains, dte, weeklies)
        ticks = chains[0].tick_sizes
    fmt = lambda x: round_to_tick_size(x, ticks)

    dxfeeds = [s.call_streamer_symbol for s in subchain.strikes]
    greeks_dict: dict[str, Greeks] = {}

    if not strike:
        with yaspin(color="green", text="Fetching greeks..."):
            async with DXLinkStreamer(sesh) as streamer:
                await streamer.subscribe(Greeks, dxfeeds)
                async for greek in streamer.listen(Greeks):
                    greeks_dict[greek.event_symbol] = greek
                    if len(greeks_dict) == len(dxfeeds):
                        break
        greeks = list(greeks_dict.values())
        selected = min(greeks, key=lambda g: abs(g.delta * 100 - Decimal(delta or 0)))
        # set strike with the closest delta
        strike = next(
            s.strike_price
            for s in subchain.strikes
            if s.call_streamer_symbol == selected.event_symbol
        )

    strike_symbol = next(s.call for s in subchain.strikes if s.strike_price == strike)
    if width:
        try:
            spread_strike = next(
                s for s in subchain.strikes if s.strike_price == strike + width
            )
        except StopIteration:
            print_error(f"Unable to locate option at strike {strike + width}!")
            return
        dxfeeds = [strike_symbol, spread_strike.call]
        data = await get_market_data_by_type(
            sesh,
            options=dxfeeds if not is_future else None,
            future_options=dxfeeds if is_future else None,
        )
        data_dict = {d.symbol: d for d in data}
        bid = data_dict[strike_symbol].bid - data_dict[spread_strike.call].ask  # type: ignore
        ask = data_dict[strike_symbol].ask - data_dict[spread_strike.call].bid  # type: ignore
    else:
        data = (
            await get_market_data_by_type(
                sesh,
                future_options=[strike_symbol] if is_future else None,
                options=[strike_symbol] if not is_future else None,
            )
        )[0]
        bid = data.bid or 0
        ask = data.ask or 0
    mid = fmt((bid + ask) / Decimal(2))
    console = Console()
    if width:
        table = Table(
            show_header=True,
            header_style="bold",
            title_style="bold",
            title=f"Quote for {symbol} call spread {subchain.expiration_date}",
        )
    else:
        table = Table(
            show_header=True,
            header_style="bold",
            title_style="bold",
            title=f"Quote for {symbol} {strike}C {subchain.expiration_date}",
        )
    table.add_column("Bid", style="green", justify="center")
    table.add_column("Mid", justify="center")
    table.add_column("Ask", style="red", justify="center")
    table.add_row(f"{fmt(bid)}", f"{fmt(mid)}", f"{fmt(ask)}")
    console.print(table)

    price = input("Please enter a limit price per quantity (default mid): ")
    price = mid if not price else Decimal(price)

    short_symbol = next(s.call for s in subchain.strikes if s.strike_price == strike)
    cls = FutureOption if is_future else TastytradeOption
    if width:
        res = list(
            await gather(
                *[cls.get(sesh, s) for s in [short_symbol, spread_strike.call]]  # type: ignore
            )
        )
        res.sort(key=lambda x: x.strike_price)
        legs = [
            res[0].build_leg(
                Decimal(abs(quantity)),
                OrderAction.SELL_TO_OPEN if quantity < 0 else OrderAction.BUY_TO_OPEN,
            ),
            res[1].build_leg(
                Decimal(abs(quantity)),
                OrderAction.BUY_TO_OPEN if quantity < 0 else OrderAction.SELL_TO_OPEN,
            ),
        ]
    else:
        call = await cls.get(sesh, short_symbol)
        legs = [
            call.build_leg(
                Decimal(abs(quantity)),
                OrderAction.SELL_TO_OPEN if quantity < 0 else OrderAction.BUY_TO_OPEN,
            )
        ]
    m = 1 if quantity < 0 else -1
    order = LimitOrder(
        time_in_force=OrderTimeInForce.GTC if gtc else OrderTimeInForce.DAY,
        legs=legs,
        price=fmt(price * m),
    )
    acc = sesh.get_account()
    try:
        data = await acc.place_order(sesh, order, dry_run=True)
    except TastytradeError as e:
        print_error(str(e))
        return

    nl = (await acc.get_balances(sesh)).net_liquidating_value
    bp = data.buying_power_effect.change_in_buying_power
    percent = abs(bp) / nl * Decimal(100)
    fees = data.fee_calculation.total_fees if data.fee_calculation else ZERO

    table = Table(
        show_header=True,
        header_style="bold",
        title_style="bold",
        title="Order Review",
    )
    table.add_column("Quantity", justify="center")
    table.add_column("Symbol", justify="center")
    table.add_column("Strike", justify="center")
    table.add_column("Type", justify="center")
    table.add_column("Expiration", justify="center")
    table.add_column("Price", justify="center")
    table.add_column("BP", justify="center")
    table.add_column("BP %", justify="center")
    table.add_column("Fees", justify="center")
    table.add_row(
        f"{quantity:+}",
        symbol,
        f"${fmt(strike)}",
        "CALL",
        f"{subchain.expiration_date}",
        conditional_color(fmt(price), round=False),
        conditional_color(bp),
        f"{percent:.2f}%",
        conditional_color(fees),
    )
    if width:
        table.add_row(
            f"{-quantity:+}",
            symbol,
            f"${fmt(spread_strike.strike_price)}",  # type: ignore
            "CALL",
            f"{subchain.expiration_date}",
            "-",
            "-",
            "-",
            "-",
        )
    console.print(table)

    if data.warnings:
        for warning in data.warnings:
            print_warning(warning.message)
    warn_percent = sesh.config.getfloat(
        "portfolio", "bp-max-percent-per-position", fallback=None
    )
    if warn_percent and percent > warn_percent:
        print_warning(
            f"Buying power usage is above per-position target of {warn_percent}%!"
        )
    if get_confirmation("Send order? Y/n "):
        await acc.place_order(sesh, order, dry_run=False)


@option.command(
    help="Buy or sell puts with the given parameters.",
    context_settings={"ignore_unknown_options": True},
    no_args_is_help=True,
)
async def put(
    symbol: str,
    quantity: int,
    strike: Annotated[
        Decimal | None,
        Option(
            "--strike",
            "-s",
            help="The chosen strike for the option.",
        ),
    ] = None,
    width: Annotated[
        int | None,
        Option(
            "--width", "-w", help="Turns the order into a spread with the given width."
        ),
    ] = None,
    gtc: Annotated[
        bool, Option("--gtc", help="Place a GTC order instead of a day order.")
    ] = False,
    delta: Annotated[
        int | None, Option("--delta", "-d", help="The chosen delta for the option.")
    ] = None,
    weeklies: Annotated[
        bool, Option("--weeklies", help="Show all expirations, not just monthlies.")
    ] = False,
    dte: Annotated[
        int | None, Option("--dte", help="Days to expiration for the option.")
    ] = None,
):
    if strike is not None and delta is not None:
        print_error("Must specify either delta or strike, but not both.")
        return
    elif not strike and not delta:
        print_error("Please specify either delta or strike for the option.")
        return
    elif delta is not None and abs(delta) > 99:
        print_error("Delta value is too high, -99 <= delta <= 99")
        return

    sesh = await RenewableSession()
    if dte is None:
        dte = sesh.config.getint("option", "default-dte", fallback=None)
    symbol = symbol.upper()
    is_future = symbol[0] == "/"
    if is_future:  # futures options
        chain = await NestedFutureOptionChain.get(sesh, symbol)
        subchain = choose_futures_expiration(chain, dte, weeklies)
        ticks = subchain.tick_sizes
    else:
        chains = await NestedOptionChain.get(sesh, symbol)
        subchain = choose_expiration(chains, dte, weeklies)
        ticks = chains[0].tick_sizes
    fmt = lambda x: round_to_tick_size(x, ticks)

    dxfeeds = [s.put_streamer_symbol for s in subchain.strikes]
    greeks_dict: dict[str, Greeks] = {}

    if not strike:
        with yaspin(color="green", text="Fetching greeks..."):
            async with DXLinkStreamer(sesh) as streamer:
                await streamer.subscribe(Greeks, dxfeeds)
                async for greek in streamer.listen(Greeks):
                    greeks_dict[greek.event_symbol] = greek
                    if len(greeks_dict) == len(dxfeeds):
                        break
        greeks = list(greeks_dict.values())
        selected = min(greeks, key=lambda g: abs(g.delta * 100 + Decimal(delta or 0)))
        # set strike with the closest delta
        strike = next(
            s.strike_price
            for s in subchain.strikes
            if s.put_streamer_symbol == selected.event_symbol
        )

    strike_symbol = next(s.put for s in subchain.strikes if s.strike_price == strike)
    if width:
        try:
            spread_strike = next(
                s for s in subchain.strikes if s.strike_price == strike - width
            )
        except StopIteration:
            print_error(f"Unable to locate option at strike {strike - width}!")
            return
        dxfeeds = [strike_symbol, spread_strike.put]
        data = await get_market_data_by_type(
            sesh,
            options=dxfeeds if not is_future else None,
            future_options=dxfeeds if is_future else None,
        )
        data_dict = {d.symbol: d for d in data}
        bid = data_dict[strike_symbol].bid - data_dict[spread_strike.call].ask  # type: ignore
        ask = data_dict[strike_symbol].ask - data_dict[spread_strike.call].bid  # type: ignore
    else:
        data = (
            await get_market_data_by_type(
                sesh,
                future_options=[strike_symbol] if is_future else None,
                options=[strike_symbol] if not is_future else None,
            )
        )[0]
        bid = data.bid or 0
        ask = data.ask or 0
    mid = fmt((bid + ask) / Decimal(2))
    console = Console()
    if width:
        table = Table(
            show_header=True,
            header_style="bold",
            title_style="bold",
            title=f"Quote for {symbol} put spread {subchain.expiration_date}",
        )
    else:
        table = Table(
            show_header=True,
            header_style="bold",
            title_style="bold",
            title=f"Quote for {symbol} {strike}P {subchain.expiration_date}",
        )
    table.add_column("Bid", style="green", justify="center")
    table.add_column("Mid", justify="center")
    table.add_column("Ask", style="red", justify="center")
    table.add_row(f"{fmt(bid)}", f"{fmt(mid)}", f"{fmt(ask)}")
    console.print(table)

    price = input("Please enter a limit price per quantity (default mid): ")
    price = mid if not price else Decimal(price)

    short_symbol = next(s.put for s in subchain.strikes if s.strike_price == strike)
    cls = FutureOption if is_future else TastytradeOption
    if width:
        res = list(
            await gather(*[cls.get(sesh, s) for s in [short_symbol, spread_strike.put]])  # type: ignore
        )
        res.sort(key=lambda x: x.strike_price, reverse=True)
        legs = [
            res[0].build_leg(
                Decimal(abs(quantity)),
                OrderAction.SELL_TO_OPEN if quantity < 0 else OrderAction.BUY_TO_OPEN,
            ),
            res[1].build_leg(
                Decimal(abs(quantity)),
                OrderAction.BUY_TO_OPEN if quantity < 0 else OrderAction.SELL_TO_OPEN,
            ),
        ]
    else:
        put = await cls.get(sesh, short_symbol)
        legs = [
            put.build_leg(
                Decimal(abs(quantity)),
                OrderAction.SELL_TO_OPEN if quantity < 0 else OrderAction.BUY_TO_OPEN,
            )
        ]
    m = 1 if quantity < 0 else -1
    order = LimitOrder(
        time_in_force=OrderTimeInForce.GTC if gtc else OrderTimeInForce.DAY,
        legs=legs,
        price=fmt(price * m),
    )
    acc = sesh.get_account()

    try:
        data = await acc.place_order(sesh, order, dry_run=True)
    except TastytradeError as e:
        print_error(str(e))
        return

    nl = (await acc.get_balances(sesh)).net_liquidating_value
    bp = data.buying_power_effect.change_in_buying_power
    percent = abs(bp) / nl * Decimal(100)
    fees = data.fee_calculation.total_fees if data.fee_calculation else ZERO

    table = Table(
        show_header=True,
        header_style="bold",
        title_style="bold",
        title="Order Review",
    )
    table.add_column("Quantity", justify="center")
    table.add_column("Symbol", justify="center")
    table.add_column("Strike", justify="center")
    table.add_column("Type", justify="center")
    table.add_column("Expiration", justify="center")
    table.add_column("Price", justify="center")
    table.add_column("BP", justify="center")
    table.add_column("BP %", justify="center")
    table.add_column("Fees", justify="center")
    table.add_row(
        f"{quantity:+}",
        symbol,
        f"${fmt(strike)}",
        "PUT",
        f"{subchain.expiration_date}",
        conditional_color(fmt(price), round=False),
        conditional_color(bp),
        f"{percent:.2f}%",
        conditional_color(fees),
    )
    if width:
        table.add_row(
            f"{-quantity:+}",
            symbol,
            f"${fmt(spread_strike.strike_price)}",  # type: ignore
            "PUT",
            f"{subchain.expiration_date}",
            "-",
            "-",
            "-",
            "-",
        )
    console.print(table)

    if data.warnings:
        for warning in data.warnings:
            print_warning(warning.message)
    warn_percent = sesh.config.getfloat(
        "portfolio", "bp-max-percent-per-position", fallback=None
    )
    if warn_percent and percent > warn_percent:
        print_warning(
            f"Buying power usage is above per-position target of {warn_percent}%!"
        )
    if get_confirmation("Send order? Y/n "):
        await acc.place_order(sesh, order, dry_run=False)


@option.command(
    help="Buy or sell strangles with the given parameters.",
    context_settings={"ignore_unknown_options": True},
    no_args_is_help=True,
)
async def strangle(
    symbol: str,
    quantity: int,
    call: Annotated[
        Decimal | None,
        Option(
            "--call",
            "-c",
            help="The chosen strike for the call option.",
        ),
    ] = None,
    put: Annotated[
        Decimal | None,
        Option(
            "--put",
            "-p",
            help="The chosen strike for the put option.",
        ),
    ] = None,
    width: Annotated[
        int | None,
        Option(
            "--width",
            "-w",
            help="Turns the order into an iron condor with the given width.",
        ),
    ] = None,
    gtc: Annotated[
        bool, Option("--gtc", help="Place a GTC order instead of a day order.")
    ] = False,
    delta: Annotated[
        int | None, Option("--delta", "-d", help="The chosen delta for both options.")
    ] = None,
    weeklies: Annotated[
        bool, Option("--weeklies", help="Show all expirations, not just monthlies.")
    ] = False,
    dte: Annotated[
        int | None, Option("--dte", help="Days to expiration for the strangle.")
    ] = None,
):
    if (call is not None or put is not None) and delta is not None:
        print_error("Must specify either delta or strike, but not both.")
        return
    elif delta is None and (call is None or put is None):
        print_error("Please specify either delta, or strikes for both options.")
        return
    elif delta is not None and abs(delta) > 99:
        print_error("Delta value is too high, -99 <= delta <= 99")
        return

    sesh = await RenewableSession()
    if dte is None:
        dte = sesh.config.getint("option", "default-dte", fallback=None)
    symbol = symbol.upper()
    is_future = symbol[0] == "/"
    if is_future:  # futures options
        chains = await NestedFutureOptionChain.get(sesh, symbol)
        subchain = choose_futures_expiration(chains, dte, weeklies)
        ticks = subchain.tick_sizes
    else:
        chains = await NestedOptionChain.get(sesh, symbol)
        subchain = choose_expiration(chains, dte, weeklies)
        ticks = chains[0].tick_sizes
    fmt = lambda x: round_to_tick_size(x, ticks)

    put_dxf = [s.put_streamer_symbol for s in subchain.strikes]
    call_dxf = [s.call_streamer_symbol for s in subchain.strikes]
    dxfeeds = put_dxf + call_dxf
    greeks_dict: dict[str, Greeks] = {}

    if delta is not None:
        with yaspin(color="green", text="Fetching greeks..."):
            async with DXLinkStreamer(sesh) as streamer:
                await streamer.subscribe(Greeks, dxfeeds)
                async for greek in streamer.listen(Greeks):
                    greeks_dict[greek.event_symbol] = greek
                    if len(greeks_dict) == len(dxfeeds):
                        break
        put_greeks = [v for v in greeks_dict.values() if v.event_symbol in put_dxf]
        call_greeks = [v for v in greeks_dict.values() if v.event_symbol in call_dxf]

        selected_put = min(
            put_greeks, key=lambda g: abs(g.delta * 100 + Decimal(delta))
        )
        selected_call = min(
            call_greeks, key=lambda g: abs(g.delta * 100 - Decimal(delta))
        )
        # set strike with the closest delta
        put_strike = next(
            s
            for s in subchain.strikes
            if s.put_streamer_symbol == selected_put.event_symbol
        )
        call_strike = next(
            s
            for s in subchain.strikes
            if s.call_streamer_symbol == selected_call.event_symbol
        )
    else:
        put_strike = next(s for s in subchain.strikes if s.strike_price == put)
        call_strike = next(s for s in subchain.strikes if s.strike_price == call)

    if width:
        try:
            put_spread_strike = next(
                s
                for s in subchain.strikes
                if s.strike_price == put_strike.strike_price - width
            )
        except StopIteration:
            print_error(
                f"Unable to locate option at strike {put_strike.strike_price - width}!"
            )
            return
        try:
            call_spread_strike = next(
                s
                for s in subchain.strikes
                if s.strike_price == call_strike.strike_price + width
            )
        except StopIteration:
            print_error(
                f"Unable to locate option at strike {call_strike.strike_price + width}!"
            )
            return

        dxfeeds = [
            call_strike.call,
            put_strike.put,
            put_spread_strike.put,
            call_spread_strike.call,
        ]
        data = await get_market_data_by_type(
            sesh,
            options=dxfeeds if not is_future else None,
            future_options=dxfeeds if is_future else None,
        )
        data_dict = {d.symbol: d for d in data}
        bid = (
            data_dict[call_strike.call].bid  # type: ignore
            + data_dict[put_strike.put].bid
            - data_dict[put_spread_strike.put].ask
            - data_dict[call_spread_strike.call].ask
        )
        ask = (
            data_dict[call_strike.call].ask  # type: ignore
            + data_dict[put_strike.put].ask
            - data_dict[put_spread_strike.put].bid
            - data_dict[call_spread_strike.call].bid
        )
    else:
        dxfeeds = [put_strike.put, call_strike.call]
        data = await get_market_data_by_type(
            sesh,
            options=dxfeeds if not is_future else None,
            future_options=dxfeeds if is_future else None,
        )
        data_dict = {d.symbol: d for d in data}
        bid = sum([q.bid or 0 for q in data_dict.values()])
        ask = sum([q.ask or 0 for q in data_dict.values()])
    mid = fmt((bid + ask) / Decimal(2))
    console = Console()
    if width:
        table = Table(
            show_header=True,
            header_style="bold",
            title_style="bold",
            title=f"Quote for {symbol} iron condor {subchain.expiration_date}",
        )
    else:
        table = Table(
            show_header=True,
            header_style="bold",
            title_style="bold",
            title=f"Quote for {symbol} {put_strike.strike_price}/{call_strike.strike_price} strangle {subchain.expiration_date}",
        )
    table.add_column("Bid", style="green", justify="center")
    table.add_column("Mid", justify="center")
    table.add_column("Ask", style="red", justify="center")
    table.add_row(f"{fmt(bid)}", f"{fmt(mid)}", f"{fmt(ask)}")
    console.print(table)

    price = input("Please enter a limit price per quantity (default mid): ")
    price = mid if not price else Decimal(price)

    tt_symbols = [put_strike.put, call_strike.call]
    if width:
        tt_symbols += [put_spread_strike.put, call_spread_strike.call]  # type: ignore
    cls = FutureOption if is_future else TastytradeOption
    options = list(await gather(*[cls.get(sesh, s) for s in tt_symbols]))
    options.sort(key=lambda o: o.strike_price)
    q = Decimal(quantity)
    if width:
        legs = [
            options[0].build_leg(
                abs(q),
                OrderAction.BUY_TO_OPEN if quantity < 0 else OrderAction.SELL_TO_OPEN,
            ),
            options[1].build_leg(
                abs(q),
                OrderAction.SELL_TO_OPEN if quantity < 0 else OrderAction.BUY_TO_OPEN,
            ),
            options[2].build_leg(
                abs(q),
                OrderAction.SELL_TO_OPEN if quantity < 0 else OrderAction.BUY_TO_OPEN,
            ),
            options[3].build_leg(
                abs(q),
                OrderAction.BUY_TO_OPEN if quantity < 0 else OrderAction.SELL_TO_OPEN,
            ),
        ]
    else:
        legs = [
            options[0].build_leg(
                abs(q),
                OrderAction.SELL_TO_OPEN if quantity < 0 else OrderAction.BUY_TO_OPEN,
            ),
            options[1].build_leg(
                abs(q),
                OrderAction.SELL_TO_OPEN if quantity < 0 else OrderAction.BUY_TO_OPEN,
            ),
        ]
    m = 1 if quantity < 0 else -1
    order = LimitOrder(
        time_in_force=OrderTimeInForce.GTC if gtc else OrderTimeInForce.DAY,
        legs=legs,
        price=price * m,
    )
    acc = sesh.get_account()

    try:
        data = await acc.place_order(sesh, order, dry_run=True)
    except TastytradeError as e:
        print_error(str(e))
        return

    nl = (await acc.get_balances(sesh)).net_liquidating_value
    bp = data.buying_power_effect.change_in_buying_power
    percent = abs(bp) / nl * Decimal(100)
    fees = data.fee_calculation.total_fees if data.fee_calculation else ZERO

    table = Table(header_style="bold", title_style="bold", title="Order Review")
    table.add_column("Quantity", justify="center")
    table.add_column("Symbol", justify="center")
    table.add_column("Strike", justify="center")
    table.add_column("Type", justify="center")
    table.add_column("Expiration", justify="center")
    table.add_column("Price", justify="center")
    table.add_column("BP", justify="center")
    table.add_column("BP %", justify="center")
    table.add_column("Fees", justify="center")
    table.add_row(
        f"{quantity:+}",
        symbol,
        f"${fmt(put_strike.strike_price)}",
        "PUT",
        f"{subchain.expiration_date}",
        conditional_color(fmt(price), round=False),
        conditional_color(bp),
        f"{percent:.2f}%",
        conditional_color(fees),
    )
    table.add_row(
        f"{quantity:+}",
        symbol,
        f"${fmt(call_strike.strike_price)}",
        "CALL",
        f"{subchain.expiration_date}",
        "-",
        "-",
        "-",
        "-",
    )
    if width:
        table.add_row(
            f"{-quantity:+}",
            symbol,
            f"${fmt(put_spread_strike.strike_price)}",  # type: ignore
            "PUT",
            f"{subchain.expiration_date}",
            "-",
            "-",
            "-",
            "-",
        )
        table.add_row(
            f"{-quantity:+}",
            symbol,
            f"${fmt(call_spread_strike.strike_price)}",  # type: ignore
            "CALL",
            f"{subchain.expiration_date}",
            "-",
            "-",
            "-",
            "-",
        )
    console.print(table)

    if data.warnings:
        for warning in data.warnings:
            print_warning(warning.message)
    warn_percent = sesh.config.getfloat(
        "portfolio", "bp-max-percent-per-position", fallback=None
    )
    if warn_percent and percent > warn_percent:
        print_warning(
            f"Buying power usage is above per-position target of {warn_percent}%!"
        )
    if get_confirmation("Send order? Y/n "):
        await acc.place_order(sesh, order, dry_run=False)


@option.command(help="Fetch and display an options chain.", no_args_is_help=True)
async def chain(
    symbol: str,
    strikes: Annotated[
        int | None, Option("--strikes", "-s", help="The number of strikes to fetch.")
    ] = None,
    weeklies: Annotated[
        bool, Option("--weeklies", help="Show all expirations, not just monthlies.")
    ] = False,
    dte: Annotated[
        int | None, Option("--dte", help="Days to expiration for the chain.")
    ] = None,
):
    sesh = await RenewableSession()
    symbol = symbol.upper()

    if dte is None:
        dte = sesh.config.getint("option", "default-dte", fallback=None)
    if strikes is None:
        strikes = sesh.config.getint("option", "strike-count", fallback=16)
    is_future = symbol[0] == "/"
    if is_future:  # futures options
        chain = await NestedFutureOptionChain.get(sesh, symbol)
        subchain = choose_futures_expiration(chain, dte, weeklies)
        ticks = subchain.tick_sizes
    else:
        chains = await NestedOptionChain.get(sesh, symbol)
        subchain = choose_expiration(chains, dte, weeklies)
        ticks = chains[0].tick_sizes
    fmt = lambda x: round_to_tick_size(x, ticks)

    console = Console()
    table = Table(
        show_header=True,
        header_style="bold",
        title_style="bold",
        title=f"Options chain for {symbol} expiring {subchain.expiration_date}",
    )

    show_delta = sesh.config.getboolean("option.chain", "show-delta", fallback=True)
    show_theta = sesh.config.getboolean("option.chain", "show-theta", fallback=False)
    show_oi = sesh.config.getboolean(
        "option.chain", "show-open-interest", fallback=False
    )
    show_volume = sesh.config.getboolean("option.chain", "show-volume", fallback=False)
    if show_volume:
        table.add_column("Volume", justify="right")
    if show_oi:
        table.add_column("Open Int", justify="right")
    if show_theta:
        table.add_column("Call \u03b8", justify="center")
    if show_delta:
        table.add_column("Call \u0394", justify="center")
    table.add_column("Bid", style="green", justify="right")
    table.add_column("Ask", style="red", justify="right")
    table.add_column("Strike", justify="center")
    table.add_column("Bid", style="green", justify="right")
    table.add_column("Ask", style="red", justify="right")
    if show_delta:
        table.add_column("Put \u0394", justify="center")
    if show_theta:
        table.add_column("Put \u03b8", justify="center")
    if show_oi:
        table.add_column("Open Int", justify="right")
    if show_volume:
        table.add_column("Volume", justify="right")

    if is_future:  # futures options
        future = await Future.get(sesh, subchain.underlying_symbol)  # type: ignore
        mark = (await get_market_data_by_type(sesh, futures=[future.symbol]))[
            0
        ].last or ZERO
    else:
        equity = await Equity.get(sesh, symbol)
        mark = (
            await get_market_data_by_type(
                sesh,
                equities=[equity.symbol]
                if equity.instrument_type == InstrumentType.EQUITY
                else None,
                indices=[equity.symbol]
                if equity.instrument_type == InstrumentType.INDEX
                else None,
            )
        )[0].last or ZERO

    subchain.strikes.sort(key=lambda s: s.strike_price)
    mid_index = 0
    if strikes < len(subchain.strikes):
        while subchain.strikes[mid_index].strike_price < mark:
            mid_index += 1
        half = strikes // 2
        all_strikes = subchain.strikes[mid_index - half : mid_index + half]
    else:
        all_strikes = subchain.strikes
    mid_index = 0
    while all_strikes[mid_index].strike_price < mark:
        mid_index += 1
    dxfeeds = [s.call_streamer_symbol for s in all_strikes] + [
        s.put_streamer_symbol for s in all_strikes
    ]

    with yaspin(color="green", text="Fetching quotes..."):
        async with DXLinkStreamer(sesh) as streamer:
            async with create_task_group() as tg:
                _greeks = tg.start_soon(listen_events, dxfeeds, Greeks, streamer)
                _quotes = tg.start_soon(listen_events, dxfeeds, Quote, streamer)
                if show_oi:
                    _summaries = tg.start_soon(
                        listen_events, dxfeeds, Summary, streamer
                    )
                if show_volume:
                    _trades = tg.start_soon(listen_events, dxfeeds, Trade, streamer)
            greeks_dict = _greeks.return_value  # type: ignore
            quote_dict = _quotes.return_value  # type: ignore
            summary_dict = _summaries.return_value if show_oi else {}  # type: ignore
            trade_dict = _trades.return_value if show_volume else {}  # type: ignore

    for i, strike in enumerate(all_strikes):
        put = quote_dict[strike.put_streamer_symbol]
        call = quote_dict[strike.call_streamer_symbol]
        row = [
            f"{fmt(call.bid_price)}" if call else "",
            f"{fmt(call.ask_price)}" if call else "",
            f"{fmt(strike.strike_price)}",
            f"{fmt(put.bid_price)}" if put else "",
            f"{fmt(put.ask_price)}" if put else "",
        ]
        prepend = []
        put_greek = greeks_dict[strike.put_streamer_symbol]
        call_greek = greeks_dict[strike.call_streamer_symbol]
        if show_delta:
            prepend.append(f"{int(call_greek.delta * 100):g}" if call_greek else "")
            row.append(f"{int(put_greek.delta * 100):g}" if put_greek else "")
        if show_theta:
            prepend.append(f"{abs(call_greek.theta):.2f}" if call_greek else "")
            row.append(f"{abs(put_greek.theta):.2f}" if put_greek else "")
        if show_oi:
            call_summary = summary_dict[strike.call_streamer_symbol]  # type: ignore
            put_summary = summary_dict[strike.put_streamer_symbol]  # type: ignore
            prepend.append(f"{call_summary.open_interest}" if call_summary else "")
            row.append(f"{put_summary.open_interest}" if put_summary else "")
        if show_volume:
            call_trade = trade_dict[strike.call_streamer_symbol]  # type: ignore
            put_trade = trade_dict[strike.put_streamer_symbol]  # type: ignore
            prepend.append(
                f"{volfmt(call_trade.day_volume or 0)}" if call_trade else ""  # type: ignore
            )
            row.append(f"{volfmt(put_trade.day_volume or 0)}" if put_trade else "")  # type: ignore

        prepend.reverse()
        table.add_row(*(prepend + row), end_section=(i == mid_index - 1))

    console.print(table)
