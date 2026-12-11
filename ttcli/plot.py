import math
import os
import shutil
import tempfile
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, time, timedelta
from enum import Enum
from itertools import batched, pairwise
from typing import Annotated

from anyio import Event, create_task_group, gather, move_on_after
from pygnuplot.gnuplot import Gnuplot
from tastytrade import DXLinkStreamer
from tastytrade.dxfeed import Candle, Greeks, Summary, Trade
from tastytrade.instruments import (
    Cryptocurrency,
    Future,
    FutureProduct,
    NestedOptionChain,
)
from tastytrade.metrics import get_market_metrics, get_risk_free_rate
from tastytrade.streamer import U
from tastytrade.utils import NYSE, TZ, now_in_new_york
from typer import Option
from yaspin import yaspin

from ttcli.gamma import GammaOption, exposure_by_strike, gamma_profile
from ttcli.option import choose_expiration
from ttcli.utils import (
    AsyncTyper,
    RenewableSession,
    get_confirmation,
    print_error,
    print_warning,
)

plot = AsyncTyper(help="Plot candle charts and gamma exposure.", no_args_is_help=True)
fmt = "%Y-%m-%d %H:%M:%S"


async def listen_gamma_events(
    symbols: list[str],
    event_class: type[U],
    streamer: DXLinkStreamer,
    on_event: Callable[[str], None],
    on_subscribe: Callable[[int], None],
) -> dict[str, U]:
    events: dict[str, U] = {}
    expected = set(symbols)
    complete = Event()

    async def collect() -> None:
        async for event in streamer.listen(event_class):
            if event.event_symbol in expected:
                if event.event_symbol not in events:
                    on_event(event.event_symbol)
                events[event.event_symbol] = event
                if len(events) == len(expected):
                    complete.set()
                    return

    async with create_task_group() as tasks:
        tasks.start_soon(collect)
        for batch in batched(symbols, 1000):
            await streamer.subscribe(event_class, batch, refresh_interval=10)
            on_subscribe(len(batch))
        with move_on_after(10):
            await complete.wait()
        tasks.cancel_scope.cancel()
    return events


class CandleType(str, Enum):
    MINUTE = "1m"
    FIVE_MINUTES = "5m"
    TEN_MINUTES = "10m"
    FIFTEEN_MINUTES = "15m"
    HALF_HOUR = "30m"
    HOUR = "1h"
    DAY = "1d"
    MONTH = "1mo"
    YEAR = "1y"


def get_start_time(width: CandleType) -> datetime:
    now = now_in_new_york()
    today = now.date()
    end = today if now.time() > time(9, 30) else today - timedelta(days=1)
    if width == CandleType.DAY:
        valid_days = NYSE.valid_days(today - timedelta(days=30), end).to_pydatetime()  # type: ignore
        start_day = valid_days[0].date()
    elif width == CandleType.MONTH:
        valid_days = NYSE.valid_days(today - timedelta(days=365), end).to_pydatetime()  # type: ignore
        start_day = valid_days[0].date()
    elif width == CandleType.YEAR:
        valid_days = NYSE.valid_days(today - timedelta(days=3650), end).to_pydatetime()  # type: ignore
        start_day = valid_days[0].date()
    else:
        valid_days = NYSE.valid_days(today - timedelta(days=5), end).to_pydatetime()  # type: ignore
        start_day = valid_days[-1].date()
    return datetime.combine(start_day, time(9, 30), TZ)


def gnuplot(sesh: RenewableSession, symbol: str, candles: list[str]) -> None:
    if not shutil.which("gnuplot"):
        print_error(
            "Please install gnuplot on your system to use the plot module: "
            "[link=http://www.gnuplot.info]http://www.gnuplot.info[/link]"
        )
        return
    gnu = Gnuplot()
    tmp = tempfile.NamedTemporaryFile(delete=False)
    with open(tmp.name, "w") as f:
        f.write("\n".join(candles))
    first = candles[0].split(",")[0]
    last = candles[-1].split(",")[0]
    first_dt = datetime.strptime(first, fmt)
    last_dt = datetime.strptime(last, fmt)
    total_time = last_dt - first_dt
    intervals = [
        (60, "1 minute"),
        (300, "5 minutes"),
        (900, "15 minutes"),
        (1800, "30 minutes"),
        (3600, "1 hour"),
        (10800, "3 hours"),
        (21600, "6 hours"),
        (43200, "12 hours"),
        (86400, "1 day"),
        (2 * 86400, "2 days"),
        (7 * 86400, "1 week"),
        (14 * 86400, "2 weeks"),
        (30 * 86400, "1 month"),
        (90 * 86400, "3 months"),
        (180 * 86400, "6 months"),
        (365 * 86400, "1 year"),
        (2 * 365 * 86400, "2 years"),
        (5 * 365 * 86400, "5 years"),
        (10 * 365 * 86400, "10 years"),
    ]
    target = total_time.total_seconds() / 5
    tick_interval = next(
        (interval for seconds, interval in intervals if seconds >= target),
        "10 years",
    )
    tick_format = "%H:%M" if total_time <= timedelta(days=1) else "%Y-%m-%d"
    boxwidth = int(total_time.total_seconds() / len(candles) * 0.5)
    padding = timedelta(seconds=boxwidth)
    first_padded = (first_dt - padding).strftime(fmt)
    last_padded = (last_dt + padding).strftime(fmt)
    font = sesh.config.get("plot", "font", fallback="Courier New")
    font_size = sesh.config.getint("plot", "font-size", fallback=11)
    gnu.set(
        terminal=f"kittycairo transparent font '{font},{font_size}'",
        xdata="time",
        timefmt=f'"{fmt}"',
        xrange=f'["{first_padded}":"{last_padded}"]',
        yrange="[*:*]",
        datafile='separator ","',
        palette="defined (-1 '#D32F2F', 1 '#26BE81')",
        cbrange="[-1:1]",
        style="fill solid noborder",
        boxwidth=f"{boxwidth} absolute",
        title=f'"{symbol}" textcolor rgb "white"',
        border="3 lc rgb 'white'",
        xtics=(
            f'time {tick_interval} format "{tick_format}" '
            "nomirror textcolor rgb 'white' scale 0"
        ),
        ytics="nomirror textcolor rgb 'white' scale 0",
    )
    gnu.unset("colorbox")
    os.system("clear")
    gnu.plot(
        f"'{tmp.name}' using (strptime('{fmt}', strcol(1))):2:4:3:5:($5 < $2 ? -1 : 1) with candlesticks palette notitle"
    )
    _ = input()
    os.system("clear")


@plot.command(help="Plot candle chart for the given symbol.", no_args_is_help=True)
async def stock(
    symbol: str,
    width: Annotated[
        CandleType, Option("--width", "-w", help="Interval of time for each candle.")
    ] = CandleType.HALF_HOUR,
):
    sesh = await RenewableSession()
    candles: list[str] = []
    start_time = get_start_time(width)
    ts = round(start_time.timestamp() * 1000)
    with yaspin(color="green", text="Fetching candles..."):
        async with DXLinkStreamer(sesh) as streamer:
            await streamer.subscribe_candle([symbol], width.value, start_time)
            async for candle in streamer.listen(Candle):
                if candle.close:
                    date_str = datetime.strftime(
                        datetime.fromtimestamp(candle.time / 1000, TZ), fmt
                    )
                    candles.append(
                        f"{date_str},{candle.open},{candle.high},{candle.low},{candle.close}",
                    )
                if candle.time == ts:
                    break
    candles.sort()
    gnuplot(sesh, symbol, candles)


@plot.command(help="Plot candle chart for the given symbol.", no_args_is_help=True)
async def crypto(
    symbol: str,
    width: Annotated[
        CandleType, Option("--width", "-w", help="Interval of time for each candle.")
    ] = CandleType.HALF_HOUR,
):
    sesh = await RenewableSession()
    symbol = symbol.upper()
    if "USD" not in symbol:
        symbol += "/USD"
    elif "/" not in symbol:
        symbol = symbol.split("USD")[0] + "/USD"
    crypto = await Cryptocurrency.get(sesh, symbol)
    candles: list[str] = []
    start_time = get_start_time(width)
    ts = round(start_time.timestamp() * 1000)
    if not crypto.streamer_symbol:
        raise Exception("Missing streamer symbol for instrument!")
    with yaspin(color="green", text="Fetching candles..."):
        async with DXLinkStreamer(sesh) as streamer:
            await streamer.subscribe_candle(
                [crypto.streamer_symbol], width.value, start_time
            )
            async for candle in streamer.listen(Candle):
                if candle.close:
                    date_str = datetime.strftime(
                        datetime.fromtimestamp(candle.time / 1000, TZ), fmt
                    )
                    candles.append(
                        f"{date_str},{candle.open},{candle.high},{candle.low},{candle.close}",
                    )
                if candle.time == ts:
                    break
    candles.sort()
    gnuplot(sesh, crypto.symbol, candles)


@plot.command(help="Plot candle chart for the given symbol.", no_args_is_help=True)
async def future(
    symbol: str,
    width: Annotated[
        CandleType, Option("--width", "-w", help="Interval of time for each candle.")
    ] = CandleType.HALF_HOUR,
):
    sesh = await RenewableSession()
    symbol = symbol.upper()
    if symbol[0] != "/":
        symbol = "/" + symbol
    if not any(c.isdigit() for c in symbol):
        product = await FutureProduct.get(sesh, symbol)
        _fmt = ",".join([f" {m.name} ({m.value})" for m in product.active_months])
        print_error(
            f"Please enter the full futures symbol!\nCurrent active months:{_fmt}"
        )
        return
    future = await Future.get(sesh, symbol)
    candles: list[str] = []
    start_time = get_start_time(width)
    ts = round(start_time.timestamp() * 1000)
    with yaspin(color="green", text="Fetching candles..."):
        async with DXLinkStreamer(sesh) as streamer:
            await streamer.subscribe_candle(
                [future.streamer_symbol], width.value, start_time
            )
            async for candle in streamer.listen(Candle):
                if candle.close:
                    date_str = datetime.strftime(
                        datetime.fromtimestamp(candle.time / 1000, TZ), fmt
                    )
                    candles.append(
                        f"{date_str},{candle.open},{candle.high},{candle.low},{candle.close}",
                    )
                if candle.time == ts:
                    break
    candles.sort()
    gnuplot(sesh, future.symbol, candles)


def plot_gamma(
    sesh: RenewableSession,
    symbol: str,
    spot: float,
    options: list[GammaOption],
    risk_free_rate: float,
    dividend_yield: float,
) -> None:
    exposures = exposure_by_strike(options, spot)
    strikes = sorted(exposures)
    spacing = min(
        (right - left for left, right in pairwise(strikes)), default=spot * 0.01
    )
    gross_exposure = {
        strike: abs(calls) + abs(puts) for strike, (calls, puts) in exposures.items()
    }
    tail_limit = sum(gross_exposure.values()) * 0.01

    def tail_boundary(ordered_strikes: list[float]) -> float:
        cumulative = 0.0
        for strike in ordered_strikes:
            cumulative += gross_exposure[strike]
            if cumulative > tail_limit:
                return strike
        return spot

    lower_strike = tail_boundary(strikes)
    upper_strike = tail_boundary(strikes[::-1])
    padding = max((upper_strike - lower_strike) * 0.05, spot * 0.01, spacing)
    lower = max(min(lower_strike, spot) - padding, spot * 0.001)
    upper = max(upper_strike, spot) + padding
    raw_tick_step = (upper - lower) / 5
    tick_magnitude = 10 ** math.floor(math.log10(raw_tick_step))
    tick_step = next(
        factor * tick_magnitude
        for factor in (1, 2, 5, 10)
        if factor * tick_magnitude >= raw_tick_step
    )
    levels = [lower + (upper - lower) * i / 299 for i in range(300)]
    profile = gamma_profile(
        options, levels, now_in_new_york().date(), risk_free_rate, dividend_yield
    )
    flips = []
    previous = None
    for index, (level, value) in enumerate(zip(levels, profile)):
        if not math.isfinite(value):
            previous = None
            continue
        if value == 0:
            continue
        if previous is not None:
            prev_index, prev_level, prev_value = previous
            if (prev_value < 0) != (value < 0):
                if index - prev_index > 1:
                    flip = (levels[prev_index + 1] + levels[index - 1]) / 2
                else:
                    flip = prev_level - prev_value * (level - prev_level) / (
                        value - prev_value
                    )
                flips.append(flip)
        previous = index, level, value
    gamma_flip = min(flips, key=lambda flip: abs(flip - spot)) if flips else None
    font = sesh.config.get("plot", "font", fallback="Courier New")
    font_size = sesh.config.getint("plot", "font-size", fallback=11)
    with tempfile.TemporaryDirectory() as directory:
        strike_path = os.path.join(directory, "strikes.dat")
        profile_path = os.path.join(directory, "profile.dat")
        spot_path = os.path.join(directory, "spot.dat")
        with open(strike_path, "w") as file:
            file.writelines(
                f"{strike} {calls} {puts}\n"
                for strike, (calls, puts) in sorted(exposures.items())
            )
        with open(profile_path, "w") as file:
            for level, value in zip(levels, profile):
                file.write(f"{level} {value}\n")
        values = [0.0, *profile]
        values.extend(
            value
            for strike, pair in exposures.items()
            if lower <= strike <= upper
            for value in pair
        )
        low, high = min(values), max(values)
        padding = (high - low) * 0.05 or 1.0
        low, high = low - padding, high + padding
        with open(spot_path, "w") as file:
            file.write(f"{spot} {low}\n{spot} {high}\n")
        gnu = Gnuplot()
        gnu.set(
            terminal=f"kittycairo transparent font '{font},{font_size}'",
            ylabel='"Net gamma exposure ($ per 1% move)" textcolor rgb "white"',
            border="3 lc rgb 'white'",
            xtics=f"{tick_step} nomirror scale 0 textcolor rgb 'white'",
            ytics="nomirror scale 0 textcolor rgb 'white'",
            boxwidth=f"{spacing * 0.8} absolute",
            xrange=f"[{lower}:{upper}]",
            yrange=f"[{low}:{high}]",
            grid="ytics",
            key="bottom right textcolor rgb 'white'",
        )
        os.system("clear")
        gnu.set(title=f'"{symbol}" textcolor rgb "white"')
        gnu.set(
            label=f"1 'Price: {spot:.2f}' at first {spot}, graph 0.95 "
            "offset 1,0 textcolor rgb 'white' front"
        )
        marker = ""
        if gamma_flip is not None:
            gnu.set(
                label=f"2 'Flip: {gamma_flip:.2f}' at first {gamma_flip}, first 0 "
                "offset 1,1 textcolor rgb 'white' front"
            )
            marker = (
                f", '{profile_path}' every ::0::0 using ({gamma_flip}):(0) "
                "with points pt 7 ps 1.5 lc rgb '#C792EA' title 'Gamma flip point'"
            )
        gnu.plot(
            f"'{strike_path}' using 1:2 with boxes lc rgb '#26BE81' "
            "fs solid 1.0 noborder notitle, "
            f"'{strike_path}' using 1:3 with boxes lc rgb '#D32F2F' "
            "fs solid 1.0 noborder notitle, "
            f"'{spot_path}' using 1:2 with lines dt (6,4) lw 2 lc rgb 'white' "
            "title 'Underlying price', "
            f"'{profile_path}' using 1:2 with lines lw 2 lc rgb 'white' "
            f"title 'Gamma exposure curve'{marker}"
        )
        _ = input()
        os.system("clear")


@plot.command(help="Plot estimated gamma exposure.", no_args_is_help=True)
async def gamma(
    symbol: str,
    all_expirations: Annotated[
        bool, Option("--all", help="Include all available expirations.")
    ] = False,
):
    if not shutil.which("gnuplot"):
        print_error("Please install gnuplot to use the plot module.")
        return
    symbol = symbol.upper()
    if symbol.startswith("/"):
        print_error("Gamma exposure for futures options is not yet supported.")
        return
    sesh = await RenewableSession()
    with yaspin(color="green", text="Fetching options chain..."):
        chains = await NestedOptionChain.get(sesh, symbol)
        async with DXLinkStreamer(sesh) as streamer:
            await streamer.subscribe(Trade, [symbol])
            trade = await streamer.get_event(Trade)
            spot = float(trade.price)
    expirations = [
        (chain, expiration) for chain in chains for expiration in chain.expirations
    ]
    if not all_expirations:
        chosen = choose_expiration(chains, None, True)
        expirations = [
            (chain, expiration)
            for chain, expiration in expirations
            if expiration is chosen
        ]
    selected = [
        (chain, expiration, strike)
        for chain, expiration in expirations
        for strike in expiration.strikes
    ]
    symbols = list(
        dict.fromkeys(
            feed
            for _, _, strike in selected
            for feed in (strike.call_streamer_symbol, strike.put_streamer_symbol)
            if feed
        )
    )
    with yaspin(color="green", text="Fetching greeks...") as spinner:
        strike_indices: dict[str, list[int]] = defaultdict(list)
        remaining = []
        for _, _, strike in selected:
            feeds = {
                feed
                for feed in (
                    strike.call_streamer_symbol,
                    strike.put_streamer_symbol,
                )
                if feed
            }
            if feeds:
                index = len(remaining)
                remaining.append(len(feeds))
                for feed in feeds:
                    strike_indices[feed].append(index)
        seen_greeks: set[str] = set()
        seen_summaries: set[str] = set()
        subscribed = [0, 0]
        complete = 0

        def update_progress() -> None:
            spinner.text = f"Fetching greeks: {len(seen_greeks & seen_summaries)}/{min(subscribed)}"

        def record_event(feed: str, seen: set[str], other: set[str]) -> None:
            nonlocal complete
            seen.add(feed)
            if feed in other:
                for index in strike_indices[feed]:
                    remaining[index] -= 1
                    if remaining[index] == 0:
                        complete += 1
                update_progress()

        def record_subscription(index: int, count: int) -> None:
            subscribed[index] += count
            update_progress()

        greeks: dict[str, Greeks] = {}
        summaries: dict[str, Summary] = {}
        update_progress()
        for wave in batched(symbols, 5000):
            async with DXLinkStreamer(sesh) as streamer:
                wave_greeks, wave_summaries = await gather(
                    listen_gamma_events(
                        list(wave),
                        Greeks,
                        streamer,
                        lambda feed: record_event(feed, seen_greeks, seen_summaries),
                        lambda count: record_subscription(0, count),
                    ),
                    listen_gamma_events(
                        list(wave),
                        Summary,
                        streamer,
                        lambda feed: record_event(feed, seen_summaries, seen_greeks),
                        lambda count: record_subscription(1, count),
                    ),
                )
                greeks.update(wave_greeks)
                summaries.update(wave_summaries)
        risk_free_rate = float(await get_risk_free_rate(sesh))
        metrics = await get_market_metrics(sesh, [symbol])
        dividend_yield = float(metrics[0].dividend_yield or 0) if metrics else 0.0
    options = []
    missing = 0
    for chain, expiration, strike in selected:
        for is_call, feed in (
            (True, strike.call_streamer_symbol),
            (False, strike.put_streamer_symbol),
        ):
            greek, summary = greeks.get(feed), summaries.get(feed)
            if (
                not greek
                or not summary
                or greek.gamma is None
                or greek.volatility is None
                or summary.open_interest is None
                or not math.isfinite(float(greek.gamma))
                or not math.isfinite(float(greek.volatility))
                or float(greek.volatility) <= 0
            ):
                missing += 1
                continue
            options.append(
                GammaOption(
                    strike=float(strike.strike_price),
                    expiration=expiration.expiration_date,
                    gamma=float(greek.gamma),
                    volatility=float(greek.volatility),
                    open_interest=int(summary.open_interest),
                    multiplier=float(chain.shares_per_contract),
                    is_call=is_call,
                )
            )
    if missing:
        print_warning(
            f"Skipped {missing} contracts with missing or invalid market data."
        )
        if not get_confirmation("Proceed? Y/n ", default=True):
            return
    plot_gamma(sesh, symbol, spot, options, risk_free_rate, dividend_yield)
