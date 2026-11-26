import os
from datetime import datetime, timedelta, timezone
from flask import Flask, jsonify, request, send_from_directory
import ee
import osmnx as ox
import networkx as nx
import rasterstats
import geemap

PROJECT_ID = "urban-blr-3d"
ee.Initialize(project=PROJECT_ID)

app = Flask(__name__, static_folder="web")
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

    return {
        "lst_url": lst_url,
        "contour_url": contour_url,
        "ndvi_url": ndvi_url,
        "ndbi_url": ndbi_url,
        "scene_id": scene_id,
        "scene_date": scene_date,
        "bbox": BBOX,
        "lst_img": lst,
        "ndvi_img": ndvi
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
    geemap.ee_export_image(GEE_DATA["lst_ml_img"], filename="data/real_lst.tif", scale=60, region=c_reg)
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

@app.route("/")
def index():
    return send_from_directory("web", "urban_blr.html")

@app.route("/api/live-gee")
def live_gee():
    global GEE_DATA
    if request.args.get("refresh") == "1" or not GEE_DATA:
        GEE_DATA = get_landsat8_tiles()
    return jsonify({
        "lst_url": GEE_DATA["lst_url"],
        "contour_url": GEE_DATA["contour_url"],
        "ndvi_url": GEE_DATA["ndvi_url"],
        "ndbi_url": GEE_DATA["ndbi_url"],
        "scene_id": GEE_DATA["scene_id"],
        "scene_date": GEE_DATA["scene_date"],
        "bbox": GEE_DATA["bbox"]
    })

@app.route("/api/route")
def route():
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

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8080, debug=False)



