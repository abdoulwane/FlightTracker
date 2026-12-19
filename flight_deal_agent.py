import html
import json
import os
import smtplib
import sys
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Any
from urllib.parse import quote_plus

import serpapi

# ---------------------------------------------------------------------------
# CONFIGURATION — edit routes, cabin class, thresholds, and date windows here
# travel_class: "1" = Economy, "2" = Premium economy, "3" = Business, "4" = First
# ---------------------------------------------------------------------------
ROUTES = [
    {
        "id": "DSS-USA-BIZ",
        "label": "Senegal (DSS) → USA (IAD/DCA/BWI/JFK)",
        "departure_id": "DSS",
        "arrival_id": "IAD,DCA,BWI,JFK",
        "travel_class": "3",
        "max_price": 2400,         # Alert if round-trip fare <= $2,400
        "min_discount_pct": 25,    # Or >= 25% below Google's low typical price
    },
    {
        "id": "USA-DSS-BIZ",
        "label": "USA (IAD/DCA/BWI/JFK) → Senegal (DSS)",
        "departure_id": "IAD,DCA,BWI,JFK",
        "arrival_id": "DSS",
        "travel_class": "3",
        "max_price": 2400,
        "min_discount_pct": 25,
    },
    {
        "id": "SIN-ITA-BIZ",
        "label": "Singapore (SIN) → Italy (MXP/LIN/FCO/TRN)",
        "departure_id": "SIN",
        "arrival_id": "MXP,LIN,FCO,TRN",
        "travel_class": "3",
        "max_price": 2600,
        "min_discount_pct": 25,
    },
    {
        "id": "ITA-SIN-BIZ",
        "label": "Italy (MXP/LIN/FCO/TRN) → Singapore (SIN)",
        "departure_id": "MXP,LIN,FCO,TRN",
        "arrival_id": "SIN",
        "travel_class": "3",
        "max_price": 2600,
        "min_discount_pct": 25,
    },
]

# Rolling windows: (days_from_today_to_depart, trip_length_days)
# 4 routes x 2 windows = 8 searches/day (~240/month, fits 250 free SerpApi calls)
DATE_WINDOWS = [
    (14, 10),  # Last-minute 10-day trip leaving in 2 weeks
    (45, 10),  # Mid-term 10-day trip leaving in ~6 weeks
]

# Optional: pin exact trips instead of rolling windows by setting FIXED_DATES
# Example: FIXED_DATES = [("2027-02-10", "2027-02-20")]
FIXED_DATES: list[tuple[str, str]] = []

CURRENCY = "USD"
STOP_SPAM_COOLDOWN_DAYS = 7     # Re-alert same route/dates after 7 days
MIN_PRICE_REDROP_PCT = 5.0      # Or immediately if price drops another 5%+
DEEP_SEARCH = True              # Matches browser fares more closely
STATE_FILE = Path("state.json")

CABIN_LABELS = {
    "1": "Economy",
    "2": "Premium Economy",
    "3": "Business",
    "4": "First",
}


def load_state() -> dict[str, dict[str, Any]]:
    if STATE_FILE.exists():
        try:
            data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_state(state: dict[str, dict[str, Any]]) -> None:
    today_str = date.today().isoformat()
    # Prune departed searches so state.json stays small
    pruned = {
        k: v
        for k, v in state.items()
        if v.get("outbound_date", "9999-12-31") >= today_str
    }
    STATE_FILE.write_text(json.dumps(pruned, indent=2, sort_keys=True), encoding="utf-8")


def get_search_dates() -> list[tuple[str, str]]:
    if FIXED_DATES:
        return FIXED_DATES
    today = date.today()
    return [
        (
            (today + timedelta(days=lead)).isoformat(),
            (today + timedelta(days=lead + length)).isoformat(),
        )
        for lead, length in DATE_WINDOWS
    ]


def build_google_flights_url(
    dep_code: str,
    arr_code: str,
    outbound_date: str,
    return_date: str,
    travel_class: str,
) -> str:
    cabin = CABIN_LABELS.get(travel_class, "Business")
    query = f"{cabin} flights from {dep_code} to {arr_code} on {outbound_date} through {return_date}"
    return f"https://www.google.com/travel/flights?q={quote_plus(query)}"


def check_route(
    client: serpapi.Client,
    route: dict[str, Any],
    outbound_date: str,
    return_date: str,
) -> dict[str, Any] | None:
    raw = client.search(
        engine="google_flights",
        departure_id=route["departure_id"],
        arrival_id=route["arrival_id"],
        outbound_date=outbound_date,
        return_date=return_date,
        type="1",
        travel_class=route["travel_class"],
        currency=CURRENCY,
        hl="en",
        gl="us",
        sort_by="2",  # Sort by price
        deep_search=DEEP_SEARCH,
    )
    results = dict(raw) if not isinstance(raw, dict) else raw

    # Combine best_flights and other_flights so we never miss a cheaper fare
    candidates = [
        opt
        for opt in (results.get("best_flights") or []) + (results.get("other_flights") or [])
        if isinstance(opt.get("price"), (int, float))
    ]
    if not candidates:
        print(f"[INFO] No priced options for {route['id']} ({outbound_date} -> {return_date})")
        return None

    cheapest = min(candidates, key=lambda x: x["price"])
    price = float(cheapest["price"])

    insights = results.get("price_insights") or {}
    price_level = (insights.get("price_level") or "unknown").lower()
    typical_range = insights.get("typical_price_range") or []
    typical_low = float(typical_range[0]) if len(typical_range) >= 1 else None
    typical_high = float(typical_range[1]) if len(typical_range) >= 2 else None

    # Evaluate heavy-discount triggers
    reasons: list[str] = []
    if price <= route["max_price"]:
        reasons.append(f"Under target cap (${route['max_price']:,.0f})")

    discount_pct = None
    if typical_low and typical_low > 0:
        discount_pct = ((typical_low - price) / typical_low) * 100.0
        if discount_pct >= route["min_discount_pct"]:
            reasons.append(f"{discount_pct:.0f}% below typical low (${typical_low:,.0f})")

    if price_level == "low" and not reasons:
        reasons.append("Google Flights flags fare as 'low'")

    if not reasons:
        print(
            f"[SKIP] {route['id']} {outbound_date}: ${price:,.0f} "
            f"(level={price_level}, typical={typical_range})"
        )
        return None

    # Extract readable leg details
    legs = cheapest.get("flights") or []
    airlines = sorted({leg.get("airline", "Unknown") for leg in legs if leg.get("airline")})
    dep_code = (
        legs[0].get("departure_airport", {}).get("id")
        if legs
        else route["departure_id"].split(",")[0]
    )
    arr_code = (
        legs[-1].get("arrival_airport", {}).get("id")
        if legs
        else route["arrival_id"].split(",")[0]
    )
    stops = max(len(legs) - 1, 0) if legs else None
    duration_min = cheapest.get("total_duration")
    duration_str = (
        f"{duration_min // 60}h {duration_min % 60}m"
        if isinstance(duration_min, (int, float))
        else "N/A"
    )

    google_url = (
        (results.get("search_metadata") or {}).get("google_flights_url")
        or build_google_flights_url(
            dep_code, arr_code, outbound_date, return_date, route["travel_class"]
        )
    )

    return {
        "state_key": f"{route['id']}|{outbound_date}|{return_date}",
        "route_label": route["label"],
        "cabin": CABIN_LABELS.get(route["travel_class"], "Business"),
        "airport_pair": f"{dep_code} → {arr_code}",
        "outbound_date": outbound_date,
        "return_date": return_date,
        "price": price,
        "typical_low": typical_low,
        "typical_high": typical_high,
        "price_level": price_level,
        "airlines": ", ".join(airlines) or "Multiple / See link",
        "stops": stops,
        "duration": duration_str,
        "reasons": reasons,
        "url": google_url,
    }


def should_alert(deal: dict[str, Any], state: dict[str, dict[str, Any]]) -> bool:
    prev = state.get(deal["state_key"])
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
    gmail_user = os.environ["GMAIL_USER"]
    gmail_app_password = os.environ["GMAIL_APP_PASSWORD"]
    recipient = os.environ.get("ALERT_TO") or gmail_user

    cheapest_overall = min(deals, key=lambda d: d["price"])
    subject = (
        f"Flight Deal Alert ({len(deals)} found) — "
        f"Lowest: ${cheapest_overall['price']:,.0f} {cheapest_overall['airport_pair']} "
        f"({cheapest_overall['cabin']})"
    )

    plain_lines = ["Heavy flight discounts detected:\n"]
    html_rows = []

    for d in sorted(deals, key=lambda x: x["price"]):
        typical_txt = (
            f"${d['typical_low']:,.0f}–${d['typical_high']:,.0f}"
            if d["typical_low"] and d["typical_high"]
            else "N/A"
        )
        stops_txt = (
            "Nonstop" if d["stops"] == 0 else (f"{d['stops']} stop(s)" if d["stops"] is not None else "N/A")
        )
        reasons_txt = "; ".join(d["reasons"])

        plain_lines.append(
            f"- {d['airport_pair']} ({d['cabin']}) | {d['outbound_date']} to {d['return_date']}\n"
            f"  Price: ${d['price']:,.0f} (typical: {typical_txt}, level: {d['price_level']})\n"
            f"  Airline(s): {d['airlines']} | {stops_txt} | {d['duration']}\n"
            f"  Why alerted: {reasons_txt}\n"
            f"  Book / Verify: {d['url']}\n"
        )

        html_rows.append(
            f"""
            <tr>
              <td style="padding:10px;border-bottom:1px solid #e5e7eb;">
                <strong>{html.escape(d['airport_pair'])}</strong> ({html.escape(d['cabin'])})<br/>
                <span style="color:#4b5563;font-size:12px;">{html.escape(d['outbound_date'])} &rarr; {html.escape(d['return_date'])}</span>
              </td>
              <td style="padding:10px;border-bottom:1px solid #e5e7eb;">
                <strong style="color:#047857;font-size:15px;">${d['price']:,.0f}</strong><br/>
                <span style="color:#6b7280;font-size:12px;">Typical: {html.escape(typical_txt)}</span>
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
        <h2 style="margin-bottom:4px;">Flight Deal Alert</h2>
        <p style="margin-top:0;color:#4b5563;font-size:13px;">
          Checked on {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')} via Google Flights (SerpApi).
          Verify baggage rules and fare conditions before booking.
        </p>
        <table style="border-collapse:collapse;width:100%;max-width:780px;text-align:left;">
          <thead>
            <tr style="background:#f3f4f6;font-size:12px;color:#374151;">
              <th style="padding:8px 10px;">Route &amp; Dates</th>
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

    print(f"[EMAIL] Sent {len(deals)} deal(s) to {recipient}.")


def main() -> int:
    api_key = os.environ.get("SERPAPI_API_KEY")
    if not api_key:
        print("Error: SERPAPI_API_KEY environment variable is required.", file=sys.stderr)
        return 1

    dry_run = os.environ.get("DRY_RUN", "false").lower() == "true"
    client = serpapi.Client(api_key=api_key)
    state = load_state()
    date_pairs = get_search_dates()
    alerts_to_send: list[dict[str, Any]] = []

    for route in ROUTES:
        for outbound_date, return_date in date_pairs:
            try:
                deal = check_route(client, route, outbound_date, return_date)
            except Exception as exc:
                print(f"[WARN] Failed {route['id']} ({outbound_date}): {exc}", file=sys.stderr)
                continue

            if deal and should_alert(deal, state):
                alerts_to_send.append(deal)
                print(f"[DEAL] {deal['airport_pair']} {outbound_date}: ${deal['price']:,.0f} ({'; '.join(deal['reasons'])})")

    if alerts_to_send:
        if dry_run:
            print(f"[DRY RUN] Would email {len(alerts_to_send)} deal(s). Skipping SMTP and state update.")
        else:
            send_email_alert(alerts_to_send)
            now_iso = datetime.now(timezone.utc).isoformat()
            for d in alerts_to_send:
                state[d["state_key"]] = {
                    "last_price": d["price"],
                    "last_alerted_at": now_iso,
                    "outbound_date": d["outbound_date"],
                }
            save_state(state)
    else:
        save_state(state)
        print("[INFO] No new deep-discount alerts triggered on this run.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())