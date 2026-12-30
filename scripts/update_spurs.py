import json
import os
from datetime import datetime, timezone
import requests

# --- CONFIGURATION ---
KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
ESPN_INJURIES_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")  # Set as GitHub Repo Secret (e.g. "kevin-spurs-alerts-99")

MIN_PRICE = 0.80        # 80 cents minimum threshold
MAX_SPREAD = 0.03       # Max 3 cents bid-ask spread
CORE_STARTERS = ["Victor Wembanyama", "De'Aaron Fox", "Stephon Castle", "Devin Vassell"]

# High-risk fatigue dates from the remaining 2026-27 schedule
FATIGUE_FLAGS = {
    "2027-01-01": "Road B2B (@ WAS after @ CHA)",
    "2027-01-14": "International Travel (Paris, France)",
    "2027-01-17": "International Travel (Manchester, UK - 10:30 AM ET)",
    "2027-01-27": "2nd Night of B2B (vs. CHA after vs. HOU)",
    "2027-02-02": "Road B2B (@ LAC after @ GSW)",
    "2027-03-25": "Road B2B (@ IND after @ BOS)",
    "2027-04-06": "Final Week Rest Risk (1st of B2B)",
    "2027-04-07": "Final Week Rest Risk (2nd of B2B)",
}

def get_spurs_kalshi_market():
    """Find the next open San Antonio Spurs game market on Kalshi."""
    url = f"{KALSHI_BASE}/markets"
    params = {"series_ticker": "KXNBAGAME", "status": "open", "limit": 200}
    resp = requests.get(url, params=params, timeout=15)
    resp.raise_for_status()
    markets = resp.json().get("markets", [])

    sas_markets = [m for m in markets if m.get("ticker", "").endswith("-SAS")]
    if not sas_markets:
        return None

    # Pick the soonest closing/expiring Spurs game
    sas_markets.sort(key=lambda x: x.get("close_time", "9999"))
    m = sas_markets[0]
    return {
        "ticker": m["ticker"],
        "event_ticker": m["event_ticker"],
        "title": m.get("title", "San Antonio Spurs"),
        "close_time": m.get("close_time"),
        "yes_ask": float(m.get("yes_ask_dollars") or 0),
        "yes_bid": float(m.get("yes_bid_dollars") or 0),
        "last_price": float(m.get("last_price_dollars") or 0),
        "volume_24h": float(m.get("volume_24h_fp") or 0),
    }

def get_spurs_injuries():
    """Fetch current Spurs injuries from ESPN."""
    resp = requests.get(ESPN_INJURIES_URL, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    spurs_inj = []
    for team in data.get("injuries", []):
        if "Spurs" in team.get("displayName", ""):
            for item in team.get("injuries", []):
                spurs_inj.append({
                    "player": item.get("athlete", {}).get("displayName", "Unknown"),
                    "status": item.get("status", "Unknown"),
                    "comment": item.get("shortComment", ""),
                })
    return spurs_inj

def send_ntfy(title, message, priority="default"):
    if not NTFY_TOPIC:
        return
    requests.post(
        f"https://ntfy.sh/{NTFY_TOPIC}",
        data=message.encode("utf-8"),
        headers={"Title": title, "Priority": priority},
        timeout=10,
    )

def main():
    os.makedirs("data", exist_ok=True)
    now_iso = datetime.now(timezone.utc).isoformat()

    market = get_spurs_kalshi_market()
    injuries = get_spurs_injuries()

    if not market:
        state = {"updated_at": now_iso, "verdict": "NO GAME", "market": None, "gates": [], "injuries": injuries}
        with open("data/state.json", "w") as f:
            json.dump(state, f, indent=2)
        return

    # --- UPDATE PRICE HISTORY (for Low Tracking) ---
    hist_path = "data/price_history.json"
    history = {}
    if os.path.exists(hist_path):
        with open(hist_path) as f:
            history = json.load(f)

    ticker = market["ticker"]
    points = history.get(ticker, [])
    prev_low = min((p["yes_ask"] for p in points if p["yes_ask"] > 0), default=1.0)

    points.append({
        "t": now_iso,
        "yes_ask": market["yes_ask"],
        "yes_bid": market["yes_bid"],
        "last": market["last_price"],
    })
    history[ticker] = points[-200:]  # Keep last 200 snapshots per game
    with open(hist_path, "w") as f:
        json.dump(history, f, indent=2)

    session_low = min((p["yes_ask"] for p in points if p["yes_ask"] > 0), default=market["yes_ask"])
    session_high = max((p["yes_ask"] for p in points if p["yes_ask"] > 0), default=market["yes_ask"])

    # --- EVALUATE 5 GATES ---
    spread = round(market["yes_ask"] - market["yes_bid"], 4)
    gate_price = market["yes_ask"] >= MIN_PRICE and spread <= MAX_SPREAD

    wemby_out = any(
        "Wembanyama" in i["player"] and i["status"] in ("Out", "Doubtful")
        for i in injuries
    )
    core_out = sum(
        1 for i in injuries
        if any(s in i["player"] for s in CORE_STARTERS) and i["status"] in ("Out", "Doubtful")
    )
    gate_health = (not wemby_out) and (core_out < 2)

    game_date = (market["close_time"] or "")[:10]
    fatigue_note = FATIGUE_FLAGS.get(game_date, "Clean schedule spot")
    gate_fatigue = game_date not in FATIGUE_FLAGS

    gates = [
        {
            "name": "Kalshi Price >= 80c & Tight Spread",
            "pass": gate_price,
            "detail": f"Ask: {int(market['yes_ask']*100)}c | Bid: {int(market['yes_bid']*100)}c | Spread: {int(spread*100)}c",
        },
        {
            "name": "Spurs Starters Healthy",
            "pass": gate_health,
            "detail": "All clear" if gate_health else f"Wemby out: {wemby_out}, Core out: {core_out}",
        },
        {
            "name": "Schedule / Fatigue Check",
            "pass": gate_fatigue,
            "detail": fatigue_note,
        },
    ]

    verdict = "TRADE" if all(g["pass"] for g in gates) else "PASS"

    state = {
        "updated_at": now_iso,
        "verdict": verdict,
        "market": market,
        "session_low": session_low,
        "session_high": session_high,
        "gates": gates,
        "injuries": injuries,
    }
    with open("data/state.json", "w") as f:
        json.dump(state, f, indent=2)

    # --- NOTIFICATIONS ---
    # Alert if price hits a new session low while still in tradeable range (>= 80c)
    if market["yes_ask"] < prev_low and verdict == "TRADE":
        send_ntfy(
            f"Spurs Dip Alert: {int(market['yes_ask']*100)}c",
            f"{market['title']} hit a new low of {int(market['yes_ask']*100)}c. Verdict: TRADE.",
            priority="high",
        )

if __name__ == "__main__":
    main()