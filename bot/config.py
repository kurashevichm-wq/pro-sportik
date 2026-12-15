# -*- coding: utf-8 -*-
"""Central configuration for PRO-SPORTIK: paths, leagues, models and thresholds."""
import os
from datetime import timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS_DIR = ROOT / "docs"
DATA_DIR = ROOT / "data"
SNAP_DIR = DATA_DIR / "odds_snapshots"
FACTORS_DIR = DATA_DIR / "factors"
OUT_DIR = ROOT / "output"
RULES_FILE = ROOT / "baza_pravil.md"
OWNER_RULES_FILE = ROOT / "moi_pravila.md.md"
LESSONS_FILE = ROOT / "lessons_hidden.json"
SITE_DATA_FILE = DOCS_DIR / "data.json"
BROKEN_LINE_LOG = DATA_DIR / "broken_line_reported.json"
LEARNING_WEIGHTS_FILE = DATA_DIR / "learning_weights.json"
STATS_CACHE_DIR = DATA_DIR / "stats_cache"
LOGO_CANDIDATES = [ROOT / "logo.jpg.JPG", ROOT / "logo.jpg", DOCS_DIR / "logo.jpg"]

MSK = timezone(timedelta(hours=3))

# ---------------------------------------------------------------------------
# Leagues: (sport_ru, league_ru, espn_path, odds_api_key, news_locale)
# news_locale = (hl, gl, ceid, keyword_set) for Google News RSS in the local language.
# ---------------------------------------------------------------------------
LEAGUES = [
    ("Футбол", "Лига чемпионов", "soccer/uefa.champions", "soccer_uefa_champs_league", ("en-GB", "GB", "GB:en", "en")),
    ("Футбол", "Лига Европы", "soccer/uefa.europa", "soccer_uefa_europa_league", ("en-GB", "GB", "GB:en", "en")),
    ("Футбол", "АПЛ", "soccer/eng.1", "soccer_epl", ("en-GB", "GB", "GB:en", "en")),
    ("Футбол", "Ла Лига", "soccer/esp.1", "soccer_spain_la_liga", ("es", "ES", "ES:es", "es")),
    ("Футбол", "Серия А", "soccer/ita.1", "soccer_italy_serie_a", ("it", "IT", "IT:it", "it")),
    ("Футбол", "Бундеслига", "soccer/ger.1", "soccer_germany_bundesliga", ("de", "DE", "DE:de", "de")),
    ("Футбол", "Лига 1", "soccer/fra.1", "soccer_france_ligue_one", ("fr", "FR", "FR:fr", "fr")),
    ("Хоккей", "НХЛ", "hockey/nhl", "icehockey_nhl", ("en-US", "US", "US:en", "en")),
]

# Off-table factor keywords per language (illness, logistics, money/conflict, rotation, coach exit).
FACTOR_KEYWORDS = {
    "en": '(illness OR virus OR flu OR sickness OR rotation OR "rest players" OR "unpaid wages" OR boycott OR "flight delayed" OR sacked)',
    "de": "(Grippe OR Virus OR Krankheit OR Rotation OR Gehälter OR Boykott OR Flug OR entlassen)",
    "es": "(gripe OR virus OR enfermedad OR rotaciones OR impagos OR boicot OR vuelo OR destituido)",
    "it": "(influenza OR virus OR malattia OR turnover OR stipendi OR sciopero OR volo OR esonerato)",
    "fr": "(grippe OR virus OR maladie OR rotation OR salaires OR boycott OR vol OR limogé)",
}

# Domains treated as official primary sources (single source is enough).
OFFICIAL_DOMAINS = (
    "nhl.com", "premierleague.com", "bundesliga.com", "laliga.com", "legaseriea.it",
    "ligue1.com", "uefa.com", "fifa.com",
)

# ---------------------------------------------------------------------------
# Gemini model chains (verified 15.12.2026 on the owner's free key).
# The client walks the chain and uses the first model that answers without error.
# ---------------------------------------------------------------------------
MODEL_FAST_CHAIN = ["gemini-3-flash-preview", "gemini-3.5-flash-lite", "gemini-flash-lite-latest"]
MODEL_DEEP_CHAIN = ["gemini-3.1-pro-preview", "gemini-3.8-flash", "gemini-3.7-flash", "gemini-3-flash-preview"]
THINKING_BUDGET_FAST = 256
THINKING_BUDGET_DEEP = 8192
GEMINI_TIMEOUT_FAST = 90
GEMINI_TIMEOUT_DEEP = 240

# ---------------------------------------------------------------------------
# Bankroll & pick rules (moi_pravila.md.md has priority).
# ---------------------------------------------------------------------------
STARTING_BANK = 1000
FLAT_STAKE = 20
PICKS_PER_DAY = 2
ODDS_WORKING_MIN = 1.70
ODDS_HARD_MIN = 1.60
ODDS_CANDIDATE_MAX = 2.40
MIN_EXPECTED_VALUE = 1.05  # p_our * odds
MIN_MATH_EDGE_PCT = 2.0    # minimum mathematical edge over Poisson fair odds (%)
PENALIZED_MATH_EDGE_PCT = 6.5  # raised edge threshold for negative-ROI & negative-CLV segments
MIN_BOOKMAKERS = 3
SHORTLIST_SIZE = 8

# ---------------------------------------------------------------------------
# Self-learning & CLV calibration thresholds.
# ---------------------------------------------------------------------------
LEARNING_MIN_SAMPLES = 15       # anti-noise floor before lowering weight (15-20 picks)
LEARNING_PAUSE_SAMPLES = 20     # minimum sample size before temporary pause
LEARNING_PAUSE_ROI_PCT = -12.0  # pause segment if ROI <= -12% and CLV < -1.5%
LEARNING_PAUSE_CLV_PCT = -1.5
LEARNING_PAUSE_DAYS = 7
CLV_WINDOW_MIN_BEFORE = 35      # capture closing odds 2..35 min before kickoff (covers cron jitter)
CLV_WINDOW_MIN_AFTER = 2
CLV_CREDIT_FLOOR = 40           # reserve last 40 credits for morning snapshots

# ---------------------------------------------------------------------------
# The Odds API economy (free plan: 500 credits/month).
# cost per call = regions x markets -> eu x (h2h,totals) = 2 credits per league.
# ---------------------------------------------------------------------------
ODDS_REGION = "eu"
ODDS_MARKETS_FULL = "h2h,totals"
ODDS_MARKETS_ECONOMY = "totals"
MAX_LEAGUES_PER_DAY = 4
LOW_CREDIT_FLOOR = 60  # below this only totals are requested
SNAPSHOT_KEEP_DAYS = 21
LOOKAHEAD_HOURS = 30

# ---------------------------------------------------------------------------
# "Broken line" upset thresholds (section 9).
# ---------------------------------------------------------------------------
FOOTBALL_FAV_LOSS_MAX = 1.45
FOOTBALL_FAV_DROP_POINTS_MAX = 1.25
HOCKEY_FAV_MAX = 1.55
HOCKEY_DOG_MIN = 3.50
BROKEN_LINE_MAX_POSTS = 3
BROKEN_LINE_VERDICTS = ("Чистая дисперсия", "Сломал фактор", "Провал по делу")

# ---------------------------------------------------------------------------
# Weather thresholds for football venues (Open-Meteo, free, no key).
# ---------------------------------------------------------------------------
WEATHER_GUST_KMH = 55
WEATHER_PRECIP_MM_H = 4.0
WEATHER_FROST_C = -8.0

HTTP_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def load_env() -> None:
    env_path = ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, value = line.split("=", 1)
                os.environ.setdefault(key.strip(), value.strip())
