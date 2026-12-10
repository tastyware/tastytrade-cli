"""Gamma exposure calculations used by the plotting command.

The exposure convention follows the original contribution by Kripta-Studios:
calls are positive and puts are negative. Open interest does not identify the
actual positions held by dealers.
"""

import math
from dataclasses import dataclass
from datetime import date


@dataclass(frozen=True)
class GammaOption:
    strike: float
    expiration: date
    gamma: float
    volatility: float
    open_interest: int
    multiplier: float
    is_call: bool


def exposure_by_strike(
    options: list[GammaOption], spot: float
) -> dict[float, tuple[float, float]]:
    """Return call and put exposure for a 1% move, in dollars."""
    result: dict[float, tuple[float, float]] = {}
    for option in options:
        calls, puts = result.get(option.strike, (0.0, 0.0))
        exposure = (
            option.gamma * option.open_interest * option.multiplier * spot**2 * 0.01
        )
        if option.is_call:
            calls += exposure
        else:
            puts -= exposure
        result[option.strike] = calls, puts
    return result


def gamma_profile(
    options: list[GammaOption],
    levels: list[float],
    today: date,
    risk_free_rate: float,
    dividend_yield: float = 0.0,
) -> list[float]:
    """Estimate exposure at each spot level using Black–Scholes gamma."""
    result = []
    for spot in levels:
        total = 0.0
        for option in options:
            if option.volatility <= 0 or option.strike <= 0 or spot <= 0:
                continue
            # Approximate 0 DTE as one calendar day rather than dividing by zero.
            years = max((option.expiration - today).days, 1) / 365
            sigma_sqrt_t = option.volatility * math.sqrt(years)
            d1 = (
                math.log(spot / option.strike)
                + (risk_free_rate - dividend_yield + option.volatility**2 / 2) * years
            ) / sigma_sqrt_t
            density = math.exp(-(d1**2) / 2) / math.sqrt(2 * math.pi)
            gamma = math.exp(-dividend_yield * years) * density / (spot * sigma_sqrt_t)
            sign = 1 if option.is_call else -1
            total += (
                sign * gamma * option.open_interest * option.multiplier * spot**2 * 0.01
            )
        result.append(total)
    return result
