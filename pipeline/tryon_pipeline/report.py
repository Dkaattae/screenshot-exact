"""The run report: success rate, p95 time per asset, cost per accepted asset, and the SLO check.

An asset is one record's turnaround video (with its two stills). Its time is the work done for
it: cutouts, renders, judge calls, its share of the video Job, and the stitch. Its cost is its
renders and judge calls at list price plus its share of the Job.
"""

from __future__ import annotations

import math
from typing import Any

from tryon_pipeline.config import Settings
from tryon_pipeline.store import Store, get_json


def p95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(math.ceil(0.95 * len(ordered)) - 1, 0)]  # nearest rank


def build_report(store: Store, prefix: str, record_ids: list[str], s: Settings) -> dict[str, Any]:
    states = {i: get_json(store, f"{prefix}/{i}/state.json") or {"status": "pending", "events": []}
              for i in record_ids}
    jobs = get_json(store, f"{prefix}/video/jobs.json") or []

    seconds, usd, attempts, skips = {}, {}, {}, 0
    for i, st in states.items():
        events = st["events"]
        seconds[i] = sum(e.get("s", 0.0) for e in events if e["status"] != "skip")
        usd[i] = sum(e.get("usd", 0.0) for e in events)
        attempts[i] = {v: len(st.get("stills", {}).get(v, {}).get("attempts", []))
                       for v in ("front", "back")}
        skips += sum(e["status"] == "skip" for e in events)

    done = [i for i, st in states.items() if st["status"] == "done"]
    total_usd = sum(usd.values())
    success = len(done) / len(record_ids) if record_ids else 0.0
    p95_min = p95([seconds[i] / 60 for i in done])
    per_accepted = total_usd / len(done) if done else None
    still_attempts = [a for i in states for a in attempts[i].values() if a]
    first_try = sum(
        1 for st in states.values() for v in ("front", "back")
        if (st.get("stills", {}).get(v, {}).get("attempts") or [{}])[0].get("verdict") == "PASS"
    )

    slo = {
        "success_rate": {"target": f">= {s.slo_success_rate:.0%}", "actual": success,
                         "met": success >= s.slo_success_rate},
        "p95_minutes_per_asset": {"target": f"<= {s.slo_p95_minutes}", "actual": p95_min,
                                  "met": p95_min is not None and p95_min <= s.slo_p95_minutes},
        "usd_per_accepted_asset": {"target": f"<= {s.slo_usd_per_accepted}",
                                   "actual": per_accepted,
                                   "met": per_accepted is not None
                                   and per_accepted <= s.slo_usd_per_accepted},
    }
    warnings = []
    if s.qwen_usd_per_hour == 0:
        warnings.append("TRYON_QWEN_USD_PER_HOUR is 0: still renders are priced at $0.")
    warnings.append("Endpoint boot and idle time is not in the cost: add it from the console.")
    return {
        "records": len(record_ids),
        "accepted_assets": len(done),
        "status": {i: st["status"] for i, st in states.items()},
        "reasons": {i: st["reason"] for i, st in states.items() if st.get("reason")},
        "success_rate": success,
        "p95_minutes_per_asset": p95_min,
        "total_usd": round(total_usd, 4),
        "usd_per_accepted_asset": round(per_accepted, 4) if per_accepted is not None else None,
        "still_attempts": attempts,
        "stills_passed_first_try": first_try,
        "stills_total": len(still_attempts),
        "video_jobs": jobs,
        "resumed_skips": skips,
        "slo": slo,
        "slo_met": all(v["met"] for v in slo.values()),
        "warnings": warnings,
    }


def print_report(r: dict[str, Any]) -> None:
    print(f"\n{r['accepted_assets']}/{r['records']} assets accepted "
          f"(success rate {r['success_rate']:.0%})")
    for record_id, status in r["status"].items():
        reason = r["reasons"].get(record_id, "")
        tries = r["still_attempts"][record_id]
        print(f"  {record_id:<16} {status:<14} stills front {tries['front']}x, "
              f"back {tries['back']}x  {reason}")
    p95_text = "-" if r["p95_minutes_per_asset"] is None else f"{r['p95_minutes_per_asset']:.2f}"
    per = "-" if r["usd_per_accepted_asset"] is None else f"${r['usd_per_accepted_asset']:.3f}"
    print(f"p95 minutes per asset: {p95_text}   total ${r['total_usd']:.3f}   per accepted {per}")
    print(f"steps skipped because they were already done (resume): {r['resumed_skips']}")
    for name, check in r["slo"].items():
        print(f"  SLO {name:<24} {check['target']:<8} {'met' if check['met'] else 'NOT met'}")
    for w in r["warnings"]:
        print(f"  note: {w}")
