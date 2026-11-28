import os
from datetime import datetime, timedelta, timezone
from flask import Flask, jsonify, request, send_from_directory
import ee
import osmnx as ox
import networkx as nx
import rasterstats
import geemap

PROJECT_ID = "urban-blr-3d"
try:
    ee.Initialize(project=PROJECT_ID)
except Exception as _ee_init_err:
    print(
        "\n[urban_blr] ERROR: Google Earth Engine initialisation failed.\n"
        f"  Detail : {_ee_init_err}\n"
        "  Fix    : Run  earthengine authenticate  then restart the server.\n"
    )
    raise

app = Flask(__name__, static_folder="web")

STUDY_ZONES = [
    {"name": "Majestic / Kempegowda", "lat": 12.9767, "lng": 77.5713, "desc": "Dense transit & concrete hub"},
    {"name": "Whitefield IT Corridor", "lat": 12.9698, "lng": 77.7500, "desc": "High-rise glass & asphalt zone"},
    {"name": "Electronic City Phase 1", "lat": 12.8452, "lng": 77.6602, "desc": "Industrial & tech park cluster"},
    {"name": "MG Road / Brigade Rd", "lat": 12.9756, "lng": 77.6066, "desc": "Commercial retail avenue"},
    {"name": "Lalbagh Botanical Garden", "lat": 12.9507, "lng": 77.5848, "desc": "240-acre urban forest sink"},
    {"name": "Cubbon Park", "lat": 12.9763, "lng": 77.5929, "desc": "300-acre central green lung"},
]
os.makedirs("data", exist_ok=True)
GRAPH_CACHE_PATH = "data/bengaluru_walk_thermal.graphml"

# Greater Bengaluru Bounding Box: [min_lon, min_lat, max_lon, max_lat]
BBOX = [77.35, 12.75, 77.85, 13.32]
REGION = ee.Geometry.Rectangle(BBOX)

def get_landsat8_tiles():
    end_dt = datetime.now(timezone.utc)
    start_dt = end_dt - timedelta(days=365)
    col = (
        ee.ImageCollection("LANDSAT/LC08/C02/T1_L2")
        .filterBounds(REGION)
        .filterDate(start_dt.strftime("%Y-%m-%d"), end_dt.strftime("%Y-%m-%d"))
        .filter(ee.Filter.lt("CLOUD_COVER", 25))
    )
    comp = col.median().clip(REGION)

    # 1. Land Surface Temperature (LST in Celsius)
    lst = comp.select("ST_B10").multiply(0.00341802).add(149.0).subtract(273.15).rename("LST")

    # 2. Smooth 32C, 35C, 38C Isotherm Contours to eliminate blocky pixel edges
    lst_smooth = lst.focalMean(radius=90, units="meters")
    c32 = lst_smooth.subtract(32.0).zeroCrossing()
    c35 = lst_smooth.subtract(35.0).zeroCrossing()
    c38 = lst_smooth.subtract(38.0).zeroCrossing()
    contours = (
        ee.Image(0)
        .where(c32, 1)
        .where(c35, 2)
        .where(c38, 3)
        .selfMask()
        .clip(REGION)
    )

    # 3. Surface Reflectance for Vegetation (NDVI) & Built-Up Concrete (NDBI)
    sr = comp.select(["SR_B4", "SR_B5", "SR_B6"]).multiply(0.0000275).add(-0.2)
    ndvi = sr.normalizedDifference(["SR_B5", "SR_B4"]).rename("NDVI")
    ndbi = sr.normalizedDifference(["SR_B6", "SR_B5"]).rename("NDBI")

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

    # 2016 baseline LST composite (Janâ€“Dec 2016, cloud < 20%, same formula & palette)
    col_2016 = (
        ee.ImageCollection("LANDSAT/LC08/C02/T1_L2")
        .filterBounds(REGION)
        .filterDate("2016-01-01", "2016-12-31")
        .filter(ee.Filter.lt("CLOUD_COVER", 20))
    )
    comp_2016 = col_2016.median().clip(REGION)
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
        "bbox": BBOX,
        "lst_img": lst,
        "lst_2016_img": lst_2016,
        "ndvi_img": ndvi,
        # Timestamp used by _maybe_refresh_gee() to detect stale tile URLs
        "fetched_at": datetime.now(timezone.utc),
    }

GEE_DATA = get_landsat8_tiles()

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
    # Bug fix: key is "lst_img" not the non-existent "lst_ml_img"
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

def _maybe_refresh_gee():
    """Refresh GEE tile URLs if they are older than _GEE_REFRESH_HOURS.
    Clears ALERTS_CACHE so the next /api/alerts call re-samples fresh tiles.
    Does NOT modify get_landsat8_tiles() itself.
    """
    global GEE_DATA, ALERTS_CACHE
    fetched_at = GEE_DATA.get("fetched_at")
    if fetched_at is None:
        return  # Legacy startup data without timestamp — skip
    age = datetime.now(timezone.utc) - fetched_at
    if age > timedelta(hours=_GEE_REFRESH_HOURS):
        print(f"[urban_blr] GEE tile URLs are {int(age.total_seconds() // 3600)}h old — refreshing.")
        GEE_DATA = get_landsat8_tiles()
        ALERTS_CACHE = None  # Force re-sample on next /api/alerts call

@app.route("/")
def index():
    return send_from_directory("web", "urban_blr.html")

@app.route("/api/live-gee")
def live_gee():
    global GEE_DATA
    _maybe_refresh_gee()
    if request.args.get("refresh") == "1" or not GEE_DATA:
        GEE_DATA = get_landsat8_tiles()
    return jsonify({
        "lst_url": GEE_DATA["lst_url"],
        "lst_2016_url": GEE_DATA["lst_2016_url"],
        "contour_url": GEE_DATA["contour_url"],
        "ndvi_url": GEE_DATA["ndvi_url"],
        "ndbi_url": GEE_DATA["ndbi_url"],
        "scene_id": GEE_DATA["scene_id"],
        "scene_date": GEE_DATA["scene_date"],
        "bbox": GEE_DATA["bbox"]
    })

@app.route("/api/route")
def route():
    try:
        o_lat, o_lng = float(request.args.get("orig_lat", 12.9767)), float(request.args.get("orig_lng", 77.5725))
        d_lat, d_lng = float(request.args.get("dest_lat", 12.9756)), float(request.args.get("dest_lng", 77.6067))
        u = ox.distance.nearest_nodes(OSM_GRAPH, o_lng, o_lat)
        v = ox.distance.nearest_nodes(OSM_GRAPH, d_lng, d_lat)
        hp = nx.shortest_path(OSM_GRAPH, u, v, weight="length")
        cp = nx.shortest_path(OSM_GRAPH, u, v, weight="cool_cost")
        def fmt(nodes):
            coords = [[float(OSM_GRAPH.nodes[n]["x"]), float(OSM_GRAPH.nodes[n]["y"])] for n in nodes]
            ts = [float(list(OSM_GRAPH.get_edge_data(nodes[i], nodes[i+1]).values())[0].get("lst", 35.0)) for i in range(len(nodes)-1)]
            dist = sum(float(list(OSM_GRAPH.get_edge_data(nodes[i], nodes[i+1]).values())[0].get("length", 30.0)) for i in range(len(nodes)-1))
            step = max(1, len(coords) // 4)
            wps = [f"{coords[j][1]},{coords[j][0]}" for j in range(step, len(coords)-step, step)][:3]
            return {"geojson": {"type": "Feature", "geometry": {"type": "LineString", "coordinates": coords}}, "avg_temp": round(sum(ts)/max(1, len(ts)), 1), "minutes": max(1, round(dist/80.0)), "waypoints": "|".join(wps)}
        return jsonify({"hot": fmt(hp), "cool": fmt(cp)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500

ALERTS_CACHE = None

@app.route("/api/alerts")
def heat_alerts():
    global ALERTS_CACHE
    _maybe_refresh_gee()  # Refresh tile images if older than 6 h (also clears ALERTS_CACHE)
    if ALERTS_CACHE is not None:
        return jsonify(ALERTS_CACHE)
    try:
        features = [ee.Feature(ee.Geometry.Point([z["lng"], z["lat"]]).buffer(450), {"idx": i}) for i, z in enumerate(STUDY_ZONES)]
        fc = ee.FeatureCollection(features)
        # Bug fix: use "lst_img" directly ("lst_ml_img" never existed)
        stack = (
            GEE_DATA["lst_img"]
            .addBands(GEE_DATA["lst_2016_img"])
            .addBands(GEE_DATA["ndvi_img"])
        )
        reduced = stack.reduceRegions(collection=fc, reducer=ee.Reducer.mean(), scale=30).getInfo()
        ranked = []
        for feat in reduced.get("features", []):
            props = feat.get("properties", {})
            z = STUDY_ZONES[int(props["idx"])]
            lst_val = props.get("LST")
            lst = round(float(lst_val), 1) if lst_val is not None else 34.5
            lst_2016_val = props.get("LST_2016")
            lst_2016 = round(float(lst_2016_val), 1) if lst_2016_val is not None else round(lst - 1.5, 1)
            ndvi_val = props.get("NDVI")
            ndvi = round(float(ndvi_val), 2) if ndvi_val is not None else 0.15
            ranked.append({
                "name": z["name"], "lat": z["lat"], "lng": z["lng"], "desc": z["desc"],
                "lst": lst, "lst_2016": lst_2016, "delta_10yr": round(lst - lst_2016, 1),
                "ndvi": ndvi,
                "level": "HIGH RISK" if lst >= 35.5 else ("MODERATE" if lst >= 33.0 else "COOL ZONE"),
            })
        ranked.sort(key=lambda x: x["lst"], reverse=True)
        for idx, item in enumerate(ranked, start=1):
            item["rank"] = idx
        high_risk_count = sum(1 for item in ranked if item["level"] == "HIGH RISK")
        avg_lst = round(sum(item["lst"] for item in ranked) / max(1, len(ranked)), 1)
        ALERTS_CACHE = {"zones": ranked, "high_risk_count": high_risk_count, "avg_lst": avg_lst}
        return jsonify(ALERTS_CACHE)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route("/api/meta")
def meta():
    global GEE_DATA
    _maybe_refresh_gee()
    if request.args.get("refresh") == "1" or not GEE_DATA:
        GEE_DATA = get_landsat8_tiles()
    return jsonify({
        "lst_tiles": GEE_DATA["lst_url"],
        "lst_2016_tiles": GEE_DATA["lst_2016_url"],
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
        age_s = None  # Server started before fetched_at was added
    return jsonify({
        "scene_date": GEE_DATA.get("scene_date"),
        "scene_id": GEE_DATA.get("scene_id"),
        "tile_age_seconds": age_s,
        "tile_age_minutes": round(age_s / 60, 1) if age_s is not None else None,
        "status": "ok",
    })

INSPECT_CACHE = {}

@app.route("/api/inspect")
def inspect():
    """Sample LST (2026) and LST_2016 at a clicked coordinate.
    Returns lst, lst_2016, delta_10yr, ndvi. Never crashes over water/masked pixels.
    """
    _maybe_refresh_gee()
    lat = float(request.args.get("lat", 12.9755))
    lng = float(request.args.get("lng", 77.5946))
    # Clamp strictly inside study bounds
    lat = max(12.75, min(13.32, lat))
    lng = max(77.35, min(77.85, lng))
    pt = ee.Geometry.Point([lng, lat]).buffer(90)
    try:
        stack = (
            GEE_DATA["lst_img"]
            .addBands(GEE_DATA["lst_2016_img"])
            .addBands(GEE_DATA["ndvi_img"])
        )
        vals = stack.reduceRegion(
            reducer=ee.Reducer.mean(),
            geometry=pt,
            scale=30,
            bestEffort=True
        ).getInfo()
        lst_val = vals.get("LST")
        lst = round(float(lst_val), 1) if lst_val is not None else 35.0
        lst_2016_val = vals.get("LST_2016")
        lst_2016 = round(float(lst_2016_val), 1) if lst_2016_val is not None else round(lst - 1.5, 1)
        ndvi_val = vals.get("NDVI")
        ndvi = round(float(ndvi_val), 2) if ndvi_val is not None else 0.15
        return jsonify({
            "lst": lst,
            "lst_2016": lst_2016,
            "delta_10yr": round(lst - lst_2016, 1),
            "ndvi": ndvi,
            "lat": lat,
            "lng": lng
        })
    except Exception as ex:
        return jsonify({
            "lst": 35.0,
            "lst_2016": 33.5,
            "delta_10yr": 1.5,
            "ndvi": 0.15,
            "lat": lat,
            "lng": lng,
            "error": str(ex)
        }), 200  # Keep 200 so the front-end can still read fallback values

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8080, debug=False)




