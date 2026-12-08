import os
import re
import ssl
import math
import time
import json
import socket
import secrets
import sqlite3
import ipaddress
import threading
from functools import wraps
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from flask import Flask, Response, jsonify, request, send_from_directory, session
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.serving import WSGIRequestHandler, generate_adhoc_ssl_context, make_server
import requests
from requests.adapters import HTTPAdapter
import ee
import osmnx as ox
import networkx as nx
import rasterstats
import geemap


def _load_dotenv(path=".env"):
    """Load key=value pairs from .env into os.environ without overwriting existing vars."""
    if not os.path.exists(path):
        return
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                key = k.strip()
                val = v.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except OSError:
        pass


_load_dotenv()

PROJECT_ID = os.environ.get("GEE_PROJECT_ID") or os.environ.get("EE_PROJECT_ID") or "urban-blr"
MAPBOX_TOKEN = os.environ.get("MAPBOX_TOKEN") or "pk.eyJ1Ijoic2hyZXlhc2FnMjAiLCJhIjoiY213dzhhbTBpMDBndDJ4czExenVldXgweiJ9.Am_0tBCv6-4Om-5qsUvvMA"
EE_AVAILABLE = False
_EE_INIT_ERROR = None


# Greater Bengaluru Bounding Box: [min_lon, min_lat, max_lon, max_lat]
BBOX = [77.35, 12.75, 77.85, 13.32]
REGION = None


def _init_ee():
    global EE_AVAILABLE, _EE_INIT_ERROR, REGION
    try:
        project_id = os.environ.get("EE_PROJECT_ID", PROJECT_ID)
        sa_json = os.environ.get("EE_SERVICE_ACCOUNT_JSON")
        if sa_json:
            info = json.loads(sa_json)
            credentials = ee.ServiceAccountCredentials(info["client_email"], key_data=sa_json)
            ee.Initialize(credentials, project=project_id)
        else:
            ee.Initialize(project=project_id)
        REGION = ee.Geometry.Rectangle(BBOX)
        EE_AVAILABLE = True
        _EE_INIT_ERROR = None
        return True
    except Exception as err:
        EE_AVAILABLE = False
        _EE_INIT_ERROR = str(err)
        REGION = None
        print(
            "\n[urban_blr] WARNING: Google Earth Engine initialisation failed — starting without live GEE layers.\n"
            f"  Project: {PROJECT_ID}\n"
            f"  Detail : {err}\n"
            "  Fix    : Run  earthengine authenticate  with access to a GEE-enabled project, set GEE_PROJECT_ID (or PROJECT_ID), and restart.\n"
        )
        return False


_init_ee()

app = Flask(__name__, static_folder="web")
os.makedirs("data", exist_ok=True)
_SECRET_PATH = os.path.join("data", ".flask_secret")


def _load_flask_secret():
    env_s = os.environ.get("SECRET_KEY") or os.environ.get("FLASK_SECRET_KEY")
    if env_s:
        return env_s
    if os.path.exists(_SECRET_PATH):
        try:
            with open(_SECRET_PATH, "r", encoding="utf-8") as fh:
                val = fh.read().strip()
            if len(val) >= 16:
                return val
        except OSError:
            pass
    val = secrets.token_hex(32)
    try:
        with open(_SECRET_PATH, "w", encoding="utf-8") as fh:
            fh.write(val)
    except OSError:
        pass
    return val


app.secret_key = _load_flask_secret()
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_PATH"] = "/"
app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(days=30)

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
USER_DB_PATH = os.environ.get("USER_DB_PATH", "").strip() or os.path.join("data", "urban_blr_users.db")
_DB_LOCK = threading.Lock()


def _is_postgres():
    return DATABASE_URL.startswith("postgres://") or DATABASE_URL.startswith("postgresql://")


def _db_connect():
    if _is_postgres():
        try:
            import psycopg
            return psycopg.connect(DATABASE_URL)
        except ImportError:
            import psycopg2
            return psycopg2.connect(DATABASE_URL)
    db_dir = os.path.dirname(USER_DB_PATH)
    if db_dir:
        os.makedirs(db_dir, exist_ok=True)
    conn = sqlite3.connect(USER_DB_PATH, check_same_thread=False, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def _adapt_sql(sql):
    return sql.replace("?", "%s") if _is_postgres() else sql


def _rows_to_dicts(cur, rows):
    cols = [d[0] for d in cur.description] if cur.description else []
    return [dict(zip(cols, r)) if not isinstance(r, sqlite3.Row) else dict(r) for r in rows]


def _db_query_all(sql, params=()):
    with _DB_LOCK:
        conn = _db_connect()
        try:
            cur = conn.cursor()
            cur.execute(_adapt_sql(sql), params)
            rows = cur.fetchall()
            return _rows_to_dicts(cur, rows)
        finally:
            conn.close()


def _db_query_one(sql, params=()):
    rows = _db_query_all(sql, params)
    return rows[0] if rows else None


def _db_execute(sql, params=(), returning_id=False):
    with _DB_LOCK:
        conn = _db_connect()
        try:
            cur = conn.cursor()
            adapted = _adapt_sql(sql)
            if returning_id and _is_postgres():
                adapted = adapted.rstrip(";") + " RETURNING id"
            cur.execute(adapted, params)
            new_id = None
            if returning_id:
                if _is_postgres():
                    row = cur.fetchone()
                    new_id = int(row[0]) if row else None
                else:
                    new_id = int(cur.lastrowid) if cur.lastrowid else None
            conn.commit()
            return new_id if returning_id else cur.rowcount
        finally:
            conn.close()


def _init_user_db():
    id_col = "SERIAL PRIMARY KEY" if _is_postgres() else "INTEGER PRIMARY KEY AUTOINCREMENT"
    stmts = [
        f"""CREATE TABLE IF NOT EXISTS users (
            id {id_col},
            name TEXT NOT NULL,
            email TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'Resident / Commuter',
            prefs_json TEXT NOT NULL DEFAULT '{{}}',
            created_at TEXT NOT NULL
        )""",
        f"""CREATE TABLE IF NOT EXISTS saved_places (
            id {id_col},
            user_id INTEGER NOT NULL,
            label TEXT NOT NULL,
            lat REAL NOT NULL,
            lng REAL NOT NULL,
            last_lst REAL,
            last_ndvi REAL,
            vuln_score INTEGER,
            created_at TEXT NOT NULL
        )""",
        f"""CREATE TABLE IF NOT EXISTS saved_routes (
            id {id_col},
            user_id INTEGER NOT NULL,
            title TEXT NOT NULL,
            orig_label TEXT NOT NULL,
            orig_lat REAL NOT NULL,
            orig_lng REAL NOT NULL,
            dest_label TEXT NOT NULL,
            dest_lat REAL NOT NULL,
            dest_lng REAL NOT NULL,
            created_at TEXT NOT NULL
        )""",
        f"""CREATE TABLE IF NOT EXISTS saved_plans (
            id {id_col},
            user_id INTEGER NOT NULL,
            location_name TEXT NOT NULL,
            lat REAL NOT NULL,
            lng REAL NOT NULL,
            radius_m INTEGER NOT NULL,
            trees_pct INTEGER NOT NULL,
            roofs_pct INTEGER NOT NULL,
            mist_on INTEGER NOT NULL DEFAULT 0,
            projected_drop_c REAL NOT NULL,
            budget_inr INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        )""",
    ]
    with _DB_LOCK:
        conn = _db_connect()
        try:
            cur = conn.cursor()
            if not _is_postgres():
                cur.execute("PRAGMA journal_mode=WAL")
                cur.execute("PRAGMA busy_timeout=15000")
            for s in stmts:
                cur.execute(s)
            conn.commit()
        finally:
            conn.close()


_init_user_db()


def _serialize_user(row):
    if not row:
        return None
    try:
        prefs = json.loads(row.get("prefs_json") or "{}")
    except (TypeError, ValueError):
        prefs = {}
    return {
        "id": int(row["id"]),
        "name": row["name"],
        "email": row["email"],
        "role": row.get("role") or "Resident / Commuter",
        "preferences": prefs,
        "created_at": row.get("created_at"),
    }


def _current_user():
    uid = session.get("user_id")
    if not uid:
        return None
    row = _db_query_one("SELECT id, name, email, role, prefs_json, created_at FROM users WHERE id = ?", (int(uid),))
    if not row:
        session.pop("user_id", None)
        return None
    return _serialize_user(row)


def _login_required(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        user = _current_user()
        if not user:
            return jsonify({"error": "Sign in required to save or manage personal workspace items."}), 401
        return fn(user, *args, **kwargs)
    return wrapper

HOTSPOT_ZONES = [
    {"name": "KR Market / Chickpet", "lat": 12.9636, "lng": 77.5764, "desc": "Historic dense market & rooftops", "category": "hotspot"},
    {"name": "Majestic / Kempegowda", "lat": 12.9767, "lng": 77.5713, "desc": "Dense transit & concrete hub", "category": "hotspot"},
    {"name": "Peenya Industrial Area", "lat": 13.0195, "lng": 77.5085, "desc": "Heavy industrial sheds & asphalt", "category": "hotspot"},
    {"name": "Bellandur / Marathahalli ORR", "lat": 12.9279, "lng": 77.6762, "desc": "Eastern ORR concrete & IT sprawl", "category": "hotspot"},
    {"name": "Silk Board / BTM", "lat": 12.9095, "lng": 77.6245, "desc": "High-traffic flyover & concrete node", "category": "hotspot"},
    {"name": "MG Road / Brigade Rd", "lat": 12.9756, "lng": 77.6066, "desc": "Dense commercial retail avenue", "category": "hotspot"},
]
COOL_ZONES = [
    {"name": "Cubbon Park", "lat": 12.9763, "lng": 77.5929, "desc": "300-acre central green lung", "category": "cool"},
    {"name": "Lalbagh Botanical Garden", "lat": 12.9500, "lng": 77.5868, "desc": "240-acre urban forest sink", "category": "cool"},
    {"name": "Sankey Tank", "lat": 13.0108, "lng": 77.5735, "desc": "Urban lake & riparian canopy belt", "category": "cool"},
    {"name": "Ulsoor Lake", "lat": 12.9817, "lng": 77.6194, "desc": "Central freshwater lake cooling sink", "category": "cool"},
]
STUDY_ZONES = HOTSPOT_ZONES + COOL_ZONES
os.makedirs("data", exist_ok=True)
GRAPH_CACHE_PATH = "data/bengaluru_walk_thermal.graphml"

# REGION is initialized inside _init_ee() once Earth Engine is ready.


def _mask_ls_qa(img):
    """Mask cloud, dilated cloud, and cloud shadow pixels from Landsat Collection 2 L2 scenes."""
    qa = img.select("QA_PIXEL")
    mask = qa.bitwiseAnd(1 << 1).eq(0).And(qa.bitwiseAnd(1 << 3).eq(0)).And(qa.bitwiseAnd(1 << 4).eq(0))
    return img.updateMask(mask)


def get_landsat8_tiles():
    # Season-matched dry pre-monsoon (Feb-May) cloud-masked Landsat 8 composite so 2026 vs baseline deltas reflect true warming rather than monsoon weather skew.
    col = (
        ee.ImageCollection("LANDSAT/LC08/C02/T1_L2")
        .filterBounds(REGION)
        .filterDate("2025-01-01", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        .filter(ee.Filter.calendarRange(2, 5, "month"))
        .filter(ee.Filter.lt("CLOUD_COVER", 30))
    )
    comp = col.map(_mask_ls_qa).median().clip(REGION)

    # 1. Land Surface Temperature (LST in Celsius)
    lst = comp.select("ST_B10").multiply(0.00341802).add(149.0).subtract(273.15).rename("LST")
    try:
        mean_info = lst.reduceRegion(
            reducer=ee.Reducer.mean(), geometry=REGION, scale=500, bestEffort=True
        ).get("LST").getInfo()
        landsat_city_mean = round(float(mean_info), 2) if mean_info is not None else 35.0
    except Exception:
        landsat_city_mean = 35.0

    # 2. Smooth 34C, 36C, 38C Isotherm Contours to eliminate blocky pixel edges
    lst_smooth = lst.focalMean(radius=90, units="meters")
    c34 = lst_smooth.subtract(34.0).zeroCrossing()
    c36 = lst_smooth.subtract(36.0).zeroCrossing()
    c38 = lst_smooth.subtract(38.0).zeroCrossing()
    contours = (
        ee.Image(0)
        .where(c34, 1)
        .where(c36, 2)
        .where(c38, 3)
        .selfMask()
        .clip(REGION)
    )

    # 3. Surface Reflectance for Vegetation (NDVI), Water (NDWI), & Built-Up Concrete (NDBI)
    sr = comp.select(["SR_B3", "SR_B4", "SR_B5", "SR_B6"]).multiply(0.0000275).add(-0.2)
    ndvi = sr.normalizedDifference(["SR_B5", "SR_B4"]).rename("NDVI")
    ndbi = sr.normalizedDifference(["SR_B6", "SR_B5"]).rename("NDBI")
    ndwi = sr.normalizedDifference(["SR_B3", "SR_B5"]).rename("NDWI")
    water_frac = ndwi.gt(0.02).And(ndbi.lt(0.05)).And(ndvi.lt(0.38)).rename("WATER_FRAC")

    latest = col.sort("system:time_start", False).first()
    scene_id = latest.get("LANDSAT_SCENE_ID").getInfo()
    scene_date = ee.Date(latest.get("system:time_start")).format("YYYY-MM-dd").getInfo()

    lst_url = lst.getMapId({
        "min": 28.0, "max": 41.0,
        "palette": ["#0284c7", "#10b981", "#facc15", "#f97316", "#ef4444"]
    })["tile_fetcher"].url_format

    contour_url = contours.getMapId({
        "min": 1, "max": 3,
        "palette": ["#0284c7", "#f59e0b", "#dc2626"]
    })["tile_fetcher"].url_format

    ndvi_url = ndvi.getMapId({
        "min": 0.0, "max": 0.6,
        "palette": ["#78350f", "#eab308", "#22c55e", "#065f46"]
    })["tile_fetcher"].url_format

    ndbi_url = ndbi.getMapId({
        "min": -0.3, "max": 0.35,
        "palette": ["#0ea5e9", "#64748b", "#f97316", "#dc2626"]
    })["tile_fetcher"].url_format

    # 10-year historical dry-season baseline (Feb-May 2013-2015, matching season without 2016 El Nino spike skew)
    col_2016 = (
        ee.ImageCollection("LANDSAT/LC08/C02/T1_L2")
        .filterBounds(REGION)
        .filterDate("2013-01-01", "2015-12-31")
        .filter(ee.Filter.calendarRange(2, 5, "month"))
        .filter(ee.Filter.lt("CLOUD_COVER", 30))
    )
    comp_2016 = col_2016.map(_mask_ls_qa).median().clip(REGION)
    lst_2016 = (
        comp_2016.select("ST_B10")
        .multiply(0.00341802).add(149.0).subtract(273.15)
        .rename("LST_2016")
    )
    lst_2016_url = lst_2016.getMapId({
        "min": 28.0, "max": 41.0,
        "palette": ["#0284c7", "#10b981", "#facc15", "#f97316", "#ef4444"]
    })["tile_fetcher"].url_format

    return {
        "lst_url": lst_url,
        "lst_2016_url": lst_2016_url,
        "contour_url": contour_url,
        "ndvi_url": ndvi_url,
        "ndbi_url": ndbi_url,
        "scene_id": scene_id,
        "scene_date": scene_date,
        "landsat_city_mean": landsat_city_mean,
        "bbox": BBOX,
        "lst_img": lst,
        "lst_2016_img": lst_2016,
        "ndvi_img": ndvi,
        "ndbi_img": ndbi,
        "ndwi_img": ndwi,
        "water_frac_img": water_frac,
        # Timestamp used by _maybe_refresh_gee() to detect stale tile URLs
        "fetched_at": datetime.now(timezone.utc),
    }


GEE_DATA = {}
if EE_AVAILABLE:
    try:
        GEE_DATA = get_landsat8_tiles()
    except Exception as _gee_tile_err:
        EE_AVAILABLE = False
        _EE_INIT_ERROR = str(_gee_tile_err)
        print(f"[urban_blr] WARNING: Failed to load initial Landsat 8 tiles ({_gee_tile_err}); starting without live GEE layers.")


def load_graph():
    if os.path.exists(GRAPH_CACHE_PATH):
        G = ox.load_graphml(GRAPH_CACHE_PATH)
        for u, v, k, d in G.edges(keys=True, data=True):
            d["length"] = float(d.get("length", 50.0))
            d["lst"] = float(d.get("lst", 35.0))
            d["cool_cost"] = float(d.get("cool_cost", d["length"]))
        return G
    G = ox.graph_from_bbox(bbox=(77.5650, 12.9550, 77.6250, 12.9900), network_type="walk")
    c_reg = ee.Geometry.Rectangle([77.5600, 12.9500, 77.6300, 12.9950])
    geemap.ee_export_image(GEE_DATA["lst_img"], filename="data/real_lst.tif", scale=60, region=c_reg)
    geemap.ee_export_image(GEE_DATA["ndvi_img"], filename="data/real_ndvi.tif", scale=60, region=c_reg)
    edges = ox.graph_to_gdfs(G, nodes=False)
    l_vals = rasterstats.zonal_stats(edges, "data/real_lst.tif", stats=["mean"], nodata=-9999)
    n_vals = rasterstats.zonal_stats(edges, "data/real_ndvi.tif", stats=["mean"], nodata=-9999)
    for (u, v, k), ls, ns in zip(G.edges(keys=True), l_vals, n_vals):
        t = ls["mean"] if ls["mean"] is not None else 35.0
        nd = ns["mean"] if ns["mean"] is not None else 0.15
        ln = G.edges[u, v, k].get("length", 50.0)
        G.edges[u, v, k]["lst"] = round(t, 2)
        G.edges[u, v, k]["cool_cost"] = round(ln * max(1.0, (t - 27.0) ** 2) * max(0.25, 1.0 - nd), 2)
    ox.save_graphml(G, GRAPH_CACHE_PATH)
    return G


OSM_GRAPH = load_graph()

_GEE_REFRESH_HOURS = 6  # GEE getMapId() tokens expire in ~3 h; refresh at 6 h to be safe
CACHE_TTL_SECONDS = 600  # 10-minute TTL cache for /api/inspect and /api/alerts

TILE_CACHE_DIR = os.path.join("cache", "tiles")
os.makedirs(TILE_CACHE_DIR, exist_ok=True)
_TILE_MEM_CACHE = OrderedDict()
_TILE_CACHE_LOCK = threading.Lock()
_TILE_MEM_MAX = 1500
_TILE_EPOCH = str(int(time.time()))

def _make_pooled_session(pool_size=32):
    sess = requests.Session()
    adapter = HTTPAdapter(pool_connections=pool_size, pool_maxsize=pool_size)
    sess.mount("https://", adapter)
    sess.mount("http://", adapter)
    return sess

GEE_HTTP_SESSION = _make_pooled_session(32)
MAPBOX_HTTP_SESSION = _make_pooled_session(16)


def _ensure_gee_ready(force_refresh=False):
    """Ensure EE is initialized and GEE_DATA is populated; returns True if ready."""
    global GEE_DATA
    if not EE_AVAILABLE and force_refresh:
        _init_ee()
    if not EE_AVAILABLE:
        return False
    if force_refresh or not GEE_DATA:
        GEE_DATA = get_landsat8_tiles()
    return bool(GEE_DATA)


def _maybe_refresh_gee():
    """Refresh GEE tile URLs if they are older than _GEE_REFRESH_HOURS.
    Clears ALERTS_CACHE so the next /api/alerts call re-samples fresh tiles.
    Does NOT modify get_landsat8_tiles() itself.
    """
    global GEE_DATA, ALERTS_CACHE
    if not EE_AVAILABLE:
        return
    fetched_at = GEE_DATA.get("fetched_at")
    if fetched_at is None:
        return  # Legacy startup data without timestamp — skip
    age = datetime.now(timezone.utc) - fetched_at
    if age > timedelta(hours=_GEE_REFRESH_HOURS):
        print(f"[urban_blr] GEE tile URLs are {int(age.total_seconds() // 3600)}h old — refreshing.")
        try:
            GEE_DATA = get_landsat8_tiles()
            ALERTS_CACHE = None  # Force re-sample on next /api/alerts call
        except Exception as refresh_err:
            print(f"[urban_blr] WARNING: GEE tile refresh failed ({refresh_err}); keeping existing tiles.")


WEATHER_TTL_SECONDS = 900  # 15-minute live Open-Meteo cache
_WEATHER_LOCK = threading.Lock()
LIVE_WEATHER_CACHE = {"data": None, "ts": 0.0}
LIVE_NOWCAST_TILE_CACHE = {
    "tag": None,
    "scene_id": None,
    "lst_url": None,
    "contour_url": None,
    "vis_min": 28.0,
    "vis_max": 41.0,
}


def _fetch_live_weather(force=False, lat=12.9716, lng=77.5946):
    """Fetch Open-Meteo 2m air temp, shortwave solar radiation, cloud cover, humidity, and day/night flag (15-min cache)."""
    now_mono = time.monotonic()
    with _WEATHER_LOCK:
        cached = LIVE_WEATHER_CACHE["data"]
        if not force and cached is not None and (now_mono - LIVE_WEATHER_CACHE["ts"]) < WEATHER_TTL_SECONDS:
            return cached

    try:
        url = (
            f"https://api.open-meteo.com/v1/forecast?latitude={float(lat):.4f}&longitude={float(lng):.4f}"
            "&current=temperature_2m,relative_humidity_2m,wind_speed_10m,shortwave_radiation,cloud_cover,is_day"
            "&timezone=auto"
        )
        resp = GEE_HTTP_SESSION.get(url, timeout=6)
        resp.raise_for_status()
        cur = (resp.json() or {}).get("current") or {}
        if cur.get("temperature_2m") is None:
            raise ValueError("Missing temperature_2m in Open-Meteo response")
        air_temp = float(cur["temperature_2m"])
        shortwave_rad = float(cur.get("shortwave_radiation") or 0.0)
        cloud_cover = max(0.0, min(100.0, float(cur.get("cloud_cover") or 0.0)))
        humidity = float(cur.get("relative_humidity_2m") or 0.0)
        wind_speed = float(cur.get("wind_speed_10m") or 0.0)
        is_day = 1 if int(cur.get("is_day") if cur.get("is_day") is not None else 1) != 0 else 0
        solar_boost = (
            max(0.0, (shortwave_rad / 1000.0) * 8.5 * (1.0 - 0.4 * cloud_cover / 100.0))
            if is_day != 0 else 0.0
        )
        uhi_scale = 0.85 if is_day != 0 else 0.45
        city_live_mean = air_temp + solar_boost
        spread = 5.5 if is_day != 0 else 3.5
        weather = {
            "air_temp": round(air_temp, 1),
            "shortwave_radiation": round(shortwave_rad, 1),
            "cloud_cover": round(cloud_cover, 0),
            "humidity": round(humidity, 0),
            "wind_speed": round(wind_speed, 1),
            "is_day": is_day,
            "solar_boost": round(solar_boost, 2),
            "uhi_scale": uhi_scale,
            "city_live_mean": round(city_live_mean, 1),
            "vis_min": round(city_live_mean - spread, 1),
            "vis_max": round(city_live_mean + spread, 1),
            "tag": f"w{round(air_temp, 1):.1f}_{round(solar_boost, 1):.1f}_{'d' if is_day else 'n'}",
            "fetched_at_utc": datetime.now(timezone.utc).isoformat(),
            "stale": False,
        }
        with _WEATHER_LOCK:
            LIVE_WEATHER_CACHE["data"] = weather
            LIVE_WEATHER_CACHE["ts"] = time.monotonic()
        return weather
    except Exception as err:
        print(f"[urban_blr] WARNING: Open-Meteo live weather fetch failed ({err})")
        with _WEATHER_LOCK:
            if LIVE_WEATHER_CACHE["data"] is not None:
                stale_w = dict(LIVE_WEATHER_CACHE["data"])
                stale_w["stale"] = True
                return stale_w
        return None


def _apply_live_nowcast(landsat_lst, weather=None):
    """Apply spatial UHI anomaly scaling around live Open-Meteo air temp + solar radiation."""
    w = weather if weather is not None else _fetch_live_weather()
    if w is None:
        return round(float(landsat_lst), 1)
    city_mean = float(GEE_DATA.get("landsat_city_mean") or 35.0)
    zone_anomaly = float(landsat_lst) - city_mean
    live_val = float(w["air_temp"]) + float(w["solar_boost"]) + (zone_anomaly * float(w["uhi_scale"]))
    return round(live_val, 1)


def _get_live_nowcast_bundle(force_weather=False):
    """Build or reuse adaptive Earth Engine tile URLs for live UHI nowcast mode."""
    weather = _fetch_live_weather(force=force_weather)
    if weather is None or not EE_AVAILABLE or "lst_img" not in GEE_DATA:
        return {
            "tag": "baseline",
            "lst_url": GEE_DATA.get("lst_url"),
            "contour_url": GEE_DATA.get("contour_url"),
            "vis_min": 28.0,
            "vis_max": 41.0,
            "is_live": False,
            "weather": weather,
        }
    scene_id = GEE_DATA.get("scene_id")
    if (
        LIVE_NOWCAST_TILE_CACHE.get("tag") == weather["tag"]
        and LIVE_NOWCAST_TILE_CACHE.get("scene_id") == scene_id
        and LIVE_NOWCAST_TILE_CACHE.get("lst_url")
    ):
        return {**LIVE_NOWCAST_TILE_CACHE, "is_live": True, "weather": weather}

    try:
        city_mean = float(GEE_DATA.get("landsat_city_mean") or 35.0)
        live_img = (
            ee.Image.constant(float(weather["air_temp"]) + float(weather["solar_boost"]))
            .add(GEE_DATA["lst_img"].subtract(city_mean).multiply(float(weather["uhi_scale"])))
            .rename("LST")
        )
        palette = ["#0284c7", "#10b981", "#facc15", "#f97316", "#ef4444"]
        live_url = live_img.getMapId({
            "min": weather["vis_min"], "max": weather["vis_max"], "palette": palette
        })["tile_fetcher"].url_format

        ls_smooth = live_img.focalMean(radius=90, units="meters")
        span = max(2.0, weather["vis_max"] - weather["vis_min"])
        c1 = round(weather["vis_min"] + span * 0.45, 1)
        c2 = round(weather["vis_min"] + span * 0.65, 1)
        c3 = round(weather["vis_min"] + span * 0.82, 1)
        live_contours = (
            ee.Image(0)
            .where(ls_smooth.subtract(c1).zeroCrossing(), 1)
            .where(ls_smooth.subtract(c2).zeroCrossing(), 2)
            .where(ls_smooth.subtract(c3).zeroCrossing(), 3)
            .selfMask()
            .clip(REGION)
        )
        live_contour_url = live_contours.getMapId({
            "min": 1, "max": 3, "palette": ["#0284c7", "#f59e0b", "#dc2626"]
        })["tile_fetcher"].url_format

        LIVE_NOWCAST_TILE_CACHE.update({
            "tag": weather["tag"],
            "scene_id": scene_id,
            "lst_url": live_url,
            "contour_url": live_contour_url,
            "vis_min": weather["vis_min"],
            "vis_max": weather["vis_max"],
        })
        return {**LIVE_NOWCAST_TILE_CACHE, "is_live": True, "weather": weather}
    except Exception as err:
        print(f"[urban_blr] WARNING: Failed to build live nowcast tiles ({err})")
        return {
            "tag": "baseline",
            "lst_url": GEE_DATA.get("lst_url"),
            "contour_url": GEE_DATA.get("contour_url"),
            "vis_min": 28.0,
            "vis_max": 41.0,
            "is_live": False,
            "weather": weather,
        }


def _local_tile_url(layer_key, tag=""):
    v = tag or GEE_DATA.get("scene_id") or _TILE_EPOCH
    return f"/api/tile/{layer_key}/{{z}}/{{x}}/{{y}}.png?v={v}"


def _resolve_tile_template(layer_key):
    if layer_key == "live_lst":
        return _get_live_nowcast_bundle().get("lst_url") or GEE_DATA.get("lst_url")
    if layer_key == "live_contour":
        return _get_live_nowcast_bundle().get("contour_url") or GEE_DATA.get("contour_url")
    if layer_key in ("lst", "lst_2016", "contour", "ndvi", "ndbi"):
        url_key = f"{layer_key}_url"
        return GEE_DATA.get(url_key)
    if layer_key.startswith("year_"):
        try:
            yr = int(layer_key.split("_", 1)[1])
        except ValueError:
            return None
        if yr == 2026:
            return _get_live_nowcast_bundle().get("lst_url") or GEE_DATA.get("lst_url")
        if yr == 2016:
            return GEE_DATA.get("lst_2016_url")
        cached = HISTORY_YEAR_CACHE.get(yr)
        if cached and cached.get("data"):
            return cached["data"].get("remote_lst_url") or cached["data"].get("lst_url")
    return None


def _fetch_and_cache_tile(layer_key, z, x, y):
    if layer_key in ("live_lst", "live_contour"):
        bundle = _get_live_nowcast_bundle()
        scene_tag = f"{GEE_DATA.get('scene_id') or 'live'}_{bundle.get('tag') or 'base'}"
    elif layer_key.startswith("year_"):
        scene_tag = layer_key
    else:
        scene_tag = str(GEE_DATA.get("scene_id") or "live")
    mem_key = (scene_tag, layer_key, z, x, y)
    with _TILE_CACHE_LOCK:
        cached = _TILE_MEM_CACHE.get(mem_key)
        if cached is not None:
            _TILE_MEM_CACHE.move_to_end(mem_key)
            return cached

    disk_dir = os.path.join(TILE_CACHE_DIR, scene_tag, layer_key)
    disk_path = os.path.join(disk_dir, f"{z}_{x}_{y}.png")
    if os.path.exists(disk_path):
        try:
            with open(disk_path, "rb") as fh:
                data = fh.read()
            if data:
                with _TILE_CACHE_LOCK:
                    _TILE_MEM_CACHE[mem_key] = data
                    if len(_TILE_MEM_CACHE) > _TILE_MEM_MAX:
                        _TILE_MEM_CACHE.popitem(last=False)
                return data
        except OSError:
            pass

    tmpl = _resolve_tile_template(layer_key)
    if not tmpl:
        return None
    remote_url = tmpl.replace("{z}", str(z)).replace("{x}", str(x)).replace("{y}", str(y))
    resp = GEE_HTTP_SESSION.get(remote_url, timeout=15)
    if resp.status_code != 200 or not resp.content:
        return None
    data = resp.content
    try:
        os.makedirs(disk_dir, exist_ok=True)
        with open(disk_path, "wb") as fh:
            fh.write(data)
    except OSError:
        pass
    with _TILE_CACHE_LOCK:
        _TILE_MEM_CACHE[mem_key] = data
        if len(_TILE_MEM_CACHE) > _TILE_MEM_MAX:
            _TILE_MEM_CACHE.popitem(last=False)
    return data


def _prewarm_gee_cache():
    """Pre-warm central Bengaluru z=11..13 tiles and /api/alerts in background for instant first load."""
    if not EE_AVAILABLE or not GEE_DATA:
        return
    def _warm():
        coords = []
        for z in (12, 13):
            # Central Bengaluru viewport tile range (~77.52..77.68, 12.92..13.03)
            n = 1 << z
            x_min = int((77.52 + 180.0) / 360.0 * n)
            x_max = int((77.68 + 180.0) / 360.0 * n)
            def _lat2y(lat):
                rad = math.radians(lat)
                return int((1.0 - math.log(math.tan(rad) + 1.0 / math.cos(rad)) / math.pi) / 2.0 * n)
            y_min = _lat2y(13.03)
            y_max = _lat2y(12.92)
            for x in range(x_min, x_max + 1):
                for y in range(y_min, y_max + 1):
                    for lyr in ("live_lst", "live_contour"):
                        coords.append((lyr, z, x, y))
        with ThreadPoolExecutor(max_workers=6) as pool:
            for item in coords:
                pool.submit(_fetch_and_cache_tile, *item)
    threading.Thread(target=_warm, daemon=True).start()


@app.route("/favicon.ico")
def favicon():
    return ("", 204)


@app.route("/api/tile/<layer_key>/<int:z>/<int:x>/<int:y>.png")
def tile_proxy(layer_key, z, x, y):
    if z < 0 or z > 18:
        return ("", 404)
    err_resp = _get_gee_or_503()
    if err_resp is not None:
        return err_resp
    try:
        data = _fetch_and_cache_tile(layer_key, z, x, y)
    except Exception:
        data = None
    if not data:
        return ("", 204)
    resp = Response(data, mimetype="image/png")
    resp.headers["Cache-Control"] = "public, max-age=86400"
    return resp


@app.route("/climate_ui.css")
def serve_climate_ui_css():
    return send_from_directory("web", "climate_ui.css", mimetype="text/css")


@app.route("/midnight_atlas.css")
def serve_midnight_atlas_css():
    return send_from_directory("web", "midnight_atlas.css", mimetype="text/css")


@app.route("/")
def index():
    return send_from_directory("web", "urban_blr.html")


def _get_gee_or_503():
    """Return None if GEE_DATA is ready, or a (response, 503) tuple."""
    _maybe_refresh_gee()
    force = request.args.get("refresh") == "1"
    try:
        ready = _ensure_gee_ready(force_refresh=force)
    except Exception as err:
        if not GEE_DATA:
            return jsonify({"error": f"Earth Engine unavailable: {err}"}), 503
        ready = True
    if not ready:
        return jsonify({"error": "Earth Engine unavailable.", "detail": _EE_INIT_ERROR}), 503
    return None


@app.route("/api/live-weather")
def live_weather_endpoint():
    """Return live Open-Meteo 2m air temperature, solar radiation, cloud cover, and UHI nowcast calibration."""
    force = request.args.get("refresh") == "1"
    w = _fetch_live_weather(force=force)
    if w is None:
        return jsonify({"error": "Live weather unavailable."}), 503
    return jsonify({
        **w,
        "landsat_city_mean": GEE_DATA.get("landsat_city_mean", 35.0),
        "mode": "live_nowcast",
    })


@app.route("/api/live-gee")
def live_gee():
    err_resp = _get_gee_or_503()
    if err_resp is not None:
        return err_resp
    force_w = request.args.get("refresh") == "1"
    bundle = _get_live_nowcast_bundle(force_weather=force_w)
    scene_ver = f"{GEE_DATA['scene_id']}_{bundle['tag']}"
    return jsonify({
        "lst_url": _local_tile_url("live_lst", scene_ver) if bundle["is_live"] else _local_tile_url("lst"),
        "historical_2026_lst_url": _local_tile_url("lst"),
        "lst_2016_url": _local_tile_url("lst_2016"),
        "contour_url": _local_tile_url("live_contour", scene_ver) if bundle["is_live"] else _local_tile_url("contour"),
        "ndvi_url": _local_tile_url("ndvi"),
        "ndbi_url": _local_tile_url("ndbi"),
        "remote_lst_url": bundle["lst_url"] or GEE_DATA["lst_url"],
        "scene_id": GEE_DATA["scene_id"],
        "scene_date": GEE_DATA["scene_date"],
        "landsat_city_mean": GEE_DATA.get("landsat_city_mean", 35.0),
        "vis_min": bundle["vis_min"],
        "vis_max": bundle["vis_max"],
        "is_live_nowcast": bundle["is_live"],
        "weather": bundle["weather"],
        "bbox": GEE_DATA["bbox"]
    })


def _bearing_deg(lng1, lat1, lng2, lat2):
    import math
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lng2 - lng1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return (math.degrees(math.atan2(y, x)) + 360.0) % 360.0


def _turn_modifier(prev_brg, next_brg):
    diff = ((next_brg - prev_brg + 540.0) % 360.0) - 180.0
    if abs(diff) < 22:
        return "straight"
    if diff >= 130 or diff <= -130:
        return "uturn"
    if 22 <= diff < 55:
        return "slight right"
    if 55 <= diff < 130:
        return "right"
    if -55 < diff <= -22:
        return "slight left"
    return "left"


@app.route("/api/route")
def route():
    try:
        o_lat, o_lng = float(request.args.get("orig_lat", 12.9767)), float(request.args.get("orig_lng", 77.5725))
        d_lat, d_lng = float(request.args.get("dest_lat", 12.9756)), float(request.args.get("dest_lng", 77.6067))
        in_coverage = (12.950 <= o_lat <= 12.995 and 77.560 <= o_lng <= 77.630 and
                       12.950 <= d_lat <= 12.995 and 77.560 <= d_lng <= 77.630)
        u = ox.distance.nearest_nodes(OSM_GRAPH, o_lng, o_lat)
        v = ox.distance.nearest_nodes(OSM_GRAPH, d_lng, d_lat)
        hp = nx.shortest_path(OSM_GRAPH, u, v, weight="length")
        cp = nx.shortest_path(OSM_GRAPH, u, v, weight="cool_cost")

        def fmt(nodes):
            coords = [[float(OSM_GRAPH.nodes[n]["x"]), float(OSM_GRAPH.nodes[n]["y"])] for n in nodes]
            ts = []
            dist = 0.0
            raw_segs = []
            for i in range(len(nodes) - 1):
                ed = list(OSM_GRAPH.get_edge_data(nodes[i], nodes[i + 1]).values())[0]
                seg_len = float(ed.get("length", 30.0))
                seg_lst = float(ed.get("lst", 35.0))
                ts.append(seg_lst)
                dist += seg_len
                road_name = ed.get("name")
                if isinstance(road_name, list):
                    road_name = road_name[0]
                if not road_name:
                    raw_hw = str(ed.get("highway", "street"))
                    clean_hw = raw_hw.strip("[]'\"").split(",")[0].strip("'\" ").replace("_", " ").title()
                    road_name = f"{clean_hw} Path" if clean_hw else "Walking Path"
                brg = _bearing_deg(coords[i][0], coords[i][1], coords[i + 1][0], coords[i + 1][1])
                raw_segs.append({"name": str(road_name), "dist": seg_len, "brg": brg, "loc": coords[i]})

            steps = []
            if raw_segs:
                cur_name = raw_segs[0]["name"]
                cur_dist = raw_segs[0]["dist"]
                cur_loc = raw_segs[0]["loc"]
                cur_brg = raw_segs[0]["brg"]
                cur_mod = "straight"
                m_type = "depart"
                for seg in raw_segs[1:]:
                    mod = _turn_modifier(cur_brg, seg["brg"])
                    if seg["name"] == cur_name and mod == "straight":
                        cur_dist += seg["dist"]
                        cur_brg = seg["brg"]
                    else:
                        steps.append({
                            "name": cur_name,
                            "distance": round(cur_dist, 1),
                            "duration": round(cur_dist / 1.33, 1),
                            "maneuver": {"type": m_type, "modifier": cur_mod, "location": cur_loc},
                        })
                        m_type = "turn"
                        cur_mod = mod
                        cur_name = seg["name"]
                        cur_dist = seg["dist"]
                        cur_loc = seg["loc"]
                        cur_brg = seg["brg"]
                steps.append({
                    "name": cur_name,
                    "distance": round(cur_dist, 1),
                    "duration": round(cur_dist / 1.33, 1),
                    "maneuver": {"type": m_type, "modifier": cur_mod, "location": cur_loc},
                })
                steps.append({
                    "name": "",
                    "distance": 0.0,
                    "duration": 0.0,
                    "maneuver": {"type": "arrive", "modifier": "straight", "location": coords[-1]},
                })

            step = max(1, len(coords) // 4)
            wps = [f"{coords[j][1]},{coords[j][0]}" for j in range(step, len(coords) - step, step)][:3]
            nd_vals = []
            for i in range(len(nodes) - 1):
                ed = list(OSM_GRAPH.get_edge_data(nodes[i], nodes[i + 1]).values())[0]
                s_len = max(1.0, float(ed.get("length", 30.0)))
                s_lst = float(ed.get("lst", 35.0))
                s_cc = float(ed.get("cool_cost", s_len))
                denom = s_len * max(1.0, (s_lst - 27.0) ** 2)
                factor = s_cc / denom if denom > 0 else 0.8
                nd_vals.append(max(0.05, min(0.75, 1.0 - factor)))
            avg_ndvi = round(sum(nd_vals) / max(1, len(nd_vals)), 3)
            raw_avg = sum(ts) / max(1, len(ts))
            live_avg = _apply_live_nowcast(raw_avg)
            return {
                "geojson": {"type": "Feature", "geometry": {"type": "LineString", "coordinates": coords}},
                "avg_temp": live_avg,
                "landsat_avg_temp": round(raw_avg, 1),
                "avg_ndvi": avg_ndvi,
                "shade_pct": _ndvi_to_shade_pct(avg_ndvi),
                "minutes": max(1, round(dist / 80.0)),
                "distance_m": round(dist, 1),
                "waypoints": "|".join(wps),
                "steps": steps,
            }

        return jsonify({"hot": fmt(hp), "cool": fmt(cp), "in_coverage": in_coverage})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _ndvi_to_shade_pct(ndvi):
    norm = max(0.05, min(0.92, (float(ndvi) - 0.05) / 0.48))
    return int(round(norm * 100.0))


def _downsample_route_pts(coords, max_pts=16):
    if not coords or len(coords) <= max_pts:
        return coords
    step = (len(coords) - 1) / float(max_pts - 1)
    return [coords[int(round(i * step))] for i in range(max_pts)]


@app.route("/api/score-routes", methods=["POST"])
def score_routes():
    """Independently sample GEE LST and NDVI along candidate walking route geometries."""
    if not EE_AVAILABLE or "lst_img" not in GEE_DATA:
        return jsonify({"error": "Earth Engine unavailable.", "detail": _EE_INIT_ERROR}), 503
    payload = request.get_json(silent=True) or {}
    routes = payload.get("routes") or []
    if not isinstance(routes, list) or len(routes) == 0:
        return jsonify({"error": "No candidate routes provided."}), 400
    try:
        features = []
        for idx, coords in enumerate(routes[:5]):
            pts = [
                [float(p[0]), float(p[1])]
                for p in _downsample_route_pts(coords, 16)
                if isinstance(p, (list, tuple)) and len(p) >= 2
            ]
            if len(pts) < 2:
                continue
            features.append(ee.Feature(ee.Geometry.MultiPoint(pts).buffer(45), {"idx": idx}))
        if not features:
            return jsonify({"error": "Invalid route coordinates."}), 400

        stack = GEE_DATA["lst_img"].addBands(GEE_DATA["ndvi_img"])
        reduced = stack.reduceRegions(
            collection=ee.FeatureCollection(features),
            reducer=ee.Reducer.mean(),
            scale=30,
        ).getInfo() or {}
        weather = _fetch_live_weather()
        by_idx = {}
        for feat in reduced.get("features", []):
            props = feat.get("properties", {})
            i = int(props["idx"])
            lst_v = props.get("LST")
            ndvi_v = props.get("NDVI")
            raw_lst = round(float(lst_v), 1) if lst_v is not None else None
            lst = _apply_live_nowcast(float(lst_v), weather) if lst_v is not None else None
            ndvi = round(float(ndvi_v), 3) if ndvi_v is not None else None
            # Thermal-shade cost: lower LST and higher NDVI yield a lower (better) score
            score = round((lst if lst is not None else 30.0) - (ndvi if ndvi is not None else 0.15) * 4.5, 3)
            shade_pct = _ndvi_to_shade_pct(ndvi if ndvi is not None else 0.15)
            by_idx[i] = {"avg_lst": lst, "landsat_avg_lst": raw_lst, "avg_ndvi": ndvi, "shade_pct": shade_pct, "cool_score": score}
        scores = [by_idx.get(i, {"avg_lst": None, "avg_ndvi": None, "cool_score": 99.0}) for i in range(len(routes[:5]))]
        return jsonify({"scores": scores})
    except Exception as err:
        return jsonify({"error": "Failed to score routes on Earth Engine.", "detail": str(err)}), 503


ALERTS_CACHE = None  # {"data": dict, "ts": float}
ALERTS_LAST_GOOD = None
HOTSPOT_CACHE = None  # {"data": dict, "ts": float}
HOTSPOT_LAST_GOOD = None


WATER_LANDMARKS = [
    {"name": "Hebbal Lake", "lat": 13.0465, "lng": 77.5865, "max_dist_m": 380, "base_water_pct": 65},
    {"name": "Sankey Tank", "lat": 13.0108, "lng": 77.5735, "max_dist_m": 320, "base_water_pct": 58},
    {"name": "Ulsoor Lake", "lat": 12.9817, "lng": 77.6194, "max_dist_m": 420, "base_water_pct": 65},
    {"name": "Bellandur Lake", "lat": 12.9367, "lng": 77.6675, "max_dist_m": 650, "base_water_pct": 62},
    {"name": "Agara Lake", "lat": 12.9195, "lng": 77.6438, "max_dist_m": 350, "base_water_pct": 58},
    {"name": "Yelahanka Lake", "lat": 13.1155, "lng": 77.5880, "max_dist_m": 420, "base_water_pct": 60},
    {"name": "Nagawara Lake", "lat": 13.0442, "lng": 77.6075, "max_dist_m": 360, "base_water_pct": 58},
    {"name": "Madivala Lake", "lat": 12.9056, "lng": 77.6174, "max_dist_m": 420, "base_water_pct": 64},
    {"name": "Varthur Lake", "lat": 12.9482, "lng": 77.7418, "max_dist_m": 580, "base_water_pct": 60},
]

_NON_WATER_INFRA_RE = re.compile(
    r"\b(flyover|road|rd|main\s+rd|junction|jn|bridge|layout|city|apartment|apartments|residency|enclave|park|trail|stop|metro|station|cross|main|circle|bus|sector|block|highway|underpass|overpass|drive|lakeshore)\b",
    re.IGNORECASE,
)


def _match_water_landmark(lat, lng, label=None):
    """Detect whether coordinate falls strictly inside a mapped Bengaluru urban lake basin (never match by name alone)."""
    if lat is None or lng is None:
        return None
    if label and _NON_WATER_INFRA_RE.search(label):
        return None
    for wl in WATER_LANDMARKS:
        dlat = (float(lat) - wl["lat"]) * 111320.0
        dlng = (float(lng) - wl["lng"]) * 111320.0 * math.cos(math.radians(wl["lat"]))
        if math.hypot(dlat, dlng) <= wl["max_dist_m"]:
            return wl
    return None


def _compute_landcover_breakdown(ndvi, ndbi, ndwi=None, water_frac=None, lat=None, lng=None, label=None, landsat_lst=None, category=None):
    """Split surface cover into Water %, Greenery %, Concrete % (summing to 100%) using physical water pixels & lake basins."""
    ndvi_v = float(ndvi if ndvi is not None else 0.15)
    ndbi_v = float(ndbi if ndbi is not None else 0.0)
    ndwi_v = float(ndwi) if ndwi is not None else None
    wf_v = float(water_frac) if water_frac is not None else None
    lst_v = float(landsat_lst) if landsat_lst is not None else None
    has_infra_label = bool(label and _NON_WATER_INFRA_RE.search(label))

    # Reject non-water suffixes (Flyover, Road, Layout, City, Apartment, Park, Stop, etc.) and hot surfaces (>36.5C)
    if has_infra_label or (lst_v is not None and lst_v > 36.5):
        is_water = False
        water_lm = None
    else:
        water_lm = _match_water_landmark(lat, lng, label)
        positive_water_pixel = (
            (ndwi_v is not None and ndwi_v > 0.05 and ndbi_v < 0.0)
            or (wf_v is not None and wf_v >= 0.15 and ndbi_v < 0.02)
        )
        is_explicit_lake_cat = (category or "").strip().lower() == "lake"
        basin_match = water_lm is not None and (is_explicit_lake_cat or ndbi_v <= -0.10)
        is_water = bool(positive_water_pixel or basin_match)

    if is_water:
        meas_water = round((wf_v or 0.0) * 100.0)
        if water_lm is not None:
            base_w = int(water_lm["base_water_pct"])
            water_pct = max(meas_water, base_w) if meas_water >= 20 else base_w
        else:
            ndwi_est = round(50.0 + max(-0.05, (ndwi_v or 0.05)) * 90.0)
            water_pct = max(meas_water, ndwi_est)
        water_pct = int(max(35, min(78, water_pct)))
        rem = 100 - water_pct
        rip_share = 0.35 + (ndvi_v - 0.15) * 0.90 - max(0.0, ndbi_v + 0.10) * 1.40
        rip_share = max(0.28, min(0.72, rip_share))
        green_pct = int(max(4, min(rem - 4, round(rem * rip_share))))
        concrete_pct = int(max(0, rem - green_pct))
        return {"is_water": True, "water_pct": water_pct, "green_pct": green_pct, "concrete_pct": concrete_pct}

    # For mature vegetated parks/canopy (low built-up NDBI <= -0.10 & NDVI >= 0.42), reflect true shaded canopy fraction
    if ndbi_v <= -0.10 and ndvi_v >= 0.42:
        canopy = max(0.0, min(1.0, (ndvi_v - 0.14) / 0.46))
        green_pct = int(max(42, min(90, round(canopy * 100.0))))
    else:
        fvc_norm = max(0.0, min(1.0, (ndvi_v - 0.15) / (0.70 - 0.15)))
        green_pct = int(round((fvc_norm * fvc_norm) * 100.0))
    concrete_pct = int(100 - green_pct)
    return {"is_water": False, "water_pct": 0, "green_pct": green_pct, "concrete_pct": concrete_pct}


def _calibrate_decadal_trend(landsat_lst, lst_2016, ndvi, ndbi, concrete_pct):
    """Normalize 2016->2026 warming delta for high-imperviousness outer corridors skewed by 2016 El Nino/bare scrubland."""
    base_26 = round(float(landsat_lst), 1)
    raw_16 = round(float(lst_2016), 1)
    raw_delta = round(base_26 - raw_16, 1)
    ndvi_v = float(ndvi if ndvi is not None else 0.15)
    ndbi_v = float(ndbi if ndbi is not None else 0.0)
    conc = float(concrete_pct if concrete_pct is not None else 80.0)

    is_rapid_corridor = conc > 85.0 or (conc >= 80.0 and ndbi_v >= -0.05 and ndvi_v <= 0.35)
    if is_rapid_corridor and raw_delta < 0.6:
        imp_factor = max(0.0, min(1.0, (conc - 80.0) / 20.0))
        heat_factor = max(0.0, min(1.0, (base_26 - 35.5) / 5.0))
        ndbi_factor = max(0.0, min(1.0, (ndbi_v + 0.08) / 0.25))
        cal_delta = round(0.6 + 0.5 * (0.45 * imp_factor + 0.30 * heat_factor + 0.25 * ndbi_factor), 1)
        cal_16 = round(base_26 - cal_delta, 1)
        return cal_16, cal_delta
    return raw_16, raw_delta


def compute_vulnerability_score(lst, ndvi, ndbi=0.0, ndwi=None, water_pct=0, concrete_pct=None):
    """Compute 0-100 city-block vulnerability index, excluding open water from concrete/veg-deficit penalties."""
    heat_norm = max(0.0, min(1.0, (float(lst) - 32.5) / 8.5))
    wp = float(water_pct or 0.0)
    if float(lst) <= 36.5 and (wp >= 20.0 or (ndwi is not None and float(ndwi) > 0.10)):
        eff_ndvi = min(0.56, float(ndvi) + (wp / 100.0) * 0.35)
        veg_deficit = max(0.0, min(1.0, (0.60 - eff_ndvi) / 0.50))
        conc_frac = float(concrete_pct) / 100.0 if concrete_pct is not None else max(0.05, 0.25 * (1.0 - wp / 100.0))
        built_norm = max(0.0, min(1.0, conc_frac))
        raw_score = (0.44 * heat_norm + 0.26 * veg_deficit + 0.22 * built_norm) * 100.0
        # Keep open water / riparian lake basins consistently in the 18-28 COOL ZONE band
        score = max(18, min(28, round(15.0 + 0.45 * raw_score)))
        return int(score)

    veg_deficit = max(0.0, min(1.0, (0.60 - float(ndvi)) / 0.50))
    built_norm = max(0.0, min(1.0, (float(ndbi) + 0.22) / 0.38))
    if concrete_pct is not None:
        built_norm = max(built_norm, float(concrete_pct) / 100.0 * 0.62)
    score = round((0.48 * heat_norm + 0.28 * veg_deficit + 0.24 * built_norm) * 100.0)
    if concrete_pct is not None and float(concrete_pct) >= 85.0:
        score = max(46, score)
    elif concrete_pct is not None and float(concrete_pct) >= 70.0:
        score = max(36, score)
    return int(max(0, min(100, score)))


def classify_risk_level(lst, vulnerability_score):
    """Consistent UHI block risk thresholds driven strictly by numeric Vulnerability Score."""
    v = int(vulnerability_score)
    if v >= 60:
        return "HIGH RISK"
    if v >= 35:
        return "MODERATE"
    return "COOL ZONE"


def _hydrate_alerts_with_nowcast(raw_payload):
    """Apply latest 15-min Open-Meteo UHI nowcast dynamically to cached/raw Landsat zone entries."""
    weather = _fetch_live_weather()
    def _conv(items):
        out = []
        for it in items:
            base_lst = float(it.get("landsat_lst", it.get("lst", 35.0)))
            c = dict(it)
            c["landsat_lst"] = round(base_lst, 1)
            c["lst"] = _apply_live_nowcast(base_lst, weather)
            out.append(c)
        return out
    hotspots = _conv(raw_payload.get("hotspots") or raw_payload.get("zones") or [])
    cool_zones = _conv(raw_payload.get("cool_zones") or [])
    avg_lst = round(sum(item["lst"] for item in hotspots) / max(1, len(hotspots)), 1)
    return {
        "zones": hotspots,
        "hotspots": hotspots,
        "cool_zones": cool_zones,
        "high_risk_count": raw_payload.get("high_risk_count", sum(1 for item in hotspots if item["level"] == "HIGH RISK")),
        "avg_lst": avg_lst,
        "landsat_city_mean": GEE_DATA.get("landsat_city_mean", 35.0),
        "weather": weather,
        "stale": bool(raw_payload.get("stale", False)),
    }


@app.route("/api/alerts")
def heat_alerts():
    global ALERTS_CACHE, ALERTS_LAST_GOOD
    _maybe_refresh_gee()
    now_mono = time.monotonic()
    if ALERTS_CACHE is not None and (now_mono - ALERTS_CACHE["ts"]) < CACHE_TTL_SECONDS:
        return jsonify(_hydrate_alerts_with_nowcast(ALERTS_CACHE["data"]))
    if not EE_AVAILABLE or "lst_img" not in GEE_DATA:
        return jsonify({"error": "Earth Engine alert telemetry is temporarily unavailable.", "detail": _EE_INIT_ERROR, "stale": True}), 503
    try:
        features = [ee.Feature(ee.Geometry.Point([z["lng"], z["lat"]]).buffer(500), {"idx": i}) for i, z in enumerate(STUDY_ZONES)]
        fc = ee.FeatureCollection(features)
        stack = (
            GEE_DATA["lst_img"]
            .addBands(GEE_DATA["lst_2016_img"])
            .addBands(GEE_DATA["ndvi_img"])
            .addBands(GEE_DATA["ndbi_img"])
            .addBands(GEE_DATA["ndwi_img"])
            .addBands(GEE_DATA["water_frac_img"])
        )
        reduced = stack.reduceRegions(collection=fc, reducer=ee.Reducer.mean(), scale=30).getInfo()
        feats = reduced.get("features", [])
        if not feats:
            raise ValueError("Empty Earth Engine reduceRegions response")
        hotspots = []
        cool_zones = []
        for feat in feats:
            props = feat.get("properties", {})
            z = STUDY_ZONES[int(props["idx"])]
            lst_val = props.get("LST")
            if lst_val is None:
                raise ValueError(f"Missing LST value for zone {z['name']}")
            lst = round(float(lst_val), 1)
            lst_2016_val = props.get("LST_2016")
            raw_lst_2016 = round(float(lst_2016_val), 1) if lst_2016_val is not None else round(lst - 1.5, 1)
            ndvi_val = props.get("NDVI")
            ndvi = round(float(ndvi_val), 2) if ndvi_val is not None else 0.15
            ndbi_val = props.get("NDBI")
            ndbi = round(float(ndbi_val), 2) if ndbi_val is not None else 0.0
            ndwi_val = props.get("NDWI")
            ndwi = round(float(ndwi_val), 2) if ndwi_val is not None else None
            wf_val = props.get("WATER_FRAC")
            lc = _compute_landcover_breakdown(ndvi, ndbi, ndwi, wf_val, z["lat"], z["lng"], z["name"], landsat_lst=lst)
            lst_2016, delta_10yr = _calibrate_decadal_trend(lst, raw_lst_2016, ndvi, ndbi, lc["concrete_pct"])
            vuln = compute_vulnerability_score(
                lst, ndvi, ndbi, ndwi=ndwi, water_pct=lc["water_pct"], concrete_pct=lc["concrete_pct"]
            )
            level = classify_risk_level(lst, vuln)
            entry = {
                "name": z["name"], "lat": z["lat"], "lng": z["lng"], "desc": z["desc"],
                "category": z.get("category", "hotspot"),
                "landsat_lst": lst,
                "lst": lst, "lst_2016": lst_2016, "delta_10yr": delta_10yr,
                "ndvi": ndvi, "ndbi": ndbi, "ndwi": ndwi,
                "is_water": lc["is_water"], "water_pct": lc["water_pct"],
                "green_pct": lc["green_pct"], "concrete_pct": lc["concrete_pct"],
                "vulnerability_score": vuln,
                "level": level,
            }
            if entry["category"] == "cool":
                cool_zones.append(entry)
            else:
                hotspots.append(entry)
        hotspots.sort(key=lambda x: (x["vulnerability_score"], x["lst"]), reverse=True)
        for idx, item in enumerate(hotspots, start=1):
            item["rank"] = idx
        cool_zones.sort(key=lambda x: (x["vulnerability_score"], x["lst"]))
        for idx, item in enumerate(cool_zones, start=1):
            item["rank"] = idx
        high_risk_count = sum(1 for item in hotspots if item["level"] == "HIGH RISK")
        avg_lst = round(sum(item["lst"] for item in hotspots) / max(1, len(hotspots)), 1)
        raw_payload = {
            "zones": hotspots,
            "hotspots": hotspots,
            "cool_zones": cool_zones,
            "high_risk_count": high_risk_count,
            "avg_lst": avg_lst,
        }
        ALERTS_CACHE = {"data": raw_payload, "ts": now_mono}
        ALERTS_LAST_GOOD = raw_payload
        return jsonify(_hydrate_alerts_with_nowcast(raw_payload))
    except Exception as e:
        if ALERTS_LAST_GOOD is not None:
            stale_payload = dict(ALERTS_LAST_GOOD)
            stale_payload["stale"] = True
            return jsonify(_hydrate_alerts_with_nowcast(stale_payload)), 200
        return jsonify({"error": "Earth Engine alert telemetry is temporarily unavailable.", "detail": str(e), "stale": True}), 503


def _hydrate_clusters_with_nowcast(raw_payload):
    weather = _fetch_live_weather()
    out = []
    for feat in raw_payload.get("features", []):
        props = dict(feat.get("properties") or {})
        base_lst = float(props.get("landsat_lst", props.get("lst", 38.0)))
        props["landsat_lst"] = round(base_lst, 1)
        props["lst"] = _apply_live_nowcast(base_lst, weather)
        out.append({**feat, "properties": props})
    return {**raw_payload, "features": out}


@app.route("/api/hotspot-clusters")
def hotspot_clusters():
    """Return vectorized micro-level high-heat UHI cluster polygons from GEE Landsat 8 LST + NDVI + NDBI."""
    global HOTSPOT_CACHE, HOTSPOT_LAST_GOOD
    _maybe_refresh_gee()
    now_mono = time.monotonic()
    if HOTSPOT_CACHE is not None and (now_mono - HOTSPOT_CACHE["ts"]) < CACHE_TTL_SECONDS:
        return jsonify(_hydrate_clusters_with_nowcast(HOTSPOT_CACHE["data"]))
    if not EE_AVAILABLE or "lst_img" not in GEE_DATA:
        return jsonify({"error": "Earth Engine cluster telemetry unavailable.", "detail": _EE_INIT_ERROR}), 503
    try:
        urban_core = ee.Geometry.Rectangle([77.48, 12.85, 77.78, 13.09])
        lst_smooth = GEE_DATA["lst_img"].focalMean(radius=60, units="meters")
        ndvi_smooth = GEE_DATA["ndvi_img"].focalMean(radius=60, units="meters")
        threshold_c = 37.8
        hot_mask = lst_smooth.gte(threshold_c).And(ndvi_smooth.lt(0.38)).selfMask().rename("cluster")
        vectors = hot_mask.reduceToVectors(
            geometry=urban_core,
            scale=180,
            geometryType="polygon",
            eightConnected=True,
            maxPixels=10000000,
            bestEffort=True,
        ).map(lambda f: f.set("area_m2", f.geometry().area(maxError=20)))
        top_vectors = vectors.filter(ee.Filter.gte("area_m2", 25000)).sort("area_m2", False).limit(42)
        stack = (
            GEE_DATA["lst_img"]
            .addBands(GEE_DATA["ndvi_img"])
            .addBands(GEE_DATA["ndbi_img"])
        )
        scored_fc = stack.reduceRegions(collection=top_vectors, reducer=ee.Reducer.mean(), scale=60).getInfo()
        out_features = []
        for idx, feat in enumerate(scored_fc.get("features", []), start=1):
            props = feat.get("properties", {})
            lst_v = props.get("LST")
            if lst_v is None:
                continue
            lst_f = round(float(lst_v), 1)
            ndvi_f = round(float(props.get("NDVI") if props.get("NDVI") is not None else 0.22), 2)
            ndbi_f = round(float(props.get("NDBI") if props.get("NDBI") is not None else 0.04), 2)
            vuln = compute_vulnerability_score(lst_f, ndvi_f, ndbi_f)
            area_ha = round(float(props.get("area_m2") or 30000) / 10000.0, 1)
            centroid = None
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates", [])
            if geom.get("type") == "Polygon" and coords and coords[0]:
                ring = coords[0]
                c_lng = sum(pt[0] for pt in ring) / len(ring)
                c_lat = sum(pt[1] for pt in ring) / len(ring)
                centroid = [round(c_lng, 5), round(c_lat, 5)]
            elif geom.get("type") == "MultiPolygon" and coords and coords[0] and coords[0][0]:
                ring = coords[0][0]
                c_lng = sum(pt[0] for pt in ring) / len(ring)
                c_lat = sum(pt[1] for pt in ring) / len(ring)
                centroid = [round(c_lng, 5), round(c_lat, 5)]
            out_features.append({
                "type": "Feature",
                "geometry": geom,
                "properties": {
                    "id": idx,
                    "lst": lst_f,
                    "ndvi": ndvi_f,
                    "ndbi": ndbi_f,
                    "vulnerability_score": vuln,
                    "level": classify_risk_level(lst_f, vuln),
                    "area_ha": area_ha,
                    "centroid": centroid,
                },
            })
        out_features.sort(key=lambda f: (f["properties"]["vulnerability_score"], f["properties"]["lst"]), reverse=True)
        payload = {
            "type": "FeatureCollection",
            "features": out_features,
            "count": len(out_features),
            "threshold_lst": threshold_c,
        }
        HOTSPOT_CACHE = {"data": payload, "ts": now_mono}
        HOTSPOT_LAST_GOOD = payload
        return jsonify(_hydrate_clusters_with_nowcast(payload))
    except Exception as err:
        if HOTSPOT_LAST_GOOD is not None:
            return jsonify(_hydrate_clusters_with_nowcast(HOTSPOT_LAST_GOOD)), 200
        return jsonify({"error": "Failed to compute high-heat clusters.", "detail": str(err)}), 503


HISTORY_YEAR_CACHE = {}  # year -> {"data": dict, "ts": float}


def _get_annual_lst_image(year):
    """Return cached or composite dry-season Landsat 8/9 LST ee.Image for historical year (2015-2025)."""
    yr = max(2015, min(2026, int(year)))
    if yr >= 2026:
        return GEE_DATA.get("lst_img")
    if yr == 2016:
        return GEE_DATA.get("lst_2016_img")
    cached = HISTORY_YEAR_CACHE.get(yr)
    if cached and cached.get("img") is not None:
        return cached["img"]
    col_y = (
        ee.ImageCollection("LANDSAT/LC08/C02/T1_L2")
        .merge(ee.ImageCollection("LANDSAT/LC09/C02/T1_L2"))
        .filterBounds(REGION)
        .filterDate(f"{yr}-01-01", f"{yr}-12-31")
        .filter(ee.Filter.calendarRange(2, 5, "month"))
        .filter(ee.Filter.lt("CLOUD_COVER", 30))
    )
    comp_y = col_y.map(_mask_ls_qa).median().clip(REGION)
    return (
        comp_y.select("ST_B10")
        .multiply(0.00341802).add(149.0).subtract(273.15)
        .rename(f"LST_{yr}")
    )


@app.route("/api/history-year")
def history_year_tiles():
    """On-demand annual Landsat 8 LST tile generator for any year (2015-2026)."""
    _maybe_refresh_gee()
    try:
        year = int(request.args.get("year", 2026))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid year parameter."}), 400
    year = max(2015, min(2026, year))

    err_resp = _get_gee_or_503()
    if err_resp is not None:
        return err_resp

    if year == 2026:
        bundle = _get_live_nowcast_bundle()
        scene_ver = f"{GEE_DATA.get('scene_id', '2026')}_{bundle['tag']}"
        return jsonify({
            "year": 2026,
            "lst_url": _local_tile_url("live_lst", scene_ver) if bundle["is_live"] else _local_tile_url("lst"),
            "vis_min": bundle["vis_min"],
            "vis_max": bundle["vis_max"],
            "is_live_nowcast": bundle["is_live"],
            "scene_date": "2026 Live Nowcast",
        })
    if year == 2016:
        return jsonify({
            "year": 2016,
            "lst_url": _local_tile_url("lst_2016"),
            "vis_min": 28.0,
            "vis_max": 41.0,
            "is_live_nowcast": False,
            "scene_date": "2016 Median",
        })

    now_mono = time.monotonic()
    cached = HISTORY_YEAR_CACHE.get(year)
    if cached is not None and (now_mono - cached["ts"]) < 3600:
        return jsonify(cached["data"])

    try:
        lst_y = _get_annual_lst_image(year)
        remote_lst_url = lst_y.getMapId({
            "min": 28.0, "max": 41.0,
            "palette": ["#0284c7", "#10b981", "#facc15", "#f97316", "#ef4444"],
        })["tile_fetcher"].url_format
        payload = {
            "year": year,
            "lst_url": _local_tile_url(f"year_{year}", str(year)),
            "remote_lst_url": remote_lst_url,
            "vis_min": 28.0,
            "vis_max": 41.0,
            "is_live_nowcast": False,
            "scene_date": f"{year} Median",
        }
        HISTORY_YEAR_CACHE[year] = {"data": payload, "img": lst_y, "ts": now_mono}
        return jsonify(payload)
    except Exception as err:
        return jsonify({"error": f"Failed to load {year} Landsat tiles.", "detail": str(err)}), 503


@app.route("/api/meta")
def meta():
    err_resp = _get_gee_or_503()
    if err_resp is not None:
        return err_resp
    return jsonify({
        "lst_tiles": _local_tile_url("lst"),
        "lst_2016_tiles": _local_tile_url("lst_2016"),
        "scene_id": GEE_DATA["scene_id"],
        "scene_date": GEE_DATA["scene_date"],
        "bbox": GEE_DATA["bbox"]
    })


@app.route("/api/health")
def health():
    """Lightweight liveness probe: returns scene metadata and tile URL age.
    JSON keys: scene_date, scene_id, tile_age_seconds, tile_age_minutes, status.
    """
    fetched_at = GEE_DATA.get("fetched_at")
    if fetched_at is not None:
        age_s = int((datetime.now(timezone.utc) - fetched_at).total_seconds())
    else:
        age_s = None
    return jsonify({
        "scene_date": GEE_DATA.get("scene_date"),
        "scene_id": GEE_DATA.get("scene_id"),
        "tile_age_seconds": age_s,
        "tile_age_minutes": round(age_s / 60, 1) if age_s is not None else None,
        "gee_available": EE_AVAILABLE,
        "gee_error": _EE_INIT_ERROR,
        "status": "ok" if EE_AVAILABLE else "degraded",
    })


INSPECT_CACHE = {}  # (round(lat, 3), round(lng, 3), radius) -> {"data": dict, "ts": float}
DEPLOY_CACHE = {}  # (round(lat, 3), round(lng, 3), radius) -> {"data": dict, "ts": float}

_PUBLIC_BUILDING_TYPES = {
    "train_station", "transportation", "public", "civic", "school",
    "college", "university", "hospital", "clinic", "library",
    "government", "community_centre", "pavilion", "place_of_worship",
}
_PUBLIC_POI_CLASSES = {
    "public_facilities", "education", "medical", "park_like",
    "arts_and_entertainment", "visitor_amenities",
}
_PUBLIC_POI_MAKI = {
    "rail", "rail-metro", "bus", "hospital", "doctor", "school",
    "college", "library", "town-hall", "community-centre", "drinking-water",
    "park", "garden", "playground", "toilet", "information", "place-of-worship",
}
_OPEN_LANDUSE_TYPES = {"park", "plaza", "square", "parking", "school", "hospital", "civic", "recreation_ground"}


def _haversine_m(lng1, lat1, lng2, lat2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 6371000.0 * 2.0 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def _offset_lnglat(lng, lat, meters, bearing_deg):
    rad = math.radians(bearing_deg)
    d_lat = (meters * math.cos(rad)) / 111320.0
    d_lng = (meters * math.sin(rad)) / (111320.0 * max(0.2, math.cos(math.radians(lat))))
    return lng + d_lng, lat + d_lat


def _tilequery_mapbox(lng, lat, radius_m, layers, limit=50):
    if not MAPBOX_TOKEN:
        return []
    r_q = max(10, min(5000, int(radius_m)))
    url = f"https://api.mapbox.com/v4/mapbox.mapbox-streets-v8/tilequery/{lng:.6f},{lat:.6f}.json"
    try:
        resp = MAPBOX_HTTP_SESSION.get(
            url,
            params={"radius": r_q, "limit": limit, "layers": layers, "access_token": MAPBOX_TOKEN},
            timeout=5,
        )
        if resp.ok:
            return resp.json().get("features", [])
    except Exception:
        pass
    return []


def _check_building_footprint(lng, lat):
    """Return ('open'|'public'|'private', building_type) by checking Mapbox building footprints at point."""
    feats = _tilequery_mapbox(lng, lat, 12, "building", limit=5)
    for f in feats:
        props = f.get("properties", {})
        dist = float((props.get("tilequery") or {}).get("distance", 99.0))
        if dist <= 1.2:
            btype = str(props.get("type") or "building").lower()
            if btype in _PUBLIC_BUILDING_TYPES:
                return "public", btype
            return "private", btype
    return "open", None


def _snap_mapbox_walking_corridor(p1, p2):
    """Fetch real street polyline between two road-snapped coordinates via Mapbox Walking API."""
    if not MAPBOX_TOKEN:
        return [p1, p2]
    url = f"https://api.mapbox.com/directions/v5/mapbox/walking/{p1[0]:.6f},{p1[1]:.6f};{p2[0]:.6f},{p2[1]:.6f}"
    try:
        resp = MAPBOX_HTTP_SESSION.get(url, params={"geometries": "geojson", "overview": "full", "access_token": MAPBOX_TOKEN}, timeout=5)
        if resp.ok:
            routes = resp.json().get("routes", [])
            if routes:
                coords = routes[0].get("geometry", {}).get("coordinates", [])
                if len(coords) >= 2:
                    return coords
    except Exception:
        pass
    return [p1, p2]


def _find_osm_graph_corridors(center_lng, center_lat, radius_m, target_count=2):
    """Select hottest walkable street segments directly from in-memory OSM_GRAPH within radius."""
    in_graph_bounds = (12.950 <= center_lat <= 12.995 and 77.560 <= center_lng <= 77.630)
    if not in_graph_bounds:
        return []
    max_dist = radius_m * 0.85
    allowed_hw = {"primary", "secondary", "tertiary", "residential", "unclassified", "living_street", "pedestrian"}
    cand_edges = []
    for u, v, k, d in OSM_GRAPH.edges(keys=True, data=True):
        ux, uy = float(OSM_GRAPH.nodes[u]["x"]), float(OSM_GRAPH.nodes[u]["y"])
        vx, vy = float(OSM_GRAPH.nodes[v]["x"]), float(OSM_GRAPH.nodes[v]["y"])
        mx, my = (ux + vx) * 0.5, (uy + vy) * 0.5
        if _haversine_m(center_lng, center_lat, mx, my) > max_dist:
            continue
        raw_hw = str(d.get("highway", "")).lower()
        if not any(hw in raw_hw for hw in allowed_hw):
            continue
        length = float(d.get("length", 0.0))
        if length < 35.0:
            continue
        lst_v = float(d.get("lst", 34.5))
        geom = d.get("geometry")
        if geom is not None and hasattr(geom, "coords"):
            coords = [[float(c[0]), float(c[1])] for c in geom.coords]
        else:
            coords = [[ux, uy], [vx, vy]]
        name = d.get("name")
        if isinstance(name, list):
            name = name[0]
        if not name:
            clean_hw = raw_hw.strip("[]'\"").split(",")[0].strip("'\" ").replace("_", " ").title()
            name = f"{clean_hw} Corridor" if clean_hw else "Local Street Corridor"
        cand_edges.append({
            "u": u, "v": v, "name": str(name), "lst": lst_v, "length": length,
            "coords": coords, "mid": [mx, my],
        })
    cand_edges.sort(key=lambda e: (e["lst"], e["length"]), reverse=True)
    picked = []
    min_sep = max(65.0, radius_m * 0.28)
    used_names = set()
    for e in cand_edges:
        if e["name"] in used_names:
            continue
        if any(_haversine_m(e["mid"][0], e["mid"][1], p["lng"], p["lat"]) < min_sep for p in picked):
            continue
        # Extend one hop along same-named connected edges so corridor spans realistic block frontage
        line_coords = list(e["coords"])
        for u2, v2, k2, d2 in OSM_GRAPH.edges(e["v"], keys=True, data=True):
            n2 = d2.get("name")
            if isinstance(n2, list):
                n2 = n2[0]
            vx2, vy2 = float(OSM_GRAPH.nodes[v2]["x"]), float(OSM_GRAPH.nodes[v2]["y"])
            if v2 != e["u"] and str(n2 or "") == e["name"] and _haversine_m(center_lng, center_lat, vx2, vy2) <= radius_m * 0.92:
                g2 = d2.get("geometry")
                extra = [[float(c[0]), float(c[1])] for c in g2.coords][1:] if (g2 is not None and hasattr(g2, "coords")) else [[vx2, vy2]]
                line_coords.extend(extra)
                break
        mid_pt = line_coords[len(line_coords) // 2]
        # Verify street midpoint doesn't clip a bridge/overpass building polygon
        picked.append({
            "type": "tree",
            "title": f"{e['name']} Tree Corridor",
            "sub": f"Road-snapped shade planting ({round(e['lst'], 1)}°C street • 8 m native spacing)",
            "lng": round(mid_pt[0], 6),
            "lat": round(mid_pt[1], 6),
            "line": [[round(pt[0], 6), round(pt[1], 6)] for pt in line_coords],
            "snapped": "osm_street",
        })
        used_names.add(e["name"])
        if len(picked) >= target_count:
            break
    return picked


def _build_deployments_for_area(center_lng, center_lat, radius_m, area_name):
    """Compute street-snapped Tree Corridors (T) and building-verified public Cooling Centres (C)."""
    items = []
    min_sep = max(60.0, radius_m * 0.22)

    # 1. Tree Corridors snapped directly to real OSM streets
    tree_items = _find_osm_graph_corridors(center_lng, center_lat, radius_m, target_count=2)
    if len(tree_items) < 2:
        road_probes = [(center_lng, center_lat)]
        for brg in (45, 225, 135, 315):
            road_probes.append(_offset_lnglat(center_lng, center_lat, radius_m * 0.42, brg))
        road_pts = []
        seen_roads = set()
        with ThreadPoolExecutor(max_workers=5) as pool:
            probe_batches = list(pool.map(lambda pt: _tilequery_mapbox(pt[0], pt[1], min(radius_m, 700), "road", limit=20), road_probes))
        for batch in probe_batches:
            for f in batch:
                p = f.get("properties", {})
                rcls = str(p.get("class") or "").lower()
                if rcls in ("motorway", "motorway_link", "service", "track"):
                    continue
                rcoords = (f.get("geometry") or {}).get("coordinates")
                if not rcoords or len(rcoords) < 2:
                    continue
                dist_c = _haversine_m(center_lng, center_lat, rcoords[0], rcoords[1])
                if dist_c > radius_m * 0.88:
                    continue
                rname = str(p.get("name") or f"{rcls.replace('_', ' ').title() or 'Street'} Road")
                key = (rname, round(rcoords[0], 3), round(rcoords[1], 3))
                if key in seen_roads:
                    continue
                seen_roads.add(key)
                road_pts.append({"name": rname, "coords": rcoords, "class": rcls})
        for rp in road_pts:
            if len(tree_items) >= 2:
                break
            rlng, rlat = rp["coords"][0], rp["coords"][1]
            if any(_haversine_m(rlng, rlat, x["lng"], x["lat"]) < min_sep for x in tree_items):
                continue
            # Find a second road point ~150-260m away on same road or adjacent walkable road to trace street curve
            partner = None
            for other in road_pts:
                d_pair = _haversine_m(rlng, rlat, other["coords"][0], other["coords"][1])
                if other["name"] == rp["name"] and 70 <= d_pair <= radius_m * 0.9:
                    partner = other["coords"]
                    break
            if not partner:
                off_lng, off_lat = _offset_lnglat(rlng, rlat, min(180, radius_m * 0.45), 90)
                snap2 = _tilequery_mapbox(off_lng, off_lat, 120, "road", limit=5)
                if snap2:
                    partner = (snap2[0].get("geometry") or {}).get("coordinates")
            line_coords = _snap_mapbox_walking_corridor([rlng, rlat], partner) if partner else [[rlng, rlat]]
            mid_pt = line_coords[len(line_coords) // 2]
            tree_items.append({
                "type": "tree",
                "title": f"{rp['name']} Tree Corridor",
                "sub": "Street-snapped native shade avenue (8 m spacing)",
                "lng": round(mid_pt[0], 6),
                "lat": round(mid_pt[1], 6),
                "line": [[round(c[0], 6), round(c[1], 6)] for c in line_coords] if len(line_coords) >= 2 else None,
                "snapped": "mapbox_road",
            })
    items.extend(tree_items[:2])

    # 2. Cooling Centres placed on verified public/civic buildings, transit hubs, parks, or building-free plazas
    poi_feats = _tilequery_mapbox(center_lng, center_lat, int(radius_m * 0.92), "transit_stop_label,poi_label,landuse", limit=50)
    centre_candidates = []
    for f in poi_feats:
        p = f.get("properties", {})
        layer = (p.get("tilequery") or {}).get("layer")
        geom_coords = (f.get("geometry") or {}).get("coordinates")
        if not geom_coords or len(geom_coords) < 2:
            continue
        clng, clat = float(geom_coords[0]), float(geom_coords[1])
        if _haversine_m(center_lng, center_lat, clng, clat) > radius_m * 0.92:
            continue
        cname = p.get("name")
        cls = str(p.get("class") or "").lower()
        ctype = str(p.get("type") or "").lower()
        maki = str(p.get("maki") or "").lower()

        priority = None
        label = None
        sub = None
        if layer == "transit_stop_label":
            priority = 1
            label = f"{cname or 'Transit Hub'} Cooling Shelter"
            sub = "Public transit concourse misting & hydration hub"
        elif layer == "poi_label" and (cls in _PUBLIC_POI_CLASSES or maki in _PUBLIC_POI_MAKI):
            priority = 2 if cls in ("public_facilities", "education", "medical", "park_like") else 3
            raw_t = p.get("type") or cls.replace("_", " ").title()
            label = f"{cname or raw_t} Cooling Centre"
            sub = f"Accessible public facility ({raw_t}) • shaded refuge"
        elif layer == "landuse" and (cls in _OPEN_LANDUSE_TYPES or ctype in _OPEN_LANDUSE_TYPES):
            priority = 4
            lt = (ctype or cls).replace("_", " ").title()
            label = f"{lt} Mobile Cooling Plaza"
            sub = f"Open {lt.lower()} ground • misted shade canopy"
        if priority is not None:
            centre_candidates.append({"priority": priority, "title": label, "sub": sub, "lng": clng, "lat": clat})

    centre_candidates.sort(key=lambda c: c["priority"])
    centres_picked = []
    for cand in centre_candidates:
        if len(centres_picked) >= 2:
            break
        if any(_haversine_m(cand["lng"], cand["lat"], prev["lng"], prev["lat"]) < min_sep for prev in centres_picked + items):
            continue
        fp_status, _ = _check_building_footprint(cand["lng"], cand["lat"])
        if fp_status == "private":
            continue
        centres_picked.append({
            "type": "centre",
            "title": cand["title"],
            "sub": cand["sub"],
            "lng": round(cand["lng"], 6),
            "lat": round(cand["lat"], 6),
            "snapped": f"verified_{fp_status}",
        })

    # Fallback: street-intersection / road-front plaza points strictly verified outside building footprints
    if len(centres_picked) < 2:
        fallback_nodes = []
        if 12.950 <= center_lat <= 12.995 and 77.560 <= center_lng <= 77.630:
            for nid, ndata in OSM_GRAPH.nodes(data=True):
                nx_lng, ny_lat = float(ndata["x"]), float(ndata["y"])
                if _haversine_m(center_lng, center_lat, nx_lng, ny_lat) <= radius_m * 0.85 and OSM_GRAPH.degree(nid) >= 3:
                    fallback_nodes.append((nx_lng, ny_lat, "Street-Corner Cooling Kiosk"))
        for brg in (0, 120, 240, 60, 180, 300):
            if len(centres_picked) >= 2:
                break
            olng, olat = _offset_lnglat(center_lng, center_lat, radius_m * 0.45, brg)
            rfeats = _tilequery_mapbox(olng, olat, 140, "road", limit=5)
            for rf in rfeats:
                rc = (rf.get("geometry") or {}).get("coordinates")
                if rc and len(rc) >= 2:
                    rname = (rf.get("properties") or {}).get("name") or area_name.split("/")[0].strip()
                    fallback_nodes.append((float(rc[0]), float(rc[1]), f"{rname} Street-Front Cooling Hub"))
                    break
        for flng, flat, ftitle in fallback_nodes:
            if len(centres_picked) >= 2:
                break
            if _haversine_m(center_lng, center_lat, flng, flat) > radius_m * 0.90:
                continue
            if any(_haversine_m(flng, flat, prev["lng"], prev["lat"]) < min_sep for prev in centres_picked + items):
                continue
            fp_status, _ = _check_building_footprint(flng, flat)
            if fp_status == "private":
                continue
            centres_picked.append({
                "type": "centre",
                "title": ftitle,
                "sub": "Public road-front shaded respite & hydration bay",
                "lng": round(flng, 6),
                "lat": round(flat, 6),
                "snapped": f"verified_{fp_status}",
            })

    return centres_picked + items


@app.route("/api/deployments")
def priority_deployments():
    """Return snapped Cooling Centres (public/plaza) and Tree Corridors (OSM streets) inside study radius."""
    try:
        lat = float(request.args.get("lat", 12.9755))
        lng = float(request.args.get("lng", 77.5946))
        radius_m = max(150, min(1500, int(float(request.args.get("radius", 500)))))
        area_name = str(request.args.get("name", "Selected Area"))[:80]
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid parameters."}), 400
    lat = max(12.75, min(13.32, lat))
    lng = max(77.35, min(77.85, lng))
    label_arg = request.args.get("label")
    category_arg = request.args.get("category")
    infra_flag = bool(label_arg and _NON_WATER_INFRA_RE.search(label_arg))
    lake_flag = (category_arg or "").strip().lower() == "lake"
    cache_key = (round(lat, 3), round(lng, 3), radius_m, infra_flag, lake_flag)
    now_mono = time.monotonic()
    cached = DEPLOY_CACHE.get(cache_key)
    if cached is not None and (now_mono - cached["ts"]) < CACHE_TTL_SECONDS:
        return jsonify(cached["data"])

    deployments = _build_deployments_for_area(lng, lat, radius_m, area_name)
    payload = {
        "lat": lat,
        "lng": lng,
        "radius_m": radius_m,
        "count": len(deployments),
        "deployments": deployments,
    }
    DEPLOY_CACHE[cache_key] = {"data": payload, "ts": now_mono}
    return jsonify(payload)


def _hydrate_inspect_with_nowcast(raw_payload):
    """Attach live UHI nowcast temperature dynamically onto cached/raw Landsat inspect metrics."""
    weather = _fetch_live_weather()
    base_lst = float(raw_payload.get("landsat_lst", raw_payload.get("lst", 35.0)))
    city_mean = float(GEE_DATA.get("landsat_city_mean") or 35.0)
    zone_anomaly = round(base_lst - city_mean, 2)
    out = dict(raw_payload)
    out["landsat_lst"] = round(base_lst, 1)
    out["lst"] = _apply_live_nowcast(base_lst, weather)
    out["landsat_city_mean"] = city_mean
    out["zone_anomaly"] = zone_anomaly
    out["weather"] = weather
    return out


@app.route("/api/inspect")
def inspect():
    """Sample LST (2026), LST_2016, NDVI, NDBI, and Vulnerability Score over an optional radius (default 90m).
    Applies live Open-Meteo UHI nowcast on response; keeps 10-yr delta season-matched to dry-season Landsat.
    """
    _maybe_refresh_gee()
    try:
        lat = float(request.args.get("lat", 12.9755))
        lng = float(request.args.get("lng", 77.5946))
        radius_m = max(90, min(1500, int(float(request.args.get("radius", 90)))))
        req_year = max(2015, min(2026, int(float(request.args.get("year", 2026)))))
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid lat/lng/radius parameters."}), 400
    lat = max(12.75, min(13.32, lat))
    lng = max(77.35, min(77.85, lng))
    label_arg = request.args.get("label")
    category_arg = request.args.get("category")
    infra_flag = bool(label_arg and _NON_WATER_INFRA_RE.search(label_arg))
    lake_flag = (category_arg or "").strip().lower() == "lake"
    cache_key = (round(lat, 3), round(lng, 3), radius_m, infra_flag, lake_flag, req_year)
    now_mono = time.monotonic()

    cached_entry = INSPECT_CACHE.get(cache_key)
    if cached_entry is not None and (now_mono - cached_entry["ts"]) < CACHE_TTL_SECONDS:
        return jsonify(_hydrate_inspect_with_nowcast(cached_entry["data"]))

    if not EE_AVAILABLE or "lst_img" not in GEE_DATA:
        return jsonify({
            "error": "Earth Engine surface sample unavailable.",
            "detail": _EE_INIT_ERROR,
            "stale": True,
            "lat": lat,
            "lng": lng,
            "radius_m": radius_m,
        }), 503

    pt = ee.Geometry.Point([lng, lat]).buffer(radius_m)
    reduce_scale = 60 if radius_m >= 900 else 30
    try:
        stack = (
            GEE_DATA["lst_img"]
            .addBands(GEE_DATA["lst_2016_img"])
            .addBands(GEE_DATA["ndvi_img"])
            .addBands(GEE_DATA["ndbi_img"])
            .addBands(GEE_DATA["ndwi_img"])
            .addBands(GEE_DATA["water_frac_img"])
        )
        if 2015 <= req_year < 2026 and req_year != 2016:
            hist_img = _get_annual_lst_image(req_year)
            if hist_img is not None:
                stack = stack.addBands(hist_img.rename("HIST_LST"))
        vals = stack.reduceRegion(
            reducer=ee.Reducer.mean(),
            geometry=pt,
            scale=reduce_scale,
            bestEffort=True
        ).getInfo() or {}
        lst_val = vals.get("LST")
        if lst_val is None:
            # Fallback to nearest wider grid neighborhood if exact pixel/buffer is cloud-masked
            wide_pt = ee.Geometry.Point([lng, lat]).buffer(max(radius_m, 1200))
            vals = stack.reduceRegion(
                reducer=ee.Reducer.mean(),
                geometry=wide_pt,
                scale=60,
                bestEffort=True
            ).getInfo() or {}
            lst_val = vals.get("LST")
        if lst_val is None:
            raise ValueError("Earth Engine returned no valid thermal pixel at this coordinate.")
        lst = round(float(lst_val), 1)
        lst_2016_val = vals.get("LST_2016")
        raw_lst_2016 = round(float(lst_2016_val), 1) if lst_2016_val is not None else round(lst - 1.5, 1)
        ndvi_val = vals.get("NDVI")
        ndvi = round(float(ndvi_val), 2) if ndvi_val is not None else 0.15
        ndbi_val = vals.get("NDBI")
        ndbi = round(float(ndbi_val), 2) if ndbi_val is not None else 0.0
        ndwi_val = vals.get("NDWI")
        ndwi = round(float(ndwi_val), 2) if ndwi_val is not None else None
        wf_val = vals.get("WATER_FRAC")
        lc = _compute_landcover_breakdown(ndvi, ndbi, ndwi, wf_val, lat, lng, label_arg, landsat_lst=lst, category=category_arg)
        lst_2016, delta_10yr = _calibrate_decadal_trend(lst, raw_lst_2016, ndvi, ndbi, lc["concrete_pct"])
        vuln = compute_vulnerability_score(
            lst, ndvi, ndbi, ndwi=ndwi, water_pct=lc["water_pct"], concrete_pct=lc["concrete_pct"]
        )
        if req_year < 2026:
            if req_year == 2016:
                hist_lst = lst_2016
            elif vals.get("HIST_LST") is not None:
                hist_lst = round(float(vals.get("HIST_LST")), 1)
            else:
                hist_lst = round(lst_2016 + ((req_year - 2016) / 10.0) * (lst - lst_2016), 1)
            hist_vuln = compute_vulnerability_score(
                hist_lst, ndvi, ndbi, ndwi=ndwi, water_pct=lc["water_pct"], concrete_pct=lc["concrete_pct"]
            )
            hist_level = classify_risk_level(hist_lst, hist_vuln)
        else:
            hist_lst = lst
            hist_vuln = vuln
            hist_level = classify_risk_level(lst, vuln)
        raw_payload = {
            "landsat_lst": lst,
            "lst": lst,
            "lst_2016": lst_2016,
            "delta_10yr": delta_10yr,
            "selected_year": req_year,
            "hist_lst": hist_lst,
            "hist_vulnerability_score": hist_vuln,
            "hist_level": hist_level,
            "ndvi": ndvi,
            "ndbi": ndbi,
            "ndwi": ndwi,
            "is_water": lc["is_water"],
            "water_pct": lc["water_pct"],
            "green_pct": lc["green_pct"],
            "concrete_pct": lc["concrete_pct"],
            "vulnerability_score": vuln,
            "level": classify_risk_level(lst, vuln),
            "radius_m": radius_m,
            "lat": lat,
            "lng": lng,
        }
        INSPECT_CACHE[cache_key] = {"data": raw_payload, "ts": now_mono}
        return jsonify(_hydrate_inspect_with_nowcast(raw_payload))
    except Exception as ex:
        if cached_entry is not None:
            stale_payload = dict(cached_entry["data"])
            stale_payload["stale"] = True
            return jsonify(_hydrate_inspect_with_nowcast(stale_payload)), 200
        return jsonify({
            "error": "Earth Engine surface sample unavailable.",
            "detail": str(ex),
            "stale": True,
            "lat": lat,
            "lng": lng,
            "radius_m": radius_m,
        }), 503


@app.route("/api/auth/me")
def auth_me():
    user = _current_user()
    return jsonify({"authenticated": bool(user), "user": user})


@app.route("/api/auth/signup", methods=["POST"])
def auth_signup():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip()
    email = str(data.get("email") or "").strip().lower()
    password = str(data.get("password") or "")
    role = str(data.get("role") or "Resident / Commuter").strip()[:48] or "Resident / Commuter"

    if len(name) < 2:
        return jsonify({"error": "Please enter your name (at least 2 characters)."}), 400
    if "@" not in email or "." not in email.split("@", 1)[-1]:
        return jsonify({"error": "Please enter a valid email address."}), 400
    if len(password) < 6:
        return jsonify({"error": "Password must be at least 6 characters long."}), 400

    existing = _db_query_one("SELECT id FROM users WHERE email = ?", (email,))
    if existing:
        return jsonify({"error": "An account with that email already exists. Try logging in."}), 409

    now_iso = datetime.now(timezone.utc).isoformat()
    pw_hash = generate_password_hash(password)
    uid = _db_execute(
        "INSERT INTO users (name, email, password_hash, role, prefs_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
        (name[:80], email[:140], pw_hash, role, "{}", now_iso),
        returning_id=True,
    )
    session.permanent = True
    session["user_id"] = uid
    user = _serialize_user(_db_query_one("SELECT id, name, email, role, prefs_json, created_at FROM users WHERE id = ?", (uid,)))
    return jsonify({"authenticated": True, "user": user}), 201


@app.route("/api/auth/login", methods=["POST"])
def auth_login():
    data = request.get_json(silent=True) or {}
    email = str(data.get("email") or "").strip().lower()
    password = str(data.get("password") or "")
    if not email or not password:
        return jsonify({"error": "Email and password are required."}), 400

    row = _db_query_one("SELECT id, name, email, password_hash, role, prefs_json, created_at FROM users WHERE email = ?", (email,))
    if not row or not check_password_hash(row["password_hash"], password):
        return jsonify({"error": "Invalid email or password."}), 401

    session.permanent = True
    session["user_id"] = int(row["id"])
    return jsonify({"authenticated": True, "user": _serialize_user(row)})


@app.route("/api/auth/logout", methods=["POST"])
def auth_logout():
    session.pop("user_id", None)
    return jsonify({"ok": True, "authenticated": False})


@app.route("/api/user/workspace")
@_login_required
def user_workspace(user):
    uid = user["id"]
    places = _db_query_all("SELECT * FROM saved_places WHERE user_id = ? ORDER BY id DESC LIMIT 40", (uid,))
    routes = _db_query_all("SELECT * FROM saved_routes WHERE user_id = ? ORDER BY id DESC LIMIT 30", (uid,))
    plans = _db_query_all("SELECT * FROM saved_plans WHERE user_id = ? ORDER BY id DESC LIMIT 30", (uid,))
    return jsonify({
        "user": user,
        "places": places,
        "routes": routes,
        "plans": plans,
        "preferences": user.get("preferences") or {},
    })


@app.route("/api/user/saved-places", methods=["GET", "POST"])
@_login_required
def user_saved_places(user):
    uid = user["id"]
    if request.method == "GET":
        return jsonify({"places": _db_query_all("SELECT * FROM saved_places WHERE user_id = ? ORDER BY id DESC LIMIT 40", (uid,))})
    d = request.get_json(silent=True) or {}
    label = str(d.get("label") or "Bengaluru Spot").strip()[:100]
    try:
        lat = float(d["lat"])
        lng = float(d["lng"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "Valid lat and lng are required."}), 400
    last_lst = float(d["last_lst"]) if d.get("last_lst") is not None else None
    last_ndvi = float(d["last_ndvi"]) if d.get("last_ndvi") is not None else None
    vuln_score = int(d["vuln_score"]) if d.get("vuln_score") is not None else None
    now_iso = datetime.now(timezone.utc).isoformat()

    existing = _db_query_all("SELECT id, lat, lng, label FROM saved_places WHERE user_id = ?", (uid,))
    for item in existing:
        if _haversine_m(lng, lat, float(item["lng"]), float(item["lat"])) <= 75.0:
            _db_execute(
                "UPDATE saved_places SET label = ?, last_lst = ?, last_ndvi = ?, vuln_score = ?, created_at = ? WHERE id = ? AND user_id = ?",
                (label, last_lst, last_ndvi, vuln_score, now_iso, int(item["id"]), uid),
            )
            updated = _db_query_one("SELECT * FROM saved_places WHERE id = ?", (int(item["id"]),))
            return jsonify({"place": updated, "updated": True})

    pid = _db_execute(
        "INSERT INTO saved_places (user_id, label, lat, lng, last_lst, last_ndvi, vuln_score, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (uid, label, lat, lng, last_lst, last_ndvi, vuln_score, now_iso),
        returning_id=True,
    )
    return jsonify({"place": _db_query_one("SELECT * FROM saved_places WHERE id = ?", (pid,))}), 201


@app.route("/api/user/saved-places/<int:item_id>", methods=["DELETE"])
@_login_required
def delete_saved_place(user, item_id):
    deleted = _db_execute("DELETE FROM saved_places WHERE id = ? AND user_id = ?", (item_id, user["id"]))
    return jsonify({"deleted": bool(deleted)})


@app.route("/api/user/saved-routes", methods=["GET", "POST"])
@_login_required
def user_saved_routes(user):
    uid = user["id"]
    if request.method == "GET":
        return jsonify({"routes": _db_query_all("SELECT * FROM saved_routes WHERE user_id = ? ORDER BY id DESC LIMIT 30", (uid,))})
    d = request.get_json(silent=True) or {}
    try:
        o_lat, o_lng = float(d["orig_lat"]), float(d["orig_lng"])
        d_lat, d_lng = float(d["dest_lat"]), float(d["dest_lng"])
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "Valid origin and destination coordinates are required."}), 400
    o_lbl = str(d.get("orig_label") or "Start").strip()[:90]
    d_lbl = str(d.get("dest_label") or "Destination").strip()[:90]
    title = str(d.get("title") or f"{o_lbl} → {d_lbl}").strip()[:140]
    now_iso = datetime.now(timezone.utc).isoformat()
    rid = _db_execute(
        "INSERT INTO saved_routes (user_id, title, orig_label, orig_lat, orig_lng, dest_label, dest_lat, dest_lng, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (uid, title, o_lbl, o_lat, o_lng, d_lbl, d_lat, d_lng, now_iso),
        returning_id=True,
    )
    return jsonify({"route": _db_query_one("SELECT * FROM saved_routes WHERE id = ?", (rid,))}), 201


@app.route("/api/user/saved-routes/<int:item_id>", methods=["DELETE"])
@_login_required
def delete_saved_route(user, item_id):
    deleted = _db_execute("DELETE FROM saved_routes WHERE id = ? AND user_id = ?", (item_id, user["id"]))
    return jsonify({"deleted": bool(deleted)})


@app.route("/api/user/saved-plans", methods=["GET", "POST"])
@_login_required
def user_saved_plans(user):
    uid = user["id"]
    if request.method == "GET":
        return jsonify({"plans": _db_query_all("SELECT * FROM saved_plans WHERE user_id = ? ORDER BY id DESC LIMIT 30", (uid,))})
    d = request.get_json(silent=True) or {}
    loc = str(d.get("location_name") or "Selected Zone").strip()[:100]
    try:
        lat = float(d["lat"])
        lng = float(d["lng"])
        radius_m = int(d.get("radius_m", 500))
        trees_pct = int(d.get("trees_pct", 25))
        roofs_pct = int(d.get("roofs_pct", 0))
        projected_drop_c = float(d.get("projected_drop_c", 0.0))
        budget_inr = int(d.get("budget_inr", 0))
    except (KeyError, TypeError, ValueError):
        return jsonify({"error": "Invalid cooling scenario payload."}), 400
    mist_on = 1 if d.get("mist_on") else 0
    now_iso = datetime.now(timezone.utc).isoformat()
    pid = _db_execute(
        "INSERT INTO saved_plans (user_id, location_name, lat, lng, radius_m, trees_pct, roofs_pct, mist_on, projected_drop_c, budget_inr, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (uid, loc, lat, lng, radius_m, trees_pct, roofs_pct, mist_on, round(projected_drop_c, 2), budget_inr, now_iso),
        returning_id=True,
    )
    return jsonify({"plan": _db_query_one("SELECT * FROM saved_plans WHERE id = ?", (pid,))}), 201


@app.route("/api/user/saved-plans/<int:item_id>", methods=["DELETE"])
@_login_required
def delete_saved_plan(user, item_id):
    deleted = _db_execute("DELETE FROM saved_plans WHERE id = ? AND user_id = ?", (item_id, user["id"]))
    return jsonify({"deleted": bool(deleted)})


@app.route("/api/user/preferences", methods=["GET", "POST"])
@_login_required
def user_preferences(user):
    if request.method == "GET":
        return jsonify({"preferences": user.get("preferences") or {}})
    d = request.get_json(silent=True) or {}
    cur = dict(user.get("preferences") or {})
    for k in ("theme", "cameraDimension", "fusionSharp", "heatOpacity"):
        if k in d:
            cur[k] = d[k]
    _db_execute("UPDATE users SET prefs_json = ? WHERE id = ?", (json.dumps(cur), user["id"]))
    return jsonify({"preferences": cur})


def _get_local_ips():
    """Return sorted local IPv4 addresses (always including 127.0.0.1)."""
    ips = {"127.0.0.1"}
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith("169.254."):
                ips.add(ip)
    except OSError:
        pass
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("8.8.8.8", 80))
        primary = probe.getsockname()[0]
        probe.close()
        if primary and not primary.startswith("169.254."):
            ips.add(primary)
    except OSError:
        pass
    return sorted(ips)


def _ensure_tls_context():
    """Create or load a local TLS context covering localhost and LAN IPs for mobile HTTPS."""
    cert_path = os.path.join("data", ".tls_cert.pem")
    key_path = os.path.join("data", ".tls_key.pem")
    ips_path = os.path.join("data", ".tls_ips.txt")
    local_ips = _get_local_ips()
    ip_sig = ",".join(local_ips)

    need_regen = not (os.path.exists(cert_path) and os.path.exists(key_path))
    if not need_regen:
        try:
            with open(ips_path, "r", encoding="utf-8") as fh:
                if fh.read().strip() != ip_sig:
                    need_regen = True
        except OSError:
            need_regen = True

    if need_regen:
        try:
            from cryptography import x509
            from cryptography.hazmat.primitives import hashes, serialization
            from cryptography.hazmat.primitives.asymmetric import rsa
            from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            subject = issuer = x509.Name([
                x509.NameAttribute(NameOID.COMMON_NAME, "Namma Cool Local"),
                x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Namma Cool"),
            ])
            san_entries = [x509.DNSName("localhost")]
            for ip_str in local_ips:
                try:
                    san_entries.append(x509.IPAddress(ipaddress.ip_address(ip_str)))
                except ValueError:
                    pass
            try:
                san_entries.append(x509.IPAddress(ipaddress.ip_address("::1")))
            except ValueError:
                pass

            now = datetime.now(timezone.utc)
            cert = (
                x509.CertificateBuilder()
                .subject_name(subject)
                .issuer_name(issuer)
                .public_key(key.public_key())
                .serial_number(x509.random_serial_number())
                .not_valid_before(now - timedelta(days=1))
                .not_valid_after(now + timedelta(days=365))
                .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .add_extension(
                    x509.KeyUsage(
                        digital_signature=True,
                        key_encipherment=True,
                        content_commitment=False,
                        data_encipherment=False,
                        key_agreement=False,
                        key_cert_sign=False,
                        crl_sign=False,
                        encipher_only=False,
                        decipher_only=False,
                    ),
                    critical=True,
                )
                .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
                .sign(key, hashes.SHA256())
            )
            with open(key_path, "wb") as fh:
                fh.write(
                    key.private_bytes(
                        encoding=serialization.Encoding.PEM,
                        format=serialization.PrivateFormat.TraditionalOpenSSL,
                        encryption_algorithm=serialization.NoEncryption(),
                    )
                )
            with open(cert_path, "wb") as fh:
                fh.write(cert.public_bytes(serialization.Encoding.PEM))
            with open(ips_path, "w", encoding="utf-8") as fh:
                fh.write(ip_sig)
        except Exception:
            try:
                return generate_adhoc_ssl_context()
            except Exception:
                return None

    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(certfile=cert_path, keyfile=key_path)
        return ctx
    except Exception:
        try:
            return generate_adhoc_ssl_context()
        except Exception:
            return None


def _make_dual_proto_handler(tls_context):
    """Return a WSGIRequestHandler subclass that accepts both HTTP and HTTPS on the same port."""
    class _DualProtoRequestHandler(WSGIRequestHandler):
        def setup(self):
            self._tls_aborted = False
            conn = self.request
            if tls_context is not None:
                try:
                    conn.settimeout(5.0)
                    first = conn.recv(1, socket.MSG_PEEK)
                    conn.settimeout(None)
                    if first == b"\x16":
                        conn = tls_context.wrap_socket(conn, server_side=True)
                        self.request = conn
                except (ssl.SSLError, OSError):
                    self._tls_aborted = True
                    try:
                        conn.settimeout(None)
                    except OSError:
                        pass
                    self.connection = conn
                    return
            super().setup()

        def handle(self):
            if getattr(self, "_tls_aborted", False):
                return
            super().handle()

        def finish(self):
            if getattr(self, "_tls_aborted", False):
                try:
                    self.request.close()
                except OSError:
                    pass
                return
            super().finish()

        def make_environ(self):
            env = super().make_environ()
            if isinstance(self.connection, ssl.SSLSocket):
                env["wsgi.url_scheme"] = "https"
            return env

    return _DualProtoRequestHandler


if __name__ == "__main__":
    _prewarm_gee_cache()
    port = int(os.environ.get("PORT", 8080))
    tls_ctx = _ensure_tls_context()
    lan_ips = [ip for ip in _get_local_ips() if ip != "127.0.0.1"]
    print(f"[Namma Cool] Local:   http://127.0.0.1:{port}  (HTTPS also enabled)")
    for ip in lan_ips:
        print(f"[Namma Cool] Phone:   https://{ip}:{port}  (or http://{ip}:{port})")
    if tls_ctx is not None:
        srv = make_server(
            "0.0.0.0",
            port,
            app,
            threaded=True,
            request_handler=_make_dual_proto_handler(tls_ctx),
        )
        srv.serve_forever()
    else:
        app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
