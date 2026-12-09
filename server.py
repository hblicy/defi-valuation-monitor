import argparse
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from functools import partial
from http import HTTPStatus
from http.client import HTTPException
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from math import ceil
from pathlib import Path
from random import uniform
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from valuation import (
    ASSETS, DAY, HOLDER_BASIS, mint_rows, series_market, series_revenue, series_sky_buybacks, summarize, valid,
)

BASE = Path(__file__).resolve().parent
STATIC = BASE / "web"
SEED = BASE / "data" / "snapshot.json"
LEGACY_CACHE = BASE / "data" / "cache.json"
CACHE = BASE / "data" / "cache-v2.json"
VALUATION_VERSION = 2
GECKO = "https://api.coingecko.com/api/v3"
LLAMA = "https://api.llama.fi/summary/fees"
SKY_BUYBACK_HISTORY = "https://sky.data.blockanalitica.com/internal/buyback/historic/?days_ago=800"
REFRESH_INTERVAL = 90
GECKO_INTERVAL = 2
BNB_BURN_WARNING_DAYS = 110
LOG = logging.getLogger("defi-valuation")
gecko_lock = Lock()
last_gecko_request = float("-inf")


def read_json(path):
    def finite_number(value):
        number = float(value)
        if not valid(number):
            raise ValueError(f"无效的 JSON 数值 {value}")
        return number

    return json.loads(path.read_text(encoding="utf-8"), parse_float=finite_number, parse_constant=finite_number)


def utc_timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def load_snapshot(path):
    snapshot = read_json(path)
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("updatedAt"), str):
        raise ValueError("快照缺少有效的更新时间")
    updated_at = utc_timestamp(snapshot["updatedAt"])
    assets, errors = snapshot.get("assets"), snapshot.get("errors")
    if not isinstance(assets, dict) or not isinstance(errors, dict) or any(
        not isinstance(reason, str) for reason in errors.values()
    ):
        raise ValueError("快照的币种数据或更新状态格式错误")
    for key, asset in assets.items():
        if not isinstance(asset, dict) or not isinstance(asset.get("history", []), list):
            raise ValueError(f"{key} 历史数据格式错误")
        previous_day = ""
        for row in asset.get("history", []):
            if not isinstance(row, dict) or not isinstance(row.get("date"), str):
                raise ValueError(f"{key} 历史数据缺少日期")
            day = row["date"]
            if date.fromisoformat(day).isoformat() != day or day <= previous_day:
                raise ValueError(f"{key} 历史日期无效或排序错误")
            if not all(valid(row.get(field)) and row[field] > 0 for field in ("price", "cap", "annual", "pe")):
                raise ValueError(f"{key} {day} 历史估值数值错误")
            if any(row.get(field) is not None and not valid(row[field])
                   for field in ("daily", "payout30", "payout365", "annual30", "annual90")):
                raise ValueError(f"{key} {day} 历史回馈数值错误")
            previous_day = day
        quote = asset.get("quote")
        if quote is None:
            continue
        if (not isinstance(quote, dict) or not isinstance(quote.get("at"), str)
                or not valid(quote.get("price")) or quote["price"] <= 0
                or any(quote.get(field) is not None and not valid(quote[field]) for field in ("cap", "fdv", "change"))):
            raise ValueError(f"{key} 报价格式错误")
        utc_timestamp(quote["at"])
    return updated_at, snapshot


def save_json(path, value):
    body = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp") as directory:
        temp = Path(directory) / path.name
        temp.write_text(body, encoding="utf-8")
        for delay in (0.02, 0.06, 0.15, None):
            try:
                temp.replace(path)
                break
            except PermissionError as error:
                # Two Windows renames targeting the same file can briefly conflict.
                if delay is None or getattr(error, "winerror", None) not in (5, 32, 33):
                    raise
                sleep(delay)


def request_json(request):
    def open_json():
        with urlopen(request, timeout=12) as response:
            return json.load(response)

    if request.host != urlsplit(GECKO).netloc:
        return open_json()
    global last_gecko_request
    with gecko_lock:
        remaining = GECKO_INTERVAL - (monotonic() - last_gecko_request)
        if remaining > 0:
            sleep(remaining)
        last_gecko_request = monotonic()
        return open_json()


def fetch_json(url):
    request = Request(url, headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"})
    for backoff in (2, 6, None):
        try:
            return request_json(request)
        except HTTPError as error:
            if backoff is None or (error.code != HTTPStatus.TOO_MANY_REQUESTS and not 500 <= error.code <= 599):
                raise
            retry_after = (error.headers or {}).get("Retry-After", "")
            if retry_after.isdecimal():
                backoff = min(20, max(backoff, int(retry_after)))
            error.close()
        except (URLError, TimeoutError, ConnectionError, HTTPException):
            if backoff is None:
                raise
        sleep(backoff + uniform(0, 0.75))


def market_quotes(payload):
    result = {}
    for row in payload:
        price = row["current_price"]
        if not valid(price) or price <= 0 or not row["last_updated"]:
            continue
        at = row["last_updated"]
        if not isinstance(at, str):
            continue
        try:
            utc_timestamp(at)
        except (ValueError, OverflowError):
            continue
        cap, fdv, change = row["market_cap"], row["fully_diluted_valuation"], row["price_change_percentage_24h"]
        result[row["id"]] = {
            "price": price, "cap": cap if valid(cap) and cap > 0 else None,
            "fdv": fdv if valid(fdv) and fdv > 0 else None,
            "at": at, "change": change if valid(change) else None,
        }
    if not result:
        raise ValueError("CoinGecko 未返回有效报价")
    return result


def quarterly_burns():
    burns = []
    for day, usd, _ in read_json(BASE / "bnb-burns.json"):
        if not valid(usd) or usd <= 0:
            raise ValueError(f"季度销毁金额无效 [{day}]")
        burns.append((date.fromisoformat(day), usd))
    return burns


def cached_daily(rows, *, allow_negative=False):
    return {date.fromisoformat(row["date"]): row["daily"]
            for row in rows if valid(row.get("daily")) and (allow_negative or row["daily"] >= 0)}


def cached_market(rows):
    return {date.fromisoformat(row["date"]): (row["price"], row["cap"]) for row in rows}


def refresh_snapshot(previous):
    now = datetime.now(timezone.utc)
    burns = quarterly_burns()
    completed_burns = [day for day, _ in burns if day <= now.date()]
    requests = {}
    ids = ",".join(config[2] for config in ASSETS.values())
    requests["quotes"] = (f"{GECKO}/coins/markets?{urlencode({'vs_currency': 'usd', 'ids': ids}, safe=',')}", market_quotes)
    for key, (_, _, gecko, slug, _) in ASSETS.items():
        requests[f"{key}:market"] = (
            f"{GECKO}/coins/{gecko}/market_chart?vs_currency=usd&days=365",
            lambda payload: series_market(payload, now.date()),
        )
        revenue_parser = partial(series_revenue, allow_negative=True) if key == "ldo" else series_revenue
        requests[f"{key}:revenue"] = (f"{LLAMA}/{slug}?dataType=dailyRevenue", revenue_parser)
        if key == "sky":
            requests[f"{key}:holders"] = (SKY_BUYBACK_HISTORY, series_sky_buybacks)
        elif key != "bnb":
            holder_slug = "jupiter-aggregator" if key == "jup" else slug
            requests[f"{key}:holders"] = (f"{LLAMA}/{holder_slug}?dataType=dailyHoldersRevenue", series_revenue)

    def fetch(item):
        key, (url, parser) = item
        try:
            result = parser(fetch_json(url))
            if not result:
                raise ValueError("接口返回空序列")
            return key, result, None
        except (OSError, HTTPException, ValueError, TypeError, KeyError, OverflowError) as error:
            reason = str(error) or type(error).__name__
            LOG.warning("%s 更新失败 [%s]: %s", key, url, reason)
            return key, None, reason

    results, errors = {}, {}
    with ThreadPoolExecutor(max_workers=8) as workers, ThreadPoolExecutor(max_workers=1) as gecko_worker:
        futures = []
        for item in requests.items():
            url, _ = item[1]
            worker = gecko_worker if url.startswith(f"{GECKO}/") else workers
            futures.append(worker.submit(fetch, item))
        for future in futures:
            key, result, error = future.result()
            if error:
                errors[key] = error
            else:
                results[key] = result

    assets, updated = {}, False
    for key, (_, _, gecko, _, _) in ASSETS.items():
        old = previous.get("assets", {}).get(key, {})
        old_rows = old.get("history", [])
        legacy = old.get("valuationVersion") != VALUATION_VERSION
        history = {} if legacy else {row["date"]: row for row in old_rows}
        market = results.get(f"{key}:market")
        revenue = results.get(f"{key}:revenue", {} if key in {"sky", "jup"} else None)
        optional_holders = key in {"aave", "bnb", "ldo"}
        holders = results.get(f"{key}:holders", {} if optional_holders else None)
        if legacy and old_rows:
            # The close and circulating cap can be reused across valuation formulas.
            closes = cached_market(old_rows)
            closes.update(market or {})
            market = closes
        if market and revenue is not None and holders is not None:
            # Legacy UNI stored protocol revenue where the current formula needs holder revenue.
            if key != "uni" or not legacy:
                cached = cached_daily(old_rows, allow_negative=key == "ldo")
                if key in HOLDER_BASIS:
                    holders = {**cached, **holders}
                else:
                    revenue = {**cached, **revenue}
            rows = mint_rows(key, market, revenue, holders, burns)
            history.update((row["date"], row) for row in rows)
            updated = updated or bool(rows)
            if not rows:
                errors[f"{key}:valuation"] = "没有足够的连续收入记录和收盘行情计算新口径估值"
            elif (now.date() - date.fromisoformat(rows[-1]["date"])).days > 2:
                errors[f"{key}:valuation"] = "回馈数据尚未覆盖最近两个 UTC 自然日"
        quote = results.get("quotes", {}).get(gecko)
        updated = updated or quote is not None
        if quote is None and "quotes" in results:
            errors[f"{key}:quote"] = "行情响应缺少该币种"
        if key == "bnb":
            if len(completed_burns) < 4:
                errors["bnb:burn"] = "季度销毁记录不足 4 笔"
            elif (now.date() - max(completed_burns)).days > BNB_BURN_WARNING_DAYS:
                errors["bnb:burn"] = "季度销毁记录待更新"
        asset = {**old, "quote": quote or old.get("quote"), "history": old_rows}
        if history:
            asset["history"] = [row for _, row in sorted(history.items())]
            asset["valuationVersion"] = VALUATION_VERSION
        assets[key] = asset
    if not updated:
        return {**previous, "errors": errors}, False
    return {"updatedAt": now.isoformat(), "assets": assets, "errors": errors}, True


def offline_valuations(snapshot):
    valuations = {}
    for key, data in snapshot.get("assets", {}).items():
        rows = data.get("history", [])
        if key not in ASSETS or key == "uni" or data.get("valuationVersion") == VALUATION_VERSION or len(rows) < 365:
            continue
        daily = cached_daily(rows, allow_negative=key == "ldo")
        if len(daily) < 365:
            continue
        earliest = min(daily) + 364 * DAY
        market = {day: close for day, close in cached_market(rows).items() if day >= earliest}
        burns = []
        if key == "bnb":
            try:
                burns = quarterly_burns()
            except (OSError, ValueError, TypeError) as error:
                LOG.warning("无法读取季度销毁记录，跳过 BNB 离线估值: %s", error)
                continue
        revenue, holders = ({}, daily) if key in HOLDER_BASIS else (daily, {})
        rebuilt = mint_rows(key, market, revenue, holders, burns)
        cached_rows = {row["date"]: row for row in rows}
        for row in rebuilt:
            original = cached_rows[row["date"]]
            row["payout30"] = original.get("payout30")
            row["payout365"] = original.get("payout365")
        valuations[key] = rebuilt
    return valuations


def public_snapshot(snapshot, offline_history=None):
    assets = {}
    errors = {source: reason for source, reason in snapshot.get("errors", {}).items()
              if ":" not in source or source.split(":", 1)[0] in ASSETS}
    for key, (symbol, name, _, slug, basis) in ASSETS.items():
        data = snapshot.get("assets", {}).get(key, {})
        history, quote = data.get("history", []), data.get("quote")
        if history and data.get("valuationVersion") != VALUATION_VERSION:
            history = (offline_history or {}).get(key, [])
            reason = "已用缓存日线重算，等待联网刷新历史" if history else "历史估值等待按新口径刷新"
            errors.setdefault(f"{key}:valuation", reason)
        if quote and history and utc_timestamp(quote["at"]).date().isoformat() <= history[-1]["date"]:
            quote = None
        assets[key] = {
            "symbol": symbol, "name": name, "slug": slug, "basis": basis,
            "latest": {str(days): summarize(history, quote, days) for days in (365, 0)},
            "history": history, "quote": quote,
        }
        if key == "bnb":
            for summary in assets[key]["latest"].values():
                if summary:
                    summary["fdvPe"] = None
    return {**snapshot, "assets": assets, "errors": errors}


class Store:
    def __init__(self):
        snapshots = []
        for path in (CACHE, LEGACY_CACHE, SEED):
            try:
                snapshots.append(load_snapshot(path))
            except FileNotFoundError:
                if path == SEED:
                    LOG.warning("离线快照不存在 [%s]", path)
            except (OSError, ValueError, OverflowError) as error:
                LOG.warning("忽略无法读取的估值快照 [%s]: %s", path, error)
        def priority(item):
            timestamp, snapshot = item
            valued = any(data.get("valuationVersion") == VALUATION_VERSION and data.get("history")
                         for key, data in snapshot["assets"].items() if key in ASSETS)
            return valued, timestamp

        self.snapshot = max(snapshots, key=priority)[1] if snapshots else {"assets": {}, "errors": {}}
        self.offline_history = offline_valuations(self.snapshot)
        self.last_attempt = float("-inf")
        self.refreshing = False
        self.lock = Lock()

    def refresh(self):
        with self.lock:
            if self.refreshing:
                return self.snapshot, None
            remaining = REFRESH_INTERVAL - (monotonic() - self.last_attempt)
            if remaining > 0:
                return self.snapshot, ceil(remaining)
            self.refreshing = True
            snapshot = self.snapshot
        finished_at = None
        try:
            candidate, updated = refresh_snapshot(snapshot)
            if updated:
                save_json(CACHE, candidate)
            finished_at = monotonic()
            return candidate, 0
        finally:
            with self.lock:
                if finished_at is not None:
                    self.snapshot = candidate
                    self.last_attempt = finished_at
                self.refreshing = False


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(STATIC), **kwargs)

    def translate_path(self, path):
        if urlsplit(path).path == "/pe-list.html":
            path = "/index.html"
        return super().translate_path(path)

    def send_json(self, value, status=HTTPStatus.OK, *, retry_after=0):
        try:
            body = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (ValueError, TypeError):
            LOG.exception("无法序列化估值响应")
            status = HTTPStatus.INTERNAL_SERVER_ERROR
            body = '{"error":"估值快照格式错误，请查看服务日志。"}'.encode("utf-8")
            retry_after = 0
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if retry_after:
            self.send_header("X-Refresh-Retry-After", str(retry_after))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if urlsplit(self.path).path == "/api/valuation":
            store = self.server.store
            self.send_json(public_snapshot(store.snapshot, store.offline_history))
        else:
            super().do_GET()

    def do_POST(self):
        if urlsplit(self.path).path != "/api/refresh":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        origin = self.headers.get("Origin")
        host = self.headers.get("Host")
        forwarded_proto = self.headers.get("X-Forwarded-Proto", "").partition(",")[0].strip().lower()
        scheme = "https" if forwarded_proto == "https" else "http"
        if (self.headers.get("Sec-Fetch-Site") in {"same-site", "cross-site"}
                or (origin is not None and (not host or origin.lower() != f"{scheme}://{host.lower()}"))):
            self.send_error(HTTPStatus.FORBIDDEN)
            return
        try:
            store = self.server.store
            snapshot, retry_after = store.refresh()
            response = public_snapshot(snapshot, store.offline_history)
        except (OSError, ValueError, KeyError, TypeError, IndexError, OverflowError):
            LOG.exception("无法生成或写入估值快照")
            self.send_json({"error": "估值快照更新失败，请查看服务日志。"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return
        status = HTTPStatus.ACCEPTED if retry_after is None else HTTPStatus.OK
        self.send_json(response, status, retry_after=retry_after)


def main():
    parser = argparse.ArgumentParser(description="链上估值本地服务")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--fetch", action="store_true", help="更新项目自带的离线行情快照")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if args.fetch:
        snapshot, _ = refresh_snapshot(Store().snapshot)
        for key, asset in snapshot["assets"].items():
            history = asset["history"]
            print(f"{key}: {len(history)} valid days, latest {history[-1]['date'] if history else '-'}")
        if snapshot["errors"]:
            failures = ", ".join(snapshot["errors"])
            parser.exit(1, f"Data sources did not refresh ({failures}). Snapshot was not replaced.\n")
        if not all(asset["history"] and asset["quote"] for asset in snapshot["assets"].values()):
            parser.exit(1, "Missing asset history or quote. Snapshot was not replaced.\n")
        save_json(SEED, snapshot)
        return

    with ThreadingHTTPServer(("127.0.0.1", args.port), Handler) as server:
        server.store = Store()
        print(f"http://127.0.0.1:{args.port}/pe-list.html", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
