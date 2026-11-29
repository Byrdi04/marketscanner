from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
import tls_client
import requests
import os
import time
from datetime import datetime, timedelta
from dotenv import load_dotenv
from thefuzz import process
import sqlite3
import re
from pydantic import BaseModel
from typing import Optional
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.jobstores.base import JobLookupError
import pytz
import json
from strategy_analysis import build_evidence
from strategy_model import build_model, build_sweep

# Load environment variables
load_dotenv()
API_KEY = os.getenv("API_KEY")
NTFY_TOPIC = os.getenv("NTFY_TOPIC")
PINNAPI_KEY = os.getenv("PINNAPI_KEY")

app = FastAPI()

# Initialize Scheduler
scheduler = BackgroundScheduler()
scheduler.start()

def run_scheduled_scan():
    """
    The Heartbeat: Runs automatically to harvest data.
    Only runs during the configured active-hours window (Europe/Copenhagen;
    defaults 07:00 - 23:00). Both bounds are user-configurable.
    """
    # 1. Check Active Hours (container local time = Europe/Copenhagen)
    cfg = load_notification_config()
    try:
        start_hour = int(cfg.get("business_hours_start", "7"))
        end_hour = int(cfg.get("business_hours_end", "23"))
    except (TypeError, ValueError):
        start_hour, end_hour = 7, 23

    current_hour = datetime.now().hour
    if start_hour <= end_hour:
        in_window = start_hour <= current_hour < end_hour
    else:
        # Window wraps past midnight, e.g. 22:00 - 04:00
        in_window = current_hour >= start_hour or current_hour < end_hour

    if not in_window:
        print(
            f"💤 Skipping Scan (Outside active hours "
            f"{start_hour:02d}:00-{end_hour:02d}:00; now {current_hour:02d}:00)"
        )
        return

    print("⏰ Starting Scheduled Market Scan...")

    # 2. Iterate each configured league (NBA then NCAA). Fetch fresh odds per
    # league so paper data is tagged and snapshots are league-scoped.
    total_opps = 0
    for league in LEAGUES:
        total_opps += _scan_league(league)

    print(f"✅ Scheduled Scan Complete. Processed {total_opps} opps across {len(LEAGUES)} leagues.")


def _scan_league(league):
    """
    Runs one league through the full paper-data pipeline: fetch Danske +
    Pinnacle, run the analysis, log paper bets, and (only for betting leagues)
    evaluate push notifications. Returns the number of opportunities found.
    """
    name = league["name"]
    print(f"🏀 Scanning league: {name}")
    danske = fetch_danske_spil(league)
    if not danske:
        print(f"❌ {name} Scan: Danske Spil failed.")
        return 0

    pinnacle = fetch_pinnacle_for_league(league, require_fresh=True,
                                         purpose=PURPOSE_BACKGROUND)
    if not pinnacle:
        print(f"⚠️ {name} Scan: no Pinnacle data.")
        return 0

    opportunities = run_analysis(danske, pinnacle)
    log_paper_bets(opportunities)

    # Re-arm near-close pulses for any newly-logged paper bets tipping soon.
    rearm_near_close_for_league(league["name"])

    # Only real-bet leagues nudge; paper-data leagues (NCAA) never notify.
    if league.get("notify", True):
        check_and_notify(opportunities)

    print(f"   {name}: {len(opportunities)} opps logged.")
    return len(opportunities)


def fetch_pinnacle_for_league(league, require_fresh=True, purpose=None,
                              deadline_grace=False):
    """Route the Pinnacle pull to the league's configured provider."""
    # PURPOSE_* constants are defined later in the module; default lazily here
    # (None -> background) so def-time never references a not-yet-bound name.
    if purpose is None:
        purpose = PURPOSE_BACKGROUND
    provider = league["pinnacle"].get("provider", "the_odds_api")
    if provider == "pinnapi":
        return fetch_pinnapi_cached(league, require_fresh=require_fresh,
                                    purpose=purpose, deadline_grace=deadline_grace)
    return fetch_pinnacle_cached(require_fresh=require_fresh)

# --- CONFIGURATION ---
# Allow your Next.js app (running on port 3000) to talk to this API
origins = ["http://localhost:3000"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# CACHING SETTINGS
# 900s = one 15-min heartbeat: a pull is never re-triggered by back-to-back
# scans that land inside the fresh window (ADR-0004).
CACHE_DURATION = 900  # Seconds (15 minutes) to keep Pinnacle data
pinnacle_cache = {
    "last_updated": 0,
    "data": []
}

# Global variable to store the latest quota info
latest_quota = {
    "remaining": "Unknown",
    "used": "Unknown"
}

# ------------------------------------------------------------------
# LEAGUE CONFIGURATION (config-driven multi-league scan)
# ------------------------------------------------------------------
# Each configured league is scanned as its own unit by the heartbeat.
# Paper bets are tagged with the league name, mirroring the NBA -> NCAA
# data-gathering arc. NCAA is intentionally paper-data-only for now.
LEAGUES = [
    {
        "name": "NBA",
        "danske": {
            "tag": "18608",
            "window": "rolling",        # rolling window long enough to reach games 2+ days out
            "rolling_days": 3,
            "max_events": 50,
            "exclusions": [],
        },
        "pinnacle": {
            "provider": "pinnapi",      # replacement sharp-odds feed
            "sport_id": 3,              # basketball (includes NBA + NCAA)
            "event_type": "prematch",
            # pinnapi does not enumerate league labels; tune this allowlist
            # from the one-time distinct-league_name logger output (NBA is a
            # subset of sport_id=3 alongside NCAA).
            "league_name_allowlist": ["NBA"],
            "markets": ["money_line", "spread", "total"],
        },
        "match_strategy": "home_token",
        "score_source": "nba",
        "notify": True,                 # real-bet league -> notifies
    },
    {
        "name": "NCAA",
        "danske": {
            "tag": "18615",
            "window": "fixed",          # full-season window
            "start": "2026-11-01 00:00:00",
            "end": "2027-05-31 23:59:59",
            "max_events": 64,
            "exclusions": [20769, 22796, 22797],
        },
        "pinnacle": {
            "provider": "pinnapi",      # replacement sharp-odds feed
            "sport_id": 3,              # basketball (includes NBA + NCAA)
            "event_type": "prematch",
            # pinnapi does not enumerate league labels; tune this allowlist
            # from the one-time distinct-league_name logger output.
            "league_name_allowlist": ["NCAA"],
            "markets": ["money_line", "spread", "total"],
        },
        "match_strategy": "full_string",
        "score_source": "ncaa",         # per-league NCAA score connector (ADR-0003)
        "notify": True,                 # real-bet league (ADR-0007) — placed/settled like NBA
    },
    {
        "name": "EuroLeague",
        "danske": {
            "tag": "23192",
            "window": "fixed",          # full-season window
            "start": "2026-10-01 00:00:00",
            "end": "2027-06-30 23:59:59",
            "max_events": 64,
            "exclusions": [],
        },
        "pinnacle": {
            "provider": "pinnapi",      # replacement sharp-odds feed
            "sport_id": 3,              # basketball (includes NBA + NCAA + EuroLeague)
            "event_type": "prematch",
            # pinnapi does not enumerate league labels; tune this allowlist
            # from the one-time distinct-league_name logger output.
            "league_name_allowlist": ["Europe - Euroleague"],
            "markets": ["money_line", "spread", "total"],
        },
        "match_strategy": "full_string",
        "score_source": "euroleague",   # per-league EuroLeague score connector (ADR-0006)
        "notify": False,                # paper-data-only — no bet nudges (same as NCAA)
    },
]

NCAA_MATCH_THRESHOLD = 90


def _danske_window(league):
    """Return (start_iso, end_iso) for the league's configured window."""
    d = league["danske"]
    if d.get("window") == "fixed":
        start = datetime.strptime(d["start"], "%Y-%m-%d %H:%M:%S").strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        end = datetime.strptime(d["end"], "%Y-%m-%d %H:%M:%S").strftime(
            "%Y-%m-%dT%H:%M:%SZ")
        return start, end
    # rolling window
    now = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    future = (datetime.utcnow() + timedelta(days=d.get("rolling_days", 1))).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    return now, future


def _league_by_name(name):
    return next((l for l in LEAGUES if l["name"] == name), None)
# ---------------------------------------------------------
# NEAR-CLOSE CLV PULSE (Background Tasks, ADR-0005)
# ---------------------------------------------------------

def _parse_game_start(game_start_iso):
    """Parse a game start (ISO with optional trailing 'Z') to an aware UTC
    datetime. Returns None on failure / missing value."""
    if not game_start_iso:
        return None
    try:
        return datetime.fromisoformat(str(game_start_iso).replace('Z', '+00:00'))
    except (ValueError, TypeError):
        return None


def perform_near_close_snapshot(league_name):
    """
    Near-close CLV pulse (ADR-0005): one best-effort capture point per tracked
    game near tip time. Runs with NO active-hours gate so overnight closing lines
    are captured. Routes through the tracked game's league provider (NBA ->
    pinnapi) so closing lines come from the same sharp feed bets are priced
    from. Updates real-bet closing odds and saves a fresh league-scoped snapshot
    (paper CLV resolves from the latest pre-game snapshot, so the near-close
    snapshot is what paper bets read).
    """
    print(f"⏰ NEAR-CLOSE CLV PULSE: {league_name} — fetching fresh odds to capture CLV...")
    league = _league_by_name(league_name) or LEAGUES[0]

    # Deadline grace: if this game is within T-10 of tip, allow the pull even at
    # the hard ceiling so the true closing line is still captured.
    grace = False
    for ts in _tracked_game_starts(league_name):
        g = _parse_game_start(ts)
        if g is None:
            continue
        mins_to_tip = (g - datetime.now(pytz.utc)).total_seconds() / 60
        if 0 <= mins_to_tip <= NEAR_CLOSE_DEADLINE_GRACE_MINUTES:
            grace = True
            break

    pinnacle_data = fetch_pinnacle_for_league(
        league, require_fresh=True, purpose=PURPOSE_NEAR_CLOSE,
        deadline_grace=grace)
    # save_snapshot_to_db is already invoked inside fetch_pinnapi_cached when a
    # fresh payload arrives; update pending real CLV from the same feed.
    update_clv_for_placed_bets(pinnacle_data)
    print("✅ Near-Close CLV Pulse Complete.")


def _tracked_game_starts(league_name):
    """Distinct game-start timestamps of all tracked (pending real + pending
    paper) games for a league. Used to size deadline grace."""
    starts = set()
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute("SELECT game_starts_at FROM bets WHERE status = 'Pending'")
    for row in cursor.fetchall():
        if row['game_starts_at']:
            starts.add(row['game_starts_at'])
    cursor.execute("SELECT commence_time FROM paper_bets WHERE status = 'Pending' AND league = ?",
                   (league_name,))
    for row in cursor.fetchall():
        if row['commence_time']:
            starts.add(row['commence_time'])
    conn.close()
    return list(starts)


def schedule_near_close_job(game_start_iso: str, league_name="NBA"):
    """
    Schedules a near-close job at T-NEAR_CLOSE_LEAD_MINUTES before the given
    game start. Uses the timestamp as the Job ID to prevent duplicate calls.
    Every job is league-tagged and coalesced by the shared 5-min governor, so
    back-to-back games in a bloc resolve to a couple of pulls. Runs regardless
    of active hours (overnight games are exactly why it exists).
    """
    game_time = _parse_game_start(game_start_iso)
    if game_time is None:
        return

    snapshot_time = game_time - timedelta(minutes=NEAR_CLOSE_LEAD_MINUTES)
    if snapshot_time < datetime.now(pytz.utc):
        return

    job_id = f"clv_{game_start_iso}"
    scheduler.add_job(
        perform_near_close_snapshot,
        'date',
        run_date=snapshot_time,
        args=[league_name],
        id=job_id,
        replace_existing=True,
    )
    print(f"🎯 Near-Close pulse armed for: {snapshot_time} "
          f"(Job ID: {job_id}, league: {league_name})")


def restore_clv_jobs():
    """
    On server startup, re-arm near-close jobs for all pending real AND paper
    bets that tip within the re-arm horizon.
    """
    print("re-arming Near-Close pulses for pending bets...")
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute("SELECT DISTINCT game_starts_at, league FROM bets WHERE status = 'Pending'")
    real_rows = cursor.fetchall()

    cursor.execute(
        "SELECT DISTINCT commence_time, league FROM paper_bets WHERE status = 'Pending'")
    paper_rows = cursor.fetchall()
    conn.close()

    now = datetime.now(pytz.utc)
    horizon = now + timedelta(minutes=NEAR_CLOSE_HORIZON_MINUTES)

    count = 0
    for row in real_rows:
        gt = _parse_game_start(row['game_starts_at'])
        if gt is None or not (now <= gt <= horizon):
            continue
        schedule_near_close_job(row['game_starts_at'], row['league'] or "NBA")
        count += 1

    for row in paper_rows:
        gt = _parse_game_start(row['commence_time'])
        if gt is None or not (now <= gt <= horizon):
            continue
        schedule_near_close_job(row['commence_time'], row['league'] or "NBA")
        count += 1

    print(f"Re-armed {count} Near-Close pulses within horizon.")


def rearm_near_close_for_league(league_name):
    """Re-arm near-close jobs for a single league's pending paper bets that tip
    within the horizon (called after each league scan so newly-logged paper bets
    get an armed closing-line capture without waiting for a restart)."""
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute(
        "SELECT DISTINCT commence_time FROM paper_bets WHERE status = 'Pending' AND league = ?",
        (league_name,))
    rows = cursor.fetchall()
    conn.close()

    now = datetime.now(pytz.utc)
    horizon = now + timedelta(minutes=NEAR_CLOSE_HORIZON_MINUTES)

    count = 0
    for row in rows:
        gt = _parse_game_start(row['commence_time'])
        if gt is None or not (now <= gt <= horizon):
            continue
        schedule_near_close_job(row['commence_time'], league_name)
        count += 1
    if count:
        print(f"   Re-armed {count} Near-Close pulses for {league_name}.")


# ---------------------------------------------------------
# 1. DATA FETCHING: DANSKE SPIL (Free - No Cache Needed)
# ---------------------------------------------------------
def fetch_danske_spil(league=None):
    """Fetch Danske Spil events for a league config (defaults to the NBA config)."""
    if league is None:
        league = _league_by_name("NBA") or LEAGUES[0]
    print(f"Fetching Danske Spil ({league['name']})...")
    session = tls_client.Session(
        client_identifier="chrome_120",
        random_tls_extension_order=True
    )

    start, end = _danske_window(league)
    max_events = league["danske"].get("max_events", 50)
    exclusions = league["danske"].get("exclusions", [])

    url = (f"https://content.sb.danskespil.dk/content-service/api/v1/q/event-list"
           f"?startTimeFrom={start}&startTimeTo={end}&maxEvents={max_events}"
           f"&drilldownTagIds={league['danske']['tag']}")
    if exclusions:
        url += f"&excludedTagIds={','.join(str(x) for x in exclusions)}"
    url += "&includeChildMarkets=true&prioritisePrimaryMarkets=true"

    headers = {
        "authority": "content.sb.danskespil.dk",
        "accept": "application/json",
        "user-agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    }

    try:
        response = session.get(url, headers=headers)
        data = response.json()
        return parse_danske_spil(data, league["name"])
    except Exception as e:
        print(f"Error fetching Danske Spil: {e}")
        return []

def parse_danske_spil(json_response, league="NBA"):
    grouped_events = []
    raw_events = json_response.get('data', {}).get('events', [])
    if not raw_events:
        raw_events = json_response.get('events', [])

    for event in raw_events:
        home_team_name = "Unknown"
        away_team_name = "Unknown"
        for t in event.get('teams', []):
            if t['side'] == 'HOME': home_team_name = t['name']
            elif t['side'] == 'AWAY': away_team_name = t['name']

        clean_event = {
            "id": event['id'],
            "home_team": home_team_name,
            "away_team": away_team_name,
            "commence_time": event.get('startTime'),
            "league": league,
            "markets": [] 
        }
        
        for market in event.get('markets', []):
            group_code = market.get('groupCode')
            
            if group_code == "MONEY_LINE":
                for outcome in market.get('outcomes', []):
                    clean_event['markets'].append({
                        "type": "MoneyLine",
                        "selection": outcome['name'],
                        "odds": extract_decimal(outcome['prices'][0]),
                        "handicap_line": None
                    })

            elif group_code in ["HANDICAP_2_WAY", "TOTAL_POINTS_OVER/UNDER"]:
                market_type = "Spread" if group_code == "HANDICAP_2_WAY" else "Total"
                for outcome in market.get('outcomes', []):
                    price_data = outcome['prices'][0]
                    # Try specific line, fallback to market value
                    specific_line = price_data.get('handicapLow') or price_data.get('handicapHigh')
                    final_line = float(specific_line) if specific_line else market.get('handicapValue')

                    clean_event['markets'].append({
                        "type": market_type,
                        "selection": outcome['name'],
                        "odds": extract_decimal(price_data),
                        "handicap_line": final_line
                    })
        
        if clean_event['markets']:
            grouped_events.append(clean_event)
            
    return grouped_events

def extract_decimal(price_data):
    val = price_data.get('decimal')
    if isinstance(val, dict):
        return float(val.get('parsedValue'))
    return float(val)

# ---------------------------------------------------------
# NOTIFICATION SYSTEM
# ---------------------------------------------------------

def load_notification_config():
    """Loads global notification settings from DB."""
    defaults = {
        "enabled": "false",
        "ntfy_topic": NTFY_TOPIC or "",
        "cooldown_minutes": "120",
        "paper_bets_limit": "5000",
        "suppress_placed_exposed": "true",
        "business_hours_start": "7",
        "business_hours_end": "23",
    }

    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("SELECT key, value FROM notification_config")
        rows = cursor.fetchall()
        conn.close()

        config = dict(rows) if rows else {}

        for key, default_val in defaults.items():
            if key not in config:
                config[key] = default_val

        return config
    except Exception as e:
        print(f"Error loading notification config: {e}")
        return defaults

def save_notification_config(config_dict):
    """Upserts all config key/value pairs to DB."""
    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        for key, value in config_dict.items():
            cursor.execute(
                "INSERT OR REPLACE INTO notification_config (key, value) VALUES (?, ?)",
                (key, str(value))
            )
        conn.commit()
        conn.close()
        print("Notification config saved.")
    except Exception as e:
        print(f"Error saving notification config: {e}")

def load_notification_rules():
    """Loads both notification rules from DB."""
    try:
        conn = sqlite3.connect(DB_NAME)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM notification_rules ORDER BY rule_number ASC")
        rows = cursor.fetchall()
        conn.close()
        return [dict(row) for row in rows]
    except Exception as e:
        print(f"Error loading notification rules: {e}")
        return []


def save_notification_rules(rules):
    """Saves rules to DB — inserts new rule_numbers, replaces existing ones (shared rule store)."""
    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        for rule in rules:
            market_types = rule["market_types"]
            if isinstance(market_types, list):
                market_types = ",".join(market_types)
            cursor.execute('''
                INSERT OR REPLACE INTO notification_rules
                (rule_number, name, enabled, min_ev, max_ev, min_odds, max_odds,
                 market_types, min_minutes, max_minutes)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                int(rule["rule_number"]),
                rule.get("name"),
                rule["enabled"],
                float(rule["min_ev"]),
                float(rule.get("max_ev", 100.0)),
                float(rule["min_odds"]),
                float(rule["max_odds"]),
                market_types,
                rule.get("min_minutes"),
                rule.get("max_minutes"),
            ))
        conn.commit()
        conn.close()
        print("Notification rules saved.")
    except Exception as e:
        print(f"Error saving notification rules: {e}")

def send_ntfy_notification(title, message, topic):
    """Sends a push notification via Ntfy.sh."""
    try:
        response = requests.post(
            f"https://ntfy.sh/{topic}",
            data=message.encode("utf-8"),
            headers={
                "Title": title,
                "Priority": "high",
                "Tags": "basketball",
            }
        )
        if response.ok:
            print(f"✅ Notification sent to topic '{topic}'")
        else:
            print(f"❌ Ntfy error: {response.status_code} - {response.text}")
    except Exception as e:
        print(f"❌ Failed to send notification: {e}")


def check_and_notify(opportunities):
    """
    Filters opportunities against notification rules,
    checks deduplication, and sends qualifying bets.
    """
    try:
        config = load_notification_config()

        # 1. Is the system enabled?
        if config.get("enabled", "false") != "true":
            return

        topic = config.get("ntfy_topic", "")
        if not topic:
            print("⚠️ Notifications enabled but no topic configured.")
            return

        cooldown_minutes = int(config.get("cooldown_minutes", "120"))

        # 2. Load rules
        rules = load_notification_rules()
        active_rules = [r for r in rules if r.get('enabled') == 'true']

        if not active_rules:
            return

        # 3. Check each opportunity against each rule
        qualifying = {}  # Use dict keyed by opp id to deduplicate across rules
        now = datetime.now()

        for opp in opportunities:
            if opp["id"] in qualifying:
                continue  # Already matched by another rule

            for rule in active_rules:
                # A. EV check
                if opp["ev"] < rule["min_ev"]:
                    continue
                if rule.get("max_ev") is not None and opp["ev"] > rule["max_ev"]:
                    continue

                # B. Odds range check
                if opp["danske_odds"] < rule["min_odds"]:
                    continue
                if opp["danske_odds"] > rule["max_odds"]:
                    continue

                # C. Market type check
                allowed_markets = [m.strip() for m in rule["market_types"].split(",")]
                if opp["type"] not in allowed_markets:
                    continue

                # D. Time window check
                if rule["min_minutes"] is not None and rule["max_minutes"] is not None:
                    try:
                        commence = datetime.fromisoformat(
                            opp["commence_time"].replace('Z', '+00:00')
                        )
                        now_utc = datetime.now(pytz.utc)
                        minutes_until = (commence - now_utc).total_seconds() / 60

                        if minutes_until < rule["min_minutes"]:
                            continue
                        if minutes_until > rule["max_minutes"]:
                            continue
                    except Exception:
                        continue  # If time parsing fails, skip this check

                # Passed all filters for this rule
                qualifying[opp["id"]] = opp
                break  # No need to check other rules for this opp

        if not qualifying:
            return

        # 3.5 (Optional) Skip already-placed / already-exposed bets.
        # An opportunity is skipped when an open (Pending) bet already covers
        # this exact bet, OR when any open bet already exists on the same match.
        # Gated by the 'suppress_placed_exposed' setting (on by default).
        if config.get("suppress_placed_exposed", "true") == "true":
            conn = sqlite3.connect(DB_NAME)
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()
            cursor.execute(
                "SELECT match_name, selection, market_type, handicap "
                "FROM bets WHERE status = 'Pending'"
            )
            pending = cursor.fetchall()
            conn.close()

            exposed_matches = {b['match_name'] for b in pending}
            placed_keys = {
                (b['match_name'], b['selection'], b['market_type'], b['handicap'])
                for b in pending
            }

            filtered = {}
            for opp in qualifying.values():
                key = (opp['match'], opp['selection'], opp['type'], opp['line'])
                if key in placed_keys or opp['match'] in exposed_matches:
                    continue
                filtered[opp['id']] = opp
            qualifying = filtered

            if not qualifying:
                return

        # 4. Check deduplication
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        to_notify = []

        for opp in qualifying.values():
            cursor.execute(
                "SELECT danske_odds, ev_percent, notified_at FROM notification_log "
                "WHERE bet_key = ? ORDER BY id DESC LIMIT 1",
                (opp["id"],)
            )
            row = cursor.fetchone()

            if row is None:
                to_notify.append(opp)
            else:
                last_odds, last_ev, last_notified_str = row
                last_notified = datetime.fromisoformat(last_notified_str)
                minutes_since = (now - last_notified).total_seconds() / 60

                odds_changed = abs(opp["danske_odds"] - last_odds) >= 0.02

                if odds_changed:
                    to_notify.append(opp)
                elif minutes_since >= cooldown_minutes:
                    to_notify.append(opp)

        if not to_notify:
            conn.close()
            return

        # 5. Build the notification message (batched)
        lines = []
        for opp in to_notify:
            line = (
                f"{opp['match']}\n"
                f"  {opp['selection']}"
                + (f" ({opp['line']})" if opp['line'] else "")
                + f" ({opp['type']})\n"
                f"  Danske: {opp['danske_odds']:.2f} | Fair: {opp['fair_odds']:.2f} | EV: +{opp['ev']:.1f}%"
            )
            lines.append(line)

        title = f"{len(to_notify)} Edge{'s' if len(to_notify) > 1 else ''} Found"
        message = "\n\n".join(lines)

        # 6. Send the notification
        send_ntfy_notification(title, message, topic)

        # 7. Log all notified bets
        for opp in to_notify:
            cursor.execute(
                "INSERT INTO notification_log (bet_key, danske_odds, ev_percent) VALUES (?, ?, ?)",
                (opp["id"], opp["danske_odds"], opp["ev"])
            )

        conn.commit()
        conn.close()

        print(f"📱 Notified about {len(to_notify)} bets.")

    except Exception as e:
        print(f"❌ Error in check_and_notify: {e}")

# ---------------------------------------------------------
# 2. DATA FETCHING: PINNACLE (Quota Management)
# ---------------------------------------------------------
def fetch_pinnacle_cached(require_fresh=True):
    global pinnacle_cache, latest_quota
    current_time = time.time()

    # 1. If we DON'T require fresh data, just return what we have
    # (unless it's completely empty, then we must fetch)
    if not require_fresh and pinnacle_cache["data"]:
        print("Returning Stale/Cached Data (User requested no refresh)")
        return pinnacle_cache["data"]

    # 2. Standard Logic: Check Timer
    if pinnacle_cache["data"] and (current_time - pinnacle_cache["last_updated"] < CACHE_DURATION):
        print("Returning Cached Pinnacle Data (Timer valid)")
        return pinnacle_cache["data"]

    print("Fetching New Pinnacle Data (Using Quota)...")

    
    SPORT_KEY = 'basketball_nba'
    BOOKMAKERS = 'pinnacle'
    #MARKETS = 'h2h,spreads,totals' 
    MARKETS = 'spreads' 
    
    url = f'https://api.the-odds-api.com/v4/sports/{SPORT_KEY}/odds'
    params = {
        'apiKey': API_KEY,
        'bookmakers': BOOKMAKERS, 
        'markets': MARKETS,
        'oddsFormat': 'decimal',
    }

    try:
        response = requests.get(url, params=params)
        
        # --- CAPTURE HEADERS ---
        latest_quota["remaining"] = response.headers.get('x-requests-remaining', 'Unknown')
        latest_quota["used"] = response.headers.get('x-requests-used', 'Unknown')

        response.raise_for_status()
        
        # Parse immediately before caching
        raw_data = response.json()
        clean_data = parse_pinnacle_data(raw_data)

        # Save to Database immediately (NBA-stamped snapshot)
        save_snapshot_to_db(clean_data, "NBA")
        
        # Update Cache
        pinnacle_cache["data"] = clean_data
        pinnacle_cache["last_updated"] = current_time
        
        return clean_data
    except Exception as e:
        print(f"Error fetching Pinnacle: {e}")
        # If API fails, return old cache if it exists, else empty list
        return pinnacle_cache["data"] if pinnacle_cache["data"] else []

def parse_pinnacle_data(api_response):
    if not api_response: return []
    clean_data = []
    for event in api_response:
        if not event.get('bookmakers'): continue
        clean_event = {
            "home_team": event['home_team'],
            "away_team": event['away_team'],
            "commence_time": event['commence_time'],
            "markets": event['bookmakers'][0]['markets']
        }
        clean_data.append(clean_event)
    return clean_data

# ---------------------------------------------------------
# PINNAPI FEED (replacement sharp-odds source; NBA + NCAA, ADR-0004)
# ---------------------------------------------------------
PINNAPI_BASE = "https://pinnapi.com"

# Per-league in-memory cache for parsed pinnapi pulls (avoids burn on quota).
pinnapi_cache = {}

# Shared raw-response cache: sport_id=3 already returns NBA + NCAA in one
# payload, so a SINGLE HTTP request per heartbeat serves every pinnapi league
# (ADR-0004 — NBA rides along at zero extra requests). Both configured leagues
# share the same sport_id/event_type, so the raw cache must not be per-league.
pinnapi_raw_cache = {"last_updated": 0, "data": None}

# Quota instrumentation + guard (ADR-0004, retuned ADR-0005): a persisted daily
# counter in the notification_config KV store. Warn (ntfy) at 85; soft-cap
# (serve cache, logged) at 95. Since ADR-0005 the soft-cap is purpose-aware:
# near-close CLV pulls stay protected up to the hard ceiling, while background
# and manual-refresh pulls degrade to cached lines first. The hard 100 is the
# real pinnapi free-tier ceiling; degrading by purpose avoids its bare 403 wall.
PINNAPI_WARN_THRESHOLD = 85
PINNAPI_SOFT_CAP = 95
PINNAPI_DAILY_CEILING = 100  # pinnapi free tier (~100 REST/day)
PINNAPI_CADENCE_MINUTES = 15
_PINNAPI_QUOTA_DATE_KEY = "pinnapi_quota_date"
_PINNAPI_QUOTA_COUNT_KEY = "pinnapi_quota_count"

# Purpose-aware freshness (ADR-0005): every puller declares a purpose and the
# shared governor checks one persisted "last successful pull" clock against the
# purpose's freshness window (seconds). Any successful pull resets that single
# clock, so a manual refresh before a bet deliberately suppresses the next
# background/near-close pull. Background scan stays at 15 min to conserve;
# manual refresh and near-close capture use 5 min (only when truly stale).
PURPOSE_BACKGROUND = "background"   # 15-min heartbeat / force-scan
PURPOSE_MANUAL = "manual"           # explicit UI refresh before betting
PURPOSE_NEAR_CLOSE = "near_close"   # closing-line capture near tip time
FRESHNESS_SECONDS = {
    PURPOSE_BACKGROUND: 15 * 60,   # 900s — conserve
    PURPOSE_MANUAL: 5 * 60,        # 300s — near-real-time when you ask
    PURPOSE_NEAR_CLOSE: 5 * 60,    # 300s — dense near-close, coalesced
}

# Near-close closing-line pulse (ADR-0005): one best-effort capture point per
# tracked game at T-30 before tip, no active-hours gate (it must run overnight),
# coalesced by the shared 5-min governor. T-10 deadline grace stays protected
# even past the soft-cap, up to the hard ceiling.
NEAR_CLOSE_LEAD_MINUTES = 30
NEAR_CLOSE_HORIZON_MINUTES = 6 * 60  # re-arm jobs for games tipping within 6h
NEAR_CLOSE_DEADLINE_GRACE_MINUTES = 10

# Persisted shared pull clock (ADR-0005) so a restart inside a fresh window is
# pull-neutral. Stored per-date alongside the quota counter.
_PULL_CLOCK_KEY = "clv_last_pull_ts"       # shared clock: epoch of last raw pull
_PULL_CLOCK_DATE_KEY = "clv_last_pull_date"  # date it belongs to (rolls daily)

# Remaining-quota headers pinnapi may return on the markets response; read them
# instead of the local counter when present (probed at startup, ADR-0004).
pinnapi_quota_headers = {}

# One-time distinct-league_name logger so the allowlist can be tuned from the
# real feed rather than guessed (pinnapi does not enumerate league labels).
_seen_pinnapi_leagues = set()


def _log_pinnapi_league(league_name):
    if league_name and league_name not in _seen_pinnapi_leagues:
        _seen_pinnapi_leagues.add(league_name)
        print(f"🪧 pinnapi distinct league_name: {league_name!r}")


def _pinnapi_quota_count():
    """Today's persisted pinnapi pull count (date-rolled, stored in the
    notification_config KV store)."""
    cfg = load_notification_config()
    today = datetime.now().strftime("%Y-%m-%d")
    if cfg.get(_PINNAPI_QUOTA_DATE_KEY) != today:
        return 0
    try:
        return int(cfg.get(_PINNAPI_QUOTA_COUNT_KEY, "0"))
    except (TypeError, ValueError):
        return 0


def _pinnapi_quota_increment():
    """Persist one more pinnapi pull for today (resets the count on date roll)."""
    cfg = load_notification_config()
    today = datetime.now().strftime("%Y-%m-%d")
    count = 0
    if cfg.get(_PINNAPI_QUOTA_DATE_KEY) == today:
        try:
            count = int(cfg.get(_PINNAPI_QUOTA_COUNT_KEY, "0"))
        except (TypeError, ValueError):
            count = 0
    count += 1
    save_notification_config({
        _PINNAPI_QUOTA_DATE_KEY: today,
        _PINNAPI_QUOTA_COUNT_KEY: str(count),
    })
    return count


# --- Shared pull clock (ADR-0005) ---
# One persisted epoch timestamp, rolled daily, drives every purpose's freshness
# decision so a restart inside a fresh window is pull-neutral.

def _pull_clock():
    """Epoch of the last successful raw pull (today's roll), else 0."""
    cfg = load_notification_config()
    today = datetime.now().strftime("%Y-%m-%d")
    if cfg.get(_PULL_CLOCK_DATE_KEY) != today:
        return 0
    try:
        return float(cfg.get(_PULL_CLOCK_KEY, "0") or 0)
    except (TypeError, ValueError):
        return 0


def _set_pull_clock(ts):
    cfg = load_notification_config()
    cfg[_PULL_CLOCK_DATE_KEY] = datetime.now().strftime("%Y-%m-%d")
    cfg[_PULL_CLOCK_KEY] = str(ts)
    save_notification_config(cfg)


def _seconds_since_last_pull():
    now = time.time()
    last = _pull_clock()
    if last <= 0:
        return float("inf")
    return now - last


def _next_scan_eta():
    """Epoch of the next time a BACKGROUND pull can fire (freshness fully
    elapsed), for surfacing 'next scan' in the UI. 0 when instantly due."""
    freshness = FRESHNESS_SECONDS[PURPOSE_BACKGROUND]
    remaining = freshness - _seconds_since_last_pull()
    return int(time.time() + max(0.0, remaining))


def _pinnapi_daily_budget():
    """Expected pinnapi pulls/day computed from the LIVE active-hours window
    (business_hours_start/end in the notification_config KV store, editable in
    Settings → Push Notifications → Active Scan Hours) and the 15-minute
    cadence: cadence pulls ≈ W×60/C, plus one startup pull per deploy and ~one
    CLV-sniper pull per real NBA bet/day. The 85 soft-cap is the enforcement;
    this number is the projection."""
    cfg = load_notification_config()
    try:
        start_hour = int(cfg.get("business_hours_start", "7"))
        end_hour = int(cfg.get("business_hours_end", "23"))
    except (TypeError, ValueError):
        start_hour, end_hour = 7, 23
    if start_hour <= end_hour:
        window_hours = end_hour - start_hour
    else:
        window_hours = (24 - start_hour) + end_hour  # overnight wrap
    window_hours = max(0, min(24, window_hours))
    cadence_pulls = int(window_hours * 60 / PINNAPI_CADENCE_MINUTES)
    return cadence_pulls + 1 + 8  # + startup pull + ~8 sniper pulls


def _capture_pinnapi_quota_headers(headers):
    global pinnapi_quota_headers
    pinnapi_quota_headers = {
        k: v for k, v in headers.items()
        if any(tok in k.lower()
               for tok in ("request", "quota", "remaining", "rate", "limit"))
    }
    if pinnapi_quota_headers:
        print(f"🪧 pinnapi quota headers seen: {pinnapi_quota_headers}")


def _pinnapi_remaining_quota():
    """Remaining daily quota for reporting: pinnapi's own header when it ships
    one, else derived from the local counter against the ~100/day ceiling."""
    if pinnapi_quota_headers:
        for k, v in pinnapi_quota_headers.items():
            if "remaining" in k.lower():
                return v
    return str(max(0, PINNAPI_DAILY_CEILING - _pinnapi_quota_count()))


def _warn_pinnapi_quota(count):
    topic = (load_notification_config().get("ntfy_topic") or "").strip() or NTFY_TOPIC
    if topic:
        send_ntfy_notification(
            "pinnapi quota warning",
            f"Daily pinnapi pulls reached {count}.\n"
            f"Soft-cap at {PINNAPI_SOFT_CAP}/day: beyond it scans serve cached lines.",
            topic,
        )
    print(f"🟠 pinnapi quota warning: {count} pulls today (soft-cap {PINNAPI_SOFT_CAP}).")


def _pinnapi_fetch_raw(league, purpose=PURPOSE_BACKGROUND, deadline_grace=False):
    """Purpose-aware pull governor (ADR-0005).

    Every puller routes through here and declares a `purpose`. One shared
    persisted "last successful pull" epoch clock gates every request against the
    purpose's freshness window; any successful pull resets that single clock (so
    a manual refresh before a bet suppresses the next background/near-close pull).
    sport_id=3 already contains NBA + NCAA, so ONE HTTP request serves every
    pinnapi league; the daily quota counter increments once per request.

    Purpose-aware soft-cap: near-close pulls stay protected past the soft-cap up
    to the hard ceiling, while background and manual pulls degrade to cached
    lines past PINNAPI_SOFT_CAP. `deadline_grace` (a tracked game within T-10 of
    tip) allows the near-close pull even at/past the hard ceiling — the fail-safe
    to capture a true closing line, risking at most one 403. Never otherwise.

    Returns (payload, pulled, raw_ts):
      payload  — the raw JSON payload, or None when the pull failed / key unset
      pulled   — True when a new HTTP request was made by this call
      raw_ts   — epoch when the payload was pulled (identity for snapshot gating)
    """
    global pinnapi_raw_cache
    now = time.time()

    # Shared-clock freshness: only pull when the persisted clock is older than
    # this purpose's freshness window. Falls back to the in-memory cache so
    # back-to-back callers inside the window never double-pull.
    freshness = FRESHNESS_SECONDS.get(purpose, FRESHNESS_SECONDS[PURPOSE_BACKGROUND])
    if _seconds_since_last_pull() < freshness:
        cached = pinnapi_raw_cache["data"]
        if cached is not None:
            return cached, False, pinnapi_raw_cache["last_updated"]

    if not PINNAPI_KEY:
        print("⚠️ PINNAPI_KEY not set; skipping pinnapi fetch.")
        return None, False, 0

    count = _pinnapi_quota_count()
    over_soft_cap = count >= PINNAPI_SOFT_CAP
    at_or_over_ceiling = count >= PINNAPI_DAILY_CEILING
    if over_soft_cap or at_or_over_ceiling:
        # Purpose-aware gate: near-close is highest-value. Background/manual
        # always degrade. Near-close degrades only when at the hard ceiling
        # (unless deadline grace — always allowed). Serve cached lines.
        allow_pull = purpose == PURPOSE_NEAR_CLOSE and (
            not at_or_over_ceiling or deadline_grace
        )
        if not allow_pull:
            print(f"🛑 pinnapi quota reached ({count}/day, purpose={purpose}, "
                  f"grace={deadline_grace}): serving cached lines instead of a "
                  f"new pull.")
            return pinnapi_raw_cache["data"], False, pinnapi_raw_cache["last_updated"]

    pconf = league["pinnacle"]
    url = f"{PINNAPI_BASE}/kit/v1/markets"
    params = {
        "sport_id": pconf.get("sport_id", 3),
        "event_type": pconf.get("event_type", "prematch"),
    }
    try:
        resp = requests.get(url, params=params,
                            headers={"x-portal-apikey": PINNAPI_KEY}, timeout=20)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as e:
        print(f"❌ Error fetching pinnapi: {e}")
        return None, False, 0

    _capture_pinnapi_quota_headers(resp.headers)
    prev = _pinnapi_quota_count()
    new_count = _pinnapi_quota_increment()
    if prev < PINNAPI_WARN_THRESHOLD <= new_count:
        _warn_pinnapi_quota(new_count)
    pinnapi_raw_cache = {"last_updated": now, "data": payload}
    _set_pull_clock(now)
    return payload, True, now


def fetch_pinnapi_cached(league, require_fresh=True, purpose=PURPOSE_BACKGROUND,
                         deadline_grace=False):
    """Fetch prematch markets for a league from pinnapi and normalize to the
    The Odds API event shape. Every new raw payload saves a league-stamped
    snapshot (gated on the shared raw payload's timestamp, so NBA and NCAA both
    get 15-min CLV granularity from the single per-heartbeat pull).

    `purpose` (background/manual/near_close, ADR-0005) controls the shared-clock
    freshness the request must satisfy and how the quota soft-cap applies.
    `deadline_grace` lets a near-close pull cross the hard ceiling.

    Failure split by betting league (ADR-0004): a fresh-fetch failure on a
    real-bet league (notify=True) ABORTS the scan — returns empty and logs
    loudly, never stale pricing for bets. Research leagues (notify=False) keep
    the stale-cache fallback. The daily soft-cap serves cached lines for every
    league (the fail-safe, logged)."""
    global pinnapi_cache
    cached = pinnapi_cache.get(league["name"])

    # Non-refresh callers (e.g. /api/opportunities?refresh=false) get the
    # in-memory parsed lines without any pull.
    if not require_fresh and cached and cached["data"]:
        return cached["data"]

    raw, pulled, raw_ts = _pinnapi_fetch_raw(
        league, purpose=purpose, deadline_grace=deadline_grace)
    if raw is None:
        if league.get("notify", True):
            print(f"🚨 {league['name']} (real-bet league): fresh pinnapi pull "
                  f"FAILED — aborting scan, no stale pricing for bets.")
            return []
        print(f"⚠️ {league['name']}: pinnapi pull failed; serving stale fallback.")
        return cached["data"] if cached else []

    # Same payload this league already parsed (back-to-back call inside the
    # fresh window, or a soft-cap stale serve): reuse the parse, no new
    # snapshot.
    if cached and cached.get("raw_ts") == raw_ts:
        return cached["data"]

    clean_data = parse_pinnapi_data(raw, league)
    if clean_data:
        save_snapshot_to_db(clean_data, league["name"])
    pinnapi_cache[league["name"]] = {"raw_ts": raw_ts, "data": clean_data}
    return clean_data


def _probe_pinnapi_at_startup():
    """Startup probe (ADR-0004): warm the shared raw cache with one pull, log
    pinnapi remaining-quota headers if present (preferred over the local
    counter), and log the expected daily pull budget from the live window.
    Non-fatal: a failed probe just leaves the cache cold."""
    league = _league_by_name("NBA") or LEAGUES[0]
    raw, pulled, _ = _pinnapi_fetch_raw(league)
    print(f"📊 pinnapi daily budget projection (live active-hours window): "
          f"≈ {_pinnapi_daily_budget()} pulls/day (soft-cap {PINNAPI_SOFT_CAP}, "
          f"ceiling ~{PINNAPI_DAILY_CEILING}).")
    if pulled and isinstance(raw, dict):
        print(f"✅ pinnapi startup probe: fresh pull ({len(raw.get('events') or [])} events).")
    else:
        print("ℹ️ pinnapi startup probe: no fresh pull yet (heartbeat will retry).")


def _pick_primary_line(entries):
    """Pick the main line from a pinnapi market dict by highest allowed stake."""
    if not entries:
        return None
    return max(entries.items(), key=lambda kv: float(kv[1].get("max", 0) or 0))[1]


def parse_pinnapi_data(api_response, league):
    """Normalize pinnapi's num_0 game market into The Odds API 'markets' shape
    so run_analysis / calculate_fair_probability / CLV helpers work unchanged."""
    pconf = league["pinnacle"]
    allowlist = pconf.get("league_name_allowlist")
    allowed_markets = pconf.get("markets", ["money_line", "spread", "total"])

    all_events = api_response.get("events", []) if api_response else []
    clean_data = []
    seen = 0

    for event in all_events:
        league_name = event.get("league_name")
        # Log every distinct league_name once (for tuning the allowlist).
        _log_pinnapi_league(league_name)

        if allowlist and league_name not in allowlist:
            continue
        seen += 1

        periods = event.get("periods") or {}
        num_0 = periods.get("num_0") or {}
        markets = _pinnapi_num0_to_markets(event, num_0, allowed_markets)

        home = resolve_team_name(event.get("home") or "")
        away = resolve_team_name(event.get("away") or "")
        if not home or not away or not markets:
            continue

        clean_data.append({
            "home_team": home,
            "away_team": away,
            "commence_time": event.get("starts"),
            "league": league["name"],
            "markets": markets,
        })

    if allowlist:
        print(f"🌐 pinnapi ({league['name']}): {len(clean_data)}/{seen} events in "
              f"allowlist {allowlist}.")
    return clean_data


def _pinnapi_num0_to_markets(event, num_0, allowed_markets):
    """Convert a pinnapi num_0 game market into The Odds API market objects."""
    home = event.get("home") or ""
    away = event.get("away") or ""
    markets_out = []

    if "money_line" in allowed_markets and num_0.get("money_line"):
        ml = num_0["money_line"]
        outcomes = []
        if ml.get("home"):
            outcomes.append({"name": resolve_team_name(home), "price": float(ml["home"])})
        if ml.get("away"):
            outcomes.append({"name": resolve_team_name(away), "price": float(ml["away"])})
        if outcomes:
            markets_out.append({"key": "h2h", "outcomes": outcomes})

    if "spread" in allowed_markets and num_0.get("spreads"):
        lines, primary = _spread_lines(num_0["spreads"])
        if lines:
            market = {"key": "spreads", "lines": lines}
            # Keep a 2-outcome primary-line view so older single-line consumers
            # (legacy snapshots, NBA odds-api path) still work unchanged.
            if primary:
                market["outcomes"] = [
                    {"name": resolve_team_name(home), "point": primary["point"],
                     "price": primary["home"]},
                    {"name": resolve_team_name(away), "point": -primary["point"],
                     "price": primary["away"]},
                ]
            markets_out.append(market)

    if "total" in allowed_markets and num_0.get("totals"):
        lines, primary = _total_lines(num_0["totals"])
        if lines:
            market = {"key": "totals", "lines": lines}
            if primary:
                market["outcomes"] = [
                    {"name": "Over", "point": primary["point"], "price": primary["over"]},
                    {"name": "Under", "point": primary["point"], "price": primary["under"]},
                ]
            markets_out.append(market)

    return markets_out


def _spread_lines(spreads):
    """Retain the full Pinnacle spread curve, keyed by the home handicap.

    Each pinnapi spread entry is dict keyed by line with {hdp, home, away, max}.
    We keep every offered line (not just the primary) so a bet at any handicap
    can be priced from a line that actually spans it. Returns (lines, primary).
    """
    lines = {}
    primary = None
    for key, line in (spreads or {}).items():
        if not line or not line.get("home") or not line.get("away"):
            continue
        hdp = float(line.get("hdp", 0.0))
        lines[repr(hdp)] = {"point": hdp, "home": float(line["home"]), "away": float(line["away"])}
        if primary is None or float(line.get("max", 0) or 0) > float(primary.get("max", 0) or 0):
            primary = lines[repr(hdp)]
    return lines, primary


def _total_lines(totals):
    """Same as _spread_lines but for the totals curve, keyed by total points."""
    lines = {}
    primary = None
    for key, line in (totals or {}).items():
        if not line or not line.get("over") or not line.get("under"):
            continue
        pts = float(line.get("points", 0.0))
        lines[repr(pts)] = {"point": pts, "over": float(line["over"]), "under": float(line["under"])}
        if primary is None or float(line.get("max", 0) or 0) > float(primary.get("max", 0) or 0):
            primary = lines[repr(pts)]
    return lines, primary
def update_clv_for_placed_bets(pinnacle_events):
    """
    Loops through pending bets in DB. If the game is found in the fresh
    Pinnacle data, update the 'closing_odds' with the current Pinnacle price.
    """
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    # Get all pending bets
    cursor.execute("SELECT * FROM bets WHERE status = 'Pending'")
    pending_bets = cursor.fetchall()
    
    updates_made = 0
    pinnacle_home_teams = [p['home_team'] for p in pinnacle_events]

    if not pinnacle_home_teams:
        conn.close()
        return

    for bet in pending_bets:
        # 1. Find the matching Pinnacle Event
        result = process.extractOne(bet['match_name'].split(" vs ")[0], pinnacle_home_teams)
        if not result:
            continue
        match_name, score = result
        if score < 85: continue

        p_event = next(p for p in pinnacle_events if p['home_team'] == match_name)
        
        # 2. Find the specific market and selection
        # Map our stored types back to API keys
        p_market_key = {'MoneyLine': 'h2h', 'Spread': 'spreads', 'Total': 'totals'}.get(bet['market_type'])
        if not p_market_key or not p_event.get('markets'): continue
        
        p_target_market = next((m for m in p_event['markets'] if m['key'] == p_market_key), None)
        if not p_target_market: continue
        
        # 3. Calculate Fair Odds (The "CLV")
        fair_probs = calculate_fair_probability(p_target_market['outcomes'])
        
        # Fuzzy match the selection name (e.g. "Lakers")
        p_selection, sel_score = process.extractOne(bet['selection'], list(fair_probs.keys()))
        if sel_score < 85: continue

        # 4. Update Database
        current_fair_prob = fair_probs[p_selection]
        current_fair_odds = round(1 / current_fair_prob, 2)
        
        cursor.execute(
            "UPDATE bets SET closing_odds = ? WHERE id = ?", 
            (current_fair_odds, bet['id'])
        )
        updates_made += 1

    if updates_made > 0:
        print(f"Updated CLV for {updates_made} pending bets.")
        conn.commit()
    
    conn.close()

def find_clv_for_paper_bet(bet_row):
    """
    Scans the market_snapshots table for the snapshot closest to the game
    start time to estimate CLV. Scoped to the bet's league so NBA and NCAA
    closing-line snapshots are never interleaved.
    """
    # Normalize the bet's commence_time (stored as ISO-8601 with 'T' separator
    # and a trailing 'Z', e.g. "2026-11-20T02:00:00Z") to the UTC format used by
    # market_snapshots.timestamp (SQLite CURRENT_TIMESTAMP, "YYYY-MM-DD
    # HH:MM:SS", also UTC). Both are UTC, so once the separators match the
    # lexical comparison is chronologically correct. Without this, lexicographic
    # ordering makes "T" (0x54) sort AFTER " " (0x20), so a post-game snapshot
    # beats the pre-game one and CLV is resolved from a stale/absent game.
    game_start = bet_row['commence_time'].replace('T', ' ').replace('Z', '')
    league = bet_row.get('league', 'NBA')
    league_conf = _league_by_name(league)
    strategy = league_conf.get("match_strategy") if league_conf else None

    # 1. Find the latest snapshot BEFORE or AT game start, in the SAME league.
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    cursor.execute('''
        SELECT raw_json FROM market_snapshots
        WHERE timestamp <= ? AND league = ?
        ORDER BY timestamp DESC
        LIMIT 1
    ''', (game_start, league))

    row = cursor.fetchone()
    conn.close()

    if not row:
        return None  # No data found before game start

    pinnacle_events = json.loads(row['raw_json'])
    if not pinnacle_events:
        return None

    # 2. Match the full "Home vs Away" matchup, using the league's strategy.
    home, sep, away = bet_row['match_name'].partition(" vs ")
    p_event = match_pinnacle_event(
        home, away, pinnacle_events, league=league, min_match_score=85,
        strategy=strategy,
    )
    if not p_event:
        return None

    # Map Market Type
    p_market_key = {'MoneyLine': 'h2h', 'Spread': 'spreads', 'Total': 'totals'}.get(bet_row['market_type'])
    if not p_market_key or not p_event.get('markets'): return None

    p_target_market = next((m for m in p_event['markets'] if m['key'] == p_market_key), None)
    if not p_target_market: return None

    # Fuzzy match selection (alias-resolve team names on multi-team leagues)
    selection = resolve_team_name(bet_row['selection']) if strategy == "full_string" else bet_row['selection']

    # Price CLV at the bet's OWN handicap / total, using Pinnacle's closest
    # snapshot so EV and CLV are measured on the same line (not an unrelated
    # single "primary" line).
    d_line = bet_row.get('handicap')
    market_type = bet_row.get('market_type')
    fair_prob = None

    if market_type == 'Spread' and d_line is not None:
        # Normalize BOTH sides (selection may keep raw Danske casing).
        is_home = bool(p_event.get('home_team') and
                       resolve_team_name(selection)
                       == resolve_team_name(p_event['home_team']))
        fair_prob = fair_prob_at_handicap(p_target_market, float(d_line), is_home)
    elif market_type == 'Total' and d_line is not None:
        fair_prob = fair_prob_at_total(p_target_market, float(d_line), "Over" in bet_row['selection'])
    elif market_type == 'MoneyLine':
        fair_probs = calculate_fair_probability(p_target_market['outcomes'])
        p_selection, sel_score = process.extractOne(selection, list(fair_probs.keys()))
        if sel_score >= 85:
            fair_prob = fair_probs[p_selection]

    if fair_prob is None or fair_prob <= 0:
        return None
    return round(1 / fair_prob, 2)

# ---------------------------------------------------------
# 3.5 TEAM MATCHING (normalization + persistent alias map)
# ---------------------------------------------------------
# Single-token fuzzy matching is unsafe across ~350 NCAA teams (shared
# "Cowboys/Tigers/State/Texas" colliders and Danish-book spelling variants).
# For NCAA we normalize both sides, resolve a persistent alias map, and match
# on the full "Home vs Away" string with a higher threshold.

_team_aliases = None  # lazy-loaded dict {normalized_alias: canonical_name}


def _load_team_aliases():
    global _team_aliases
    if _team_aliases is not None:
        return _team_aliases
    _team_aliases = {}
    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("SELECT alias, canonical FROM team_aliases")
        for alias, canonical in cursor.fetchall():
            _team_aliases[alias] = canonical
        conn.close()
    except Exception as e:
        print(f"Error loading team aliases: {e}")
    return _team_aliases


def normalize_team_name(name):
    """Lowercase, collapse whitespace, and neutralise pun/pub separators that
    vary between Danske Spil and pinnapi (hyphens/dots). Used for fuzzy keys."""
    if not name:
        return ""
    n = " ".join(str(name).strip().lower().split())
    n = n.replace("-", " ")
    n = n.replace(".", " ")
    n = re.sub(r"\s+", " ", n).strip()
    return n


def resolve_team_name(name):
    """Apply the persistent alias map to a raw team name, with normalization."""
    if not name:
        return ""
    raw = str(name).strip()
    normalized = normalize_team_name(raw)
    return _load_team_aliases().get(normalized, normalized)


_mismatch_logged = set()


def _log_unmatched_pair(d_home, d_away, candidates, league):
    """Log one unmatched Danske vs pinnacle pair per distinct matchup so the
    alias map can grow from real data without flooding the log."""
    key = (league, normalize_team_name(d_home), normalize_team_name(d_away))
    if key in _mismatch_logged:
        return
    _mismatch_logged.add(key)
    print(
        f"🔍 {league} unmatched: "
        f"{d_home} vs {d_away} | rank: {candidates}"
    )


def _match_full_string(d_home, d_away, pinnacle_events, threshold=NCAA_MATCH_THRESHOLD):
    """Match on the full normalized 'Home vs Away' string: exact first, then
    a high-threshold fuzzy match. Logs unmatched pairs for the alias map."""
    if not pinnacle_events:
        return None
    d_h = resolve_team_name(d_home)
    d_a = resolve_team_name(d_away)
    d_matchup = f"{d_h} vs {d_a}"

    candidates = []
    for p in pinnacle_events:
        ph = resolve_team_name(p.get("home_team"))
        pa = resolve_team_name(p.get("away_team"))
        candidates.append((p, f"{ph} vs {pa}"))

    # 1. Exact match on canonical names
    for p, m in candidates:
        if m == d_matchup:
            return p

    # 2. Fuzzy match on the full matchup string
    keys = [m for _, m in candidates]
    result = process.extractOne(d_matchup, keys)
    if not result:
        _log_unmatched_pair(d_home, d_away, [], "NCAA")
        return None
    best_match, score = result
    if score < threshold:
        _log_unmatched_pair(d_home, d_away, keys[:3], "NCAA")
        return None
    return next(p for p, m in candidates if m == best_match)


def match_pinnacle_event(d_home, d_away, pinnacle_events, league="NBA",
                         min_match_score=80, strategy=None):
    """Find the Pinnacle event for a Danske matchup, using the league's
    configured matching strategy."""
    if not d_home or not pinnacle_events:
        return None
    if strategy is None:
        strategy = (league if isinstance(league, str) else league.get("name", "NBA"))

    if strategy == "full_string":
        return _match_full_string(d_home, d_away, pinnacle_events)

    # Legacy home-token strategy (NBA / The Odds API continuity)
    pinnacle_home_teams = [p["home_team"] for p in pinnacle_events]
    result = process.extractOne(d_home, pinnacle_home_teams)
    if not result:
        return None
    match_name, score = result
    if score < min_match_score:
        return None
    return next(p for p in pinnacle_events if p["home_team"] == match_name)
# 3. ANALYSIS LOGIC
# ---------------------------------------------------------
def calculate_fair_probability(pinnacle_outcomes):
    implied_probs = [1/o['price'] for o in pinnacle_outcomes if o['price'] > 1]
    total_implied = sum(implied_probs)
    # Normalize to remove vig
    return {o['name']: (1/o['price']) / total_implied for o in pinnacle_outcomes if o['price'] > 1}


def _de_vig(prices):
    """De-vig a two-outcome market given [price_home_or_over, price_away_or_under].
    Returns [prob_side0, prob_side1] summing to 1."""
    inv = [1.0 / p for p in prices if p and p > 1]
    if len(inv) < 2:
        return None
    tot = sum(inv)
    return [i / tot for i in inv]


def _interp_fair_prob(curve, target):
    """Interpolate fair probability at `target` across a sorted `curve` of
    (point, prob) samples. Exact match when a sample lands on target; linear
    interpolation between bracketing samples; returns None outside the range
    (we never fabricate an edge beyond what Pinnacle actually offers)."""
    if not curve:
        return None
    curve = sorted(curve, key=lambda x: x[0])
    pts = [c[0] for c in curve]
    if target < pts[0] or target > pts[-1]:
        return None
    for i in range(len(curve)):
        if abs(curve[i][0] - target) < 1e-9:
            return curve[i][1]
    for i in range(len(curve) - 1):
        p0, p1 = curve[i][0], curve[i + 1][0]
        if p0 <= target <= p1:
            w = (target - p0) / (p1 - p0)
            return curve[i][1] + w * (curve[i + 1][1] - curve[i][1])
    return None


def fair_prob_at_handicap(market, handicap, is_home):
    """Fair probability that the selected team covers `handicap` (its own signed
    line) using Pinnacle's full line curve. `market` carries `lines` keyed by the
    home handicap: {point: {point, home, away}}. Interpolates across offered
    points. Falls back to the primary line's de-vigged price when the new
    multi-line shape is absent (legacy snapshots / NBA odds-api path)."""
    lines = market.get('lines') if isinstance(market, dict) else None
    if lines:
        curve = []
        for ent in lines.values():
            p = ent['point']
            dev = _de_vig([ent['home'], ent['away']])
            if dev is None:
                continue
            # side0 = home. If betting the away side, use its cover prob.
            home_prob = dev[0]
            away_hdp = -p
            if is_home:
                curve.append((p, home_prob))
            else:
                curve.append((away_hdp, 1.0 - home_prob))
        return _interp_fair_prob(curve, handicap)

    # Legacy: single primary line only (old snapshots / NBA odds-api path).
    # Price only when the bet's handicap equals the one Pinnacle actually
    # offered; a single point cannot support interpolation to another line.
    outcomes = market.get('outcomes') or []
    if len(outcomes) < 2:
        return None
    side_point = None
    for o in outcomes:
        if o.get('point') is None:
            return None
        # Match the outcome to the side being priced (home/away by name when
        # the market marks sides; otherwise NBA odds-api orders home first).
        if is_home and str(o['name']).lower() == str(market.get('home_team', '')).lower():
            side_point = float(o['point'])
        elif not is_home and str(o['name']).lower() == str(market.get('away_team', '')).lower():
            side_point = float(o['point'])
    if side_point is None:
        side_point = float(outcomes[0]['point']) if is_home else float(outcomes[1]['point'])
    if abs(side_point - handicap) > 0.1:
        return None
    dev = _de_vig([o['price'] for o in outcomes])
    return dev[0] if is_home else dev[1]


def fair_prob_at_total(market, total, is_over):
    """Fair probability of covering `total` (Over or Under) via the total curve."""
    lines = market.get('lines') if isinstance(market, dict) else None
    if lines:
        curve = []
        for ent in lines.values():
            t = ent['point']
            dev = _de_vig([ent['over'], ent['under']])
            if dev is None:
                continue
            curve.append((t, dev[0] if is_over else dev[1]))  # side0 = over
        return _interp_fair_prob(curve, total)

    # Legacy: single primary line only; require the bet's total to equal the
    # stored line point before pricing (we cannot interpolate a single line).
    outcomes = market.get('outcomes') or []
    stored_total = next((o.get('point') for o in outcomes if o.get('point') is not None), None)
    if stored_total is None or abs(float(stored_total) - total) > 0.1:
        return None
    dev = _de_vig([o['price'] for o in outcomes])
    if dev is None:
        return None
    return dev[0] if is_over else dev[1]

def run_analysis(danske_events, pinnacle_events, min_match_score=80):
    results = []
    league = danske_events[0].get('league', 'NBA') if danske_events else 'NBA'
    league_conf = _league_by_name(league)
    strategy = league_conf.get("match_strategy") if league_conf else None

    for d_event in danske_events:
        p_event = match_pinnacle_event(
            d_event['home_team'], d_event['away_team'], pinnacle_events,
            league=league, min_match_score=min_match_score, strategy=strategy,
        )
        if not p_event:
            continue

        for d_market in d_event['markets']:
            p_key_map = {'MoneyLine': 'h2h', 'Spread': 'spreads', 'Total': 'totals'}
            p_market_key = p_key_map.get(d_market['type'])
            
            if not p_market_key or not p_event.get('markets'): continue
            
            p_target_market = next((m for m in p_event['markets'] if m['key'] == p_market_key), None)
            if not p_target_market: continue

            fair_probs = calculate_fair_probability(p_target_market['outcomes'])

            d_selection = d_market['selection']
            # Compare through the alias map for multi-team leagues (money-line /
            # spread selections are team names), but store the original spelling.
            match_selection = resolve_team_name(d_selection) if strategy == "full_string" else d_selection
            p_selection, name_score = process.extractOne(match_selection, list(fair_probs.keys()))
            if name_score < min_match_score: continue

            d_line = d_market.get('handicap_line')
            d_odds = d_market['odds']
            fair_prob = None

            if d_market['type'] == 'Spread' and d_line is not None:
                # Price this exact handicap from Pinnacle's full line curve.
                # Normalize BOTH sides: for home_token leagues match_selection
                # keeps the raw Danske casing, while p_event home is lowercase.
                is_home = bool(p_event.get('home_team') and
                               resolve_team_name(match_selection)
                               == resolve_team_name(p_event['home_team']))
                fair_prob = fair_prob_at_handicap(p_target_market, float(d_line), is_home)
            elif d_market['type'] == 'Total' and d_line is not None:
                is_over = "Over" in d_selection
                fair_prob = fair_prob_at_total(p_target_market, float(d_line), is_over)
            elif d_market['type'] == 'MoneyLine':
                # Money line has no handicap; de-vigged fair prob directly.
                fair_prob = fair_probs.get(p_selection)

            if fair_prob is None:
                continue

            ev_percent = (d_odds * fair_prob) - 1

            if ev_percent > -0.05: # Return anything better than -5% EV
                # Determine league from the event data, default to 'NBA'
                league = d_event.get('league', 'NBA')
                results.append({
                    "id": f"{d_event['home_team']}-{d_market['type']}-{d_selection}-{d_line}", # Unique key for React
                    "event_id": d_event['id'],
                    "match": f"{d_event['home_team']} vs {d_event['away_team']}",
                    "commence_time": d_event['commence_time'],
                    "type": d_market['type'],
                    "selection": d_selection,
                    "line": d_line,
                    "danske_odds": d_odds,
                    "fair_odds": round(1/fair_prob, 2) if fair_prob > 0 else 0,
                    "ev": round(ev_percent * 100, 2),
                    "league": league
                })

    return sorted(results, key=lambda x: x['ev'], reverse=True)


# ---------------------------------------------------------
# 4. DATABASE SETUP (SQLite)
# ---------------------------------------------------------
#DB_NAME = "bets.db"
DB_NAME = "data/bets.db" 

def init_db():
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    
    # 1. EXISTING TABLE
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS bets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            match_name TEXT,
            selection TEXT,
            market_type TEXT,
            handicap REAL,
            danske_odds REAL,
            fair_odds REAL,
            ev_percent REAL,
            stake REAL,
            status TEXT DEFAULT 'Pending',
            result_score TEXT,
            closing_odds REAL,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            game_starts_at TEXT,
            league TEXT DEFAULT 'NBA'
        )
    ''')

    # 2. TABLE: MARKET SNAPSHOTS
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS market_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            raw_json TEXT,
            league TEXT DEFAULT 'NBA'
        )
    ''')

    # 2.5 TABLE: TEAM ALIASES (persistent name reconciliation for multi-team leagues)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS team_aliases (
            alias TEXT PRIMARY KEY,
            canonical TEXT NOT NULL
        )
    ''')

    # 3. TABLE: PAPER BETS
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS paper_bets (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            snapshot_id INTEGER,
            match_name TEXT,
            selection TEXT,
            market_type TEXT,
            handicap REAL,
            danske_odds REAL,
            pinnacle_odds REAL,
            closing_odds REAL,
            ev_percent REAL,
            commence_time TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP,
            status TEXT DEFAULT 'Pending',
            result_score TEXT,
            league TEXT DEFAULT 'NBA',
            FOREIGN KEY(snapshot_id) REFERENCES market_snapshots(id)
        )
    ''')

    # 4. NOTIFICATION CONFIG
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS notification_config (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT UNIQUE,
            value TEXT
        )
    ''')

    # 5. NOTIFICATION LOG
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS notification_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            bet_key TEXT,
            danske_odds REAL,
            ev_percent REAL,
            notified_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 5.5 NOTIFICATION RULES (shared rule store: used by notifications + strategy page)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS notification_rules (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            rule_number INTEGER UNIQUE,
            name TEXT,
            enabled TEXT DEFAULT 'false',
            min_ev REAL DEFAULT 3.5,
            max_ev REAL DEFAULT 100.0,
            min_odds REAL DEFAULT 1.60,
            max_odds REAL DEFAULT 2.50,
            market_types TEXT DEFAULT 'Spread,Total,MoneyLine',
            min_minutes INTEGER,
            max_minutes INTEGER
        )
    ''')

    # 5.75 BANKROLL CONFIG (single row, id=1)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS bankroll_config (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            starting_balance REAL NOT NULL DEFAULT 0,
            as_of_date TEXT NOT NULL,
            default_kelly_fraction REAL NOT NULL DEFAULT 0.5,
            updated_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 5.8 BANKROLL TRANSACTIONS (deposits / withdrawals ledger)
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS bankroll_transactions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tx_type TEXT NOT NULL,
            amount REAL NOT NULL,
            tx_date TEXT NOT NULL,
            note TEXT,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 6. INDICES
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_paper_bets_match ON paper_bets(match_name)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_paper_bets_time ON paper_bets(timestamp)')
    cursor.execute('CREATE INDEX IF NOT EXISTS idx_snapshots_time ON market_snapshots(timestamp)')

    conn.commit()
    conn.close()
    print("Database tables and indices checked/created.")

    # Migration: Add league column to paper_bets if missing (for existing DBs)
    _migrate_add_league_column()

    # Migration: Add league column to real bets if missing (backfill NBA)
    _migrate_add_bets_league_column()

    # Migration: Add league column to market_snapshots if missing (for existing DBs)
    _migrate_add_market_snapshots_league_column()

    # Migration: Add shared-rule columns (name, max_ev) if missing
    _migrate_add_rule_columns()

    # Migration: Lift the legacy 10% max_ev cap on existing rules
    _migrate_raise_ev_cap()

def _migrate_add_league_column():
    """Add league column to paper_bets if it doesn't exist yet."""
    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("ALTER TABLE paper_bets ADD COLUMN league TEXT DEFAULT 'NBA'")
        conn.commit()
        print("✅ Migration: Added league column to paper_bets.")
        conn.close()
    except sqlite3.OperationalError:
        # Column already exists — no problem
        pass

def _migrate_add_bets_league_column():
    """Add a league column to the real bets table if missing.

    Promotes NCAA to a real-bet league (ADR-0007): place_bet stamps league on
    insert and settlement / near-close route by it. Existing rows predate the
    column and are all NBA, so backfill them via DEFAULT 'NBA'."""
    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cols = {row[1] for row in cursor.execute("PRAGMA table_info(bets)").fetchall()}
        if "league" not in cols:
            cursor.execute("ALTER TABLE bets ADD COLUMN league TEXT DEFAULT 'NBA'")
            cursor.execute("UPDATE bets SET league = 'NBA' WHERE league IS NULL")
            conn.commit()
            print("✅ Migration: Added league column to bets (backfilled NBA).")
        conn.close()
    except Exception as e:
        print(f"Warning: bets league migration skipped ({e}).")

def _migrate_add_market_snapshots_league_column():
    """Add league to market_snapshots if missing. Historical snapshots are NBA
    (the only league scanned before NCAA arrived), so backfill them all."""
    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cols = {row[1] for row in cursor.execute("PRAGMA table_info(market_snapshots)").fetchall()}
        if "league" not in cols:
            cursor.execute("ALTER TABLE market_snapshots ADD COLUMN league TEXT DEFAULT 'NBA'")
            cursor.execute("UPDATE market_snapshots SET league = 'NBA' WHERE league IS NULL")
            conn.commit()
            print("✅ Migration: Added league column to market_snapshots (backfilled NBA).")
        conn.close()
    except Exception as e:
        print(f"Warning: market_snapshots league migration skipped ({e}).")

def _migrate_add_rule_columns():
    """Add name/max_ev columns to notification_rules if missing (unified rule store).
    Backfills max_ev so notification filtering stays active for legacy rules."""
    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        changed = False
        cols = {row[1] for row in cursor.execute("PRAGMA table_info(notification_rules)").fetchall()}
        if "name" not in cols:
            cursor.execute("ALTER TABLE notification_rules ADD COLUMN name TEXT")
            changed = True
        if "max_ev" not in cols:
            cursor.execute("ALTER TABLE notification_rules ADD COLUMN max_ev REAL")
            changed = True
        # Backfill existing rows so max_ev is never NULL (legacy rules)
        cursor.execute("UPDATE notification_rules SET max_ev = ? WHERE max_ev IS NULL", (100.0,))
        if changed:
            print("✅ Migration: Added rule columns (name, max_ev).")
        conn.commit()
        conn.close()
    except sqlite3.OperationalError:
        pass

def _migrate_raise_ev_cap():
    """Lift the legacy hard 10% max_ev cap on saved notification rules.

    The cap was a holdover from a more cautious approach; the user is now
    adequately informed about mispricing risk, and legitimate high-swing
    opportunities (notably NCAA) were being filtered out. Raises any rule
    still capped at 10% to an effectively unbounded 100%."""
    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("UPDATE notification_rules SET max_ev = 100.0 WHERE max_ev <= 10.0")
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Warning: max_ev cap migration skipped ({e}).")

def migrate_to_rules():
    """
    One-time migration: moves per-bet filters from notification_config
    into the new notification_rules table. Runs safely on every startup.
    """
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()

    # 1. Check if rules already exist
    cursor.execute("SELECT COUNT(*) FROM notification_rules")
    count = cursor.fetchone()[0]

    if count > 0:
        conn.close()
        return  # Already migrated

    print("🔄 Migrating notification config to rules...")

    # 2. Read existing config values (if any)
    cursor.execute("SELECT key, value FROM notification_config")
    old_config = dict(cursor.fetchall()) if cursor.fetchall else {}
    
    # Re-read because fetchall consumed the cursor
    cursor.execute("SELECT key, value FROM notification_config")
    rows = cursor.fetchall()
    old_config = dict(rows) if rows else {}

    # 3. Insert Rule 1 (from existing config or defaults)
    cursor.execute('''
        INSERT INTO notification_rules 
        (rule_number, name, enabled, min_ev, max_ev, min_odds, max_odds, market_types, min_minutes, max_minutes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        1,
        None,
        'true',
        float(old_config.get('min_ev', '3.5')),
        100.0,
        float(old_config.get('min_odds', '1.60')),
        float(old_config.get('max_odds', '2.50')),
        old_config.get('market_types', 'Spread,Total,MoneyLine'),
        None,  # No time filter
        None,
    ))

    # 4. Insert Rule 2 (disabled defaults)
    cursor.execute('''
        INSERT INTO notification_rules 
        (rule_number, name, enabled, min_ev, max_ev, min_odds, max_odds, market_types, min_minutes, max_minutes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    ''', (
        2,
        None,
        'false',
        5.0,
        100.0,
        1.60,
        2.50,
        'Spread,Total,MoneyLine',
        None,
        None,
    ))

    # 5. Clean up old per-bet keys from notification_config
    old_keys = ['min_ev', 'min_odds', 'max_odds', 'market_types']
    for key in old_keys:
        cursor.execute("DELETE FROM notification_config WHERE key = ?", (key,))

    conn.commit()
    conn.close()
    print("✅ Migration complete. 2 rules created.")

# Helper funktion to save snapshot data to database
def save_snapshot_to_db(clean_data, league='NBA'):
    """
    Saves the cleaned Pinnacle data to the database as a JSON string, stamped
    with the source league so CLV lookups never interleave leagues.
    Returns the ID of the new snapshot row.
    """
    try:
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        
        # Convert the list of Python dictionaries to a text string
        json_str = json.dumps(clean_data)
        
        cursor.execute(
            "INSERT INTO market_snapshots (raw_json, league) VALUES (?, ?)", 
            (json_str, league)
        )
        new_id = cursor.lastrowid
        conn.commit()
        conn.close()
        print(f"📸 Snapshot saved to DB with ID: {new_id} ({league})")
        return new_id
    except Exception as e:
        print(f"Error saving snapshot: {e}")
        return None


def log_paper_bets(opportunities):
    """
    Iterates through opportunities. If EV > 0, checks if we already 
    have this EXACT bet (same odds/line) logged as the most recent entry.
    If it's new or changed, saves it to paper_bets.
    """
    if not opportunities:
        return

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()

    # 1. Get the latest Snapshot ID to link these bets to
    cursor.execute("SELECT id FROM market_snapshots ORDER BY id DESC LIMIT 1")
    row = cursor.fetchone()
    current_snapshot_id = row[0] if row else None

    count_new = 0

    for op in opportunities:
        # Only track positive EV for paper betting
        if op['ev'] <= 0:
            continue

        # 2. Check the LAST logged bet for this specific match/selection
        cursor.execute('''
            SELECT danske_odds, handicap 
            FROM paper_bets 
            WHERE match_name = ? AND selection = ? AND market_type = ? 
            ORDER BY id DESC LIMIT 1
        ''', (op['match'], op['selection'], op['type']))
        
        last_entry = cursor.fetchone()

        # 3. COMPARE: Is this a new price/line?
        # If last_entry exists, check if data is identical.
        # We assume 'line' might be None, so we handle that.
        is_duplicate = False
        if last_entry:
            last_odds, last_handicap = last_entry
            current_handicap = op['line']
            
            # Treat None as equal to None
            lines_match = (last_handicap is None and current_handicap is None) or \
                          (last_handicap == current_handicap)
            
            if last_odds == op['danske_odds'] and lines_match:
                is_duplicate = True

        # 4. INSERT if not duplicate
        if not is_duplicate:
            # Determine league — for now hardcoded to NBA, expandable later
            league = op.get('league', 'NBA')
            cursor.execute('''
                INSERT INTO paper_bets (
                    snapshot_id, match_name, selection, market_type, 
                    handicap, danske_odds, pinnacle_odds, ev_percent, commence_time, league
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (
                current_snapshot_id,
                op['match'],
                op['selection'],
                op['type'],
                op['line'],
                op['danske_odds'],
                op['fair_odds'], # We store the "Fair" price as our benchmark
                op['ev'],
                op['commence_time'],
                league
            ))
            count_new += 1

    conn.commit()
    conn.close()
    if count_new > 0:
        print(f"📝 Logged {count_new} new/changed Paper Bets.")


def settle_paper_bets():
    """
    Background task: Grades all pending PAPER bets.

    Each pending bet is graded through its league's per-game score connector
    (ADR-0003), so no single bulk score fetch is needed. A canceled/postponed
    game is surfaced as a manual-review marker while staying Pending rather
    than being auto-graded as a loss.
    """
    print("⚖️ Starting Paper Bet Settlement...")
    _reset_settlement_caches()
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    # 1. Get Pending Paper Bets (already-graded bets are skipped -> idempotent)
    cursor.execute("SELECT * FROM paper_bets WHERE status = 'Pending'")
    pending = cursor.fetchall()

    if not pending:
        print("No pending paper bets to settle.")
        conn.close()
        return

    updated_count = 0

    # 2. Grade each bet
    for bet in pending:
        bet_row = dict(bet)
        # A. GRADE RESULT (per-game connector)
        new_status, result_str = grade_bet(bet_row)

        # B. CALCULATE CLV (New Step)
        clv_odds = find_clv_for_paper_bet(bet_row)

        final_status = bet['status']
        final_result = bet['result_score']

        if new_status and new_status != 'Pending':
            # Graded Won/Lost/Void
            final_status = new_status
            final_result = result_str
        elif result_str == CANCELED_MARKER:
            # Canceled/postponed: keep Pending but surface manual-review marker,
            # never auto-grade as a loss.
            final_result = result_str

        changed = (final_status != bet['status']) or (final_result != bet['result_score'])
        if changed or clv_odds:
            cursor.execute(
                "UPDATE paper_bets SET status = ?, result_score = ?, closing_odds = ? WHERE id = ?",
                (final_status, final_result, clv_odds, bet['id'])
            )
            updated_count += 1
            print(f"✅ Updated Paper Bet {bet['id']}: {final_status} (CLV: {clv_odds})")

    conn.commit()
    conn.close()
    print(f"🏁 Paper Settlement Complete. Updated {updated_count}/{len(pending)} bets.")

# SNAPSHOT HYGIENE (ADR-0004): market_snapshots grows ~6x at the 15-min
# cadence; prune rows older than 30 days once a day — their CLV read (the
# latest snapshot before game start) has long resolved.
def prune_old_snapshots():
    try:
        cutoff = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d %H:%M:%S")
        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute("DELETE FROM market_snapshots WHERE timestamp < ?", (cutoff,))
        deleted = cursor.rowcount
        conn.commit()
        conn.close()
        if deleted:
            print(f"🧹 Pruned {deleted} market_snapshots older than 30 days.")
    except Exception as e:
        print(f"Error pruning market_snapshots: {e}")

# STARTUP: Schedule the Heartbeat
# 'interval' trigger; the active-hours (07-23 default) check runs inside
# run_scheduled_scan from the live business_hours_start/end KV values.

try:
    # Remove existing job if it exists (to prevent duplicates on reload)
    scheduler.remove_job('market_heartbeat')
except JobLookupError:
    pass

scheduler.add_job(
    run_scheduled_scan, 
    'interval', 
    minutes=15, 
    id='market_heartbeat',
    replace_existing=True
)

print("📅 Automated 'Heartbeat' Scanner scheduled (Every 15 mins).")

# SETTLEMENT: idempotent run every 4 hours (ADR-0003).
# Replaces the old 05:00 daily cron: in winter 05:00 CET == 23:00 ET the prior
# evening, i.e. mid-slate when most NBA/NCAA games are not yet final. Every run
# is final-only, so it stays cheap and safe to repeat; already-graded bets are
# skipped, and a run with no Pending bets is a no-op.
try:
    scheduler.remove_job('daily_settlement')
except JobLookupError:
    pass

scheduler.add_job(
    settle_paper_bets,
    'interval',
    hours=4,
    id='daily_settlement',
    replace_existing=True
)
print("⏰ Idempotent settlement scheduled every 4 hours.")

# SNAPSHOT PRUNE: daily cleanup of resolved snapshots.
try:
    scheduler.remove_job('snapshot_prune')
except JobLookupError:
    pass

scheduler.add_job(
    prune_old_snapshots,
    'interval',
    hours=24,
    id='snapshot_prune',
    replace_existing=True
)
print("🧹 market_snapshots prune scheduled (daily, older than 30 days).")

# Run this on startup
init_db()
migrate_to_rules()  # One-time migration to rule-based notifications
restore_clv_jobs() # Restore jobs if server restarts

# pinnapi startup probe (ADR-0004): one pull warms the shared raw cache, logs
# remaining-quota headers (preferred over the local counter) and the expected
# daily pull budget from the live active-hours window. Non-fatal on failure.
try:
    _probe_pinnapi_at_startup()
except Exception as e:
    print(f"⚠️ pinnapi startup probe failed (non-fatal): {e}")

class BetRequest(BaseModel):
    match_name: str
    selection: str
    market_type: str
    handicap: Optional[float] = None
    danske_odds: float
    fair_odds: float
    ev_percent: float
    stake: float
    commence_time: str
    league: str = "NBA"

class NotificationConfig(BaseModel):
    enabled: bool
    ntfy_topic: str
    cooldown_minutes: int
    paper_bets_limit: int = 5000
    suppress_placed_exposed: bool = True
    business_hours_start: int = 7
    business_hours_end: int = 23

class NotificationRule(BaseModel):
    rule_number: int
    name: Optional[str] = None
    enabled: bool
    min_ev: float
    max_ev: float = 100.0
    min_odds: float
    max_odds: float
    market_types: list[str]
    min_minutes: Optional[int] = None
    max_minutes: Optional[int] = None

# ---------------------------------------------------------
# 5. API ENDPOINT
# ---------------------------------------------------------
@app.get("/api/health")
def health():
    """Read-only liveness probe. Safe to call against production — no side effects."""
    return {"status": "ok"}

@app.get("/api/opportunities")
def get_opportunities(refresh: bool = False):
    # Combined home feed (ADR-0007, D7): iterate every real-bet league
    # (notify=True — NBA, NCAA) and return ONE list, each opportunity tagged
    # with its league. Pricing comes from each league's provider (pinnapi,
    # ADR-0004) so the home view prices from the same sharp feed bets are
    # priced from. sport_id=3 already carries NBA + NCAA, so the pinnapi pull
    # cache is shared across leagues and adds no extra quota.
    leagues = [l for l in LEAGUES if l.get("notify", True)]
    if not leagues:
        leagues = [LEAGUES[0]]

    all_opportunities = []
    pinnacle_combined = []

    for league in leagues:
        league_name = league["name"]

        danske_data = fetch_danske_spil(league)
        # If refresh=True, we ask for fresh data (checks the shared-clock timer).
        # If refresh=False, we accept whatever is in memory. Manual refreshes use
        # PURPOSE_MANUAL (5-min freshness) so you get near-real-time lines when
        # you explicitly refresh, while the same pull resets the shared clock.
        pinnacle_data = fetch_pinnacle_for_league(
            league, require_fresh=refresh, purpose=PURPOSE_MANUAL)

        if not danske_data:
            # If Danske fails for this league, we can't analyze it; keep the
            # rest of the feed working and report the partial set.
            print(f"⚠️ {league_name}: fetch_danske_spil returned nothing; "
                  f"skipping league in combined feed.")
            continue

        # If we have no Pinnacle data at all (first run), we might return empty
        if not pinnacle_data:
            # Optional: Force fetch if it's the very first run ever
            pinnacle_data = fetch_pinnacle_for_league(
                league, require_fresh=True, purpose=PURPOSE_MANUAL)

        pinnacle_combined.extend(pinnacle_data)

        opportunities = run_analysis(danske_data, pinnacle_data)
        for opp in opportunities:
            opp["league"] = league_name
        all_opportunities.extend(opportunities)

        # NCAA paper logging continues alongside real betting (D10), exactly as
        # NBA already does every scan, so strategy analysis keeps growing.
        log_paper_bets(opportunities)

    # ... piggyback update (once, over the combined feed; it is league-scoped
    # internally by bet league) ...
    update_clv_for_placed_bets(pinnacle_combined)

    all_opportunities.sort(key=lambda x: x["ev"], reverse=True)

    return {
        "timestamp": datetime.now().isoformat(),
        "pinnacle_age": pinnapi_raw_cache["last_updated"],
        "quota_remaining": _pinnapi_remaining_quota(),
        "quota_used": _pinnapi_quota_count(),
        "soft_cap": PINNAPI_SOFT_CAP,
        "ceiling": PINNAPI_DAILY_CEILING,
        "next_scan_eta": _next_scan_eta(),
        "count": len(all_opportunities),
        "data": all_opportunities
    }

# ---------------------------------------------------------
# BETTING ENDPOINTS
# ---------------------------------------------------------

@app.post("/api/place-bet")
def place_bet(bet: BetRequest):
    try:
        # Resolve the league config (ADR-0007). Only real-bet leagues (notify:
        # True — NBA, NCAA) can take a live bet; paper-only leagues (EuroLeague)
        # are rejected so paper data is never confused with a placed wager.
        league_conf = _league_by_name(bet.league)
        if league_conf is None or not league_conf.get("notify", True):
            raise HTTPException(
                status_code=400,
                detail=f"League {bet.league!r} is paper-data-only and cannot take a "
                       f"real bet. Real-bet leagues: "
                       f"{[l['name'] for l in LEAGUES if l.get('notify', True)]}."
            )

        final_time = bet.commence_time if bet.commence_time else datetime.utcnow().isoformat()

        conn = sqlite3.connect(DB_NAME)
        cursor = conn.cursor()
        cursor.execute('''
            INSERT INTO bets (
                match_name, selection, market_type, handicap, 
                danske_odds, fair_odds, ev_percent, stake, game_starts_at, league
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            bet.match_name, 
            bet.selection, 
            bet.market_type, 
            bet.handicap, 
            bet.danske_odds, 
            bet.fair_odds, 
            bet.ev_percent, 
            bet.stake,
            bet.commence_time,
            league_conf["name"]
        ))
        conn.commit()
        conn.close()

        # --- ARM THE NEAR-CLOSE PULSE ---
        # Arm the closing-line job for this game, tagged by the bet's league
        # (NCAA real bets get their own closing-line capture like NBA).
        if final_time:
            schedule_near_close_job(final_time, league_conf["name"])
        return {"message": "Bet placed successfully"}
    except HTTPException:
        raise
    except Exception as e:
        print(f"Error placing bet: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/my-bets")
def get_my_bets():
    conn = sqlite3.connect(DB_NAME)
    # Return dictionary rows instead of tuples
    conn.row_factory = sqlite3.Row 
    cursor = conn.cursor()
    cursor.execute("SELECT * FROM bets ORDER BY timestamp DESC")
    rows = cursor.fetchall()
    conn.close()
    return {"data": [dict(row) for row in rows]}

@app.post("/api/settle-bets")
def settle_bets():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    # 1. Get Pending Bets (grade-through-league commits here are real bets, NBA)
    cursor.execute("SELECT * FROM bets WHERE status = 'Pending'")
    pending_bets = cursor.fetchall()

    if not pending_bets:
        conn.close()
        return {"message": "No pending bets to settle"}

    _reset_settlement_caches()

    updated_count = 0

    # 2. Loop and Grade each bet through its league connector
    for bet in pending_bets:
        bet_row = dict(bet)
        new_status, result_str = grade_bet(bet_row)

        if new_status and new_status != 'Pending':
            cursor.execute(
                "UPDATE bets SET status = ?, result_score = ? WHERE id = ?",
                (new_status, result_str, bet['id'])
            )
            updated_count += 1
            print(f"Settled Bet {bet['id']}: {new_status}")
        elif result_str == CANCELED_MARKER:
            # Canceled/postponed: surface manual-review marker, keep Pending.
            cursor.execute(
                "UPDATE bets SET result_score = ? WHERE id = ?",
                (result_str, bet['id'])
            )
            print(f"Marked Bet {bet['id']}: canceled/postponed (manual review)")

    conn.commit()
    conn.close()

    # Trigger Paper Settlement too
    settle_paper_bets()

    return {"message": f"Settled {updated_count} bets", "checked": len(pending_bets)}

@app.get("/api/paper-bets")
def get_paper_bets():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row 
    cursor = conn.cursor()

    # Use configurable limit (defaults to 5000) so analysis covers more history
    config = load_notification_config()
    try:
        limit = int(config.get("paper_bets_limit", "5000"))
    except (ValueError, TypeError):
        limit = 5000
    # Cap at a sane upper bound to protect the DB from absurd values
    limit = max(100, min(limit, 50000))

    cursor.execute("SELECT * FROM paper_bets ORDER BY timestamp DESC LIMIT ?", (limit,))
    rows = cursor.fetchall()
    conn.close()
    return {"data": [dict(row) for row in rows]}

# ---------------------------------------------------------
# ANALYTICS ENDPOINT
# ---------------------------------------------------------
@app.get("/api/analytics")
def get_analytics():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    
    # Get only SETTLED bets (ignore Pending)
    cursor.execute("SELECT * FROM bets WHERE status IN ('Won', 'Lost', 'Void') ORDER BY timestamp ASC")
    rows = cursor.fetchall()
    conn.close()

    if not rows:
        return {"stats": None, "chart_data": []}

    # Initialize Metrics
    total_bets = 0
    total_stake = 0
    total_profit = 0
    wins = 0
    
    # CLV Tracking
    clv_sum = 0
    clv_count = 0

    # Chart Data (Running Total)
    chart_data = []
    running_profit = 0

    for row in rows:
        bet = dict(row)
        total_bets += 1
        total_stake += bet['stake']
        
        # Calculate Profit for this specific bet
        bet_profit = 0
        if bet['status'] == 'Won':
            bet_profit = (bet['stake'] * bet['danske_odds']) - bet['stake']
            wins += 1
        elif bet['status'] == 'Lost':
            bet_profit = -bet['stake']
        elif bet['status'] == 'Void':
            bet_profit = 0

        total_profit += bet_profit
        running_profit += bet_profit
        
        # Calculate CLV (if available)
        # Formula: (Taken Odds / Closing Odds) - 1
        if bet['closing_odds'] and bet['closing_odds'] > 0:
            clv_val = (bet['danske_odds'] / bet['closing_odds']) - 1
            clv_sum += clv_val
            clv_count += 1

        # Add point to chart
        # We use a short date format for the X-axis
        date_str = bet['timestamp'].split(' ')[0] # YYYY-MM-DD
        chart_data.append({
            "id": bet['id'],
            "date": date_str,
            "match": bet['match_name'],
            "profit": round(running_profit, 2)
        })

    # Final Calculations
    roi = (total_profit / total_stake * 100) if total_stake > 0 else 0
    win_rate = (wins / total_bets * 100) if total_bets > 0 else 0
    avg_clv = (clv_sum / clv_count * 100) if clv_count > 0 else 0

    return {
        "stats": {
            "total_bets": total_bets,
            "total_profit": round(total_profit, 2),
            "roi": round(roi, 2),
            "win_rate": round(win_rate, 1),
            "avg_clv": round(avg_clv, 2)
        },
        "chart_data": chart_data
    }

# ---------------------------------------------------------
# STRATEGY ANALYSIS ENDPOINT (Phase 0+1: evidence tables)
# Uses ONLY already-collected paper_bets data — no extra API credits.
# ---------------------------------------------------------

ALLOWED_MARKETS = {"All", "Spread", "Total", "MoneyLine"}


def _check_market(market: str) -> str:
    if market not in ALLOWED_MARKETS:
        raise HTTPException(status_code=400, detail="market must be All, Spread, Total or MoneyLine")
    return market


@app.get("/api/strategy-analysis")
def get_strategy_analysis(
    dedup: str = "match_selection",
    min_ev: float = 0.0,
    max_ev: float = 1e9,
    min_minutes: float = 0.0,
    max_minutes: float = 100000.0,
    min_odds: float = 1.0,
    max_odds: float = 100.0,
    league: str = "NBA",
    market: str = "All",
):
    if dedup not in ("none", "match_selection", "game"):
        raise HTTPException(status_code=400, detail="dedup must be none, match_selection or game")
    return build_evidence(
        dedup=dedup,
        min_ev=min_ev,
        max_ev=max_ev,
        min_minutes=min_minutes,
        max_minutes=max_minutes,
        min_odds=min_odds,
        max_odds=max_odds,
        league=league,
        market=_check_market(market),
    )

@app.get("/api/strategy-model")
def get_strategy_model(
    dedup: str = "match_selection",
    min_ev: float = 0.0,
    max_ev: float = 1e9,
    min_minutes: float = 0.0,
    max_minutes: float = 100000.0,
    min_odds: float = 1.0,
    max_odds: float = 100.0,
    league: str = "NBA",
    market: str = "All",
):
    if dedup not in ("none", "match_selection", "game"):
        raise HTTPException(status_code=400, detail="dedup must be none, match_selection or game")
    return build_model(
        dedup=dedup,
        min_ev=min_ev,
        max_ev=max_ev,
        min_minutes=min_minutes,
        max_minutes=max_minutes,
        min_odds=min_odds,
        max_odds=max_odds,
        league=league,
        market=_check_market(market),
    )

@app.get("/api/strategy-sweep")
def get_strategy_sweep(
    dedup: str = "match_selection",
    max_ev: float = 1e9,
    max_hours: float = 1e9,
    min_odds: float = 1.0,
    max_odds: float = 100.0,
    league: str = "NBA",
    market: str = "All",
):
    if dedup not in ("none", "match_selection", "game"):
        raise HTTPException(status_code=400, detail="dedup must be none, match_selection or game")
    return build_sweep(
        dedup=dedup,
        max_ev=max_ev,
        max_hours=max_hours,
        min_odds=min_odds,
        max_odds=max_odds,
        league=league,
        market=_check_market(market),
    )

# ---------------------------------------------------------
# NOTIFICATION ENDPOINTS
# ---------------------------------------------------------

@app.get("/api/notification-settings")
def get_notification_settings():
    config = load_notification_config()

    # Fetch recent notification log (last 20 entries)
    try:
        conn = sqlite3.connect(DB_NAME)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM notification_log ORDER BY id DESC LIMIT 20"
        )
        log_rows = cursor.fetchall()
        conn.close()
        recent_log = [dict(row) for row in log_rows]
    except Exception as e:
        print(f"Error fetching notification log: {e}")
        recent_log = []

    return {
        "config": config,
        "recent_log": recent_log
    }


@app.post("/api/notification-settings")
def post_notification_settings(config: NotificationConfig):
    try:
        save_dict = {
            "enabled": "true" if config.enabled else "false",
            "ntfy_topic": config.ntfy_topic.strip(),
            "cooldown_minutes": str(config.cooldown_minutes),
            "paper_bets_limit": str(config.paper_bets_limit),
            "suppress_placed_exposed": "true" if config.suppress_placed_exposed else "false",
            "business_hours_start": str(config.business_hours_start),
            "business_hours_end": str(config.business_hours_end),
        }
        save_notification_config(save_dict)
        return {"message": "Settings saved successfully"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/notification-rules")
def get_notification_rules():
    rules = load_notification_rules()
    # Convert market_types from comma string to list for frontend
    for rule in rules:
        rule["market_types"] = [
            m.strip() for m in rule.get("market_types", "").split(",") if m.strip()
        ]
    return {"rules": rules}


@app.post("/api/notification-rules")
def post_notification_rules(rules: list[NotificationRule]):
    try:
        save_list = []
        for rule in rules:
            save_list.append({
                "rule_number": rule.rule_number,
                "name": rule.name,
                "enabled": "true" if rule.enabled else "false",
                "min_ev": rule.min_ev,
                "max_ev": rule.max_ev,
                "min_odds": rule.min_odds,
                "max_odds": rule.max_odds,
                "market_types": ",".join(rule.market_types),
                "min_minutes": rule.min_minutes,
                "max_minutes": rule.max_minutes,
            })
        save_notification_rules(save_list)
        return {"message": "Rules saved successfully"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ---------------------------------------------------------
# BANKROLL & STAKING (derived bankroll, ledger, Kelly default)
# ---------------------------------------------------------

class BankrollConfig(BaseModel):
    starting_balance: float
    as_of_date: str
    default_kelly_fraction: float = 0.5


class BankrollTransaction(BaseModel):
    tx_type: str  # 'deposit' | 'withdrawal'
    amount: float
    tx_date: str
    note: Optional[str] = None


def _is_valid_date(date_str):
    try:
        datetime.strptime(date_str, "%Y-%m-%d")
        return True
    except (ValueError, TypeError):
        return False


def load_bankroll_config():
    """Returns the bankroll config row as a dict, or None if unconfigured."""
    try:
        conn = sqlite3.connect(DB_NAME)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM bankroll_config WHERE id = 1")
        row = cursor.fetchone()
        conn.close()
        return dict(row) if row else None
    except Exception as e:
        print(f"Error loading bankroll config: {e}")
        return None


def save_bankroll_config(starting_balance, as_of_date, default_kelly_fraction):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute('''
        INSERT OR REPLACE INTO bankroll_config
            (id, starting_balance, as_of_date, default_kelly_fraction, updated_at)
        VALUES (1, ?, ?, ?, CURRENT_TIMESTAMP)
    ''', (starting_balance, as_of_date, default_kelly_fraction))
    conn.commit()
    conn.close()


def load_bankroll_transactions():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()
    cursor.execute(
        "SELECT * FROM bankroll_transactions ORDER BY tx_date ASC, id ASC"
    )
    rows = cursor.fetchall()
    conn.close()
    return [dict(row) for row in rows]


def _settled_bet_pnl(bet):
    if bet["status"] == "Won":
        return (bet["stake"] * bet["danske_odds"]) - bet["stake"]
    if bet["status"] == "Lost":
        return -bet["stake"]
    return 0  # Void — stake returned


def compute_bankroll_summary(config):
    """
    Derived bankroll & ROI, all gated by the as-of date:

      current  = starting_balance + deposits - withdrawals
                 + PnL(bets placed on/after as_of_date, settled)
      available = current - pending stakes (placed on/after as_of_date)
      account_roi = PnL / net_deposits  (None when net_deposits <= 0)

    Bets placed BEFORE the as-of date are treated as history: they are
    already reflected in the starting balance and never touch these numbers.
    """
    as_of = config["as_of_date"]

    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    cursor = conn.cursor()

    # Ledger — entry validation guarantees tx_date >= as_of_date
    cursor.execute("SELECT * FROM bankroll_transactions")
    txs = cursor.fetchall()
    deposits = sum(t["amount"] for t in txs if t["tx_type"] == "deposit")
    withdrawals = sum(t["amount"] for t in txs if t["tx_type"] == "withdrawal")

    # Settled PnL — bets placed on/after the as-of date
    cursor.execute(
        "SELECT * FROM bets WHERE status IN ('Won', 'Lost', 'Void') AND date(timestamp) >= ?",
        (as_of,)
    )
    settled = cursor.fetchall()
    pnl = sum(_settled_bet_pnl(dict(b)) for b in settled)

    # Pending stakes — bets placed on/after the as-of date
    cursor.execute(
        "SELECT COALESCE(SUM(stake), 0) AS total FROM bets WHERE status = 'Pending' AND date(timestamp) >= ?",
        (as_of,)
    )
    pending = cursor.fetchone()["total"] or 0

    conn.close()

    current = config["starting_balance"] + deposits - withdrawals + pnl
    available = current - pending
    net_deposits = deposits - withdrawals
    account_roi = (pnl / net_deposits * 100) if net_deposits > 0 else None

    return {
        "current_bankroll": round(current, 2),
        "available_bankroll": round(available, 2),
        "total_deposits": round(deposits, 2),
        "total_withdrawals": round(withdrawals, 2),
        "net_deposits": round(net_deposits, 2),
        "total_pnl": round(pnl, 2),
        "pending_stakes": round(pending, 2),
        "account_roi": round(account_roi, 2) if account_roi is not None else None,
    }


def _bankroll_payload():
    config = load_bankroll_config()
    if config is None:
        return {"configured": False, "config": None, "summary": None, "transactions": []}
    return {
        "configured": True,
        "config": {
            "starting_balance": config["starting_balance"],
            "as_of_date": config["as_of_date"],
            "default_kelly_fraction": config["default_kelly_fraction"],
        },
        "summary": compute_bankroll_summary(config),
        "transactions": load_bankroll_transactions(),
    }


@app.get("/api/bankroll")
def get_bankroll():
    return _bankroll_payload()


@app.put("/api/bankroll")
def put_bankroll(config: BankrollConfig):
    if config.starting_balance < 0:
        raise HTTPException(status_code=400, detail="Starting balance cannot be negative")
    if not _is_valid_date(config.as_of_date):
        raise HTTPException(status_code=400, detail="As-of date must be YYYY-MM-DD")
    if not (0.05 <= config.default_kelly_fraction <= 1.0):
        raise HTTPException(status_code=400, detail="Default Kelly fraction must be between 0.05 and 1.0")

    save_bankroll_config(
        config.starting_balance,
        config.as_of_date,
        config.default_kelly_fraction,
    )
    return _bankroll_payload()


@app.post("/api/bankroll/transactions")
def add_bankroll_transaction(tx: BankrollTransaction):
    config = load_bankroll_config()
    if config is None:
        raise HTTPException(status_code=400, detail="Set a starting balance and as-of date first")
    if tx.tx_type not in ("deposit", "withdrawal"):
        raise HTTPException(status_code=400, detail="tx_type must be 'deposit' or 'withdrawal'")
    if tx.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be greater than 0")
    if not _is_valid_date(tx.tx_date):
        raise HTTPException(status_code=400, detail="Date must be YYYY-MM-DD")
    if tx.tx_date < config["as_of_date"]:
        raise HTTPException(
            status_code=400,
            detail=f"Transaction date must be on or after the as-of date ({config['as_of_date']})",
        )

    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute(
        "INSERT INTO bankroll_transactions (tx_type, amount, tx_date, note) VALUES (?, ?, ?, ?)",
        (tx.tx_type, tx.amount, tx.tx_date, tx.note),
    )
    conn.commit()
    conn.close()
    return _bankroll_payload()


@app.delete("/api/bankroll/transactions/{tx_id}")
def delete_bankroll_transaction(tx_id: int):
    conn = sqlite3.connect(DB_NAME)
    cursor = conn.cursor()
    cursor.execute("DELETE FROM bankroll_transactions WHERE id = ?", (tx_id,))
    deleted = cursor.rowcount
    conn.commit()
    conn.close()

    if not deleted:
        raise HTTPException(status_code=404, detail="Transaction not found")
    return _bankroll_payload()


@app.post("/api/test-notification")
def test_notification():
    config = load_notification_config()
    topic = config.get("ntfy_topic", "")

    if not topic:
        raise HTTPException(
            status_code=400,
            detail="No Ntfy topic configured. Please save a topic first."
        )

    send_ntfy_notification(
        title="Test: NBA Scanner",
        message=(
            "NBA Scanner is connected!\n\n"
            "Example Edge:\n"
            "Lakers vs Celtics\n"
            "  Lakers +7.5 (Spread)\n"
            "  Danske: 1.87 | Fair: 1.76 | EV: +4.2%"
        ),
        topic=topic
    )

    return {"message": "Test notification sent"}

@app.post("/api/force-scan")
def force_scan():
    """Temporary endpoint to test the full scan + notify pipeline."""
    run_scheduled_scan()
    return {"message": "Scan complete"}

# ---------------------------------------------------------
# 5. SETTLEMENT LOGIC
# ---------------------------------------------------------


# Team name corrections: maps names from Pinnacle/Danske to official NBA API names
# Add entries here if you encounter "not found" issues during settlement
NBA_TEAM_NAME_MAP = {
    # "Pinnacle/Danske name": "Official NBA API name",
}

# NCAA team name corrections: book (Pinnacle/Danske) spellings that the
# automatic alias map (schools-index + recent scoreboards) doesn't cover, keyed
# by the normalized match key and mapped onto the official NCAA seo slug. The
# connector's set-comparison is exact, so without these the matched team never
# resolves and the bet stays Pending even after the game is FINAL. Add entries
# here if you encounter a "no finished game / keeping Pending" issue after a
# game is clearly over.
NCAA_TEAM_NAME_MAP = {
    "usc": "southern-california",        # book "USC"; feed short is "Southern California"
    "southern cal": "southern-california",
    "middle tenn st": "middle-tenn",     # book "Middle Tenn St"; feed name is "Middle Tenn."
    "middle tennessee": "middle-tenn",
    "md eastern shore": "umes",          # MD Eastern Shore; feed slug/abbrev is "UMES"
    "maryland eastern shore": "umes",
    "tennessee martin": "ut-martin",     # book "Tennessee Martin"; feed is "UT Martin"
    "tenn martin": "ut-martin",
}

# EuroLeague team-name corrections: book (Pinnacle/Danske) spellings that
# differ from the official api-live.euroleague.net /v1/results feed, keyed by
# the normalized match key and mapped onto the official feed team string
# (UPPERCASE). The connector's set-comparison is exact, so without these the
# matched team never resolves (e.g. Hapoel appears as "HAPOEL IBI TEL AVIV" on
# the feed vs "Hapoel Tel Aviv" at the books) and the bet stays Pending even
# after the game is final. Add entries here for "no finished game / keeping
# Pending" cases after a game is clearly over. The 2026-27 field is 20 clubs.
EURO_LEAGUE_TEAM_NAME_MAP = {
    # "Danske/Pinnacle name": "Official EuroLeague feed team string"
    "anadolu efes istanbul": "ANADOLU EFES ISTANBUL",
    "anadolu efes": "ANADOLU EFES ISTANBUL",
    "efes": "ANADOLU EFES ISTANBUL",
    "olympia milan": "ARMANI OLIMPIA MILAN",
    "milan": "ARMANI OLIMPIA MILAN",
    "besiktas istanbul": "BESIKTAS FUZUL ISTANBUL",
    "besiktas": "BESIKTAS FUZUL ISTANBUL",
    "red star belgrade": "CRVENA ZVEZDA MERIDIANBET BELGRADE",
    "crvena zvezda": "CRVENA ZVEZDA MERIDIANBET BELGRADE",
    "red star": "CRVENA ZVEZDA MERIDIANBET BELGRADE",
    "dubai basketball": "DUBAI BASKETBALL",
    "barcelona": "FC BARCELONA",
    "fc barcelona": "FC BARCELONA",
    "bayern munich": "FC BAYERN MUNICH",
    "fc bayern munich": "FC BAYERN MUNICH",
    "fenerbahce istanbul": "FENERBAHCE TARFIN ISTANBUL",
    "fenerbahce": "FENERBAHCE TARFIN ISTANBUL",
    "hapoel tel aviv": "HAPOEL IBI TEL AVIV",
    "hapoel ibi tel aviv": "HAPOEL IBI TEL AVIV",
    "baskonia vitoria": "KOSNER BASKONIA VITORIA-GASTEIZ",
    "saski baskonja": "KOSNER BASKONIA VITORIA-GASTEIZ",
    "kirolbet basconia": "KOSNER BASKONIA VITORIA-GASTEIZ",
    "asvel villeurbanne": "LDLC ASVEL VILLEURBANNE",
    "ldlc asvel": "LDLC ASVEL VILLEURBANNE",
    "asvel": "LDLC ASVEL VILLEURBANNE",
    "maccabi tel aviv": "MACCABI RAPYD TEL AVIV",
    "maccabi rapyd tel aviv": "MACCABI RAPYD TEL AVIV",
    "olympiacos piraeus": "OLYMPIACOS PIRAEUS",
    "olympiacos": "OLYMPIACOS PIRAEUS",
    "panathinaikos athens": "PANATHINAIKOS AKTOR ATHENS",
    "panathinaikos": "PANATHINAIKOS AKTOR ATHENS",
    "paris basketball": "PARIS BASKETBALL",
    "partizan belgrade": "PARTIZAN MOZZART BET BELGRADE",
    "partizan": "PARTIZAN MOZZART BET BELGRADE",
    "real madrid": "REAL MADRID",
    "valencia basket": "VALENCIA BASKET",
    "virtus bologna": "VIRTUS BOLOGNA",
    "zalgiris kaunas": "ZALGIRIS KAUNAS",
    "zalgiris": "ZALGIRIS KAUNAS",
}

# ---------------------------------------------------------
# Per-league score connectors (ADR-0003)
#
# Settlement is driven by a per-league connector behind each league's
# `score_source` key in LEAGUES[]. A connector takes (home, away,
# commence_time) and returns the FINAL score for that one specific game,
# disambiguated by game day (America/New_York) and final-only. Zero or more
# than one finished candidate => Pending + log; never a fuzzy-string guess.
# ---------------------------------------------------------

ET_TZ = pytz.timezone("America/New_York")

# NCAA self-hosted scores API (henrygd/ncaa-api), reached by service DNS on
# market-net. Overridable for local testing (e.g. the public demo instance).
NCAA_API_BASE = os.getenv("NCAA_API_BASE", "http://ncaa-api:3000")
NCAA_SCOREBOARD_PATH = "/scoreboard/basketball-men/d1"
NCAA_SCHOOLS_INDEX_PATH = "/schools-index"
NCAA_MATCH_TOLERANCE_HOURS = 6
NCAA_SCOREBOARD_SEED_DAYS = 14  # recent day-window whose short/seo names seed the slug map

# Sentinel returned by connectors for a canceled/postponed game, and the
# self-describing marker surfaced in the Paper Trading UI for human review.
# Never auto-grade a non-finished game as a loss.
CANCELED_MARKER = "Canceled/Postponed — manual review"

# Run-scoped caches so a single settlement run makes at most one network call
# per distinct game-day (cleared at the start of every settlement run).
_nba_day_cache = {}          # ET date "MM/DD/YYYY" -> leaguegamefinder games | None
_nba_odds_cache = None       # The Odds API /scores payload (list) | [] on failure
_ncaa_scoreboard_cache = {}  # (Y, M, D) -> validated games | None
_ncaa_slug_map = None        # NCAA normalized alias -> slug key (stable across runs)
_slug_reload_after = 0.0     # epoch after which an empty/failed slug map may be reloaded
_SLUG_RETRY_SECONDS = 120.0  # backoff before retrying a failed schools-index load
_euroleague_results_cache = None  # list of parsed EuroLeague results XML games | [] on failure


def _reset_settlement_caches():
    global _nba_day_cache, _nba_odds_cache, _ncaa_scoreboard_cache
    global _euroleague_results_cache
    _nba_day_cache = {}
    _nba_odds_cache = None
    _ncaa_scoreboard_cache = {}
    _euroleague_results_cache = None


def _score_source_for_league(league):
    conf = _league_by_name(league)
    source = conf.get("score_source") if conf else None
    if source:
        return source
    # Conservative default: NCAA and EuroLeague have their own connectors today;
    # everything else NBA.
    if league == "NCAA":
        return "ncaa"
    if league == "EuroLeague":
        return "euroleague"
    return "nba"


def _split_match_name(match_name):
    if not match_name:
        return "", ""
    parts = re.split(r"\s+vs\.?\s+", str(match_name).strip(), maxsplit=1)
    if len(parts) == 2:
        return parts[0].strip(), parts[1].strip()
    return str(match_name).strip(), ""


def _parse_commence_utc(commence_time):
    """Parse an ISO commence time (may carry a Z suffix) into a UTC-aware datetime."""
    if not commence_time:
        return None
    try:
        dt = datetime.fromisoformat(str(commence_time).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=pytz.utc)
    return dt.astimezone(pytz.utc)


def _et_datetime(commence_time):
    dt = _parse_commence_utc(commence_time)
    return dt.astimezone(ET_TZ) if dt else None


def _commence_epoch(commence_time):
    dt = _parse_commence_utc(commence_time)
    return int(dt.timestamp()) if dt else None


def _to_int(value):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


# ------------------------------------------------------------------
# NCAA score connector (score_source: "ncaa")
# ------------------------------------------------------------------

def _expand_school_variants(raw):
    """Derive alias spellings from one school name/slug variant.

    Covers the "Morehead St." <-> "morehead-st" collapse (normalize handles the
    hyphens/dots) plus common book-spelling drift: "State" <-> "St." and long
    names that drop a trailing "University"/"College" (e.g. "San Diego State
    University" -> "San Diego State"). "St. Thomas (MN)" legitimately keeps too
    many aliases ("State Thomas (MN)") but those are inert unless another school
    actually resolves to the same key.
    """
    raw = str(raw or "").strip()
    if not raw:
        return []
    variants = [raw]
    words = raw.split()
    lower_words = [w.lower() for w in words]
    if "state" in lower_words:
        variants.append(re.sub(r"(?i)\bstate\b", "St.", raw))
    if any(w.lower() in ("st", "st.") for w in words):
        variants.append(re.sub(r"(?i)\bst\.?\b", "State", raw))
    stripped = re.sub(r"(?i)\s+(university|college)\s*$", "", raw).strip()
    if stripped and stripped != raw:
        variants.append(stripped)
        if "state" in stripped.lower():
            variants.append(re.sub(r"(?i)\bstate\b", "St.", stripped))
    return list(dict.fromkeys(variants))


def _school_variants(school, slug):
    variants = [slug]
    for key in ("name", "long", "short"):
        val = school.get(key)
        if isinstance(val, str) and val.strip() \
                and normalize_team_name(val) != normalize_team_name(slug):
            variants.append(val)
    expanded = []
    for v in variants:
        expanded.extend(_expand_school_variants(v))
    return expanded


def _seed_ncaa_aliases(slug_map):
    if not slug_map:
        return
    # busy_timeout so a concurrent settlement run holding the write lock doesn't
    # drop the (non-critical, persisted mirror of) alias seeding.
    try:
        conn = sqlite3.connect(DB_NAME, timeout=10)
        conn.execute("PRAGMA busy_timeout=10000")
        cursor = conn.cursor()
        rows = list(slug_map.items())
        cursor.executemany(
            "INSERT OR IGNORE INTO team_aliases (alias, canonical) VALUES (?, ?)", rows
        )
        conn.commit()
        conn.close()
        print(f"🏷️ Seeded {len(rows)} NCAA slug aliases into team_aliases")
    except Exception as e:
        print(f"⚠️ Could not seed NCAA slug aliases into team_aliases: {e}")


def _ncaa_map_key(name):
    """Normalize a school spelling into the NCAA alias-map key space.

    Collapses apostrophes/parentheses/hyphens/dots to spaces so a book spelling
    like 'Saint Marys CA' and the feed's own 'Saint-Mary's (CA)' collide onto
    the same key, while staying consistent with normalize_team_name(seo) used
    for the board side of a match.
    """
    n = str(name or "").lower()
    return " ".join(re.sub(r"[^a-z0-9]+", " ", n).split())


def _load_ncaa_slug_map():
    """Build the canonical slug alias map from NCAA team-name data.

    Sources, in order:
      - /schools-index: slug + name/long/short variants (expanded St <-> State,
        University/College stripped).
      - Recent /scoreboard basketball games' own names.short and names.seo, so
        the alias vocabulary matches exactly what the matcher compares against
        (book spellings like 'Arkansas Pine Bluff' or 'Saint Marys CA').

    An alias resolving to more than one school slug is dropped (left unresolved)
    so an ambiguous book spelling can never silently pick a school; the game-side
    match then falls back to the raw normalized name (strict equality still).

    A failed/empty load is not cached forever: it is retried after a short
    backoff, so a transient ncaa-api outage at startup doesn't permanently leave
    the map broken (which previously stranded otherwise-matchable bets as
    Pending).
    """
    global _ncaa_slug_map, _slug_reload_after
    if _ncaa_slug_map is not None:
        return _ncaa_slug_map
    now = time.time()
    if _slug_reload_after and now < _slug_reload_after:
        return {}  # a recent attempt failed; fail fast rather than hammer the feed

    alias_to_slug = {}

    def _add(alias, canon):
        key = _ncaa_map_key(alias)
        if not key:
            return
        if key in alias_to_slug and alias_to_slug[key] != canon:
            alias_to_slug[key] = None  # ambiguous -> unresolved
        else:
            alias_to_slug.setdefault(key, canon)

    try:
        resp = requests.get(f"{NCAA_API_BASE}{NCAA_SCHOOLS_INDEX_PATH}", timeout=20)
        resp.raise_for_status()
        schools = resp.json()
        if not isinstance(schools, list):
            raise ValueError("schools-index expected a list (schema drift)")
        for school in schools:
            if not isinstance(school, dict):
                continue
            slug = school.get("slug")
            if not slug:
                continue
            canon = _ncaa_map_key(slug)
            if not canon:
                continue
            for alias in _school_variants(school, slug):
                _add(alias, canon)

        # Learn the feed's own short-name spellings from recent scoreboards.
        # Isolated so a seeding hiccup can't discard the schools-index map.
        try:
            et_now = datetime.now(ET_TZ)
            for i in range(NCAA_SCOREBOARD_SEED_DAYS):
                day = et_now - timedelta(days=i)
                url = (f"{NCAA_API_BASE}{NCAA_SCOREBOARD_PATH}/"
                       f"{day.year}/{day.month:02d}/{day.day:02d}")
                try:
                    resp = requests.get(url, timeout=20)
                    resp.raise_for_status()
                    payload = resp.json()
                except Exception:
                    continue
                for element in payload.get("games", []):
                    game = (element or {}).get("game")
                    if not isinstance(game, dict):
                        continue
                    for side in ("home", "away"):
                        names = ((game.get(side) or {}).get("names") or {})
                        seo = names.get("seo")
                        if not seo:
                            continue
                        canon = _ncaa_map_key(seo)
                        if not canon:
                            continue
                        _add(seo, canon)  # seo itself (identity)
                        short = names.get("short")
                        if short:
                            for alias in _expand_school_variants(short):
                                _add(alias, canon)
        except Exception as e:
            print(f"⚠️ NCAA scoreboard alias seeding skipped: {e}")

        _ncaa_slug_map = {a: s for a, s in alias_to_slug.items() if s}
        _seed_ncaa_aliases(_ncaa_slug_map)
    except Exception as e:
        print(f"❌ Failed to load NCAA schools-index from {NCAA_API_BASE}: {e}")
        _ncaa_slug_map = None
        _slug_reload_after = now + _SLUG_RETRY_SECONDS
        return {}
    return _ncaa_slug_map


def _resolve_ncaa_team(name):
    # Apply the manual override first (keyed by the normalized book spelling),
    # then fall back to the automatic alias map. Only if neither resolves do we
    # return the raw normalized name.
    raw_key = _ncaa_map_key(name)
    resolved = NCAA_TEAM_NAME_MAP.get(raw_key, name)
    norm = _ncaa_map_key(resolved)
    if not norm:
        return norm
    return _ncaa_slug_map.get(norm, norm)


def _ncaa_validate_scoreboard(payload):
    """Flatten the NCAA scoreboard response into the connector's game records.

    A payload that isn't a dict or lacks a 'games' key is treated as schema
    drift (raise so the caller keeps bets Pending and logs loudly). A single
    malformed game *within* an otherwise-valid payload is skipped rather than
    rejecting the whole day — otherwise one bad entry strands every bet on that
    game-day as Pending.
    """
    if not isinstance(payload, dict) or "games" not in payload:
        raise ValueError("scoreboard payload missing 'games' key (schema drift)")
    games_out = []
    for element in payload["games"]:
        if not isinstance(element, dict) or "game" not in element:
            continue
        g = element["game"]
        if not isinstance(g, dict):
            continue
        home, away = g.get("home"), g.get("away")
        home_names = (home or {}).get("names") or {}
        away_names = (away or {}).get("names") or {}
        hseo, aseo = home_names.get("seo"), away_names.get("seo")
        if not hseo or not aseo:
            continue  # skip malformed game; don't blank the whole day
        start_epoch = str(g.get("startTimeEpoch") or "").strip()
        games_out.append({
            "home_key": normalize_team_name(hseo),
            "away_key": normalize_team_name(aseo),
            "home_score": _to_int((home or {}).get("score")),
            "away_score": _to_int((away or {}).get("score")),
            "state": str(g.get("gameState") or ""),
            "final_message": str(g.get("finalMessage") or ""),
            "start_epoch": int(start_epoch) if start_epoch.isdigit() else None,
        })
    return games_out


def _fetch_ncaa_scoreboard(year, month, day, _retries=3):
    key = (year, month, day)
    if key in _ncaa_scoreboard_cache:
        return _ncaa_scoreboard_cache[key]
    url = f"{NCAA_API_BASE}{NCAA_SCOREBOARD_PATH}/{year}/{month:02d}/{day:02d}"
    for attempt in range(_retries):
        try:
            resp = requests.get(url, timeout=20)
            resp.raise_for_status()
            games = _ncaa_validate_scoreboard(resp.json())
            _ncaa_scoreboard_cache[key] = games
            return games
        except Exception as e:
            if attempt < _retries - 1:
                time.sleep(2)  # transient blip; retry before stranding the whole day
            else:
                print(f"❌ NCAA scoreboard fetch/validation failed ({url}): {e}")
    # Cache the failure for the rest of this run so a genuinely-unavailable day
    # isn't hammered per bet; the next run (fresh caches) retries it.
    _ncaa_scoreboard_cache[key] = None
    return None


def _ncaa_connector(home, away, commence_time):
    """Return the FINAL score for the one specific NCAA game on the bet's ET
    day, or None (stay Pending) / CANCELED_MARKER (manual review)."""
    _load_ncaa_slug_map()
    et_dt = _et_datetime(commence_time)
    bet_epoch = _commence_epoch(commence_time)
    if et_dt is None or bet_epoch is None:
        print(f"⚠️ NCAA: cannot parse commence_time {commence_time!r} for {home} vs {away}; keeping Pending")
        return None

    y, m, d = et_dt.year, et_dt.month, et_dt.day
    games = _fetch_ncaa_scoreboard(y, m, d)
    if games is None:
        print(f"⚠️ NCAA: scoreboard unavailable for {y}-{m:02d}-{d:02d}; {home} vs {away} stays Pending")
        return None

    bet_home_key = _resolve_ncaa_team(home)
    bet_away_key = _resolve_ncaa_team(away)

    finals = []
    special_state = None  # first matching canceled/postponed state to surface
    for g in games:
        if {g["home_key"], g["away_key"]} != {bet_home_key, bet_away_key}:
            continue
        start_epoch = g.get("start_epoch")
        if start_epoch is not None and abs(start_epoch - bet_epoch) > NCAA_MATCH_TOLERANCE_HOURS * 3600:
            continue  # outside the ±6h start-time window
        state = g["state"]
        if state == "final" and g.get("final_message") == "FINAL":
            finals.append(g)
        elif state in ("postponed", "canceled"):
            special_state = special_state or state

    if len(finals) == 1:
        g = finals[0]
        if g["home_key"] == bet_home_key:
            return {
                "home_team": home, "away_team": away,
                "home_score": g["home_score"], "away_score": g["away_score"],
            }
        return {
            "home_team": home, "away_team": away,
            "home_score": g["away_score"], "away_score": g["home_score"],
        }

    if len(finals) > 1:
        print(f"⚠️ NCAA: {len(finals)} finished games match {home} vs {away} on {y}-{m:02d}-{d:02d}; ambiguous, keeping Pending")
        return None
    if special_state:
        print(f"🚨 NCAA: {home} vs {away} on {y}-{m:02d}-{d:02d} is {special_state}; keeping Pending — manual review")
        return CANCELED_MARKER
    print(f"🔎 NCAA: no finished game for {home} vs {away} on {y}-{m:02d}-{d:02d}; keeping Pending")
    return None


# ------------------------------------------------------------------
# NBA score connector (score_source: "nba")
# ------------------------------------------------------------------

def _nba_games_for_date(date_str):
    """Completed NBA games for one ET date via leaguegamefinder (cached per run)."""
    if date_str in _nba_day_cache:
        return _nba_day_cache[date_str]
    candidates = []
    try:
        from nba_api.stats.endpoints import leaguegamefinder
        result = leaguegamefinder.LeagueGameFinder(
            date_from_nullable=date_str,
            date_to_nullable=date_str,
            league_id_nullable="00",  # NBA
        )
        df = result.get_data_frames()[0]
        for _, group in df.groupby("GAME_ID"):
            if len(group) != 2:
                continue
            home_rows = group[group["MATCHUP"].str.contains("vs.", na=False)]
            away_rows = group[group["MATCHUP"].str.contains("@", na=False)]
            if home_rows.empty or away_rows.empty:
                continue
            hr = home_rows.iloc[0]
            ar = away_rows.iloc[0]
            hs = _to_int(hr.get("PTS"))
            as_s = _to_int(ar.get("PTS"))
            if hs is None or as_s is None:
                continue
            candidates.append({
                "home_key": normalize_team_name(str(hr["TEAM_NAME"])),
                "away_key": normalize_team_name(str(ar["TEAM_NAME"])),
                "home_score": hs,
                "away_score": as_s,
            })
    except Exception as e:
        print(f"⚠️ NBA leaguegamefinder failed for {date_str}: {e}")
        _nba_day_cache[date_str] = None
        return None
    _nba_day_cache[date_str] = candidates
    return candidates


def _get_nba_odds_scores():
    """The Odds API NBA /scores payload, fetched at most once per settlement run."""
    global _nba_odds_cache
    if _nba_odds_cache is not None:
        return _nba_odds_cache
    try:
        url = "https://api.the-odds-api.com/v4/sports/basketball_nba/scores"
        params = {"apiKey": API_KEY, "daysFrom": 3, "dateFormat": "iso"}
        resp = requests.get(url, params=params, timeout=20)
        resp.raise_for_status()
        _nba_odds_cache = resp.json()
    except Exception as e:
        print(f"❌ Odds API NBA scores fallback failed: {e}")
        _nba_odds_cache = []
    return _nba_odds_cache


def _nba_odds_games_for_date(et_date):
    """Completed Odds API games whose commence_time falls on the bet's ET date."""
    candidates = []
    for g in _get_nba_odds_scores():
        if not g.get("completed"):
            continue
        g_dt = _et_datetime(g.get("commence_time"))
        if g_dt is None or g_dt.strftime("%Y-%m-%d") != et_date:
            continue
        home, away = g.get("home_team"), g.get("away_team")
        scores = g.get("scores") or []
        hs = aws = None
        for s in scores:
            if s.get("name") == home:
                hs = _to_int(s.get("score"))
            elif s.get("name") == away:
                aws = _to_int(s.get("score"))
        if hs is None or aws is None:
            continue
        candidates.append({
            "home_key": normalize_team_name(home),
            "away_key": normalize_team_name(away),
            "home_score": hs,
            "away_score": aws,
        })
    return candidates


def _nba_match_one(candidates, home, away):
    """Return the score dict if exactly one finished game matches the two teams."""
    if not candidates:
        return None
    bh = normalize_team_name(NBA_TEAM_NAME_MAP.get(home, home))
    ba = normalize_team_name(NBA_TEAM_NAME_MAP.get(away, away))
    matched = [c for c in candidates if {c["home_key"], c["away_key"]} == {bh, ba}]
    if len(matched) != 1:
        if len(matched) > 1:
            print(f"⚠️ NBA: {len(matched)} finished games match {home} vs {away}; ambiguous, keeping Pending")
        return None
    c = matched[0]
    if c["home_key"] == bh:
        return {"home_team": home, "away_team": away,
                "home_score": c["home_score"], "away_score": c["away_score"]}
    return {"home_team": home, "away_team": away,
            "home_score": c["away_score"], "away_score": c["home_score"]}


def _nba_connector(home, away, commence_time):
    """Primary leaguegamefinder scoped to the bet's ET date; fall back to The
    Odds API scores filtered by per-game commence_time date AND completed."""
    et_dt = _et_datetime(commence_time)
    if et_dt is None:
        print(f"⚠️ NBA: cannot parse commence_time {commence_time!r} for {home} vs {away}; keeping Pending")
        return None
    date_str = et_dt.strftime("%m/%d/%Y")
    et_date = et_dt.strftime("%Y-%m-%d")

    games = _nba_games_for_date(date_str)
    if games is not None:
        match = _nba_match_one(games, home, away)
        if match is not None:
            return match

    odds = _nba_odds_games_for_date(et_date)
    match = _nba_match_one(odds, home, away)
    if match is not None:
        return match

    print(f"🔎 NBA: no matching finished game for {home} vs {away} on {et_date}; keeping Pending")
    return None


# ------------------------------------------------------------------
# EuroLeague score connector (score_source: "euroleague")
# ------------------------------------------------------------------

# Official EuroLeague results endpoint, no auth. `seasonCode` names the current
# season (E2026 = 2026-27); past seasons (e.g. E2025) hold last year's finished
# slate and would never turn up a final score for a live bet.
EUROLEAGUE_RESULTS_URL = os.getenv(
    "EUROLEAGUE_RESULTS_URL",
    "https://api-live.euroleague.net/v1/results?seasonCode=E2026",
)
EUROLEAGUE_MATCH_TOLERANCE_HOURS = 6
EUROLEAGUE_TZ = pytz.timezone("Europe/Copenhagen")

# Sentinel for a results payload whose game blocks diverge from the expected
# shape (schema drift). The connector treats it as "no score, keep Pending"
# rather than guessing, mirroring the NCAA contract-validator behaviour.
EUROLEAGUE_SCHEMA_ERROR = "euroleague schema drift"


def _resolve_euroleague_team(name):
    """Map a book (Danske/Pinnacle) spelling to the official feed string, then
    normalize for exact set-comparison."""
    official = EURO_LEAGUE_TEAM_NAME_MAP.get(normalize_team_name(name), name)
    return normalize_team_name(official)


def _fetch_euroleague_results():
    """Fetch and parse the full-season EuroLeague results XML, cached once per
    settlement run. Returns a list of game dicts; [] on any failure."""
    global _euroleague_results_cache
    if _euroleague_results_cache is not None:
        return _euroleague_results_cache
    try:
        resp = requests.get(EUROLEAGUE_RESULTS_URL, timeout=20)
        resp.raise_for_status()
        root = _parse_euroleague_results(resp.content)
        _euroleague_results_cache = root
        return root
    except Exception as e:
        print(f"❌ EuroLeague results fetch/parse failed ({EUROLEAGUE_RESULTS_URL}): {e}")
        # Cache the failure so a flaky endpoint isn't hammered per bet this run;
        # fresh caches next run retry it.
        _euroleague_results_cache = []
        return []


def _parse_euroleague_results(xml_bytes):
    """Parse the /v1/results XML into game dicts keyed by official feed team
    names, final-only. Raises on schema drift (missing <game> blocks, or a
    required field absent) so the caller keeps bets Pending rather than
    silently misgrading."""
    import xml.etree.ElementTree as ET

    root = ET.fromstring(xml_bytes)
    games = []
    for game in root.findall("game"):
        home = _text_of(game, "hometeam")
        away = _text_of(game, "awayteam")
        homescore = _text_of(game, "homescore")
        awayscore = _text_of(game, "awayscore")
        played = _text_of(game, "played")
        date = _text_of(game, "date")
        time = _text_of(game, "time")
        if not all([home, away, homescore, awayscore, played, date, time]):
            raise ValueError(EUROLEAGUE_SCHEMA_ERROR)
        if str(played).strip().lower() != "true":
            continue  # not final yet; do not grade
        hs = _to_int(homescore)
        as_s = _to_int(awayscore)
        if hs is None or as_s is None:
            raise ValueError(EUROLEAGUE_SCHEMA_ERROR)
        games.append({
            "home_key": _resolve_euroleague_team(home),
            "away_key": _resolve_euroleague_team(away),
            "home_score": hs,
            "away_score": as_s,
            "start_epoch": _euroleague_start_epoch(date, time),
        })
    return games


def _text_of(game, tag):
    el = game.find(tag)
    return el.text.strip() if el is not None and el.text and el.text.strip() else ""


def _euroleague_start_epoch(date_str, time_str):
    """Feed date+time ('Nov 19, 2026' + '20:45') localised to Europe/Copenhagen
    and converted to a UTC epoch. Returns None if unparseable."""
    try:
        naive = datetime.strptime(
            f"{date_str.strip()} {time_str.strip()}", "%b %d, %Y %H:%M"
        )
        return int(EUROLEAGUE_TZ.localize(naive).timestamp())
    except (ValueError, TypeError):
        return None


def _euroleague_connector(home, away, commence_time):
    """Return the FINAL score for the one specific EuroLeague game on the bet's
    day, or None (stay Pending). The EuroLeague feed has no canceled/postponed
    concept — a game that never turns played=true simply never matches, so the
    bet stays Pending rather than being surfaced as a manual review."""
    bet_epoch = _commence_epoch(commence_time)
    if bet_epoch is None:
        print(f"⚠️ EuroLeague: cannot parse commence_time {commence_time!r} for {home} vs {away}; keeping Pending")
        return None

    games = _fetch_euroleague_results()
    if not games:
        print(f"⚠️ EuroLeague: no results for {home} vs {away} (started {bet_epoch}); keeping Pending")
        return None

    bet_home_key = _resolve_euroleague_team(home)
    bet_away_key = _resolve_euroleague_team(away)

    finals = []
    for g in games:
        if {g["home_key"], g["away_key"]} != {bet_home_key, bet_away_key}:
            continue
        start_epoch = g.get("start_epoch")
        if start_epoch is not None and abs(start_epoch - bet_epoch) > EUROLEAGUE_MATCH_TOLERANCE_HOURS * 3600:
            continue  # outside the ±6h start-time window
        finals.append(g)

    if not finals:
        print(f"🔎 EuroLeague: no finished game for {home} vs {away} (started {bet_epoch}); keeping Pending")
        return None
    if len(finals) > 1:
        print(f"⚠️ EuroLeague: {len(finals)} finished games match {home} vs {away} (started {bet_epoch}); ambiguous, keeping Pending")
        return None

    g = finals[0]
    if g["home_key"] == bet_home_key:
        return {
            "home_team": home, "away_team": away,
            "home_score": g["home_score"], "away_score": g["away_score"],
        }
    return {
        "home_team": home, "away_team": away,
        "home_score": g["away_score"], "away_score": g["home_score"],
    }


# ------------------------------------------------------------------
# Connector dispatch + grading
# ------------------------------------------------------------------

def _connector_get_score(score_source, home, away, commence_time):
    if score_source == "ncaa":
        return _ncaa_connector(home, away, commence_time)
    if score_source == "euroleague":
        return _euroleague_connector(home, away, commence_time)
    return _nba_connector(home, away, commence_time)  # default / "nba"


def grade_bet(bet_row):
    """
    Grade one bet via its league's per-game score connector.

    Returns (status, result_str):
      (None, None)                     -> no finished/ambiguous game; stays Pending
      ('Pending', CANCELED_MARKER)     -> canceled/postponed; manual review
      (<status>, 'Home 100 - 90 Away') -> graded Won/Lost/Void

    The MoneyLine / Spread / Total grading math is unchanged; only the game
    lookup is date-keyed, final-only and ambiguity-safe (ADR-0003).
    """
    league = bet_row.get('league') or 'NBA'
    home_name, away_name = _split_match_name(bet_row.get('match_name', ''))
    commence_time = bet_row.get('commence_time') or bet_row.get('game_starts_at')
    if not home_name or not away_name:
        print(f"⚠️ Cannot parse match_name {bet_row.get('match_name')!r}; keeping Pending")
        return None, None

    score_source = _score_source_for_league(league)
    game = _connector_get_score(score_source, home_name, away_name, commence_time)

    if game is CANCELED_MARKER:
        return 'Pending', CANCELED_MARKER
    if game is None:
        return None, None

    home_score, away_score = game['home_score'], game['away_score']
    result_str = f"{home_name} {home_score} - {away_score} {away_name}"

    # --- unchanged grading math ---
    selection = bet_row['selection']
    market = bet_row['market_type']
    handicap = bet_row['handicap'] or 0.0

    sel_home = normalize_team_name(selection) == normalize_team_name(home_name)
    status = "Pending"

    if market == 'MoneyLine':
        if sel_home:
            status = "Won" if home_score > away_score else "Lost"
        else:
            status = "Won" if away_score > home_score else "Lost"

    elif market == 'Spread':
        sel_score = home_score if sel_home else away_score
        opp_score = away_score if sel_home else home_score
        final_score_adjusted = sel_score + handicap
        if final_score_adjusted > opp_score:
            status = "Won"
        elif final_score_adjusted < opp_score:
            status = "Lost"
        else:
            status = "Void"

    elif market == 'Total':
        total_points = home_score + away_score
        if "Over" in selection:
            status = "Won" if total_points > handicap else "Lost"
        elif "Under" in selection:
            status = "Won" if total_points < handicap else "Lost"
        if total_points == handicap:
            status = "Void"

    return status, result_str



# To run: uvicorn main:app --reload