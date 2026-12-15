#!/usr/bin/env python3
"""Summarise a relay.log: request volume, retries, and size-vs-attempts.

Usage:
    python analyze_log.py relay.log
    python analyze_log.py relay.log --since "2026-10-23 18:00"
"""

import argparse
from datetime import datetime, timedelta
import re
import statistics
import sys
from collections import OrderedDict

LINE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) \[(\d+)\] (.*)")
SIZE = re.compile(r"\((\d+)B\)")
ATTEMPT = re.compile(r"^attempt (\d+): (.*)$")
EXHAUSTED = re.compile(r"^(?:retry delay [^;\r\n]+ exceeds remaining budget; )?giving up after \d+ attempts$")

RECOVERY_WINDOW_HOURS = 72
RECOVERY_MIN_REQUESTS = 30
RECOVERY_MIN_SPAN_HOURS = 24.0
RECOVERY_MIN_FIRST_TRY_RATE = 95.0

BUCKETS = [
    ("<100 KB", 0, 100_000),
    ("100-200 KB", 100_000, 200_000),
    ("200-500 KB", 200_000, 500_000),
    (">500 KB", 500_000, float("inf")),
]


def parse(path, since=None):
    """Return {port: {start, size, attempts, outcome, retry_kinds}}."""
    reqs = OrderedDict()
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = LINE.match(line.rstrip("\n"))
            if not m:
                continue
            ts, port, msg = m.groups()
            if since and ts < since:
                continue
            if msg.startswith("POST /responses"):
                s = SIZE.search(msg)
                reqs[port] = {
                    "start": ts,
                    "size": int(s.group(1)) if s else 0,
                    "attempts": 0,
                    "ok": 0,
                    "giveup": 0,
                    "kinds": [],
                    "model": _field(msg, "model"),
                }
                continue
            rec = reqs.get(port)
            if rec is None:
                continue
            if msg.startswith("attempt"):
                rec["attempts"] += 1
                if "ok, streaming" in msg:
                    rec["ok"] += 1
                elif "passthrough (" not in msg:
                    rec["kinds"].append(_kind(msg))
            if msg.startswith("giving up") or "; giving up after " in msg:
                rec["giveup"] += 1
    return reqs


def _field(msg, name):
    m = re.search(name + r"=([^ ]+)", msg)
    return m.group(1) if m else None


def _kind(msg):
    if "http 429" in msg:
        return "429"
    if "overload" in msg:
        return "overload"
    if "stream error" in msg or "connect/read error" in msg or "connect error" in msg:
        return "conn"
    if "http 5" in msg:
        return "5xx"
    return "other"


def report(reqs):
    if not reqs:
        print("no /responses traffic found")
        return

    total_att = sum(r["attempts"] for r in reqs.values())
    retries = total_att - len(reqs)
    giveups = sum(r["giveup"] for r in reqs.values())

    kinds = {}
    for r in reqs.values():
        for k in r["kinds"]:
            kinds[k] = kinds.get(k, 0) + 1

    print(f"requests       {len(reqs)}")
    print(f"attempts       {total_att}")
    print(f"retries        {retries}")
    print(f"gave up        {giveups}")
    if kinds:
        print("retry reasons  " + ", ".join(f"{k}={v}" for k, v in sorted(kinds.items())))
    first = next(iter(reqs.values()))["start"]
    last = list(reqs.values())[-1]["start"]
    print(f"window         {first}  ->  {last}")
    print()

    print(f"{'request body':>14} {'n':>4} {'attempts/request':>27} {'mean':>6} {'worst':>6}")
    print("-" * 62)
    for name, lo, hi in BUCKETS:
        att = [r["attempts"] for r in reqs.values() if lo <= r["size"] < hi]
        if not att:
            continue
        spread = " ".join(str(a) for a in sorted(att))
        if len(spread) > 25:
            spread = spread[:22] + "..."
        print(f"{name:>14} {len(att):>4} {spread:>27} {statistics.mean(att):>6.2f} {max(att):>6}")
    print()

    heavy = sorted((r for r in reqs.values() if r["size"] > 500_000),
                   key=lambda r: -r["size"])
    if heavy:
        print("requests over 500 KB:")
        for r in heavy:
            model = r["model"] or "?"
            print(f"  {r['start']}  {r['size']:>9,} B  {r['attempts']}x  {model}")
        print()

    slow = sorted(reqs.values(), key=lambda r: -r["attempts"])[:5]
    print("worst retry counts:")
    for r in slow:
        if r["attempts"] <= 1:
            continue
        print(f"  {r['start']}  {r['size']:>9,} B  {r['attempts']}x  "
              f"({', '.join(r['kinds']) or 'n/a'})")


def assess_recovery(path, now=None,
                    window_hours=RECOVERY_WINDOW_HOURS,
                    min_requests=RECOVERY_MIN_REQUESTS,
                    min_span_hours=RECOVERY_MIN_SPAN_HOURS):
    """Evaluate recent log history to see if upstream overload has subsided."""
    events = []
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            m = LINE.match(line.rstrip("\n"))
            if not m:
                continue
            try:
                ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            events.append((ts, m.group(3)))
    if not events:
        return {"status": "observing", "clean_requests": 0, "clean_span_hours": 0.0,
                "first_try_rate": 0.0, "recent_24h_overloads": 0, "recent_24h_exhausted": 0,
                "min_requests": min_requests, "min_span_hours": min_span_hours}
    ref = now or max(datetime.now(), events[-1][0])
    cutoff = ref - timedelta(hours=window_hours)
    cutoff_24h = ref - timedelta(hours=24)
    clean_requests = 0
    clean_first_try_ok = 0
    clean_first_ts = None
    clean_last_ts = None
    recent_24h_overloads = 0
    recent_24h_exhausted = 0
    for ts, msg in events:
        if not cutoff <= ts <= ref:
            continue
        if msg.startswith("POST /responses"):
            clean_requests += 1
            if clean_first_ts is None:
                clean_first_ts = ts
            clean_last_ts = ts
            continue
        am = ATTEMPT.match(msg)
        if am:
            attempt_no = int(am.group(1))
            detail = am.group(2)
            if detail.startswith("retryable ("):
                if "overload" in detail.lower():
                    if ts >= cutoff_24h:
                        recent_24h_overloads += 1
                    clean_requests = 0
                    clean_first_try_ok = 0
                    clean_first_ts = None
                    clean_last_ts = None
            elif attempt_no == 1 and (detail == "ok, streaming"
                                      or detail == "upstream 200, passthrough (json 200)"):
                if clean_requests > 0:
                    clean_first_try_ok += 1
        elif EXHAUSTED.match(msg):
            if ts >= cutoff_24h:
                recent_24h_exhausted += 1
            clean_requests = 0
            clean_first_try_ok = 0
            clean_first_ts = None
            clean_last_ts = None
    clean_span_hours = (
        round((clean_last_ts - clean_first_ts).total_seconds() / 3600.0, 1)
        if clean_first_ts is not None and clean_last_ts is not None and clean_requests >= 2
        else 0.0
    )
    first_try_rate = (
        round(min(clean_first_try_ok, clean_requests) * 100.0 / clean_requests, 1)
        if clean_requests > 0 else 0.0
    )
    if (clean_requests >= min_requests
            and clean_span_hours >= min_span_hours
            and recent_24h_overloads == 0
            and recent_24h_exhausted == 0
            and first_try_rate >= RECOVERY_MIN_FIRST_TRY_RATE):
        status = "likely_recovered"
    elif recent_24h_overloads > 0 or recent_24h_exhausted > 0:
        status = "active_protection"
    else:
        status = "observing"
    return {
        "status": status,
        "clean_requests": clean_requests,
        "clean_span_hours": clean_span_hours,
        "first_try_rate": first_try_rate,
        "recent_24h_overloads": recent_24h_overloads,
        "recent_24h_exhausted": recent_24h_exhausted,
        "min_requests": min_requests,
        "min_span_hours": min_span_hours,
    }


def print_recovery(rec):
    print()
    print("recovery check (last 72h):")
    status = rec["status"]
    print(f"  status         {status}")
    print(f"  24h overloads  {rec['recent_24h_overloads']} (exhausted: {rec['recent_24h_exhausted']})")
    print(f"  clean streak   {rec['clean_requests']}/{rec['min_requests']} requests, "
          f"{rec['clean_span_hours']}/{rec['min_span_hours']}h, "
          f"first-try ok {rec['first_try_rate']}%")
    if status == "likely_recovered":
        print("  advice         upstream looks recovered; safe to test uninstalling the relay "
              "and verify 3-5 direct turns")
        print("  uninstall      macOS: bash scripts/uninstall-mac.sh | "
              "Linux: bash scripts/uninstall-linux.sh | "
              "Windows: powershell -ExecutionPolicy Bypass -File scripts\\uninstall.ps1")
    elif status == "active_protection":
        print("  advice         relay is still actively catching overloads; keep it running")
    else:
        print("  advice         not enough clean data yet; keep observing across a full 24h cycle")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("log", nargs="?", default="relay.log")
    ap.add_argument("--since", help='only lines at or after this timestamp, e.g. "2026-10-23 18:00"')
    args = ap.parse_args()
    try:
        report(parse(args.log, args.since))
        print_recovery(assess_recovery(args.log))
    except FileNotFoundError:
        print(f"no such file: {args.log}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
