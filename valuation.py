from bisect import bisect_left
from datetime import date, datetime, timedelta, timezone
from math import floor, isfinite

DAY = timedelta(days=1)
UNI_FEE_START = date(2025, 12, 29)
MIN_RANK_SAMPLES = 30
HOLDER_BASIS = {"hype", "uni", "pendle", "sky", "jup"}
ASSETS = {
    "hype": ("HYPE", "Hyperliquid", "hyperliquid", "hyperliquid", "365 日持有人收入"),
    "uni": ("UNI", "Uniswap", "uniswap", "uniswap", "90 日费用销毁年化"),
    "bnb": ("BNB", "BNB Chain", "binancecoin", "bsc", "最近四次 Auto-Burn + 365 日 Gas 销毁"),
    "aave": ("AAVE", "Aave", "aave", "aave", "365 日 DAO 协议收入"),
    "pendle": ("PENDLE", "Pendle Finance", "pendle", "pendle", "365 日持有人收入"),
    "ldo": ("LDO", "Lido DAO", "lido-dao", "lido", "365 日 DAO 回购前收入"),
    "sky": ("SKY", "Sky", "sky", "sky", "365 日实际回购额"),
    "jup": ("JUP", "Jupiter", "jupiter-exchange-solana", "jupiter", "365 日实际回购额"),
}


def valid(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and isfinite(value)


def series_market(payload, today):
    def closes(points):
        result = {}
        for stamp, value in points:
            if stamp % 86400000 or not valid(value) or value <= 0:
                continue
            day = datetime.fromtimestamp(stamp / 1000, timezone.utc).date() - DAY
            if day < today:
                result[day] = value
        return result

    prices = closes(payload["prices"])
    caps = closes(payload["market_caps"])
    return {day: (prices[day], caps[day]) for day in prices.keys() & caps.keys()}


def series_revenue(payload, *, allow_negative=False):
    chart = payload["totalDataChart"]
    if not chart:
        raise ValueError("DefiLlama 日序列为空")
    return {
        datetime.fromtimestamp(stamp, timezone.utc).date(): value
        for stamp, value in chart
        if valid(value) and (allow_negative or value >= 0)
    }


def series_sky_buybacks(payload):
    if not isinstance(payload, dict) or payload.get("success") is not True:
        raise ValueError("Sky 回购接口返回失败")
    rows = payload.get("data")
    if not isinstance(rows, list):
        raise ValueError("Sky 回购日线格式无效")
    totals = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        amount, raw_day = row.get("usds_amount"), row.get("date")
        if isinstance(amount, bool) or not isinstance(amount, (str, int, float)) or not isinstance(raw_day, str):
            continue
        try:
            day = date.fromisoformat(raw_day)
            usd = float(amount)
        except (ValueError, OverflowError):
            continue
        if day.isoformat() != raw_day or not valid(usd) or usd < 0:
            continue
        # Rows are whole-day totals. Let the cache fill conflicting dates.
        if day in totals and totals[day] != usd:
            totals[day] = None
        else:
            totals[day] = usd
    result = {day: usd for day, usd in totals.items() if usd is not None}
    if not result:
        raise ValueError("Sky 回购接口没有有效日线")
    return result


def window_sum(series, end, size):
    values = [series.get(end - offset * DAY) for offset in range(size)]
    return sum(values) if all(value is not None for value in values) else None


def payout_ratio(revenue, holders, end, size):
    collected = window_sum(revenue, end, size)
    returned = window_sum(holders, end, size)
    if collected is not None and collected > 0 and returned is not None:
        return returned / collected
    return None


def annualized(series, end, days):
    total = window_sum(series, end, days)
    if total is None or days == 365:
        return total
    return total * 365 / days


def mint_rows(asset, market, revenue, holders, burns):
    basis = holders if asset in HOLDER_BASIS else revenue
    days = 90 if asset == "uni" else 365
    if asset == "bnb":
        burns = sorted(burns)
    rows = []
    for day, (price, cap) in sorted(market.items()):
        if asset == "uni" and day - (days - 1) * DAY < UNI_FEE_START:
            continue
        annual = annualized(basis, day, days)
        if annual is None:
            continue
        if asset == "bnb":
            executed = [(when, usd) for when, usd in burns if when <= day]
            if len(executed) < 4:
                continue
            annual += sum(usd for _, usd in executed[-4:])
        if annual <= 0:
            continue
        row = {
            "date": day.isoformat(),
            "price": price,
            "cap": cap,
            "annual": annual,
            "pe": cap / annual,
            "daily": basis.get(day),
            "payout30": None if asset == "bnb" else payout_ratio(revenue, holders, day, 30),
            "payout365": None if asset == "bnb" else payout_ratio(revenue, holders, day, 365),
        }
        if asset in {"aave", "sky", "jup"}:
            row["annual30"] = annualized(basis, day, 30)
            row["annual90"] = annualized(basis, day, 90)
        rows.append(row)
    return rows


def quantile(sorted_values, fraction):
    index = (len(sorted_values) - 1) * fraction
    left = floor(index)
    right = min(left + 1, len(sorted_values) - 1)
    return sorted_values[left] + (sorted_values[right] - sorted_values[left]) * (index - left)


def weekly_signal(rank, recent_ranks):
    if rank >= 80:
        return "sell", (2, 3, 5, 8)[min(floor((rank - 80) / 5), 3)]
    if rank >= 70:
        for previous in recent_ranks:
            if previous >= 80:
                return "hold", 0
            if previous < 70:
                break
    return "buy", (300, 200, 150, 125, 100, 75, 50, 25)[floor(rank / 10)]


def summarize(rows, quote, days):
    if not rows:
        return None
    close = rows[-1]
    day = date.fromisoformat(close["date"])
    earliest = (day - (days - 1) * DAY).isoformat() if days else rows[0]["date"]
    included = [row for row in rows if row["date"] >= earliest]
    values = sorted(row["pe"] for row in included)
    price = quote["price"] if quote else close["price"]
    cap = quote.get("cap") if quote else close["cap"]
    if not valid(cap) or cap <= 0:
        cap = close["cap"] * (price / close["price"])
    pe = cap / close["annual"]

    def rank_of(value):
        return bisect_left(values, value) * 100 / len(values)

    rank, action, weight = None, None, 0
    bands, span = [], []
    if len(included) >= MIN_RANK_SAMPLES:
        rank = rank_of(pe)
        action, weight = weekly_signal(rank, (rank_of(row["pe"]) for row in reversed(included)))
        bands = [quantile(values, p) for p in (0.2, 0.5, 0.8)]
        span = [values[0], values[-1]]
    month_ago = (day - 30 * DAY).isoformat()
    oldest = (day - 32 * DAY).isoformat()
    previous = next((row for row in reversed(rows) if oldest <= row["date"] <= month_ago), None)
    fdv = quote.get("fdv") if quote else None
    return {
        **close,
        "close": close["price"],
        "closePe": close["pe"],
        "pe": pe,
        "price": price,
        "cap": cap,
        "fdvPe": fdv / close["annual"] if valid(fdv) and fdv > 0 else None,
        "quoteAt": quote.get("at") if quote else None,
        "change24": quote.get("change") if quote else None,
        "price30": (price / previous["price"] - 1) * 100 if previous else None,
        "pe30": (pe / previous["pe"] - 1) * 100 if previous else None,
        "rank": rank,
        "samples": len(included),
        "from": included[0]["date"],
        "bands": bands,
        "range": span,
        "action": action,
        "weight": weight,
    }
