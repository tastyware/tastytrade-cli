import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from tastytrade.utils import now_in_new_york

from ttcli.gamma import GammaOption
from ttcli.plot import gamma, plot_gamma


class PlotGammaTests(unittest.IsolatedAsyncioTestCase):
    def test_renders_all_three_charts(self):
        session = SimpleNamespace(config=MagicMock())
        session.config.get.return_value = "Courier New"
        session.config.getint.return_value = 11
        option = GammaOption(100, now_in_new_york().date(), 0.02, 0.2, 10, 100, True)
        renderer = MagicMock()
        with (
            patch("ttcli.plot.Gnuplot", return_value=renderer),
            patch("ttcli.plot.os.system"),
            patch("builtins.input", return_value=""),
        ):
            plot_gamma(session, "SPX", 100, [option], 0.05, 0)
        self.assertEqual(renderer.plot.call_count, 3)

    async def test_fetches_expirations_in_calendar_range_and_uses_async_apis(self):
        today = now_in_new_york().date()
        strike = SimpleNamespace(
            strike_price=100, call_streamer_symbol="call", put_streamer_symbol="put"
        )
        expiration = SimpleNamespace(expiration_date=today, strikes=[strike])
        later = SimpleNamespace(
            expiration_date=today + timedelta(days=1), strikes=[strike]
        )
        chain = SimpleNamespace(
            expirations=[expiration, later], shares_per_contract=100
        )
        session = SimpleNamespace(config=MagicMock())
        streamer = MagicMock()
        streamer.__aenter__ = AsyncMock(return_value=streamer)
        streamer.__aexit__ = AsyncMock(return_value=None)
        streamer.subscribe = AsyncMock()
        streamer.get_event = AsyncMock(return_value=SimpleNamespace(price=100))
        event = SimpleNamespace(gamma=0.02, volatility=0.2)
        summary = SimpleNamespace(open_interest=10)
        with (
            patch("ttcli.plot.shutil.which", return_value="/usr/bin/gnuplot"),
            patch("ttcli.plot.RenewableSession", new=AsyncMock(return_value=session)),
            patch(
                "ttcli.plot.NestedOptionChain.get", new=AsyncMock(return_value=[chain])
            ),
            patch("ttcli.plot.DXLinkStreamer", return_value=streamer),
            patch(
                "ttcli.plot.listen_events",
                new=AsyncMock(
                    side_effect=[
                        {"call": event, "put": event},
                        {"call": summary, "put": summary},
                    ]
                ),
            ),
            patch("ttcli.plot.get_risk_free_rate", new=AsyncMock(return_value=0.05)),
            patch("ttcli.plot.get_market_metrics", new=AsyncMock(return_value=[])),
            patch("ttcli.plot.plot_gamma") as render,
        ):
            await gamma("spx", dte=0, strikes=1)
        args = render.call_args.args
        self.assertEqual(args[1:3], ("SPX", 100.0))
        self.assertEqual(len(args[3]), 2)
        self.assertTrue(all(option.expiration == today for option in args[3]))


if __name__ == "__main__":
    unittest.main()
