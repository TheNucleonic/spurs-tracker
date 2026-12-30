import json
import os
from datetime import datetime, timezone
import requests

# --- CONFIGURATION ---
KALSHI_BASE = "https://api.elections.kalshi.com/trade-api/v2"
ESPN_INJURIES_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
ESPN_SPURS_SCHED_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/teams/24/schedule"
ESPN_STANDINGS_URL = "https://site.api.espn.com/apis/v2/sports/basketball/nba/standings"
ESPN_SUMMARY_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary"

NTFY_TOPIC = os.getenv("NTFY_TOPIC", "")

MIN_PRICE = 0.80
MAX_SPREAD = 0.03
BUY_SCORE_THRESHOLD = 80
CORE_STARTERS = ["Victor Wembanyama", "De'Aaron Fox", "Stephon Castle", "Devin Vassell"]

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
    url = f"{KALSHI_BASE}/markets"
    params = {"series_ticker": "KXNBAGAME", "status": "open", "limit": 200}
    resp = requests.get(url, params=params, timeout=15)
    resp.raise_for_status()
    markets = resp.json().get("markets", [])
    sas_markets = [m for m in markets if m.get("ticker", "").endswith("-SAS")]
    if not sas_markets:
        return None
    sas_markets.sort(key=lambda x: x.get("close_time", "9999"))
    m = sas_markets[0]
    return {
        "ticker": m["ticker"],
        "title": m.get("title", "San Antonio Spurs"),
        "close_time": m.get("close_time"),
        "yes_ask": float(m.get("yes_ask_dollars") or 0),
        "yes_bid": float(m.get("yes_bid_dollars") or 0),
        "last_price": float(m.get("last_price_dollars") or 0),
    }

def get_team_records():
    """Map ESPN team ID -> 'W-L' record string."""
    records = {}
    try:
        resp = requests.get(ESPN_STANDINGS_URL, timeout=15)
        resp.raise_for_status()
        for conf in resp.json().get("children", []):
            for entry in conf.get("standings", {}).get("entries", []):
                tid = str(entry.get("team", {}).get("id", ""))
                wins = next((s.get("displayValue") for s in entry.get("stats", []) if s.get("name") == "wins"), "0")
                losses = next((s.get("displayValue") for s in entry.get("stats", []) if s.get("name") == "losses"), "0")
                records[tid] = f"{wins}-{losses}"
    except Exception:
        pass
    return records

def get_upcoming_schedule(records):
    """Fetch next 5 upcoming Spurs games from ESPN."""
    upcoming = []
    try:
        resp = requests.get(ESPN_SPURS_SCHED_URL, timeout=15)
        resp.raise_for_status()
        for ev in resp.json().get("events", []):
            comp = ev.get("competitions", [{}])[0]
            status_type = comp.get("status", {}).get("type", {}).get("name", "")
            if status_type in ("STATUS_FINAL", "STATUS_POSTPONED", "STATUS_CANCELED"):
                continue
            competitors = comp.get("competitors", [])
            spurs = next((c for c in competitors if str(c.get("id")) == "24"), None)
            opp = next((c for c in competitors if str(c.get("id")) != "24"), None)
            if not spurs or not opp:
                continue
            opp_team = opp.get("team", {})
            opp_id = str(opp_team.get("id", ""))
            is_home = spurs.get("homeAway") == "home"
            upcoming.append({
                "event_id": ev.get("id"),
                "date": ev.get("date"),
                "opponent": opp_team.get("displayName", "Unknown"),
                "opponent_abbr": opp_team.get("abbreviation", "OPP"),
                "opponent_record": records.get(opp_id, "--"),
                "home_away": "vs." if is_home else "@",
                "is_home": is_home,
            })
            if len(upcoming) >= 5:
                break
    except Exception:
        pass
    return upcoming

def get_starting_lineup(event_id):
    """Check if Spurs official starting 5 is announced on ESPN."""
    if not event_id:
        return {"confirmed": False, "status": "Not yet", "starters": []}
    try:
        resp = requests.get(ESPN_SUMMARY_URL, params={"event": event_id}, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        for team_box in data.get("boxscore", {}).get("players", []):
            if str(team_box.get("team", {}).get("id")) == "24":
                starters = []
                for stat_group in team_box.get("statistics", []):
                    for ath in stat_group.get("athletes", []):
                        if ath.get("starter"):
                            starters.append(ath.get("athlete", {}).get("displayName", ""))
                if len(starters) >= 5:
                    return {"confirmed": True, "status": "Clear", "starters": starters[:5]}
    except Exception:
        pass
    return {"confirmed": False, "status": "Not yet", "starters": []}

def get_spurs_injuries():
    resp = requests.get(ESPN_INJURIES_URL, timeout=15)
    resp.raise_for_status()
    spurs_inj = []
    for team in resp.json().get("injuries", []):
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

    records = get_team_records()
    upcoming = get_upcoming_schedule(records)
    next_game = upcoming[0] if upcoming else None
    lineup = get_starting_lineup(next_game["event_id"] if next_game else None)
    market = get_spurs_kalshi_market()
    injuries = get_spurs_injuries()

    if not market:
        state = {
            "updated_at": now_iso,
            "verdict": "NO GAME",
            "score": 0,
            "next_game": next_game,
            "upcoming_games": upcoming,
            "lineup": lineup,
            "market": None,
            "payout_10": None,
            "gates": [],
            "injuries": injuries,
        }
        with open("data/state.json", "w") as f:
            json.dump(state, f, indent=2)
        return

    # --- PRICE HISTORY ---
    hist_path = "data/price_history.json"
    history = json.load(open(hist_path)) if os.path.exists(hist_path) else {}
    ticker = market["ticker"]
    points = history.get(ticker, [])
    prev_low = min((p["yes_ask"] for p in points if p["yes_ask"] > 0), default=1.0)

    points.append({
        "t": now_iso,
        "yes_ask": market["yes_ask"],
        "yes_bid": market["yes_bid"],
        "last": market["last_price"],
    })
    history[ticker] = points[-200:]
    with open(hist_path, "w") as f:
        json.dump(history, f, indent=2)

    session_low = min((p["yes_ask"] for p in points if p["yes_ask"] > 0), default=market["yes_ask"])
    session_high = max((p["yes_ask"] for p in points if p["yes_ask"] > 0), default=market["yes_ask"])

    # --- $10 PAYOUT EXAMPLE ---
    ask = market["yes_ask"]
    if ask > 0:
        profit_10 = round((10.0 / ask) - 10.0, 2)
        total_10 = round(10.0 / ask, 2)
    else:
        profit_10, total_10 = 0.0, 0.0

 # --- WEIGHTED DECISION GATES (Total = 100 pts) ---
    spread = round(market["yes_ask"] - market["yes_bid"], 4)
    tight_spread = spread <= MAX_SPREAD

    if ask >= 0.80 and tight_spread:
        price_points = 55
        price_status = "pass"
    elif 0.70 <= ask < 0.80 and tight_spread:
        price_points = 35
        price_status = "partial"
    else:
        price_points = 0
        price_status = "fail"

    wemby_out = any("Wembanyama" in i["player"] and i["status"] in ("Out", "Doubtful") for i in injuries)
    core_out = sum(
        1 for i in injuries
        if any(s in i["player"] for s in CORE_STARTERS) and i["status"] in ("Out", "Doubtful")
    )
    gate_health = (not wemby_out) and (core_out < 2)

    game_date = (next_game["date"] if next_game else (market["close_time"] or ""))[:10]
    fatigue_note = FATIGUE_FLAGS.get(game_date, "Clean schedule spot")
    gate_fatigue = game_date not in FATIGUE_FLAGS

    gate_home = next_game["is_home"] if next_game else False

    gates = [
        {
            "name": "Kalshi Price & Spread (70-79c: 35% | 80c+: 55%)",
            "weight": 55,
            "points": price_points,
            "status": price_status,
            "pass": price_points > 0,
            "detail": f"Ask: {int(ask*100)}c | Bid: {int(market['yes_bid']*100)}c | Spread: {int(spread*100)}c",
        },
        {
            "name": "Spurs Starters Healthy",
            "weight": 25,
            "points": 25 if gate_health else 0,
            "status": "pass" if gate_health else "fail",
            "pass": gate_health,
            "detail": "All clear" if gate_health else f"Wemby out: {wemby_out}, Core out: {core_out}",
        },
        {
            "name": "Schedule / Fatigue",
            "weight": 15,
            "points": 15 if gate_fatigue else 0,
            "status": "pass" if gate_fatigue else "fail",
            "pass": gate_fatigue,
            "detail": fatigue_note,
        },
        {
            "name": "Home Court Advantage",
            "weight": 5,
            "points": 5 if gate_home else 0,
            "status": "pass" if gate_home else "fail",
            "pass": gate_home,
            "detail": "Home game (San Antonio)" if gate_home else "Road game",
        },
    ]

    score = sum(g["points"] for g in gates)
    verdict = "BUY" if score >= BUY_SCORE_THRESHOLD else "DON'T"

    state = {
        "updated_at": now_iso,
        "verdict": verdict,
        "score": score,
        "next_game": next_game,
        "upcoming_games": upcoming,
        "lineup": lineup,
        "market": market,
        "payout_10": {"profit": profit_10, "total": total_10},
        "session_low": session_low,
        "session_high": session_high,
        "gates": gates,
        "injuries": injuries,
    }
    with open("data/state.json", "w") as f:
        json.dump(state, f, indent=2)

    if ask < prev_low and verdict == "BUY":
        send_ntfy(
            f"Spurs BUY Dip: {int(ask*100)}c",
            f"{market['title']} hit a new low of {int(ask*100)}c ($10 wins ${profit_10:.2f}). Score: {score}/100.",
            priority="high",
        )

if __name__ == "__main__":
    main()
