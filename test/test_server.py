import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from http.client import BadStatusLine, HTTPResponse, RemoteDisconnected
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier, Event, Lock
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError

import server


class RefreshSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 11, 23, tzinfo=timezone.utc)
        self.day = (self.now.date() - timedelta(days=1)).isoformat()
        self.old_row = {
            "date": self.day, "price": 2, "cap": 73000, "annual": 3650, "pe": 20,
        }
        self.previous = {"assets": {"aave": {"history": [self.old_row]}}}
        assets = patch.dict(server.ASSETS, {"aave": server.ASSETS["aave"]}, clear=True)
        self.addCleanup(assets.stop)
        assets.start()
        clock = patch("server.datetime", wraps=datetime)
        self.addCleanup(clock.stop)
        clock.start().now.return_value = self.now

    def upstream(self, url):
        if "/coins/markets?" in url:
            return [{
                "id": "aave", "current_price": 2.1, "market_cap": 76650,
                "fully_diluted_valuation": 80000, "last_updated": self.now.isoformat(),
                "price_change_percentage_24h": 5,
            }]
        if "/market_chart?" in url:
            stamp = int(self.now.timestamp() * 1000)
            return {"prices": [[stamp, 2]], "market_caps": [[stamp, 73000]]}
        if "dataType=dailyRevenue" in url:
            return {"totalDataChart": [
                [int((self.now - timedelta(days=i)).timestamp()), 20]
                for i in range(1, 371)
            ]}
        self.assertIn("dataType=dailyHoldersRevenue", url)
        return {"totalDataChart": [
            [int((self.now - timedelta(days=i)).timestamp()), 10]
            for i in range(1, 371)
        ]}

    def test_refresh_recalculates_already_present_day(self):
        with patch("server.fetch_json", side_effect=self.upstream):
            result, updated = server.refresh_snapshot(self.previous)

        self.assertTrue(updated)
        row, = result["assets"]["aave"]["history"]
        self.assertEqual(row["date"], self.day)
        self.assertEqual(row["annual"], 7300)
        self.assertEqual(row["pe"], 10)
        self.assertEqual(row["payout30"], 0.5)
        self.assertEqual(result["assets"]["aave"]["valuationVersion"], 2)
        self.assertEqual(result["errors"], {})

    def test_migration_rebuilds_legacy_prices_even_if_market_source_fails(self):
        old_day = (self.now.date() - timedelta(days=3)).isoformat()
        insufficient_day = (self.now.date() - timedelta(days=10)).isoformat()
        previous = {"assets": {"aave": {"history": [
            {**self.old_row, "date": insufficient_day}, {**self.old_row, "date": old_day}, self.old_row,
        ]}}}

        def fetch(url):
            if "/aave/market_chart?" in url:
                raise RemoteDisconnected("closed")
            return self.upstream(url)

        with patch("server.fetch_json", side_effect=fetch), self.assertLogs("defi-valuation", level="WARNING"):
            result, updated = server.refresh_snapshot(previous)

        self.assertTrue(updated)
        self.assertEqual(result["assets"]["aave"]["valuationVersion"], 2)
        history = result["assets"]["aave"]["history"]
        self.assertEqual([row["date"] for row in history], [old_day, self.day])
        self.assertEqual([row["annual"] for row in history], [7300, 7300])
        self.assertIn("aave:market", result["errors"])

    def test_legacy_snapshot_preserves_quote_and_hides_incompatible_valuation(self):
        quote = {"at": self.now.isoformat(), "price": 2.1, "cap": 76650}
        asset = {"history": [self.old_row], "quote": quote}
        result = server.public_snapshot({"assets": {"aave": asset}, "errors": {}})
        public = result["assets"]["aave"]
        self.assertEqual(public["history"], [])
        self.assertIsNone(public["latest"]["365"])
        self.assertEqual(public["quote"], quote)
        self.assertIn("aave:valuation", result["errors"])
        self.assertEqual(asset["history"], [self.old_row])

    def test_uses_cached_daily_revenue_for_a_gap_without_overriding_an_upstream_zero(self):
        missing_day = self.now - timedelta(days=15)
        old = {**self.old_row, "date": missing_day.date().isoformat(), "daily": 50}
        previous = {"assets": {"aave": {"history": [old]}}}
        timestamp = int(missing_day.timestamp())

        for upstream_value, annual in ((None, 7330), (0, 7280)):
            with self.subTest(upstream_value=upstream_value):
                def fetch(url):
                    payload = self.upstream(url)
                    if "dataType=dailyRevenue" in url:
                        chart = [point for point in payload["totalDataChart"] if point[0] != timestamp]
                        if upstream_value is not None:
                            chart.append([timestamp, upstream_value])
                        payload["totalDataChart"] = chart
                    return payload

                with patch("server.fetch_json", side_effect=fetch):
                    result, updated = server.refresh_snapshot(previous)
                self.assertTrue(updated)
                self.assertEqual(result["assets"]["aave"]["history"][-1]["annual"], annual)

    def test_market_quotes_treats_nonpositive_valuations_as_missing(self):
        payload = self.upstream(f"{server.GECKO}/coins/markets?mock")
        payload[0].update(market_cap=0, fully_diluted_valuation=-1)
        quote = server.market_quotes(payload)["aave"]
        self.assertIsNone(quote["cap"])
        self.assertIsNone(quote["fdv"])

    def test_dao_multiples_update_when_the_buyback_source_fails(self):
        for key, gecko, slug in (("aave", "aave", "aave"), ("ldo", "lido-dao", "lido")):
            with self.subTest(asset=key):
                def fetch(url):
                    if "dataType=dailyHoldersRevenue" in url:
                        raise TimeoutError("buybacks unavailable")
                    payload = self.upstream(url)
                    if "/coins/markets?" in url:
                        payload[0]["id"] = gecko
                    return payload

                assets = {key: (key.upper(), key, gecko, slug, "DAO revenue")}
                with (patch.dict(server.ASSETS, assets, clear=True),
                      patch("server.fetch_json", side_effect=fetch),
                      self.assertLogs("defi-valuation", level="WARNING")):
                    result, updated = server.refresh_snapshot({"assets": {}})

                self.assertTrue(updated)
                latest = result["assets"][key]["history"][-1]
                self.assertEqual(latest["date"], self.day)
                self.assertEqual(latest["pe"], 10)
                self.assertIsNone(latest["payout30"])
                self.assertIsNone(latest["payout365"])
                self.assertIn(f"{key}:holders", result["errors"])

    def test_uni_only_backfills_holder_revenue_from_a_current_cache(self):
        missing_day = self.now - timedelta(days=15)
        old = {**self.old_row, "date": missing_day.date().isoformat(), "daily": 50}
        timestamp = int(missing_day.timestamp())

        def fetch(url):
            payload = self.upstream(url)
            if "/coins/markets?" in url:
                payload[0]["id"] = "uniswap"
            if "dataType=dailyHoldersRevenue" in url:
                payload["totalDataChart"] = [
                    point for point in payload["totalDataChart"] if point[0] != timestamp
                ]
            return payload

        with patch.dict(server.ASSETS, {"uni": ("UNI", "Uniswap", "uniswap", "uniswap", "holder")},
                        clear=True), patch("server.fetch_json", side_effect=fetch):
            legacy = {"assets": {"uni": {"history": [old]}}}
            result, _ = server.refresh_snapshot(legacy)
            self.assertNotIn("valuationVersion", result["assets"]["uni"])
            self.assertIn("uni:valuation", result["errors"])

            legacy["assets"]["uni"]["valuationVersion"] = 2
            result, _ = server.refresh_snapshot(legacy)
            latest = result["assets"]["uni"]["history"][-1]
            self.assertEqual(latest["date"], self.day)
            self.assertAlmostEqual(latest["annual"], (89 * 10 + 50) * 365 / 90)

    def test_single_disconnect_preserves_history_and_updates_quote(self):
        old_row = {**self.old_row, "date": (self.now.date() - timedelta(days=2)).isoformat()}
        previous = {"assets": {"aave": {"history": [old_row], "valuationVersion": 2}}}
        for error in (RemoteDisconnected("closed"), BadStatusLine("invalid status"), OSError()):
            with self.subTest(error=type(error).__name__):
                def fetch(url):
                    if "/aave/market_chart?" in url:
                        raise error
                    return self.upstream(url)

                with patch("server.fetch_json", side_effect=fetch), self.assertLogs("defi-valuation", level="WARNING"):
                    result, updated = server.refresh_snapshot(previous)

                self.assertTrue(updated)
                asset = result["assets"]["aave"]
                self.assertEqual(asset["history"], [old_row])
                self.assertEqual(asset["quote"]["price"], 2.1)
                self.assertIn("aave:market", result["errors"])

    def test_no_usable_updates_keeps_previous_timestamp_and_reports_errors(self):
        previous = {**self.previous, "updatedAt": "2026-11-22T20:00:00Z"}

        def upstream(url):
            if "coins/markets?" not in url:
                return self.upstream(url)
            raise TimeoutError("upstream timeout")

        for fetch in (Mock(side_effect=TimeoutError("offline")), upstream):
            with (
                patch("server.fetch_json", side_effect=fetch),
                patch("server.mint_rows", return_value=[]),
                self.assertLogs("defi-valuation", level="WARNING"),
            ):
                result, updated = server.refresh_snapshot(previous)
            self.assertFalse(updated)
            self.assertEqual(result["updatedAt"], previous["updatedAt"])
            self.assertEqual(result["assets"], previous["assets"])
            self.assertIn("quotes", result["errors"])

    def test_empty_bnb_burn_list_keeps_existing_valuation_and_updates_quote(self):
        previous = {"assets": {"bnb": {"history": [self.old_row], "valuationVersion": 2}}}

        def upstream(url):
            payload = self.upstream(url)
            if "coins/markets?" in url:
                payload[0]["id"] = "binancecoin"
            return payload

        with (
            patch.dict(server.ASSETS, {"bnb": ("BNB", "BNB Chain", "binancecoin", "bsc", "burn")}, clear=True),
            patch("server.read_json", return_value=[]),
            patch("server.fetch_json", side_effect=upstream),
        ):
            result, updated = server.refresh_snapshot(previous)
        self.assertTrue(updated)
        self.assertIn("bnb:burn", result["errors"])
        self.assertEqual(result["assets"]["bnb"]["history"], [self.old_row])


class NewAssetsRefreshTest(unittest.TestCase):
    def test_normal_refresh_uses_ldo_signed_revenue_and_buybacks(self):
        now = datetime(2026, 12, 9, tzinfo=timezone.utc)
        requested = []

        def fetch(url):
            requested.append(url)
            if "/coins/markets?" in url:
                self.assertIn("ids=lido-dao", url)
                return [{
                    "id": "lido-dao", "current_price": 2, "market_cap": 70000,
                    "fully_diluted_valuation": 80000, "last_updated": now.isoformat(),
                    "price_change_percentage_24h": 0,
                }]
            if "/market_chart?" in url:
                dates = [int((now - timedelta(days=i)).timestamp() * 1000) for i in range(34)]
                return {"prices": [[day, 2] for day in dates], "market_caps": [[day, 70000] for day in dates]}
            is_buyback = "dataType=dailyHoldersRevenue" in url
            self.assertIn("/lido?", url)
            return {"totalDataChart": [
                [int((now - timedelta(days=i)).timestamp()),
                 (100 if i == 1 else 0) if is_buyback else (-50 if i == 1 else 20)]
                for i in range(1, 402)
            ]}

        selected = {"ldo": server.ASSETS["ldo"]}
        with patch.dict(server.ASSETS, selected, clear=True), patch("server.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            with patch("server.fetch_json", side_effect=fetch):
                snapshot, updated = server.refresh_snapshot({"assets": {}})
            public = server.public_snapshot(snapshot)

            def without_ldo_negative_day(url):
                payload = fetch(url)
                if "/lido?dataType=dailyRevenue" in url:
                    payload["totalDataChart"] = payload["totalDataChart"][1:]
                return payload

            with patch("server.fetch_json", side_effect=without_ldo_negative_day):
                recovered, _ = server.refresh_snapshot(snapshot)

        self.assertTrue(updated)
        self.assertEqual(snapshot["errors"], {})
        self.assertTrue(any("/lido?dataType=dailyHoldersRevenue" in url for url in requested))
        ldo = public["assets"]["ldo"]["latest"]["365"]
        self.assertEqual(ldo["annual"], 7230)
        self.assertAlmostEqual(ldo["fdvPe"], 80000 / 7230)
        self.assertAlmostEqual(ldo["payout30"], 100 / 530)
        self.assertEqual(ldo["date"], "2026-12-08")
        self.assertGreaterEqual(ldo["samples"], 30)
        self.assertIsNotNone(ldo["action"])
        recovered_ldo = recovered["assets"]["ldo"]["history"][-1]
        self.assertEqual(recovered_ldo["daily"], -50)
        self.assertEqual(recovered_ldo["annual"], 7230)

    def test_signed_ldo_days_survive_cache_round_trip_and_offline_rebuild(self):
        end = datetime(2026, 12, 8, tzinfo=timezone.utc).date()
        rows = [
            {"date": (end - timedelta(days=i)).isoformat(), "price": 2, "cap": 72300,
             "annual": 7300, "pe": 72300 / 7300, "daily": -50 if i == 0 else 20}
            for i in range(364, -1, -1)
        ]
        old = {"assets": {"ldo": {"history": rows}}, "errors": {}, "updatedAt": "2026-12-09T00:00:00Z"}
        with TemporaryDirectory(dir=server.CACHE.parent, suffix=".tmp") as directory:
            path = Path(directory) / "snapshot.json"
            server.save_json(path, old)
            _, loaded = server.load_snapshot(path)
        days = server.cached_daily(loaded["assets"]["ldo"]["history"], allow_negative=True)
        self.assertEqual(days[end], -50)
        rebuilt, = server.offline_valuations(loaded)["ldo"]
        self.assertEqual(rebuilt["daily"], -50)
        self.assertEqual(rebuilt["annual"], 7230)

    def sky_jup_upstream(self, url, now):
        gecko_ids = ("sky", "jupiter-exchange-solana")

        if "/coins/markets?" in url:
            self.assertIn("ids=sky,jupiter-exchange-solana", url)
            return [{
                "id": gecko, "current_price": 2, "market_cap": 73000,
                "fully_diluted_valuation": 90000, "last_updated": now.isoformat(),
                "price_change_percentage_24h": 1,
            } for gecko in gecko_ids]
        if "/market_chart?" in url:
            self.assertTrue(any(f"/{gecko}/" in url for gecko in gecko_ids))
            stamps = [int((now - timedelta(days=i)).timestamp() * 1000) for i in range(32)]
            return {"prices": [[stamp, 2] for stamp in stamps],
                    "market_caps": [[stamp, 73000] for stamp in stamps]}
        if "/buyback/historic/" in url:
            return {"success": True, "data": [
                {"date": (now.date() - timedelta(days=i)).isoformat(),
                 "usds_amount": "20" if i <= 30 else "10",
                 "sky_amount": "900", "sky_to_sky_stakers": "800"}
                for i in range(401)
            ]}
        if "dataType=dailyHoldersRevenue" in url:
            self.assertIn("/jupiter-aggregator?", url)
            return {"totalDataChart": [
                [int((now - timedelta(days=i)).timestamp()), 0 if i % 2 else 20]
                for i in range(1, 401)
            ]}
        self.assertTrue(any(f"/{slug}?dataType=dailyRevenue" in url for slug in ("sky", "jupiter")))
        return {"totalDataChart": [
            [int((now - timedelta(days=i)).timestamp()), 50] for i in range(1, 401)
        ]}

    def test_sky_and_jup_use_actual_buybacks_for_all_valuation_windows(self):
        now = datetime(2026, 12, 9, tzinfo=timezone.utc)
        selected = {key: server.ASSETS[key] for key in ("sky", "jup")}

        def fetch(url):
            if "/buyback/historic/" in url:
                self.assertIn("days_ago=800", url)
            return self.sky_jup_upstream(url, now)

        with (patch.dict(server.ASSETS, selected, clear=True), patch("server.datetime", wraps=datetime) as clock,
              patch("server.fetch_json", side_effect=fetch) as upstream):
            clock.now.return_value = now
            snapshot, updated = server.refresh_snapshot({"assets": {}})
            public = server.public_snapshot(snapshot)
            self.assertEqual(upstream.call_count, 7)

            def fetch_without_revenue(url):
                if "dataType=dailyRevenue" in url:
                    raise HTTPError(url, 503, "Service Unavailable", None, None)
                return fetch(url)

            upstream.side_effect = fetch_without_revenue
            partial, _ = server.refresh_snapshot({"assets": {}})
            with_missing_revenue = server.public_snapshot(partial)["assets"]

        self.assertTrue(updated)
        self.assertEqual(snapshot["errors"], {})
        for key, annual, recent, quarter, rate in (
            ("sky", 3950, 7300, 1200 * 365 / 90, 0.4),
            ("jup", 3640, 3650, 3650, 0.2),
        ):
            with self.subTest(key=key):
                latest = public["assets"][key]["latest"]["365"]
                self.assertEqual(latest["date"], "2026-12-08")
                self.assertEqual(latest["annual"], annual)
                self.assertEqual(latest["annual30"], recent)
                self.assertAlmostEqual(latest["annual90"], quarter)
                self.assertAlmostEqual(latest["pe"], 73000 / annual)
                self.assertAlmostEqual(latest["fdvPe"], 90000 / annual)
                self.assertEqual(latest["payout30"], rate)
                self.assertGreaterEqual(latest["samples"], 30)
                self.assertIn(f"{key}:revenue", partial["errors"])
                self.assertEqual(with_missing_revenue[key]["latest"]["365"]["annual"], annual)
                self.assertIsNone(with_missing_revenue[key]["latest"]["365"]["payout30"])

    def test_sky_backfills_bad_rows_and_preserves_a_confirmed_zero(self):
        now = datetime(2026, 12, 9, tzinfo=timezone.utc)
        selected = {key: server.ASSETS[key] for key in ("sky", "jup")}

        def fetch(url):
            return self.sky_jup_upstream(url, now)

        def damaged_feed(url):
            payload = fetch(url)
            if "/buyback/historic/" in url:
                today, latest, gap, zero, *older = payload["data"]
                latest["usds_amount"] = "30"
                gap["usds_amount"] = ""
                zero["usds_amount"] = "0"
                payload["data"] = [today, latest, gap, zero, *older]
            return payload

        with (patch.dict(server.ASSETS, selected, clear=True), patch("server.datetime", wraps=datetime) as clock,
              patch("server.fetch_json", side_effect=fetch) as upstream):
            clock.now.return_value = now
            previous, _ = server.refresh_snapshot({"assets": {}})
            upstream.side_effect = damaged_feed
            updated, _ = server.refresh_snapshot(previous)

        self.assertEqual(updated["errors"], {})
        rows = {row["date"]: row for row in updated["assets"]["sky"]["history"]}
        self.assertEqual(rows["2026-12-06"]["daily"], 0)
        self.assertEqual(rows["2026-12-07"]["daily"], 20)
        self.assertEqual(rows["2026-12-08"]["daily"], 30)
        self.assertEqual(rows["2026-12-08"]["annual"], 3940)

    def test_jup_warns_when_buybacks_are_more_than_two_days_behind(self):
        now = datetime(2026, 12, 9, tzinfo=timezone.utc)
        selected = {key: server.ASSETS[key] for key in ("sky", "jup")}

        for lag in (2, 3):
            with self.subTest(lag=lag):
                def fetch(url):
                    payload = self.sky_jup_upstream(url, now)
                    if "/jupiter-aggregator?" in url:
                        payload["totalDataChart"] = payload["totalDataChart"][lag - 1:]
                    return payload

                with (patch.dict(server.ASSETS, selected, clear=True), patch("server.datetime", wraps=datetime) as clock,
                      patch("server.fetch_json", side_effect=fetch)):
                    clock.now.return_value = now
                    snapshot, _ = server.refresh_snapshot({"assets": {}})
                    public = server.public_snapshot(snapshot)

                self.assertEqual("jup:valuation" in public["errors"], lag > 2)
                jup = public["assets"]["jup"]["latest"]["365"]
                self.assertEqual(jup["date"], (now.date() - timedelta(days=lag)).isoformat())
                self.assertLess(jup["annual"], 365 * 50)


class FetchJsonTest(unittest.TestCase):
    def test_retries_429_and_503_with_retry_after_and_jitter(self):
        url = f"{server.LLAMA}/aave"
        errors = [HTTPError(url, 429, "rate limited", {"Retry-After": "7"}, None),
                  HTTPError(url, 503, "unavailable", {}, None)]
        with (
            patch("server.urlopen", side_effect=[*errors, BytesIO(b'{}')]) as open_url,
            patch("server.uniform", return_value=0.25),
            patch("server.sleep") as sleep,
        ):
            self.assertEqual(server.fetch_json(url), {})
        self.assertEqual(open_url.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [7.25, 6.25])

    def test_retries_connection_drop_but_not_permanent_http_error(self):
        url = f"{server.LLAMA}/aave"
        not_found = HTTPError(url, 404, "missing", {}, None)
        with (
            patch("server.urlopen", side_effect=[RemoteDisconnected(), not_found]) as open_url,
            patch("server.sleep"),
            self.assertRaises(HTTPError) as error,
        ):
            server.fetch_json(url)
        self.assertIs(error.exception, not_found)
        self.assertEqual(open_url.call_count, 2)

    def test_coingecko_requests_are_spaced_without_throttling_defillama(self):
        starts = []
        clock = 100

        def sleep(seconds):
            nonlocal clock
            clock += seconds

        def open_url(request, timeout):
            starts.append(clock)
            return BytesIO(b'{}')

        with (
            patch("server.urlopen", side_effect=open_url), patch("server.monotonic", side_effect=lambda: clock),
            patch("server.sleep", side_effect=sleep), patch("server.last_gecko_request", float("-inf")),
        ):
            server.fetch_json(f"{server.GECKO}/coins/markets")
            server.fetch_json(f"{server.LLAMA}/aave")
            server.fetch_json(f"{server.GECKO}/coins/markets")
        self.assertEqual(starts, [100, 100, 102])


class StoreTest(unittest.TestCase):
    def test_prefers_usable_current_valuations_to_a_newer_legacy_cache(self):
        row = {"date": "2026-11-22", "price": 2, "cap": 20, "annual": 2, "pe": 10}
        current = {"updatedAt": "2026-11-23T06:00:00Z", "errors": {},
                   "assets": {"aave": {"history": [row], "valuationVersion": 2}}}
        legacy = {**current, "updatedAt": "2026-11-24T06:00:00Z",
                  "assets": {"aave": {"history": [row]}}}
        snapshots = {server.SEED: legacy, server.CACHE: current, server.LEGACY_CACHE: legacy}
        with patch("server.read_json", side_effect=snapshots.__getitem__):
            self.assertEqual(server.Store().snapshot, current)
            snapshots[server.LEGACY_CACHE] = {
                **legacy, "assets": {**legacy["assets"], "eth": {"history": [row], "valuationVersion": 2}},
            }
            self.assertEqual(server.Store().snapshot, current)

    def test_loads_freshest_seed_or_cache(self):
        older = {"updatedAt": "2026-11-23T06:00:00+00:00", "assets": {}, "errors": {}}
        newer = {**older, "updatedAt": "2026-11-23T01:30:00-05:00"}
        snapshots = {server.SEED: newer, server.CACHE: older, server.LEGACY_CACHE: older}
        with patch("server.read_json", side_effect=snapshots.__getitem__):
            self.assertEqual(server.Store().snapshot, newer)
            snapshots.update({server.SEED: older, server.CACHE: newer})
            self.assertEqual(server.Store().snapshot, newer)
            snapshots.update({server.CACHE: older, server.LEGACY_CACHE: newer})
            self.assertEqual(server.Store().snapshot, newer)

    def test_corrupt_cache_falls_back_to_seed(self):
        seed = {"updatedAt": "2026-11-23T06:00:00Z", "assets": {}, "errors": {}}
        cache = {**seed, "updatedAt": "2026-11-24T06:00:00Z"}
        with TemporaryDirectory() as directory:
            path = Path(directory) / "cache.json"
            seed_path = Path(directory) / "snapshot.json"
            seed_path.write_text(json.dumps(seed), encoding="utf-8")
            with patch.multiple(server, CACHE=path, LEGACY_CACHE=Path(directory) / "old.json", SEED=seed_path):
                for content in (b"", b"[", b"[]", b"\xff", json.dumps({**cache, "updatedAt": "invalid"}).encode(),
                                json.dumps({**cache, "assets": {"bnb": {"history": [None]}}}).encode(),
                                json.dumps({**cache, "assets": {"bnb": {"quote": {"price": float('nan')}}}}).encode()):
                    with self.subTest(content=content), self.assertLogs("defi-valuation", level="WARNING"):
                        path.write_bytes(content)
                        self.assertEqual(server.Store().snapshot, seed)

    def test_save_uses_distinct_files_and_rejects_nan_without_replacing_cache(self):
        with TemporaryDirectory(dir=server.CACHE.parent, suffix=".tmp") as directory:
            path = Path(directory) / "cache.json"
            server.save_json(path, {"value": 1})
            with self.assertRaises(ValueError):
                server.save_json(path, {"value": float("nan")})
            with patch.object(Path, "replace", side_effect=PermissionError("write failed")):
                with self.assertRaises(PermissionError):
                    server.save_json(path, {"value": -1})
            self.assertEqual(list(Path(directory).iterdir()), [path])
            self.assertEqual(server.read_json(path), {"value": 1})

            before_replace = Barrier(2)
            temp_files, seen_lock = set(), Lock()
            replace = Path.replace

            def together(temp_path, target):
                with seen_lock:
                    first_attempt = temp_path not in temp_files
                    temp_files.add(temp_path)
                if first_attempt:
                    before_replace.wait(timeout=3)
                return replace(temp_path, target)

            with patch.object(Path, "replace", together), ThreadPoolExecutor(2) as workers:
                writes = [workers.submit(server.save_json, path, {"value": i}) for i in (2, 3)]
                for write in writes:
                    write.result(timeout=5)
            self.assertEqual(len(temp_files), 2)
            self.assertEqual(list(Path(directory).iterdir()), [path])
            self.assertIn(server.read_json(path)["value"], (2, 3))

    def test_save_retries_transient_windows_rename_conflict(self):
        sharing_error = PermissionError("concurrent replace")
        sharing_error.winerror = 5
        replace = Path.replace
        attempts = []

        def replace_after_conflict(temp, target):
            attempts.append(temp)
            if len(attempts) == 1:
                raise sharing_error
            return replace(temp, target)

        with TemporaryDirectory(dir=server.CACHE.parent, suffix=".tmp") as directory:
            path = Path(directory) / "cache.json"
            server.save_json(path, {"value": 1})
            with patch.object(Path, "replace", replace_after_conflict), patch("server.sleep") as pause:
                server.save_json(path, {"value": 2})
            self.assertEqual(server.read_json(path), {"value": 2})
            self.assertEqual(attempts[0], attempts[1])
            pause.assert_called_once()

    def test_cooldown_reports_remaining_time_and_avoids_second_call(self):
        snapshot = {"assets": {}, "errors": {}}
        store = server.Store()
        with (
            patch("server.monotonic", side_effect=[100, 101, 111]),
            patch("server.refresh_snapshot", return_value=(snapshot, True)) as fetch,
            patch("server.save_json") as save,
        ):
            self.assertEqual(store.refresh(), (snapshot, 0))
            self.assertEqual(store.refresh(), (snapshot, 80))

        fetch.assert_called_once()
        save.assert_called_once()

    def test_failed_refresh_keeps_cache_but_returns_attempt_errors(self):
        store = server.Store()
        snapshot = {**store.snapshot, "errors": {"quotes": "upstream timeout"}}
        with (
            patch("server.refresh_snapshot", return_value=(snapshot, False)),
            patch("server.save_json") as save,
        ):
            self.assertEqual(store.refresh(), (snapshot, 0))
            self.assertGreater(store.refresh()[1], 0)
        self.assertEqual(store.snapshot, snapshot)
        save.assert_not_called()

    def test_local_refresh_errors_allow_immediate_retry(self):
        store = server.Store()
        previous = store.snapshot
        snapshot = {**previous, "updatedAt": "2026-12-01T08:00:00Z"}
        with (
            patch("server.monotonic", return_value=100),
            patch("server.refresh_snapshot", side_effect=[ValueError("invalid burns"), (snapshot, True), (snapshot, True)]),
            patch("server.save_json", side_effect=[OSError("write failed"), None]),
        ):
            with self.assertRaisesRegex(ValueError, "invalid burns"):
                store.refresh()
            self.assertIs(store.snapshot, previous)
            with self.assertRaisesRegex(OSError, "write failed"):
                store.refresh()
            self.assertIs(store.snapshot, previous)
            self.assertEqual(store.refresh(), (snapshot, 0))
            self.assertEqual(store.refresh(), (snapshot, server.REFRESH_INTERVAL))

    def test_concurrent_refresh_returns_current_snapshot_without_waiting(self):
        store = server.Store()
        previous = store.snapshot
        snapshot = {**previous, "errors": {"quotes": "timeout"}}
        started, release = Event(), Event()

        def refresh(_):
            started.set()
            self.assertTrue(release.wait(timeout=5))
            return snapshot, False

        with patch("server.refresh_snapshot", side_effect=refresh), ThreadPoolExecutor(2) as workers:
            first = workers.submit(store.refresh)
            try:
                self.assertTrue(started.wait(timeout=2))
                second = workers.submit(store.refresh)
                self.assertEqual(second.result(timeout=2), (previous, None))
            finally:
                release.set()
            self.assertEqual(first.result(timeout=2), (snapshot, 0))


class HandlerTest(unittest.TestCase):
    def setUp(self):
        self.snapshot = {
            "assets": {key: {
                "history": [{"date": "2026-11-22", "price": 2, "cap": 20, "annual": 2, "pe": 10}],
                "valuationVersion": 2,
                "quote": {"at": at, "price": 4, "fdv": 40},
            } for key, at in {"bnb": "2026-11-23T01:00:00Z", "aave": "2026-11-23T01:00:00+03:00"}.items()},
            "errors": {},
        }
        self.httpd = SimpleNamespace(store=Mock(snapshot=self.snapshot, offline_history={}))

    def request(self, method, path, **headers):
        request = [f"{method} {path} HTTP/1.1", *[f"{key}: {value}" for key, value in headers.items()]]
        received = BytesIO(("\r\n".join(request) + "\r\n\r\n").encode("ascii"))
        sent = BytesIO()
        socket = Mock(makefile=Mock(return_value=received), sendall=sent.write)
        with patch.object(server.Handler, "log_message"):
            server.Handler(socket, ("127.0.0.1", 0), self.httpd)
        with HTTPResponse(Mock(makefile=Mock(return_value=BytesIO(sent.getvalue())))) as response:
            response.begin()
            return response.status, dict(response.getheaders()), response.read()

    def test_get_rewrites_detail_route_and_returns_public_valuation(self):
        status, _, body = self.request("GET", "/pe-list.html?asset=bnb")
        self.assertEqual(status, 200)
        self.assertIn(b'<script src="/app.js"', body)
        copy = body.decode("utf-8")
        self.assertIn("至少 30 个有效日", copy)
        self.assertIn("90 日持有人收入", copy)
        self.assertNotIn("低于 10% 时标记回馈暂停", copy)
        status, headers, body = self.request("GET", "/api/valuation?view=summary")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        assets = json.loads(body)["assets"]
        for span in ("365", "0"):
            self.assertEqual(assets["bnb"]["latest"][span]["price"], 4)
            self.assertIsNone(assets["bnb"]["latest"][span]["fdvPe"])
            self.assertEqual(assets["aave"]["latest"][span]["price"], 2)
            self.assertIsNone(assets["aave"]["latest"][span]["quoteAt"])

    def test_removed_assets_are_excluded_from_cached_valuations_and_errors(self):
        assets = self.snapshot["assets"]
        retired = ("eth", "morpho", "pump")
        assets.update({key: assets["aave"] for key in retired})
        self.snapshot["errors"] = {
            **{f"{key}:market": "rate limited" for key in retired},
            "ldo:holders": "timeout", "quotes": "partial",
        }

        status, _, body = self.request("GET", "/api/valuation")

        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(set(payload["assets"]), {"hype", "uni", "aave", "ldo", "sky", "jup", "bnb", "pendle"})
        self.assertEqual(payload["errors"], {"ldo:holders": "timeout", "quotes": "partial"})
        self.assertTrue(set(retired).issubset(assets))

    def test_cold_start_displays_rebuilt_seed_valuations_without_writing_a_cache(self):
        end = date(2026, 11, 22)
        rows = [
            {"date": (end - timedelta(days=i)).isoformat(), "price": 2, "cap": 73000,
             "annual": 3650, "pe": 20, "daily": 20}
            for i in range(364, -1, -1)
        ]
        quote = {"at": "2026-11-23T06:00:00Z", "price": 2, "cap": 73000}
        seed = {
            "updatedAt": quote["at"], "errors": {},
            "assets": {key: {"history": rows, "quote": quote} for key in ("hype", "uni", "bnb", "aave", "pendle")},
        }
        with TemporaryDirectory(dir=server.CACHE.parent, suffix=".tmp") as directory:
            path = Path(directory)
            seed_path = path / "snapshot.json"
            server.save_json(seed_path, seed)
            with patch.multiple(server, SEED=seed_path, CACHE=path / "cache-v2.json", LEGACY_CACHE=path / "cache.json"):
                self.httpd.store = server.Store()
                status, _, body = self.request("GET", "/api/valuation")
            self.assertEqual(list(path.iterdir()), [seed_path])
        self.assertEqual(status, 200)
        assets = json.loads(body)["assets"]
        for key in ("hype", "bnb", "aave", "pendle"):
            with self.subTest(asset=key):
                summary = assets[key]["latest"]["365"]
                self.assertEqual(summary["date"], end.isoformat())
                self.assertIsNone(summary["action"])
        self.assertIsNone(assets["uni"]["latest"]["365"])
        self.assertIsNotNone(assets["uni"]["quote"])
        self.assertNotIn("valuationVersion", self.httpd.store.snapshot["assets"]["aave"])

    def test_post_checks_route_and_browser_origin(self):
        self.assertEqual(self.request("POST", "/api/unknown")[0], 404)
        for site in ("same-site", "cross-site"):
            self.assertEqual(self.request("POST", "/api/refresh", **{"Sec-Fetch-Site": site})[0], 403)
        for origin in ("null", "http://localhost:8000", "http://valuation.example"):
            self.assertEqual(self.request("POST", "/api/refresh", Host="valuation.example", Origin=origin,
                                          **{"X-Forwarded-Proto": "https"})[0], 403)
        self.httpd.store.refresh.assert_not_called()

    def test_post_uses_first_forwarded_protocol_with_normalized_case_and_spacing(self):
        self.httpd.store.refresh.return_value = (self.snapshot, 0)
        for forwarded_proto, expected_status in (("https, http", 200), ("HTTPS", 200),
                                                 ("HTTPS , http", 200), ("http, https", 403)):
            with self.subTest(forwarded_proto=forwarded_proto):
                status, _, _ = self.request("POST", "/api/refresh", Host="valuation.example",
                                            Origin="https://valuation.example",
                                            **{"X-Forwarded-Proto": forwarded_proto})
                self.assertEqual(status, expected_status)
        self.assertEqual(self.httpd.store.refresh.call_count, 3)

    def test_post_returns_cached_response_during_cooldown_or_active_refresh(self):
        for retry_after, expected_status in ((16, 200), (None, 202)):
            self.httpd.store.refresh.return_value = (self.snapshot, retry_after)
            status, headers, body = self.request("POST", "/api/refresh?view=summary", Host="valuation.example",
                                                 Origin="https://valuation.example",
                                                 **{"Sec-Fetch-Site": "same-origin", "X-Forwarded-Proto": "https"})
            self.assertEqual(status, expected_status)
            self.assertEqual(headers.get("X-Refresh-Retry-After"), str(retry_after) if retry_after else None)
            self.assertIn("assets", json.loads(body))

    def test_post_returns_json_error_for_store_or_public_snapshot_failure(self):
        for error in (OSError("write failed"), ValueError("invalid value")):
            self.httpd.store.refresh.side_effect = error
            with self.assertLogs("defi-valuation", level="ERROR"):
                status, _, body = self.request("POST", "/api/refresh")
            self.assertEqual(status, 500)
            self.assertIn("error", json.loads(body))
        self.httpd.store.refresh.side_effect = None
        self.httpd.store.refresh.return_value = ({"assets": {
            "bnb": {"history": [{}], "valuationVersion": 2},
        }}, 0)
        with self.assertLogs("defi-valuation", level="ERROR"):
            status, _, body = self.request("POST", "/api/refresh")
        self.assertEqual(status, 500)
        self.assertIn("error", json.loads(body))


class SnapshotCommandTest(unittest.TestCase):
    def test_fetch_failure_keeps_existing_seed(self):
        cached = {
            "assets": {"aave": {"history": [{"date": "2026-11-22"}], "quote": {"price": 2}}},
            "errors": {"quotes": "upstream timeout"},
        }
        with (
            patch("sys.argv", ["server.py", "--fetch"]),
            patch("server.refresh_snapshot", return_value=(cached, False)),
            patch("server.save_json") as save,
            redirect_stdout(StringIO()),
            redirect_stderr(StringIO()),
            self.assertRaises(SystemExit) as stopped,
        ):
            server.main()

        self.assertEqual(stopped.exception.code, 1)
        save.assert_not_called()


if __name__ == "__main__":
    unittest.main()
