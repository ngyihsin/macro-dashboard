"""Refresh data.json from public sources. Standard library only.

Each indicator is fetched on its own. If one source fails or returns an
implausible value, that indicator keeps its old data and is listed in _meta.failed.
"""
import csv
import io
import json
import math
import re
import statistics
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

FILE = Path(__file__).resolve().parent / "data.json"
UA = "research-script contact@example.com"
TODAY = datetime.now(timezone(timedelta(hours=8))).date()
EPOCH = date(1970, 1, 1)

FRED_LEVEL = {"fed_upper": "DFEDTARU", "us2y": "DGS2", "us10y": "DGS10", "curve_10y2y": "T10Y2Y", "breakeven_10y": "T10YIE", "nfci": "NFCI",
              "us_unrate": "UNRATE", "brent": "DCOILBRENTEU", "wti": "DCOILWTICO", "usdtwd": "DEXTAUS", "usdjpy": "DEXJPUS", "dxy": "DTWEXBGS",
              "philly_fed": "GACDFSA066MSFRBPHI", "mfg_inv_sales": "MNFCTRIRSA", "semi_util": "CAPUTLG3344S"}
SEC = {"inv_nvda": 1045810, "inv_amd": 2488, "inv_avgo": 1730168, "inv_qcom": 804328, "inv_mrvl": 1835632, "inv_mu": 723125, "inv_intc": 50863}
TW_INV = {"inv_2454": "2454", "inv_3034": "3034", "inv_2379": "2379", "inv_tsmc": "2330"}
DESIGN = ["inv_nvda", "inv_amd", "inv_avgo", "inv_qcom", "inv_mrvl", "inv_2454", "inv_3034", "inv_2379"]
COST_TAGS = ("CostOfRevenue", "CostOfGoodsAndServicesSold", "CostOfGoodsSold")
NDC_ZIP = "https://ws.ndc.gov.tw/Download.ashx?u=LzAwMS9hZG1pbmlzdHJhdG9yLzEwL3JlbGZpbGUvNTc4MS82MzkyL2VhMjM1YmQ5LWQwNTItNGE2OS1hYmZjLWQ1Yzc4NWQzZDBlMi56aXA%3d&n=5pmv5rCj5oyH5qiZ5Y%2bK54eI6JmfLnppcA%3d%3d&icon=.zip"
CPI = "https://ws.dgbas.gov.tw/001/Upload/463/relfile/10315/2729/"


def get(url, tries=3):
    for k in range(tries):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=40) as r:
                return r.read()
        except Exception:
            if k == tries - 1:
                raise
            time.sleep(3 * (k + 1))


def num(x):
    try:
        v = float(str(x).replace(",", ""))
        return v if math.isfinite(v) else None
    except ValueError:
        return None


def day(s):
    return date.fromisoformat(s[:10])


def shift(d, months):
    m = d.year * 12 + d.month - 1 + months
    return date(m // 12, m % 12 + 1, 1)


def yoy(s):
    return {d: (v / s[shift(d, -12)] - 1) * 100 for d, v in s.items() if s.get(shift(d, -12))}


def fred(sid, start="2000-01-01"):
    rows = csv.reader(io.StringIO(get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={start}").decode()))
    next(rows)
    return {day(r[0]): num(r[1]) for r in rows if num(r[1]) is not None}


def payrolls():
    s = fred("PAYEMS")
    return {d: (v - s[shift(d, -3)]) / 3 for d, v in s.items() if shift(d, -3) in s}


def claims():
    s = sorted(fred("ICSA").items())
    return {s[i][0]: sum(v for _, v in s[i - 3:i + 1]) / 4 for i in range(3, len(s))}


def elec():
    inv, ship = fred("A34STI"), fred("A34SVS")
    return {d: v / ship[d] for d, v in inv.items() if ship.get(d)}


def sec_days(cik):
    g = json.loads(get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"))["facts"]["us-gaap"]
    rows = lambda t: sorted(g.get(t, {}).get("units", {}).get("USD", []), key=lambda x: x["filed"])
    inv = {x["end"]: x["val"] for x in rows("InventoryNet")}
    per = {(x["start"], x["end"]): x["val"] for t in reversed(COST_TAGS) for x in rows(t)}
    n = lambda a, b: (day(b) - day(a)).days + 1
    q = {e: (v, n(s, e)) for (s, e), v in per.items() if 80 <= n(s, e) <= 100}
    for (s, e), v in per.items():  # Q4 is not filed alone: full year minus nine months
        if 350 <= n(s, e) <= 380 and e not in q:
            nine = [(e2, v2) for (s2, e2), v2 in per.items() if s2 == s and 260 <= n(s2, e2) <= 290]
            if nine:
                q[e] = (v - nine[0][1], n(nine[0][0], e) - 1)
    return {day(e): inv[e] / c * d for e, (c, d) in q.items() if e in inv and c > 0}


def finmind(dataset, sid, days):
    j = json.loads(get(f"https://api.finmindtrade.com/api/v4/data?dataset={dataset}&data_id={sid}&start_date={TODAY - timedelta(days=days)}"))
    if not j.get("data"):
        raise ValueError(f"FinMind {dataset}: no data")
    return j["data"]


def statement(dataset, sid):
    out = {}
    for r in finmind(dataset, sid, 800):
        out.setdefault(r["type"], {})[day(r["date"])] = r["value"]
    return out


def tw_inv(sid):
    b, i = statement("TaiwanStockBalanceSheet", sid)["Inventories"], statement("TaiwanStockFinancialStatements", sid)["CostOfGoodsSold"]
    return {d: v / i[d] * 91.25 for d, v in b.items() if i.get(d)}


def ndc():
    z = zipfile.ZipFile(io.BytesIO(get(NDC_ZIP)))
    score, exports = {}, {}
    for n in z.namelist():
        if not n.lower().endswith(".csv"):
            continue
        for r in csv.DictReader(io.StringIO(z.read(n).decode("utf-8-sig", "ignore"))):
            r = {(k or "").strip(): v for k, v in r.items()}
            d = re.sub(r"\D", "", r.get("Date") or "")
            if len(d) < 6:
                continue
            d = date(int(d[:4]), int(d[4:6]), 1)
            for k, v in r.items():
                if num(v) is None:
                    continue
                if k == "景氣對策信號綜合分數":
                    score[d] = num(v)
                elif k.startswith("海關出口值"):
                    exports[d] = num(v)
    return score, exports


def cpi(name):
    ns = {"t": "urn:oasis:names:tc:opendocument:xmlns:table:1.0", "x": "urn:oasis:names:tc:opendocument:xmlns:text:1.0", "o": "urn:oasis:names:tc:opendocument:xmlns:office:1.0"}
    root = ET.fromstring(zipfile.ZipFile(io.BytesIO(get(CPI + name))).read("content.xml"))
    s = {}
    for row in root.find(".//t:table", ns).findall("t:table-row", ns):
        cells = []
        for c in row.findall("t:table-cell", ns):
            v = c.get(f"{{{ns['o']}}}value") or "".join(p.text or "" for p in c.findall("x:p", ns))
            cells += [v] * min(int(c.get(f"{{{ns['t']}}}number-columns-repeated", "1")), 20)
        if cells and cells[0].strip().isdigit():
            for m in range(1, 13):
                if m < len(cells) and num(cells[m]) is not None:
                    s[date(int(cells[0]) + 1911, m, 1)] = num(cells[m])
    return yoy(s)


def pmi():
    u = json.loads(get("https://data.gov.tw/api/v2/rest/dataset/6100"))["result"]["distribution"][0]["resourceDownloadUrl"]
    return {date(int(r["Date"][:4]), int(r["Date"][4:6]), 1): num(r["PMI"]) for r in csv.DictReader(io.StringIO(get(u).decode("utf-8-sig"))) if num(r["PMI"]) is not None}


def roc(s):
    return date(int(s[:3]) + 1911, int(s[3:5]), int(s[5:7] or 1))


def taiex():
    return {roc(r["Date"]): num(r["TAIEX"]) for r in json.loads(get("https://openapi.twse.com.tw/v1/exchangeReport/FMTQIK"))}


def foreign_futures():
    for r in json.loads(get("https://openapi.taifex.com.tw/v1/MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate")):
        if r["ContractCode"] == "臺股期貨" and r["Item"].startswith("外資"):
            d = r["Date"]
            return {date(int(d[:4]), int(d[4:6]), int(d[6:])): num(r["OpenInterest(Net)"])}
    raise ValueError("TAIFEX: row not found")


def tsmc_price():
    try:
        return {day(r["date"]): r["close"] for r in finmind("TaiwanStockPrice", "2330", 60) if r["close"]}
    except Exception:
        r = next(r for r in json.loads(get("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL")) if r["Code"] == "2330")
        return {roc(r["Date"]): num(r["ClosingPrice"])}


def tsmc_revenue():
    r = next(r for r in json.loads(get("https://openapi.twse.com.tw/v1/opendata/t187ap05_L")) if r["公司代號"] == "2330")
    return {roc(r["資料年月"]): num(r["營業收入-去年同月增減(%)"])}


def tsmc_statement():
    s = statement("TaiwanStockFinancialStatements", "2330")
    gm = {d: v / s["Revenue"][d] * 100 for d, v in s["GrossProfit"].items() if s["Revenue"].get(d)}
    e = sorted(s["EPS"].items())
    # EPS counts from 20 days after the quarter ends, when results are normally public
    ttm = {e[i][0] + timedelta(days=20): sum(v for _, v in e[i - 3:i + 1]) for i in range(3, len(e))}
    return gm, ttm


def tsmc_foreign():
    return {day(r["date"]): r["ForeignInvestmentSharesRatio"] for r in finmind("TaiwanStockShareholding", "2330", 60)}


def merge(row, new):
    old = {EPOCH + timedelta(days=d): v for d, v in zip(row["d"], row["v"])}
    new = {d: v for d, v in new.items() if v is not None and d <= TODAY}
    if not new:
        raise ValueError("no data")
    first, lo, hi = min(old), min(old.values()), max(old.values())
    span = (hi - lo) or 1
    bad = [(str(d), v) for d, v in new.items() if d > max(old) and not lo - span <= v <= hi + span]
    if bad:
        raise ValueError(f"implausible {bad[:2]}")
    s = {**old, **{d: v for d, v in new.items() if d >= first}}
    if row["freq"] == "日":  # older than three years: keep the last point of each week
        cut, weekly, keep = max(s) - timedelta(days=1096), {}, {}
        for d in sorted(s):
            if d < cut:
                weekly[d.isocalendar()[:2]] = d
            else:
                keep[d] = s[d]
        s = {**{d: s[d] for d in weekly.values()}, **keep}
    row["d"] = [(d - EPOCH).days for d in sorted(s)]
    row["v"] = [float(f"{s[d]:.6g}") for d in sorted(s)]


def main():
    rows = {r["id"]: r for r in json.loads(FILE.read_text())}
    recent = str(TODAY - timedelta(days=120))
    jobs = {k: (lambda s=s, k=k: fred(s, recent if rows[k]["freq"] == "日" else "2000-01-01")) for k, s in FRED_LEVEL.items()}
    jobs |= {"us_cpi": lambda: yoy(fred("CPIAUCSL")), "us_core_pce": lambda: yoy(fred("PCEPILFE")), "us_payrolls": payrolls, "jobless_claims": claims, "elec_inv_ship": elec}
    jobs |= {k: (lambda c=c: sec_days(c)) for k, c in SEC.items()} | {k: (lambda s=s: tw_inv(s)) for k, s in TW_INV.items()}
    jobs |= {"tw_cpi": lambda: cpi("cpispl.ods"), "tw_core_cpi": lambda: cpi("cpisplexvfe.ods"), "tw_pmi": pmi, "taiex": taiex, "tw_foreign_txf_oi": foreign_futures,
             "tsmc_px": tsmc_price, "tsmc_rev": tsmc_revenue, "tsmc_foreign": tsmc_foreign, "_ndc": ndc, "_stmt": tsmc_statement}
    got, failed = {}, {}
    with ThreadPoolExecutor(6) as p:
        futs = {k: p.submit(f) for k, f in jobs.items()}
        for k, f in futs.items():
            try:
                got[k] = f.result()
            except Exception as e:
                failed[k] = repr(e)[:160]
    if "_ndc" in got:
        got["tw_ndc_score"], ex = got.pop("_ndc")
        got["tw_exports_twd"] = yoy(ex)
    if "_stmt" in got:
        got["tsmc_gm"], ttm = got.pop("_stmt")
        if "tsmc_px" in got:
            got["tsmc_pe"] = {d: v / ttm[max(t for t in ttm if t <= d)] for d, v in got["tsmc_px"].items() if min(ttm) <= d}
    for k, s in got.items():
        try:
            merge(rows[k], s)
        except Exception as e:
            failed[k] = repr(e)[:160]
    try:  # median needs all eight companies; fiscal quarters are aligned by quarter end minus 45 days
        q = {}
        for k in DESIGN:
            for d, v in zip(rows[k]["d"], rows[k]["v"]):
                t = EPOCH + timedelta(days=d - 45)
                q.setdefault((t.year, (t.month - 1) // 3), {})[k] = v
        merge(rows["inv_design"], {shift(date(y, i * 3 + 1, 1), 3) - timedelta(days=1): statistics.median(v.values()) for (y, i), v in q.items() if len(v) == 8})
    except Exception as e:
        failed["inv_design"] = repr(e)[:160]
    for k, e in failed.items():
        print("FAILED", k, e)
    print(f"{len(got)} fetched, {len(failed)} failed")
    if len(failed) > len(jobs) / 2:
        sys.exit("More than half of the sources failed; data.json is unchanged")
    names = {"_ndc": ["tw_ndc_score", "tw_exports_twd"], "_stmt": ["tsmc_gm", "tsmc_pe"]}
    rows["_meta"] = {"id": "_meta", "built": datetime.now(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M"),
                     "failed": sorted({n for k in failed for n in names.get(k, [k])})}
    order = ["_meta"] + [k for k in rows if k != "_meta"]
    FILE.write_text("[\n" + ",\n".join(json.dumps(rows[k], ensure_ascii=False, separators=(",", ":")) for k in order) + "\n]\n")


if __name__ == "__main__":
    main()
