#!/usr/bin/env python3
"""更新银行板块估值数据：国有大行 / 股份制银行 / 城商行 / 农商行的 PB 与 PB÷ROE 全历史分位。

申万 2021 版银行二级指数只有 2021 年之后的官方估值历史，因此本模块用成分银行自行合成：

- 分组：申万二级行业当前成分（801782/801783/801784/801785），历史上按当时已上市的成分计算。
- 个股 PB：不复权收盘价 ÷ 最近一期“已可得”财报的每股净资产。
  可得日按法定披露截止日：一季报 4/30、中报 8/31、三季报 10/31、年报次年 4/30，避免使用未来数据。
- 个股 ROE：TTM 每股收益 ÷ 每股净资产；TTM EPS = 本期累计 + 上年全年 − 上年同期累计。
- 组 PB：组合总流通市值 ÷ 组合总净资产（市值加权调和平均）。组 ROE：净资产加权。
- PB÷ROE：组 PB ÷ 组 ROE，本质是 TTM 市盈率，用来扣除不同 ROE 时代的影响。

数据：新浪财经（实时行情 + 不复权日线）、东方财富财务摘要、申万宏源成分与官方二级指数估值。

历史数据存在 bank/data/history/ 并提交入库，日常只拉增量：
- 价格：一次批量请求新浪实时行情拿到全部银行的最新收盘价；若存档最后收盘价等于行情里的“昨收”，
  说明没有缺交易日，直接追加一行；对不上（缺日或除息日）才对该股重拉新浪全量日线。
- 财报：只在法定披露截止日（4/30、8/31、10/31）之后重拉一次，拉取日期记在 history/meta.json。
- 成分：每 30 天刷新一次。
单只股票拉取失败时沿用存档，不中断整体构建。
"""
from __future__ import annotations

import argparse
from datetime import date, datetime
import json
from pathlib import Path
import sys
import time
from typing import Any, Callable

import akshare as ak
import numpy as np
import pandas as pd
import requests

ROOT_DIR = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT_DIR / "data"
HISTORY_DIR = DATA_DIR / "history"
META_PATH = HISTORY_DIR / "meta.json"
QUOTE_URL = "https://hq.sinajs.cn/list={}"
OUTPUT_PATH = DATA_DIR / "dashboard-data.js"
SOURCE = "新浪财经（实时行情与不复权日线）；东方财富（财务摘要）；申万宏源（行业成分与官方估值）"

GROUPS = [
    ("801782", "big", "国有大行", "利率、险资与汇金资金流、政策"),
    ("801783", "joint", "股份制银行", "宏观预期、零售与财富管理、资产质量"),
    ("801784", "city", "城商行", "区域经济、信贷增速、地方债风险"),
    ("801785", "rural", "农商行", "区域经济、县域信贷"),
]
START = "20070101"
THRESHOLD = 0.20
MIN_MEMBERS = 3
DEADLINES = [(4, 30), (8, 31), (10, 31)]
OFFLINE = False  # --dashboard-only：只读缓存，不联网

# akshare 1.20.46 起把新浪日线接口改名；两种名字都兼容。
_sina_daily = getattr(ak, "stock_zh_a_hist_sina", None) or getattr(ak, "stock_zh_a_daily")


def log(message: str) -> None:
    print(message, flush=True)


def retry(fn: Callable[..., Any], *args: Any, tries: int = 4, **kwargs: Any) -> Any:
    for attempt in range(tries):
        try:
            return fn(*args, **kwargs)
        except Exception as error:  # 新浪、东财偶发超时或限流
            if attempt == tries - 1:
                raise
            log(f"  retry {attempt + 1}: {type(error).__name__}")
            time.sleep(3 * (attempt + 1))


# ---------- 存档元数据 ----------
def load_meta() -> dict[str, Any]:
    return json.loads(META_PATH.read_text(encoding="utf-8")) if META_PATH.exists() else {"financials": {}}


def save_meta(meta: dict[str, Any]) -> None:
    META_PATH.write_text(json.dumps(meta, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


META: dict[str, Any] = {"financials": {}}


def prefixed(code: str) -> str:
    return ("sh" if code.startswith("6") else "sz") + code


def fetch_quotes(codes: list[str]) -> dict[str, dict[str, Any]]:
    """新浪实时行情批量接口：一次请求拿全部银行的最新价、昨收和行情日期。"""
    if OFFLINE:
        return {}
    try:
        response = retry(requests.get, QUOTE_URL.format(",".join(prefixed(c) for c in codes)),
                         headers={"Referer": "https://finance.sina.com.cn"}, timeout=20)
        response.encoding = "gbk"
    except Exception as error:
        log(f"batch quote failed: {type(error).__name__}; falling back to per-stock history")
        return {}
    quotes = {}
    for line in response.text.strip().splitlines():
        key, _, value = line.partition("=")
        fields = value.strip('";').split(",")
        if len(fields) < 32:
            continue
        try:
            close, prev_close = float(fields[3]), float(fields[2])
        except ValueError:
            continue
        if close > 0:  # 停牌时最新价为 0
            quotes[key[-6:]] = {"date": pd.Timestamp(fields[30]), "close": close, "prevClose": prev_close}
    return quotes


# ---------- 原始数据 ----------
def load_members(refresh: bool) -> pd.DataFrame:
    path = HISTORY_DIR / "members.csv"
    fetched = META.get("membersFetched")
    expired = fetched is None or (date.today() - date.fromisoformat(fetched)).days > 30
    if not OFFLINE and (refresh or not path.exists() or expired):
        rows = []
        try:
            for code, group_id, _, _ in GROUPS:
                frame = retry(ak.index_component_sw, symbol=code)
                rows += [(str(c).zfill(6), n, group_id) for c, n in zip(frame["证券代码"], frame["证券名称"])]
            pd.DataFrame(rows, columns=["code", "name", "group"]).to_csv(path, index=False)
            META["membersFetched"] = date.today().isoformat()
        except Exception as error:
            if not path.exists():
                raise
            log(f"members refresh failed, using cache: {error}")
    return pd.read_csv(path, dtype={"code": str})


def load_prices(code: str, quote: dict[str, Any] | None) -> pd.DataFrame | None:
    path = HISTORY_DIR / f"px_{code}.csv"
    old = pd.read_csv(path, parse_dates=["date"]) if path.exists() else None
    if OFFLINE:
        return old
    if old is not None and quote is not None:
        last = old.iloc[-1]
        if last["date"] >= quote["date"]:
            return old
        if abs(float(last["close"]) - quote["prevClose"]) < 1e-6:  # 没有缺交易日：直接追加一行
            row = pd.DataFrame([{"date": quote["date"], "close": quote["close"], "outstanding_share": last["outstanding_share"]}])
            frame = pd.concat([old, row], ignore_index=True)
            frame.to_csv(path, index=False)
            return frame
    start = START if old is None else (old["date"].max() - pd.Timedelta(days=10)).strftime("%Y%m%d")
    try:
        new = retry(_sina_daily, symbol=prefixed(code), start_date=start, end_date=date.today().strftime("%Y%m%d"))
        new = new[["date", "close", "outstanding_share"]].copy()
        new["date"] = pd.to_datetime(new["date"])
        frame = new if old is None else pd.concat([old[old["date"] < new["date"].min()], new], ignore_index=True)
        frame.to_csv(path, index=False)
        time.sleep(0.3)
        return frame
    except Exception as error:
        log(f"  price fetch failed for {code}: {type(error).__name__}; {'using history' if old is not None else 'skipped'}")
        return old


def last_deadline(today: date) -> date:
    candidates = [date(year, month, day) for year in (today.year - 1, today.year) for month, day in DEADLINES]
    return max(candidate for candidate in candidates if candidate <= today)


def load_financials(code: str) -> pd.DataFrame | None:
    path = HISTORY_DIR / f"fin_{code}.csv"
    fetched = META["financials"].get(code)
    stale = not path.exists() or fetched is None or date.fromisoformat(fetched) < last_deadline(date.today())
    if OFFLINE and not path.exists():
        return None
    if stale and not OFFLINE:
        try:
            raw = retry(ak.stock_financial_abstract, symbol=code)
            raw = raw[raw["选项"] == "常用指标"].drop(columns="选项").set_index("指标")
            frame = raw.loc[["基本每股收益", "每股净资产"]].T
            frame.index = pd.to_datetime(frame.index, format="%Y%m%d")
            frame = frame.apply(pd.to_numeric, errors="coerce").sort_index()
            frame.index.name = "period"
            frame.to_csv(path)
            META["financials"][code] = date.today().isoformat()
            time.sleep(0.3)
        except Exception as error:
            log(f"  financials fetch failed for {code}: {type(error).__name__}; {'using history' if path.exists() else 'skipped'}")
            if not path.exists():
                return None
    frame = pd.read_csv(path, parse_dates=["period"]).set_index("period").sort_index()
    frame = frame[frame["每股净资产"] > 0].copy()
    eps = frame["基本每股收益"]
    ttm: dict[pd.Timestamp, float] = {}
    for period in frame.index:
        if period.month == 12:
            ttm[period] = eps[period]
            continue
        full_year = pd.Timestamp(period.year - 1, 12, 31)
        same_period = pd.Timestamp(period.year - 1, period.month, period.day)
        if full_year in eps.index and same_period in eps.index and pd.notna(eps[full_year]) and pd.notna(eps[same_period]):
            ttm[period] = eps[period] + eps[full_year] - eps[same_period]
    frame["roe"] = pd.Series(ttm) / frame["每股净资产"]
    frame["avail"] = [
        {3: pd.Timestamp(p.year, 4, 30), 6: pd.Timestamp(p.year, 8, 31),
         9: pd.Timestamp(p.year, 10, 31), 12: pd.Timestamp(p.year + 1, 4, 30)}[p.month]
        for p in frame.index
    ]
    return frame


# ---------- 合成 ----------
def stock_daily(members: pd.DataFrame) -> pd.DataFrame:
    parts = []
    quotes = fetch_quotes(list(members["code"]))
    for row in members.itertuples(index=False):
        prices, financials = load_prices(row.code, quotes.get(row.code)), load_financials(row.code)
        if prices is None or financials is None or prices.empty or financials.empty:
            continue
        book = (financials.reset_index().sort_values(["avail", "period"])
                .drop_duplicates("avail", keep="last")[["avail", "每股净资产", "roe"]])
        book["avail"] = book["avail"].astype("datetime64[ns]")
        left = prices.sort_values("date").copy()
        left["date"] = left["date"].astype("datetime64[ns]")
        merged = pd.merge_asof(left, book, left_on="date", right_on="avail", direction="backward")
        merged = merged.dropna(subset=["每股净资产"])
        merged["pb"] = merged["close"] / merged["每股净资产"]
        merged["mv"] = merged["close"] * merged["outstanding_share"]
        merged["code"], merged["name"], merged["group"] = row.code, row.name, row.group
        parts.append(merged[["date", "code", "name", "group", "pb", "roe", "mv"]])
    if not parts:
        raise RuntimeError("no bank data available")
    frame = pd.concat(parts, ignore_index=True)
    frame = frame[(frame["pb"] > 0) & (frame["mv"] > 0)].copy()
    frame["book"] = frame["mv"] / frame["pb"]
    return frame


def group_daily(stocks: pd.DataFrame) -> pd.DataFrame:
    stocks = stocks.copy()
    stocks["book_roe"] = stocks["book"] * stocks["roe"]
    stocks["book_with_roe"] = stocks["book"].where(stocks["roe"].notna())
    grouped = stocks.groupby(["group", "date"]).agg(
        mv=("mv", "sum"), book=("book", "sum"), book_roe=("book_roe", "sum"),
        book_with_roe=("book_with_roe", "sum"), n=("code", "size"),
    ).reset_index()
    grouped["pb"] = grouped["mv"] / grouped["book"]
    grouped["roe"] = grouped["book_roe"] / grouped["book_with_roe"].replace(0, np.nan)
    grouped["pbRoe"] = grouped["pb"] / grouped["roe"]
    return grouped[grouped["n"] >= MIN_MEMBERS][["group", "date", "pb", "roe", "pbRoe", "n"]]


def percentile_of(series: pd.Series, value: float) -> float | None:
    series = series.dropna()
    if series.empty or not np.isfinite(value):
        return None
    return float((series < value).mean())


def official_pb() -> dict[str, dict[str, Any]]:
    """申万官方二级指数 PB，用于对照（口径不同，只看方向与量级）。"""
    try:
        end = date.today()
        frame = retry(ak.index_analysis_daily_sw, symbol="二级行业",
                      start_date=(end - pd.Timedelta(days=10)).strftime("%Y%m%d"), end_date=end.strftime("%Y%m%d"))
        codes = {code for code, *_ in GROUPS}
        frame = frame[frame["指数代码"].astype(str).isin(codes)]
        frame = frame[frame["发布日期"] == frame["发布日期"].max()]
        return {str(c): {"pb": float(p), "date": str(d)[:10]} for c, p, d in zip(frame["指数代码"], frame["市净率"], frame["发布日期"])}
    except Exception as error:
        log(f"official SW PB unavailable: {error}")
        return {}


def rounded(value: Any, digits: int = 4) -> float | None:
    return round(float(value), digits) if value is not None and np.isfinite(value) else None


def weekly_history(series: pd.DataFrame) -> list[dict[str, Any]]:
    weekly = series.set_index("date").resample("W-FRI").last().dropna(subset=["pb"])
    if weekly.index[-1] != series["date"].iloc[-1]:
        weekly = weekly.iloc[:-1]
    weekly = pd.concat([weekly, series.set_index("date").iloc[[-1]]])
    return [
        {"date": d.date().isoformat(), "pb": rounded(r.pb), "roe": rounded(r.roe), "pbRoe": rounded(r.pbRoe, 3), "n": int(r.n)}
        for d, r in weekly.iterrows()
    ]


def build_dashboard(stocks: pd.DataFrame, groups: pd.DataFrame) -> dict[str, Any]:
    official = {} if OFFLINE else official_pb()
    as_of = groups["date"].max()
    output = []
    for code, group_id, name, drivers in GROUPS:
        series = groups[groups["group"] == group_id].sort_values("date").reset_index(drop=True)
        if series.empty:
            continue
        current = series.iloc[-1]
        indexed = series.set_index("date")

        def change(days: int) -> float | None:
            past = indexed["pb"][indexed.index <= indexed.index[-1] - pd.Timedelta(days=days)]
            return rounded(current["pb"] / past.iloc[-1] - 1) if len(past) else None

        roe_year_ago = indexed["roe"][indexed.index <= indexed.index[-1] - pd.Timedelta(days=365)].dropna()
        pb_pct = percentile_of(indexed["pb"], current["pb"])
        pb_pct_2014 = percentile_of(indexed.loc["2014":, "pb"], current["pb"])
        pb_roe_pct = percentile_of(indexed["pbRoe"], current["pbRoe"])
        w1, w4 = change(7), change(28)
        flags = []
        if pb_pct is not None and pb_roe_pct is not None and pb_pct <= THRESHOLD and pb_roe_pct <= THRESHOLD:
            flags.append({"level": "strong", "label": "深入看", "note": "PB 与 PB÷ROE 都在历史最低 20%"})
        elif pb_pct is not None and pb_pct <= THRESHOLD:
            flags.append({"level": "watch", "label": "PB低位", "note": "PB 低，但按 ROE 调整后不低：便宜可能来自 ROE 下滑"})
        elif pb_roe_pct is not None and pb_roe_pct <= THRESHOLD:
            flags.append({"level": "watch", "label": "ROE调整后低位", "note": "按 ROE 调整后便宜，PB 本身不低"})
        if (w1 is not None and w1 <= -0.05) or (w4 is not None and w4 <= -0.10):
            flags.append({"level": "alert", "label": "快速下跌", "note": "近 1 周 ≤ −5% 或近 4 周 ≤ −10%"})

        latest = stocks[(stocks["group"] == group_id) & (stocks["date"] == stocks[stocks["group"] == group_id]["date"].max())]
        members = [
            {"code": r.code, "name": r.name, "pb": rounded(r.pb, 3), "roe": rounded(r.roe), "pbRoe": rounded(r.pb / r.roe, 2) if r.roe and r.roe > 0 else None}
            for r in latest.sort_values("mv", ascending=False).itertuples(index=False)
        ]
        lo, hi = indexed["pb"].idxmin(), indexed["pb"].idxmax()
        output.append({
            "id": group_id, "code": code, "name": name, "drivers": drivers,
            "asOf": series["date"].iloc[-1].date().isoformat(),
            "coverageStart": series["date"].iloc[0].date().isoformat(),
            "members": int(current["n"]),
            "pb": rounded(current["pb"], 3), "pbPercentile": rounded(pb_pct, 3), "pbPercentile2014": rounded(pb_pct_2014, 3),
            "pbMin": {"value": rounded(indexed["pb"].min(), 3), "date": lo.date().isoformat()},
            "pbMax": {"value": rounded(indexed["pb"].max(), 3), "date": hi.date().isoformat()},
            "roe": rounded(current["roe"]),
            "roeChange1y": rounded(current["roe"] - roe_year_ago.iloc[-1]) if len(roe_year_ago) else None,
            "pbRoe": rounded(current["pbRoe"], 2), "pbRoePercentile": rounded(pb_roe_pct, 3),
            "pbThreshold": rounded(indexed["pb"].quantile(THRESHOLD), 3),
            "pbRoeThreshold": rounded(indexed["pbRoe"].dropna().quantile(THRESHOLD), 2),
            "change1w": w1, "change4w": w4,
            "officialPb": official.get(code),
            "flags": flags,
            "history": weekly_history(series),
            "constituents": members,
        })
    return {
        "asOf": as_of.date().isoformat(),
        "generatedAt": datetime.now().astimezone().isoformat(timespec="seconds"),
        "source": SOURCE,
        "threshold": THRESHOLD,
        "groups": output,
        "methodology": (
            "PB = 组合总流通市值 ÷ 组合总净资产，个股每股净资产取最近一期已过法定披露截止日的财报；"
            "ROE 为 TTM 每股收益 ÷ 每股净资产，组内按净资产加权；PB÷ROE 本质是 TTM 市盈率，用来扣除不同 ROE 时代的影响。"
            "分位按该组有 3 家以上成分可算的全部历史计算（0% = 历史最便宜），另给 2014 年起的 PB 分位作敏感性对照："
            "全历史包含 2007 年泡沫，PB 分位对起点敏感，PB÷ROE 分位基本不受起点影响。"
            "本页用普通股每股净资产（不含永续债、优先股），PB 一般比申万官方二级指数高 15%–25%，应比较分位与方向而非绝对值。"
            "成分采用申万当前二级行业成分回溯，早年城商行只有少数几家，历史可比性较弱。"
        ),
    }


def write_dashboard(payload: dict[str, Any]) -> None:
    OUTPUT_PATH.write_text(
        "window.BANK_VALUATION_DATA = " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + ";\n",
        encoding="utf-8",
    )
    summary = ", ".join(f"{g['name']} PB {g['pb']} ({round((g['pbPercentile'] or 0) * 100)}%)" for g in payload["groups"])
    log(f"wrote {OUTPUT_PATH}: as of {payload['asOf']}; {summary}")


def main() -> None:
    parser = argparse.ArgumentParser(description="更新银行板块估值数据")
    parser.add_argument("--refresh-members", action="store_true", help="强制刷新申万二级行业成分")
    parser.add_argument("--dashboard-only", action="store_true", help="不联网，只用现有缓存重建前端数据")
    args = parser.parse_args()
    global OFFLINE, META
    OFFLINE = args.dashboard_only
    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    META = load_meta()
    META.setdefault("financials", {})
    members = load_members(args.refresh_members)
    stocks = stock_daily(members)
    if not OFFLINE:
        save_meta(META)
    groups = group_daily(stocks)
    write_dashboard(build_dashboard(stocks, groups))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(f"bank update failed: {error}", file=sys.stderr)
        raise
