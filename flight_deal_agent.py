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
REQUEST_DELAY_SECONDS = (2.5, 5.5)  # Polite pause between fast-flights requests
CURRENCY = "USD"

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
# CORRIDORS, CABINS & THRESHOLDS
# Departures: DSS (Dakar) or WAS (default IAD)
# Destinations: WAS (IAD), SIN, Milan (MXP), Paris (CDG), Lisbon (LIS), Turkey (IST)
#
# Adding extra airports increases runtime and throttling risk on fast-flights:
#   WAS: optional "DCA", "BWI" (or test metro code "WAS")
#   Milan: optional "LIN", "BGY" (or test metro code "MIL")
#   Paris: optional "ORY" (or test metro code "PAR")
#   Turkey: optional "SAW" (Istanbul Sabiha), "AYT" (Antalya), "ESB" (Ankara)
# Optional per-corridor override: add "date_windows": [(7, 7), (30, 14)]
# ---------------------------------------------------------------------------
CORRIDORS: list[dict[str, Any]] = [
    # --- Departing DSS (Dakar) ---
    {
        "id": "DSS-WAS",
        "label": "DSS → WAS",
        "origins": ["DSS"],
        "destinations": ["IAD"],  # Optional: add "DCA", "BWI"
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 900, "min_discount_pct": 20},
            "business": {"max_price": 2600, "min_discount_pct": 25},
        },
    },
    {
        "id": "DSS-SIN",
        "label": "DSS → SIN",
        "origins": ["DSS"],
        "destinations": ["SIN"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 1100, "min_discount_pct": 20},
            "business": {"max_price": 3400, "min_discount_pct": 25},
        },
    },
    {
        "id": "DSS-MIL",
        "label": "DSS → Milan",
        "origins": ["DSS"],
        "destinations": ["MXP"],  # Optional: add "LIN"
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 650, "min_discount_pct": 20},
            "business": {"max_price": 1900, "min_discount_pct": 25},
        },
    },
    {
        "id": "DSS-PAR",
        "label": "DSS → Paris",
        "origins": ["DSS"],
        "destinations": ["CDG"],  # Optional: add "ORY"
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 600, "min_discount_pct": 20},
            "business": {"max_price": 1700, "min_discount_pct": 25},
        },
    },
    {
        "id": "DSS-LIS",
        "label": "DSS → Lisbon",
        "origins": ["DSS"],
        "destinations": ["LIS"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 450, "min_discount_pct": 20},
            "business": {"max_price": 1400, "min_discount_pct": 25},
        },
    },
    {
        "id": "DSS-IST",
        "label": "DSS → Turkey",
        "origins": ["DSS"],
        "destinations": ["IST"],  # Optional: add "SAW", "AYT", "ESB"
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 700, "min_discount_pct": 20},
            "business": {"max_price": 2100, "min_discount_pct": 25},
        },
    },
    # --- Departing WAS (Washington, D.C. metro — default IAD) ---
    {
        "id": "WAS-SIN",
        "label": "WAS → SIN",
        "origins": ["IAD"],  # Optional: add "DCA", "BWI"
        "destinations": ["SIN"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 950, "min_discount_pct": 20},
            "business": {"max_price": 3600, "min_discount_pct": 25},
        },
    },
    {
        "id": "WAS-MIL",
        "label": "WAS → Milan",
        "origins": ["IAD"],  # Optional: add "DCA", "BWI"
        "destinations": ["MXP"],  # Optional: add "LIN"
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 650, "min_discount_pct": 20},
            "business": {"max_price": 2400, "min_discount_pct": 25},
        },
    },
    {
        "id": "WAS-PAR",
        "label": "WAS → Paris",
        "origins": ["IAD"],  # Optional: add "DCA", "BWI"
        "destinations": ["CDG"],  # Optional: add "ORY"
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 650, "min_discount_pct": 20},
            "business": {"max_price": 2400, "min_discount_pct": 25},
        },
    },
    {
        "id": "WAS-LIS",
        "label": "WAS → Lisbon",
        "origins": ["IAD"],  # Optional: add "DCA", "BWI"
        "destinations": ["LIS"],
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 600, "min_discount_pct": 20},
            "business": {"max_price": 2200, "min_discount_pct": 25},
        },
    },
    {
        "id": "WAS-IST",
        "label": "WAS → Turkey",
        "origins": ["IAD"],  # Optional: add "DCA", "BWI"
        "destinations": ["IST"],  # Optional: add "SAW", "AYT", "ESB"
        "fixed_dates": [],
        "cabins": {
            "economy": {"max_price": 750, "min_discount_pct": 20},
            "business": {"max_price": 2600, "min_discount_pct": 25},
        },
    },
]

STOP_SPAM_COOLDOWN_DAYS = 7
MIN_PRICE_REDROP_PCT = 5.0
MIN_BASELINE_SAMPLES = 3
MAX_HISTORY_SAMPLES = 60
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
    }


def _as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def load_state() -> dict[str, Any]:
    default_health = _default_health()
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if any(k in data for k in ("alerts", "history", "health")):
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
                        "health": merged_health,
                    }
                # Migrate v1 flat state.json format
                return {"alerts": data, "history": {}, "health": default_health}
        except (json.JSONDecodeError, OSError):
            pass
    return {"alerts": {}, "history": {}, "health": default_health}


def save_state(state: dict[str, Any]) -> None:
    today_str = date.today().isoformat()
    pruned_alerts = {
        k: v
        for k, v in state["alerts"].items()
        if v.get("outbound_date", "9999-12-31") >= today_str
    }
    trimmed_history = {
        k: v[-MAX_HISTORY_SAMPLES:]
        for k, v in state["history"].items()
        if isinstance(v, list)
    }
    payload = {
        "alerts": pruned_alerts,
        "history": trimmed_history,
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
    """Fall back to a supported browser profile when fast-flights requests a removed one."""
    try:
        import primp
    except ImportError:
        return

    fallback_profiles = ("chrome", "chrome_131", "chrome_133", "random", None)

    def _make_wrapper(orig: Any) -> Any:
        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            global _PRIMP_NOTICE_SHOWN
            requested = kwargs.get("impersonate")
            if not requested:
                return orig(*args, **kwargs)

            candidates = list(dict.fromkeys((requested, *fallback_profiles)))
            last_exc: Exception | None = None
            for candidate in candidates:
                call_kwargs = dict(kwargs)
                if candidate is None:
                    call_kwargs.pop("impersonate", None)
                else:
                    call_kwargs["impersonate"] = candidate
                try:
                    result = orig(*args, **call_kwargs)
                    if candidate != requested and not _PRIMP_NOTICE_SHOWN:
                        print(f"[INFO] Patched primp impersonate: '{requested}' -> '{candidate}'")
                        _PRIMP_NOTICE_SHOWN = True
                    return result
                except Exception as exc:
                    msg = str(exc).lower()
                    if "invalid impersonate" not in msg and "unknown impersonate" not in msg:
                        raise
                    last_exc = exc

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
) -> dict[str, Any] | None:
    _patch_primp_impersonate()
    from fast_flights import FlightData, Passengers, get_flights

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
    stops = stops_raw if isinstance(stops_raw, int) and not isinstance(stops_raw, bool) else None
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
) -> tuple[dict[str, Any] | None, bool]:
    """Return (deal_or_snapshot_dict_or_None, matched_discount_rule)."""
    price = quote["price"]
    prior_samples = list(history.get(route_key) or [])
    observed_median = (
        statistics.median(prior_samples) if len(prior_samples) >= MIN_BASELINE_SAMPLES else None
    )

    reasons: list[str] = []
    max_price = float(rules["max_price"])
    min_disc = float(rules["min_discount_pct"])

    if price <= max_price:
        reasons.append(f"Under {CABIN_LABELS[cabin]} cap (${max_price:,.0f})")

    if quote["typical_low"] and quote["typical_low"] > 0:
        disc_pct = ((quote["typical_low"] - price) / quote["typical_low"]) * 100.0
        if disc_pct >= min_disc:
            reasons.append(f"{disc_pct:.0f}% below Google typical low (${quote['typical_low']:,.0f})")
    elif observed_median and observed_median > 0:
        disc_pct = ((observed_median - price) / observed_median) * 100.0
        if disc_pct >= min_disc:
            reasons.append(f"{disc_pct:.0f}% below observed median (${observed_median:,.0f})")

    if quote["price_level"] == "low" and not reasons:
        reasons.append("Google Flights flags fare as 'low'")

    # Record observation after computing baseline so today doesn't dilute itself
    prior_samples.append(round(price, 2))
    history[route_key] = prior_samples[-MAX_HISTORY_SAMPLES:]

    matched_discount = bool(reasons)
    is_snapshot = False
    if not matched_discount:
        print(
            f"[SKIP] {route_key} {outbound_date} ({window_label}): ${price:,.0f} "
            f"(level={quote['price_level']}, median={f'${observed_median:,.0f}' if observed_median else 'building'})"
        )
        if not REPORT_ALL:
            return None, False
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
            "is_snapshot": is_snapshot,
        },
        matched_discount,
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
        return True  # Catch-up if PC was off on the configured digest day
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

    plain_lines = [f"Flight fares detected via {PROVIDER}:\n"]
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

    html_body = f"""
    <html>
      <body style="font-family:Arial,sans-serif;color:#111827;">
        <h2 style="margin-bottom:4px;">{html.escape(subject_prefix)}</h2>
        <p style="margin-top:0;color:#4b5563;font-size:13px;">
          Checked {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} via Google Flights ({html.escape(PROVIDER)}).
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
            {''.join(html_rows)}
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
    route_summaries: list[dict[str, Any]],
    history: dict[str, list[float]],
    health: dict[str, Any],
    deals_alerted_this_run: int,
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

    biz_prices = [
        r["best"]["price"] for r in route_summaries if r["cabin"] == "business" and r["best"] is not None
    ]
    econ_prices = [
        r["best"]["price"] for r in route_summaries if r["cabin"] == "economy" and r["best"] is not None
    ]
    biz_low_txt = f"${min(biz_prices):,.0f}" if biz_prices else "N/A"
    econ_low_txt = f"${min(econ_prices):,.0f}" if econ_prices else "N/A"

    subject = (
        f"Weekly Flight Digest [{status_label}] — "
        f"Lowest Biz {biz_low_txt} / Econ {econ_low_txt} ({date.today().isoformat()})"
    )

    sorted_summaries = sorted(
        route_summaries,
        key=lambda r: (
            0 if r["cabin"] == "business" else 1,
            r["best"]["price"] if r["best"] is not None else float("inf"),
            r["route_key"],
        ),
    )

    plain_lines = [
        f"Weekly Flight Tracker Digest — {date.today().isoformat()}",
        f"Status: {status_label}",
        f"Provider: {PROVIDER} (mode={FAST_FLIGHTS_FETCH_MODE})",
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
    plain_lines.append("Best Fares Observed Today (All Route x Cabin Pairs):")

    html_rows: list[str] = []
    for r in sorted_summaries:
        samples = list(history.get(r["route_key"]) or [])
        if samples:
            hist_txt = (
                f"Low ${min(samples):,.0f} · Med ${statistics.median(samples):,.0f} "
                f"· High ${max(samples):,.0f} ({len(samples)} obs)"
            )
        else:
            hist_txt = "Building history"

        badge_bg = "#312e81" if r["cabin"] == "business" else "#0f766e"
        best = r["best"]
        cap = float(r["max_price"])
        window_stats = f"{r['ok']}/{r['total']} windows OK"
        if r["failed"]:
            window_stats += f" ({r['failed']} err)"

        if best is not None:
            price = float(best["price"])
            if best["is_deal"]:
                cap_txt = f"Hit trigger (cap ${cap:,.0f})"
                cap_color = "#047857"
            elif price <= cap:
                cap_txt = f"Under cap (${cap:,.0f})"
                cap_color = "#047857"
            else:
                cap_txt = f"+${price - cap:,.0f} over ${cap:,.0f} cap"
                cap_color = "#6b7280"

            stops_txt = (
                "Nonstop"
                if best["stops"] == 0
                else (f"{best['stops']} stop(s)" if best["stops"] is not None else "Check link")
            )

            plain_lines.append(
                f"- [{r['cabin_label']}] {r['corridor_label']} ({best['airport_pair']}): ${price:,.0f} "
                f"({best['outbound_date']} -> {best['return_date']}, {best['window_label']}) | "
                f"{cap_txt} | {hist_txt} | {window_stats}"
            )
            plain_lines.append(f"  {best['airlines']} | {stops_txt} | {best['duration']} | {best['url']}")

            fare_cell = (
                f"<strong style='font-size:15px;color:#111827;'>${price:,.0f}</strong><br/>"
                f"<span style='color:{cap_color};font-size:11px;font-weight:bold;'>{html.escape(cap_txt)}</span>"
            )
            dates_cell = (
                f"<strong>{html.escape(r['corridor_label'])}</strong> "
                f"<span style='color:#6b7280;font-size:11px;'>({html.escape(best['airport_pair'])})</span><br/>"
                f"<span style='color:#4b5563;font-size:12px;'>{html.escape(best['outbound_date'])} &rarr; {html.escape(best['return_date'])}</span><br/>"
                f"<span style='color:#6b7280;font-size:11px;'>{html.escape(best['window_label'])} &middot; {html.escape(best['airlines'])} &middot; {html.escape(stops_txt)}</span>"
            )
            link_cell = (
                f"<a href='{html.escape(best['url'], quote=True)}' "
                "style='display:inline-block;padding:5px 10px;background:#1d4ed8;color:#fff;text-decoration:none;border-radius:4px;font-size:12px;'>View</a>"
            )
        else:
            plain_lines.append(
                f"- [{r['cabin_label']}] {r['corridor_label']} ({r['pair_label']}): "
                f"No fare returned today | {hist_txt} | {window_stats}"
            )
            fare_cell = "<span style='color:#b91c1c;font-weight:bold;'>No fare</span>"
            dates_cell = (
                f"<strong>{html.escape(r['corridor_label'])}</strong> "
                f"<span style='color:#6b7280;font-size:11px;'>({html.escape(r['pair_label'])})</span><br/>"
                "<span style='color:#6b7280;font-size:12px;'>No priced options returned across active windows</span>"
            )
            link_cell = "<span style='color:#9ca3af;font-size:12px;'>—</span>"

        html_rows.append(
            f"""
            <tr>
              <td style="padding:10px;border-bottom:1px solid #e5e7eb;vertical-align:top;">
                <span style="display:inline-block;padding:2px 7px;background:{badge_bg};color:#fff;border-radius:3px;font-size:11px;font-weight:bold;margin-bottom:4px;">
                  {html.escape(r['cabin_label'].upper())}
                </span><br/>
                {dates_cell}
              </td>
              <td style="padding:10px;border-bottom:1px solid #e5e7eb;vertical-align:top;">
                {fare_cell}
              </td>
              <td style="padding:10px;border-bottom:1px solid #e5e7eb;font-size:12px;color:#374151;vertical-align:top;">
                {html.escape(hist_txt)}<br/>
                <span style="color:#6b7280;font-size:11px;">{html.escape(window_stats)}</span>
              </td>
              <td style="padding:10px;border-bottom:1px solid #e5e7eb;vertical-align:top;">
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

    html_body = f"""
    <html>
      <body style="font-family:Arial,sans-serif;color:#111827;">
        <div style="max-width:860px;">
          <h2 style="margin-bottom:6px;">
            Weekly Flight Tracker Digest
            <span style="display:inline-block;margin-left:8px;padding:3px 9px;background:{status_color};color:#fff;border-radius:4px;font-size:12px;vertical-align:middle;">
              {html.escape(status_label)}
            </span>
          </h2>
          <p style="margin-top:0;color:#4b5563;font-size:13px;">
            Report date: {date.today().isoformat()} ({datetime.now(timezone.utc).strftime('%H:%M UTC')}) &middot;
            Previous digest: {html.escape(prev_digest)} &middot;
            Provider: {html.escape(PROVIDER)} ({html.escape(FAST_FLIGHTS_FETCH_MODE)})
          </p>

          <table style="border-collapse:collapse;width:100%;margin:12px 0 16px;background:#f9fafb;border:1px solid #e5e7eb;font-size:13px;">
            <tr>
              <td style="padding:10px 12px;border-right:1px solid #e5e7eb;">
                <span style="color:#6b7280;font-size:11px;display:block;">Runs Since Last Digest</span>
                <strong>{runs_total}</strong>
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
                <span style="color:#6b7280;font-size:11px;display:block;">Lowest Found Today</span>
                <strong>Biz {html.escape(biz_low_txt)} &middot; Econ {html.escape(econ_low_txt)}</strong>
              </td>
            </tr>
          </table>
          {error_block}

          <h3 style="margin:18px 0 8px;font-size:15px;">Best Fares Seen Today (Cheapest Rolling Window per Route)</h3>
          <table style="border-collapse:collapse;width:100%;text-align:left;">
            <thead>
              <tr style="background:#f3f4f6;font-size:12px;color:#374151;">
                <th style="padding:8px 10px;">Cabin / Best Itinerary</th>
                <th style="padding:8px 10px;">Fare vs. Cap</th>
                <th style="padding:8px 10px;">Observed History</th>
                <th style="padding:8px 10px;">Link</th>
              </tr>
            </thead>
            <tbody>
              {''.join(html_rows)}
            </tbody>
          </table>

          <p style="margin-top:14px;color:#6b7280;font-size:11px;">
            Active rolling windows: {html.escape(', '.join(f'+{l}d/{d}n' for l, d in DEFAULT_DATE_WINDOWS))}.
            State file: {html.escape(str(STATE_FILE))}.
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
    dry_run = os.environ.get("DRY_RUN", "false").strip().lower() == "true"
    if PROVIDER not in {"fast_flights", "serpapi"}:
        print(f"Error: Unknown PROVIDER '{PROVIDER}'. Use 'fast_flights' or 'serpapi'.", file=sys.stderr)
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

    print(
        f"[INFO] Starting check on {date.today().isoformat()} "
        f"(provider={PROVIDER}, mode={FAST_FLIGHTS_FETCH_MODE}, dry_run={dry_run}, "
        f"report_all={REPORT_ALL}, digest_day={WEEKLY_DIGEST_DAY}, force_digest={FORCE_DIGEST})"
    )

    state = load_state()
    health: dict[str, Any] = state["health"]
    alerts_to_send: list[dict[str, Any]] = []
    route_summaries: list[dict[str, Any]] = []

    request_count = 0
    run_ok = 0
    run_empty = 0
    run_failed = 0
    last_error_this_run = ""

    for corridor in CORRIDORS:
        date_entries = get_corridor_date_entries(corridor)
        if not date_entries:
            print(f"[INFO] Skipping {corridor['id']}: no future dates configured.")
            continue

        window_summary = ", ".join(f"{o}..{r} ({lbl})" for o, r, _, lbl in date_entries)
        print(f"[INFO] {corridor['id']} ({corridor['label']}) active windows: {window_summary}")

        # SerpApi supports comma-joined hubs in 1 call; fast-flights queries 1 pair at a time
        if PROVIDER == "serpapi":
            airport_pairs = [(",".join(corridor["origins"]), ",".join(corridor["destinations"]))]
        else:
            airport_pairs = [
                (orig, dest)
                for orig in corridor["origins"]
                for dest in corridor["destinations"]
            ]

        for orig, dest in airport_pairs:
            for cabin, rules in corridor["cabins"].items():
                pair_label = f"{orig}-{dest}".replace(",", "/")
                route_key = f"{corridor['id']}|{pair_label}|{cabin}"
                summary: dict[str, Any] = {
                    "route_key": route_key,
                    "corridor_id": corridor["id"],
                    "corridor_label": corridor["label"],
                    "pair_label": f"{orig} → {dest}".replace(",", "/"),
                    "cabin": cabin,
                    "cabin_label": CABIN_LABELS[cabin],
                    "max_price": float(rules["max_price"]),
                    "total": len(date_entries),
                    "ok": 0,
                    "empty": 0,
                    "failed": 0,
                    "best": None,
                }

                for outbound_date, return_date, window_tag, window_label in date_entries:
                    if PROVIDER == "fast_flights" and request_count > 0:
                        time.sleep(random.uniform(*REQUEST_DELAY_SECONDS))
                    request_count += 1

                    try:
                        if PROVIDER == "serpapi":
                            quote = fetch_via_serpapi(
                                serpapi_client, orig, dest, outbound_date, return_date, cabin
                            )
                        else:
                            quote = fetch_via_fast_flights(orig, dest, outbound_date, return_date, cabin)
                    except Exception as exc:
                        run_failed += 1
                        summary["failed"] += 1
                        err_msg = f"{route_key} ({outbound_date}): {exc}"
                        last_error_this_run = err_msg[:240]
                        print(f"[WARN] Failed {err_msg}", file=sys.stderr)
                        continue

                    if not quote:
                        run_empty += 1
                        summary["empty"] += 1
                        print(
                            f"[INFO] No priced options for {route_key} "
                            f"({outbound_date} -> {return_date}, {window_label})"
                        )
                        continue

                    run_ok += 1
                    summary["ok"] += 1

                    deal, matched_discount = evaluate_discount(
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

                    if summary["best"] is None or quote["price"] < summary["best"]["price"]:
                        summary["best"] = {
                            **quote,
                            "outbound_date": outbound_date,
                            "return_date": return_date,
                            "window_label": window_label,
                            "is_deal": matched_discount,
                        }

                    if deal and should_alert(deal, state["alerts"]):
                        alerts_to_send.append(deal)
                        tag = "SNAPSHOT" if deal["is_snapshot"] else "DEAL"
                        print(
                            f"[{tag}] [{deal['cabin_label']}] {deal['corridor_label']} "
                            f"({deal['airport_pair']}) {outbound_date} "
                            f"({window_label}): ${deal['price']:,.0f} ({'; '.join(deal['reasons'])})"
                        )

                route_summaries.append(summary)

    # Update cumulative run health stats in memory
    health["last_run_at"] = datetime.now(timezone.utc).isoformat()
    health["last_provider"] = PROVIDER
    health["last_fetch_mode"] = FAST_FLIGHTS_FETCH_MODE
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
            f"[INFO] Completed {request_count} lookup(s) "
            f"({run_ok} OK / {run_empty} empty / {run_failed} failed). No new deal alerts triggered."
        )

    digest_due = should_send_weekly_digest(health)
    if digest_due:
        subject, plain_body, html_body = build_weekly_digest(
            route_summaries, state["history"], health, deals_sent_this_run
        )
        if dry_run:
            print(f"[DRY RUN] Weekly digest WOULD send:\nSubject: {subject}\n{plain_body}")
        else:
            try:
                send_weekly_digest(subject, plain_body, html_body)
                health["last_digest_date"] = date.today().isoformat()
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
