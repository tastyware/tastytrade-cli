import asyncio
import math
import os
import shutil
import tempfile
from datetime import datetime, time, timedelta
from enum import Enum
from typing import Annotated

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
from tastytrade.utils import NYSE, TZ, now_in_new_york
from typer import Option
from yaspin import yaspin

from ttcli.gamma import GammaOption, exposure_by_strike, gamma_profile
from ttcli.utils import (
    AsyncTyper,
    RenewableSession,
    listen_events,
    print_error,
    print_warning,
)

plot = AsyncTyper(help="Plot candle charts and gamma exposure.", no_args_is_help=True)
fmt = "%Y-%m-%d %H:%M:%S"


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
        xtics="nomirror rotate by -45 textcolor rgb 'white' scale 0",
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
    """Show exposure by strike and the estimated profile at different prices."""
    exposures = exposure_by_strike(options, spot)
    levels = [spot * (0.5 + i / 299) for i in range(300)]
    profile = gamma_profile(
        options, levels, now_in_new_york().date(), risk_free_rate, dividend_yield
    )
    font = sesh.config.get("plot", "font", fallback="Courier New")
    font_size = sesh.config.getint("plot", "font-size", fallback=11)
    with tempfile.TemporaryDirectory() as directory:
        strike_path = os.path.join(directory, "strikes.dat")
        profile_path = os.path.join(directory, "profile.dat")
        with open(strike_path, "w") as file:
            for strike, (calls, puts) in sorted(exposures.items()):
                file.write(f"{strike} {calls} {puts} {calls + puts}\n")
        with open(profile_path, "w") as file:
            for level, value in zip(levels, profile):
                file.write(f"{level} {value}\n")
        gnu = Gnuplot()
        gnu.set(
            terminal=f"kittycairo transparent font '{font},{font_size}'",
            xlabel='"Underlying price / strike"',
            ylabel='"Estimated exposure ($ per 1% move)"',
            border="3 lc rgb 'white'",
            xtics="nomirror textcolor rgb 'white'",
            ytics="nomirror textcolor rgb 'white'",
            grid="ytics",
        )
        charts = [
            (
                "Net gamma exposure by strike",
                f"'{strike_path}' using 1:4 with boxes title 'Net'",
            ),
            (
                "Gamma exposure by strike: calls and puts",
                f"'{strike_path}' using 1:2 with impulses title 'Calls', "
                f"'{strike_path}' using 1:3 with impulses title 'Puts'",
            ),
            (
                "Estimated gamma exposure profile",
                f"'{profile_path}' using 1:2 with lines title 'Net'",
            ),
        ]
        for title, command in charts:
            os.system("clear")
            gnu.set(title=f'"{symbol}: {title}" textcolor rgb "white"')
            gnu.plot(command)
            input("Press Enter to continue...")
        os.system("clear")


@plot.command(help="Plot estimated gamma exposure.", no_args_is_help=True)
async def gamma(
    symbol: str,
    dte: Annotated[
        int,
        Option(
            "--dte",
            "-d",
            min=0,
            help="Include expirations up to this many calendar days away.",
        ),
    ] = 0,
    strikes: Annotated[
        int | None, Option("--strikes", min=1, help="Number of strikes per expiration.")
    ] = None,
):
    if not shutil.which("gnuplot"):
        print_error("Please install gnuplot to use the plot module.")
        return
    symbol = symbol.upper()
    if symbol.startswith("/"):
        print_error("Gamma exposure for futures options is not yet supported.")
        return
    sesh = await RenewableSession()
    if strikes is None:
        strikes = sesh.config.getint("option", "strike-count", fallback=50)
    if strikes < 1:
        print_error("The strike count must be positive.")
        return
    today = now_in_new_york().date()
    with yaspin(color="green", text=f"Fetching options for {symbol}..."):
        chains = await NestedOptionChain.get(sesh, symbol)
        expirations = [
            (chain, expiration)
            for chain in chains
            for expiration in chain.expirations
            if 0 <= (expiration.expiration_date - today).days <= dte
        ]
        if not expirations:
            print_error(f"No expirations for {symbol} within {dte} calendar days.")
            return
        async with DXLinkStreamer(sesh) as streamer:
            await streamer.subscribe(Trade, [symbol])
            try:
                trade = await asyncio.wait_for(streamer.get_event(Trade), timeout=10)
            except TimeoutError:
                print_error(f"No underlying trade received for {symbol}.")
                return
            spot = float(trade.price)
            if not math.isfinite(spot) or spot <= 0:
                print_error(f"No valid underlying price received for {symbol}.")
                return
            selected = []
            for chain, expiration in expirations:
                closest = sorted(
                    expiration.strikes,
                    key=lambda item: abs(float(item.strike_price) - spot),
                )[:strikes]
                selected.extend((chain, expiration, strike) for strike in closest)
            symbols = list(
                dict.fromkeys(
                    s
                    for _, _, strike in selected
                    for s in (strike.call_streamer_symbol, strike.put_streamer_symbol)
                    if s
                )
            )
            if not symbols:
                print_error("No option symbols found.")
                return
            greeks, summaries = await asyncio.gather(
                listen_events(symbols, Greeks, streamer),
                listen_events(symbols, Summary, streamer),
            )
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
    if not options:
        print_error("No complete option data received.")
        return
    print_warning(
        "Exposure is an estimate: calls are positive and puts negative; "
        "open interest does not reveal dealer positions."
    )
    plot_gamma(sesh, symbol, spot, options, risk_free_rate, dividend_yield)
