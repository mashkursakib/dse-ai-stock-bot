#!/usr/bin/env python3
"""Build ~/workspace/dse-site-deploy/index.html from the DSE feed exports.

Reads per-symbol <SYMBOL>.json exports ({date, open, high, low, close,
volume}) for ALL listed symbols and embeds the series as compact JSON
into template.html. Series are aligned to one market calendar (the
union of all trading dates); null means the stock did not trade that
day. Fundamentals come from fundamentals.json (exported from the bot
DB's fundamentals_live table, DSE Intelligence, 15 Nov 2026), or fall
back to that bot DB when no JSON is present. No prices are typed by
hand.

Paths are configurable for the daily GitHub Actions refresh, which
regenerates index.html in a fresh runner with no local bot DB:
  --exports DIR        (env DSE_EXPORTS)
  --fundamentals FILE  (env DSE_FUNDAMENTALS)
Defaults: a repo-relative "exports" directory / fundamentals.json when
present, else the local workspace paths below.
"""
import argparse
import glob
import json
import os
import sqlite3

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_EXPORTS = os.path.expanduser("~/workspace/dse-feed/exports")
BOT_DB = os.path.expanduser("~/workspace/dse-telegram-bot/data/dse.db")
MIN_BARS = 60            # enough history for SMA-50 / RSI-14 / MACD
CUTOFF_TRADING_DAYS = 5  # scorable only if traded within the last 5 sessions

NAMES_17 = ["ACI", "BATBC", "BERGERPBL", "BEXIMCO", "BRACBANK", "CITYBANK",
            "EBL", "GP", "GRAMEENS2", "MARICO", "OLYMPIC", "RDFOOD",
            "RENATA", "ROBI", "SQURPHARMA", "UPGDCL", "WALTONHIL"]


def resolve_exports(cli_value):
    """Exports dir: explicit --exports / DSE_EXPORTS wins, else a
    repo-relative "exports" dir if it exists, else the local path."""
    if cli_value:
        path = os.path.expanduser(cli_value)
        if not os.path.isdir(path):
            raise SystemExit("exports directory not found: " + path)
        return path
    local = os.path.join(HERE, "exports")
    if os.path.isdir(local):
        return local
    return DEFAULT_EXPORTS


def resolve_fundamentals(cli_value):
    """Fundamentals source: explicit --fundamentals / DSE_FUNDAMENTALS
    wins (must exist), else repo-relative fundamentals.json if present,
    else the bot DB (None = use the DB)."""
    if cli_value:
        path = os.path.expanduser(cli_value)
        if not os.path.isfile(path):
            raise SystemExit("fundamentals file not found: " + path)
        return path
    local = os.path.join(HERE, "fundamentals.json")
    if os.path.isfile(local):
        return local
    return None


def load_fundamentals(json_path):
    """Return {symbol: {"pe":..., "dy":..., "sector":...}} from the JSON
    export, or from the bot DB's fundamentals_live table when no JSON
    path is given (and the DB exists)."""
    if json_path is not None:
        with open(json_path) as f:
            raw = json.load(f)
        return {sym: {"pe": v["pe"], "dy": v["dy"], "sector": v["sector"]}
                for sym, v in raw.items()}
    fund = {}
    if os.path.exists(BOT_DB):
        conn = sqlite3.connect(BOT_DB)
        for sym, pe, dy, sector in conn.execute(
                "select symbol, pe, div_yield, sector from fundamentals_live"):
            fund[sym] = {"pe": pe, "dy": dy, "sector": sector}
        conn.close()
    return fund


def main():
    parser = argparse.ArgumentParser(
        description="Build index.html from DSE feed exports.")
    parser.add_argument("--exports", default=os.environ.get("DSE_EXPORTS"),
                        help="directory of per-symbol <SYMBOL>.json exports "
                             "(default: repo-relative exports/ if present, "
                             "else ~/workspace/dse-feed/exports)")
    parser.add_argument("--fundamentals",
                        default=os.environ.get("DSE_FUNDAMENTALS"),
                        help="fundamentals JSON file (default: "
                             "repo-relative fundamentals.json if present, "
                             "else the bot DB)")
    args = parser.parse_args()
    exports_dir = resolve_exports(args.exports)
    fund_path = resolve_fundamentals(args.fundamentals)

    # --- load all per-symbol exports -----------------------------------
    raw = {}
    for path in sorted(glob.glob(os.path.join(exports_dir, "*.json"))):
        sym = os.path.basename(path)[:-5]
        if sym == "manifest":
            continue
        with open(path) as f:
            raw[sym] = json.load(f)
    symbols = sorted(raw)
    dates = sorted({b["date"] for bars in raw.values() for b in bars})
    didx = {d: j for j, d in enumerate(dates)}

    # Dynamic scorable cutoff: latest data date minus 5 trading days,
    # computed from the market calendar (the sorted union of all
    # trading dates). On the 26 Nov 2026 data this is 2026-11-19, the
    # same value the old hardcoded MIN_LAST_DATE carried.
    if len(dates) > CUTOFF_TRADING_DAYS:
        min_last_date = dates[-(CUTOFF_TRADING_DAYS + 1)]
    else:
        min_last_date = dates[0]

    data = {}
    scorable = []
    total_bars = 0
    for sym in symbols:
        bars = raw[sym]
        by_date = {b["date"]: b for b in bars}
        total_bars += len(bars)
        o = [None] * len(dates)
        h = [None] * len(dates)
        l = [None] * len(dates)
        c = [None] * len(dates)
        v = [None] * len(dates)
        for d, b in by_date.items():
            j = didx[d]
            o[j] = b["open"]
            h[j] = b["high"]
            l[j] = b["low"]
            c[j] = b["close"]
            v[j] = b["volume"]
        data[sym] = {"o": o, "h": h, "l": l, "c": c, "v": v}
        if len(bars) >= MIN_BARS and bars[-1]["date"] >= min_last_date:
            scorable.append(sym)

    # --- real fundamentals (DSE Intelligence) --------------------------
    fund = load_fundamentals(fund_path)

    from datetime import date as _date

    def human(d):
        return _date.fromisoformat(d).strftime("%d %b %Y")

    def dateline(d):
        dt = _date.fromisoformat(d)
        return "Prices to %s, %d %s %d." % (
            dt.strftime("%A"), dt.day, dt.strftime("%B"), dt.year)

    footer = (
        "Real DSE data, %s to %s (%d trading days) \u00b7 %d listed symbols, "
        "%d with current signals, source: Dhaka Stock Exchange day-end archive"
        % (human(dates[0]), human(dates[-1]), len(dates),
           len(symbols), len(scorable))
    )

    with open(os.path.join(HERE, "template.html")) as f:
        tpl = f.read()
    for ph in ("__DATES_JSON__", "__DATA_JSON__", "__FUND_JSON__",
               "__SCORABLE_JSON__", "__FOOTER_LINE__", "__DATELINE__"):
        if ph not in tpl:
            raise SystemExit("template placeholder missing: " + ph)
    html = tpl.replace("__DATES_JSON__",
                       json.dumps(dates, separators=(",", ":")))
    html = html.replace("__DATA_JSON__",
                        json.dumps(data, separators=(",", ":")))
    html = html.replace("__FUND_JSON__",
                        json.dumps(fund, separators=(",", ":")))
    html = html.replace("__SCORABLE_JSON__",
                        json.dumps(scorable, separators=(",", ":")))
    html = html.replace("__FOOTER_LINE__", footer)
    html = html.replace("__DATELINE__", dateline(dates[-1]))
    out = os.path.join(HERE, "index.html")
    with open(out, "w") as f:
        f.write(html)
    print("wrote", out, len(html), "bytes")
    print("symbols:", len(symbols), "scorable:", len(scorable),
          "trading days:", len(dates), "total bars:", total_bars)
    print("range:", dates[0], "->", dates[-1],
          "scorable cutoff:", min_last_date)
    print("footer:", footer)
    for sym in ("GP", "RDFOOD", "BATBC", "SQURPHARMA", "ROBI"):
        last = [x for x in data[sym]["c"] if x is not None][-1]
        print(sym, "last close:", last,
              "scorable:", sym in scorable)


if __name__ == "__main__":
    main()
