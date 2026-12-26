# -*- coding: utf-8 -*-
"""Central configuration for PRO-SPORTIK: paths, dynamic leagues, credit budget, models & thresholds."""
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
LESSONS_ARCHIVE_FILE = ROOT / "lessons_v1_archive.json"
SITE_DATA_FILE = DOCS_DIR / "data.json"
BACKUPS_DIR = DATA_DIR / "backups"
BROKEN_LINE_LOG = DATA_DIR / "broken_line_reported.json"
LEARNING_WEIGHTS_FILE = DATA_DIR / "learning_weights.json"
STATS_CACHE_DIR = DATA_DIR / "stats_cache"
CREDIT_BUDGET_FILE = DATA_DIR / "credit_budget.json"
LEAGUE_ROTATION_FILE = DATA_DIR / "league_rotation.json"
GEMINI_HEALTH_FILE = DATA_DIR / "gemini_health.json"
GEMINI_COOLDOWN_HOURS = 12
LOGO_CANDIDATES = [ROOT / "logo.jpg.JPG", ROOT / "logo.jpg", DOCS_DIR / "logo.jpg"]

MSK = timezone(timedelta(hours=3))

# ---------------------------------------------------------------------------
# Optional enrichment map for The Odds API sport_key -> (ru_title, espn_path_or_None, news_locale, tier)
# tier: "top" or "lower". ANY active soccer_* / icehockey_* league from /v4/sports is supported dynamically
# even if it is NOT listed here!
# ---------------------------------------------------------------------------
LEAGUE_META = {
    # Top Football
    "soccer_uefa_champs_league": ("Лига чемпионов", "soccer/uefa.champions", ("en-GB", "GB", "GB:en", "en"), "top"),
    "soccer_uefa_europa_league": ("Лига Европы", "soccer/uefa.europa", ("en-GB", "GB", "GB:en", "en"), "top"),
    "soccer_uefa_europa_conference_league": ("Лига конференций", "soccer/uefa.europa.conf", ("en-GB", "GB", "GB:en", "en"), "top"),
    "soccer_epl": ("АПЛ", "soccer/eng.1", ("en-GB", "GB", "GB:en", "en"), "top"),
    "soccer_spain_la_liga": ("Ла Лига", "soccer/esp.1", ("es", "ES", "ES:es", "es"), "top"),
    "soccer_italy_serie_a": ("Серия А", "soccer/ita.1", ("it", "IT", "IT:it", "it"), "top"),
    "soccer_germany_bundesliga": ("Бундеслига", "soccer/ger.1", ("de", "DE", "DE:de", "de"), "top"),
    "soccer_france_ligue_one": ("Лига 1", "soccer/fra.1", ("fr", "FR", "FR:fr", "fr"), "top"),
    "soccer_netherlands_eredivisie": ("Эредивизи", "soccer/ned.1", ("en-GB", "GB", "GB:en", "en"), "top"),
    "soccer_portugal_primeira_liga": ("Примейра Португалии", "soccer/por.1", ("en-GB", "GB", "GB:en", "en"), "top"),
    # Lower & Secondary Football
    "soccer_efl_champ": ("Чемпионшип (Англия)", "soccer/eng.2", ("en-GB", "GB", "GB:en", "en"), "lower"),
    "soccer_england_league1": ("Первая лига Англии", "soccer/eng.3", ("en-GB", "GB", "GB:en", "en"), "lower"),
    "soccer_england_league2": ("Вторая лига Англии", "soccer/eng.4", ("en-GB", "GB", "GB:en", "en"), "lower"),
    "soccer_spain_segunda_division": ("Сегунда (Испания)", "soccer/esp.2", ("es", "ES", "ES:es", "es"), "lower"),
    "soccer_italy_serie_b": ("Серия B (Италия)", "soccer/ita.2", ("it", "IT", "IT:it", "it"), "lower"),
    "soccer_germany_bundesliga2": ("2-я Бундеслига", "soccer/ger.2", ("de", "DE", "DE:de", "de"), "lower"),
    "soccer_germany_liga3": ("3-я лига Германии", "soccer/ger.3", ("de", "DE", "DE:de", "de"), "lower"),
    "soccer_france_ligue_two": ("Лига 2 (Франция)", "soccer/fra.2", ("fr", "FR", "FR:fr", "fr"), "lower"),
    "soccer_belgium_first_div": ("Высшая лига Бельгии", "soccer/bel.1", ("fr", "FR", "FR:fr", "fr"), "lower"),
    "soccer_austria_bundesliga": ("Бундеслига Австрии", "soccer/aut.1", ("de", "DE", "DE:de", "de"), "lower"),
    "soccer_switzerland_superleague": ("Суперлига Швейцарии", "soccer/sui.1", ("de", "DE", "DE:de", "de"), "lower"),
    "soccer_turkey_super_league": ("Суперлига Турции", "soccer/tur.1", ("en-GB", "GB", "GB:en", "en"), "lower"),
    "soccer_spl": ("Премьершип Шотландии", "soccer/sco.1", ("en-GB", "GB", "GB:en", "en"), "lower"),
    "soccer_greece_super_league": ("Суперлига Греции", "soccer/gre.1", ("en-GB", "GB", "GB:en", "en"), "lower"),
    "soccer_poland_ekstraklasa": ("Экстракласа Польши", None, ("en-GB", "GB", "GB:en", "en"), "lower"),
    "soccer_denmark_superliga": ("Суперлига Дании", "soccer/den.1", ("en-GB", "GB", "GB:en", "en"), "lower"),
    "soccer_usa_mls": ("МЛС", "soccer/usa.1", ("en-US", "US", "US:en", "en"), "lower"),
    "soccer_mexico_ligamx": ("Лига MX", "soccer/mex.1", ("es", "ES", "ES:es", "es"), "lower"),
    "soccer_argentina_primera_division": ("Примера Аргентины", "soccer/arg.1", ("es", "ES", "ES:es", "es"), "lower"),
    # Top & Lower Hockey
    "icehockey_nhl": ("НХЛ", "hockey/nhl", ("en-US", "US", "US:en", "en"), "top"),
    "icehockey_ahl": ("АХЛ", None, ("en-US", "US", "US:en", "en"), "lower"),
    "icehockey_sweden_hockey_league": ("SHL (Швеция)", None, ("en-GB", "GB", "GB:en", "en"), "lower"),
    "icehockey_sweden_allsvenskan": ("Allsvenskan (Швеция)", None, ("en-GB", "GB", "GB:en", "en"), "lower"),
    "icehockey_liiga": ("Liiga (Финляндия)", None, ("en-GB", "GB", "GB:en", "en"), "lower"),
    "icehockey_mestis": ("Mestis (Финляндия)", None, ("en-GB", "GB", "GB:en", "en"), "lower"),
}

# Hockey leagues whose Odds API totals/spreads/h2h settle INCLUDING OT & shootout.
HOCKEY_INCL_OT_KEYS = {
    "icehockey_nhl",
    "icehockey_ahl",
    "icehockey_pwhl",
    "icehockey_ncaa",
}

# Backward-compatible core list for legacy lookup helpers
LEAGUES = [
    ("Хоккей" if k.startswith("icehockey_") else "Футбол", v[0], v[1] or "", k, v[2])
    for k, v in LEAGUE_META.items()
    if v[1]
]

# Keywords for off-table factors + pre-match starting goalie/injury scan
FACTOR_KEYWORDS = {
    "en": '(illness OR virus OR flu OR "starting goalie" OR injured OR "ruled out" OR rotation OR "unpaid wages" OR boycott OR "flight delayed" OR sacked)',
    "de": "(Grippe OR Virus OR Krankheit OR Verletzung OR Ausfall OR Rotation OR Gehälter OR Boykott OR entlassen)",
    "es": "(gripe OR virus OR lesión OR baja OR rotaciones OR impagos OR boicot OR destituido)",
    "it": "(influenza OR virus OR infortunio OR assente OR turnover OR stipendi OR sciopero OR esonerato)",
    "fr": "(grippe OR virus OR blessure OR forfait OR rotation OR salaires OR boycott OR limogé)",
}

OFFICIAL_DOMAINS = (
    "nhl.com", "premierleague.com", "bundesliga.com", "laliga.com", "legaseriea.it",
    "ligue1.com", "uefa.com", "fifa.com", "dailyfaceoff.com",
)

# ---------------------------------------------------------------------------
# Gemini model chains (verified on owner's free key).
# ---------------------------------------------------------------------------
MODEL_FAST_CHAIN = ["gemini-3-flash-preview", "gemini-3.5-flash-lite", "gemini-flash-lite-latest"]
MODEL_DEEP_CHAIN = ["gemini-3.1-pro-preview", "gemini-3.8-flash", "gemini-3.7-flash", "gemini-3-flash-preview"]
THINKING_BUDGET_FAST = 256
THINKING_BUDGET_DEEP = 8192
GEMINI_TIMEOUT_FAST = 90
GEMINI_TIMEOUT_DEEP = 240

# ---------------------------------------------------------------------------
# Bankroll, strict odds corridor (1.65 - 2.40) & Pinnacle value thresholds.
# ---------------------------------------------------------------------------
STARTING_BANK = 1000
FLAT_STAKE = 20
PICKS_PER_DAY = 2
ODDS_WORKING_MIN = 1.65
ODDS_HARD_MIN = 1.65
ODDS_CANDIDATE_MAX = 2.40
PINNACLE_MIN_EDGE_PCT = 1.5     # base minimum edge vs Pinnacle no-vig (top leagues)
PINNACLE_MIN_EDGE_TOP_PCT = 1.5 # Path A threshold for Tier-1 / top leagues (%)
PINNACLE_MIN_EDGE_LOWER_PCT = 2.5  # Path A threshold for lower leagues (%)
MAX_PINNACLE_EDGE_PCT = 10.0    # hard anomaly cap: > +10% vs sharp Pinnacle -> REJECT
PATH_B_MIN_EWMA_EDGE_PCT = 5.0  # Path B: Pinnacle >= 0% AND independent EWMA >= +5.0%
PATH_B_MAX_EWMA_EDGE_PCT = 12.0 # Path B: upper EWMA anomaly cap
PATH_C_MIN_CLEAN_BOOKS = 5      # Path C: liquid markets without Pinnacle require >= 5 clean books
PATH_C_MIN_EDGE_PCT = 4.5       # Path C: EWMA + no-vig market median min edge (%)
PATH_C_MAX_EDGE_PCT = 12.0      # Path C: upper EWMA + market anomaly cap (%)
FALLBACK_MIN_EDGE_PCT = 4.5     # alias for backward compatibility
MAX_EWMA_EDGE_PCT = 12.0        # hard anomaly cap for EWMA
MAX_EWMA_EDGE_TOP_PCT = 10.0    # hard anomaly cap for EWMA in top leagues
MIN_MATH_EDGE_PCT = 1.5
PENALIZED_MATH_EDGE_PCT = 7.5   # raised threshold for negative-ROI & negative-CLV segments
MIN_EXPECTED_VALUE = 1.015
MIN_BOOKMAKERS = 3
MIN_BOOKS_PER_OUTCOME = 3       # require >= 3 distinct bookmakers when Pinnacle is absent
MIN_CLEAN_SOFT_BOOKS_WITH_PIN = 2  # Path A/B: >= 2 clean soft books + Pinnacle (>= 3 total)
SHORTLIST_SIZE = 8
STAGE2_TOP_EVENTS = 1           # targeted per-event extended markets for max 1 best match/day

# Exclude thin-liquidity betting exchanges, small offshore books (checked against BOTH key & title.lower())
EXCLUDED_EXCHANGES = {
    "betfair_ex_eu", "betfair_ex_uk", "betfair_ex_au", "betfair",
    "matchbook", "smarkets", "betdaq", "sporttrade",
    "betanything", "betanysports", "gtbets", "mybookieag", "mybookie", "lowvig", "betonlineag", "betonline",
}
# Fallback list of EU/Nordic 60-min regulation hockey books (in addition to auto-detection via 3-way h2h / overround < 1.005)
HOCKEY_REG_ONLY_BOOKS = {
    "codere", "codere_it", "betclic", "betclic_fr", "winamax", "winamax_de", "winamax_fr",
    "parionssport", "parionssport_fr", "pmu", "pmu_fr",
    "unibet", "unibet_se", "unibet_nl", "unibet_eu", "leovegas", "leovegas_se",
    "onexbet", "1xbet", "marathonbet", "marathon bet", "coolbet", "tipico", "tipico_de",
    "nordicbet", "betsson",
}
MAX_QUOTE_AGE_HOURS = 6.0

# ---------------------------------------------------------------------------
# The Odds API economy & STRICT dynamic credit budget controller (500/month free).
# ---------------------------------------------------------------------------
ODDS_REGION = "eu"
ODDS_MARKETS_STAGE1 = "h2h,spreads,totals"  # 3 credits per league
ODDS_MARKETS_ECONOMY = "totals"             # 1 credit per league if credits low
MAX_DAILY_CREDITS = 15                      # hard ceiling per day (dynamic budget computes <= 15)
MAX_LEAGUES_PER_DAY = 4                     # 4 dense leagues x 3 cr = 12 cr + up to 2-3 cr Stage 2 / CLV
DENSE_LEAGUE_MIN_MATCHES = 4                # prioritize leagues with >= 4 matches in sliding window
SACRED_CREDIT_RESERVE = 30                  # untouched reserve for CLV & /scores settlement ONLY
LOW_CREDIT_FLOOR = 30                       # alias for backward compatibility
DISCOVERY_TARGET_ACTIVE_LEAGUES = 6         # stop 0-credit /events scan once 6 active leagues found
DISCOVERY_THROTTLE_SEC = 0.8                # delay between /events requests
ODDS_THROTTLE_SEC = 1.0                     # delay before every paid/standard Odds API request
STAGE1_WARMUP_SLEEP_SEC = 3.0               # pause between Discovery and Stage 1
EURO_HOCKEY_MAX_SPREAD_PCT = 12.0           # reject European hockey totals/spreads if books diverge > 12%
SNAPSHOT_KEEP_DAYS = 21
WINDOW_MIN_HOURS = 1.5                      # sliding UTC window start (skip matches starting < 1.5h)
WINDOW_MAX_HOURS = 26.0                     # sliding UTC window end (captures evening EU + night NHL/AHL)
LOOKAHEAD_HOURS = 26.0
STALE_PENDING_HOURS = 96.0                  # flag PENDING as needs_review after 96h if unresolved
BACKUP_KEEP_FILES = 7

# ---------------------------------------------------------------------------
# Self-learning & CLV calibration thresholds.
# ---------------------------------------------------------------------------
LEARNING_MIN_SAMPLES = 15
LEARNING_PAUSE_SAMPLES = 20
LEARNING_PAUSE_ROI_PCT = -12.0
LEARNING_PAUSE_CLV_PCT = -1.5
LEARNING_PAUSE_DAYS = 7
CLV_WINDOW_MIN_BEFORE = 35
CLV_WINDOW_MIN_AFTER = 2
CLV_CREDIT_FLOOR = 40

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
