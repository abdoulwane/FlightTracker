from __future__ import annotations

import html
import json
import os
import random
import re
import smtplib
import statistics
import sys
import time
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

# ---------------------------------------------------------------------------
# ENGINE SETTINGS
# PROVIDER: "fast_flights" (free, no API key) or "serpapi" (requires API key)
# FAST_FLIGHTS_FETCH_MODE: "common", "fallback", or "local" (Playwright)
# ---------------------------------------------------------------------------
PROVIDER = os.environ.get("PROVIDER", "fast_flights").strip().lower()
FAST_FLIGHTS_FETCH_MODE = os.environ.get("FAST_FLIGHTS_FETCH_MODE", "common").strip()
REPORT_ALL = os.environ.get("REPORT_ALL", "false").strip().lower() == "true"
REQUEST_DELAY_SECONDS = (3.0, 5.5)   # Polite pause between fast-flights calls
FAST_FLIGHTS_MAX_RETRIES = 1         # Retries on session-verify / incomplete page
RETRY_BACKOFF_SECONDS = (6.0, 10.0)  # Pause before retry
HTTP_TIMEOUT_SECONDS = 30            # Guard against multi-minute socket hangs
CURRENCY = "USD"

# ---------------------------------------------------------------------------
# DISCOUNT TRIGGER GUARDRAIL
# Google's "low" badge alone only alerts if price <= max_price * multiplier.
# Example: 1.15 means up to 15% above max_price still alerts if flagged "low".
# Set to 1.00 to disable "low"-only alerts above max_price entirely.
# ---------------------------------------------------------------------------
GOOGLE_LOW_CAP_MULTIPLIER = float(os.environ.get("GOOGLE_LOW_CAP_MULTIPLIER", "1.15"))

# ---------------------------------------------------------------------------
# SCAN SCOPE & SECONDARY AIRPORT ROTATION
# SCAN_MODE:
#   "balanced" -> 11 primary (alternates outbound/reverse daily) + rotated secondary
#                 (~17 pairs / ~102 lookups per run; fits 20-min Task Scheduler cap)
#   "primary"  -> all 22 primary corridors daily (132 lookups; no secondary hubs)
#   "outbound" -> original 11 outbound primary corridors daily (66 lookups)
#   "all"      -> all 70 pairs every run (420 lookups; ~35-55 min on fast_flights)
# ---------------------------------------------------------------------------
SCAN_MODE = os.environ.get("SCAN_MODE", "balanced").strip().lower()
SECONDARY_ROTATION_DAYS = max(int(os.environ.get("SECONDARY_ROTATION_DAYS", "8")), 1)

# ---------------------------------------------------------------------------
# WEEKLY HEALTH & SUMMARY DIGEST SETTINGS
# WEEKLY_DIGEST_DAY: "monday".."sunday", or "any" (every INTERVAL_DAYS)
# Set FORCE_DIGEST=true in env to trigger a digest immediately on this run.
# ---------------------------------------------------------------------------
WEEKLY_DIGEST_ENABLED = os.environ.get("WEEKLY_DIGEST_ENABLED", "true").strip().lower() == "true"
WEEKLY_DIGEST_DAY = os.environ.get("WEEKLY_DIGEST_DAY", "sunday").strip().lower()
WEEKLY_DIGEST_INTERVAL_DAYS = 7
FORCE_DIGEST = os.environ.get("FORCE_DIGEST", "false").strip().lower() == "true"

# ---------------------------------------------------------------------------
# ROLLING DATE WINDOWS (active whenever a corridor's fixed_dates is empty)
# Format: (days_from_today_to_depart, trip_length_nights)
# ---------------------------------------------------------------------------
DEFAULT_DATE_WINDOWS: list[tuple[int, int]] = [
    (3, 7),    # Last-minute check (3 days out, 7-night round trip)
    (14, 10),  # Near-term check (2 weeks out, 10-night round trip)
    (45, 10),  # Mid-term check (~6 weeks out, 10-night round trip)
]

# If you ever add fixed_dates temporarily and they pass, revert to rolling windows
FALLBACK_TO_ROLLING_IF_EXPIRED = True

# Prevent daily spam as rolling dates shift by 1 day at a similar price.
# Still alerts immediately if a fare drops another MIN_PRICE_REDROP_PCT or more.
COOLDOWN_PER_ROLLING_WINDOW = True

# ---------------------------------------------------------------------------
# ALL 22 BIDIRECTIONAL CORRIDORS (tuned from Dec 21, 2026 baseline fares)
# Primary airports: DSS, IAD (WAS), SIN, MXP (Milan), CDG (Paris), LIS, IST
# Secondary airports: DCA, BWI (WAS), LIN (Milan), ORY (Paris), SAW (Istanbul)
# ---------------------------------------------------------------------------
CORRIDORS: list[dict[str, Any]] = [
    # ==================== OUTBOUND FROM DSS (6) ====================
    {
        "id": "DSS-WAS",
        "label": "DSS → WAS",
        "direction": "outbound",
        "origins": ["DSS"],
        "secondary_origins": [],
        "destinations": ["IAD"],
        "secondary_destinations": ["DCA", "BWI"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 1000, "min_discount_pct": 20},
            "business": {"max_price": 3400, "min_discount_pct": 25},
        },
    },
    {
        "id": "DSS-SIN",
        "label": "DSS → SIN",
        "direction": "outbound",
        "origins": ["DSS"],
        "secondary_origins": [],
        "destinations": ["SIN"],
        "secondary_destinations": [],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 1250, "min_discount_pct": 20},
            "business": {"max_price": 4000, "min_discount_pct": 25},
        },
    },
    {
        "id": "DSS-MIL",
        "label": "DSS → Milan",
        "direction": "outbound",
        "origins": ["DSS"],
        "secondary_origins": [],
        "destinations": ["MXP"],
        "secondary_destinations": ["LIN"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 525, "min_discount_pct": 20},
            "business": {"max_price": 1450, "min_discount_pct": 25},
        },
    },
    {
        "id": "DSS-PAR",
        "label": "DSS → Paris",
        "direction": "outbound",
        "origins": ["DSS"],
        "secondary_origins": [],
        "destinations": ["CDG"],
        "secondary_destinations": ["ORY"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 575, "min_discount_pct": 20},
            "business": {"max_price": 1500, "min_discount_pct": 25},
        },
    },
    {
        "id": "DSS-LIS",
        "label": "DSS → Lisbon",
        "direction": "outbound",
        "origins": ["DSS"],
        "secondary_origins": [],
        "destinations": ["LIS"],
        "secondary_destinations": [],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 525, "min_discount_pct": 20},
            "business": {"max_price": 1150, "min_discount_pct": 25},
        },
    },
    {
        "id": "DSS-IST",
        "label": "DSS → Turkey",
        "direction": "outbound",
        "origins": ["DSS"],
        "secondary_origins": [],
        "destinations": ["IST"],
        "secondary_destinations": ["SAW"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 700, "min_discount_pct": 20},
            "business": {"max_price": 1900, "min_discount_pct": 25},
        },
    },
    # ==================== OUTBOUND FROM WAS (5) ====================
    {
        "id": "WAS-SIN",
        "label": "WAS → SIN",
        "direction": "outbound",
        "origins": ["IAD"],
        "secondary_origins": ["DCA", "BWI"],
        "destinations": ["SIN"],
        "secondary_destinations": [],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 1050, "min_discount_pct": 20},
            "business": {"max_price": 4200, "min_discount_pct": 25},
        },
    },
    {
        "id": "WAS-MIL",
        "label": "WAS → Milan",
        "direction": "outbound",
        "origins": ["IAD"],
        "secondary_origins": ["DCA", "BWI"],
        "destinations": ["MXP"],
        "secondary_destinations": ["LIN"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 575, "min_discount_pct": 20},
            "business": {"max_price": 2300, "min_discount_pct": 25},
        },
    },
    {
        "id": "WAS-PAR",
        "label": "WAS → Paris",
        "direction": "outbound",
        "origins": ["IAD"],
        "secondary_origins": ["DCA", "BWI"],
        "destinations": ["CDG"],
        "secondary_destinations": ["ORY"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 550, "min_discount_pct": 20},
            "business": {"max_price": 2050, "min_discount_pct": 25},
        },
    },
    {
        "id": "WAS-LIS",
        "label": "WAS → Lisbon",
        "direction": "outbound",
        "origins": ["IAD"],
        "secondary_origins": ["DCA", "BWI"],
        "destinations": ["LIS"],
        "secondary_destinations": [],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 500, "min_discount_pct": 20},
            "business": {"max_price": 2200, "min_discount_pct": 25},
        },
    },
    {
        "id": "WAS-IST",
        "label": "WAS → Turkey",
        "direction": "outbound",
        "origins": ["IAD"],
        "secondary_origins": ["DCA", "BWI"],
        "destinations": ["IST"],
        "secondary_destinations": ["SAW"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 625, "min_discount_pct": 20},
            "business": {"max_price": 2400, "min_discount_pct": 25},
        },
    },
    # ==================== REVERSE RETURN-ORIGIN TO DSS (6) ====================
    {
        "id": "WAS-DSS",
        "label": "WAS → DSS",
        "direction": "reverse",
        "origins": ["IAD"],
        "secondary_origins": ["DCA", "BWI"],
        "destinations": ["DSS"],
        "secondary_destinations": [],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 1000, "min_discount_pct": 20},
            "business": {"max_price": 3400, "min_discount_pct": 25},
        },
    },
    {
        "id": "SIN-DSS",
        "label": "SIN → DSS",
        "direction": "reverse",
        "origins": ["SIN"],
        "secondary_origins": [],
        "destinations": ["DSS"],
        "secondary_destinations": [],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 1250, "min_discount_pct": 20},
            "business": {"max_price": 4000, "min_discount_pct": 25},
        },
    },
    {
        "id": "MIL-DSS",
        "label": "Milan → DSS",
        "direction": "reverse",
        "origins": ["MXP"],
        "secondary_origins": ["LIN"],
        "destinations": ["DSS"],
        "secondary_destinations": [],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 525, "min_discount_pct": 20},
            "business": {"max_price": 1450, "min_discount_pct": 25},
        },
    },
    {
        "id": "PAR-DSS",
        "label": "Paris → DSS",
        "direction": "reverse",
        "origins": ["CDG"],
        "secondary_origins": ["ORY"],
        "destinations": ["DSS"],
        "secondary_destinations": [],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 575, "min_discount_pct": 20},
            "business": {"max_price": 1500, "min_discount_pct": 25},
        },
    },
    {
        "id": "LIS-DSS",
        "label": "Lisbon → DSS",
        "direction": "reverse",
        "origins": ["LIS"],
        "secondary_origins": [],
        "destinations": ["DSS"],
        "secondary_destinations": [],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 525, "min_discount_pct": 20},
            "business": {"max_price": 1150, "min_discount_pct": 25},
        },
    },
    {
        "id": "IST-DSS",
        "label": "Turkey → DSS",
        "direction": "reverse",
        "origins": ["IST"],
        "secondary_origins": ["SAW"],
        "destinations": ["DSS"],
        "secondary_destinations": [],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 700, "min_discount_pct": 20},
            "business": {"max_price": 1900, "min_discount_pct": 25},
        },
    },
    # ==================== REVERSE RETURN-ORIGIN TO WAS (5) ====================
    {
        "id": "SIN-WAS",
        "label": "SIN → WAS",
        "direction": "reverse",
        "origins": ["SIN"],
        "secondary_origins": [],
        "destinations": ["IAD"],
        "secondary_destinations": ["DCA", "BWI"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 1050, "min_discount_pct": 20},
            "business": {"max_price": 4200, "min_discount_pct": 25},
        },
    },
    {
        "id": "MIL-WAS",
        "label": "Milan → WAS",
        "direction": "reverse",
        "origins": ["MXP"],
        "secondary_origins": ["LIN"],
        "destinations": ["IAD"],
        "secondary_destinations": ["DCA", "BWI"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 575, "min_discount_pct": 20},
            "business": {"max_price": 2300, "min_discount_pct": 25},
        },
    },
    {
        "id": "PAR-WAS",
        "label": "Paris → WAS",
        "direction": "reverse",
        "origins": ["CDG"],
        "secondary_origins": ["ORY"],
        "destinations": ["IAD"],
        "secondary_destinations": ["DCA", "BWI"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 550, "min_discount_pct": 20},
            "business": {"max_price": 2050, "min_discount_pct": 25},
        },
    },
    {
        "id": "LIS-WAS",
        "label": "Lisbon → WAS",
        "direction": "reverse",
        "origins": ["LIS"],
        "secondary_origins": [],
        "destinations": ["IAD"],
        "secondary_destinations": ["DCA", "BWI"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 500, "min_discount_pct": 20},
            "business": {"max_price": 2200, "min_discount_pct": 25},
        },
    },
    {
        "id": "IST-WAS",
        "label": "Turkey → WAS",
        "direction": "reverse",
        "origins": ["IST"],
        "secondary_origins": ["SAW"],
        "destinations": ["IAD"],
        "secondary_destinations": ["DCA", "BWI"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 625, "min_discount_pct": 20},
            "business": {"max_price": 2400, "min_discount_pct": 25},
        },
    },
]

STOP_SPAM_COOLDOWN_DAYS = 7
MIN_PRICE_REDROP_PCT = 5.0
MIN_BASELINE_SAMPLES = 3
MAX_HISTORY_SAMPLES = 60
LAST_SEEN_RETENTION_DAYS = 30
STATE_FILE = Path(__file__).resolve().parent / "state.json"

CABIN_LABELS = {
    "economy": "Economy",
    "premium-economy": "Premium Economy",
    "business": "Business",
    "first": "First",
}
SERPAPI_CABIN_MAP = {
    "economy": "1",
    "premium-economy": "2",
    "business": "3",
    "first": "4",
}
WEEKDAY_MAP = {
    "monday": 0,
    "mon": 0,
    "tuesday": 1,
    "tue": 1,
    "wednesday": 2,
    "wed": 2,
    "thursday": 3,
    "thu": 3,
    "friday": 4,
    "fri": 4,
    "saturday": 5,
    "sat": 5,
    "sunday": 6,
    "sun": 6,
}

_PRIMP_NOTICE_SHOWN = False


def _default_health() -> dict[str, Any]:
    return {
        "last_digest_date": None,
        "last_run_at": None,
        "runs_since_digest": 0,
        "lookups_ok_since_digest": 0,
        "lookups_empty_since_digest": 0,
        "lookups_failed_since_digest": 0,
        "deals_alerted_since_digest": 0,
        "consecutive_zero_ok_runs": 0,
        "last_error_sample": "",
        "last_provider": PROVIDER,
        "last_fetch_mode": FAST_FLIGHTS_FETCH_MODE,
        "last_scan_mode": SCAN_MODE,
    }


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _classify_fetch_error(exc: Exception) -> tuple[str, bool]:
    """Return (clean_1line_reason, is_retryable) without dumping raw page markdown."""
    raw = str(exc or "").strip()
    lower = raw.lower()
    if "verifying your request" in lower or "verify your session" in lower:
        return "Google rate-limit / session verification page", True
    if "loading results" in lower or "skip to main content" in lower:
        return "Incomplete Google Flights page (results did not finish loading)", True
    if "timeout" in lower or "timed out" in lower:
        return "HTTP request timed out", True
    if "connection" in lower or "reset by peer" in lower or "eof" in lower:
        return "Transient network connection error", True
    collapsed = re.sub(r"\s+", " ", raw)
    if len(collapsed) > 160:
        collapsed = collapsed[:157] + "..."
    return (collapsed or exc.__class__.__name__), False


def load_state() -> dict[str, Any]:
    default_health = _default_health()
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if any(k in data for k in ("alerts", "history", "health", "last_seen")):
                    raw_health = data.get("health") if isinstance(data.get("health"), dict) else {}
                    merged_health = {**default_health, **raw_health}
                    for count_key in (
                        "runs_since_digest",
                        "lookups_ok_since_digest",
                        "lookups_empty_since_digest",
                        "lookups_failed_since_digest",
                        "deals_alerted_since_digest",
                        "consecutive_zero_ok_runs",
                    ):
                        merged_health[count_key] = _as_int(merged_health.get(count_key), 0)
                    return {
                        "alerts": data.get("alerts") if isinstance(data.get("alerts"), dict) else {},
                        "history": data.get("history") if isinstance(data.get("history"), dict) else {},
                        "last_seen": data.get("last_seen") if isinstance(data.get("last_seen"), dict) else {},
                        "health": merged_health,
                    }
                return {"alerts": data, "history": {}, "last_seen": {}, "health": default_health}
        except (json.JSONDecodeError, OSError):
            pass
    return {"alerts": {}, "history": {}, "last_seen": {}, "health": default_health}


def save_state(state: dict[str, Any]) -> None:
    today_str = date.today().isoformat()
    cutoff_str = (date.today() - timedelta(days=LAST_SEEN_RETENTION_DAYS)).isoformat()

    pruned_alerts = {
        k: v
        for k, v in state["alerts"].items()
        if isinstance(v, dict) and v.get("outbound_date", "9999-12-31") >= today_str
    }
    trimmed_history = {
        k: v[-MAX_HISTORY_SAMPLES:]
        for k, v in state["history"].items()
        if isinstance(v, list)
    }
    pruned_last_seen = {
        k: v
        for k, v in state.get("last_seen", {}).items()
        if isinstance(v, dict) and str(v.get("seen_date", "")) >= cutoff_str
    }
    payload = {
        "alerts": pruned_alerts,
        "history": trimmed_history,
        "last_seen": pruned_last_seen,
        "health": state.get("health", _default_health()),
    }
    STATE_FILE.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def parse_price(raw_price: Any) -> float | None:
    if isinstance(raw_price, bool):
        return None
    if isinstance(raw_price, (int, float)):
        return float(raw_price) if raw_price > 0 else None
    if not raw_price:
        return None
    text = str(raw_price).strip()
    match = re.search(r"[\d][\d,\.]*", text)
    if not match:
        return None
    num = match.group(0)
    if "," in num and "." in num:
        if num.rfind(",") > num.rfind("."):
            num = num.replace(".", "").replace(",", ".")
        else:
            num = num.replace(",", "")
    elif "," in num:
        parts = num.split(",")
        num = num.replace(",", "") if len(parts[-1]) == 3 else num.replace(",", ".")
    try:
        val = float(num)
        return val if val > 0 else None
    except ValueError:
        return None


def _dedupe(items: list[str]) -> list[str]:
    return list(dict.fromkeys(x.strip().upper() for x in items if x and x.strip()))


def build_run_plan(
    corridors: list[dict[str, Any]],
    provider: str,
    scan_mode: str,
    rotation_days: int,
) -> tuple[dict[str, list[tuple[str, str]]], dict[str, Any]]:
    """Return ({corridor_id: [(orig, dest), ...]}, plan_meta)."""
    today_ord = date.today().toordinal()
    active_dir = "outbound" if (today_ord % 2 == 0) else "reverse"
    slot = today_ord % rotation_days
    selected: dict[str, list[tuple[str, str]]] = {c["id"]: [] for c in corridors}

    if provider == "serpapi":
        total_calls = 0
        for c in corridors:
            if scan_mode == "outbound" and c.get("direction") != "outbound":
                continue
            prim_orig = _dedupe(list(c["origins"]))
            prim_dest = _dedupe(list(c["destinations"]))
            if scan_mode in {"balanced", "all"}:
                all_orig = _dedupe(prim_orig + list(c.get("secondary_origins") or []))
                all_dest = _dedupe(prim_dest + list(c.get("secondary_destinations") or []))
            else:
                all_orig, all_dest = prim_orig, prim_dest
            selected[c["id"]] = [(",".join(all_orig), ",".join(all_dest))]
            total_calls += 1
        meta = {
            "provider": provider,
            "scan_mode": scan_mode,
            "active_dir": "all" if scan_mode != "outbound" else "outbound",
            "secondary_slot": None,
            "rotation_days": rotation_days,
            "selected_pairs": total_calls,
            "total_pairs": len(corridors),
        }
        return selected, meta

    primary_total = 0
    secondary_pool: list[tuple[str, str, str]] = []

    for c in corridors:
        prim_orig = _dedupe(list(c["origins"]))
        prim_dest = _dedupe(list(c["destinations"]))
        all_orig = _dedupe(prim_orig + list(c.get("secondary_origins") or []))
        all_dest = _dedupe(prim_dest + list(c.get("secondary_destinations") or []))

        primary_pairs = [(o, d) for o in prim_orig for d in prim_dest if o != d]
        primary_set = set(primary_pairs)
        primary_total += len(primary_pairs)

        if scan_mode == "outbound":
            if c.get("direction") == "outbound":
                selected[c["id"]].extend(primary_pairs)
        elif scan_mode in {"primary", "all"}:
            selected[c["id"]].extend(primary_pairs)
        elif scan_mode == "balanced":
            if c.get("direction") == active_dir:
                selected[c["id"]].extend(primary_pairs)

        for o in all_orig:
            for d in all_dest:
                if o != d and (o, d) not in primary_set:
                    secondary_pool.append((c["id"], o, d))

    secondary_pool.sort()

    if scan_mode == "all":
        for cid, o, d in secondary_pool:
            selected[cid].append((o, d))
    elif scan_mode == "balanced":
        for idx, (cid, o, d) in enumerate(secondary_pool):
            if idx % rotation_days == slot:
                selected[cid].append((o, d))

    selected_count = sum(len(v) for v in selected.values())
    meta = {
        "provider": provider,
        "scan_mode": scan_mode,
        "active_dir": active_dir if scan_mode == "balanced" else ("outbound" if scan_mode == "outbound" else "all"),
        "secondary_slot": (slot + 1) if scan_mode == "balanced" else None,
        "rotation_days": rotation_days,
        "selected_pairs": selected_count,
        "total_pairs": primary_total + len(secondary_pool),
        "secondary_total": len(secondary_pool),
    }
    return selected, meta


def get_corridor_date_entries(corridor: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    """Return (outbound_date, return_date, window_tag, window_label) tuples."""
    today = date.today()
    today_str = today.isoformat()
    fixed = corridor.get("fixed_dates") or []
    if fixed:
        valid = [
            (out_d, ret_d, f"fixed:{out_d}:{ret_d}", "Fixed trip")
            for out_d, ret_d in fixed
            if out_d >= today_str and ret_d >= out_d
        ]
        if valid or not FALLBACK_TO_ROLLING_IF_EXPIRED:
            return valid

    windows = corridor.get("date_windows") or DEFAULT_DATE_WINDOWS
    entries: list[tuple[str, str, str, str]] = []
    for lead_days, length_days in windows:
        if lead_days < 0 or length_days < 0:
            continue
        out_dt = today + timedelta(days=lead_days)
        ret_dt = out_dt + timedelta(days=length_days)
        entries.append(
            (
                out_dt.isoformat(),
                ret_dt.isoformat(),
                f"rolling:{lead_days}d_{length_days}n",
                f"+{lead_days}d / {length_days}n",
            )
        )
    return entries


def build_google_flights_url(
    origin: str,
    dest: str,
    outbound_date: str,
    return_date: str,
    cabin: str,
) -> str:
    cabin_label = CABIN_LABELS.get(cabin, "Economy")
    query = f"{cabin_label} flights from {origin} to {dest} on {outbound_date} through {return_date}"
    return f"https://www.google.com/travel/flights?q={quote_plus(query)}"


def _patch_primp_impersonate() -> None:
    """Patch primp for removed browser profiles and enforce an HTTP timeout."""
    try:
        import primp
    except ImportError:
        return

    fallback_profiles = ("chrome", "chrome_131", "chrome_133", "random", None)

    def _make_wrapper(orig: Any) -> Any:
        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            global _PRIMP_NOTICE_SHOWN
            base_kwargs = dict(kwargs)
            if "timeout" not in base_kwargs and HTTP_TIMEOUT_SECONDS > 0:
                base_kwargs["timeout"] = HTTP_TIMEOUT_SECONDS

            requested = base_kwargs.get("impersonate")
            candidates = list(dict.fromkeys((requested, *fallback_profiles))) if requested else [None]
            last_exc: Exception | None = None

            for candidate in candidates:
                call_kwargs = dict(base_kwargs)
                if candidate is None:
                    call_kwargs.pop("impersonate", None)
                else:
                    call_kwargs["impersonate"] = candidate

                try:
                    result = orig(*args, **call_kwargs)
                except TypeError as exc:
                    if "timeout" in str(exc).lower() and "timeout" in call_kwargs:
                        call_kwargs.pop("timeout", None)
                        try:
                            result = orig(*args, **call_kwargs)
                        except Exception as inner_exc:
                            msg = str(inner_exc).lower()
                            if "invalid impersonate" not in msg and "unknown impersonate" not in msg:
                                raise
                            last_exc = inner_exc
                            continue
                    else:
                        raise
                except Exception as exc:
                    msg = str(exc).lower()
                    if "invalid impersonate" not in msg and "unknown impersonate" not in msg:
                        raise
                    last_exc = exc
                    continue

                if requested and candidate != requested and not _PRIMP_NOTICE_SHOWN:
                    print(f"[INFO] Patched primp impersonate: '{requested}' -> '{candidate}'")
                    _PRIMP_NOTICE_SHOWN = True
                return result

            if last_exc is not None:
                raise last_exc
            return orig(*args, **kwargs)

        _wrapped._is_impersonate_patched = True  # type: ignore[attr-defined]
        return _wrapped

    for attr in ("Client", "get", "post"):
        orig = getattr(primp, attr, None)
        if orig is not None and not getattr(orig, "_is_impersonate_patched", False):
            setattr(primp, attr, _make_wrapper(orig))


def fetch_via_fast_flights(
    origin: str,
    dest: str,
    outbound_date: str,
    return_date: str,
    cabin: str,
    route_key: str,
) -> dict[str, Any] | None:
    _patch_primp_impersonate()
    from fast_flights import FlightData, Passengers, get_flights

    for attempt in range(FAST_FLIGHTS_MAX_RETRIES + 1):
        try:
            result = get_flights(
                flight_data=[
                    FlightData(date=outbound_date, from_airport=origin, to_airport=dest),
                    FlightData(date=return_date, from_airport=dest, to_airport=origin),
                ],
                trip="round-trip",
                seat=cabin,
                passengers=Passengers(adults=1),
                fetch_mode=FAST_FLIGHTS_FETCH_MODE,
            )
            flights = list(getattr(result, "flights", None) or [])
            priced: list[tuple[float, Any]] = []
            for f in flights:
                price = parse_price(getattr(f, "price", None))
                if price is not None:
                    priced.append((price, f))

            if not priced:
                return None

            cheapest_price, cheapest = min(priced, key=lambda pair: pair[0])
            stops_raw = getattr(cheapest, "stops", None)
            if isinstance(stops_raw, int) and not isinstance(stops_raw, bool):
                stops: int | None = stops_raw
            elif isinstance(stops_raw, str) and "nonstop" in stops_raw.lower():
                stops = 0
            else:
                stops = None

            duration = str(getattr(cheapest, "duration", None) or "N/A")
            airlines = str(getattr(cheapest, "name", None) or "Multiple / See link")
            price_level = str(getattr(result, "current_price", None) or "unknown").lower()

            return {
                "airport_pair": f"{origin} → {dest}",
                "price": cheapest_price,
                "price_level": price_level,
                "typical_low": None,
                "typical_high": None,
                "airlines": airlines,
                "stops": stops,
                "duration": duration,
                "url": build_google_flights_url(origin, dest, outbound_date, return_date, cabin),
            }
        except Exception as exc:
            summary, retryable = _classify_fetch_error(exc)
            if retryable and attempt < FAST_FLIGHTS_MAX_RETRIES:
                wait_s = random.uniform(*RETRY_BACKOFF_SECONDS)
                print(
                    f"[RETRY] {route_key} ({outbound_date}): {summary} — "
                    f"waiting {wait_s:.1f}s (retry {attempt + 1}/{FAST_FLIGHTS_MAX_RETRIES})"
                )
                time.sleep(wait_s)
                continue
            raise RuntimeError(summary) from None

    return None


def fetch_via_serpapi(
    serpapi_client: Any,
    origin_param: str,
    dest_param: str,
    outbound_date: str,
    return_date: str,
    cabin: str,
) -> dict[str, Any] | None:
    raw = serpapi_client.search(
        engine="google_flights",
        departure_id=origin_param,
        arrival_id=dest_param,
        outbound_date=outbound_date,
        return_date=return_date,
        type="1",
        travel_class=SERPAPI_CABIN_MAP[cabin],
        currency=CURRENCY,
        hl="en",
        gl="us",
        sort_by="2",
        deep_search=True,
    )
    results = dict(raw) if not isinstance(raw, dict) else raw

    candidates = [
        (price, opt)
        for opt in (results.get("best_flights") or []) + (results.get("other_flights") or [])
        if (price := parse_price(opt.get("price"))) is not None
    ]
    if not candidates:
        return None

    price, cheapest = min(candidates, key=lambda pair: pair[0])
    insights = results.get("price_insights") or {}
    typical_range = insights.get("typical_price_range") or []
    typical_low = float(typical_range[0]) if len(typical_range) >= 1 else None
    typical_high = float(typical_range[1]) if len(typical_range) >= 2 else None
    price_level = str(insights.get("price_level") or "unknown").lower()

    legs = cheapest.get("flights") or []
    airlines = ", ".join(sorted({leg.get("airline", "Unknown") for leg in legs if leg.get("airline")}))
    dep_code = legs[0].get("departure_airport", {}).get("id") if legs else origin_param.split(",")[0]
    arr_code = legs[-1].get("arrival_airport", {}).get("id") if legs else dest_param.split(",")[0]
    stops = max(len(legs) - 1, 0) if legs else None
    dur_min = cheapest.get("total_duration")
    duration = f"{dur_min // 60}h {dur_min % 60}m" if isinstance(dur_min, (int, float)) else "N/A"
    url = (results.get("search_metadata") or {}).get("google_flights_url") or build_google_flights_url(
        dep_code, arr_code, outbound_date, return_date, cabin
    )

    return {
        "airport_pair": f"{dep_code} → {arr_code}",
        "price": price,
        "price_level": price_level,
        "typical_low": typical_low,
        "typical_high": typical_high,
        "airlines": airlines or "Multiple / See link",
        "stops": stops,
        "duration": duration,
        "url": url,
    }


def evaluate_discount(
    quote: dict[str, Any],
    corridor_id: str,
    corridor_label: str,
    route_key: str,
    cabin: str,
    rules: dict[str, Any],
    outbound_date: str,
    return_date: str,
    window_tag: str,
    window_label: str,
    history: dict[str, list[float]],
) -> tuple[dict[str, Any] | None, bool, bool]:
    """Return (deal_or_snapshot_dict_or_None, matched_discount_rule, hit_cap)."""
    price = quote["price"]
    prior_samples = list(history.get(route_key) or [])
    observed_median = (
        statistics.median(prior_samples) if len(prior_samples) >= MIN_BASELINE_SAMPLES else None
    )

    reasons: list[str] = []
    max_price = float(rules["max_price"])
    min_disc = float(rules["min_discount_pct"])
    hit_cap = price <= max_price

    if hit_cap:
        reasons.append(f"Under {CABIN_LABELS[cabin]} cap (${max_price:,.0f})")

    if quote["typical_low"] and quote["typical_low"] > 0:
        disc_pct = ((quote["typical_low"] - price) / quote["typical_low"]) * 100.0
        if disc_pct >= min_disc:
            reasons.append(f"{disc_pct:.0f}% below Google typical low (${quote['typical_low']:,.0f})")
    elif observed_median and observed_median > 0:
        disc_pct = ((observed_median - price) / observed_median) * 100.0
        if disc_pct >= min_disc:
            reasons.append(f"{disc_pct:.0f}% below observed median (${observed_median:,.0f})")

    # Google's "low" badge alone only alerts within GOOGLE_LOW_CAP_MULTIPLIER of max_price
    if quote["price_level"] == "low" and not reasons:
        low_ceiling = max_price * GOOGLE_LOW_CAP_MULTIPLIER
        if price <= low_ceiling:
            reasons.append(f"Google Flights flags 'low' (within ceiling ${low_ceiling:,.0f})")

    # Record observation after computing baseline so today doesn't dilute itself
    prior_samples.append(round(price, 2))
    history[route_key] = prior_samples[-MAX_HISTORY_SAMPLES:]

    matched_discount = bool(reasons)
    is_snapshot = False
    if not matched_discount:
        median_txt = f"${observed_median:,.0f}" if observed_median else "building"
        print(
            f"[SKIP] {route_key} {outbound_date} ({window_label}): ${price:,.0f} "
            f"(level={quote['price_level']}, median={median_txt})"
        )
        if not REPORT_ALL:
            return None, False, hit_cap
        is_snapshot = True
        reasons.append("Snapshot mode (REPORT_ALL=true)")

    if COOLDOWN_PER_ROLLING_WINDOW and window_tag.startswith("rolling:"):
        state_key = f"{route_key}|{window_tag}"
    else:
        state_key = f"{route_key}|{outbound_date}|{return_date}"

    return (
        {
            **quote,
            "state_key": state_key,
            "corridor_id": corridor_id,
            "corridor_label": corridor_label,
            "cabin": cabin,
            "cabin_label": CABIN_LABELS[cabin],
            "outbound_date": outbound_date,
            "return_date": return_date,
            "window_label": window_label,
            "observed_median": observed_median,
            "reasons": reasons,
            "hit_cap": hit_cap,
            "is_snapshot": is_snapshot,
        },
        matched_discount,
        hit_cap,
    )


def should_alert(deal: dict[str, Any], alerts_state: dict[str, dict[str, Any]]) -> bool:
    if deal.get("is_snapshot"):
        return True

    prev = alerts_state.get(deal["state_key"])
    if not prev:
        return True

    last_price = float(prev.get("last_price", float("inf")))
    if deal["price"] <= last_price * (1.0 - MIN_PRICE_REDROP_PCT / 100.0):
        return True

    last_ts_str = prev.get("last_alerted_at")
    if last_ts_str:
        try:
            last_ts = datetime.fromisoformat(last_ts_str)
            if datetime.now(timezone.utc) - last_ts >= timedelta(days=STOP_SPAM_COOLDOWN_DAYS):
                return True
        except ValueError:
            return True

    return False


def should_send_weekly_digest(health: dict[str, Any]) -> bool:
    if FORCE_DIGEST:
        return True
    if not WEEKLY_DIGEST_ENABLED:
        return False

    today = date.today()
    days_since: int | None = None
    last_str = health.get("last_digest_date")
    if isinstance(last_str, str) and last_str.strip():
        try:
            days_since = (today - date.fromisoformat(last_str.strip())).days
        except ValueError:
            days_since = None

    if WEEKLY_DIGEST_DAY == "any":
        return days_since is None or days_since >= WEEKLY_DIGEST_INTERVAL_DAYS

    target_weekday = WEEKDAY_MAP.get(WEEKLY_DIGEST_DAY)
    if target_weekday is None:
        print(
            f"[WARN] Unknown WEEKLY_DIGEST_DAY '{WEEKLY_DIGEST_DAY}'; defaulting to 'sunday'.",
            file=sys.stderr,
        )
        target_weekday = 6

    min_gap = max(WEEKLY_DIGEST_INTERVAL_DAYS - 1, 1)
    if days_since is None:
        return today.weekday() == target_weekday
    if today.weekday() == target_weekday and days_since >= min_gap:
        return True
    if days_since >= WEEKLY_DIGEST_INTERVAL_DAYS:
        return True
    return False


def _send_smtp_email(subject: str, plain_body: str, html_body: str) -> str:
    gmail_user = os.environ["GMAIL_USER"].strip()
    gmail_app_password = os.environ["GMAIL_APP_PASSWORD"].replace(" ", "").strip()
    recipient = os.environ.get("ALERT_TO", "").strip() or gmail_user

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = recipient
    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(gmail_user, gmail_app_password)
        smtp.send_message(msg)

    return recipient


def send_email_alert(deals: list[dict[str, Any]]) -> None:
    sorted_deals = sorted(deals, key=lambda d: (0 if d["cabin"] == "business" else 1, d["price"]))
    biz_count = sum(1 for d in sorted_deals if d["cabin"] == "business")
    econ_count = len(sorted_deals) - biz_count
    cheapest = min(sorted_deals, key=lambda d: d["price"])

    subject_prefix = "Flight Snapshot" if all(d.get("is_snapshot") for d in sorted_deals) else "Flight Alert"
    subject = (
        f"{subject_prefix}: {biz_count} Business / {econ_count} Economy — "
        f"Lowest ${cheapest['price']:,.0f} {cheapest['airport_pair']} ({cheapest['cabin_label']})"
    )

    plain_lines = [f"Flight fares detected via {PROVIDER} (SCAN_MODE={SCAN_MODE}):\n"]
    html_rows = []

    for d in sorted_deals:
        if d["typical_low"] and d["typical_high"]:
            ref_txt = f"Typical: ${d['typical_low']:,.0f}–${d['typical_high']:,.0f}"
        elif d["observed_median"]:
            ref_txt = f"Seen median: ${d['observed_median']:,.0f}"
        else:
            ref_txt = f"Level: {d['price_level']}"

        stops_txt = (
            "Nonstop" if d["stops"] == 0 else (f"{d['stops']} stop(s)" if d["stops"] is not None else "Check link")
        )
        reasons_txt = "; ".join(d["reasons"])
        badge_bg = "#312e81" if d["cabin"] == "business" else "#0f766e"

        plain_lines.append(
            f"- [{d['cabin_label']}] {d['corridor_label']} ({d['airport_pair']}) | "
            f"{d['outbound_date']} to {d['return_date']} ({d['window_label']})\n"
            f"  Price: ${d['price']:,.0f} ({ref_txt})\n"
            f"  Airline(s): {d['airlines']} | {stops_txt} | {d['duration']}\n"
            f"  Trigger: {reasons_txt}\n"
            f"  View: {d['url']}\n"
        )

        html_rows.append(
            f"""
            <tr>
              <td style="padding:10px;border-bottom:1px solid #e5e7eb;">
                <span style="display:inline-block;padding:2px 7px;background:{badge_bg};color:#fff;border-radius:3px;font-size:11px;font-weight:bold;margin-bottom:3px;">
                  {html.escape(d['cabin_label'].upper())}
                </span><br/>
                <strong>{html.escape(d['corridor_label'])}</strong>
                <span style="color:#6b7280;font-size:11px;">({html.escape(d['airport_pair'])})</span><br/>
                <span style="color:#4b5563;font-size:12px;">{html.escape(d['outbound_date'])} &rarr; {html.escape(d['return_date'])}</span><br/>
                <span style="color:#6b7280;font-size:11px;">Window: {html.escape(d['window_label'])}</span>
              </td>
              <td style="padding:10px;border-bottom:1px solid #e5e7eb;">
                <strong style="color:#047857;font-size:15px;">${d['price']:,.0f}</strong><br/>
                <span style="color:#6b7280;font-size:12px;">{html.escape(ref_txt)}</span>
              </td>
              <td style="padding:10px;border-bottom:1px solid #e5e7eb;font-size:13px;">
                {html.escape(d['airlines'])}<br/>
                <span style="color:#6b7280;">{html.escape(stops_txt)} &middot; {html.escape(d['duration'])}</span>
              </td>
              <td style="padding:10px;border-bottom:1px solid #e5e7eb;font-size:12px;color:#374151;">
                {html.escape(reasons_txt)}
              </td>
              <td style="padding:10px;border-bottom:1px solid #e5e7eb;">
                <a href="{html.escape(d['url'], quote=True)}"
                   style="display:inline-block;padding:6px 12px;background:#1d4ed8;color:#fff;text-decoration:none;border-radius:4px;font-size:12px;">
                  View
                </a>
              </td>
            </tr>
            """
        )

    rows_html = "".join(html_rows)
    checked_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    html_body = f"""
    <html>
      <body style="font-family:Arial,sans-serif;color:#111827;">
        <h2 style="margin-bottom:4px;">{html.escape(subject_prefix)}</h2>
        <p style="margin-top:0;color:#4b5563;font-size:13px;">
          Checked {checked_utc} via Google Flights ({html.escape(PROVIDER)}, mode={html.escape(SCAN_MODE)}).
          Confirm baggage allowances, seat selection, and change rules before purchasing.
        </p>
        <table style="border-collapse:collapse;width:100%;max-width:860px;text-align:left;">
          <thead>
            <tr style="background:#f3f4f6;font-size:12px;color:#374151;">
              <th style="padding:8px 10px;">Cabin / Route / Dates</th>
              <th style="padding:8px 10px;">Fare</th>
              <th style="padding:8px 10px;">Itinerary</th>
              <th style="padding:8px 10px;">Trigger</th>
              <th style="padding:8px 10px;">Link</th>
            </tr>
          </thead>
          <tbody>
            {rows_html}
          </tbody>
        </table>
      </body>
    </html>
    """

    recipient = _send_smtp_email(subject, "\n".join(plain_lines), html_body)
    print(f"[EMAIL] Sent {len(sorted_deals)} fare(s) to {recipient}.")


def _compute_health_status(health: dict[str, Any]) -> tuple[str, str]:
    ok_total = _as_int(health.get("lookups_ok_since_digest"))
    empty_total = _as_int(health.get("lookups_empty_since_digest"))
    failed_total = _as_int(health.get("lookups_failed_since_digest"))
    total_lookups = ok_total + empty_total + failed_total
    zero_streak = _as_int(health.get("consecutive_zero_ok_runs"))
    failure_rate = (failed_total / total_lookups) if total_lookups > 0 else 0.0

    if ok_total == 0 or zero_streak >= 2:
        return "ACTION NEEDED", "#b91c1c"
    if failure_rate >= 0.25 or zero_streak == 1:
        return "DEGRADED", "#b45309"
    return "HEALTHY", "#047857"


def build_weekly_digest(
    corridors: list[dict[str, Any]],
    today_best_map: dict[str, dict[str, Any]],
    today_stats_map: dict[str, dict[str, int]],
    last_seen_map: dict[str, dict[str, Any]],
    history: dict[str, list[float]],
    health: dict[str, Any],
    deals_alerted_this_run: int,
    plan_meta: dict[str, Any],
    run_stats: dict[str, Any],
) -> tuple[str, str, str]:
    status_label, status_color = _compute_health_status(health)

    ok_total = _as_int(health.get("lookups_ok_since_digest"))
    empty_total = _as_int(health.get("lookups_empty_since_digest"))
    failed_total = _as_int(health.get("lookups_failed_since_digest"))
    runs_total = _as_int(health.get("runs_since_digest"))
    deals_total = _as_int(health.get("deals_alerted_since_digest"))
    zero_streak = _as_int(health.get("consecutive_zero_ok_runs"))
    last_error = str(health.get("last_error_sample") or "").strip()
    prev_digest = str(health.get("last_digest_date") or "First digest")
    today_iso = date.today().isoformat()

    digest_rows: list[dict[str, Any]] = []
    for c in corridors:
        for cabin, rules in c["cabins"].items():
            cc_key = f"{c['id']}|{cabin}"
            best_today = today_best_map.get(cc_key)
            cached = last_seen_map.get(cc_key)
            entry = best_today if best_today is not None else cached
            is_today = best_today is not None
            stats = today_stats_map.get(cc_key)
            digest_rows.append(
                {
                    "cc_key": cc_key,
                    "corridor_id": c["id"],
                    "corridor_label": c["label"],
                    "direction": c.get("direction", "outbound"),
                    "cabin": cabin,
                    "cabin_label": CABIN_LABELS[cabin],
                    "max_price": float(rules["max_price"]),
                    "entry": entry,
                    "is_today": is_today,
                    "stats": stats,
                }
            )

    biz_prices = [
        r["entry"]["price"] for r in digest_rows if r["cabin"] == "business" and r["entry"] is not None
    ]
    econ_prices = [
        r["entry"]["price"] for r in digest_rows if r["cabin"] == "economy" and r["entry"] is not None
    ]
    biz_low_txt = f"${min(biz_prices):,.0f}" if biz_prices else "N/A"
    econ_low_txt = f"${min(econ_prices):,.0f}" if econ_prices else "N/A"

    subject = (
        f"Weekly Flight Digest [{status_label}] — "
        f"Lowest Biz {biz_low_txt} / Econ {econ_low_txt} ({today_iso})"
    )

    sorted_rows = sorted(
        digest_rows,
        key=lambda r: (
            0 if r["cabin"] == "business" else 1,
            0 if r["direction"] == "outbound" else 1,
            r["entry"]["price"] if r["entry"] is not None else float("inf"),
            r["corridor_id"],
        ),
    )

    sec_slot_txt = ""
    if plan_meta.get("secondary_slot"):
        sec_slot_txt = f", sec_slot={plan_meta['secondary_slot']}/{plan_meta['rotation_days']}"

    elapsed_s = int(run_stats.get("elapsed_sec", 0))
    elapsed_txt = f"{elapsed_s // 60}m {elapsed_s % 60:02d}s"
    slice_line = (
        f"Today's slice: {plan_meta['selected_pairs']}/{plan_meta['total_pairs']} pairs "
        f"(dir={plan_meta['active_dir']}{sec_slot_txt}) | Elapsed: {elapsed_txt}"
    )
    this_run_line = (
        f"This run: {run_stats['ok']} OK / {run_stats['empty']} empty / "
        f"{run_stats['failed']} failed lookup(s)"
    )

    plain_lines = [
        f"Weekly Flight Tracker Digest — {today_iso}",
        f"Status: {status_label}",
        f"Provider: {PROVIDER} (mode={FAST_FLIGHTS_FETCH_MODE}, scan_mode={SCAN_MODE})",
        slice_line,
        this_run_line,
        f"Previous digest: {prev_digest}",
        (
            f"Since last digest: {runs_total} run(s) | "
            f"{ok_total} OK / {empty_total} empty / {failed_total} failed lookup(s) | "
            f"{deals_total} deal(s) emailed ({deals_alerted_this_run} today)"
        ),
        f"Consecutive zero-result runs: {zero_streak}",
    ]
    if last_error:
        plain_lines.append(f"Last error sample: {last_error}")
    plain_lines.append("")
    plain_lines.append("Latest Best Fares Across All 22 Bidirectional Corridors:")

    html_rows: list[str] = []
    for r in sorted_rows:
        entry = r["entry"]
        badge_bg = "#312e81" if r["cabin"] == "business" else "#0f766e"
        dir_tag = "OUT" if r["direction"] == "outbound" else "REV"
        cap = float(r["max_price"])
        stats = r["stats"]

        if stats is not None:
            status_note = f"Today: {stats['ok']}/{stats['total']} OK"
            if stats["failed"]:
                status_note += f" ({stats['failed']} err)"
        elif entry is not None:
            status_note = f"Cached from {entry.get('seen_date', 'prior run')}"
        else:
            status_note = "Queued in rotation"

        hist_key = entry.get("route_key") if entry is not None else None
        samples = list(history.get(hist_key) or []) if hist_key else []
        if samples:
            hist_txt = (
                f"Low ${min(samples):,.0f} · Med ${statistics.median(samples):,.0f} "
                f"· High ${max(samples):,.0f} ({len(samples)} obs)"
            )
        else:
            hist_txt = "Building history"

        if entry is not None:
            price = float(entry["price"])
            if price <= cap:
                cap_txt = f"Under cap (${cap:,.0f})"
                cap_color = "#047857"
            elif entry.get("is_deal"):
                cap_txt = f"Rule trigger (+${price - cap:,.0f} over ${cap:,.0f})"
                cap_color = "#b45309"
            else:
                cap_txt = f"+${price - cap:,.0f} over ${cap:,.0f} cap"
                cap_color = "#6b7280"

            stops_raw = entry.get("stops")
            stops_txt = (
                "Nonstop"
                if stops_raw == 0
                else (f"{stops_raw} stop(s)" if stops_raw is not None else "Check link")
            )
            fresh_tag = "Today" if r["is_today"] else f"Seen {entry.get('seen_date', '?')}"

            plain_lines.append(
                f"- [{r['cabin_label']}|{dir_tag}] {r['corridor_label']} ({entry['airport_pair']}): "
                f"${price:,.0f} ({fresh_tag} | {entry['outbound_date']} -> {entry['return_date']}, "
                f"{entry['window_label']}) | {cap_txt} | {hist_txt}"
            )
            plain_lines.append(
                f"  {entry['airlines']} | {stops_txt} | {entry['duration']} | {entry['url']}"
            )

            fare_cell = (
                f"<strong style='font-size:15px;color:#111827;'>${price:,.0f}</strong><br/>"
                f"<span style='color:{cap_color};font-size:11px;font-weight:bold;'>{html.escape(cap_txt)}</span>"
            )
            dates_cell = (
                f"<strong>{html.escape(r['corridor_label'])}</strong> "
                f"<span style='color:#6b7280;font-size:11px;'>({html.escape(entry['airport_pair'])})</span><br/>"
                f"<span style='color:#4b5563;font-size:12px;'>{html.escape(entry['outbound_date'])} &rarr; {html.escape(entry['return_date'])}</span><br/>"
                f"<span style='color:#6b7280;font-size:11px;'>{html.escape(entry['window_label'])} &middot; {html.escape(entry['airlines'])} &middot; {html.escape(stops_txt)}</span>"
            )
            link_cell = (
                f"<a href='{html.escape(entry['url'], quote=True)}' "
                "style='display:inline-block;padding:5px 10px;background:#1d4ed8;color:#fff;text-decoration:none;border-radius:4px;font-size:12px;'>View</a>"
            )
        else:
            plain_lines.append(
                f"- [{r['cabin_label']}|{dir_tag}] {r['corridor_label']}: "
                f"No fare recorded yet ({status_note})"
            )
            fare_cell = "<span style='color:#6b7280;font-weight:bold;'>Pending</span>"
            dates_cell = (
                f"<strong>{html.escape(r['corridor_label'])}</strong><br/>"
                f"<span style='color:#6b7280;font-size:12px;'>{html.escape(status_note)}</span>"
            )
            link_cell = "<span style='color:#9ca3af;font-size:12px;'>—</span>"

        html_rows.append(
            f"""
            <tr>
              <td style="padding:9px 10px;border-bottom:1px solid #e5e7eb;vertical-align:top;">
                <span style="display:inline-block;padding:2px 6px;background:{badge_bg};color:#fff;border-radius:3px;font-size:10px;font-weight:bold;margin-right:4px;">
                  {html.escape(r['cabin_label'].upper())}
                </span>
                <span style="display:inline-block;padding:2px 5px;background:#e5e7eb;color:#374151;border-radius:3px;font-size:10px;font-weight:bold;">
                  {dir_tag}
                </span><br/>
                {dates_cell}
              </td>
              <td style="padding:9px 10px;border-bottom:1px solid #e5e7eb;vertical-align:top;">
                {fare_cell}
              </td>
              <td style="padding:9px 10px;border-bottom:1px solid #e5e7eb;font-size:12px;color:#374151;vertical-align:top;">
                {html.escape(hist_txt)}<br/>
                <span style="color:#6b7280;font-size:11px;">{html.escape(status_note)}</span>
              </td>
              <td style="padding:9px 10px;border-bottom:1px solid #e5e7eb;vertical-align:top;">
                {link_cell}
              </td>
            </tr>
            """
        )

    error_block = ""
    if last_error:
        error_block = (
            "<p style='margin:10px 0 0;padding:8px 10px;background:#fef2f2;border-left:3px solid #b91c1c;"
            f"font-size:12px;color:#7f1d1d;'><strong>Latest error:</strong> {html.escape(last_error)}</p>"
        )

    active_windows_txt = ", ".join(f"+{lead}d/{nights}n" for lead, nights in DEFAULT_DATE_WINDOWS)
    rows_html = "".join(html_rows)
    utc_time_txt = datetime.now(timezone.utc).strftime("%H:%M UTC")
    state_file_txt = html.escape(str(STATE_FILE))

    html_body = f"""
    <html>
      <body style="font-family:Arial,sans-serif;color:#111827;">
        <div style="max-width:880px;">
          <h2 style="margin-bottom:6px;">
            Weekly Flight Tracker Digest
            <span style="display:inline-block;margin-left:8px;padding:3px 9px;background:{status_color};color:#fff;border-radius:4px;font-size:12px;vertical-align:middle;">
              {html.escape(status_label)}
            </span>
          </h2>
          <p style="margin-top:0;color:#4b5563;font-size:13px;">
            Report date: {today_iso} ({utc_time_txt}) &middot;
            Previous digest: {html.escape(prev_digest)} &middot;
            Provider: {html.escape(PROVIDER)} ({html.escape(FAST_FLIGHTS_FETCH_MODE)}) &middot;
            Scan mode: {html.escape(SCAN_MODE)} &middot;
            Elapsed: {html.escape(elapsed_txt)}
          </p>

          <table style="border-collapse:collapse;width:100%;margin:12px 0 16px;background:#f9fafb;border:1px solid #e5e7eb;font-size:13px;">
            <tr>
              <td style="padding:10px 12px;border-right:1px solid #e5e7eb;">
                <span style="color:#6b7280;font-size:11px;display:block;">Runs Since Last Digest</span>
                <strong>{runs_total}</strong>
                <span style="color:#6b7280;font-size:11px;display:block;">This run: {run_stats['ok']}/{run_stats['total']} OK</span>
              </td>
              <td style="padding:10px 12px;border-right:1px solid #e5e7eb;">
                <span style="color:#6b7280;font-size:11px;display:block;">Lookups (OK / Empty / Failed)</span>
                <strong>{ok_total} / {empty_total} / {failed_total}</strong>
              </td>
              <td style="padding:10px 12px;border-right:1px solid #e5e7eb;">
                <span style="color:#6b7280;font-size:11px;display:block;">Deals Alerted</span>
                <strong>{deals_total}</strong> ({deals_alerted_this_run} today)
              </td>
              <td style="padding:10px 12px;">
                <span style="color:#6b7280;font-size:11px;display:block;">Lowest Latest Tracked</span>
                <strong>Biz {html.escape(biz_low_txt)} &middot; Econ {html.escape(econ_low_txt)}</strong>
              </td>
            </tr>
          </table>
          {error_block}

          <h3 style="margin:18px 0 8px;font-size:15px;">Latest Best Fares (All 22 Bidirectional Corridors)</h3>
          <table style="border-collapse:collapse;width:100%;text-align:left;">
            <thead>
              <tr style="background:#f3f4f6;font-size:12px;color:#374151;">
                <th style="padding:8px 10px;">Cabin / Dir / Best Itinerary</th>
                <th style="padding:8px 10px;">Fare vs. Cap</th>
                <th style="padding:8px 10px;">Observed History &amp; Freshness</th>
                <th style="padding:8px 10px;">Link</th>
              </tr>
            </thead>
            <tbody>
              {rows_html}
            </tbody>
          </table>

          <p style="margin-top:14px;color:#6b7280;font-size:11px;">
            Active rolling windows: {html.escape(active_windows_txt)}.
            Secondary hubs rotated over {SECONDARY_ROTATION_DAYS} day(s) in balanced mode (DCA, BWI, LIN, ORY, SAW).
            State file: {state_file_txt}.
          </p>
        </div>
      </body>
    </html>
    """

    return subject, "\n".join(plain_lines), html_body


def send_weekly_digest(subject: str, plain_body: str, html_body: str) -> None:
    recipient = _send_smtp_email(subject, plain_body, html_body)
    print(f"[DIGEST] Sent weekly summary email to {recipient}.")


def main() -> int:
    start_monotonic = time.monotonic()
    dry_run = os.environ.get("DRY_RUN", "false").strip().lower() == "true"
    if PROVIDER not in {"fast_flights", "serpapi"}:
        print(f"Error: Unknown PROVIDER '{PROVIDER}'. Use 'fast_flights' or 'serpapi'.", file=sys.stderr)
        return 1
    if SCAN_MODE not in {"balanced", "primary", "outbound", "all"}:
        print(
            f"Error: Unknown SCAN_MODE '{SCAN_MODE}'. Use 'balanced', 'primary', 'outbound', or 'all'.",
            file=sys.stderr,
        )
        return 1

    serpapi_client = None
    if PROVIDER == "serpapi":
        api_key = os.environ.get("SERPAPI_API_KEY", "").strip()
        if not api_key:
            print("Error: SERPAPI_API_KEY is required when PROVIDER=serpapi.", file=sys.stderr)
            return 1
        import serpapi

        serpapi_client = serpapi.Client(api_key=api_key)

    if not dry_run and (
        not os.environ.get("GMAIL_USER", "").strip()
        or not os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    ):
        print("Error: GMAIL_USER and GMAIL_APP_PASSWORD are required (or set DRY_RUN=true).", file=sys.stderr)
        return 1

    selected_pairs_map, plan_meta = build_run_plan(
        CORRIDORS, PROVIDER, SCAN_MODE, SECONDARY_ROTATION_DAYS
    )
    planned_lookups = sum(
        len(selected_pairs_map.get(c["id"], [])) * len(c["cabins"]) * len(get_corridor_date_entries(c))
        for c in CORRIDORS
    )

    slot_info = (
        f", secondary_slot={plan_meta['secondary_slot']}/{plan_meta['rotation_days']}"
        if plan_meta.get("secondary_slot")
        else ""
    )
    print(
        f"[INFO] Starting check on {date.today().isoformat()} "
        f"(provider={PROVIDER}, mode={FAST_FLIGHTS_FETCH_MODE}, scan_mode={SCAN_MODE}, "
        f"active_dir={plan_meta['active_dir']}{slot_info}, "
        f"pairs={plan_meta['selected_pairs']}/{plan_meta['total_pairs']}, "
        f"planned_lookups={planned_lookups}, dry_run={dry_run}, report_all={REPORT_ALL}, "
        f"force_digest={FORCE_DIGEST})"
    )

    state = load_state()
    health: dict[str, Any] = state["health"]
    last_seen: dict[str, dict[str, Any]] = state["last_seen"]
    alerts_to_send: list[dict[str, Any]] = []
    today_best_map: dict[str, dict[str, Any]] = {}
    today_stats_map: dict[str, dict[str, int]] = {}

    today_iso = date.today().isoformat()
    request_count = 0
    run_ok = 0
    run_empty = 0
    run_failed = 0
    last_error_this_run = ""

    for corridor in CORRIDORS:
        airport_pairs = selected_pairs_map.get(corridor["id"], [])
        if not airport_pairs:
            continue

        date_entries = get_corridor_date_entries(corridor)
        if not date_entries:
            print(f"[INFO] Skipping {corridor['id']}: no future dates configured.")
            continue

        pair_summary = ", ".join(f"{o}->{d}" for o, d in airport_pairs)
        window_summary = ", ".join(f"{o}..{r} ({lbl})" for o, r, _, lbl in date_entries)
        print(
            f"[INFO] {corridor['id']} ({corridor['label']}) pairs=[{pair_summary}] "
            f"windows=[{window_summary}]"
        )

        for orig, dest in airport_pairs:
            for cabin, rules in corridor["cabins"].items():
                cc_key = f"{corridor['id']}|{cabin}"
                stats = today_stats_map.setdefault(
                    cc_key, {"total": 0, "ok": 0, "empty": 0, "failed": 0}
                )
                pair_label = f"{orig}-{dest}".replace(",", "/")
                route_key = f"{corridor['id']}|{pair_label}|{cabin}"

                for outbound_date, return_date, window_tag, window_label in date_entries:
                    if PROVIDER == "fast_flights" and request_count > 0:
                        time.sleep(random.uniform(*REQUEST_DELAY_SECONDS))
                    request_count += 1
                    stats["total"] += 1

                    try:
                        if PROVIDER == "serpapi":
                            quote = fetch_via_serpapi(
                                serpapi_client, orig, dest, outbound_date, return_date, cabin
                            )
                        else:
                            quote = fetch_via_fast_flights(
                                orig, dest, outbound_date, return_date, cabin, route_key
                            )
                    except Exception as exc:
                        run_failed += 1
                        stats["failed"] += 1
                        clean_err, _ = _classify_fetch_error(exc)
                        err_msg = f"{route_key} ({outbound_date}): {clean_err}"
                        last_error_this_run = err_msg[:240]
                        print(f"[WARN] Failed {err_msg}", file=sys.stderr)
                        continue

                    if not quote:
                        run_empty += 1
                        stats["empty"] += 1
                        print(
                            f"[INFO] No priced options for {route_key} "
                            f"({outbound_date} -> {return_date}, {window_label})"
                        )
                        continue

                    run_ok += 1
                    stats["ok"] += 1

                    deal, matched_discount, hit_cap = evaluate_discount(
                        quote,
                        corridor["id"],
                        corridor["label"],
                        route_key,
                        cabin,
                        rules,
                        outbound_date,
                        return_date,
                        window_tag,
                        window_label,
                        state["history"],
                    )

                    prev_today_best = today_best_map.get(cc_key)
                    if prev_today_best is None or quote["price"] < prev_today_best["price"]:
                        today_best_map[cc_key] = {
                            **quote,
                            "route_key": route_key,
                            "outbound_date": outbound_date,
                            "return_date": return_date,
                            "window_label": window_label,
                            "is_deal": matched_discount,
                            "hit_cap": hit_cap,
                            "seen_date": today_iso,
                        }

                    if deal and should_alert(deal, state["alerts"]):
                        alerts_to_send.append(deal)
                        tag = "SNAPSHOT" if deal["is_snapshot"] else "DEAL"
                        print(
                            f"[{tag}] [{deal['cabin_label']}] {deal['corridor_label']} "
                            f"({deal['airport_pair']}) {outbound_date} "
                            f"({window_label}): ${deal['price']:,.0f} ({'; '.join(deal['reasons'])})"
                        )

    elapsed_sec = time.monotonic() - start_monotonic
    run_stats = {
        "total": request_count,
        "ok": run_ok,
        "empty": run_empty,
        "failed": run_failed,
        "elapsed_sec": elapsed_sec,
    }

    for cc_key, best_entry in today_best_map.items():
        last_seen[cc_key] = best_entry

    health["last_run_at"] = datetime.now(timezone.utc).isoformat()
    health["last_provider"] = PROVIDER
    health["last_fetch_mode"] = FAST_FLIGHTS_FETCH_MODE
    health["last_scan_mode"] = SCAN_MODE
    health["runs_since_digest"] = _as_int(health.get("runs_since_digest")) + 1
    health["lookups_ok_since_digest"] = _as_int(health.get("lookups_ok_since_digest")) + run_ok
    health["lookups_empty_since_digest"] = _as_int(health.get("lookups_empty_since_digest")) + run_empty
    health["lookups_failed_since_digest"] = _as_int(health.get("lookups_failed_since_digest")) + run_failed
    if request_count > 0 and run_ok == 0:
        health["consecutive_zero_ok_runs"] = _as_int(health.get("consecutive_zero_ok_runs")) + 1
    elif run_ok > 0:
        health["consecutive_zero_ok_runs"] = 0
    if last_error_this_run:
        health["last_error_sample"] = last_error_this_run

    exit_code = 0
    deals_sent_this_run = 0

    if alerts_to_send:
        if dry_run:
            print(f"[DRY RUN] Would email {len(alerts_to_send)} fare(s). Skipping SMTP.")
        else:
            try:
                send_email_alert(alerts_to_send)
                now_iso = datetime.now(timezone.utc).isoformat()
                for d in alerts_to_send:
                    if not d.get("is_snapshot"):
                        state["alerts"][d["state_key"]] = {
                            "last_price": d["price"],
                            "last_alerted_at": now_iso,
                            "outbound_date": d["outbound_date"],
                        }
                        deals_sent_this_run += 1
                health["deals_alerted_since_digest"] = (
                    _as_int(health.get("deals_alerted_since_digest")) + deals_sent_this_run
                )
            except Exception as exc:
                exit_code = 1
                health["last_error_sample"] = f"Alert SMTP error: {exc}"[:240]
                print(f"[ERROR] Failed to send deal alert email: {exc}", file=sys.stderr)
    else:
        print(
            f"[INFO] Completed {request_count} lookup(s) in {int(elapsed_sec // 60)}m {int(elapsed_sec % 60):02d}s "
            f"({run_ok} OK / {run_empty} empty / {run_failed} failed). No new deal alerts triggered."
        )

    digest_due = should_send_weekly_digest(health)
    if digest_due:
        subject, plain_body, html_body = build_weekly_digest(
            CORRIDORS,
            today_best_map,
            today_stats_map,
            last_seen,
            state["history"],
            health,
            deals_sent_this_run,
            plan_meta,
            run_stats,
        )
        if dry_run:
            print(f"[DRY RUN] Weekly digest WOULD send:\nSubject: {subject}\n{plain_body}")
        else:
            try:
                send_weekly_digest(subject, plain_body, html_body)
                health["last_digest_date"] = today_iso
                health["runs_since_digest"] = 0
                health["lookups_ok_since_digest"] = 0
                health["lookups_empty_since_digest"] = 0
                health["lookups_failed_since_digest"] = 0
                health["deals_alerted_since_digest"] = 0
                health["last_error_sample"] = ""
            except Exception as exc:
                exit_code = 1
                print(f"[ERROR] Failed to send weekly digest email: {exc}", file=sys.stderr)

    if not dry_run:
        save_state(state)

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
