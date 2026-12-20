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
# CORRIDORS, CABINS, THRESHOLDS & CURRENT-WEEK DATES
# Replace fixed_dates with [] on any corridor to use DEFAULT_DATE_WINDOWS.
# Optional extra airports: DCA, BWI (US) and LIN, TRN (Italy)
# ---------------------------------------------------------------------------
CORRIDORS: list[dict[str, Any]] = [
    {
        "id": "DSS-USA",
        "label": "Senegal → USA",
        "origins": ["DSS"],
        "destinations": ["IAD", "JFK"],
        "fixed_dates": [
            ("2026-12-21", "2026-12-28"),  # Mon → Mon (7 nights)
            ("2026-12-23", "2026-12-30"),  # Wed → Wed (7 nights)
            ("2026-12-26", "2027-01-02"),  # Sat → Sat (7 nights)
        ],
        "cabins": {
            "economy": {"max_price": 850, "min_discount_pct": 20},
            "business": {"max_price": 2400, "min_discount_pct": 25},
        },
    },
    {
        "id": "USA-DSS",
        "label": "USA → Senegal",
        "origins": ["IAD", "JFK"],
        "destinations": ["DSS"],
        "fixed_dates": [
            ("2026-12-21", "2026-12-28"),
            ("2026-12-23", "2026-12-30"),
            ("2026-12-26", "2027-01-02"),
        ],
        "cabins": {
            "economy": {"max_price": 850, "min_discount_pct": 20},
            "business": {"max_price": 2400, "min_discount_pct": 25},
        },
    },
    {
        "id": "SIN-ITA",
        "label": "Singapore → Italy",
        "origins": ["SIN"],
        "destinations": ["MXP", "FCO"],
        "fixed_dates": [
            ("2026-12-21", "2026-12-28"),
            ("2026-12-23", "2026-12-30"),
            ("2026-12-26", "2027-01-02"),
        ],
        "cabins": {
            "economy": {"max_price": 750, "min_discount_pct": 20},
            "business": {"max_price": 2600, "min_discount_pct": 25},
        },
    },
    {
        "id": "ITA-SIN",
        "label": "Italy → Singapore",
        "origins": ["MXP", "FCO"],
        "destinations": ["SIN"],
        "fixed_dates": [
            ("2026-12-21", "2026-12-28"),
            ("2026-12-23", "2026-12-30"),
            ("2026-12-26", "2027-01-02"),
        ],
        "cabins": {
            "economy": {"max_price": 750, "min_discount_pct": 20},
            "business": {"max_price": 2600, "min_discount_pct": 25},
        },
    },
]

# Used only when a corridor's fixed_dates list is empty []
DEFAULT_DATE_WINDOWS: list[tuple[int, int]] = [
    (2, 7),  # Depart in 2 days, stay 7 days
    (5, 7),  # Depart in 5 days, stay 7 days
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

_PRIMP_NOTICE_SHOWN = False


def load_state() -> dict[str, dict[str, Any]]:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if "alerts" in data or "history" in data:
                    return {
                        "alerts": data.get("alerts") if isinstance(data.get("alerts"), dict) else {},
                        "history": data.get("history") if isinstance(data.get("history"), dict) else {},
                    }
                # Migrate v1 flat state.json format
                return {"alerts": data, "history": {}}
        except (json.JSONDecodeError, OSError):
            pass
    return {"alerts": {}, "history": {}}


def save_state(state: dict[str, dict[str, Any]]) -> None:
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
    payload = {"alerts": pruned_alerts, "history": trimmed_history}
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


def get_corridor_dates(corridor: dict[str, Any]) -> list[tuple[str, str]]:
    today = date.today()
    today_str = today.isoformat()
    fixed = corridor.get("fixed_dates") or []
    if fixed:
        return [(out_d, ret_d) for out_d, ret_d in fixed if out_d >= today_str and ret_d >= out_d]
    return [
        (
            (today + timedelta(days=lead)).isoformat(),
            (today + timedelta(days=lead + length)).isoformat(),
        )
        for lead, length in DEFAULT_DATE_WINDOWS
    ]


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
    route_key: str,
    cabin: str,
    rules: dict[str, Any],
    outbound_date: str,
    return_date: str,
    history: dict[str, list[float]],
) -> dict[str, Any] | None:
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

    is_snapshot = False
    if not reasons:
        print(
            f"[SKIP] {route_key} {outbound_date}: ${price:,.0f} "
            f"(level={quote['price_level']}, median={f'${observed_median:,.0f}' if observed_median else 'building'})"
        )
        if not REPORT_ALL:
            return None
        is_snapshot = True
        reasons.append("Snapshot mode (REPORT_ALL=true)")

    return {
        **quote,
        "state_key": f"{route_key}|{outbound_date}|{return_date}",
        "corridor_id": corridor_id,
        "cabin": cabin,
        "cabin_label": CABIN_LABELS[cabin],
        "outbound_date": outbound_date,
        "return_date": return_date,
        "observed_median": observed_median,
        "reasons": reasons,
        "is_snapshot": is_snapshot,
    }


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


def send_email_alert(deals: list[dict[str, Any]]) -> None:
    gmail_user = os.environ["GMAIL_USER"].strip()
    gmail_app_password = os.environ["GMAIL_APP_PASSWORD"].replace(" ", "").strip()
    recipient = os.environ.get("ALERT_TO", "").strip() or gmail_user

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
            f"- [{d['cabin_label']}] {d['airport_pair']} | {d['outbound_date']} to {d['return_date']}\n"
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
                <strong>{html.escape(d['airport_pair'])}</strong><br/>
                <span style="color:#4b5563;font-size:12px;">{html.escape(d['outbound_date'])} &rarr; {html.escape(d['return_date'])}</span>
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
        <table style="border-collapse:collapse;width:100%;max-width:820px;text-align:left;">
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

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = gmail_user
    msg["To"] = recipient
    msg.set_content("\n".join(plain_lines))
    msg.add_alternative(html_body, subtype="html")

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(gmail_user, gmail_app_password)
        smtp.send_message(msg)

    print(f"[EMAIL] Sent {len(sorted_deals)} fare(s) to {recipient}.")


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

    state = load_state()
    alerts_to_send: list[dict[str, Any]] = []
    request_count = 0

    for corridor in CORRIDORS:
        date_pairs = get_corridor_dates(corridor)
        if not date_pairs:
            print(f"[INFO] Skipping {corridor['id']}: no future dates configured.")
            continue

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
                for outbound_date, return_date in date_pairs:
                    if PROVIDER == "fast_flights" and request_count > 0:
                        time.sleep(random.uniform(*REQUEST_DELAY_SECONDS))
                    request_count += 1

                    pair_label = f"{orig}-{dest}".replace(",", "/")
                    route_key = f"{corridor['id']}|{pair_label}|{cabin}"
                    try:
                        if PROVIDER == "serpapi":
                            quote = fetch_via_serpapi(
                                serpapi_client, orig, dest, outbound_date, return_date, cabin
                            )
                        else:
                            quote = fetch_via_fast_flights(orig, dest, outbound_date, return_date, cabin)
                    except Exception as exc:
                        print(f"[WARN] Failed {route_key} ({outbound_date}): {exc}", file=sys.stderr)
                        continue

                    if not quote:
                        print(f"[INFO] No priced options for {route_key} ({outbound_date} -> {return_date})")
                        continue

                    deal = evaluate_discount(
                        quote,
                        corridor["id"],
                        route_key,
                        cabin,
                        rules,
                        outbound_date,
                        return_date,
                        state["history"],
                    )
                    if deal and should_alert(deal, state["alerts"]):
                        alerts_to_send.append(deal)
                        tag = "SNAPSHOT" if deal["is_snapshot"] else "DEAL"
                        print(
                            f"[{tag}] [{deal['cabin_label']}] {deal['airport_pair']} {outbound_date}: "
                            f"${deal['price']:,.0f} ({'; '.join(deal['reasons'])})"
                        )

    if alerts_to_send:
        if dry_run:
            print(f"[DRY RUN] Would email {len(alerts_to_send)} fare(s). Skipping SMTP and state save.")
        else:
            send_email_alert(alerts_to_send)
            now_iso = datetime.now(timezone.utc).isoformat()
            for d in alerts_to_send:
                if not d.get("is_snapshot"):
                    state["alerts"][d["state_key"]] = {
                        "last_price": d["price"],
                        "last_alerted_at": now_iso,
                        "outbound_date": d["outbound_date"],
                    }
            save_state(state)
    else:
        if not dry_run:
            save_state(state)
        print(f"[INFO] Completed {request_count} lookup(s). No new deal alerts triggered.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
