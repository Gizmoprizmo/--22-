import os
import json
import time
import hashlib
import logging
import sqlite3
import random
import re
from urllib.parse import urlparse, parse_qs, unquote, quote
from typing import Optional, List
from collections import deque

import requests
from fastapi import FastAPI, HTTPException, Request, File, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from bs4 import BeautifulSoup

# configure logging
logging.basicConfig(filename='requests.log', level=logging.INFO,
                    format='%(asctime)s %(levelname)s %(message)s')

app = FastAPI(title="1688 Parser")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://www.1688.com",
        "https://1688.com",
        "https://*.app.github.dev",
        "http://localhost",
        "http://localhost:8001",
    ],
    allow_origin_regex=r"https://.*\.app\.github\.dev",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/static", StaticFiles(directory="static"), name="static")


@app.middleware("http")
async def api_fail_safe_json(request: Request, call_next):
    try:
        return await call_next(request)
    except Exception as e:
        logging.exception(f"unhandled request error: {request.method} {request.url.path}: {e}")
        if request.url.path.startswith('/api/'):
            return JSONResponse(
                status_code=200,
                content={
                    'ok': False,
                    'items': [],
                    'error': 'internal_server_error_retrying',
                },
            )
        raise

# Jinja2 template support
templates = Jinja2Templates(directory="templates")

STORAGE_STATE = "state.json"
APP_KEY = "12574478"
COOKIE_IMPORT_BACKUP = "/tmp/cookie_import.json"


def _apply_startup_defaults() -> None:
    """Apply default tuning before global constants are initialized.

    Important: these defaults must be set early because most runtime constants
    are computed at import time from os.getenv(...).
    """
    turbo = os.environ.get('PARSER_TURBO', '1') != '0'
    if not turbo:
        return

    # Balanced fast profile: faster than baseline, but avoids aggressive OOM-prone values.
    os.environ.setdefault('CATALOG_AUTOBUILD_INTERVAL_SEC', '1')
    os.environ.setdefault('CATALOG_AUTOBUILD_BATCH_STEPS', '48')
    os.environ.setdefault('CATALOG_WORKER_COUNT', '20')
    os.environ.setdefault('CATALOG_SOURCE_PICK_COUNT', '5')
    os.environ.setdefault('CATALOG_EXHAUSTIVE_PAGES_PER_STEP', '40')
    os.environ.setdefault('CATALOG_EXHAUSTIVE_MAX_PAGE', '1400')
    os.environ.setdefault('CATALOG_EXPAND_MAX_PAGE', '1000')
    os.environ.setdefault('CATALOG_MANUAL_REFRESH_PASSES', '1')
    os.environ.setdefault('CATALOG_MANUAL_REFRESH_BATCH_STEPS', '1')
    os.environ.setdefault('CATALOG_MANUAL_REFRESH_EXHAUSTIVE_PAGES', '1')
    os.environ.setdefault('CATALOG_MANUAL_REFRESH_AVAILABILITY_CHECK_LIMIT', '12')
    os.environ.setdefault('CATALOG_MANUAL_REFRESH_OFFER_TIMEOUT_SEC', '2')

    # idscan mode: quality (careful) or aggressive (fast growth, may have stubs)
    os.environ.setdefault('CATALOG_IDSCAN_MODE', 'aggressive')
    mode = os.environ.get('CATALOG_IDSCAN_MODE', 'aggressive').strip().lower()
    if mode not in ('quality', 'aggressive'):
        mode = 'aggressive'

    # Keep idscan enabled but lightweight to increase discovery without memory spikes.
    os.environ.setdefault('CATALOG_IDSCAN_ENABLED', '1')
    os.environ.setdefault('CATALOG_IDSCAN_WORKERS', '5')
    os.environ.setdefault('CATALOG_IDSCAN_BATCH', '480')
    os.environ.setdefault('CATALOG_IDSCAN_SLEEP_SEC', '0.18')
    
    # Mode-dependent parameters: aggressive prioritizes growth, quality prioritizes validation
    if mode == 'quality':
        os.environ.setdefault('CATALOG_IDSCAN_JINA_TIMEOUT_SEC', '2.0')
        os.environ.setdefault('CATALOG_IDSCAN_MTOP_FALLBACK_LIMIT_PER_CYCLE', '4')
        os.environ.setdefault('CATALOG_IDSCAN_ADAPTIVE_FAST_INDEX_ON_STALL', '0')
        os.environ.setdefault('CATALOG_IDSCAN_ADAPTIVE_FAST_INDEX_MIN_TESTED', '24')
    else:  # aggressive mode
        os.environ.setdefault('CATALOG_IDSCAN_JINA_TIMEOUT_SEC', '1.2')
        os.environ.setdefault('CATALOG_IDSCAN_MTOP_FALLBACK_LIMIT_PER_CYCLE', '0')
        os.environ.setdefault('CATALOG_IDSCAN_ADAPTIVE_FAST_INDEX_ON_STALL', '1')
        os.environ.setdefault('CATALOG_IDSCAN_ADAPTIVE_FAST_INDEX_MIN_TESTED', '12')
    
    os.environ.setdefault('CATALOG_IDSCAN_MTOP_TIMEOUT_SEC', '1.5')
    os.environ.setdefault('CATALOG_MANUAL_REFRESH_MAX_SEC', '35')
    os.environ.setdefault('AUTH_MTOP_TIMEOUT_SEC', '6')
    os.environ.setdefault('CATALOG_FAST_INDEX_ENABLED', '0')

    os.environ.setdefault('CATALOG_HARD_TARGET_ITEMS', '0')
    os.environ.setdefault('CATALOG_MAX_RUNTIME_SEC', '0')
    os.environ.setdefault('JINA_PRICE_FILL_WORKERS', '8')
    os.environ.setdefault('JINA_PRICE_FILL_BATCH', '200')
    os.environ.setdefault('REQUEST_THROTTLE_SEC', '0.0')
    os.environ.setdefault('OFFER_PRICE_SEED_INTERVAL_SEC', '1')
    os.environ.setdefault('AUTO_PROXY_ENABLED', '0')
    os.environ.setdefault('AUTO_PROXY_MAX_TRIES', '4')
    os.environ.setdefault('PARSE_SYNC_ENRICH_CATALOG', '0')
    os.environ.setdefault('PARSE_SYNC_ENRICH_SEARCH', '1')
    os.environ.setdefault('SQLITE_BUSY_TIMEOUT_MS', '120000')
    os.environ.setdefault('SQLITE_CACHE_KB', '65536')
    os.environ.setdefault('SQLITE_JOURNAL_MODE', 'WAL')
    os.environ.setdefault('SQLITE_SYNCHRONOUS', 'OFF')
    os.environ.setdefault('SQLITE_TEMP_STORE', 'MEMORY')


_apply_startup_defaults()

# load cookies from state.json

def _load_cookies_from_file(path: str = STORAGE_STATE):
    """Load cookies dict from state.json but only if it looks like a real session.

    The UI and parser previously treated *any* non-empty cookie dict as a valid
    session.  That meant that after running the helper in a headless container we
    ended up with two meaningless cookies (arms_uid, sca) and the front-end
    stopped showing the dummy placeholder even though the MTOP APIs still
    returned empty lists.  The result: "пустая страница" with no products.

    To keep the UI working we now require at least one of the typical 1688
    session cookies (``_m_h5_tk`` or ``tfstk``) before accepting the file.
    Otherwise the file is ignored and callers will fall back to the dummy item.
    """
    try:
        with open(path, 'r', encoding='utf-8') as f:
            data = json.load(f)
        cookies = {c['name']: c['value'] for c in data.get('cookies', [])}
        # minimal sanity check: session cookies used by MTOP
        if not any(k in cookies for k in ('_m_h5_tk', 'tfstk')):
            logging.warning("state.json contains cookies but no session tokens; ignoring")
            return {}
        mtk = cookies.get('_m_h5_tk', '')
        tfstk = cookies.get('tfstk', '')
        if mtk and (len(mtk) < 20 or '_' not in mtk):
            logging.warning("state.json _m_h5_tk looks invalid; ignoring")
            return {}
        if tfstk and len(tfstk) < 20:
            logging.warning("state.json tfstk looks invalid; ignoring")
            return {}
        return cookies
    except FileNotFoundError:
        return {}
    except Exception as e:
        logging.error(f"failed to load cookies: {e}")
        return {}

_fallback_cookies = _load_cookies_from_file()


def _maybe_restore_cookies_from_backup() -> None:
    """Best-effort restore for imported cookies after process restart."""
    global _fallback_cookies
    if _fallback_cookies:
        return
    if not os.path.exists(COOKIE_IMPORT_BACKUP):
        return
    try:
        with open(COOKIE_IMPORT_BACKUP, 'r', encoding='utf-8') as f:
            raw = json.load(f)

        restored = {}
        if isinstance(raw, dict) and isinstance(raw.get('cookieHeader'), str):
            parts = [p.strip() for p in raw['cookieHeader'].split(';') if p.strip()]
            for part in parts:
                if '=' not in part:
                    continue
                k, v = part.split('=', 1)
                k = k.strip()
                if k:
                    restored[k] = v.strip()
        elif isinstance(raw, dict) and isinstance(raw.get('cookies'), list):
            for c in raw.get('cookies', []):
                if isinstance(c, dict) and c.get('name'):
                    restored[c['name']] = str(c.get('value', ''))

        if not restored:
            return
        if not (restored.get('_m_h5_tk') or restored.get('tfstk')):
            return

        payload = {
            'cookies': [
                {
                    'name': k,
                    'value': v,
                    'domain': '.1688.com',
                    'path': '/',
                }
                for k, v in restored.items()
            ]
        }
        with open(STORAGE_STATE, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        _fallback_cookies = _load_cookies_from_file()
        logging.info(f"restored cookies from backup: {len(_fallback_cookies)}")
    except Exception as e:
        logging.warning(f"failed to restore cookies from backup: {e}")


_maybe_restore_cookies_from_backup()

HOT_KEYWORDS_DEFAULT = [
    "Игрушка",
    "Одежда",
    "Электроника",
    "Дом и сад",
    "Автотовары",
    "Красота",
    "Инструменты",
    "Спорт",
    "Сумки и чемоданы",
    "Обувь",
    "Косметика",
    "Телефон",
    "Наушники",
    "Кабель",
    "Лампа",
    "Посуда",
    "Рюкзак",
    "Чехол",
    "Power Bank",
    "Блендер",
    "Клавиатура",
    "Мышь",
    "Куртка",
    "Джинсы",
    "Платье",
    "Кроссовки",
    "Сандалии",
    "Коврик",
    "Подушка",
    "Шкаф",
    "Стол",
    "Стул",
    "Автолампа",
    "Зарядка",
    "Фитнес",
    "Велотовары",
    "宠物用品",
    "手机壳",
    "蓝牙耳机",
    "女装",
    "男装",
    "童装",
    "家居",
    "灯具",
    "五金",
    "汽车用品",
    "办公用品",
    "美妆",
    "运动",
]

CATEGORY_KEYWORDS = {
    "all": [
        "Игрушка", "Одежда", "Обувь", "Электроника", "Дом и сад",
        "Автотовары", "Красота", "Спорт", "Детские товары", "Сумки",
        "Офис", "Инструменты", "Освещение", "Текстиль",
    ],
    "fashion": ["Одежда", "Обувь", "Сумки", "Аксессуары", "Текстиль"],
    "electronics": ["Электроника", "Гаджеты", "USB", "Светодиоды", "Платы"],
    "home": ["Дом и сад", "Кухня", "Мебель", "Декор", "Хранение"],
    "kids": ["Детские товары", "Игрушка", "Школа", "Коляска", "Пеленки"],
    "beauty": ["Красота", "Косметика", "Уход за кожей", "Уход за волосами", "Парфюмерия"],
    "auto": ["Автотовары", "Автоаксессуары", "Автозапчасти", "Тюнинг", "Автоинструмент"],
    "office": ["Офис", "Канцелярия", "Органайзер", "Печать", "Школьные принадлежности"],
    "tools": ["Инструменты", "Электроинструмент", "Крепеж", "Садовый инструмент", "Измерительный инструмент"],
}

GUEST_CHANNELS = [
    ("mtop.cbu.pc.home.midcontrol.listDoorsV2", "1.0"),
    ("mtop.cbu.pc.home.midcontrol.listDoors", "1.0"),
]

LIST_DOORS_VARIANTS = [
    {},
    {'page': 1}, {'page': 2}, {'page': 3},
    {'pageNo': 1}, {'pageNo': 2}, {'pageNo': 3},
    {'scene': 'pc_home'}, {'scene': 'home'}, {'scene': 'search'},
    {'channel': 'all'}, {'channel': 'hot'}, {'channel': 'recommend'},
    {'tab': 'all'}, {'tab': 'hot'}, {'tab': 'recommend'},
    {'bizCode': 'yjdf'}, {'bizCode': 'kjzg'}, {'bizCode': 'yxhy'},
]

# dummy fallback when cookies are absent
DUMMY_ITEM = {
    'offerId': '000000000000',
    'title': 'Заглушка товара',
    'imageUrl': 'https://via.placeholder.com/150?text=Demo',
    'price': '0.00',
}

# helpers for sign and MTOP


# simple in-process crawler daemon
import threading
import uuid

_state_refresh_lock = threading.Lock()
_catalog_pool_lock = threading.Lock()
_catalog_pool: List[dict] = []
_catalog_pool_updated_at = 0.0
_catalog_pool_building = False
_catalog_expand_lock = threading.Lock()

CATALOG_POOL_TARGET = 5000
CATALOG_POOL_TTL_SEC = 15 * 60
CATALOG_POOL_MIN_READY = 2000
CATALOG_PAGE_SIZE = max(80, int(os.getenv("CATALOG_PAGE_SIZE", "240")))
CATALOG_MIN_VISIBLE_ITEMS = max(100, int(os.getenv("CATALOG_MIN_VISIBLE_ITEMS", "120")))
CATALOG_SYNC_FILL_PAGES = max(1, int(os.getenv("CATALOG_SYNC_FILL_PAGES", "16")))
CATALOG_POOL_FILE = "catalog_pool.json"
CATALOG_DB_FILE = "catalog.db"
CATALOG_DB_RO_FILE = os.getenv("CATALOG_DB_RO_FILE", "catalog_ro.db")
CATALOG_BUILD_STUCK_SEC = 120
CATALOG_TARGET_SOFT = max(50000, int(os.getenv("CATALOG_TARGET_SOFT", "1200000")))
CATALOG_AUTOBUILD_INTERVAL_SEC = max(1, int(os.getenv("CATALOG_AUTOBUILD_INTERVAL_SEC", "1")))
CATALOG_AUTOBUILD_BATCH_STEPS = max(4, int(os.getenv("CATALOG_AUTOBUILD_BATCH_STEPS", "48")))
CATALOG_EXPAND_MAX_PAGE = max(80, int(os.getenv("CATALOG_EXPAND_MAX_PAGE", "800")))
CATALOG_WORKER_COUNT = max(1, int(os.getenv("CATALOG_WORKER_COUNT", "20")))
CATALOG_SOURCE_PICK_COUNT = max(1, int(os.getenv("CATALOG_SOURCE_PICK_COUNT", "5")))
CATALOG_EXHAUSTIVE_MAX_PAGE = max(80, int(os.getenv("CATALOG_EXHAUSTIVE_MAX_PAGE", "1200")))
CATALOG_EXHAUSTIVE_PAGES_PER_STEP = max(1, int(os.getenv("CATALOG_EXHAUSTIVE_PAGES_PER_STEP", "40")))
CATALOG_MANUAL_REFRESH_PASSES = max(1, int(os.getenv("CATALOG_MANUAL_REFRESH_PASSES", "1")))
CATALOG_MANUAL_REFRESH_BATCH_STEPS = max(1, int(os.getenv("CATALOG_MANUAL_REFRESH_BATCH_STEPS", "1")))
CATALOG_MANUAL_REFRESH_EXHAUSTIVE_PAGES = max(1, int(os.getenv("CATALOG_MANUAL_REFRESH_EXHAUSTIVE_PAGES", "1")))
CATALOG_MANUAL_REFRESH_AVAILABILITY_CHECK_LIMIT = max(0, int(os.getenv("CATALOG_MANUAL_REFRESH_AVAILABILITY_CHECK_LIMIT", "12")))
CATALOG_MANUAL_REFRESH_OFFER_TIMEOUT_SEC = max(2, int(os.getenv("CATALOG_MANUAL_REFRESH_OFFER_TIMEOUT_SEC", "2")))
CATALOG_PROXY_FAIL_COOLDOWN_SEC = max(20, int(os.getenv("CATALOG_PROXY_FAIL_COOLDOWN_SEC", "180")))
CATALOG_PROXY_MAX_FAILS = max(2, int(os.getenv("CATALOG_PROXY_MAX_FAILS", "4")))
CATALOG_CURSOR_FILE = os.getenv("CATALOG_CURSOR_FILE", "catalog_cursor.json")
CATALOG_RO_SNAPSHOT_ENABLED = os.getenv("CATALOG_RO_SNAPSHOT_ENABLED", "1") != "0"
CATALOG_RO_SNAPSHOT_INTERVAL_SEC = max(0.2, float(os.getenv("CATALOG_RO_SNAPSHOT_INTERVAL_SEC", "0.6")))
CATALOG_READ_PRIORITY_WINDOW_SEC = max(0.2, float(os.getenv("CATALOG_READ_PRIORITY_WINDOW_SEC", "2.2")))

_catalog_proxy_pool: List[str] = [
    p.strip() for p in os.getenv("CATALOG_PROXY_POOL", "").split(",") if p.strip()
]
_catalog_profile_pool: List[dict] = [
    {
        "name": "chrome_win",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36",
        "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    },
    {
        "name": "chrome_linux",
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9,ru;q=0.6",
    },
    {
        "name": "safari_mac",
        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 13_6_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
        "Accept-Language": "en-US,en;q=0.9",
    },
    {
        "name": "mobile_android",
        "User-Agent": "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.6478.71 Mobile Safari/537.36",
        "Accept-Language": "en-US,en;q=0.9,ru;q=0.5",
    },
]
_catalog_scheduler_state = {
    "guest_scan": {"runs": 0, "added": 0, "score": 1.0},
    "keyword_scan": {"runs": 0, "added": 0, "score": 1.5},
    "category_scan": {"runs": 0, "added": 0, "score": 1.1},
    "variant_sweep": {"runs": 0, "added": 0, "score": 1.0},
    "exhaustive_scan": {"runs": 0, "added": 0, "score": 3.0},
}
_catalog_worker_stats = {}
_catalog_proxy_state = {}
_jina_rate_limit_state = {"blocked_until": 0.0, "hit_count": 0}

_catalog_pool_build_started_at = 0.0
_catalog_expand_page_cursor = 1
_catalog_expand_category_cursor = 0
_catalog_expand_keyword_cursor = 0
_catalog_exhaustive_page_cursor = 1
_catalog_exhaustive_keyword_cursor = 0
_catalog_cursor_last_saved_at = 0.0
_catalog_autobuild_started = False
_catalog_manual_refresh_running = False
_catalog_manual_refresh_last_result = {
    'startedAt': None,
    'finishedAt': None,
    'added': 0,
    'removed': 0,
    'checked': 0,
    'error': None,
}

CATALOG_MIN_GOAL = max(100000, int(os.getenv("CATALOG_MIN_GOAL", "100000")))
CATALOG_HARD_TARGET_ITEMS = max(0, int(os.getenv("CATALOG_HARD_TARGET_ITEMS", "0")))
CATALOG_MAX_RUNTIME_SEC = max(0, int(os.getenv("CATALOG_MAX_RUNTIME_SEC", "0")))
CATALOG_IDSCAN_MODE = os.getenv("CATALOG_IDSCAN_MODE", "aggressive").strip().lower()
if CATALOG_IDSCAN_MODE not in ('quality', 'aggressive'):
    CATALOG_IDSCAN_MODE = 'aggressive'
CATALOG_IDSCAN_ENABLED = os.getenv("CATALOG_IDSCAN_ENABLED", "0") != "0"
CATALOG_FAST_INDEX_ENABLED = os.getenv("CATALOG_FAST_INDEX_ENABLED", "0") != "0"
CATALOG_IDSCAN_WORKERS = max(1, int(os.getenv("CATALOG_IDSCAN_WORKERS", "5")))
CATALOG_IDSCAN_BATCH = max(40, int(os.getenv("CATALOG_IDSCAN_BATCH", "480")))
CATALOG_IDSCAN_SLEEP_SEC = max(0.0, float(os.getenv("CATALOG_IDSCAN_SLEEP_SEC", "0.2")))
CATALOG_IDSCAN_JINA_TIMEOUT_SEC = max(1.0, float(os.getenv("CATALOG_IDSCAN_JINA_TIMEOUT_SEC", "1.2")))
CATALOG_IDSCAN_MTOP_FALLBACK_LIMIT_PER_CYCLE = max(0, int(os.getenv("CATALOG_IDSCAN_MTOP_FALLBACK_LIMIT_PER_CYCLE", "0")))
CATALOG_IDSCAN_MTOP_TIMEOUT_SEC = max(1.0, float(os.getenv("CATALOG_IDSCAN_MTOP_TIMEOUT_SEC", "1.5")))
CATALOG_IDSCAN_ADAPTIVE_FAST_INDEX_ON_STALL = os.getenv("CATALOG_IDSCAN_ADAPTIVE_FAST_INDEX_ON_STALL", "1") != "0"
CATALOG_IDSCAN_ADAPTIVE_FAST_INDEX_MIN_TESTED = max(4, int(os.getenv("CATALOG_IDSCAN_ADAPTIVE_FAST_INDEX_MIN_TESTED", "12")))

_catalog_idscan_started = False
_catalog_idscan_stats = {
    'lastRunAt': 0,
    'tested': 0,
    'accepted': 0,
    'lastAdded': 0,
    'lastMtopFallbackUsed': 0,
}
_catalog_growth_lock = threading.Lock()
_catalog_growth_samples = deque(maxlen=180)
_stub_repair_lock = threading.Lock()
_stub_repair_stats = {
    'lastRunAt': 0,
    'lastSuccessAt': 0,
    'lastErrorAt': 0,
    'lastWorkerId': None,
    'lastBatchSize': 0,
    'processed': 0,
    'repaired': 0,
    'errors': 0,
}
_catalog_boost_jobs = {}
_catalog_boost_lock = threading.Lock()
_catalog_autobuild_started_at = 0.0

# Mode history and statistics
_mode_history = deque(maxlen=256)  # History of mode switches with metrics
_mode_history_lock = threading.Lock()
_mode_statistics = {
    'aggressive': {
        'switches': 0,
        'totalTimeSeconds': 0.0,
        'itemsProcessed': 0,
        'itemsWithStubs': 0,
        'itemsRepaired': 0,
        'errors': 0,
        'avgThroughputPerMin': 0.0,
        'startedAt': None,
        'endedAt': None,
    },
    'quality': {
        'switches': 0,
        'totalTimeSeconds': 0.0,
        'itemsProcessed': 0,
        'itemsWithStubs': 0,
        'itemsRepaired': 0,
        'errors': 0,
        'avgThroughputPerMin': 0.0,
        'startedAt': None,
        'endedAt': None,
    }
}
_mode_statistics_lock = threading.Lock()
_mode_switch_time = 0.0

# Mode scheduler (time-based automatic switching)
_mode_schedule = {
    'enabled': False,  # Enable schedule
    'rules': [
        # Example: {'hourFrom': 0, 'hourTo': 8, 'mode': 'quality'},  # Night: quality
        # Example: {'hourFrom': 8, 'hourTo': 20, 'mode': 'aggressive'},  # Day: aggressive
        # Example: {'hourFrom': 20, 'hourTo': 24, 'mode': 'quality'},  # Evening: quality
    ]
}
_mode_schedule_lock = threading.Lock()
_mode_scheduler_last_check = 0.0

# Custom parameters override (user can adjust timeouts, fallback limits, etc.)
_custom_params = {
    'jina_timeout_sec': None,  # Override Jina timeout (None = use mode default)
    'mtop_fallback_per_cycle': None,  # Override MTOP fallback
    'min_tested_threshold': None,  # Override min tested before stub
}
_custom_params_lock = threading.Lock()

_offer_enrich_cache = {}
_offer_enrich_lock = threading.Lock()
_offer_enrich_queue = deque()
_offer_enrich_seen = set()
_offer_enrich_worker_started = False
_offer_playwright_lock = threading.Lock()
_offer_playwright_last_run_at = 0.0
_offer_price_retry_lock = threading.Lock()
_offer_price_retry_state = {}
_offer_price_retry_worker_started = False
_offer_price_seed_last_at = 0.0

# Cache for count operations to avoid scanning DB on every request
_db_count_cache = {'total': 0, 'priced': 0, 'cached_at': 0}
_db_count_cache_ttl = 300  # seconds
_db_count_cache_lock = threading.Lock()
_db_catalog_page_cache = {'items': [], 'cached_at': 0}
_db_catalog_page_cache_lock = threading.Lock()
_db_catalog_page_cache_ttl = max(10, int(os.getenv("CATALOG_FAST_CACHE_TTL_SEC", "45")))
_db_catalog_page_cache_refreshing = False
CATALOG_FAST_PAGE_MAX_ROWS = max(500, int(os.getenv("CATALOG_FAST_PAGE_MAX_ROWS", "5000")))
_catalog_ro_snapshot_lock = threading.Lock()
_catalog_ro_snapshot_ready = False
_catalog_ro_snapshot_last_at = 0.0
_catalog_ro_snapshot_last_error = None
_catalog_ro_snapshot_worker_started = False
_catalog_hot_read_until = 0.0
_catalog_read_events = deque(maxlen=128)
_jina_price_fill_worker_started = False

JINA_PRICE_FILL_ENABLED = os.getenv("JINA_PRICE_FILL_ENABLED", "1") != "0"
JINA_PRICE_FILL_WORKERS = max(1, int(os.getenv("JINA_PRICE_FILL_WORKERS", "4")))
JINA_PRICE_FILL_BATCH = max(20, int(os.getenv("JINA_PRICE_FILL_BATCH", "120")))

# ── Frontier crawl platform ───────────────────────────────────────────────────
FRONTIER_WORKERS = max(0, int(os.getenv("FRONTIER_WORKERS", "8")))
FRONTIER_TASK_MAX_ATTEMPTS = max(3, int(os.getenv("FRONTIER_TASK_MAX_ATTEMPTS", "5")))
# Deep rescan delay (pages 11+): 2 days
FRONTIER_RESCAN_DELAY_SEC  = max(300, int(os.getenv("FRONTIER_RESCAN_DELAY_SEC",  str(86400 * 2))))
# Tiered rescan delays – hottest pages rechecked often so new listings appear fast
FRONTIER_RESCAN_PAGE1_SEC  = int(os.getenv("FRONTIER_RESCAN_PAGE1_SEC",  "300"))   # 5 min
FRONTIER_RESCAN_PAGE3_SEC  = int(os.getenv("FRONTIER_RESCAN_PAGE3_SEC",  "1800"))  # 30 min
FRONTIER_RESCAN_PAGE10_SEC = int(os.getenv("FRONTIER_RESCAN_PAGE10_SEC", "10800")) # 3 h
# Workers 0..(FRONTIER_FLASH_WORKERS-1) are dedicated to page-1 tasks only
FRONTIER_FLASH_WORKERS = max(0, int(os.getenv("FRONTIER_FLASH_WORKERS", "2")))
# Jina rate-limit guard: minimum seconds between jina calls per worker
FRONTIER_JINA_MIN_INTERVAL_SEC = max(1.0, float(os.getenv("FRONTIER_JINA_MIN_INTERVAL_SEC", "3.0")))
_frontier_seeded = False
_frontier_seed_lock = threading.Lock()
_frontier_worker_started = False

OFFER_PRICE_RETRY_BASE_SEC = 3
OFFER_PRICE_RETRY_MAX_SEC = 90
OFFER_PRICE_RETRY_MAX_ATTEMPTS = 240
OFFER_PRICE_SEED_INTERVAL_SEC = max(1, int(os.getenv("OFFER_PRICE_SEED_INTERVAL_SEC", "1")))
REQUEST_THROTTLE_SEC = max(0.0, float(os.getenv("REQUEST_THROTTLE_SEC", "0.0")))
GUEST_MTOP_TIMEOUT_SEC = max(4, int(os.getenv("GUEST_MTOP_TIMEOUT_SEC", "6")))
AUTH_MTOP_TIMEOUT_SEC = max(4, int(os.getenv("AUTH_MTOP_TIMEOUT_SEC", "6")))
CATALOG_MANUAL_REFRESH_MAX_SEC = max(8, int(os.getenv("CATALOG_MANUAL_REFRESH_MAX_SEC", "35")))
SQLITE_BUSY_TIMEOUT_MS = max(1000, int(os.getenv("SQLITE_BUSY_TIMEOUT_MS", "60000")))
SQLITE_CACHE_KB = max(4096, int(os.getenv("SQLITE_CACHE_KB", "32768")))
SQLITE_JOURNAL_MODE = (os.getenv("SQLITE_JOURNAL_MODE", "WAL") or "WAL").upper()
SQLITE_SYNCHRONOUS = (os.getenv("SQLITE_SYNCHRONOUS", "NORMAL") or "NORMAL").upper()
SQLITE_TEMP_STORE = (os.getenv("SQLITE_TEMP_STORE", "MEMORY") or "MEMORY").upper()
PARSE_SYNC_ENRICH_CATALOG = max(0, int(os.getenv("PARSE_SYNC_ENRICH_CATALOG", "0")))
PARSE_SYNC_ENRICH_SEARCH = max(0, int(os.getenv("PARSE_SYNC_ENRICH_SEARCH", "2")))
_session_auto_try_lock = threading.Lock()
_session_auto_try_last_at = 0.0
_session_auto_try_interval_sec = 90.0

PLAYWRIGHT_ENABLED = os.getenv("ENABLE_PLAYWRIGHT", "1") != "0"
SYNC_PLAYWRIGHT_ENRICH = os.getenv("ENABLE_SYNC_PLAYWRIGHT_ENRICH", "0") == "1"
PLAYWRIGHT_FAILURE_COOLDOWN_SEC = max(30, int(os.getenv("PLAYWRIGHT_FAILURE_COOLDOWN_SEC", "600")))
_playwright_disabled_until = 0.0
_playwright_failure_count = 0

AUTO_PROXY_ENABLED = os.getenv("AUTO_PROXY_ENABLED", "0") != "0"
AUTO_PROXY_REFRESH_SEC = max(45, int(os.getenv("AUTO_PROXY_REFRESH_SEC", "180")))
AUTO_PROXY_MAX_TRIES = max(3, int(os.getenv("AUTO_PROXY_MAX_TRIES", "8")))
AUTO_PROXY_POOL_LIMIT = max(20, int(os.getenv("AUTO_PROXY_POOL_LIMIT", "200")))
AUTO_PROXY_SOURCES = [
    "https://api.proxyscrape.com/v2/?request=getproxies&protocol=http&timeout=3500&country=all&ssl=all&anonymity=all",
    "https://api.proxyscrape.com/v2/?request=getproxies&protocol=socks5&timeout=3500&country=all",
]

_auto_proxy_lock = threading.Lock()
_auto_proxy_pool: List[str] = []
_auto_proxy_index = 0
_auto_proxy_last_refresh_at = 0.0
_auto_proxy_worker_started = False


def _extract_proxies_from_text(raw: str) -> List[str]:
    out: List[str] = []
    for ln in (raw or '').splitlines():
        v = ln.strip()
        if not v:
            continue
        if re.match(r'^[a-zA-Z]+://', v):
            out.append(v)
            continue
        if re.match(r'^\d+\.\d+\.\d+\.\d+:\d+$', v):
            out.append(f'http://{v}')
            continue
    # preserve order while deduping
    return list(dict.fromkeys(out))


def _refresh_auto_proxy_pool(force: bool = False) -> int:
    global _auto_proxy_last_refresh_at, _auto_proxy_pool, _auto_proxy_index
    if not AUTO_PROXY_ENABLED:
        return 0
    now = time.time()
    if (not force) and (now - _auto_proxy_last_refresh_at) < AUTO_PROXY_REFRESH_SEC:
        with _auto_proxy_lock:
            return len(_auto_proxy_pool)

    collected: List[str] = []
    for src in AUTO_PROXY_SOURCES:
        try:
            txt = requests.get(src, timeout=18, headers={'User-Agent': 'Mozilla/5.0'}).text
            collected.extend(_extract_proxies_from_text(txt))
        except Exception:
            continue

    # Keep a bounded, deduplicated pool.
    uniq = list(dict.fromkeys(collected))[:AUTO_PROXY_POOL_LIMIT]
    with _auto_proxy_lock:
        _auto_proxy_pool = uniq
        _auto_proxy_index = 0
    _auto_proxy_last_refresh_at = now
    return len(uniq)


def _pick_auto_proxy() -> Optional[str]:
    global _auto_proxy_index
    if not AUTO_PROXY_ENABLED:
        return None
    with _auto_proxy_lock:
        if not _auto_proxy_pool:
            return None
        proxy = _auto_proxy_pool[_auto_proxy_index % len(_auto_proxy_pool)]
        _auto_proxy_index = (_auto_proxy_index + 1) % max(1, len(_auto_proxy_pool))
        return proxy


def _http_get_1688(
    url: str,
    timeout_sec: int = 12,
    headers: Optional[dict] = None,
    use_cookies: bool = True,
    allow_proxy: bool = True,
) -> requests.Response:
    base_headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                      '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36',
        'Accept-Language': 'zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7,ru;q=0.6',
    }
    if headers:
        base_headers.update(headers)

    if use_cookies and _fallback_cookies:
        base_headers['Cookie'] = '; '.join(f"{k}={v}" for k, v in _fallback_cookies.items())

    direct_resp = requests.get(url, headers=base_headers, timeout=timeout_sec)
    try:
        if direct_resp.ok and not _looks_like_login_or_challenge(direct_resp.text):
            return direct_resp
    except Exception:
        pass

    if not allow_proxy or (not AUTO_PROXY_ENABLED):
        return direct_resp

    _refresh_auto_proxy_pool(force=False)
    with _auto_proxy_lock:
        pool_size = len(_auto_proxy_pool)
    tries = min(max(0, pool_size), AUTO_PROXY_MAX_TRIES)
    started_at = time.time()
    per_proxy_timeout = max(2, min(5, int(timeout_sec // 2) if timeout_sec > 0 else 3))

    last_resp = direct_resp
    for _ in range(tries):
        if (time.time() - started_at) > max(8, timeout_sec + 2):
            break
        proxy = _pick_auto_proxy()
        if not proxy:
            break
        proxy_map = {'http': proxy, 'https': proxy}
        try:
            # Proxy requests intentionally do not attach user cookies.
            r = requests.get(url, headers={k: v for k, v in base_headers.items() if k.lower() != 'cookie'},
                             proxies=proxy_map, timeout=per_proxy_timeout)
            last_resp = r
            if r.ok and not _looks_like_login_or_challenge(r.text):
                return r
        except Exception:
            continue
    return last_resp


def _auto_proxy_worker_loop() -> None:
    while True:
        try:
            _refresh_auto_proxy_pool(force=False)
        except Exception:
            pass
        time.sleep(max(30, AUTO_PROXY_REFRESH_SEC))


def _start_auto_proxy_worker() -> None:
    global _auto_proxy_worker_started
    if _auto_proxy_worker_started or (not AUTO_PROXY_ENABLED):
        return
    _auto_proxy_worker_started = True
    threading.Thread(target=_auto_proxy_worker_loop, daemon=True).start()


def _playwright_can_run() -> bool:
    if not PLAYWRIGHT_ENABLED:
        return False
    return time.time() >= float(_playwright_disabled_until or 0.0)


def _playwright_on_failure(exc: Exception) -> None:
    global _playwright_disabled_until, _playwright_failure_count
    _playwright_failure_count += 1
    _playwright_disabled_until = time.time() + PLAYWRIGHT_FAILURE_COOLDOWN_SEC
    logging.warning(f"playwright disabled for {PLAYWRIGHT_FAILURE_COOLDOWN_SEC}s after error: {exc}")


def _playwright_on_success() -> None:
    global _playwright_failure_count
    _playwright_failure_count = 0

GENERIC_TITLE_KEYWORDS = [
    '1688 товар', 'access denied', '严选好物', '跨境专供', '天天特卖', '一件代发', '万物可定',
    '全场包邮', '限时秒杀', '全球商机', '买退无忧', '1688首页', '采购批发平台', '哇噢定制', '哇喔定制',
    '阿里1688', '全球领先', '批发网', '批发平台', '限时特卖', '秒杀', '今日爆款',
]

class CrawlJob(threading.Thread):
    """Background thread that crawls search results for a keyword.

    When no real cookies are available we just append the `DUMMY_ITEM` and
    terminate immediately so that the frontend can display at least one
    product.  This is helpful during development/testing when state.json is
    not provided.
    """
    # if cookies are missing we will immediately succeed with the dummy
    # item so the client UI can display something without waiting for a real
    # response from 1688.
    def __init__(self, keyword: str, load_all: bool = False):
        super().__init__(daemon=True)
        self.keyword = keyword
        self.load_all = load_all
        self.items: List[dict] = []
        self.error: Optional[str] = None
        self.page = 1
        # use a different name to avoid clashing with Thread._stop
        self._stopped = False

    def run(self):
        try:
            # if no cookies, try guest public offer pool before dummy
            if not _fallback_cookies:
                seen = set()
                while not self._stopped:
                    try:
                        guest_items = _guest_items_for_page(self.page, per_page=10)
                    except Exception:
                        guest_items = []
                    fresh = []
                    for it in guest_items:
                        oid = it.get('offerId')
                        if oid and oid not in seen:
                            seen.add(oid)
                            fresh.append(it)
                    if not fresh:
                        break
                    self.items.extend(fresh)
                    if not self.load_all:
                        return
                    self.page += 1
                    throttle()
                if not self.items:
                    self.items.append(DUMMY_ITEM.copy())
                return
            while not self._stopped:
                # use existing mtop_search helper if cookies available, else html
                try:
                    batch = mtop_search(self.keyword, self.page) if _fallback_cookies else []
                except Exception as e:
                    # if session expired stop
                    self.error = str(e)
                    break
                if not batch:
                    # fallback to scrape
                    html = scrape_search(self.keyword, self.page)
                    batch = parse_search_html(html)
                if not batch:
                    break
                self.items.extend(batch)
                if not self.load_all:
                    break
                self.page += 1
                throttle()
        except Exception as e:
            logging.exception("crawl job error")
            self.error = str(e)

    def stop(self):
        self._stopped = True

# map job_id -> CrawlJob
crawl_jobs = {}

def _token_from_cookies(cookies: dict) -> str:
    mtk = cookies.get('_m_h5_tk')
    if not mtk:
        raise RuntimeError('_m_h5_tk missing in cookies')
    return mtk.split('_')[0]


# ── Session token auto-refresh (HTTP-only, no Playwright needed) ──────────────
_session_token_refresh_lock = threading.Lock()
_session_token_last_refresh_at = 0.0


def _refresh_session_token_http() -> bool:
    """Get a fresh _m_h5_tk by bootstrapping a guest MTOP session via HTTP.
    1688 issues the cookie on any GET to their MTOP endpoint.
    Updates _fallback_cookies in-place so the next _mtop_post works.
    """
    global _fallback_cookies, _session_token_last_refresh_at
    with _session_token_refresh_lock:
        now = time.time()
        if now - _session_token_last_refresh_at < 30:
            # Already refreshed recently – assume it worked
            return bool(_fallback_cookies.get('_m_h5_tk'))
        _session_token_last_refresh_at = now
        try:
            s = requests.Session()
            bootstrap_url = (
                f"https://h5api.m.1688.com/h5/mtop.cbu.pc.home.midcontrol.listDoors/1.0/"
                f"?jsv=2.7.2&appKey={APP_KEY}&t=1&sign=1"
                f"&api=mtop.cbu.pc.home.midcontrol.listDoors&v=1.0"
                f"&type=jsonp&dataType=jsonp&timeout=20000&data=%7B%7D"
            )
            s.get(bootstrap_url, timeout=8, headers={
                'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
                'Referer': 'https://www.1688.com/',
                'Origin': 'https://www.1688.com',
            })
            new_tk = s.cookies.get('_m_h5_tk')
            if new_tk and '_' in new_tk and len(new_tk) > 20:
                _fallback_cookies['_m_h5_tk'] = new_tk
                logging.info(f"session token refreshed via HTTP: {new_tk[:24]}...")
                return True
            logging.warning("HTTP token refresh: no _m_h5_tk in bootstrap response")
            return False
        except Exception as e:
            logging.warning(f"HTTP token refresh failed: {e}")
            return False


def _auto_refresh_state(timeout_ms: int = 12000) -> bool:
    """Try to refresh guest/session cookies automatically via Playwright.

    This does not require user input from the UI. It opens 1688 pages in a
    browser context, stores storage_state and reloads in-memory cookies.
    """
    global _fallback_cookies
    if not _playwright_can_run():
        return False
    if _state_refresh_lock.locked():
        return bool(_fallback_cookies)
    with _state_refresh_lock:
        try:
            from playwright.sync_api import sync_playwright
            started_at = time.time()
            total_budget_sec = max(10, min(25, int((timeout_ms / 1000.0) * 2 + 5)))
            nav_timeout_ms = max(6000, min(15000, int(timeout_ms) + 3000))
            settle_wait_ms = max(1000, min(3500, int(timeout_ms)))
            proxy_candidates: List[Optional[str]] = [None]
            if AUTO_PROXY_ENABLED:
                _refresh_auto_proxy_pool(force=False)
                with _auto_proxy_lock:
                    proxy_candidates.extend(list(_auto_proxy_pool[:8]))

            with sync_playwright() as p:
                for proxy in proxy_candidates:
                    if (time.time() - started_at) > total_budget_sec:
                        break
                    browser = None
                    try:
                        launch_kwargs = {
                            'headless': True,
                            'args': ["--no-sandbox"],
                        }
                        if proxy:
                            launch_kwargs['proxy'] = {'server': proxy}

                        browser = p.chromium.launch(**launch_kwargs)
                        ctx = browser.new_context(
                            user_agent='Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                                       '(KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36'
                        )
                        page = ctx.new_page()
                        page.goto('https://www.1688.com', wait_until='domcontentloaded', timeout=nav_timeout_ms)
                        page.wait_for_timeout(settle_wait_ms)
                        page.goto('https://s.1688.com/selloffer/offer_search.htm?keywords=%E7%8E%A9%E5%85%B7',
                                  wait_until='domcontentloaded', timeout=nav_timeout_ms)
                        page.wait_for_timeout(settle_wait_ms)
                        tmp_state = f"{STORAGE_STATE}.auto.tmp"
                        ctx.storage_state(path=tmp_state)
                        ctx.close()
                        browser.close()
                        # Never replace an imported authenticated state with guest cookies.
                        existing = _load_cookies_from_file()
                        fresh = _load_cookies_from_file(tmp_state)
                        if existing.get('_m_h5_tk'):
                            try:
                                os.remove(tmp_state)
                            except Exception:
                                pass
                            _fallback_cookies = existing
                            _playwright_on_success()
                            return True
                        if fresh:
                            try:
                                os.replace(tmp_state, STORAGE_STATE)
                            except Exception:
                                pass
                        else:
                            try:
                                os.remove(tmp_state)
                            except Exception:
                                pass
                        _fallback_cookies = _load_cookies_from_file()
                        if _fallback_cookies:
                            _playwright_on_success()
                            return True
                    except Exception:
                        try:
                            if browser:
                                browser.close()
                        except Exception:
                            pass
                        continue
            _playwright_on_success()
            _fallback_cookies = _load_cookies_from_file()
            return bool(_fallback_cookies)
        except Exception as e:
            _playwright_on_failure(e)
            logging.warning(f"auto state refresh failed: {e}")
            return False


def _looks_like_login_or_challenge(html: str) -> bool:
    body = (html or '').lower()
    if not body:
        return False
    markers = [
        '_____tmd_____',
        'sec.1688.com/validate',
        'passport/login.htm',
        'login.1688.com',
        'member.1688.com/member/biz_login.htm',
        'action":"deny',
        'access denied',
        'punish',
        '拖动验证',
        'human verification',
    ]
    return any(m in body for m in markers)


def _ensure_working_session(force: bool = False) -> bool:
    """Attempt to establish a usable 1688 session without user interaction."""
    global _session_auto_try_last_at, _fallback_cookies

    if _fallback_cookies and not force:
        return True

    # Never overwrite manually-imported cookies (those with _m_h5_tk) via Playwright.
    # Playwright only produces guest-level cookies (arms_uid, sca) on this IP.
    if _fallback_cookies and _fallback_cookies.get('_m_h5_tk'):
        return True

    now = time.time()
    if not force and (now - _session_auto_try_last_at) < _session_auto_try_interval_sec:
        return bool(_fallback_cookies)

    if not _session_auto_try_lock.acquire(blocking=False):
        return bool(_fallback_cookies)

    try:
        _session_auto_try_last_at = now
        if _fallback_cookies and not force:
            return True
        # Re-check under lock: don't clobber imported session
        if _fallback_cookies and _fallback_cookies.get('_m_h5_tk'):
            return True

        ok = _auto_refresh_state(timeout_ms=(5000 if force else 2500))

        _fallback_cookies = _load_cookies_from_file()
        return bool(_fallback_cookies) and ok
    finally:
        _session_auto_try_lock.release()


def _trigger_session_refresh_async() -> None:
    if _session_auto_try_lock.locked():
        return

    def _worker():
        try:
            _ensure_working_session(force=True)
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


def _compute_sign(token: str, t: str, data: str) -> str:
    raw = f"{token}&{t}&{APP_KEY}&{data}"
    return hashlib.md5(raw.encode()).hexdigest()


def _parse_cookie_header(cookie_header: str) -> dict:
    cookies = {}
    for part in cookie_header.split(';'):
        part = part.strip()
        if not part or '=' not in part:
            continue
        k, v = part.split('=', 1)
        k = k.strip()
        v = v.strip()
        if k:
            cookies[k] = v
    return cookies


def _save_cookies_to_state(cookies: dict) -> None:
    payload = {
        "cookies": [
            {
                "name": k,
                "value": v,
                "domain": ".1688.com",
                "path": "/",
                "expires": -1,
                "httpOnly": False,
                "secure": True,
                "sameSite": "Lax",
            }
            for k, v in cookies.items()
        ],
        "origins": [],
    }
    with open(STORAGE_STATE, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)


def _mtop_post(api: str, data_obj: dict) -> dict:
    for _attempt in range(2):  # retry once after automatic token refresh
        t = str(int(time.time() * 1000))
        token = _token_from_cookies(_fallback_cookies)
        data = json.dumps(data_obj, separators=(',', ':'), ensure_ascii=False)
        sign = _compute_sign(token, t, data)
        url = (
            f"https://h5api.m.1688.com/h5/{api}/2.0/"
            f"?jsv=2.7.2&appKey={APP_KEY}&t={t}&sign={sign}"
            f"&api={api}&v=2.0&dataType=jsonp&type=originaljson&timeout=20000"
        )
        headers = {
            'Content-Type': 'application/x-www-form-urlencoded',
            'Origin': 'https://www.1688.com',
            'Referer': 'https://www.1688.com/',
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'
        }
        headers['Cookie'] = "; ".join(f"{k}={v}" for k, v in _fallback_cookies.items())
        # MTOP expects x-www-form-urlencoded with a single "data" field
        resp = requests.post(url, headers=headers, data={"data": data}, timeout=AUTH_MTOP_TIMEOUT_SEC)
        try:
            j = resp.json()
        except ValueError:
            raise RuntimeError(f"invalid json from MTOP: {resp.text[:200]}")
        # Detect token/session expiry – 1688 has a typo: EXOIRED instead of EXPIRED
        code = j.get('code', '')
        ret = j.get('ret', [])
        _token_err = (
            code in ('FAIL_SYS_SESSION_EXPIRED', 'FAIL_SYS_TOKEN_EXOIRED', 'FAIL_SYS_TOKEN_EXPIRED')
            or any(
                isinstance(r, str) and any(s in r for s in
                    ('SESSION_EXPIRED', 'TOKEN_EXOIRED', 'TOKEN_EXPIRED'))
                for r in ret
            )
        )
        if _token_err:
            if _attempt == 0:
                # Try to silently get a fresh token and retry once
                if _refresh_session_token_http():
                    continue
            raise RuntimeError('TOKEN_EXPIRED')
        return j
    raise RuntimeError('TOKEN_EXPIRED')


def _guest_mtop_post(
    api: str,
    data_obj: dict,
    v: str = "1.0",
    method: str = "GET",
    timeout_sec: Optional[int] = None,
    proxy_url: Optional[str] = None,
    profile_headers: Optional[dict] = None,
) -> dict:
    """Call MTOP with an auto-issued guest token (no user cookies required)."""
    timeout_sec = max(4, int(timeout_sec or GUEST_MTOP_TIMEOUT_SEC))
    data = json.dumps(data_obj, separators=(',', ':'), ensure_ascii=False)
    headers = {
        'Content-Type': 'application/x-www-form-urlencoded',
        'Origin': 'https://www.1688.com',
        'Referer': 'https://www.1688.com/',
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)'
    }
    if profile_headers:
        for k, v_header in profile_headers.items():
            if k != 'name' and v_header:
                headers[k] = v_header

    def _bootstrap(session: requests.Session, boot_api: str, boot_v: str = "1.0") -> bool:
        boot_url = (
            f"https://h5api.m.1688.com/h5/{boot_api}/{boot_v}/"
            f"?jsv=2.7.2&appKey={APP_KEY}&t=1&sign=1"
            f"&api={boot_api}&v={boot_v}&type=jsonp&dataType=jsonp&timeout=20000"
            f"&data={requests.utils.quote(data, safe='')}"
        )
        session.get(boot_url, headers=headers, timeout=min(timeout_sec, 12))
        return bool(session.cookies.get('_m_h5_tk'))

    # Bootstrap (token acquisition) MUST go direct — proxies return 301/400
    # and prevent the guest token cookie from being issued.
    s_boot = requests.Session()
    token_issued = False
    for _ in range(3):
        token_issued = _bootstrap(s_boot, api, v)
        if token_issued:
            break
        token_issued = _bootstrap(s_boot, 'mtop.cbu.pc.home.midcontrol.listDoors', '1.0')
        if token_issued:
            break
        time.sleep(0.2)

    # Build the actual request session (may use proxy for the data call).
    s = requests.Session()
    # Copy the token cookie from the bootstrap session.
    for ck in s_boot.cookies:
        s.cookies.set(ck.name, ck.value, domain=ck.domain, path=ck.path)
    if proxy_url:
        s.proxies.update({'http': proxy_url, 'https': proxy_url})

    mtk = s.cookies.get('_m_h5_tk')
    if not mtk:
        raise RuntimeError('guest token was not issued')
    token = mtk.split('_')[0]
    t = str(int(time.time() * 1000))
    sign = _compute_sign(token, t, data)
    url = (
        f"https://h5api.m.1688.com/h5/{api}/{v}/"
        f"?jsv=2.7.2&appKey={APP_KEY}&t={t}&sign={sign}"
        f"&api={api}&v={v}&type=jsonp&dataType=jsonp&timeout=20000"
    )
    if method.upper() == 'GET':
        url = f"{url}&data={requests.utils.quote(data, safe='')}"
        resp = s.get(url, headers=headers, timeout=timeout_sec)
    else:
        resp = s.post(url, headers=headers, data={'data': data}, timeout=timeout_sec)
    txt = resp.text
    if txt and txt[0] != '{':
        l = txt.find('(')
        r = txt.rfind(')')
        if l != -1 and r != -1 and l < r:
            txt = txt[l + 1:r]
    return json.loads(txt)


def _extract_offer_ids_from_jump(jump_url: str) -> List[str]:
    if not jump_url or 'topOfferIds=' not in jump_url:
        return []
    raw = jump_url.split('topOfferIds=')[1].split('&')[0]
    ids = []
    for part in raw.split(','):
        part = part.strip()
        if part:
            ids.append(part)
    return ids


def _normalize_image_url(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    u = (url or '').strip()
    if not u:
        return None
    if u.startswith('//'):
        return f'https:{u}'
    if u.startswith('http://'):
        return 'https://' + u[len('http://'):]
    return u


def _normalize_price_value(price) -> Optional[str]:
    if price is None:
        return None
    if isinstance(price, (int, float)):
        try:
            pv = float(price)
            if pv <= 0:
                return None
            return f"{pv:.2f}".rstrip('0').rstrip('.')
        except Exception:
            return None
    p = str(price).strip()
    if not p:
        return None
    p = p.replace('￥', '').replace('¥', '').replace('元', '').replace('\xa0', ' ').strip()
    # normalize decimal separators from scraped text
    if ',' in p and '.' not in p:
        p = p.replace(',', '.')
    elif ',' in p and '.' in p and p.find(',') < p.find('.'):
        p = p.replace(',', '')
    m = re.search(r'\d+(?:\.\d+)?', p)
    if m:
        try:
            pv = float(m.group(0))
            if pv <= 0:
                return None
            return f"{pv:.2f}".rstrip('0').rstrip('.')
        except Exception:
            return None
    # Reject non-numeric values (for example FAIL_SYS_* API messages).
    return None


def _price_key_weight(key: str) -> int:
    k = (key or '').lower()
    if not k:
        return 0

    # lower confidence: service prices and non-product amounts
    if any(x in k for x in ('freight', 'shipping', 'postage', 'carriage', 'deposit', 'earnest')):
        return 0
    # explicit discount/final/coupon price should win
    if any(x in k for x in ('couponafter', 'aftercoupon', 'discountprice', 'promotionprice', 'finalprice')):
        return 130
    if any(x in k for x in ('payprice', 'saleprice', 'activityprice', 'dealprice', 'handprice')):
        return 120
    if any(x in k for x in ('offerprice', 'tradeprice', 'pricevalue', 'price_display', 'pricedisplay')):
        return 110
    if 'price' in k:
        return 100
    return 0


def _collect_price_candidates(obj, base_weight: int = 90, max_depth: int = 7, _depth: int = 0) -> List[tuple]:
    out: List[tuple] = []
    if _depth > max_depth:
        return out

    if isinstance(obj, dict):
        for k, v in obj.items():
            w = _price_key_weight(str(k))
            if w > 0:
                pv = _normalize_price_value(v)
                if pv:
                    out.append((max(base_weight, w), pv))
            if isinstance(v, (dict, list, tuple)):
                out.extend(_collect_price_candidates(v, base_weight=base_weight, max_depth=max_depth, _depth=_depth + 1))
        return out

    if isinstance(obj, (list, tuple)):
        for v in obj:
            if isinstance(v, (dict, list, tuple)):
                out.extend(_collect_price_candidates(v, base_weight=base_weight, max_depth=max_depth, _depth=_depth + 1))
            else:
                pv = _normalize_price_value(v)
                if pv:
                    out.append((base_weight, pv))
        return out

    pv = _normalize_price_value(obj)
    if pv:
        out.append((base_weight, pv))
    return out


def _pick_best_price(candidates: List[tuple]) -> Optional[str]:
    """Pick most reliable price candidate by confidence, then by value.

    For equal confidence prefer lower value because 1688 often has
    discounted/coupon prices alongside base price.
    """
    if not candidates:
        return None

    best_weight = -1
    best_price = None
    best_num = None

    for weight, raw_price in candidates:
        pv = _normalize_price_value(raw_price)
        if not pv:
            continue
        try:
            num = float(pv)
        except Exception:
            num = None

        if weight > best_weight:
            best_weight = weight
            best_price = pv
            best_num = num
            continue

        if weight == best_weight:
            # Within same confidence bucket choose the lower valid numeric value.
            if num is not None and (best_num is None or num < best_num):
                best_price = pv
                best_num = num

    return best_price


def _is_generic_title(title: Optional[str]) -> bool:
    t = (title or '').strip().lower()
    if not t:
        return True
    if t == 'заглушка товара':
        return True
    if t.startswith('auto indexed'):
        return True
    # Normalize for strict matching only; avoid broad substring blocking
    # because real titles may contain marketing words from keyword list.
    t_norm = re.sub(r'\s+', ' ', t).strip()
    t_compact = re.sub(r'[\s\-_|·•]+', '', t_norm)
    for kw in GENERIC_TITLE_KEYWORDS:
        kw_norm = re.sub(r'\s+', ' ', (kw or '').strip().lower())
        if not kw_norm:
            continue
        kw_compact = re.sub(r'[\s\-_|·•]+', '', kw_norm)
        if t_norm == kw_norm or t_compact == kw_compact:
            return True
        # Keep a tiny guard for short boilerplate-style titles only.
        if len(t_norm) <= 18 and t_norm.startswith(kw_norm):
            return True
    return False


def _extract_offer_brief_from_mtop(offer_id: str, result: dict) -> dict:
    item = {
        'offerId': str(offer_id),
        'title': None,
        'imageUrl': None,
        'price': None,
    }
    data = result.get('data', {}) if isinstance(result, dict) else {}
    res = data.get('result', {}) if isinstance(data, dict) else {}

    price_candidates: List[tuple] = []

    major = res.get('majorRecommendOfferInfos', []) if isinstance(res, dict) else []
    if major:
        info = major[0] if isinstance(major[0], dict) else {}
        item['title'] = info.get('title') or item['title']
        item['imageUrl'] = _normalize_image_url(info.get('imageUrl') or info.get('imageURI')) or item['imageUrl']
        price_candidates.extend(_collect_price_candidates(info, base_weight=110))

    nested = data.get('data', {}) if isinstance(data, dict) else {}
    content = nested.get('content', {}) if isinstance(nested, dict) else {}
    offers = content.get('offerModuleList') if isinstance(content, dict) else None
    if offers and isinstance(offers, list):
        o = offers[0] if isinstance(offers[0], dict) else {}
        item['title'] = o.get('subject') or o.get('title') or item['title']
        price_candidates.extend(_collect_price_candidates(o, base_weight=120))
        images = o.get('offerImages')
        if isinstance(images, list) and images:
            if isinstance(images[0], dict):
                item['imageUrl'] = _normalize_image_url(images[0].get('imageURI') or images[0].get('imageUrl')) or item['imageUrl']
            elif isinstance(images[0], str):
                item['imageUrl'] = _normalize_image_url(images[0]) or item['imageUrl']

    # Extra deep scan catches nested price maps in MTOP payload variants.
    price_candidates.extend(_collect_price_candidates(result, base_weight=95))
    item['price'] = _pick_best_price(price_candidates) or item['price']

    return item


def _extract_offer_brief_from_html(offer_id: str) -> Optional[dict]:
    try:
        url = f'https://detail.1688.com/offer/{offer_id}.html'
        html = _http_get_1688(url, timeout_sec=5, use_cookies=True, allow_proxy=True).text
        if _looks_like_login_or_challenge(html):
            _trigger_session_refresh_async()
            if _ensure_working_session(force=False):
                html = _http_get_1688(url, timeout_sec=6, use_cookies=True, allow_proxy=True).text
        if not html:
            return None
        soup = BeautifulSoup(html, 'html.parser')
        title = None
        og_title = soup.select_one('meta[property="og:title"]')
        if og_title:
            title = og_title.get('content')
        if not title and soup.title:
            title = soup.title.get_text(strip=True)

        image = None
        og_img = soup.select_one('meta[property="og:image"]')
        if og_img:
            image = og_img.get('content')

        price_candidates: List[tuple] = []

        # Structured meta values (highest confidence when present).
        for sel in (
            'meta[itemprop="price"]',
            'meta[property="product:price:amount"]',
            'meta[property="og:price:amount"]',
        ):
            node = soup.select_one(sel)
            if node:
                v = node.get('content') or node.get('value')
                pv = _normalize_price_value(v)
                if pv:
                    price_candidates.append((140, pv))

        # Prefer explicit discounted/final price style fields first.
        strong_patterns = [
            r'"(?:couponAfterPrice|afterCouponPrice|discountPrice|promotionPrice|finalPrice|payPrice|activityPrice|salePrice)"\s*:\s*"?([0-9]+(?:[\.,][0-9]+)?)"?',
            r'"(?:offerPrice|tradePrice|handPrice|priceDisplay|priceValue)"\s*:\s*"?([0-9]+(?:[\.,][0-9]+)?)"?',
            r'"price"\s*:\s*"?([0-9]+(?:[\.,][0-9]+)?)"?',
        ]
        pattern_weight = [130, 115, 100]
        for idx, pat in enumerate(strong_patterns):
            for m in re.finditer(pat, html, flags=re.I):
                price_candidates.append((pattern_weight[idx], m.group(1)))

        price = _pick_best_price(price_candidates)

        return {
            'offerId': str(offer_id),
            'title': title,
            'imageUrl': _normalize_image_url(image),
            'price': _normalize_price_value(price),
        }
    except Exception:
        return None


def _extract_offer_brief_from_search_offer(offer_id: str) -> Optional[dict]:
    """Best-effort extraction via search results page using offer id as keyword.

    This helps when direct detail pages are access-gated but search snippets
    still expose a product card with price fields.
    """
    oid = str(offer_id or '').strip()
    if not oid:
        return None
    try:
        html = scrape_search(oid, page=1)
        if not html:
            return None

        # First try parser output and exact offer id match.
        parsed = parse_search_html(html)
        for it in parsed:
            if str(it.get('offerId') or '').strip() == oid:
                return {
                    'offerId': oid,
                    'title': it.get('title'),
                    'imageUrl': _normalize_image_url(it.get('imageUrl')),
                    'price': _normalize_price_value(it.get('price')),
                }

        # Then try direct proximity regex around the concrete offer id.
        m = re.search(rf'"offerId"\s*:\s*"?{re.escape(oid)}"?', html, flags=re.I)
        if not m:
            return None
        frag = html[max(0, m.start() - 1400): m.start() + 2400]

        title = None
        image = None
        price = None

        tm = re.search(r'"(?:subject|simpleSubject|title)"\s*:\s*"([^"]{3,220})"', frag, flags=re.I)
        if tm:
            title = tm.group(1)

        im = re.search(r'"(?:imageUrl|imageURI|picUrl|mainPic)"\s*:\s*"([^"]+)"', frag, flags=re.I)
        if im:
            image = im.group(1)

        for pat in (
            r'"(?:couponAfterPrice|afterCouponPrice|discountPrice|promotionPrice|finalPrice|payPrice|activityPrice|salePrice)"\s*:\s*"?([0-9]+(?:[\.,][0-9]+)?)"?',
            r'"(?:offerPrice|tradePrice|handPrice|priceDisplay|priceValue|price)"\s*:\s*"?([0-9]+(?:[\.,][0-9]+)?)"?',
        ):
            pm = re.search(pat, frag, flags=re.I)
            if pm:
                price = _normalize_price_value(pm.group(1))
                if price:
                    break

        return {
            'offerId': oid,
            'title': title,
            'imageUrl': _normalize_image_url(image),
            'price': price,
        }
    except Exception:
        return None


def _extract_offer_brief_from_jina_offer(offer_id: str, timeout_sec: float = 6.0) -> Optional[dict]:
    """Fetch offer page via r.jina.ai relay and extract title/image/price.

    This path is fully autonomous (no session cookies) and often bypasses
    local network/IP challenge pages.
    """
    oid = str(offer_id or '').strip()
    if not oid:
        return None
    try:
        relay_url = f'https://r.jina.ai/http://detail.1688.com/offer/{oid}.html'
        txt = requests.get(relay_url, timeout=max(1.0, float(timeout_sec or 6.0)), headers={'User-Agent': 'Mozilla/5.0'}).text
        if not txt:
            return None

        title = None
        tm = re.search(r'^Title:\s*(.+)$', txt, flags=re.M)
        if tm:
            title = (tm.group(1) or '').strip()

        image = None
        # Prefer the first real product image from markdown image links.
        im = re.search(r'\((https?://[^)]+(?:cbu01\.alicdn\.com|img\.alicdn\.com)[^)]*)\)', txt, flags=re.I)
        if im:
            image = im.group(1)

        price = None
        # Most reliable marker on relayed page for current offer.
        pm = re.search(r'价格\s*¥\s*([0-9]+(?:\.[0-9]+)?)\s*起', txt, flags=re.I)
        if pm:
            price = _normalize_price_value(pm.group(1))

        if not price:
            # Secondary: collect currency values and choose smallest sane offer-level value.
            vals = []
            for m in re.finditer(r'¥\s*([0-9]+(?:\.[0-9]+)?)', txt):
                pv = _normalize_price_value(m.group(1))
                if not pv:
                    continue
                try:
                    num = float(pv)
                except Exception:
                    continue
                # Avoid obviously unrelated tiny numbers.
                if num < 0.3:
                    continue
                vals.append(num)
            if vals:
                price = _normalize_price_value(min(vals))

        return {
            'offerId': oid,
            'title': title,
            'imageUrl': _normalize_image_url(image),
            'price': price,
        }
    except Exception:
        return None


def _extract_search_items_from_jina_search(keyword: str, page: int = 1, timeout_sec: int = 8, limit: int = 48) -> List[dict]:
    kw = (keyword or '').strip()
    if not kw:
        return []
    try:
        search_url = f'https://s.1688.com/selloffer/offer_search.htm?keywords={quote(kw)}&page={max(1, int(page or 1))}'
        relay_url = f'https://r.jina.ai/http://{search_url.replace("https://", "").replace("http://", "")}'
        txt = requests.get(relay_url, timeout=max(3, int(timeout_sec or 8)), headers={'User-Agent': 'Mozilla/5.0'}).text
        if not txt:
            return []

        out: List[dict] = []
        seen = set()

        # Best case: markdown links with titles.
        for match in re.finditer(r'\[([^\]]{3,220})\]\((https?://detail\.1688\.com/offer/(\d+)\.html[^)]*)\)', txt, flags=re.I):
            title = re.sub(r'\s+', ' ', (match.group(1) or '').strip())
            oid = str(match.group(3) or '').strip()
            if not oid or oid in seen:
                continue
            seen.add(oid)
            out.append({
                'offerId': oid,
                'title': title or f'1688 товар {oid}',
                'imageUrl': None,
                'price': None,
            })
            if len(out) >= max(1, int(limit or 1)):
                return out

        # Fallback: raw offer links without clear titles.
        for match in re.finditer(r'https?://detail\.1688\.com/offer/(\d+)\.html', txt, flags=re.I):
            oid = str(match.group(1) or '').strip()
            if not oid or oid in seen:
                continue
            seen.add(oid)
            out.append({
                'offerId': oid,
                'title': f'{kw} - 1688 товар',
                'imageUrl': None,
                'price': None,
            })
            if len(out) >= max(1, int(limit or 1)):
                return out

        return out
    except Exception:
        return []


def _extract_offer_brief_from_playwright(offer_id: str) -> Optional[dict]:
    """Best-effort dynamic extraction from rendered offer page.

    This is used as a last fallback when MTOP/HTML static parsing do not
    produce a reliable price. It is intentionally throttled to avoid opening
    too many browser instances during background enrichment.
    """
    global _offer_playwright_last_run_at

    if not _playwright_can_run():
        return None

    # Do not spawn parallel browsers for enrichment workers.
    if not _offer_playwright_lock.acquire(blocking=False):
        return None

    try:
        now = time.time()
        if (now - _offer_playwright_last_run_at) < 2.5:
            return None
        _offer_playwright_last_run_at = now

        try:
            from playwright.sync_api import sync_playwright
        except Exception as e:
            _playwright_on_failure(e)
            return None

        url = f'https://detail.1688.com/offer/{offer_id}.html'
        html = ''
        title = None
        image = None
        price_candidates: List[tuple] = []

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            ctx_kwargs = {
                'user_agent': (
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                    '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36'
                )
            }
            if os.path.exists(STORAGE_STATE):
                try:
                    ctx_kwargs['storage_state'] = STORAGE_STATE
                except Exception:
                    pass

            ctx = browser.new_context(**ctx_kwargs)
            page = ctx.new_page()
            try:
                page.goto(url, wait_until='domcontentloaded', timeout=45000)
                page.wait_for_timeout(2800)
                html = page.content() or ''

                # DOM-level hints for visible rendered price blocks.
                for sel in (
                    '[data-testid*="price"]',
                    '[class*="price"]',
                    'meta[itemprop="price"]',
                    'meta[property="product:price:amount"]',
                ):
                    nodes = page.query_selector_all(sel)
                    for node in nodes[:12]:
                        txt = None
                        try:
                            txt = node.get_attribute('content') or node.inner_text()
                        except Exception:
                            txt = None
                        pv = _normalize_price_value(txt)
                        if pv:
                            price_candidates.append((120, pv))
            finally:
                try:
                    page.close()
                except Exception:
                    pass
                try:
                    ctx.close()
                except Exception:
                    pass
                try:
                    browser.close()
                except Exception:
                    pass

        _playwright_on_success()

        if html:
            soup = BeautifulSoup(html, 'html.parser')
            og_title = soup.select_one('meta[property="og:title"]')
            if og_title:
                title = og_title.get('content')
            if not title and soup.title:
                title = soup.title.get_text(strip=True)

            og_img = soup.select_one('meta[property="og:image"]')
            if og_img:
                image = og_img.get('content')

            # Reuse high-confidence static patterns on rendered HTML snapshot.
            for pat, weight in (
                (r'"(?:couponAfterPrice|afterCouponPrice|discountPrice|promotionPrice|finalPrice|payPrice|activityPrice|salePrice)"\s*:\s*"?([0-9]+(?:[\.,][0-9]+)?)"?', 130),
                (r'"(?:offerPrice|tradePrice|handPrice|priceDisplay|priceValue)"\s*:\s*"?([0-9]+(?:[\.,][0-9]+)?)"?', 115),
                (r'"price"\s*:\s*"?([0-9]+(?:[\.,][0-9]+)?)"?', 100),
            ):
                for m in re.finditer(pat, html, flags=re.I):
                    price_candidates.append((weight, m.group(1)))

        return {
            'offerId': str(offer_id),
            'title': title,
            'imageUrl': _normalize_image_url(image),
            'price': _pick_best_price(price_candidates),
        }
    except Exception as e:
        _playwright_on_failure(e)
        return None
    finally:
        _offer_playwright_lock.release()


def _merge_item_data(base: dict, patch: Optional[dict]) -> dict:
    out = dict(base or {})
    if not patch:
        return out
    if patch.get('title') and (_is_generic_title(out.get('title')) or not out.get('title')):
        out['title'] = patch.get('title')
    # Enrichment sources (offer detail HTML/MTOP) are more reliable for price.
    if patch.get('price'):
        out['price'] = _normalize_price_value(patch.get('price'))
    if patch.get('imageUrl'):
        out['imageUrl'] = _normalize_image_url(patch.get('imageUrl'))

    out['imageUrl'] = _normalize_image_url(out.get('imageUrl'))
    out['price'] = _normalize_price_value(out.get('price'))
    return out


def _offer_retry_backoff_sec(attempt: int) -> int:
    safe_attempt = max(1, int(attempt or 1))
    # Exponential-ish backoff capped to avoid hammering 1688 endpoints.
    sec = OFFER_PRICE_RETRY_BASE_SEC * (2 ** min(7, (safe_attempt - 1) // 3))
    return int(min(OFFER_PRICE_RETRY_MAX_SEC, max(OFFER_PRICE_RETRY_BASE_SEC, sec)))


def _mark_offer_price_retry(offer_id: str, reason: str = 'missing_price', fast: bool = False) -> None:
    oid = str(offer_id or '').strip()
    if not oid:
        return
    now = time.time()
    with _offer_price_retry_lock:
        cur = _offer_price_retry_state.get(oid) or {}
        attempts = int(cur.get('attempts', 0) or 0)
        if attempts >= OFFER_PRICE_RETRY_MAX_ATTEMPTS:
            return
        if fast:
            next_try = now + 3.0
        else:
            wait_sec = _offer_retry_backoff_sec(max(1, attempts + 1))
            next_try = now + wait_sec
        _offer_price_retry_state[oid] = {
            'attempts': attempts,
            'nextTryAt': float(next_try),
            'lastReason': str(reason or 'missing_price'),
            'updatedAt': float(now),
        }


def _clear_offer_price_retry(offer_id: str) -> None:
    oid = str(offer_id or '').strip()
    if not oid:
        return
    with _offer_price_retry_lock:
        _offer_price_retry_state.pop(oid, None)


def _enrich_single_offer_item(item: dict) -> dict:
    oid = str((item or {}).get('offerId') or '').strip()
    if not oid:
        return dict(item or {})

    base = dict(item or {})
    base['imageUrl'] = _normalize_image_url(base.get('imageUrl'))
    base['price'] = _normalize_price_value(base.get('price'))

    needs_title = _is_generic_title(base.get('title'))
    needs_price = not _normalize_price_value(base.get('price'))
    needs_image = not base.get('imageUrl')
    if not (needs_title or needs_price or needs_image):
        return base

    with _offer_enrich_lock:
        cached = _offer_enrich_cache.get(oid)
    if cached:
        return _merge_item_data(base, cached)

    patch = None
    try:
        mtop_result = fetch_offer(oid)
        patch = _extract_offer_brief_from_mtop(oid, mtop_result)
    except Exception:
        patch = None

    merged = _merge_item_data(base, patch)
    still_missing = _is_generic_title(merged.get('title')) or not merged.get('price') or not merged.get('imageUrl')
    if still_missing:
        html_patch = _extract_offer_brief_from_html(oid)
        merged = _merge_item_data(merged, html_patch)

    still_missing = _is_generic_title(merged.get('title')) or not merged.get('price') or not merged.get('imageUrl')
    if still_missing:
        search_patch = _extract_offer_brief_from_search_offer(oid)
        merged = _merge_item_data(merged, search_patch)

    still_missing = _is_generic_title(merged.get('title')) or not merged.get('price') or not merged.get('imageUrl')
    if still_missing:
        jina_patch = _extract_offer_brief_from_jina_offer(oid)
        merged = _merge_item_data(merged, jina_patch)

    still_missing = _is_generic_title(merged.get('title')) or not merged.get('price') or not merged.get('imageUrl')
    if still_missing and SYNC_PLAYWRIGHT_ENRICH:
        pw_patch = _extract_offer_brief_from_playwright(oid)
        merged = _merge_item_data(merged, pw_patch)

    with _offer_enrich_lock:
        _offer_enrich_cache[oid] = {
            'offerId': oid,
            'title': merged.get('title'),
            'imageUrl': merged.get('imageUrl'),
            'price': merged.get('price'),
        }

    if merged.get('price'):
        _clear_offer_price_retry(oid)
    else:
        _mark_offer_price_retry(oid, reason='enrich_missing_price', fast=False)

    return merged


def _db_get_item_by_offer_id(offer_id: str) -> Optional[dict]:
    oid = str(offer_id or '').strip()
    if not oid:
        return None
    conn = _db_connect()
    try:
        row = conn.execute(
            """
            SELECT offer_id, title, image_url, price
            FROM catalog_items
            WHERE offer_id = ?
            LIMIT 1
            """,
            (oid,),
        ).fetchone()
        if not row:
            return None
        return {
            'offerId': row['offer_id'],
            'title': row['title'] or None,
            'imageUrl': row['image_url'] or None,
            'price': row['price'] or None,
        }
    finally:
        conn.close()


def _db_get_recent_offer_ids(limit: int = 24) -> List[str]:
    lim = max(1, int(limit or 1))
    conn = _db_connect_read(prefer_snapshot=True)
    try:
        rows = conn.execute(
            """
            SELECT offer_id
            FROM catalog_items
            WHERE COALESCE(TRIM(offer_id), '') <> ''
            ORDER BY updated_at DESC, offer_id DESC
            LIMIT ?
            """,
            (lim,),
        ).fetchall()
        return [str(r['offer_id']) for r in rows if r and r['offer_id']]
    finally:
        conn.close()


def _db_delete_items_by_offer_ids(offer_ids: List[str]) -> int:
    cleaned = []
    seen = set()
    for oid in offer_ids or []:
        s = str(oid or '').strip()
        if not s or s in seen:
            continue
        seen.add(s)
        cleaned.append((s,))
    if not cleaned:
        return 0
    conn = _db_connect()
    try:
        cur = conn.executemany(
            "DELETE FROM catalog_items WHERE offer_id = ?",
            cleaned,
        )
        conn.commit()
        deleted = int(cur.rowcount or 0)
        if deleted > 0:
            with _db_catalog_page_cache_lock:
                _db_catalog_page_cache['cached_at'] = 0
            with _db_count_cache_lock:
                _db_count_cache.update({'total': 0, 'priced': 0, 'cached_at': 0})
        return deleted
    finally:
        conn.close()


def _db_get_offer_ids_missing_price(limit: int = 200) -> List[str]:
    """Return offer IDs that are missing a valid price.
    Items with an image (displayable candidates) are returned first so they
    appear in the catalog sooner.
    """
    conn = _db_connect()
    try:
        rows = conn.execute(
            """
            SELECT offer_id
            FROM catalog_items
            WHERE COALESCE(TRIM(offer_id), '') <> ''
              AND COALESCE(TRIM(title), '') <> ''
              AND title NOT LIKE 'Auto indexed%'
              AND (
                price IS NULL OR
                TRIM(price) = '' OR
                CAST(REPLACE(TRIM(price), ',', '.') AS REAL) <= 0
              )
            ORDER BY
              CASE WHEN COALESCE(TRIM(image_url), '') <> '' THEN 0 ELSE 1 END ASC,
              updated_at ASC,
              offer_id ASC
            LIMIT ?
            """,
            (max(1, int(limit or 1)),),
        ).fetchall()
        return [str(r['offer_id']) for r in rows if r and r['offer_id']]
    finally:
        conn.close()


def _seed_price_retries_from_db(limit: int = 200) -> int:
    ids = _db_get_offer_ids_missing_price(limit=limit)
    added = 0
    now = time.time()
    with _offer_price_retry_lock:
        for oid in ids:
            st = _offer_price_retry_state.get(oid)
            if st and int(st.get('attempts', 0) or 0) >= OFFER_PRICE_RETRY_MAX_ATTEMPTS:
                continue
            if not st:
                _offer_price_retry_state[oid] = {
                    'attempts': 0,
                    'nextTryAt': float(now + 2.0),
                    'lastReason': 'seed_missing_price',
                    'updatedAt': float(now),
                }
                added += 1
    return added


def _sync_enrich_items(items: List[dict], max_sync: int = 20) -> List[dict]:
    out: List[dict] = []
    enriched_rows: List[dict] = []
    limit = max(0, int(max_sync or 0))
    for idx, it in enumerate(items or []):
        cur = dict(it)
        # Always sanitize fields even when this row is not deeply enriched.
        cur['imageUrl'] = _normalize_image_url(cur.get('imageUrl'))
        cur['price'] = _normalize_price_value(cur.get('price'))
        if idx < limit:
            try:
                cur = _enrich_single_offer_item(cur)
            except Exception:
                pass
        out.append(cur)
        enriched_rows.append(cur)
    if enriched_rows:
        try:
            _db_upsert_items(enriched_rows, source='sync_enriched')
        except Exception:
            pass
    return out


def _enqueue_items_for_enrichment(items: List[dict]) -> None:
    ids = []
    for it in items or []:
        oid = str((it or {}).get('offerId') or '').strip()
        if oid:
            ids.append(oid)
    if not ids:
        return
    with _offer_enrich_lock:
        for oid in ids:
            if oid in _offer_enrich_seen:
                continue
            _offer_enrich_seen.add(oid)
            _offer_enrich_queue.append(oid)


def _offer_enrich_worker_loop() -> None:
    while True:
        if _should_defer_background_work():
            time.sleep(0.04)
            continue
        oid = None
        with _offer_enrich_lock:
            if _offer_enrich_queue:
                oid = _offer_enrich_queue.popleft()
        if not oid:
            time.sleep(0.05)
            continue

        base = _db_get_item_by_offer_id(oid) or {'offerId': oid, 'title': None, 'imageUrl': None, 'price': None}
        try:
            enriched = _enrich_single_offer_item(base)
            _db_upsert_items([enriched], source='async_enriched')
        except Exception:
            pass
        finally:
            with _offer_enrich_lock:
                _offer_enrich_seen.discard(oid)


def _offer_price_retry_worker_loop() -> None:
    global _offer_price_seed_last_at
    while True:
        if _should_defer_background_work():
            time.sleep(0.06)
            continue
        now = time.time()
        due_ids: List[str] = []
        with _offer_price_retry_lock:
            for oid, st in list(_offer_price_retry_state.items()):
                if len(due_ids) >= 80:
                    break
                if int(st.get('attempts', 0) or 0) >= OFFER_PRICE_RETRY_MAX_ATTEMPTS:
                    continue
                if float(st.get('nextTryAt', 0.0) or 0.0) <= now:
                    due_ids.append(oid)

        if not due_ids:
            if (now - _offer_price_seed_last_at) >= OFFER_PRICE_SEED_INTERVAL_SEC:
                try:
                    _seed_price_retries_from_db(limit=220)
                except Exception:
                    pass
                _offer_price_seed_last_at = now
            time.sleep(0.5)
            continue

        for oid in due_ids:
            try:
                with _offer_price_retry_lock:
                    st0 = _offer_price_retry_state.get(oid) or {}
                    attempts = int(st0.get('attempts', 0) or 0) + 1
                    wait_sec = _offer_retry_backoff_sec(attempts)
                    _offer_price_retry_state[oid] = {
                        'attempts': attempts,
                        'nextTryAt': float(time.time() + wait_sec),
                        'lastReason': 'in_flight_retry',
                        'updatedAt': float(time.time()),
                    }

                base = _db_get_item_by_offer_id(oid) or {'offerId': oid, 'title': None, 'imageUrl': None, 'price': None}

                # Every few attempts force a session refresh to break out of stale/challenge state.
                force_refresh = False
                with _offer_price_retry_lock:
                    cur = _offer_price_retry_state.get(oid) or {}
                    cur_attempts = int(cur.get('attempts', 0) or 0)
                    force_refresh = (cur_attempts % 4 == 3)
                if force_refresh:
                    _ensure_working_session(force=True)

                enriched = _enrich_single_offer_item(base)
                _db_upsert_items([enriched], source='price_retry')

                if enriched.get('price'):
                    _clear_offer_price_retry(oid)
                    continue

                with _offer_price_retry_lock:
                    st = _offer_price_retry_state.get(oid) or {}
                    attempts = int(st.get('attempts', 0) or 0)
                    if attempts >= OFFER_PRICE_RETRY_MAX_ATTEMPTS:
                        _offer_price_retry_state[oid] = {
                            'attempts': attempts,
                            'nextTryAt': float(now + OFFER_PRICE_RETRY_MAX_SEC),
                            'lastReason': 'max_attempts_reached',
                            'updatedAt': float(time.time()),
                        }
                    else:
                        wait_sec = _offer_retry_backoff_sec(attempts)
                        _offer_price_retry_state[oid] = {
                            'attempts': attempts,
                            'nextTryAt': float(time.time() + wait_sec),
                            'lastReason': 'still_missing_price',
                            'updatedAt': float(time.time()),
                        }
            except Exception:
                with _offer_price_retry_lock:
                    st = _offer_price_retry_state.get(oid) or {}
                    attempts = int(st.get('attempts', 0) or 0) + 1
                    wait_sec = _offer_retry_backoff_sec(attempts)
                    _offer_price_retry_state[oid] = {
                        'attempts': attempts,
                        'nextTryAt': float(time.time() + wait_sec),
                        'lastReason': 'retry_error',
                        'updatedAt': float(time.time()),
                    }


def _db_get_auto_indexed_offer_ids(limit: int = 60) -> List[str]:
    """Return offer IDs whose titles are stubs inserted by adaptive fast-index."""
    conn = _db_connect()
    try:
        rows = conn.execute(
            """
            SELECT offer_id FROM catalog_items
            WHERE title LIKE 'Auto indexed%'
              AND COALESCE(TRIM(offer_id), '') <> ''
            ORDER BY updated_at ASC
            LIMIT ?
            """,
            (max(1, int(limit)),),
        ).fetchall()
        return [str(r['offer_id']) for r in rows if r and r['offer_id']]
    finally:
        conn.close()


def _stub_repair_note(
    worker_id: int,
    *,
    batch_size: Optional[int] = None,
    processed: int = 0,
    repaired: int = 0,
    errors: int = 0,
) -> None:
    now_ts = int(time.time())
    with _stub_repair_lock:
        _stub_repair_stats['lastRunAt'] = now_ts
        _stub_repair_stats['lastWorkerId'] = int(worker_id)
        if batch_size is not None:
            _stub_repair_stats['lastBatchSize'] = max(0, int(batch_size))
        if processed:
            _stub_repair_stats['processed'] = int(_stub_repair_stats.get('processed', 0)) + int(processed)
        if repaired:
            _stub_repair_stats['repaired'] = int(_stub_repair_stats.get('repaired', 0)) + int(repaired)
            _stub_repair_stats['lastSuccessAt'] = now_ts
        if errors:
            _stub_repair_stats['errors'] = int(_stub_repair_stats.get('errors', 0)) + int(errors)
            _stub_repair_stats['lastErrorAt'] = now_ts


def _stub_repair_snapshot() -> dict:
    with _stub_repair_lock:
        return dict(_stub_repair_stats)


def _jina_price_fill_worker_loop(worker_id: int) -> None:
    while True:
        if _should_defer_background_work():
            time.sleep(0.06)
            continue
        try:
            ids = _db_get_offer_ids_missing_price(limit=JINA_PRICE_FILL_BATCH * max(1, JINA_PRICE_FILL_WORKERS))
        except Exception:
            ids = []

        if not ids:
            ids = []

        # Repair auto-indexed stubs in the same worker loop, but keep the batch
        # small so missing-price fills remain the first priority.
        try:
            stub_ids = _db_get_auto_indexed_offer_ids(limit=max(4, JINA_PRICE_FILL_BATCH // 6))
        except Exception:
            stub_ids = []
        if stub_ids:
            _stub_repair_note(worker_id, batch_size=len(stub_ids))

        # Partition work by offerId hash to avoid duplicate processing across workers.
        for oid in ids:
            if _should_defer_background_work():
                break
            try:
                if (hash(str(oid)) % JINA_PRICE_FILL_WORKERS) != worker_id:
                    continue
                base = _db_get_item_by_offer_id(oid) or {
                    'offerId': oid,
                    'title': None,
                    'imageUrl': None,
                    'price': None,
                }
                patch = _extract_offer_brief_from_jina_offer(oid, timeout_sec=6)
                merged = _merge_item_data(base, patch)
                if merged.get('price'):
                    _db_upsert_items([merged], source='jina_price_fill')
                    _clear_offer_price_retry(oid)
                else:
                    _mark_offer_price_retry(oid, reason='jina_no_price', fast=False)
            except Exception:
                continue
        for oid in stub_ids:
            if _should_defer_background_work():
                break
            assigned_to_worker = False
            try:
                if (hash(str(oid)) % JINA_PRICE_FILL_WORKERS) != worker_id:
                    continue
                assigned_to_worker = True
                _stub_repair_note(worker_id, processed=1)
                patch = _idscan_mtop_patch(oid) or {}
                real_title = (patch.get('title') or '').strip()
                if not real_title or real_title.startswith('Auto indexed'):
                    jina_patch = _extract_offer_brief_from_jina_offer(oid, timeout_sec=CATALOG_IDSCAN_JINA_TIMEOUT_SEC)
                    patch = _merge_item_data(patch, jina_patch)
                    real_title = (patch.get('title') or '').strip()
                if real_title and not real_title.startswith('Auto indexed'):
                    base = _db_get_item_by_offer_id(oid) or {'offerId': oid}
                    stub_merged = _merge_item_data(base, patch)
                    stub_merged['offerId'] = oid
                    _db_upsert_items([stub_merged], source='stub_repair')
                    _stub_repair_note(worker_id, repaired=1)
                    if stub_merged.get('price'):
                        _clear_offer_price_retry(oid)
            except Exception:
                if assigned_to_worker:
                    _stub_repair_note(worker_id, errors=1)
                continue

        if (not ids) and (not stub_ids):
            time.sleep(0.6)
        else:
            time.sleep(0.05)



def _start_offer_enrich_worker() -> None:
    global _offer_enrich_worker_started
    with _offer_enrich_lock:
        if _offer_enrich_worker_started:
            return
        _offer_enrich_worker_started = True
    threading.Thread(target=_offer_enrich_worker_loop, daemon=True).start()


def _start_offer_price_retry_worker() -> None:
    global _offer_price_retry_worker_started
    with _offer_price_retry_lock:
        if _offer_price_retry_worker_started:
            return
        _offer_price_retry_worker_started = True
    threading.Thread(target=_offer_price_retry_worker_loop, daemon=True).start()


def _start_jina_price_fill_workers() -> None:
    global _jina_price_fill_worker_started
    if _jina_price_fill_worker_started or (not JINA_PRICE_FILL_ENABLED):
        return
    _jina_price_fill_worker_started = True
    for wid in range(JINA_PRICE_FILL_WORKERS):
        threading.Thread(target=_jina_price_fill_worker_loop, args=(wid,), daemon=True).start()


def _guest_items_from_list_doors_v2(data: dict) -> List[dict]:
    doors = data.get('midControlDoorModelV2List', []) if isinstance(data, dict) else []
    out: List[dict] = []
    for door in doors:
        oid = door.get('offerId')
        if not oid:
            ids = _extract_offer_ids_from_jump(door.get('jumpUrl', ''))
            oid = ids[0] if ids else None
        if not oid:
            continue
        title = door.get('mainTitle') or door.get('bizCode') or '1688 товар'
        sub = door.get('subTitle') or ''
        if sub:
            title = f"{title} - {sub}"
        out.append({
            'offerId': str(oid),
            'title': title,
            'imageUrl': _normalize_image_url(door.get('picUrl')),
            'price': None,
        })
    return out


def _guest_items_from_list_doors(data: dict) -> List[dict]:
    result = data.get('result', []) if isinstance(data, dict) else []
    out: List[dict] = []
    for row in result:
        door = row.get('door', {}) if isinstance(row, dict) else {}
        resource = door.get('resource', {}) if isinstance(door, dict) else {}
        main_title = resource.get('mainTitle') or row.get('doorName') or '1688 товар'
        sub_title = resource.get('subTitle') or ''
        base_title = f"{main_title} - {sub_title}" if sub_title else main_title

        left_id = resource.get('leftOfferId')
        if left_id:
            out.append({
                'offerId': str(left_id),
                'title': base_title,
                'imageUrl': _normalize_image_url(resource.get('leftPicUrl')),
                'price': None,
            })

        right_id = resource.get('rightOfferId')
        if right_id:
            out.append({
                'offerId': str(right_id),
                'title': base_title,
                'imageUrl': _normalize_image_url(resource.get('rightPicUrl')),
                'price': None,
            })

        if not left_id and not right_id:
            for oid in _extract_offer_ids_from_jump(resource.get('titleUrl', '')):
                out.append({
                    'offerId': str(oid),
                    'title': base_title,
                    'imageUrl': None,
                    'price': None,
                })
    return out


def _guest_fetch_channel_items(
    api: str,
    v: str,
    proxy_url: Optional[str] = None,
    profile_headers: Optional[dict] = None,
) -> List[dict]:
    j = _guest_mtop_post(
        api=api,
        data_obj={},
        v=v,
        method='GET',
        proxy_url=proxy_url,
        profile_headers=profile_headers,
    )
    data = j.get('data', {}) if isinstance(j, dict) else {}
    if api.endswith('listDoorsV2'):
        return _guest_items_from_list_doors_v2(data)
    if api.endswith('listDoors'):
        return _guest_items_from_list_doors(data)
    return []


def _guest_items_for_page(
    page: int,
    per_page: int = 12,
    proxy_url: Optional[str] = None,
    profile_headers: Optional[dict] = None,
) -> List[dict]:
    """Combine guest channels and rotate them across pages.

    Page N chooses a primary channel cyclically and increases the number of
    request rounds after each full channel cycle to grow unique offers.
    """
    safe_page = max(1, int(page or 1))
    channel_count = len(GUEST_CHANNELS)
    if channel_count == 0:
        return []

    channel_idx = (safe_page - 1) % channel_count
    cycle_idx = (safe_page - 1) // channel_count
    rounds = min(1 + cycle_idx, 4)

    ordered_channels = GUEST_CHANNELS[channel_idx:] + GUEST_CHANNELS[:channel_idx]
    seen = set()
    merged: List[dict] = []

    for i, (api, v) in enumerate(ordered_channels):
        channel_rounds = rounds if i == 0 else max(1, rounds - 1)
        for _ in range(channel_rounds):
            try:
                batch = _guest_fetch_channel_items(
                    api,
                    v,
                    proxy_url=proxy_url,
                    profile_headers=profile_headers,
                )
            except Exception as e:
                logging.warning(f"guest channel failed {api}: {e}")
                continue
            for item in batch:
                oid = item.get('offerId')
                if not oid or oid in seen:
                    continue
                seen.add(oid)
                merged.append(item)
                if len(merged) >= per_page:
                    return merged
    return merged


def _guest_home_door_items(
    limit: int = 12,
    proxy_url: Optional[str] = None,
    profile_headers: Optional[dict] = None,
) -> List[dict]:
    """Backwards-compatible entrypoint for guest offers."""
    return _guest_items_for_page(
        page=1,
        per_page=limit,
        proxy_url=proxy_url,
        profile_headers=profile_headers,
    )


def fetch_offer(offer_id: str) -> dict:
    """Try several MTOP APIs until one returns usable information.

    If cookies are missing we simply return a dummy structure so that the
    caller can still create a placeholder item.
    """
    if not _fallback_cookies:
        _trigger_session_refresh_async()
    if not _fallback_cookies:
        return {'data': {'result': [{'offerId': offer_id, 'title': DUMMY_ITEM['title'],
                                     'imageUrl': DUMMY_ITEM['imageUrl'], 'price': DUMMY_ITEM['price']}]}}

    result = {}
    payload = {
        "fcGroup": "offer-cbu",
        "fcName": "offerdetail-service",
        "serviceName": "offerdetail-service",
        "params": f"{{\"offerId\":{offer_id}}}",
    }
    mmga_payload = {
        "mmgaRequest": {"serviceName": "offerDetailService", "offerId": offer_id}
    }

    # First run with current cookies, second run after forced auto-refresh.
    for attempt in range(2):
        if attempt == 1:
            _ensure_working_session(force=True)
            if not _fallback_cookies:
                break

        try:
            result = _mtop_post("mtop.mbox.fc.common.gateway", payload)
            data = result.get('data', {})
            if data and data.get('result'):
                return result
        except Exception as e:
            logging.info(f"fetch_offer gateway failed (attempt {attempt + 1}): {e}")

        try:
            result = _mtop_post("mtop.1688.mmga.offerdetail.service", mmga_payload)
            data = result.get('data', {}).get('data', {})
            if data and data.get('content', {}).get('offerModuleList'):
                return result
        except Exception as e:
            logging.info(f"fetch_offer mmga failed (attempt {attempt + 1}): {e}")

    return result or {}


def scrape_search(keyword: str, page: int = 1) -> str:
    url = (
        "https://s.1688.com/selloffer/offer_search.htm"
        f"?keywords={keyword}&page={page}"
    )
    return _http_get_1688(url, timeout_sec=4, use_cookies=True, allow_proxy=True).text


def scrape_search_url(url: str) -> str:
    return _http_get_1688(url, timeout_sec=4, use_cookies=True, allow_proxy=True).text


def mtop_search(
    keyword: str,
    page: int = 1,
    fast: bool = False,
    proxy_url: Optional[str] = None,
    profile_headers: Optional[dict] = None,
) -> List[dict]:
    """Perform keyword search using MTOP API. Returns list of item dicts.

    If we don't have any cookies at all we just return the dummy item so the
    UI isn't empty; this helps for local testing when state.json is missing.
    """
    if not _fallback_cookies:
        try:
            return _guest_items_for_page(
                page=page,
                per_page=12,
                proxy_url=proxy_url,
                profile_headers=profile_headers,
            )
        except Exception:
            return []
    kw = str(keyword or '').strip()

    def _extract_offer_list_from_data(data_obj: dict) -> List[dict]:
        if not isinstance(data_obj, dict):
            return []
        # common containers
        for key in ('searchResult', 'result', 'offerInfos', 'list'):
            if key in data_obj:
                maybe = data_obj[key]
                if isinstance(maybe, list):
                    return maybe
                if isinstance(maybe, dict) and isinstance(maybe.get('list'), list):
                    return maybe.get('list', [])
        for v in data_obj.values():
            if isinstance(v, list):
                return v
        return []

    payloads = [
        {
            "appId": 39799,
            "params": json.dumps({
                "bizName": "home_search",
                "verticalProductFlag": "pcmarket",
                "method": "searchOffer",
                "sceneSource": "alibar",
                "source": "pc_search_offer",
                "keyword": kw,
                "q": kw,
                "query": kw,
                "page": max(1, int(page or 1)),
                "rescnt": 24,
            }, ensure_ascii=False, separators=(',', ':')),
        },
        {
            "appId": 39799,
            "params": json.dumps({
                "bizName": "home_search",
                "verticalProductFlag": "pcmarket",
                "method": "shadeHotKeyword",
                "sceneSource": "alibar",
                "source": "pc_shade_hotword",
                "keyword": kw,
                "q": kw,
                "query": kw,
                "rescnt": 8,
            }, ensure_ascii=False, separators=(',', ':')),
        },
    ]

    offer_list = []
    for payload in payloads:
        try:
            resp = _mtop_post("mtop.relationrecommend.wirelessrecommend.recommend", payload)
            data = resp.get('data', {})
            offer_list = _extract_offer_list_from_data(data)
            if offer_list:
                break
        except Exception:
            continue
    items = []
    for it in offer_list:
        offerId = it.get('offerId') or it.get('offerid') or it.get('id')
        title = (
            it.get('title') or it.get('subject') or it.get('simpleSubject') or
            it.get('name') or it.get('subjectTrans')
        )
        imageUrl = _normalize_image_url(
            it.get('imageUrl') or it.get('picUrl') or it.get('image') or
            it.get('mainPic') or it.get('imageURI')
        )
        price = _normalize_price_value(
            it.get('price') or it.get('offerPrice') or it.get('tradePrice') or
            it.get('priceDisplay') or it.get('discountPrice')
        )
        if offerId:
            items.append({
                'offerId': str(offerId),
                'title': title,
                'imageUrl': imageUrl,
                'price': price,
            })
    # API can return hot keyword links instead of direct offers.
    if not items and not fast:
        hot = data.get('hotKeywordResultNew', {}) if isinstance(data, dict) else {}
        hot_keywords = hot.get('hotKeywords', []) if isinstance(hot, dict) else []
        for kw in hot_keywords:
            url = kw.get('url')
            if not url:
                continue
            html = scrape_search_url(url)
            parsed = parse_search_html(html)
            if parsed:
                items.extend(parsed)
                break
    # final safety net: if authorized search returned nothing,
    # still provide guest items so UI is never empty.
    if not items and not fast:
        try:
            items = _extract_search_items_from_jina_search(
                kw,
                page=page,
                timeout_sec=8,
                limit=24,
            )
        except Exception:
            items = []

    return items


def parse_search_html(html: str) -> List[dict]:
    # anti-bot / challenge page detection
    if 'punish' in html or 'action":"deny' in html or len(html) < 5000:
        # likely blocked or session expired
        return []
    soup = BeautifulSoup(html, 'html.parser')
    items = []

    # 1) Structured JSON in script blocks (SSR pages)
    import re
    script_text = "\n".join(s.get_text(" ", strip=False) for s in soup.find_all('script'))
    for m in re.finditer(r'"offerId"\s*:\s*"?(\d{6,})"?.{0,600}?"(?:subject|simpleSubject|title)"\s*:\s*"([^"]+)"', script_text, re.S):
        oid = m.group(1)
        title = m.group(2)
        img_m = re.search(rf'"offerId"\s*:\s*"?{oid}"?.{{0,1400}}?"(?:image|imageUrl|picUrl|imageURI|mainPic)"\s*:\s*"([^"]+)"', script_text, re.S)
        price_m = re.search(rf'"offerId"\s*:\s*"?{oid}"?.{{0,1400}}?"(?:price|offerPrice|tradePrice|priceDisplay)"\s*:\s*"?([0-9]+(?:\.[0-9]+)?)"?', script_text, re.S)
        img = _normalize_image_url(img_m.group(1) if img_m else None)
        price = _normalize_price_value(price_m.group(1) if price_m else None)
        if oid and title:
            items.append({'offerId': oid, 'title': title, 'imageUrl': img, 'price': price})

    # 2) Generic anchor-based fallback
    for a in soup.select('a[href*="/offer/"]'):
        title = a.get_text(strip=True)
        img = None
        img_tag = a.find('img')
        if img_tag:
            img = img_tag.get('src') or img_tag.get('data-src')
        price = None
        price_el = a.select_one('.price')
        if price_el:
            price = price_el.get_text(strip=True)
        href = a.get('href')
        offer_id = None
        if href and '/offer/' in href:
            try:
                offer_id = href.split('/offer/')[1].split('.html')[0]
            except Exception:
                offer_id = None
        if title and img and offer_id:
            items.append({
                'offerId': offer_id,
                'title': title,
                'imageUrl': _normalize_image_url(img),
                'price': _normalize_price_value(price),
            })
    # deduplicate by offerId
    uniq = {}
    for it in items:
        uniq[it['offerId']] = it
    return list(uniq.values())


def _extract_keyword_from_url(inp: str) -> Optional[str]:
    try:
        p = urlparse(inp)
        qs = parse_qs(p.query)
        if 'keywords' in qs and qs['keywords']:
            return unquote(qs['keywords'][0])
        if 'key' in qs and qs['key']:
            return unquote(qs['key'][0])
    except Exception:
        return None
    return None

_last_request = 0

def throttle():
    global _last_request
    now = time.time()
    diff = now - _last_request
    if diff < REQUEST_THROTTLE_SEC:
        time.sleep(REQUEST_THROTTLE_SEC - diff)
    _last_request = time.time()

class ParseRequest(BaseModel):
    mode: str
    input: str
    page: Optional[int] = 1
    category: Optional[str] = "all"
    forceRefresh: Optional[bool] = False
    perPage: Optional[int] = None

class Item(BaseModel):
    offerId: str
    title: Optional[str] = None
    imageUrl: Optional[str] = None
    price: Optional[str] = None
    updatedAt: Optional[int] = None

class ParseResponse(BaseModel):
    ok: bool
    items: List[Item]
    nextPage: Optional[int] = None
    currentPage: Optional[int] = None
    totalItems: Optional[int] = None
    totalPages: Optional[int] = None
    totalDbItems: Optional[int] = None  # all items in DB (incl. without price)
    cursorUpdatedAt: Optional[int] = None
    cursorOfferId: Optional[str] = None
    hasMore: Optional[bool] = None
    error: Optional[str] = None


def _catalog_keywords(user_input: str, category: Optional[str]) -> List[str]:
    cat = (category or "all").strip().lower()
    cat_keywords = CATEGORY_KEYWORDS.get(cat, CATEGORY_KEYWORDS["all"])
    q = (user_input or "").strip()
    if not q or q.lower() in {"all", "все", "*"}:
        return list(dict.fromkeys(cat_keywords))
    return list(dict.fromkeys([q] + cat_keywords + HOT_KEYWORDS_DEFAULT))


def _dedupe_items(items: List[dict]) -> List[dict]:
    uniq = {}
    for it in items or []:
        oid = it.get('offerId') if isinstance(it, dict) else None
        if oid:
            uniq[str(oid)] = it
    return list(uniq.values())


def _is_displayable_item(item: Optional[dict]) -> bool:
    if not isinstance(item, dict):
        return False
    oid = str(item.get('offerId') or '').strip()
    if not oid:
        return False
    title = str(item.get('title') or '').strip()
    if not title or title.lower().startswith('auto indexed'):
        return False
    if _is_generic_title(title):
        return False
    image = str(item.get('imageUrl') or '').strip()
    if not image:
        return False
    return True


def _db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(CATALOG_DB_FILE)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA journal_mode={SQLITE_JOURNAL_MODE}")
        conn.execute(f"PRAGMA synchronous={SQLITE_SYNCHRONOUS}")
        conn.execute(f"PRAGMA temp_store={SQLITE_TEMP_STORE}")
        conn.execute(f"PRAGMA cache_size=-{SQLITE_CACHE_KB}")
        conn.execute("PRAGMA wal_autocheckpoint=2000")
        conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    except Exception:
        pass
    return conn


def _db_connect_read(prefer_snapshot: bool = True) -> sqlite3.Connection:
    use_snapshot = bool(
        prefer_snapshot
        and CATALOG_RO_SNAPSHOT_ENABLED
        and _catalog_ro_snapshot_ready
        and os.path.exists(CATALOG_DB_RO_FILE)
    )
    target = CATALOG_DB_RO_FILE if use_snapshot else CATALOG_DB_FILE
    if use_snapshot:
        conn = sqlite3.connect(f"file:{target}?mode=ro", uri=True)
    else:
        conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA temp_store={SQLITE_TEMP_STORE}")
        conn.execute(f"PRAGMA cache_size=-{SQLITE_CACHE_KB}")
        conn.execute(f"PRAGMA busy_timeout={SQLITE_BUSY_TIMEOUT_MS}")
    except Exception:
        pass
    return conn


def _refresh_catalog_ro_snapshot_once() -> bool:
    global _catalog_ro_snapshot_ready, _catalog_ro_snapshot_last_at, _catalog_ro_snapshot_last_error
    if not CATALOG_RO_SNAPSHOT_ENABLED:
        return False
    with _catalog_ro_snapshot_lock:
        src = None
        dst = None
        try:
            src = _db_connect()
            dst = sqlite3.connect(CATALOG_DB_RO_FILE)
            src.backup(dst)
            dst.commit()
            _catalog_ro_snapshot_ready = True
            _catalog_ro_snapshot_last_at = time.time()
            _catalog_ro_snapshot_last_error = None
            return True
        except Exception as e:
            _catalog_ro_snapshot_last_error = str(e)
            return False
        finally:
            try:
                if dst:
                    dst.close()
            except Exception:
                pass
            try:
                if src:
                    src.close()
            except Exception:
                pass


def _catalog_ro_snapshot_worker_loop() -> None:
    while True:
        if _should_defer_background_work():
            time.sleep(0.08)
            continue
        try:
            _refresh_catalog_ro_snapshot_once()
        except Exception:
            pass
        time.sleep(CATALOG_RO_SNAPSHOT_INTERVAL_SEC)


def _start_catalog_ro_snapshot_worker() -> None:
    global _catalog_ro_snapshot_worker_started
    if _catalog_ro_snapshot_worker_started or (not CATALOG_RO_SNAPSHOT_ENABLED):
        return
    _catalog_ro_snapshot_worker_started = True
    _refresh_catalog_ro_snapshot_once()
    threading.Thread(target=_catalog_ro_snapshot_worker_loop, daemon=True).start()


# ── Frontier task queue functions ─────────────────────────────────────────────

def _frontier_push_task(
    task_type: str,
    payload: dict,
    priority: float = 1.0,
    delay_sec: int = 0,
) -> int:
    """Insert a new pending crawl task. Returns new task id."""
    now = int(time.time())
    conn = _db_connect()
    try:
        cur = conn.execute(
            "INSERT INTO crawl_tasks "
            "(task_type, payload, priority, status, attempts, next_run_at, created_at, updated_at) "
            "VALUES (?, ?, ?, 'pending', 0, ?, ?, ?)",
            (task_type, json.dumps(payload, ensure_ascii=False), priority, now + delay_sec, now, now),
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _frontier_claim_task(
    worker_id: int,
    task_types: Optional[List[str]] = None,
    page_one_only: bool = False,
) -> Optional[dict]:
    """Atomically claim the highest-priority due task. Returns task dict or None."""
    now = int(time.time())
    conn = _db_connect()
    try:
        # Flash workers only handle page-1 tasks so newest items are found first
        page_filter = (
            " AND (CAST(json_extract(payload, '$.page') AS INTEGER) = 1 "
            "      OR json_extract(payload, '$.page') IS NULL) "
            if page_one_only else ""
        )
        if task_types:
            placeholders = ",".join("?" * len(task_types))
            row = conn.execute(
                f"SELECT id, task_type, payload, priority, attempts "
                f"FROM crawl_tasks "
                f"WHERE status IN ('pending','failed') "
                f"  AND next_run_at <= ? "
                f"  AND task_type IN ({placeholders}) "
                f"{page_filter}"
                f"ORDER BY priority DESC, next_run_at ASC LIMIT 1",
                [now, *task_types],
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT id, task_type, payload, priority, attempts "
                "FROM crawl_tasks "
                f"WHERE status IN ('pending','failed') AND next_run_at <= ? "
                f"{page_filter}"
                "ORDER BY priority DESC, next_run_at ASC LIMIT 1",
                (now,),
            ).fetchone()
        if not row:
            return None
        task_id, ttype, payload_str, prio, attempts = row
        conn.execute(
            "UPDATE crawl_tasks "
            "SET status='running', attempts=attempts+1, updated_at=? "
            "WHERE id=?",
            (now, task_id),
        )
        conn.execute(
            "INSERT INTO crawl_events (task_id, worker_id, event_type, detail, ts) "
            "VALUES (?, ?, 'started', NULL, ?)",
            (task_id, worker_id, now),
        )
        conn.commit()
        return {
            "id": task_id,
            "task_type": ttype,
            "payload": json.loads(payload_str or "{}"),
            "priority": prio,
            "attempts": attempts + 1,
        }
    finally:
        conn.close()


def _frontier_complete_task(task_id: int, found_count: int = 0) -> None:
    now = int(time.time())
    conn = _db_connect()
    try:
        conn.execute(
            "UPDATE crawl_tasks SET status='done', updated_at=? WHERE id=?",
            (now, task_id),
        )
        conn.execute(
            "INSERT INTO crawl_events (task_id, worker_id, event_type, detail, ts) "
            "VALUES (?, -1, 'done', ?, ?)",
            (task_id, json.dumps({"found": found_count}), now),
        )
        conn.commit()
    finally:
        conn.close()


def _frontier_fail_task(task_id: int, error: str, base_retry_sec: int = 300) -> None:
    now = int(time.time())
    conn = _db_connect()
    try:
        row = conn.execute(
            "SELECT attempts FROM crawl_tasks WHERE id=?", (task_id,)
        ).fetchone()
        attempts = int(row[0]) if row else 1
        if attempts >= FRONTIER_TASK_MAX_ATTEMPTS:
            new_status = "abandoned"
            retry_at = now
        else:
            new_status = "failed"
            retry_at = now + base_retry_sec * attempts  # exponential-ish back-off
        conn.execute(
            "UPDATE crawl_tasks SET status=?, next_run_at=?, updated_at=? WHERE id=?",
            (new_status, retry_at, now, task_id),
        )
        conn.execute(
            "INSERT INTO crawl_events (task_id, worker_id, event_type, detail, ts) "
            "VALUES (?, -1, 'failed', ?, ?)",
            (task_id, error[:512], now),
        )
        conn.commit()
    finally:
        conn.close()


def _frontier_reschedule_as_pending(task_id: int, delay_sec: int) -> None:
    """Re-open a 'done' task so it gets re-executed after delay_sec (rescan)."""
    now = int(time.time())
    conn = _db_connect()
    try:
        conn.execute(
            "UPDATE crawl_tasks "
            "SET status='pending', attempts=0, next_run_at=?, updated_at=? "
            "WHERE id=?",
            (now + delay_sec, now, task_id),
        )
        conn.commit()
    finally:
        conn.close()


def _frontier_queue_depth() -> dict:
    """Return {status: count} for the crawl_tasks table."""
    conn = _db_connect_read()
    try:
        rows = conn.execute(
            "SELECT status, COUNT(*) FROM crawl_tasks GROUP BY status"
        ).fetchall()
        return {r[0]: r[1] for r in rows}
    finally:
        conn.close()


# Extended Chinese keyword list for broader 1688 coverage
_FRONTIER_EXTRA_CN_KEYWORDS = [
    # 服装鞋帽
    "女装", "男装", "童装", "运动服", "外套", "裤子", "裙子", "内衣",
    "女鞋", "男鞋", "童鞋", "运动鞋", "凉鞋", "拖鞋", "靴子",
    # 箱包
    "女包", "男包", "背包", "行李箱", "钱包", "腰包",
    # 数码电子
    "手机", "平板", "笔记本", "耳机", "充电器", "数据线", "移动电源",
    "智能手表", "音响", "摄像头", "路由器", "键盘", "鼠标",
    # 家居家装
    "家具", "灯具", "床品", "窗帘", "厨具", "卫浴", "收纳", "地毯",
    "沙发", "餐桌", "衣柜", "书架", "镜子",
    # 美容护肤
    "护肤品", "化妆品", "口红", "面膜", "洗发水", "香水", "指甲油",
    # 食品饮料
    "零食", "茶叶", "咖啡", "干果", "调味品",
    # 母婴用品
    "婴儿用品", "玩具", "奶粉", "童车", "尿布",
    # 运动户外
    "健身器材", "户外用品", "自行车", "帐篷", "登山包",
    # 汽车用品
    "汽车配件", "车载充电器", "汽车香水", "轮胎", "车垫",
    # 工业五金
    "工具", "五金配件", "电动工具", "螺丝", "焊接",
    # 农业园艺
    "园艺用品", "花盆", "种子", "肥料",
    # 文具办公
    "文具", "办公用品", "打印机", "复印纸", "笔记本文具",
    # 宠物
    "宠物用品", "狗粮", "猫粮", "宠物玩具", "猫砂",
]


def _seed_frontier_from_keywords() -> None:
    """Populate the frontier queue from HOT_KEYWORDS + CN keywords + CATEGORY_KEYWORDS (idempotent)."""
    global _frontier_seeded
    with _frontier_seed_lock:
        if _frontier_seeded:
            return
        # Check if any tasks already exist to avoid double-seeding on restart
        conn = _db_connect_read()
        try:
            existing = conn.execute("SELECT COUNT(*) FROM crawl_tasks").fetchone()[0]
        finally:
            conn.close()
        if existing > 0:
            _frontier_seeded = True
            logging.info(f"frontier already has {existing} tasks, skipping seed")
            # Expand to full coverage in background if we have fewer tasks than ideal
            if existing < 15000:
                threading.Thread(target=_frontier_expand_coverage, daemon=True).start()
            return

        all_kw = list(dict.fromkeys(
            (_catalog_all_keywords() or list(HOT_KEYWORDS_DEFAULT))
            + _FRONTIER_EXTRA_CN_KEYWORDS
        ))
        seeded = 0
        # Keyword sweep: 60 pages per keyword, priority by freshness
        for i, kw in enumerate(all_kw):
            for page in range(1, 61):
                priority = 3.0 if page == 1 else (2.5 if page <= 3 else (2.0 if page <= 10 else 1.0))
                _frontier_push_task(
                    "keyword",
                    {"keyword": kw, "page": page},
                    priority=priority,
                    delay_sec=0,
                )
                seeded += 1
        # Category sweep: 40 pages per category
        for cat in CATEGORY_KEYWORDS.keys():
            for page in range(1, 41):
                priority = 2.5 if page == 1 else (2.0 if page <= 3 else 1.5)
                _frontier_push_task(
                    "category",
                    {"category": cat, "page": page},
                    priority=priority,
                )
                seeded += 1
        _frontier_seeded = True
        logging.info(f"frontier seeded with {seeded} tasks from {len(all_kw)} keywords + {len(CATEGORY_KEYWORDS)} categories")


def _frontier_expand_coverage() -> None:
    """Add missing pages/keywords to an already-seeded frontier (run once at startup if tasks < 15k)."""
    try:
        all_kw = list(dict.fromkeys(
            (_catalog_all_keywords() or list(HOT_KEYWORDS_DEFAULT))
            + _FRONTIER_EXTRA_CN_KEYWORDS
        ))
        conn = _db_connect_read()
        try:
            existing_payloads = set(
                row[0] for row in conn.execute(
                    "SELECT payload FROM crawl_tasks WHERE task_type='keyword'"
                ).fetchall()
            )
        finally:
            conn.close()
        added = 0
        for kw in all_kw:
            for page in range(1, 61):
                key = json.dumps({"keyword": kw, "page": page}, ensure_ascii=False, separators=(',', ':'))
                if key not in existing_payloads:
                    priority = 3.0 if page == 1 else (2.5 if page <= 3 else (2.0 if page <= 10 else 1.0))
                    _frontier_push_task("keyword", {"keyword": kw, "page": page}, priority=priority)
                    added += 1
        for cat in CATEGORY_KEYWORDS.keys():
            for page in range(1, 41):
                key = json.dumps({"category": cat, "page": page}, ensure_ascii=False, separators=(',', ':'))
                if key not in existing_payloads:
                    priority = 2.5 if page == 1 else 1.5
                    _frontier_push_task("category", {"category": cat, "page": page}, priority=priority)
                    added += 1
        if added:
            logging.info(f"frontier expanded: +{added} tasks added")
    except Exception as e:
        logging.warning(f"frontier_expand_coverage failed: {e}")


# ── Frontier discovery workers ────────────────────────────────────────────────

def _frontier_discovery_worker_loop(worker_id: int) -> None:
    """Pull tasks from the frontier queue and run network discovery scans."""
    # Workers 0..(FRONTIER_FLASH_WORKERS-1) only claim page-1 tasks so newest
    # listings appear on the site within minutes of being listed on 1688.
    is_flash_worker = worker_id < FRONTIER_FLASH_WORKERS
    proxy_url = _choose_worker_proxy(worker_id)
    profile = _choose_worker_profile(worker_id)
    _jina_last_call = 0.0  # Track last jina call for rate-limiting
    while True:
        # Yield if UI is under read pressure
        if _should_pause_heavy_worker(worker_id):
            time.sleep(0.08)
            proxy_url = _choose_worker_proxy(worker_id)
            profile = _choose_worker_profile(worker_id)
            continue

        task: Optional[dict] = None
        try:
            task = _frontier_claim_task(
                worker_id,
                task_types=["keyword", "category", "seller"],
                page_one_only=is_flash_worker,
            )
            if task is None:
                time.sleep(1.0)
                continue

            task_id = task["id"]
            task_type = task["task_type"]
            payload = task["payload"]
            found_items: List[dict] = []

            if task_type == "keyword":
                kw = str(payload.get("keyword", "")).strip()
                page = max(1, int(payload.get("page", 1)))
                if kw:
                    # fast=True: skip slow HTML/jina fallbacks inside mtop_search.
                    # If empty, the tiered rescan will retry in 5–30 min.
                    # We trade completeness for speed: 8s/task vs 173s/task.
                    try:
                        found_items = mtop_search(
                            kw, page, fast=True,
                            proxy_url=proxy_url, profile_headers=profile,
                        ) or []
                    except Exception:
                        pass
                    # Direct jina fallback only (no keyword loops, ~3s)
                    # Rate-limited: wait if last jina call was < FRONTIER_JINA_MIN_INTERVAL_SEC ago
                    if not found_items:
                        _jina_wait = FRONTIER_JINA_MIN_INTERVAL_SEC - (time.time() - _jina_last_call)
                        if _jina_wait > 0:
                            time.sleep(_jina_wait)
                        try:
                            found_items = _extract_search_items_from_jina_search(
                                kw, page=page, timeout_sec=6, limit=CATALOG_PAGE_SIZE,
                            ) or []
                            _jina_last_call = time.time()
                        except Exception:
                            pass
                    if proxy_url:
                        _mark_proxy_success(proxy_url)

            elif task_type == "category":
                cat = str(payload.get("category", "all"))
                page = max(1, int(payload.get("page", 1)))
                # Pick one representative keyword for this category and scan it fast
                cat_kws = CATEGORY_KEYWORDS.get(cat, CATEGORY_KEYWORDS["all"])
                cat_kw = cat_kws[page % len(cat_kws)] if cat_kws else "all"
                try:
                    found_items = mtop_search(
                        cat_kw, page, fast=True,
                        proxy_url=proxy_url, profile_headers=profile,
                    ) or []
                except Exception:
                    pass
                if not found_items:
                    _jina_wait = FRONTIER_JINA_MIN_INTERVAL_SEC - (time.time() - _jina_last_call)
                    if _jina_wait > 0:
                        time.sleep(_jina_wait)
                    try:
                        found_items = _extract_search_items_from_jina_search(
                            cat_kw, page=page, timeout_sec=6, limit=CATALOG_PAGE_SIZE,
                        ) or []
                        _jina_last_call = time.time()
                    except Exception:
                        pass
                if proxy_url:
                    _mark_proxy_success(proxy_url)

            elif task_type == "seller":
                # seller shop scan – placeholder for future implementation
                found_items = []

            upserted = 0
            if found_items:
                try:
                    upserted = _db_upsert_items(
                        found_items, source=f"frontier_w{worker_id}"
                    )
                except Exception as e:
                    logging.warning(f"frontier upsert failed worker={worker_id}: {e}")
                # feed enrichment queue
                try:
                    _enqueue_items_for_enrichment(found_items)
                except Exception:
                    pass

            _frontier_complete_task(task_id, found_count=upserted or len(found_items))

            # Tiered rescan delay: page 1 rechecked every 5 min so new listings
            # appear on the site fast; deeper pages rechecked progressively less
            try:
                page = int(task["payload"].get("page", 1))
                if page == 1:
                    rescan_delay = FRONTIER_RESCAN_PAGE1_SEC    # 5 min
                elif page <= 3:
                    rescan_delay = FRONTIER_RESCAN_PAGE3_SEC    # 30 min
                elif page <= 10:
                    rescan_delay = FRONTIER_RESCAN_PAGE10_SEC   # 3 h
                else:
                    rescan_delay = FRONTIER_RESCAN_DELAY_SEC    # 2 days
                _frontier_reschedule_as_pending(task_id, delay_sec=rescan_delay)
            except Exception:
                pass

        except Exception as e:
            if proxy_url:
                _mark_proxy_failure(proxy_url, reason=str(e))
            if task:
                try:
                    _frontier_fail_task(task["id"], str(e)[:256])
                except Exception:
                    pass
            time.sleep(1.0)

        time.sleep(0.05)


def _start_frontier_workers() -> None:
    global _frontier_worker_started
    if _frontier_worker_started or FRONTIER_WORKERS == 0:
        return
    _frontier_worker_started = True
    try:
        _seed_frontier_from_keywords()
    except Exception as e:
        logging.warning(f"frontier seed failed: {e}")
    for wid in range(FRONTIER_WORKERS):
        threading.Thread(
            target=_frontier_discovery_worker_loop,
            args=(wid,),
            daemon=True,
        ).start()
    logging.info(f"launched {FRONTIER_WORKERS} frontier discovery workers")


def _db_init() -> None:
    conn = _db_connect()
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS catalog_items (
                offer_id TEXT PRIMARY KEY,
                title TEXT,
                image_url TEXT,
                price TEXT,
                source TEXT,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_catalog_updated_at ON catalog_items(updated_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_catalog_updated_offer ON catalog_items(updated_at ASC, offer_id ASC)")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS crawl_tasks (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                task_type    TEXT    NOT NULL,
                payload      TEXT    NOT NULL DEFAULT '{}',
                priority     REAL    NOT NULL DEFAULT 1.0,
                status       TEXT    NOT NULL DEFAULT 'pending',
                attempts     INTEGER NOT NULL DEFAULT 0,
                next_run_at  INTEGER NOT NULL DEFAULT 0,
                created_at   INTEGER NOT NULL,
                updated_at   INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_crawl_tasks_queue "
            "ON crawl_tasks(status, next_run_at, priority)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS crawl_events (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id     INTEGER,
                worker_id   INTEGER,
                event_type  TEXT    NOT NULL,
                detail      TEXT,
                ts          INTEGER NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_crawl_events_ts ON crawl_events(ts DESC)")
        conn.commit()
    finally:
        conn.close()


def _mark_catalog_read_activity() -> None:
    global _catalog_hot_read_until
    now = time.time()
    _catalog_read_events.append(now)
    _catalog_hot_read_until = max(float(_catalog_hot_read_until or 0.0), now + CATALOG_READ_PRIORITY_WINDOW_SEC)


def _catalog_ui_pressure_level() -> int:
    now = time.time()
    cutoff = now - 5.0
    while _catalog_read_events and _catalog_read_events[0] < cutoff:
        _catalog_read_events.popleft()
    recent = len(_catalog_read_events)
    if recent >= 8:
        return 2
    if recent >= 3:
        return 1
    return 0


def _should_defer_background_work() -> bool:
    return time.time() < float(_catalog_hot_read_until or 0.0)


def _should_pause_heavy_worker(worker_id: int) -> bool:
    if not _should_defer_background_work():
        return False
    pressure = _catalog_ui_pressure_level()
    if pressure >= 2:
        return worker_id > 0
    if pressure >= 1:
        return worker_id > 1
    return False


def _db_upsert_items(items: List[dict], source: str = "pool") -> int:
    rows = []
    now_ts = int(time.time())
    for it in items or []:
        oid = str(it.get('offerId') or '').strip()
        if not oid:
            continue
        rows.append((
            oid,
            (it.get('title') or '')[:512],
            (it.get('imageUrl') or '')[:2048],
            (str(it.get('price')) if it.get('price') is not None else ''),
            source,
            now_ts,
        ))
    if not rows:
        return 0
    conn = _db_connect()
    try:
        conn.executemany(
            """
            INSERT INTO catalog_items (offer_id, title, image_url, price, source, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(offer_id) DO UPDATE SET
                title      = CASE WHEN COALESCE(TRIM(excluded.title), '') <> ''
                                  THEN excluded.title
                                  ELSE catalog_items.title END,
                image_url  = CASE WHEN COALESCE(TRIM(excluded.image_url), '') <> ''
                                  THEN excluded.image_url
                                  ELSE catalog_items.image_url END,
                price      = CASE WHEN COALESCE(TRIM(excluded.price), '') <> ''
                                       AND CAST(REPLACE(TRIM(excluded.price), ',', '.') AS REAL) > 0
                                  THEN excluded.price
                                  ELSE catalog_items.price END,
                source     = excluded.source,
                updated_at = excluded.updated_at
            """,
            rows,
        )
        conn.commit()
        upserted = len(rows)
        if upserted > 0:
            # Expire hot page cache so newly inserted items appear on the site
            # within the next cache refresh (a few seconds) instead of up to 45s.
            with _db_catalog_page_cache_lock:
                _db_catalog_page_cache['cached_at'] = 0
            # Keep count cache stable under heavy writer load.
            now = time.time()
            with _db_count_cache_lock:
                c_at = float(_db_count_cache.get('cached_at', 0) or 0)
                if (now - c_at) >= 20.0:
                    _db_count_cache.update({'total': 0, 'priced': 0, 'cached_at': 0})
        return upserted
    finally:
        conn.close()


def _db_count_items() -> int:
    conn = _db_connect_read(prefer_snapshot=True)
    try:
        row = conn.execute("SELECT COUNT(*) AS c FROM catalog_items").fetchone()
        return int(row['c'] if row else 0)
    finally:
        conn.close()


def _db_get_numeric_offer_samples(limit: int = 300) -> List[int]:
    conn = _db_connect()
    try:
        rows = conn.execute(
            """
            SELECT offer_id
            FROM catalog_items
            WHERE offer_id GLOB '[0-9]*'
            ORDER BY updated_at DESC
            LIMIT ?
            """,
            (max(10, int(limit or 10)),),
        ).fetchall()
        out: List[int] = []
        for r in rows:
            try:
                out.append(int(str(r['offer_id']).strip()))
            except Exception:
                continue
        return out
    finally:
        conn.close()


def _db_get_numeric_offer_bounds() -> Optional[tuple]:
    conn = _db_connect()
    try:
        row = conn.execute(
            """
            SELECT MIN(CAST(offer_id AS INTEGER)) AS mn,
                   MAX(CAST(offer_id AS INTEGER)) AS mx
            FROM catalog_items
            WHERE offer_id GLOB '[0-9]*'
            """
        ).fetchone()
        if not row:
            return None
        mn = row['mn']
        mx = row['mx']
        if mn is None or mx is None:
            return None
        return (int(mn), int(mx))
    finally:
        conn.close()


def _generate_offer_id_candidates(limit: int = CATALOG_IDSCAN_BATCH) -> List[str]:
    seeds = _db_get_numeric_offer_samples(limit=max(120, int(limit or 1) * 3))
    bounds = _db_get_numeric_offer_bounds()
    # Dense neighborhood around known IDs usually yields better hit-rate
    # than wide random jumps under anti-bot constraints.
    local_deltas = list(range(1, 81))
    deltas = [1, 2, 3, 5, 8, 13, 21, 34, 55, 89, 144, 233, 377, 610, 987, 1597, 2584, 4096, 8192, 16384]
    out: List[str] = []
    seen = set()

    target = max(1, int(limit or 1))

    # Stage 1: close-range scan around freshest IDs.
    for s in seeds[:max(40, min(1000, len(seeds)))]:
        for d in local_deltas:
            for cand in (s + d, s - d):
                if cand <= 0:
                    continue
                cs = str(cand)
                if cs in seen:
                    continue
                seen.add(cs)
                out.append(cs)
                if len(out) >= target:
                    return out

    for s in seeds:
        for d in deltas:
            for cand in (s + d, s - d):
                if cand <= 0:
                    continue
                cs = str(cand)
                if cs in seen:
                    continue
                seen.add(cs)
                out.append(cs)
                if len(out) >= target:
                    return out

    if bounds:
        mn, mx = bounds
        lo = max(1, mn - 2_000_000)
        hi = max(lo + 1, mx + 2_000_000)
        while len(out) < target:
            cand = str(random.randint(lo, hi))
            if cand in seen:
                continue
            seen.add(cand)
            out.append(cand)

    # Stage 4: aggressively explore wide offerId space to maximize unique inserts.
    # This is intentionally broad to prioritize growth speed over hit quality.
    while len(out) < target:
        cand = str(random.randint(100000000000, 999999999999))
        if cand in seen:
            continue
        seen.add(cand)
        out.append(cand)

    return out[:target]


def _idscan_mtop_patch(offer_id: str, timeout_sec: float = CATALOG_IDSCAN_MTOP_TIMEOUT_SEC) -> Optional[dict]:
    holder = {'patch': None}

    def _run() -> None:
        try:
            result = fetch_offer(offer_id)
            holder['patch'] = _extract_offer_brief_from_mtop(offer_id, result)
        except Exception:
            holder['patch'] = None

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    t.join(max(1.0, float(timeout_sec or 1.5)))
    if t.is_alive():
        return None
    return holder.get('patch') if isinstance(holder.get('patch'), dict) else None


def _catalog_idscan_worker_loop(worker_id: int) -> None:
    while True:
        if _should_pause_heavy_worker(worker_id):
            time.sleep(0.08)
            continue
        tested = 0
        accepted = 0
        mtop_fallback_used = 0
        real_hits = 0
        added_rows: List[dict] = []

        try:
            candidates = _generate_offer_id_candidates(limit=CATALOG_IDSCAN_BATCH)
        except Exception:
            candidates = []

        for oid in candidates:
            if (tested % 24 == 0) and _should_defer_background_work():
                time.sleep(0.06)
            tested += 1
            if tested % 10 == 0:
                with _catalog_expand_lock:
                    _catalog_idscan_stats['lastRunAt'] = int(time.time())
                    _catalog_idscan_stats['tested'] = int(_catalog_idscan_stats.get('tested', 0)) + 10
            stall_fast_index = (not CATALOG_FAST_INDEX_ENABLED) and CATALOG_IDSCAN_ADAPTIVE_FAST_INDEX_ON_STALL and (tested >= CATALOG_IDSCAN_ADAPTIVE_FAST_INDEX_MIN_TESTED) and (real_hits == 0)
            adaptive_fast_index = bool(CATALOG_FAST_INDEX_ENABLED) or stall_fast_index
            if stall_fast_index:
                added_rows.append({
                    'offerId': oid,
                    'title': f'Auto indexed {oid}',
                    'imageUrl': None,
                    'price': None,
                })
                accepted += 1
                continue
            try:
                # Keep this path lightweight and autonomous.
                patch = _extract_offer_brief_from_jina_offer(oid, timeout_sec=CATALOG_IDSCAN_JINA_TIMEOUT_SEC)
                if (not patch) and (mtop_fallback_used < CATALOG_IDSCAN_MTOP_FALLBACK_LIMIT_PER_CYCLE):
                    mtop_fallback_used += 1
                    patch = _idscan_mtop_patch(oid, timeout_sec=CATALOG_IDSCAN_MTOP_TIMEOUT_SEC)
                if not patch:
                    if adaptive_fast_index:
                        added_rows.append({
                            'offerId': oid,
                            'title': f'Auto indexed {oid}',
                            'imageUrl': None,
                            'price': None,
                        })
                        accepted += 1
                    continue

                title = patch.get('title')
                image = patch.get('imageUrl')
                price = patch.get('price')
                # Keep throughput high: accept partial cards if at least title or image is present.
                if (not title) and (not image):
                    continue

                added_rows.append({
                    'offerId': oid,
                    'title': title,
                    'imageUrl': _normalize_image_url(image),
                    'price': _normalize_price_value(price),
                })
                accepted += 1
                real_hits += 1
            except Exception:
                if adaptive_fast_index:
                    try:
                        added_rows.append({
                            'offerId': oid,
                            'title': f'Auto indexed {oid}',
                            'imageUrl': None,
                            'price': None,
                        })
                        accepted += 1
                    except Exception:
                        pass
                continue

        last_added = 0
        if added_rows:
            try:
                last_added = _db_upsert_items(added_rows, source='id_scan')
            except Exception:
                last_added = 0

        with _catalog_expand_lock:
            _catalog_idscan_stats['lastRunAt'] = int(time.time())
            # If tested was counted incrementally above, only add the remainder.
            _catalog_idscan_stats['tested'] = int(_catalog_idscan_stats.get('tested', 0)) + int(tested % 10)
            _catalog_idscan_stats['accepted'] = int(_catalog_idscan_stats.get('accepted', 0)) + int(accepted)
            _catalog_idscan_stats['lastAdded'] = int(last_added)
            _catalog_idscan_stats['lastMtopFallbackUsed'] = int(mtop_fallback_used)

        sleep_for = CATALOG_IDSCAN_SLEEP_SEC
        try:
            if _db_count_items() >= CATALOG_MIN_GOAL:
                sleep_for = max(CATALOG_IDSCAN_SLEEP_SEC, 8)
        except Exception:
            pass
        time.sleep(sleep_for)


def _start_catalog_idscan_workers() -> None:
    global _catalog_idscan_started
    if _catalog_idscan_started or (not CATALOG_IDSCAN_ENABLED):
        return
    _catalog_idscan_started = True
    for wid in range(CATALOG_IDSCAN_WORKERS):
        threading.Thread(target=_catalog_idscan_worker_loop, args=(wid,), daemon=True).start()


def _catalog_idscan_boost_once(max_candidates: int = 1200) -> dict:
    candidates = _generate_offer_id_candidates(limit=max(100, int(max_candidates or 100)))
    tested = 0
    accepted = 0
    mtop_fallback_used = 0
    real_hits = 0
    rows: List[dict] = []
    for oid in candidates:
        tested += 1
        stall_fast_index = (not CATALOG_FAST_INDEX_ENABLED) and CATALOG_IDSCAN_ADAPTIVE_FAST_INDEX_ON_STALL and (tested >= CATALOG_IDSCAN_ADAPTIVE_FAST_INDEX_MIN_TESTED) and (real_hits == 0)
        adaptive_fast_index = bool(CATALOG_FAST_INDEX_ENABLED) or stall_fast_index
        if stall_fast_index:
            rows.append({
                'offerId': oid,
                'title': f'Auto indexed {oid}',
                'imageUrl': None,
                'price': None,
            })
            accepted += 1
            continue
        try:
            patch = _extract_offer_brief_from_jina_offer(oid, timeout_sec=CATALOG_IDSCAN_JINA_TIMEOUT_SEC)
            if (not patch) and (mtop_fallback_used < CATALOG_IDSCAN_MTOP_FALLBACK_LIMIT_PER_CYCLE):
                mtop_fallback_used += 1
                patch = _idscan_mtop_patch(oid, timeout_sec=CATALOG_IDSCAN_MTOP_TIMEOUT_SEC)
            if not patch:
                if adaptive_fast_index:
                    rows.append({
                        'offerId': oid,
                        'title': f'Auto indexed {oid}',
                        'imageUrl': None,
                        'price': None,
                    })
                    accepted += 1
                continue
            if (not patch.get('title')) and (not patch.get('imageUrl')):
                continue
            rows.append({
                'offerId': oid,
                'title': patch.get('title'),
                'imageUrl': _normalize_image_url(patch.get('imageUrl')),
                'price': _normalize_price_value(patch.get('price')),
            })
            accepted += 1
            real_hits += 1
        except Exception:
            if adaptive_fast_index:
                try:
                    rows.append({
                        'offerId': oid,
                        'title': f'Auto indexed {oid}',
                        'imageUrl': None,
                        'price': None,
                    })
                    accepted += 1
                except Exception:
                    pass
            continue
    upserted = 0
    if rows:
        try:
            upserted = _db_upsert_items(rows, source='id_scan_boost')
        except Exception:
            upserted = 0
    with _catalog_expand_lock:
        _catalog_idscan_stats['lastRunAt'] = int(time.time())
        _catalog_idscan_stats['tested'] = int(_catalog_idscan_stats.get('tested', 0)) + int(tested)
        _catalog_idscan_stats['accepted'] = int(_catalog_idscan_stats.get('accepted', 0)) + int(accepted)
        _catalog_idscan_stats['lastAdded'] = int(upserted)
        _catalog_idscan_stats['lastMtopFallbackUsed'] = int(mtop_fallback_used)
    return {
        'tested': tested,
        'accepted': accepted,
        'upserted': upserted,
    }


def _catalog_boost_start(max_candidates: int = 1200) -> str:
    job_id = str(uuid.uuid4())
    with _catalog_boost_lock:
        _catalog_boost_jobs[job_id] = {
            'jobId': job_id,
            'running': True,
            'startedAt': int(time.time()),
            'finishedAt': None,
            'result': None,
            'error': None,
        }

    def _worker():
        try:
            res = _catalog_idscan_boost_once(max_candidates=max_candidates)
            with _catalog_boost_lock:
                st = _catalog_boost_jobs.get(job_id) or {}
                st.update({
                    'running': False,
                    'finishedAt': int(time.time()),
                    'result': res,
                })
                _catalog_boost_jobs[job_id] = st
        except Exception as e:
            with _catalog_boost_lock:
                st = _catalog_boost_jobs.get(job_id) or {}
                st.update({
                    'running': False,
                    'finishedAt': int(time.time()),
                    'error': str(e),
                })
                _catalog_boost_jobs[job_id] = st

    threading.Thread(target=_worker, daemon=True).start()
    return job_id


def _db_count_priced_items() -> int:
    conn = _db_connect_read(prefer_snapshot=True)
    try:
        row = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM catalog_items
            WHERE COALESCE(TRIM(title), '') <> ''
              AND title NOT LIKE 'Auto indexed%'
              AND COALESCE(TRIM(image_url), '') <> ''
              AND COALESCE(TRIM(price), '') <> ''
            """
        ).fetchone()
        return int(row['c'] if row else 0)
    finally:
        conn.close()


def _db_get_catalog_items_cached() -> List[dict]:
    """Return cached list of visible catalog items with image and price."""
    def _refresh_sync() -> List[dict]:
        conn = _db_connect_read(prefer_snapshot=True)
        try:
            rows = conn.execute(
                """
                SELECT offer_id, title, image_url, price, updated_at
                FROM catalog_items
                WHERE COALESCE(TRIM(title), '') <> ''
                  AND COALESCE(TRIM(image_url), '') <> ''
                  AND COALESCE(TRIM(price), '') <> ''
                ORDER BY updated_at ASC, offer_id ASC
                LIMIT ?
                """,
                (CATALOG_FAST_PAGE_MAX_ROWS,),
            ).fetchall()
            items_local = [
                {
                    'offerId': r['offer_id'],
                    'title': r['title'] or None,
                    'imageUrl': r['image_url'] or None,
                    'price': r['price'] or None,
                    'updatedAt': int(r['updated_at'] or 0),
                }
                for r in rows
                if not str(r['title'] or '').lower().startswith('auto indexed')
            ]
        finally:
            conn.close()
        with _db_catalog_page_cache_lock:
            _db_catalog_page_cache.update({'items': items_local, 'cached_at': time.time()})
        return items_local

    def _refresh_async_if_needed() -> None:
        global _db_catalog_page_cache_refreshing
        with _db_catalog_page_cache_lock:
            if _db_catalog_page_cache_refreshing:
                return
            _db_catalog_page_cache_refreshing = True

        def _worker() -> None:
            global _db_catalog_page_cache_refreshing
            try:
                _refresh_sync()
            except Exception:
                pass
            finally:
                with _db_catalog_page_cache_lock:
                    _db_catalog_page_cache_refreshing = False

        threading.Thread(target=_worker, daemon=True).start()

    now = time.time()
    with _db_catalog_page_cache_lock:
        cached_at = float(_db_catalog_page_cache.get('cached_at', 0) or 0)
        cached_items = list(_db_catalog_page_cache.get('items', []) or [])

    if cached_items and (now - cached_at) < _db_catalog_page_cache_ttl:
        return cached_items
    if cached_items:
        _refresh_async_if_needed()
        return cached_items
    return _refresh_sync()


def _db_get_counts_cached() -> tuple:
    """Get (total_items, priced_items) with a short TTL cache."""
    now = time.time()
    with _db_count_cache_lock:
        cached_at = float(_db_count_cache.get('cached_at', 0) or 0)
        if (now - cached_at) < _db_count_cache_ttl:
            return (int(_db_count_cache.get('total', 0)), int(_db_count_cache.get('priced', 0)))
    try:
        total = _db_count_items()
        conn = _db_connect_read(prefer_snapshot=True)
        try:
            row = conn.execute(
                """
                SELECT COUNT(*) AS c
                FROM catalog_items
                WHERE COALESCE(TRIM(title), '') <> ''
                  AND COALESCE(TRIM(image_url), '') <> ''
                  AND COALESCE(TRIM(price), '') <> ''
                """
            ).fetchone()
            priced = int(row['c'] if row else 0)
        finally:
            conn.close()
    except Exception:
        with _db_count_cache_lock:
            return (int(_db_count_cache.get('total', 0)), int(_db_count_cache.get('priced', 0)))
    with _db_count_cache_lock:
        _db_count_cache.update({'total': int(total), 'priced': int(priced), 'cached_at': now})
    return (int(total), int(priced))


def _db_get_page(page: int, per_page: int) -> List[dict]:
    safe_page = max(1, int(page or 1))
    size = max(1, int(per_page or CATALOG_PAGE_SIZE))
    offset = (safe_page - 1) * size
    items = _db_get_catalog_items_cached()
    return items[offset:offset + size]


def _db_get_next_page_by_cursor(after_updated_at: Optional[int], after_offer_id: Optional[str], per_page: int) -> List[dict]:
    size = max(1, int(per_page or CATALOG_PAGE_SIZE))
    items = _db_get_catalog_items_cached()
    if not items:
        return []

    if after_updated_at is None or not str(after_offer_id or '').strip():
        return items[:size]

    after_ts = int(after_updated_at)
    after_id = str(after_offer_id)
    start_idx = len(items)
    for idx, it in enumerate(items):
        it_ts = int(it.get('updatedAt') or 0)
        it_id = str(it.get('offerId') or '')
        if it_ts > after_ts or (it_ts == after_ts and it_id > after_id):
            start_idx = idx
            break
    if start_idx >= len(items):
        return []
    return items[start_idx:start_idx + size]


def _sync_fill_catalog_minimum(min_items: int = CATALOG_MIN_VISIBLE_ITEMS, category: str = 'all') -> int:
    """Best-effort sync fill so first catalog page is never tiny."""
    target = max(1, int(min_items or CATALOG_MIN_VISIBLE_ITEMS))
    try:
        current = _db_count_items()
    except Exception:
        current = 0
    if current >= target:
        return current

    merged: List[dict] = []
    seen = set()
    max_pages = max(CATALOG_SYNC_FILL_PAGES, (target // max(1, CATALOG_PAGE_SIZE)) + 2)

    for p in range(1, max_pages + 1):
        try:
            batch = _collect_catalog_items(
                user_input='all',
                page=p,
                category=category,
                per_page=max(CATALOG_PAGE_SIZE, target),
            )
        except Exception:
            batch = []
        for it in batch or []:
            oid = it.get('offerId') if isinstance(it, dict) else None
            if not oid or oid in seen:
                continue
            seen.add(oid)
            merged.append(it)
        if (current + len(merged)) >= target:
            break

    if merged:
        try:
            _db_upsert_items(merged, source='sync_min_fill')
        except Exception as e:
            logging.warning(f"sync minimum fill db upsert failed: {e}")
        try:
            _set_catalog_pool(merged[:max(target, CATALOG_PAGE_SIZE)], merge_existing=True)
        except Exception:
            pass

    try:
        return _db_count_items()
    except Exception:
        return current + len(merged)


def _sync_fill_catalog_minimum_async(min_items: int = CATALOG_MIN_VISIBLE_ITEMS, category: str = 'all') -> None:
    try:
        threading.Thread(
            target=_sync_fill_catalog_minimum,
            kwargs={'min_items': min_items, 'category': category},
            daemon=True,
        ).start()
    except Exception:
        pass


def _rebuild_catalog_pool(max_items: int = CATALOG_POOL_TARGET) -> List[dict]:
    """Build a large in-memory catalog from multiple sources.

    This is still best-effort and cannot represent the full 1688 inventory,
    but it dramatically increases the visible set compared to single-page pulls.
    """
    target = max(500, int(max_items or CATALOG_POOL_TARGET))
    merged: List[dict] = []
    seen = set()

    all_kw: List[str] = []
    for values in CATEGORY_KEYWORDS.values():
        all_kw.extend(values)
    all_kw.extend(HOT_KEYWORDS_DEFAULT)
    keywords = list(dict.fromkeys([k for k in all_kw if k]))
    if not keywords:
        keywords = list(HOT_KEYWORDS_DEFAULT)

    start_ts = time.time()
    max_guest_pages = 180

    def _push(batch: List[dict]) -> None:
        for item in batch or []:
            oid = item.get('offerId')
            if not oid or oid in seen:
                continue
            seen.add(oid)
            merged.append(item)

    for p in range(1, max_guest_pages + 1):
        # stop conditions: enough data or time budget
        if len(merged) >= target:
            break
        if (time.time() - start_ts) > 70:
            break

        try:
            _push(_guest_items_for_page(page=p, per_page=72))
        except Exception as e:
            logging.warning(f"catalog pool guest page {p} failed: {e}")

        if len(merged) >= target:
            break

        # rotate a window of keywords to widen coverage
        if keywords:
            base = (p - 1) % len(keywords)
            window = [keywords[(base + i) % len(keywords)] for i in range(min(8, len(keywords)))]
        else:
            window = []

        kw_page = ((p - 1) % 6) + 1
        for kw in window:
            if len(merged) >= target:
                break
            try:
                _push(mtop_search(kw, kw_page))
            except Exception:
                pass

            # Periodically add HTML fallback probes for extra diversity.
            if p % 3 == 0:
                try:
                    _push(parse_search_html(scrape_search(kw, kw_page)))
                except Exception:
                    pass

    # 2.5) High-frequency public channel sweep (best practical source).
    if len(merged) < target:
        for _ in range(50):
            if len(merged) >= target:
                break
            if (time.time() - start_ts) > 110:
                break
            try:
                variant = LIST_DOORS_VARIANTS[_ % len(LIST_DOORS_VARIANTS)]
                j = _guest_mtop_post('mtop.cbu.pc.home.midcontrol.listDoors', variant, v='1.0', method='GET', timeout_sec=8)
                _push(_guest_items_from_list_doors(j.get('data', {})))
            except Exception:
                pass

    # 3) Category/page expansion pass.
    if len(merged) < target:
        for cat in CATEGORY_KEYWORDS.keys():
            for p in range(1, 16):
                if len(merged) >= target:
                    break
                if (time.time() - start_ts) > 120:
                    break
                try:
                    _push(_collect_catalog_items(user_input='all', page=p, category=cat, per_page=CATALOG_PAGE_SIZE))
                except Exception as e:
                    logging.warning(f"catalog category pass failed cat={cat} p={p}: {e}")
            if len(merged) >= target:
                break

    # 4) Deep browser crawl over real search pages.
    if len(merged) < target:
        for kw in keywords[:8]:
            if len(merged) >= target:
                break
            if (time.time() - start_ts) > 170:
                break
            try:
                _push(_playwright_collect_search_items(keyword=kw, start_page=1, max_pages=18))
            except Exception as e:
                logging.warning(f"catalog playwright crawl failed kw={kw}: {e}")

    merged = _dedupe_items(merged)
    if not merged:
        return [DUMMY_ITEM.copy()]
    return merged[:target]


def _catalog_pool_state() -> dict:
    with _catalog_pool_lock:
        return {
            'size': len(_catalog_pool),
            'updatedAt': _catalog_pool_updated_at,
            'building': _catalog_pool_building,
            'buildStartedAt': _catalog_pool_build_started_at,
        }


def _catalog_pool_needs_refresh() -> bool:
    global _catalog_pool_building
    st = _catalog_pool_state()
    age = (time.time() - st['updatedAt']) if st['updatedAt'] else 10**9
    if st['building'] and st['buildStartedAt'] and (time.time() - st['buildStartedAt']) > CATALOG_BUILD_STUCK_SEC:
        logging.warning("catalog build marked as stuck; resetting building flag")
        with _catalog_pool_lock:
            _catalog_pool_building = False
    return st['size'] < CATALOG_POOL_MIN_READY or age > CATALOG_POOL_TTL_SEC


def _load_catalog_pool_from_file() -> None:
    global _catalog_pool, _catalog_pool_updated_at
    try:
        if not os.path.exists(CATALOG_POOL_FILE):
            return
        with open(CATALOG_POOL_FILE, 'r', encoding='utf-8') as f:
            payload = json.load(f)
        items = payload.get('items', []) if isinstance(payload, dict) else []
        ts = payload.get('updatedAt', 0) if isinstance(payload, dict) else 0
        if not isinstance(items, list):
            return
        with _catalog_pool_lock:
            _catalog_pool = _dedupe_items(items)
            _catalog_pool_updated_at = float(ts or 0) or time.time()
    except Exception as e:
        logging.warning(f"failed to load catalog pool file: {e}")


def _save_catalog_pool_to_file(items: List[dict], updated_at: float) -> None:
    try:
        payload = {
            'updatedAt': updated_at,
            'size': len(items),
            'items': items,
        }
        with open(CATALOG_POOL_FILE, 'w', encoding='utf-8') as f:
            json.dump(payload, f, ensure_ascii=False)
    except Exception as e:
        logging.warning(f"failed to save catalog pool file: {e}")


def _set_catalog_pool(items: List[dict], merge_existing: bool = True) -> None:
    global _catalog_pool, _catalog_pool_updated_at
    with _catalog_pool_lock:
        base = list(_catalog_pool) if merge_existing else []
        _catalog_pool = _dedupe_items(base + (items or []))
        _catalog_pool_updated_at = time.time()
        snapshot = list(_catalog_pool)
        ts = _catalog_pool_updated_at
    _save_catalog_pool_to_file(snapshot, ts)
    try:
        _db_upsert_items(snapshot, source='pool')
    except Exception as e:
        logging.warning(f"db upsert from pool failed: {e}")


def _build_catalog_pool_sync(max_items: int = CATALOG_POOL_TARGET) -> None:
    global _catalog_pool_building, _catalog_pool_build_started_at
    with _catalog_pool_lock:
        _catalog_pool_building = True
        _catalog_pool_build_started_at = time.time()
    try:
        items = _rebuild_catalog_pool(max_items=max_items)
        _set_catalog_pool(items, merge_existing=True)
    finally:
        with _catalog_pool_lock:
            _catalog_pool_building = False
            _catalog_pool_build_started_at = 0.0


def _build_catalog_pool_async(max_items: int = CATALOG_POOL_TARGET) -> bool:
    global _catalog_pool_building, _catalog_pool_build_started_at
    with _catalog_pool_lock:
        if _catalog_pool_building:
            return False
        _catalog_pool_building = True
        _catalog_pool_build_started_at = time.time()

    def _worker():
        global _catalog_pool_building, _catalog_pool_build_started_at
        try:
            items = _rebuild_catalog_pool(max_items=max_items)
            _set_catalog_pool(items, merge_existing=True)
        except Exception as e:
            logging.exception(f"catalog pool async build failed: {e}")
        finally:
            with _catalog_pool_lock:
                _catalog_pool_building = False
                _catalog_pool_build_started_at = 0.0

    threading.Thread(target=_worker, daemon=True).start()
    return True


def _ensure_catalog_pool(force: bool = False, sync: bool = False, max_items: int = CATALOG_POOL_TARGET) -> None:
    if sync:
        _build_catalog_pool_sync(max_items=max_items)
        return
    if force or _catalog_pool_needs_refresh():
        _build_catalog_pool_async(max_items=max_items)


def _catalog_all_keywords() -> List[str]:
    words: List[str] = []
    for vals in CATEGORY_KEYWORDS.values():
        words.extend(vals)
    words.extend(HOT_KEYWORDS_DEFAULT)
    return list(dict.fromkeys([w for w in words if w]))


def _load_catalog_cursors_from_file() -> None:
    global _catalog_expand_page_cursor, _catalog_expand_category_cursor, _catalog_expand_keyword_cursor
    global _catalog_exhaustive_page_cursor, _catalog_exhaustive_keyword_cursor
    try:
        if not os.path.exists(CATALOG_CURSOR_FILE):
            return
        with open(CATALOG_CURSOR_FILE, 'r', encoding='utf-8') as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return
        with _catalog_expand_lock:
            _catalog_expand_page_cursor = max(1, int(data.get('expandPageCursor', _catalog_expand_page_cursor)))
            _catalog_expand_category_cursor = max(0, int(data.get('expandCategoryCursor', _catalog_expand_category_cursor)))
            _catalog_expand_keyword_cursor = max(0, int(data.get('expandKeywordCursor', _catalog_expand_keyword_cursor)))
            _catalog_exhaustive_page_cursor = max(1, int(data.get('exhaustivePageCursor', _catalog_exhaustive_page_cursor)))
            _catalog_exhaustive_keyword_cursor = max(0, int(data.get('exhaustiveKeywordCursor', _catalog_exhaustive_keyword_cursor)))
    except Exception as e:
        logging.warning(f"failed to load catalog cursors: {e}")
        try:
            if os.path.exists(CATALOG_CURSOR_FILE):
                os.replace(CATALOG_CURSOR_FILE, f"{CATALOG_CURSOR_FILE}.corrupt")
        except Exception:
            pass


def _save_catalog_cursors_if_due(force: bool = False, min_interval_sec: int = 5) -> None:
    global _catalog_cursor_last_saved_at
    now = time.time()
    if not force and (now - _catalog_cursor_last_saved_at) < max(1, int(min_interval_sec)):
        return
    with _catalog_expand_lock:
        payload = {
            'savedAt': int(now),
            'expandPageCursor': _catalog_expand_page_cursor,
            'expandCategoryCursor': _catalog_expand_category_cursor,
            'expandKeywordCursor': _catalog_expand_keyword_cursor,
            'exhaustivePageCursor': _catalog_exhaustive_page_cursor,
            'exhaustiveKeywordCursor': _catalog_exhaustive_keyword_cursor,
        }
        try:
            tmp_file = f"{CATALOG_CURSOR_FILE}.tmp"
            with open(tmp_file, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_file, CATALOG_CURSOR_FILE)
            _catalog_cursor_last_saved_at = now
        except Exception as e:
            logging.warning(f"failed to save catalog cursors: {e}")


def _proxy_state_snapshot() -> dict:
    with _catalog_expand_lock:
        snap = {}
        for proxy, row in _catalog_proxy_state.items():
            snap[proxy] = {
                'ok': int(row.get('ok', 0)),
                'fails': int(row.get('fails', 0)),
                'lastFailAt': int(row.get('lastFailAt', 0) or 0),
                'cooldownUntil': int(row.get('cooldownUntil', 0) or 0),
            }
        return snap


def _mark_proxy_success(proxy_url: Optional[str]) -> None:
    if not proxy_url:
        return
    with _catalog_expand_lock:
        row = _catalog_proxy_state.get(proxy_url, {})
        row['ok'] = int(row.get('ok', 0)) + 1
        row['fails'] = max(0, int(row.get('fails', 0)) - 1)
        row['lastOkAt'] = int(time.time())
        row['cooldownUntil'] = int(row.get('cooldownUntil', 0)) if int(row.get('fails', 0)) > 0 else 0
        _catalog_proxy_state[proxy_url] = row


def _mark_proxy_failure(proxy_url: Optional[str], reason: str = '') -> None:
    if not proxy_url:
        return
    with _catalog_expand_lock:
        row = _catalog_proxy_state.get(proxy_url, {})
        fails = int(row.get('fails', 0)) + 1
        now_ts = int(time.time())
        row['fails'] = fails
        row['lastFailAt'] = now_ts
        row['lastReason'] = (reason or '')[:160]
        cooldown = CATALOG_PROXY_FAIL_COOLDOWN_SEC
        if fails >= CATALOG_PROXY_MAX_FAILS:
            cooldown = CATALOG_PROXY_FAIL_COOLDOWN_SEC * 3
        row['cooldownUntil'] = now_ts + cooldown
        _catalog_proxy_state[proxy_url] = row


def _choose_worker_proxy(worker_id: int) -> Optional[str]:
    pools: List[str] = []
    if _catalog_proxy_pool:
        pools.extend([p for p in _catalog_proxy_pool if p])

    # Fallback to auto proxy pool so workers are not stuck direct-only.
    if AUTO_PROXY_ENABLED:
        try:
            _refresh_auto_proxy_pool(force=False)
            with _auto_proxy_lock:
                pools.extend(list(_auto_proxy_pool[:AUTO_PROXY_MAX_TRIES * 4]))
        except Exception:
            pass

    pools = list(dict.fromkeys(pools))
    if not pools:
        return None
    now_ts = int(time.time())
    candidates = []
    with _catalog_expand_lock:
        for p in pools:
            row = _catalog_proxy_state.get(p, {})
            cooldown_until = int(row.get('cooldownUntil', 0) or 0)
            if cooldown_until > now_ts:
                continue
            candidates.append((p, int(row.get('fails', 0))))
    if not candidates:
        return None
    min_fail = min(f for _, f in candidates)
    stable = [p for p, f in candidates if f == min_fail]
    if not stable:
        return None
    return stable[worker_id % len(stable)]


def _choose_worker_profile(worker_id: int) -> dict:
    if not _catalog_profile_pool:
        return {}
    return _catalog_profile_pool[worker_id % len(_catalog_profile_pool)]


def _scheduler_pick_sources(pick_count: int = CATALOG_SOURCE_PICK_COUNT) -> List[str]:
    with _catalog_expand_lock:
        keys = list(_catalog_scheduler_state.keys())
        # keep minimal non-zero chance for exploration.
        weights = [max(0.15, float(_catalog_scheduler_state[k].get('score', 1.0))) for k in keys]

    selected: List[str] = []
    pick_total = max(1, min(pick_count, len(keys)))
    while len(selected) < pick_total:
        candidate = random.choices(keys, weights=weights, k=1)[0]
        if candidate not in selected:
            selected.append(candidate)
    return selected


def _scheduler_record(source: str, added: int) -> None:
    with _catalog_expand_lock:
        row = _catalog_scheduler_state.get(source)
        if not row:
            return
        row['runs'] = int(row.get('runs', 0)) + 1
        row['added'] = int(row.get('added', 0)) + max(0, int(added or 0))
        # efficiency = avg added per run, smoothed + exploration floor.
        avg = row['added'] / max(1, row['runs'])
        row['score'] = max(0.15, round(0.7 * float(row.get('score', 1.0)) + 0.3 * avg, 4))


def _scheduler_snapshot() -> dict:
    with _catalog_expand_lock:
        snap = {}
        for name, row in _catalog_scheduler_state.items():
            snap[name] = {
                'runs': int(row.get('runs', 0)),
                'added': int(row.get('added', 0)),
                'score': float(row.get('score', 1.0)),
            }
        return snap


def _set_worker_status(worker_id: int, **kwargs) -> None:
    with _catalog_expand_lock:
        st = _catalog_worker_stats.get(worker_id, {})
        st.update(kwargs)
        st['workerId'] = worker_id
        _catalog_worker_stats[worker_id] = st


def _next_exhaustive_targets(batch_size: int) -> List[tuple]:
    """Return deterministic (keyword, page) targets for full sequential sweep."""
    global _catalog_exhaustive_page_cursor, _catalog_exhaustive_keyword_cursor
    keywords = _catalog_all_keywords() or ["товары"]
    targets: List[tuple] = []
    take = max(1, int(batch_size))
    with _catalog_expand_lock:
        for _ in range(take):
            kw = keywords[_catalog_exhaustive_keyword_cursor % len(keywords)]
            page = _catalog_exhaustive_page_cursor
            targets.append((kw, page))

            _catalog_exhaustive_page_cursor += 1
            if _catalog_exhaustive_page_cursor > CATALOG_EXHAUSTIVE_MAX_PAGE:
                _catalog_exhaustive_page_cursor = 1
                _catalog_exhaustive_keyword_cursor = (_catalog_exhaustive_keyword_cursor + 1) % len(keywords)
    _save_catalog_cursors_if_due()
    return targets


def _catalog_background_expand_once(worker_id: int, batch_steps: Optional[int] = None, exhaustive_pages_per_step: Optional[int] = None) -> int:
    """Incrementally expand DB using rotating sources chosen by scheduler."""
    global _catalog_expand_page_cursor, _catalog_expand_category_cursor, _catalog_expand_keyword_cursor
    pool_building = bool(_catalog_pool_state().get('building'))
    if _catalog_pool_state().get('building'):
        _set_worker_status(
            worker_id,
            lastRunAt=int(time.time()),
            lastAdded=0,
            source='pool_building',
            phase='running',
        )

    categories = list(CATEGORY_KEYWORDS.keys()) or ['all']
    keywords = _catalog_all_keywords()
    step_count = max(1, int(batch_steps or CATALOG_AUTOBUILD_BATCH_STEPS))
    exhaustive_step_count = max(1, int(exhaustive_pages_per_step or CATALOG_EXHAUSTIVE_PAGES_PER_STEP))
    has_auth_session = bool(_fallback_cookies.get('_m_h5_tk') or _fallback_cookies.get('tfstk'))
    if has_auth_session:
        # Max-speed mode: authenticated workers focus on deterministic exhaustive sweep.
        selected_sources = ['exhaustive_scan']
    else:
        selected_sources = _scheduler_pick_sources(CATALOG_SOURCE_PICK_COUNT)
        if 'exhaustive_scan' not in selected_sources:
            selected_sources.append('exhaustive_scan')
    proxy_url = _choose_worker_proxy(worker_id)
    profile = _choose_worker_profile(worker_id)
    profile_name = profile.get('name', f'profile-{worker_id}')
    _set_worker_status(
        worker_id,
        lastRunAt=int(time.time()),
        source=(','.join(selected_sources) + (',pool_building' if pool_building else '')),
        proxy=proxy_url,
        profile=profile_name,
        phase='running',
    )

    merged: List[dict] = []
    seen = set()

    def _push(batch: List[dict], source: str) -> int:
        before = len(merged)
        for it in batch or []:
            oid = it.get('offerId') if isinstance(it, dict) else None
            if not oid or oid in seen:
                continue
            seen.add(oid)
            merged.append(it)
        added = len(merged) - before
        _scheduler_record(source, added)
        return added

    with _catalog_expand_lock:
        base_page = _catalog_expand_page_cursor
        base_cat = _catalog_expand_category_cursor
        base_kw = _catalog_expand_keyword_cursor

        _catalog_expand_page_cursor = ((_catalog_expand_page_cursor + step_count - 1) % CATALOG_EXPAND_MAX_PAGE) + 1
        _catalog_expand_category_cursor = (_catalog_expand_category_cursor + step_count) % max(1, len(categories))
        _catalog_expand_keyword_cursor = (_catalog_expand_keyword_cursor + step_count) % max(1, len(keywords) or 1)
    _save_catalog_cursors_if_due()

    if not (has_auth_session and selected_sources == ['exhaustive_scan']):
        for i in range(step_count):
            cat = categories[(base_cat + i) % len(categories)]
            page = ((base_page + i - 1) % CATALOG_EXPAND_MAX_PAGE) + 1
            kw = keywords[(base_kw + i) % len(keywords)] if keywords else ""

            for source in selected_sources:
                try:
                    if source == 'category_scan':
                        added = _push(
                            _collect_catalog_items(
                                user_input='all',
                                page=page,
                                category=cat,
                                per_page=CATALOG_PAGE_SIZE,
                                proxy_url=proxy_url,
                                profile_headers=profile,
                            ),
                            source,
                        )
                        if proxy_url:
                            _mark_proxy_success(proxy_url)
                    elif source == 'keyword_scan' and kw:
                        kw_page = ((base_page + i - 1) % 40) + 1
                        _push(
                            mtop_search(
                                kw,
                                kw_page,
                                proxy_url=proxy_url,
                                profile_headers=profile,
                            ),
                            source,
                        )
                        if proxy_url:
                            _mark_proxy_success(proxy_url)
                    elif source == 'guest_scan' and not has_auth_session:
                        _push(
                            _guest_items_for_page(
                                page=page,
                                per_page=CATALOG_PAGE_SIZE,
                                proxy_url=proxy_url,
                                profile_headers=profile,
                            ),
                            source,
                        )
                        if proxy_url:
                            _mark_proxy_success(proxy_url)
                    elif source == 'variant_sweep' and not has_auth_session:
                        variant = LIST_DOORS_VARIANTS[(base_page + i + worker_id) % len(LIST_DOORS_VARIANTS)]
                        j = _guest_mtop_post(
                            'mtop.cbu.pc.home.midcontrol.listDoors',
                            variant,
                            v='1.0',
                            method='GET',
                            timeout_sec=8,
                            proxy_url=proxy_url,
                            profile_headers=profile,
                        )
                        _push(_guest_items_from_list_doors(j.get('data', {})), source)
                        if proxy_url:
                            _mark_proxy_success(proxy_url)
                except Exception as e:
                    if proxy_url:
                        _mark_proxy_failure(proxy_url, reason=str(e))
                    _scheduler_record(source, 0)

    if 'exhaustive_scan' in selected_sources:
        exhaustive_added = 0
        try:
            for kw, page in _next_exhaustive_targets(exhaustive_step_count):
                batch = mtop_search(
                    kw,
                    page,
                    proxy_url=proxy_url,
                    profile_headers=profile,
                )
                if not batch:
                    batch = _collect_catalog_items(
                        user_input=kw,
                        page=page,
                        category='all',
                        per_page=CATALOG_PAGE_SIZE,
                        proxy_url=proxy_url,
                        profile_headers=profile,
                    )
                added = _push(batch, 'exhaustive_scan')
                exhaustive_added += added
                if proxy_url:
                    _mark_proxy_success(proxy_url)
        except Exception as e:
            if proxy_url:
                _mark_proxy_failure(proxy_url, reason=f'exhaustive_scan_failed: {str(e)}')
        finally:
            # Always record exhaustive_scan to maintain proper stats
            _scheduler_record('exhaustive_scan', exhaustive_added)

    merged = _dedupe_items(merged)
    if not merged:
        _set_worker_status(
            worker_id,
            lastRunAt=int(time.time()),
            lastAdded=0,
            source=','.join(selected_sources),
            proxy=proxy_url,
            profile=profile_name,
            phase='done',
        )
        return 0

    try:
        upserted = _db_upsert_items(merged, source=f'background_worker_{worker_id}')
    except Exception as e:
        logging.warning(f"background db upsert failed worker={worker_id}: {e}")
        upserted = 0

    # keep a warm in-memory snapshot for instant first-page responses.
    try:
        _set_catalog_pool(merged[:CATALOG_POOL_TARGET], merge_existing=True)
    except Exception:
        pass

    _set_worker_status(
        worker_id,
        lastRunAt=int(time.time()),
        lastAdded=int(upserted),
        source=','.join(selected_sources),
        proxy=proxy_url,
        profile=profile_name,
        exhaustivePageCursor=_catalog_exhaustive_page_cursor,
        exhaustiveKeywordCursor=_catalog_exhaustive_keyword_cursor,
        phase='done',
    )
    return upserted


def _catalog_autobuild_worker_loop(worker_id: int) -> None:
    """Continuously expand catalog in the background (independent worker)."""
    jitter = 0.0
    while True:
        if _should_pause_heavy_worker(worker_id):
            time.sleep(0.08)
            continue
        try:
            _set_worker_status(worker_id, heartbeatAt=int(time.time()))
            db_count = _db_count_items()
            if CATALOG_HARD_TARGET_ITEMS > 0 and db_count >= CATALOG_HARD_TARGET_ITEMS:
                _set_worker_status(worker_id, phase='target_reached', lastError=None)
                time.sleep(CATALOG_AUTOBUILD_INTERVAL_SEC + jitter)
                continue
            if CATALOG_MAX_RUNTIME_SEC > 0 and _catalog_autobuild_started_at > 0:
                elapsed = int(time.time() - _catalog_autobuild_started_at)
                if elapsed >= CATALOG_MAX_RUNTIME_SEC:
                    _set_worker_status(worker_id, phase='time_limit_reached', lastError=None)
                    time.sleep(CATALOG_AUTOBUILD_INTERVAL_SEC + jitter)
                    continue
            if db_count < CATALOG_TARGET_SOFT:
                _catalog_background_expand_once(worker_id)
            if _catalog_pool_needs_refresh() and not _catalog_pool_state().get('building'):
                _build_catalog_pool_async(max_items=CATALOG_POOL_TARGET)
            _set_worker_status(worker_id, lastError=None)
        except Exception as e:
            logging.warning(f"catalog autobuild worker error id={worker_id}: {e}")
            _set_worker_status(worker_id, lastError=str(e), lastRunAt=int(time.time()))
        time.sleep(CATALOG_AUTOBUILD_INTERVAL_SEC + jitter)


def _start_catalog_autobuild() -> None:
    global _catalog_autobuild_started, _catalog_autobuild_started_at
    with _catalog_expand_lock:
        if _catalog_autobuild_started:
            return
        _catalog_autobuild_started = True
        _catalog_autobuild_started_at = time.time()
    for wid in range(CATALOG_WORKER_COUNT):
        _set_worker_status(wid, startedAt=int(time.time()), lastRunAt=None, lastAdded=0)
        threading.Thread(target=_catalog_autobuild_worker_loop, args=(wid,), daemon=True).start()


_load_catalog_pool_from_file()
_load_catalog_cursors_from_file()
_db_init()
_start_catalog_ro_snapshot_worker()
_start_auto_proxy_worker()
_start_catalog_autobuild()
_start_catalog_idscan_workers()
_start_offer_enrich_worker()
_start_offer_price_retry_worker()
_start_jina_price_fill_workers()
_start_frontier_workers()
try:
    _seed_price_retries_from_db(limit=500)
except Exception:
    pass


def _catalog_page_from_pool(page: int, per_page: int) -> List[dict]:
    safe_page = max(1, int(page or 1))
    size = max(1, int(per_page or CATALOG_PAGE_SIZE))
    start = (safe_page - 1) * size
    end = start + size
    with _catalog_pool_lock:
        snapshot = list(_catalog_pool)
    return snapshot[start:end]


def _collect_catalog_items(
    user_input: str,
    page: int,
    category: Optional[str],
    per_page: int = 36,
    proxy_url: Optional[str] = None,
    profile_headers: Optional[dict] = None,
) -> List[dict]:
    """Best-effort broad catalog aggregation.

    We cannot enumerate the entire 1688 inventory through public guest APIs,
    so we combine multiple rotating guest pulls and keyword attempts to return
    a much wider refreshed set per page.
    """
    safe_page = max(1, int(page or 1))
    target = max(12, int(per_page or 36))
    seen = set()
    merged: List[dict] = []

    def _push(batch: List[dict]) -> None:
        for item in batch or []:
            oid = item.get('offerId')
            if not oid or oid in seen:
                continue
            seen.add(oid)
            merged.append(item)

    has_auth_session = bool(_fallback_cookies.get('_m_h5_tk') or _fallback_cookies.get('tfstk'))

    # 1) Primary source: keyword-driven auth/jina/search attempts.
    for kw in _catalog_keywords(user_input, category):
        if len(merged) >= target:
            break
        try:
            _push(mtop_search(
                kw,
                safe_page,
                proxy_url=proxy_url,
                profile_headers=profile_headers,
            ))
        except Exception:
            pass
        if len(merged) >= target:
            break
        try:
            _push(_extract_search_items_from_jina_search(
                kw,
                page=safe_page,
                timeout_sec=8,
                limit=target,
            ))
        except Exception:
            pass
        if len(merged) >= target:
            break
        try:
            html = scrape_search(kw, safe_page)
            _push(parse_search_html(html))
        except Exception:
            pass

    # 2) Guest channels only as fallback when there is no authenticated session.
    if (not has_auth_session) and len(merged) < target:
        guest_rounds = min(4, 1 + safe_page)
        for i in range(guest_rounds):
            guest_page = safe_page + i
            try:
                _push(_guest_items_for_page(
                    page=guest_page,
                    per_page=target,
                    proxy_url=proxy_url,
                    profile_headers=profile_headers,
                ))
            except Exception as e:
                logging.warning(f"catalog guest round failed page={guest_page}: {e}")
            if len(merged) >= target:
                return merged[:target]

    if not merged:
        return [DUMMY_ITEM.copy()]
    return merged[:target]



def _playwright_collect_search_items(keyword: str, start_page: int = 1, max_pages: int = 20) -> List[dict]:
    """Collect search items by opening real search pages in Playwright.

    This path is slower than guest MTOP but can expose additional results that
    don't appear in the limited public guest feeds.
    """
    if not _playwright_can_run():
        return []

    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        _playwright_on_failure(e)
        return []

    kw = (keyword or '').strip()
    if not kw:
        return []

    seen = set()
    merged: List[dict] = []

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            ctx_kwargs = {
                'user_agent': (
                    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
                    '(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36'
                )
            }
            if os.path.exists(STORAGE_STATE):
                ctx_kwargs['storage_state'] = STORAGE_STATE
            ctx = browser.new_context(**ctx_kwargs)
            page = ctx.new_page()

            for pno in range(max(1, int(start_page)), max(1, int(start_page)) + max(1, int(max_pages))):
                url = (
                    "https://s.1688.com/selloffer/offer_search.htm"
                    f"?keywords={quote(kw)}&page={pno}"
                )
                try:
                    page.goto(url, wait_until='domcontentloaded', timeout=45000)
                    page.wait_for_timeout(1800)
                    html = page.content()
                except Exception:
                    continue

                batch = parse_search_html(html)
                for it in batch:
                    oid = it.get('offerId')
                    if not oid or oid in seen:
                        continue
                    seen.add(oid)
                    merged.append(it)

            ctx.close()
            browser.close()
        _playwright_on_success()
    except Exception as e:
        _playwright_on_failure(e)
        logging.warning(f"playwright collect failed for '{kw}': {e}")
        return []

    return merged

@app.get("/api/health")
def health():
    return {"ok": True}


# ---------------------------------------------------------------------------
# Cookie import endpoint — supports JSON and text/plain for no-cors browser send
# ---------------------------------------------------------------------------
class CookieImportRequest(BaseModel):
    cookies: list  # list of {name, value, domain, path, ...}


class CookieHeaderImportRequest(BaseModel):
    cookieHeader: str


def _save_imported_cookies(cookies: list) -> dict:
    global _fallback_cookies
    if not cookies:
        raise HTTPException(status_code=400, detail="No cookies provided")
    state = {"cookies": cookies}
    try:
        with open(STORAGE_STATE, 'w', encoding='utf-8') as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save state.json: {e}")
    # Update in-memory cookies directly (avoid race with background Playwright writes)
    _fallback_cookies = {c['name']: c['value'] for c in cookies if c.get('name')}
    ck_names = [c.get('name', '?') for c in cookies]
    has_session = bool(_fallback_cookies)
    logging.info(f"auth/import: saved {len(cookies)} cookies, session_valid={has_session}")
    return {"saved": len(cookies), "sessionValid": has_session, "cookieNames": ck_names}


def _parse_cookie_header_to_list(cookie_header: str, default_domain: str = ".1688.com") -> list:
    out = []
    for part in str(cookie_header or '').split(';'):
        part = part.strip()
        if (not part) or ('=' not in part):
            continue
        name, value = part.split('=', 1)
        name = name.strip()
        value = value.strip()
        if not name:
            continue
        out.append({
            "name": name,
            "value": value,
            "domain": default_domain,
            "path": "/",
            "expires": -1,
            "httpOnly": False,
            "secure": True,
            "sameSite": "Lax",
        })
    return out


@app.post("/api/auth/import-cookies")
async def auth_import_cookies(request: Request):
    """Import Playwright-style cookies payload.

    Payload:
    - application/json or text/plain JSON: {"cookies": [{name, value, ...}, ...]}
    """
    try:
        raw = await request.body()
        if not raw:
            raise HTTPException(status_code=400, detail="Empty body")
        payload = json.loads(raw.decode('utf-8', errors='ignore'))
        cookies = payload.get('cookies', []) if isinstance(payload, dict) else []
        return _save_imported_cookies(cookies)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid payload: {e}")


@app.post("/api/auth/import-cookie-header")
async def auth_import_cookie_header(request: Request):
    """Import raw Cookie header copied from browser devtools.

    Payload:
    - application/json or text/plain JSON: {"cookieHeader": "k1=v1; k2=v2; ..."}
    """
    try:
        raw = await request.body()
        if not raw:
            raise HTTPException(status_code=400, detail="Empty body")
        payload = json.loads(raw.decode('utf-8', errors='ignore'))
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Invalid payload format")
        cookie_header = str(payload.get('cookieHeader', '') or '')
        cookies = _parse_cookie_header_to_list(cookie_header)
        return _save_imported_cookies(cookies)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid payload: {e}")


@app.get("/api/catalog/status")
def catalog_status():
    # run stuck-check side effect so UI reflects real state.
    _catalog_pool_needs_refresh()
    st = _catalog_pool_state()
    age = int(time.time() - st['updatedAt']) if st['updatedAt'] else None
    build_age = int(time.time() - st['buildStartedAt']) if st.get('buildStartedAt') else None
    db_count = 0
    priced_count = 0
    auto_indexed_count = 0
    try:
        db_count = _db_count_items()
    except Exception:
        db_count = 0
    try:
        conn = _db_connect()
        row = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM catalog_items
            WHERE COALESCE(TRIM(price), '') <> ''
            """
        ).fetchone()
        priced_count = int(row['c'] if row else 0)
        conn.close()
    except Exception:
        priced_count = 0
    try:
        conn = _db_connect()
        row = conn.execute(
            """
            SELECT COUNT(*) AS c
            FROM catalog_items
            WHERE title LIKE 'Auto indexed%'
            """
        ).fetchone()
        auto_indexed_count = int(row['c'] if row else 0)
        conn.close()
    except Exception:
        auto_indexed_count = 0
    missing_count = max(0, int(db_count) - int(priced_count))
    goal_progress = 0.0
    soft_progress = 0.0
    if CATALOG_MIN_GOAL > 0:
        goal_progress = min(100.0, round((db_count / CATALOG_MIN_GOAL) * 100.0, 2))
    if CATALOG_TARGET_SOFT > 0:
        soft_progress = min(100.0, round((db_count / CATALOG_TARGET_SOFT) * 100.0, 2))
    scheduler = _scheduler_snapshot()
    with _catalog_expand_lock:
        workers = [
            _catalog_worker_stats[k]
            for k in sorted(_catalog_worker_stats.keys())
        ]
    proxy_state = _proxy_state_snapshot()
    with _auto_proxy_lock:
        auto_proxy_size = len(_auto_proxy_pool)
    proxy_cooling = len([1 for _, stp in proxy_state.items() if int(stp.get('cooldownUntil', 0) or 0) > int(time.time())])
    run_elapsed = int(time.time() - _catalog_autobuild_started_at) if _catalog_autobuild_started_at else 0

    # Track DB growth and compute ETA from observed throughput.
    now_ts = time.time()
    with _catalog_growth_lock:
        if (not _catalog_growth_samples) or (int(_catalog_growth_samples[-1][1]) != int(db_count)) or ((now_ts - float(_catalog_growth_samples[-1][0])) >= 5.0):
            _catalog_growth_samples.append((now_ts, int(db_count)))
        growth_samples = list(_catalog_growth_samples)

    throughput_items_per_min = 0.0
    eta_goal_sec = None
    eta_soft_sec = None
    if len(growth_samples) >= 2:
        t0, c0 = growth_samples[0]
        t1, c1 = growth_samples[-1]
        dt = max(1.0, float(t1) - float(t0))
        dc = int(c1) - int(c0)
        if dc > 0:
            throughput_items_per_min = (dc / dt) * 60.0
            if CATALOG_MIN_GOAL > int(db_count):
                eta_goal_sec = int(((CATALOG_MIN_GOAL - int(db_count)) / max(1e-9, throughput_items_per_min)) * 60.0)
            if CATALOG_TARGET_SOFT > int(db_count):
                eta_soft_sec = int(((CATALOG_TARGET_SOFT - int(db_count)) / max(1e-9, throughput_items_per_min)) * 60.0)

    return {
        "ok": True,
        "size": st['size'],
        "dbSize": db_count,
        "catalogMinGoal": CATALOG_MIN_GOAL,
        "pricedCount": priced_count,
        "missingPriceCount": missing_count,
        "priceCoveragePct": (round((priced_count / db_count) * 100.0, 2) if db_count else 0.0),
        "targetSoft": CATALOG_TARGET_SOFT,
        "hardTarget": CATALOG_HARD_TARGET_ITEMS,
        "maxRuntimeSec": CATALOG_MAX_RUNTIME_SEC,
        "runtimeElapsedSec": run_elapsed,
        "runtimeRemainingSec": (max(0, CATALOG_MAX_RUNTIME_SEC - run_elapsed) if CATALOG_MAX_RUNTIME_SEC > 0 else None),
        "throughputItemsPerMin": round(float(throughput_items_per_min), 2),
        "etaToGoalSec": eta_goal_sec,
        "etaToSoftSec": eta_soft_sec,
        "progressPct": goal_progress,
        "progressSoftPct": soft_progress,
        "workerCount": CATALOG_WORKER_COUNT,
        "workers": workers,
        "scheduler": scheduler,
        "exhaustive": {
            "maxPage": CATALOG_EXHAUSTIVE_MAX_PAGE,
            "pagesPerStep": CATALOG_EXHAUSTIVE_PAGES_PER_STEP,
            "pageCursor": _catalog_exhaustive_page_cursor,
            "keywordCursor": _catalog_exhaustive_keyword_cursor,
        },
        "proxyPoolSize": len(_catalog_proxy_pool),
        "proxyPoolEffectiveSize": int(len(_catalog_proxy_pool) + auto_proxy_size),
        "proxyCooling": proxy_cooling,
        "proxyState": proxy_state,
        "profilePoolSize": len(_catalog_profile_pool),
        "manualRefresh": {
            "running": _catalog_manual_refresh_running,
            **_catalog_manual_refresh_last_result,
        },
        "jinaFill": {
            "enabled": bool(JINA_PRICE_FILL_ENABLED),
            "workers": int(JINA_PRICE_FILL_WORKERS),
            "batch": int(JINA_PRICE_FILL_BATCH),
               "rateLimitBlocked": time.time() < _jina_rate_limit_state.get('blocked_until', 0),
               "rateLimitHits": int(_jina_rate_limit_state.get('hit_count', 0)),
        },
        "stubRepair": {
            **_stub_repair_snapshot(),
            "remaining": int(auto_indexed_count),
        },
        "idScan": {
            "enabled": bool(CATALOG_IDSCAN_ENABLED),
            "mode": str(CATALOG_IDSCAN_MODE),
            "workers": int(CATALOG_IDSCAN_WORKERS),
            "batch": int(CATALOG_IDSCAN_BATCH),
            "stats": dict(_catalog_idscan_stats),
        },
        "readPriority": {
            "windowSec": float(CATALOG_READ_PRIORITY_WINDOW_SEC),
            "active": _should_defer_background_work(),
            "pressure": int(_catalog_ui_pressure_level()),
            "hotUntil": int(_catalog_hot_read_until or 0),
        },
        "readSnapshot": {
            "enabled": bool(CATALOG_RO_SNAPSHOT_ENABLED),
            "ready": bool(_catalog_ro_snapshot_ready),
            "intervalSec": float(CATALOG_RO_SNAPSHOT_INTERVAL_SEC),
            "lastRefreshAt": int(_catalog_ro_snapshot_last_at or 0),
            "lastError": _catalog_ro_snapshot_last_error,
        },
        "scanTested": int(_catalog_idscan_stats.get('tested', 0)),
        "scanAccepted": int(_catalog_idscan_stats.get('accepted', 0)),
        "building": st['building'],
        "ageSeconds": age,
        "buildAgeSeconds": build_age,
    }


@app.post("/api/idscan/mode")
async def idscan_mode_set(request: Request):
    """Change idscan mode between quality and aggressive."""
    global CATALOG_IDSCAN_MODE, _mode_switch_time
    try:
        raw = await request.json() or {}
        new_mode = str(raw.get('mode', '')).strip().lower()
        if new_mode not in ('quality', 'aggressive'):
            return {'ok': False, 'error': 'invalid mode; must be quality or aggressive'}
        
        old_mode = CATALOG_IDSCAN_MODE
        if old_mode == new_mode:
            return {'ok': True, 'mode': str(CATALOG_IDSCAN_MODE), 'message': f'Already in {new_mode} mode'}
        
        now = time.time()
        
        # Record mode switch in history
        with _mode_history_lock:
            _mode_history.append({
                'timestamp': now,
                'fromMode': old_mode,
                'toMode': new_mode,
                'dbSize': len(list(_iter_all_db())),
                'stubsRemaining': int(_stub_repair_stats.get('remaining', 0)),
                'stubsRepaired': int(_stub_repair_stats.get('repaired', 0)),
                'errors': int(_stub_repair_stats.get('errors', 0)),
            })
        
        # Update statistics
        with _mode_statistics_lock:
            if old_mode in _mode_statistics:
                old_stat = _mode_statistics[old_mode]
                if old_stat['startedAt'] is not None and old_stat['endedAt'] is None:
                    old_stat['endedAt'] = now
                    elapsed = now - old_stat['startedAt']
                    old_stat['totalTimeSeconds'] += elapsed
            
            if new_mode in _mode_statistics:
                new_stat = _mode_statistics[new_mode]
                new_stat['switches'] += 1
                new_stat['startedAt'] = now
                new_stat['endedAt'] = None
        
        CATALOG_IDSCAN_MODE = new_mode
        os.environ['CATALOG_IDSCAN_MODE'] = new_mode
        _mode_switch_time = now
        
        logging.info(f"idscan mode changed from {old_mode} to {new_mode}")
        return {
            'ok': True,
            'mode': str(CATALOG_IDSCAN_MODE),
            'message': f'Mode changed from {old_mode} to {new_mode}',
            'history_size': len(_mode_history),
        }
    except Exception as e:
        logging.exception(f"Error switching mode: {e}")
        return {'ok': False, 'error': str(e)}


@app.get("/api/mode/history")
def mode_history():
    """Get history of mode switches with metrics snapshots."""
    with _mode_history_lock:
        return {
            'ok': True,
            'currentMode': str(CATALOG_IDSCAN_MODE),
            'history': list(_mode_history),
            'total': len(_mode_history),
        }


@app.get("/api/mode/stats")
def mode_stats():
    """Get comparative statistics for quality vs aggressive modes."""
    with _mode_statistics_lock:
        stats_copy = {
            'currentMode': str(CATALOG_IDSCAN_MODE),
            'timestamp': time.time(),
            'modes': {}
        }
        for mode, stat in _mode_statistics.items():
            stats_copy['modes'][mode] = {
                'switches': stat['switches'],
                'totalTimeSeconds': round(stat['totalTimeSeconds'], 2),
                'itemsProcessed': stat['itemsProcessed'],
                'itemsWithStubs': stat['itemsWithStubs'],
                'itemsRepaired': stat['itemsRepaired'],
                'errors': stat['errors'],
                'avgThroughputPerMin': round(stat['avgThroughputPerMin'], 2),
                'active': stat['startedAt'] is not None and stat['endedAt'] is None,
                'runningTimeSeconds': round(time.time() - stat['startedAt'], 2) if stat['startedAt'] else 0,
            }
    return stats_copy


@app.get("/api/mode/recommend")
def mode_recommend():
    """AI recommendation: which mode to use based on current metrics."""
    try:
        db_size = len(list(_iter_all_db()))
        total_items = max(1, db_size)
        stubs_remaining = int(_stub_repair_stats.get('remaining', 0))
        repair_errors = int(_stub_repair_stats.get('errors', 0))
        repair_rate = int(_stub_repair_stats.get('repaired', 0)) / max(1, int(_stub_repair_stats.get('processed', 0)))
        
        # Decision logic
        reasons = []
        recommend_mode = 'aggressive'
        score_aggressive = 0.0
        score_quality = 0.0
        
        # If many stubs remain, aggressive is better for discovery
        if stubs_remaining > 5000:
            score_aggressive += 40
            reasons.append(f'Many stubs remain ({stubs_remaining})')
        
        # If repair rate is high, continue aggressive
        if repair_rate > 0.7:
            score_aggressive += 30
            reasons.append('High repair rate - keep discovering')
        else:
            score_quality += 20
            reasons.append('Low repair rate - quality mode safer')
        
        # If high error rate, switch to quality
        if repair_errors > 100:
            score_quality += 50
            reasons.append(f'High errors ({repair_errors}) - slow down')
        
        # If DB is small, aggressive growth is good
        if total_items < 1000:
            score_aggressive += 25
            reasons.append('DB still growing - keep aggressive')
        elif total_items > 10000:
            score_quality += 20
            reasons.append('DB is large - consolidate quality')
        
        recommend_mode = 'aggressive' if score_aggressive >= score_quality else 'quality'
        
        return {
            'ok': True,
            'recommendedMode': recommend_mode,
            'currentMode': str(CATALOG_IDSCAN_MODE),
            'scoreAggressive': round(score_aggressive, 2),
            'scoreQuality': round(score_quality, 2),
            'reasons': reasons,
            'metrics': {
                'dbSize': total_items,
                'stubsRemaining': stubs_remaining,
                'repairErrors': repair_errors,
                'repairRate': round(repair_rate, 3),
            }
        }
    except Exception as e:
        logging.exception(f"Error in mode recommendation: {e}")
        return {
            'ok': False,
            'recommendedMode': 'aggressive',
            'error': str(e),
        }


@app.post("/api/mode/reset-stats")
async def mode_reset_stats(request: Request):
    """Reset detailed statistics (but keep history)."""
    try:
        with _mode_statistics_lock:
            for mode in _mode_statistics:
                _mode_statistics[mode]['itemsProcessed'] = 0
                _mode_statistics[mode]['itemsWithStubs'] = 0
                _mode_statistics[mode]['itemsRepaired'] = 0
                _mode_statistics[mode]['errors'] = 0
                _mode_statistics[mode]['avgThroughputPerMin'] = 0.0
        
        logging.info("Mode statistics reset")
        return {'ok': True, 'message': 'Statistics reset'}
    except Exception as e:
        logging.exception(f"Error resetting stats: {e}")
        return {'ok': False, 'error': str(e)}


# ── Coverage + frontier management endpoints ──────────────────────────────────

@app.get("/api/catalog/coverage")
def catalog_coverage():
    """Return crawl coverage metrics and frontier queue statistics."""
    now = int(time.time())
    today_start = now - 86400
    conn = _db_connect_read()
    try:
        total_items = conn.execute("SELECT COUNT(*) FROM catalog_items").fetchone()[0]
        priced_items = conn.execute(
            "SELECT COUNT(*) FROM catalog_items "
            "WHERE COALESCE(TRIM(price), '') <> '' AND price <> '0'"
        ).fetchone()[0]
        added_today = conn.execute(
            "SELECT COUNT(*) FROM catalog_items WHERE updated_at >= ?", (today_start,)
        ).fetchone()[0]
        done_today = 0
        failed_today = 0
        try:
            done_today = conn.execute(
                "SELECT COUNT(*) FROM crawl_events WHERE event_type='done' AND ts >= ?",
                (today_start,),
            ).fetchone()[0]
            failed_today = conn.execute(
                "SELECT COUNT(*) FROM crawl_events WHERE event_type='failed' AND ts >= ?",
                (today_start,),
            ).fetchone()[0]
            task_rows = conn.execute(
                "SELECT task_type, status, COUNT(*) FROM crawl_tasks GROUP BY task_type, status"
            ).fetchall()
        except Exception:
            task_rows = []
    finally:
        conn.close()

    task_stats: dict = {}
    for ttype, tstatus, cnt in task_rows:
        task_stats.setdefault(ttype, {})[tstatus] = cnt

    price_pct = round(priced_items / total_items * 100, 1) if total_items > 0 else 0.0
    return JSONResponse({
        "ok": True,
        "catalog": {
            "total": total_items,
            "priced": priced_items,
            "priceCoveragePct": price_pct,
            "addedToday": added_today,
        },
        "frontier": {
            "workers": FRONTIER_WORKERS,
            "rescanDelaySec": FRONTIER_RESCAN_DELAY_SEC,
            "taskMaxAttempts": FRONTIER_TASK_MAX_ATTEMPTS,
            "tasksByType": task_stats,
            "doneTodayCount": done_today,
            "failedTodayCount": failed_today,
        },
        "updatedAt": now,
    })


class FrontierPushRequest(BaseModel):
    task_type: str
    payload: dict = {}
    priority: float = 1.0
    delay_sec: int = 0


@app.post("/api/frontier/push")
def frontier_push(req: FrontierPushRequest):
    """Manually enqueue a frontier task (keyword / category / seller)."""
    allowed_types = {"keyword", "category", "seller"}
    ttype = str(req.task_type or "").strip().lower()
    if ttype not in allowed_types:
        raise HTTPException(status_code=400, detail=f"task_type must be one of {allowed_types}")
    task_id = _frontier_push_task(
        ttype,
        req.payload,
        priority=float(req.priority),
        delay_sec=int(req.delay_sec),
    )
    return {"ok": True, "taskId": task_id}


@app.get("/api/frontier/stats")
def frontier_stats():
    """Quick view of the frontier queue depth."""
    depth = _frontier_queue_depth()
    total = sum(depth.values())
    return {"ok": True, "total": total, "byStatus": depth}


@app.get('/api/offer_retry/{offer_id}')
def offer_retry_status(offer_id: str):
    oid = str(offer_id or '').strip()
    if not oid:
        return {'ok': False, 'error': 'offer_id is empty'}
    with _offer_price_retry_lock:
        st = dict(_offer_price_retry_state.get(oid) or {})
    db_item = _db_get_item_by_offer_id(oid) or {}
    return {
        'ok': True,
        'offerId': oid,
        'retry': st,
        'db': {
            'title': db_item.get('title'),
            'imageUrl': db_item.get('imageUrl'),
            'price': db_item.get('price'),
        }
    }

@app.post('/api/catalog/boost')
def catalog_boost(req: Request):
    try:
        max_candidates = int(req.query_params.get('candidates', '1200'))
    except Exception:
        max_candidates = 1200
    job_id = _catalog_boost_start(max_candidates=max_candidates)
    return {
        'ok': True,
        'jobId': job_id,
        'running': True,
        'candidates': max_candidates,
        'goal': CATALOG_MIN_GOAL,
    }


@app.get('/api/catalog/boost/{job_id}')
def catalog_boost_status(job_id: str):
    with _catalog_boost_lock:
        st = _catalog_boost_jobs.get(job_id)
    if not st:
        raise HTTPException(status_code=404, detail='boost job not found')
    try:
        db_size = _db_count_items()
    except Exception:
        db_size = 0
    return {
        'ok': True,
        **st,
        'dbSize': db_size,
        'goal': CATALOG_MIN_GOAL,
    }



def _manual_offer_live_probe(offer_id: str, timeout_sec: float = 4.0) -> Optional[bool]:
    """Return offer availability verdict.

    True  -> offer is available
    False -> offer is clearly unavailable (removed/offline)
    None  -> inconclusive (network/challenge/timeout), do not delete
    """
    oid = str(offer_id or '').strip()
    if not oid:
        return None

    holder = {'value': None, 'error': None}

    def _probe() -> None:
        try:
            result = fetch_offer(oid)
            patch = _extract_offer_brief_from_mtop(oid, result)
            title = str((patch or {}).get('title') or '').strip()
            image = str((patch or {}).get('imageUrl') or '').strip()
            price = str((patch or {}).get('price') or '').strip()
            if title and (not _is_generic_title(title)):
                holder['value'] = True
                return
            if image or price:
                holder['value'] = True
                return

            # If MTOP explicitly reports missing item, treat as unavailable.
            payload = json.dumps(result, ensure_ascii=False)
            lowered = payload.lower()
            if (
                'offer not exist' in lowered
                or '商品不存在' in payload
                or '商品已下架' in payload
                or '已下架' in payload
                or '下线' in payload
            ):
                holder['value'] = False
                return
            holder['value'] = None
        except Exception as e:
            holder['error'] = e

    t = threading.Thread(target=_probe, daemon=True)
    t.start()
    wait_sec = max(1.0, float(timeout_sec or 2.0))
    t.join(wait_sec)
    if t.is_alive():
        return None
    return holder['value']


def _catalog_manual_refresh_once(worker_id: int, preferred_offer_ids: Optional[List[str]] = None, quick_mode: bool = False) -> dict:
    """Incremental manual refresh: validate recent items, remove missing, add newly discovered."""
    proxy_url = _choose_worker_proxy(worker_id)
    profile = _choose_worker_profile(worker_id)
    # In quick_mode, skip search entirely - only validate preferred offers
    target_pages = 0 if quick_mode else (1 if (preferred_offer_ids or []) else max(1, CATALOG_MANUAL_REFRESH_EXHAUSTIVE_PAGES))
    targets = _next_exhaustive_targets(target_pages)
    merged: List[dict] = []
    seen = set()
    probe_timeout_sec = max(2, min(4, AUTH_MTOP_TIMEOUT_SEC))
    probe_limit = max(12, min(24, CATALOG_PAGE_SIZE))
    has_auth_session = bool(_fallback_cookies.get('_m_h5_tk') or _fallback_cookies.get('tfstk'))
    targeted_refresh = bool(preferred_offer_ids)
    removed_ids: List[str] = []

    def _quick_probe(keyword: str, page: int) -> List[dict]:
        batch: List[dict] = []
        try:
            batch = mtop_search(
                keyword,
                page,
                fast=True,
                proxy_url=proxy_url,
                profile_headers=profile,
            )
        except Exception:
            batch = []
        if batch:
            return batch
        try:
            batch = _extract_search_items_from_jina_search(
                keyword,
                page=page,
                timeout_sec=3,
                limit=probe_limit,
            )
        except Exception:
            batch = []
        if batch:
            return batch
        if targeted_refresh:
            return []
        try:
            batch = parse_search_html(scrape_search(keyword, page))
        except Exception:
            batch = []
        if batch:
            return batch
        if not has_auth_session:
            try:
                batch = _guest_items_for_page(
                    page=page,
                    per_page=probe_limit,
                    proxy_url=proxy_url,
                    profile_headers=profile,
                )
            except Exception:
                batch = []
        return batch or []

    for kw, page in targets:
        holder = {'batch': [], 'error': None}

        def _single_probe() -> None:
            try:
                holder['batch'] = list(_quick_probe(kw, page) or [])
            except Exception as inner_exc:
                holder['error'] = inner_exc

        t = threading.Thread(target=_single_probe, daemon=True)
        t.start()
        t.join(timeout=probe_timeout_sec)
        if t.is_alive():
            continue
        if holder['error'] is not None:
            continue
        for it in holder['batch'] or []:
            oid = it.get('offerId') if isinstance(it, dict) else None
            if not oid or oid in seen:
                continue
            seen.add(oid)
            merged.append(it)

    merged = _dedupe_items(merged)
    merged_ids = {
        str(it.get('offerId') or '').strip()
        for it in merged
        if isinstance(it, dict) and str(it.get('offerId') or '').strip()
    }

    # Validate only the freshest records from local DB so button-click refresh
    # updates what users actually see, without rebuilding the entire catalog.
    checked = 0
    stale_ids: List[str] = []
    probed_count = 0
    quick_profile = 'normal'
    check_limit = max(0, int(CATALOG_MANUAL_REFRESH_AVAILABILITY_CHECK_LIMIT or 0))
    per_offer_timeout = float(max(2, int(CATALOG_MANUAL_REFRESH_OFFER_TIMEOUT_SEC or 2)))
    if quick_mode:
        preferred_count = len(preferred_offer_ids or [])
        if preferred_count and preferred_count <= 6:
            per_offer_timeout = min(per_offer_timeout, 1.2)
            quick_profile = 'ultra'
        elif preferred_count and preferred_count <= 12:
            per_offer_timeout = min(per_offer_timeout, 1.5)
            quick_profile = 'fast'
        else:
            per_offer_timeout = min(per_offer_timeout, 1.8)
            quick_profile = 'safe'
    budget_limited_checks = max(0, int((CATALOG_MANUAL_REFRESH_MAX_SEC - 8) / per_offer_timeout))
    check_limit = min(check_limit, budget_limited_checks) if check_limit > 0 else 0
    if check_limit > 0:
        candidate_ids: List[str] = []
        seen_ids = set()
        for oid in preferred_offer_ids or []:
            sid = str(oid or '').strip()
            if not sid or sid in seen_ids:
                continue
            seen_ids.add(sid)
            candidate_ids.append(sid)
        if not candidate_ids:
            candidate_ids = _db_get_recent_offer_ids(limit=check_limit)
        else:
            candidate_ids = candidate_ids[:check_limit]

        to_probe = []
        for oid in candidate_ids:
            checked += 1
            if oid in merged_ids:
                continue
            to_probe.append(oid)
        probed_count = len(to_probe)

        results = {}
        threads = []

        for oid in to_probe:
            def _run_probe(cur_oid: str = oid) -> None:
                results[cur_oid] = _manual_offer_live_probe(cur_oid, timeout_sec=per_offer_timeout)

            t = threading.Thread(target=_run_probe, daemon=True)
            threads.append(t)
            t.start()

        deadline = time.time() + max(2.0, float(per_offer_timeout) + 0.5)
        for t in threads:
            remain = max(0.0, deadline - time.time())
            t.join(remain)

        for oid, verdict in results.items():
            if verdict is False:
                stale_ids.append(oid)
                removed_ids.append(oid)

    removed = _db_delete_items_by_offer_ids(stale_ids) if stale_ids else 0
    added = int(_db_upsert_items(merged, source=f'manual_refresh_{worker_id}') or 0) if merged else 0
    return {
        'added': int(added),
        'removed': int(removed),
        'checked': int(checked),
        'removedIds': removed_ids,
        'mode': 'quick' if quick_mode else 'normal',
        'quickProfile': quick_profile,
        'timeoutSec': round(float(per_offer_timeout), 2),
        'requestedCount': int(len(preferred_offer_ids or [])),
        'probedCount': int(probed_count),
    }


@app.post('/api/price/backfill')
def price_backfill(limit: int = 500):
    try:
        added = _seed_price_retries_from_db(limit=max(1, int(limit or 1)))
        return {'ok': True, 'seeded': int(added), 'limit': int(limit)}
    except Exception as e:
        return {'ok': False, 'error': str(e)}


@app.post("/api/catalog/refresh")
async def catalog_refresh(request: Request):
    """Kick a manual catalog refresh pass in the background."""
    global _catalog_manual_refresh_running, _catalog_manual_refresh_last_result
    preferred_offer_ids: List[str] = []
    quick_mode: bool = False
    try:
        raw = await request.body()
        if raw:
            payload = json.loads(raw.decode('utf-8', errors='ignore'))
            if isinstance(payload, dict):
                quick_mode = bool(payload.get('quickMode', False))
                arr = payload.get('offerIds')
                if isinstance(arr, list):
                    for x in arr:
                        s = str(x or '').strip()
                        if s:
                            preferred_offer_ids.append(s)
    except Exception:
        preferred_offer_ids = []

    # Server-side guard: dedupe and cap list size so manual refresh remains fast
    # even if frontend accidentally sends a large payload.
    if preferred_offer_ids:
        deduped_ids: List[str] = []
        seen_ids = set()
        hard_limit = 12 if quick_mode else max(24, int(CATALOG_MANUAL_REFRESH_AVAILABILITY_CHECK_LIMIT or 24))
        for oid in preferred_offer_ids:
            if oid in seen_ids:
                continue
            seen_ids.add(oid)
            deduped_ids.append(oid)
            if len(deduped_ids) >= hard_limit:
                break
        preferred_offer_ids = deduped_ids

    with _catalog_expand_lock:
        if _catalog_manual_refresh_running:
            return {
                "ok": True,
                "started": False,
                "message": "Manual refresh already running",
                "manualRefresh": {
                    "running": _catalog_manual_refresh_running,
                    **_catalog_manual_refresh_last_result,
                },
            }
        _catalog_manual_refresh_running = True
        _catalog_manual_refresh_last_result = {
            "startedAt": int(time.time()),
            "finishedAt": None,
            "added": 0,
            "removed": 0,
            "checked": 0,
            "error": None,
            "mode": 'quick' if quick_mode else 'normal',
            "quickProfile": 'pending',
            "timeoutSec": None,
            "requestedCount": int(len(preferred_offer_ids or [])),
            "probedCount": 0,
        }

    def _worker():
        global _catalog_manual_refresh_running, _catalog_manual_refresh_last_result
        started_at = time.time()
        added = 0
        removed = 0
        checked = 0
        removed_ids_list: List[str] = []
        mode = 'quick' if quick_mode else 'normal'
        quick_profile = 'normal'
        timeout_sec: Optional[float] = None
        requested_count = int(len(preferred_offer_ids or []))
        probed_count = 0
        err = None
        db_before = 0
        try:
            if not quick_mode:
                try:
                    db_before = int(_db_count_items() or 0)
                except Exception:
                    db_before = 0
            pass_count = 1 if quick_mode else max(1, int(CATALOG_MANUAL_REFRESH_PASSES or 1))

            def _run_pass(pass_idx: int) -> dict:
                worker_id = int(pass_idx % max(1, CATALOG_WORKER_COUNT))
                result = _catalog_manual_refresh_once(worker_id, preferred_offer_ids=preferred_offer_ids, quick_mode=quick_mode) or {}
                if not isinstance(result, dict):
                    return {'added': int(result or 0), 'removed': 0, 'checked': 0, 'removedIds': []}
                return {
                    'added': int(result.get('added') or 0),
                    'removed': int(result.get('removed') or 0),
                    'checked': int(result.get('checked') or 0),
                    'removedIds': result.get('removedIds', []),
                    'mode': str(result.get('mode') or mode),
                    'quickProfile': str(result.get('quickProfile') or quick_profile),
                    'timeoutSec': result.get('timeoutSec'),
                    'requestedCount': int(result.get('requestedCount') or requested_count),
                    'probedCount': int(result.get('probedCount') or 0),
                }

            for idx in range(pass_count):
                holder = {'result': {'added': 0, 'removed': 0, 'checked': 0, 'removedIds': [], 'mode': mode, 'quickProfile': quick_profile, 'timeoutSec': timeout_sec, 'requestedCount': requested_count, 'probedCount': 0}, 'error': None}

                def _single() -> None:
                    try:
                        holder['result'] = _run_pass(idx) or {'added': 0, 'removed': 0, 'checked': 0, 'removedIds': [], 'mode': mode, 'quickProfile': quick_profile, 'timeoutSec': timeout_sec, 'requestedCount': requested_count, 'probedCount': 0}
                    except Exception as inner_exc:
                        holder['error'] = inner_exc

                t = threading.Thread(target=_single, daemon=True)
                t.start()
                t.join(timeout=CATALOG_MANUAL_REFRESH_MAX_SEC)
                if t.is_alive():
                    err = f"manual_refresh_timeout_after_{CATALOG_MANUAL_REFRESH_MAX_SEC}s"
                    break
                if holder['error'] is not None:
                    logging.warning(f"manual refresh pass failed: {holder['error']}")
                    continue
                added += int(holder['result'].get('added', 0) or 0)
                removed += int(holder['result'].get('removed', 0) or 0)
                checked += int(holder['result'].get('checked', 0) or 0)
                if isinstance(holder['result'].get('removedIds'), list):
                    removed_ids_list.extend(holder['result'].get('removedIds', []))
                mode = str(holder['result'].get('mode') or mode)
                quick_profile = str(holder['result'].get('quickProfile') or quick_profile)
                timeout_val = holder['result'].get('timeoutSec')
                timeout_sec = float(timeout_val) if timeout_val is not None else timeout_sec
                requested_count = int(holder['result'].get('requestedCount') or requested_count)
                probed_count += int(holder['result'].get('probedCount') or 0)

            # Do not force a full pool rebuild here: /api/catalog/page reads from DB/cache,
            # and DB upserts already invalidate the fast-page cache.
            # In quick mode, skip heavy backfill when nothing new was added.
            try:
                if not quick_mode:
                    _seed_price_retries_from_db(limit=400)
                elif int(added or 0) > 0:
                    _seed_price_retries_from_db(limit=120)
            except Exception:
                pass

            if not quick_mode:
                try:
                    db_after = int(_db_count_items() or 0)
                    if db_after > db_before:
                        added = max(int(added or 0), db_after - db_before)
                except Exception:
                    pass
        except Exception as e:
            err = str(e)
            logging.warning(f"manual catalog refresh failed: {e}")
        finally:
            with _catalog_expand_lock:
                _catalog_manual_refresh_running = False
                _catalog_manual_refresh_last_result = {
                    "startedAt": _catalog_manual_refresh_last_result.get("startedAt"),
                    "finishedAt": int(time.time()),
                    "added": int(added or 0),
                    "removed": int(removed or 0),
                    "checked": int(checked or 0),
                    "error": err,
                    "durationSec": int(max(0, time.time() - started_at)),
                    "removedIds": list(set(removed_ids_list)),
                    "mode": mode,
                    "quickProfile": quick_profile,
                    "timeoutSec": timeout_sec,
                    "requestedCount": int(requested_count or 0),
                    "probedCount": int(probed_count or 0),
                }

    threading.Thread(target=_worker, daemon=True).start()
    return {
        "ok": True,
        "started": True,
        "message": "Manual refresh started",
    }


class CrawlRequest(BaseModel):
    keyword: str
    loadAll: Optional[bool] = False

class CrawlStatus(BaseModel):
    ok: bool
    running: bool
    items: List[Item] = []
    error: Optional[str] = None
    page: Optional[int] = None


class CookieHeaderRequest(BaseModel):
    cookie: str

@app.post("/api/crawl")
def start_crawl(req: CrawlRequest):
    """Start a background crawl job and return its id."""
    job_id = str(uuid.uuid4())
    job = CrawlJob(req.keyword, bool(req.loadAll))
    crawl_jobs[job_id] = job
    job.start()
    return {"ok": True, "jobId": job_id}

@app.get("/api/crawl/{job_id}")
def crawl_status(job_id: str):
    job = crawl_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    # is_alive() might raise TypeError for jobs created before we renamed the
    # internal stop flag (they shadowed Thread._stop with a bool).  Handle
    # that gracefully so old jobs still return a status.
    try:
        running = job.is_alive()
    except TypeError:
        running = False
    status = CrawlStatus(ok=True, running=running,
                         items=[Item(**i) for i in job.items],
                         error=job.error, page=job.page)
    return status

@app.get("/api/crawl_list")
def crawl_list():
    return {"jobs": list(crawl_jobs.keys())}

@app.post("/api/crawl/{job_id}/stop")
def crawl_stop(job_id: str):
    """Request the daemon to cancel a running crawl job."""
    job = crawl_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="job not found")
    job.stop()
    return {"ok": True, "stopped": True}

@app.post("/api/parse", response_model=ParseResponse)
def parse(req: ParseRequest):
    logging.info(f"parse request {req}")
    throttle()
    try:
        if req.mode == 'offer':
            inp = req.input.strip()
            oid = inp
            if '/offer/' in inp:
                oid = inp.split('/offer/')[1].split('.html')[0]
            result = fetch_offer(oid)
            # the structure varies depending on which API succeeded
            item = {'offerId': oid, 'title': None, 'imageUrl': None, 'price': None}
            # gateway response
            data = result.get('data', {})
            if data:
                # try old-style result
                res = data.get('result', {})
                if isinstance(res, list):
                    # Some responses return result as a list of entries.
                    res = res[0] if res and isinstance(res[0], dict) else {}
                if not isinstance(res, dict):
                    res = {}
                major = res.get('majorRecommendOfferInfos', [])
                if major:
                    info = major[0] if isinstance(major[0], dict) else {}
                    item.update(
                        title=info.get('title'),
                        imageUrl=info.get('imageUrl'),
                        price=info.get('price')
                    )
                else:
                    # maybe mmga response
                    cont = data.get('data', {}).get('content', {})
                    if cont:
                        offers = cont.get('offerModuleList') or []
                        if offers:
                            o = offers[0]
                            item.update(
                                title=o.get('subject') or o.get('title'),
                                price=o.get('offerPrice') or o.get('handPrice'),
                            )
                            imgs = o.get('offerImages')
                            if imgs and isinstance(imgs, list):
                                item['imageUrl'] = imgs[0].get('imageURI')
            # Reuse the robust enrichment pipeline (MTOP -> HTML -> Playwright).
            try:
                item = _enrich_single_offer_item(item)
            except Exception:
                pass
            try:
                prev = _db_get_item_by_offer_id(oid)
                if prev:
                    item = _merge_item_data(prev, item)
            except Exception:
                pass
            try:
                _db_upsert_items([item], source='offer_parse')
            except Exception:
                pass
            if not item.get('price'):
                _mark_offer_price_retry(oid, reason='parse_offer_missing_price', fast=True)
            return ParseResponse(ok=True, items=[Item(**item)])
        elif req.mode == 'offer_html':
            # fallback: scrape the offer page
            inp = req.input.strip()
            oid = inp
            if '/offer/' in inp:
                oid = inp.split('/offer/')[1].split('.html')[0]
            try:
                item = _extract_offer_brief_from_html(oid) or _extract_offer_brief_from_search_offer(oid) or _extract_offer_brief_from_jina_offer(oid) or {
                    'offerId': oid,
                    'title': None,
                    'imageUrl': None,
                    'price': None,
                }
                try:
                    item = _enrich_single_offer_item(item)
                except Exception:
                    pass
                try:
                    prev = _db_get_item_by_offer_id(oid)
                    if prev:
                        item = _merge_item_data(prev, item)
                except Exception:
                    pass
                try:
                    _db_upsert_items([item], source='offer_html_parse')
                except Exception:
                    pass
                if not item.get('price'):
                    _mark_offer_price_retry(oid, reason='parse_offer_html_missing_price', fast=True)
                return ParseResponse(ok=True, items=[Item(**item)])
            except Exception as e:
                logging.exception("offer_html parse error")
                return ParseResponse(ok=False, items=[], error=str(e))
        elif req.mode == 'catalog':
            page = req.page or 1
            cat = (req.category or "all").strip().lower()
            query = (req.input or "").strip()
            try:
                requested_per_page = max(1, min(CATALOG_PAGE_SIZE, int(req.perPage or CATALOG_PAGE_SIZE)))
            except Exception:
                requested_per_page = CATALOG_PAGE_SIZE
            quick_load = requested_per_page < CATALOG_MIN_VISIBLE_ITEMS

            # For quick-load, avoid extra background scheduling on the request path.
            if not quick_load:
                if bool(req.forceRefresh) and cat == 'all' and (not query or query.lower() in {'all', 'все', '*'}):
                    _ensure_catalog_pool(force=True, sync=False, max_items=CATALOG_POOL_TARGET)
                else:
                    _ensure_catalog_pool(force=bool(req.forceRefresh), sync=False, max_items=CATALOG_POOL_TARGET)

            if cat == 'all' and (not query or query.lower() in {'all', 'все', '*'}):
                if page == 1 and not quick_load:
                    _sync_fill_catalog_minimum_async(min_items=CATALOG_MIN_VISIBLE_ITEMS, category='all')
                items = _db_get_page(page=page, per_page=requested_per_page)
                if not items:
                    items = _catalog_page_from_pool(page=page, per_page=requested_per_page)
                # first run: if pool is still empty, return quick guest seed
                # and continue building full pool asynchronously.
                st = _catalog_pool_state()
                if not items and st['size'] == 0:
                    items = _collect_catalog_items(
                        user_input='all',
                        page=page,
                        category='all',
                        per_page=requested_per_page,
                    )
                if page == 1 and (not quick_load) and len(items) < CATALOG_MIN_VISIBLE_ITEMS:
                    try:
                        extra = _collect_catalog_items(
                            user_input='all',
                            page=1,
                            category='all',
                            per_page=CATALOG_MIN_VISIBLE_ITEMS,
                        )
                        items = _dedupe_items((items or []) + (extra or []))
                    except Exception:
                        pass
                items = [it for it in (items or []) if _is_displayable_item(it)]
                effective_sync_enrich = 0
                items = _sync_enrich_items(items, max_sync=effective_sync_enrich)
                if not quick_load:
                    for it in items:
                        if not _normalize_price_value((it or {}).get('price')):
                            _mark_offer_price_retry(str((it or {}).get('offerId') or ''), reason='catalog_visible_missing_price', fast=True)
                    _enqueue_items_for_enrichment(items)
                try:
                    db_total, db_priced = _db_get_counts_cached()
                except Exception:
                    db_total = 0
                    db_priced = 0
                # pagination is based on priced items only (all displayed items have prices)
                total_items = db_priced
                if total_items > 0:
                    total_pages = (total_items + requested_per_page - 1) // requested_per_page
                else:
                    total_pages = page if items else 0
                if items and (total_pages == 0 or page < total_pages):
                    next_page = page + 1
                else:
                    next_page = None
            else:
                # category/query mode: compute targeted page directly.
                items = _collect_catalog_items(
                    user_input=req.input,
                    page=page,
                    category=cat,
                    per_page=requested_per_page,
                )

                # If a specific category yields too few items, aggressively augment it.
                if len(items or []) < 8:
                    extra: List[dict] = []
                    keys = CATEGORY_KEYWORDS.get(cat, [])[:6]
                    for kw in keys:
                        try:
                            extra.extend(mtop_search(kw, page=page, fast=False))
                        except Exception:
                            pass
                        if len(extra) >= requested_per_page:
                            break
                        try:
                            extra.extend(parse_search_html(scrape_search(kw, page)))
                        except Exception:
                            pass
                        if len(extra) >= requested_per_page:
                            break
                    items = _dedupe_items((items or []) + extra)[:requested_per_page]

                # Last-resort fallback so category pages are never empty/tiny.
                if len(items or []) < 8:
                    db_fallback = _db_get_page(page=page, per_page=requested_per_page)
                    items = _dedupe_items((items or []) + (db_fallback or []))[:requested_per_page]

                items = [it for it in (items or []) if _is_displayable_item(it)]

                effective_sync_enrich = 0
                items = _sync_enrich_items(items, max_sync=effective_sync_enrich)
                if not quick_load:
                    for it in items:
                        if not _normalize_price_value((it or {}).get('price')):
                            _mark_offer_price_retry(str((it or {}).get('offerId') or ''), reason='catalog_visible_missing_price', fast=True)
                    _enqueue_items_for_enrichment(items)
                next_page = page + 1 if items else None
                total_items = None
                total_pages = None
            if not quick_load:
                try:
                    _db_upsert_items(items, source='catalog_runtime')
                except Exception as e:
                    logging.warning(f"db upsert catalog response failed: {e}")
            return ParseResponse(
                ok=True,
                items=[Item(**i) for i in items],
                nextPage=next_page,
                currentPage=page,
                totalItems=total_items,
                totalPages=total_pages,
                totalDbItems=db_total,
            )
        elif req.mode == 'search':
            inp = req.input.strip()
            keyword = inp
            if inp.startswith('http'):
                keyword = _extract_keyword_from_url(inp) or inp

            page = req.page or 1
            try:
                # Search-first path with real keyword relevance.
                items = mtop_search(keyword, page=page, fast=False)
            except Exception:
                items = []

            if not items and keyword:
                # Try one lightweight local scrape attempt only.
                try:
                    items = parse_search_html(scrape_search(keyword, page))
                except Exception:
                    items = []

            items = _sync_enrich_items(items, max_sync=PARSE_SYNC_ENRICH_SEARCH)
            _enqueue_items_for_enrichment(items)

            if not items:
                # Absolute fallback: never return empty screen.
                per_page = 10
                start = (page - 1) * per_page + 1
                items = [
                    {
                        'offerId': f'dummy-{start+i:04d}',
                        'title': f'Сессия 1688 недоступна, заглушка {start+i}',
                        'imageUrl': DUMMY_ITEM['imageUrl'],
                        'price': DUMMY_ITEM['price'],
                    }
                    for i in range(per_page)
                ]

            next_page = page + 1 if items else None
            return ParseResponse(ok=True, items=[Item(**i) for i in items], nextPage=next_page)
        else:
            raise ValueError('unknown mode')
    except Exception as e:
        logging.exception("parse error")
        return ParseResponse(ok=False, items=[], error=str(e))


@app.get('/api/catalog/page', response_model=ParseResponse)
def catalog_page(page: int = 1, perPage: int = 10):
    """Fast path for load-more button: DB/cache only, no parse/enrich pipeline."""
    try:
        _mark_catalog_read_activity()
        safe_page = max(1, int(page or 1))
        per_page = max(1, min(CATALOG_PAGE_SIZE, int(perPage or 10)))

        items = _db_get_page(safe_page, per_page)
        total_db_items, total_items = _db_get_counts_cached()
        total_pages = (total_items + per_page - 1) // per_page if total_items > 0 else 0
        next_page = (safe_page + 1) if (items and (total_pages == 0 or safe_page < total_pages)) else None

        return ParseResponse(
            ok=True,
            items=[Item(**i) for i in items],
            nextPage=next_page,
            currentPage=safe_page,
            totalItems=total_items,
            totalPages=total_pages,
            totalDbItems=total_db_items,
        )
    except Exception as e:
        logging.exception('catalog/page error')
        return ParseResponse(ok=False, items=[], error=str(e))


@app.get('/api/catalog/next', response_model=ParseResponse)
def catalog_next(afterUpdatedAt: Optional[int] = None, afterOfferId: Optional[str] = None, perPage: int = 10):
    """Cursor-based path for instant load-more without OFFSET slowdown."""
    try:
        _mark_catalog_read_activity()
        per_page = max(1, min(CATALOG_PAGE_SIZE, int(perPage or 10)))
        items = _db_get_next_page_by_cursor(afterUpdatedAt, afterOfferId, per_page)
        cursor_updated_at = items[-1].get('updatedAt') if items else afterUpdatedAt
        cursor_offer_id = str(items[-1].get('offerId')) if items else (afterOfferId or None)

        return ParseResponse(
            ok=True,
            items=[Item(**i) for i in items],
            cursorUpdatedAt=int(cursor_updated_at) if cursor_updated_at is not None else None,
            cursorOfferId=cursor_offer_id,
            hasMore=bool(len(items) >= per_page),
        )
    except Exception as e:
        logging.exception('catalog/next error')
        return ParseResponse(ok=False, items=[], error=str(e))


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    # render via Jinja2 to process template tags
    # prefill with products so user sees cards immediately without typing.
    _ensure_catalog_pool(force=False, sync=False, max_items=CATALOG_POOL_TARGET)
    # Keep homepage fast: do not run blocking warmups in request path.
    per_page = min(48, max(24, CATALOG_PAGE_SIZE // 2))
    initial_items = _db_get_page(page=1, per_page=per_page)
    if not initial_items:
        initial_items = _catalog_page_from_pool(page=1, per_page=per_page)
    if not initial_items:
        initial_items = [DUMMY_ITEM.copy()]

    # Background warmup instead of blocking request.
    try:
        threading.Thread(
            target=_sync_fill_catalog_minimum,
            kwargs={'min_items': CATALOG_MIN_VISIBLE_ITEMS, 'category': 'all'},
            daemon=True,
        ).start()
    except Exception:
        pass

    _enqueue_items_for_enrichment(initial_items)
    has_cookies = bool(_fallback_cookies)
    response = templates.TemplateResponse("index.html", {
        "request": request,
        "has_cookies": has_cookies,
        "dummy": DUMMY_ITEM,
        "initial_items": initial_items,
    })
    response.headers["Cache-Control"] = "no-cache, no-store, must-revalidate"
    response.headers["Pragma"] = "no-cache"
    return response

@app.get("/upload_state", response_class=HTMLResponse)
def upload_form():
    return """<html><body>
    <h1>Upload state.json</h1>
    <form action="/upload_state" method="post" enctype="multipart/form-data">
      <input type="file" name="state">
      <button>Upload</button>
    </form>
    <p>После загрузки перезапустите сервер.</p>
    <p><a href="/">Назад</a></p>
    </body></html>"""

@app.post("/upload_state")
async def upload_state(state: UploadFile = File(...)):
    content = await state.read()
    with open(STORAGE_STATE, 'wb') as f:
        f.write(content)
    # refresh cookies
    global _fallback_cookies
    _fallback_cookies = _load_cookies_from_file()
    return {
        'ok': True,
        'cookieCount': len(_fallback_cookies),
        'hasSessionTokens': bool(_fallback_cookies.get('_m_h5_tk') or _fallback_cookies.get('tfstk')),
    }


@app.post('/api/cookies')
def set_cookies(req: CookieHeaderRequest):
    """Accept raw Cookie header from browser devtools and activate it immediately."""
    cookie_map = _parse_cookie_header(req.cookie)
    if not cookie_map:
        raise HTTPException(status_code=400, detail='empty cookie header')
    if not any(k in cookie_map for k in ('_m_h5_tk', 'tfstk')):
        raise HTTPException(status_code=400, detail='missing _m_h5_tk/tfstk')
    mtk = cookie_map.get('_m_h5_tk', '')
    tfstk = cookie_map.get('tfstk', '')
    if mtk and (len(mtk) < 20 or '_' not in mtk):
        raise HTTPException(status_code=400, detail='invalid _m_h5_tk format')
    if tfstk and len(tfstk) < 20:
        raise HTTPException(status_code=400, detail='invalid tfstk format')
    _save_cookies_to_state(cookie_map)
    global _fallback_cookies
    _fallback_cookies = _load_cookies_from_file()
    return {'ok': True, 'cookieCount': len(_fallback_cookies)}


@app.get('/api/cookies/status')
def cookies_status():
    with _auto_proxy_lock:
        proxy_size = len(_auto_proxy_pool)
    return {
        'ok': True,
        'cookieCount': len(_fallback_cookies),
        'has_m_h5_tk': bool(_fallback_cookies.get('_m_h5_tk')),
        'has_tfstk': bool(_fallback_cookies.get('tfstk')),
        'autoProxyEnabled': bool(AUTO_PROXY_ENABLED),
        'autoProxyPoolSize': int(proxy_size),
        'autoProxyLastRefreshAt': int(_auto_proxy_last_refresh_at or 0),
    }


# startup helper when run as script
if __name__ == "__main__":
    import subprocess

    # Defaults are applied at module import time by _apply_startup_defaults().

    port_env = os.environ.get('PORT')
    if port_env:
        try:
            port = int(port_env)
        except ValueError:
            port = 8001
    else:
        port = 8001

    # Keep startup deterministic: always serve on one stable port.
    # If this port is occupied, free it first (Linux in devcontainer).
    try:
        subprocess.run(["fuser", "-k", f"{port}/tcp"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass

    host = '0.0.0.0'
    print(f"Starting uvicorn on {host}:{port}")
    import uvicorn as _uvicorn
    _uvicorn.run("app:app", host=host, port=port, reload=False)
