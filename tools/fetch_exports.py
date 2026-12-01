#!/usr/bin/env python3
"""Standalone DSE day-end export fetcher for the dse-ai-stock-bot site.

Self-contained (stdlib + requests only): fetches the full instruments
list from the official DSE API, then the full day-end history for every
listed symbol, and writes per-symbol JSON exports plus a manifest.

Usage:
    python3 tools/fetch_exports.py [OUT_DIR] [--symbols GP,RDFOOD]
        [--from 2024-11-17] [--to 2026-12-01] [--delay 1.0]
        [--chunk-days 0]

Defaults: OUT_DIR=./exports, --from 2024-11-17 (the DSE archive only
serves about 2 years back, so earlier bars are simply not served),
--to today, --delay 1.0s between requests, --chunk-days 0 meaning one
call per symbol for the whole range (the API returns the full history
in one paginated call; pagination is followed when total > 500 rows).
Pass --chunk-days 180 to split the range into chunks like the
dse-feed package does, e.g. if the API ever starts truncating
single long-range calls.

Output format (byte-compatible in shape with dse-feed exports):
    <SYMBOL>.json  — JSON array of {date, open, high, low, close,
                      volume}, oldest-first, json.dumps(..., indent=1).
                      Symbols with no trades get an empty list [].
    manifest.json  — {"generated_at", "symbols_count", "first_date",
                      "last_date", "failed": [...],
                      "symbols": {SYM: {"bars", "first_date",
                      "last_date", "last_close", "source"}}}

Rules (same as the dse-feed package):
- Browser headers are REQUIRED: without them the DSE API answers 403.
- HTTP 403 is a block, not transient: abort the run immediately.
- HTTP 429 / 5xx and network errors retry with exponential backoff.
- Nothing is ever invented: a failed symbol is recorded in the
  manifest and its file gets an empty list; the run exits 1 only if
  NO symbol succeeded at all.
- Public data only. No login, no credentials.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

DAY_END_URL = "https://dse.com.bd/api/live/data-archive/day-end"
INSTRUMENTS_URL = "https://dse.com.bd/api/live/data-archive/instruments"

# Browser headers (REQUIRED by the DSE API — see module docstring).
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://new.dsebd.org/",
    "Accept-Language": "en-US,en;q=0.9",
}

PAGE_SIZE = 500
MAX_PAGES = 20
MAX_RETRIES = 3
BACKOFF_BASE_SECONDS = 2.0
REQUEST_TIMEOUT_SECONDS = 30.0
DEFAULT_FROM = "2024-11-17"


class FetchError(Exception):
    """A fetch failed after all retries, or the response was unusable."""


class FetchBlocked(FetchError):
    """The source refused the request (HTTP 403) — stop immediately."""


def _to_float(value):
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value):
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


class PoliteSession:
    """requests session with browser headers, 1s pacing and retries."""

    def __init__(self, delay: float = 1.0) -> None:
        self.session = requests.Session()
        self.session.headers.update(HEADERS)
        self.delay = delay
        self._last_request_at = 0.0

    def get_json(self, url: str, params: dict | None = None) -> dict:
        last_exc: Exception | None = None
        for attempt in range(1, MAX_RETRIES + 1):
            elapsed = time.monotonic() - self._last_request_at
            if elapsed < self.delay:
                time.sleep(self.delay - elapsed)
            try:
                resp = self.session.get(
                    url, params=params, timeout=REQUEST_TIMEOUT_SECONDS)
                self._last_request_at = time.monotonic()
            except requests.RequestException as exc:
                last_exc = exc
                print(f"  request failed (attempt {attempt}/{MAX_RETRIES}): "
                      f"{exc}", file=sys.stderr)
            else:
                if resp.status_code == 403:
                    raise FetchBlocked(
                        f"HTTP 403 (blocked) for {url} — aborting run")
                if resp.status_code == 429 or resp.status_code >= 500:
                    last_exc = FetchError(
                        f"HTTP {resp.status_code} for {url}")
                    wait = self._backoff(attempt, resp.headers.get("Retry-After"))
                    print(f"  HTTP {resp.status_code} for {url} "
                          f"(attempt {attempt}/{MAX_RETRIES}); retrying in "
                          f"{wait:.1f}s", file=sys.stderr)
                    time.sleep(wait)
                    continue
                if resp.status_code >= 400:
                    raise FetchError(f"HTTP {resp.status_code} for {url}")
                try:
                    data = resp.json()
                except ValueError as exc:
                    raise FetchError(
                        f"Invalid JSON from {url}: {exc}") from exc
                if not isinstance(data, dict):
                    raise FetchError(
                        f"Unexpected JSON shape from {url}: "
                        f"{type(data).__name__}")
                return data
            if attempt < MAX_RETRIES:
                wait = self._backoff(attempt)
                time.sleep(wait)
        raise FetchError(
            f"Failed after {MAX_RETRIES} attempts: GET {url}: {last_exc}")

    @staticmethod
    def _backoff(attempt: int, retry_after: str | None = None) -> float:
        if retry_after:
            try:
                return max(float(retry_after), 1.0)
            except ValueError:
                pass
        return BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))

    def close(self) -> None:
        self.session.close()


def parse_dse_row(row: dict) -> dict | None:
    """Normalise one DSE day-end row. Returns None if unusable.

    Row shape: {"date": "2026-11-12", "tradingCode": "GP",
    "ltp": 226.4, "high": 227.5, "low": 224, "openp": 225.5,
    "closep": 226.4, "ycp": 225.3, "trade": 904,
    "value": 12.695, "volume": 56205}
    """
    symbol = str(row.get("tradingCode") or "").strip().upper()
    day = str(row.get("date") or "").strip()
    if not symbol or not day:
        return None
    try:
        date.fromisoformat(day)
    except ValueError:
        return None
    close = _to_float(row.get("closep"))
    if close is None:
        return None  # a bar without a close is not a bar
    return {
        "date": day,
        "open": _to_float(row.get("openp")),
        "high": _to_float(row.get("high")),
        "low": _to_float(row.get("low")),
        "close": close,
        "volume": _to_int(row.get("volume")),
    }


def fetch_instruments(session: PoliteSession) -> list[str]:
    payload = session.get_json(INSTRUMENTS_URL)
    instruments = payload.get("instruments")
    if not isinstance(instruments, list):
        raise FetchError(
            "DSE instruments response has no 'instruments' list: "
            f"{str(payload)[:200]}")
    return sorted({str(c).strip().upper() for c in instruments if c})


def fetch_day_end_page(session: PoliteSession, *, symbol: str,
                       start: date, end: date, page: int = 1) -> dict:
    payload = session.get_json(DAY_END_URL, params={
        "from": start.isoformat(),
        "to": end.isoformat(),
        "inst": symbol.upper(),
        "page": page,
    })
    if "rows" not in payload:
        raise FetchError(
            f"DSE day-end response has no 'rows' key: {str(payload)[:200]}")
    return payload


def _date_chunks(start: date, end: date,
                 chunk_days: int) -> list[tuple[date, date]]:
    """Split [start, end] into chunks of at most chunk_days each."""
    chunks = []
    cursor = start
    step = timedelta(days=chunk_days)
    while cursor <= end:
        chunk_end = min(cursor + step - timedelta(days=1), end)
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + timedelta(days=1)
    return chunks


def fetch_history(session: PoliteSession, symbol: str,
                  start: date, end: date, chunk_days: int = 0) -> list[dict]:
    """Fetch a symbol's full history for [start, end], oldest-first.

    chunk_days=0: one call for the whole range, following pagination.
    chunk_days>0: split the range into chunks (dse-feed behaviour).
    Bars are deduplicated by date.
    """
    symbol = symbol.upper()
    chunks = ([(start, end)] if chunk_days <= 0
              else _date_chunks(start, end, chunk_days))
    bars: dict[str, dict] = {}
    for chunk_start, chunk_end in chunks:
        page = 1
        while page <= MAX_PAGES:
            payload = fetch_day_end_page(
                session, symbol=symbol, start=chunk_start, end=chunk_end,
                page=page)
            rows = payload.get("rows") or []
            total = payload.get("total") or 0
            for row in rows:
                bar = parse_dse_row(row)
                if bar is not None:
                    bars.setdefault(bar["date"], bar)
            if not rows or page * PAGE_SIZE >= total:
                break
            page += 1
        else:
            print(f"  WARNING {symbol}: hit max_pages={MAX_PAGES} for "
                  f"{chunk_start}..{chunk_end}; data may be cut",
                  file=sys.stderr)
    return [bars[d] for d in sorted(bars)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch DSE day-end history for all listed symbols "
                    "and write per-symbol JSON exports + manifest.")
    parser.add_argument("out_dir", nargs="?", default="./exports",
                        help="Output directory (default ./exports)")
    parser.add_argument("--symbols",
                        help="Comma-separated symbols to fetch "
                             "(default: all from the instruments endpoint)")
    parser.add_argument("--from", dest="from_date", default=DEFAULT_FROM,
                        help="Start date YYYY-MM-DD (default 2024-11-17)")
    parser.add_argument("--to", dest="to_date", default=None,
                        help="End date YYYY-MM-DD (default: today)")
    parser.add_argument("--delay", type=float, default=1.0,
                        help="Seconds between requests (default 1.0)")
    parser.add_argument("--chunk-days", type=int, default=0,
                        help="Split the range into chunks of this many "
                             "days; 0 = one call per symbol (default 0)")
    args = parser.parse_args(argv)

    start = date.fromisoformat(args.from_date)
    end = (date.fromisoformat(args.to_date) if args.to_date
           else date.today())
    if end < start:
        print("ERROR: --to is before --from", file=sys.stderr)
        return 2

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    session = PoliteSession(delay=args.delay)
    t0 = time.monotonic()
    try:
        if args.symbols:
            symbols = [s.strip().upper()
                       for s in args.symbols.split(",") if s.strip()]
            print(f"Fetching {len(symbols)} requested symbols, "
                  f"{start} .. {end}")
        else:
            symbols = fetch_instruments(session)
            print(f"Instruments: {len(symbols)} codes, {start} .. {end}")

        manifest_symbols: dict[str, dict] = {}
        failed: list[str] = []
        ok = 0
        all_first: list[str] = []
        all_last: list[str] = []
        for i, symbol in enumerate(symbols, 1):
            try:
                bars = fetch_history(session, symbol, start, end,
                                     chunk_days=args.chunk_days)
            except FetchBlocked:
                raise
            except FetchError as exc:
                failed.append(symbol)
                print(f"  [{i}/{len(symbols)}] {symbol:>11} FAILED: {exc}",
                      file=sys.stderr)
                bars = []
            series = [{
                "date": b["date"],
                "open": b["open"],
                "high": b["high"],
                "low": b["low"],
                "close": b["close"],
                "volume": b["volume"],
            } for b in bars]
            (out_dir / f"{symbol}.json").write_text(
                json.dumps(series, indent=1))
            if bars:
                ok += 1
                all_first.append(bars[0]["date"])
                all_last.append(bars[-1]["date"])
                manifest_symbols[symbol] = {
                    "bars": len(bars),
                    "first_date": bars[0]["date"],
                    "last_date": bars[-1]["date"],
                    "last_close": bars[-1]["close"],
                    "source": "dse",
                }
            else:
                manifest_symbols[symbol] = {
                    "bars": 0,
                    "first_date": None,
                    "last_date": None,
                    "last_close": None,
                    "source": "dse",
                }
            if i % 100 == 0 or i == len(symbols):
                print(f"  [{i}/{len(symbols)}] {symbol:>11} "
                      f"{len(bars):>4} bars "
                      f"{bars[0]['date'] if bars else '-'} .. "
                      f"{bars[-1]['date'] if bars else '-'}")
    except FetchBlocked as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    finally:
        session.close()

    elapsed = time.monotonic() - t0
    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "symbols_count": len(symbols),
        "symbols_ok": ok,
        "symbols_failed": len(failed),
        "first_date": min(all_first) if all_first else None,
        "last_date": max(all_last) if all_last else None,
        "failed": failed,
        "symbols": manifest_symbols,
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=1))
    print(f"Done: {ok} ok, {len(failed)} failed, "
          f"{len(symbols)} symbols, range "
          f"{manifest['first_date']} .. {manifest['last_date']}, "
          f"{elapsed:.0f}s")
    if failed:
        print(f"  Failed (empty exports written, no data invented): "
              f"{', '.join(failed)}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
