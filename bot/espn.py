# -*- coding: utf-8 -*-
"""Free ESPN public JSON endpoints: news, scoreboards, match stats + team-name matching."""
import re
import unicodedata
from datetime import datetime, timedelta, timezone

import requests

from config import HTTP_UA

BASE = "https://site.api.espn.com/apis/site/v2/sports/{path}/{endpoint}"
STOP_TOKENS = {"fc", "cf", "sc", "ac", "afc", "ssc", "as", "rc", "cd", "ud", "sv", "vfb", "vfl", "tsg", "1", "fk",
               "de", "la", "le", "real", "club", "city", "united", "the", "of", "and", "calcio", "olympique", "stade"}


def _get(path: str, endpoint: str, params=None):
    try:
        resp = requests.get(BASE.format(path=path, endpoint=endpoint), params=params or {},
                            headers={"User-Agent": HTTP_UA}, timeout=15)
        if resp.status_code == 200:
            return resp.json()
    except (requests.RequestException, ValueError):
        return None
    return None


def fetch_news(path: str, limit: int = 8) -> list:
    data = _get(path, "news", {"limit": limit}) or {}
    out = []
    for art in data.get("articles", []):
        headline = (art.get("headline") or "").strip()
        if not headline:
            continue
        urls = [str(im.get("url", "")) for im in art.get("images", []) if str(im.get("url", "")).startswith("http")]
        real_photos = [u for u in urls if "teamlogos" not in u.lower() and "combiner" not in u.lower() and "default" not in u.lower()]
        image = real_photos[0] if real_photos else ""
        out.append({"headline": headline, "description": (art.get("description") or "").strip(),
                    "image": image, "published": art.get("published", "")})
    return out


def _parse_iso(value: str):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def scoreboard(path: str, day=None) -> list:
    """Normalised events for a date (YYYYMMDD) or for the current ESPN window."""
    params = {"dates": day} if day else {}
    data = _get(path, "scoreboard", params) or {}
    events = []
    for ev in data.get("events", []):
        comp = (ev.get("competitions") or [{}])[0]
        teams = comp.get("competitors", [])
        home = next((t for t in teams if t.get("homeAway") == "home"), None)
        away = next((t for t in teams if t.get("homeAway") == "away"), None)
        if not home or not away or not ev.get("date"):
            continue
        status = comp.get("status", {}).get("type", {})
        venue = comp.get("venue", {}) or {}
        address = venue.get("address", {}) or {}

        def score(t):
            try:
                return int(float(t.get("score", 0)))
            except (TypeError, ValueError):
                return None

        def regulation(t):
            lines = t.get("linescores") or []
            vals = []
            for item in lines[:2]:
                try:
                    vals.append(int(float(item.get("value", 0))))
                except (TypeError, ValueError):
                    return None
            return sum(vals) if len(vals) == 2 else None

        events.append({
            "espn_id": ev.get("id"),
            "path": path,
            "start_utc": _parse_iso(ev["date"]),
            "home": home.get("team", {}).get("displayName", ""),
            "away": away.get("team", {}).get("displayName", ""),
            "home_score": score(home),
            "away_score": score(away),
            "home_reg": regulation(home),
            "away_reg": regulation(away),
            "completed": bool(status.get("completed")),
            "status_detail": status.get("shortDetail", "") or status.get("detail", ""),
            "venue_city": address.get("city", ""),
            "venue_country": address.get("country", ""),
            "home_record": ((home.get("records") or [{}])[0]).get("summary", ""),
            "away_record": ((away.get("records") or [{}])[0]).get("summary", ""),
            "home_form": home.get("form", ""),
            "away_form": away.get("form", ""),
        })
    return events


def events_around(path: str, center_utc: datetime, days_back: int = 1, days_fwd: int = 1) -> list:
    seen, out = set(), []
    for delta in range(-days_back, days_fwd + 1):
        day = (center_utc + timedelta(days=delta)).strftime("%Y%m%d")
        for ev in scoreboard(path, day):
            if ev["espn_id"] not in seen:
                seen.add(ev["espn_id"])
                out.append(ev)
    return out


def summary_stats(path: str, espn_id: str) -> dict:
    data = _get(path, "summary", {"event": espn_id}) or {}
    wanted = {"totalShots", "shotsOnTarget", "saves", "redCards", "yellowCards", "possessionPct", "wonCorners",
              "shots", "shotsTotal", "powerPlayGoals", "powerPlayOpportunities", "penaltyMinutes", "hits",
              "blockedShots", "takeaways", "giveaways", "faceoffPercent"}
    out = {}
    for team in (data.get("boxscore") or {}).get("teams", []):
        name = team.get("team", {}).get("displayName", "")
        stats = {s.get("name"): s.get("displayValue") for s in team.get("statistics", []) if s.get("name") in wanted}
        if name:
            out[name] = stats
    return out


def _tokens(name: str) -> set:
    norm = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode().lower()
    return {t for t in re.split(r"[^a-z0-9]+", norm) if len(t) >= 3 and t not in STOP_TOKENS}


def same_team(a: str, b: str) -> bool:
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return a.strip().lower() == b.strip().lower()
    return bool(ta & tb)


def find_event(events: list, home: str, away: str, start_utc: datetime, max_hours: float = 4.0):
    """Matches an Odds API event to an ESPN event: kickoff within max_hours and both teams recognisable."""
    best = None
    for ev in events:
        if abs((ev["start_utc"] - start_utc).total_seconds()) > max_hours * 3600:
            continue
        home_ok, away_ok = same_team(ev["home"], home), same_team(ev["away"], away)
        if home_ok and away_ok:
            return ev
        if home_ok or away_ok:
            best = best or ev
    return best
