import unittest
from datetime import date, datetime, timedelta, timezone

from valuation import mint_rows, series_market, series_revenue, series_sky_buybacks, summarize, weekly_signal


def history(start, pe_values):
    return [
        {"date": (start + timedelta(days=offset)).isoformat(), "price": 1,
         "cap": pe, "annual": 1, "pe": pe}
        for offset, pe in enumerate(pe_values)
    ]


class ValuationTest(unittest.TestCase):
    def test_sky_buybacks_skip_invalid_rows_and_conflicting_daily_totals(self):
        rows = [
            {"date": "2026-12-01", "usds_amount": "10.25"},
            {"date": "2026-12-01", "usds_amount": 10.25},
            {"date": "2026-12-02", "usds_amount": "20"},
            {"date": "2026-12-02", "usds_amount": "21"},
            {"date": "2026-12-02", "usds_amount": "20"},
            {"date": "2026-12-03", "usds_amount": "0"},
            {"date": "2026-12-04", "usds_amount": ""},
            {"date": "2026-12-04", "usds_amount": "11"},
            {"date": "2026-12-05", "usds_amount": None},
            {"date": "2026-12-06", "usds_amount": "-1"},
            {"date": "2026-12-07", "usds_amount": "NaN"},
            {"date": "2026-12-08", "usds_amount": True},
            {"date": "2026-12-09", "usds_amount": float("inf")},
            {"date": "2026-12-10T00:00:00Z", "usds_amount": "9"},
            {"date": "20261211", "usds_amount": "9"},
            {"date": "2026-02-30", "usds_amount": "9"},
            {"usds_amount": "9"},
            None,
        ]
        self.assertEqual(series_sky_buybacks({"success": True, "data": rows}), {
            date(2026, 12, 1): 10.25, date(2026, 12, 3): 0, date(2026, 12, 4): 11,
        })

    def test_sky_buybacks_reject_failed_or_unusable_payloads(self):
        for payload in (
            {"success": False}, {"success": True, "data": []},
            {"success": True, "data": [None]}, {"success": True, "data": {}}, [],
        ):
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                series_sky_buybacks(payload)

    def test_ldo_uses_signed_dao_revenue_and_independent_buybacks(self):
        end = date(2026, 12, 7)
        revenue = {
            end - timedelta(days=i): -50 if i == 0 else 20
            for i in range(365)
        }
        payload = {"totalDataChart": [
            [int(datetime.combine(day, datetime.min.time(), timezone.utc).timestamp()), value]
            for day, value in revenue.items()
        ]}
        parsed = series_revenue(payload, allow_negative=True)
        self.assertEqual(parsed[end], -50)
        self.assertNotIn(end, series_revenue(payload))
        buybacks = dict.fromkeys(revenue, 0)
        buybacks[end] = 200
        row, = mint_rows("ldo", {end: (2, 72300)}, parsed, buybacks, [])
        self.assertEqual(row["annual"], 7230)
        self.assertEqual(row["daily"], -50)
        self.assertEqual(row["pe"], 10)
        self.assertAlmostEqual(row["payout30"], 200 / 530)
        self.assertAlmostEqual(row["payout365"], 200 / 7230)

    def test_ldo_nonpositive_revenue_windows_have_no_ratio_or_multiple(self):
        end = date(2026, 12, 7)
        market = {end: (2, 70000)}
        revenue = {end - timedelta(days=i): 20 for i in range(365)}
        buybacks = dict.fromkeys(revenue, 1)
        for net in (0, -1):
            with self.subTest(net=net):
                revenue[end] = net - 29 * 20
                row, = mint_rows("ldo", market, revenue, buybacks, [])
                self.assertIsNone(row["payout30"])
                self.assertEqual(row["annual"], 335 * 20 + net)
                revenue[end] = net - 364 * 20
                self.assertEqual(mint_rows("ldo", market, revenue, buybacks, []), [])

    def test_daily_quote_is_next_midnight_without_intraday_points(self):
        quotes = series_market({
            "prices": [[86400000, 2], [90000000, 3], [172800000, 4]],
            "market_caps": [[86400000, 20], [90000000, 33], [172800000, 40]],
        }, date(1970, 1, 3))
        self.assertEqual(quotes, {date(1970, 1, 1): (2, 20), date(1970, 1, 2): (4, 40)})

    def test_pendle_and_hype_use_a_complete_year_of_holder_revenue(self):
        start = date(2026, 1, 1)
        days = [start + timedelta(days=i) for i in range(367)]
        market = {day: (2, 73000) for day in days}
        holders = {day: 20 for day in days}
        revenue = {day: 25 for day in days}
        for asset in ("pendle", "hype"):
            with self.subTest(asset=asset):
                rows = mint_rows(asset, market, revenue, holders, [])
                self.assertEqual(len(rows), 3)
                self.assertAlmostEqual(rows[-1]["annual"], 7300)
                self.assertAlmostEqual(rows[-1]["pe"], 10)
                self.assertAlmostEqual(rows[-1]["payout30"], 0.8)
        del holders[days[13]]
        self.assertEqual(mint_rows("pendle", market, revenue, holders, []), [])

    def test_aave_zero_buybacks_keep_protocol_revenue_multiple(self):
        end = date(2026, 12, 6)
        revenue = {end - timedelta(days=i): 20 for i in range(365)}
        revenue[end] += 3650
        row, = mint_rows("aave", {end: (2, 73000)}, revenue, dict.fromkeys(revenue, 0), [])
        self.assertEqual(row["payout30"], 0)
        self.assertEqual(row["annual"], 10950)
        self.assertAlmostEqual(row["pe"], 73000 / 10950)
        self.assertAlmostEqual(row["annual30"], (30 * 20 + 3650) * 365 / 30)
        self.assertAlmostEqual(row["annual90"], (90 * 20 + 3650) * 365 / 90)

    def test_uni_valuation_uses_only_post_switch_holder_revenue_over_90_days(self):
        start = date(2025, 12, 1)
        market = {start + timedelta(days=i): (2, 73000) for i in range(130)}
        revenue = dict.fromkeys(market, 30)
        holders = {day: 500 if day < date(2025, 12, 29) else 20 for day in market}
        rows = mint_rows("uni", market, revenue, holders, [])
        self.assertEqual(rows[0]["date"], "2026-03-28")
        self.assertEqual(rows[0]["annual"], 7300)

    def test_bnb_uses_only_four_completed_burns_and_no_payout_rate(self):
        end = date(2026, 1, 30)
        market = {end: (2, 10600)}
        revenue = {end - timedelta(days=i): 20 for i in range(365)}
        revenue[end] += 365
        burns = [(end - timedelta(days=i * 30), 1000) for i in range(5)]
        burns += [(end + timedelta(days=1), 100000)]
        row, = mint_rows("bnb", market, revenue, {}, sorted(burns))
        self.assertEqual(row["annual"], 11665)
        self.assertIsNone(row["payout30"])

    def test_bnb_uses_latest_four_completed_burns_in_order_even_if_overdue(self):
        end = date(2026, 6, 1)
        revenue = {end - timedelta(days=i): 20 for i in range(365)}
        burns = [(end - timedelta(days=days), amount) for days, amount in (
            (120, 400), (390, 100), (210, 300), (480, 900), (-1, 8000), (300, 200),
        )]
        row, = mint_rows("bnb", {end: (2, 10000)}, revenue, {}, burns)
        self.assertEqual(row["annual"], 8300)
        self.assertEqual(mint_rows("bnb", {end: (2, 10000)}, revenue, {}, []), [])

    def test_30_day_change_uses_at_most_two_prior_days_as_fallback(self):
        rows = history(date(2026, 1, 1), list(range(10, 45)))
        rows[-1]["price"] = 2
        self.assertAlmostEqual(summarize(rows, None, 365)["pe30"], (44 / 14 - 1) * 100)
        del rows[3:5]
        result = summarize(rows, None, 365)
        self.assertEqual(result["price30"], 100)
        self.assertAlmostEqual(result["pe30"], (44 / 12 - 1) * 100)
        del rows[2]
        result = summarize(rows, None, 365)
        self.assertIsNone(result["price30"])
        self.assertIsNone(result["pe30"])

    def test_percentile_strictly_below_and_window_uses_calendar_days(self):
        rows = history(date(2025, 1, 1), [100] + [10] * 365)
        recent = summarize(rows, {"price": 1, "cap": 10, "fdv": 30}, 365)
        all_days = summarize(rows, None, 0)
        self.assertEqual(recent["samples"], 365)
        self.assertEqual(recent["rank"], 0)
        self.assertEqual(recent["bands"], [10, 10, 10])
        self.assertEqual(recent["fdvPe"], 30)
        self.assertIsNone(summarize(rows, {"price": 1, "fdv": -30}, 365)["fdvPe"])
        self.assertEqual(all_days["samples"], 366)

    def test_weekly_signal_thresholds_and_buffer(self):
        self.assertEqual(weekly_signal(9.999, []), ("buy", 300))
        self.assertEqual(weekly_signal(10, []), ("buy", 200))
        self.assertEqual(weekly_signal(74, [76, 81]), ("hold", 0))
        self.assertEqual(weekly_signal(74, [69, 81]), ("buy", 25))
        self.assertEqual(weekly_signal(80, []), ("sell", 2))
        self.assertEqual(weekly_signal(100, []), ("sell", 8))

    def test_historical_cutoffs_use_start_of_available_history(self):
        rows = history(date(2026, 1, 1), list(range(10, 50)))
        quote = {"price": 0.7, "cap": 40, "fdv": None}
        result = summarize(rows, quote, 365)
        self.assertEqual(result["bands"], [17.8, 29.5, 41.2])
        self.assertEqual(result["cap"], 40)
        self.assertEqual(result["pe"], 40)
        self.assertEqual(result["rank"], 75)
        self.assertAlmostEqual(summarize(rows, {**quote, "cap": 0}, 365)["cap"], 49 * 0.7)

    def test_sparse_history_has_a_multiple_without_a_rank_or_signal(self):
        result = summarize(history(date(2026, 1, 1), [10, 20, 30]), None, 365)
        self.assertEqual(result["pe"], 30)
        self.assertIsNone(result["rank"])
        self.assertIsNone(result["action"])
        self.assertEqual(result["bands"], [])


if __name__ == "__main__":
    unittest.main()
