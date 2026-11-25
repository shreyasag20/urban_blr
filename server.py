import os
from datetime import datetime, timedelta, timezone
from flask import Flask, jsonify, request, send_from_directory
import ee
import osmnx as ox
import networkx as nx
import rasterstats
import geemap

PROJECT_ID = "urban-blr-3d"  # Your registered Google Cloud Project ID
ee.Initialize(project=PROJECT_ID)

app = Flask(__name__, static_folder="web")

# Bengaluru Urban Core (Majestic, Cubbon Park, Vidhana Soudha, MG Road, Indiranagar, Koramangala)
BBOX = [77.5500, 12.9200, 77.6500, 13.0100]
REGION = ee.Geometry.Rectangle(BBOX)
os.makedirs("data", exist_ok=True)
GRAPH_CACHE_PATH = "data/bengaluru_walk_thermal.graphml"

def get_live_gee_thermal():
    """Fetches the latest cloud-free Landsat 8 & 9 thermal (LST) + NDVI composite from Google Earth Engine."""
    end_dt = datetime.now(timezone.utc)
    start_dt = end_dt - timedelta(days=120)

    l8 = ee.ImageCollection("LANDSAT/LC08/C02/T1_L2")
    l9 = ee.ImageCollection("LANDSAT/LC09/C02/T1_L2")

    col = (
        l8.merge(l9)
        .filterBounds(REGION)
        .filterDate(start_dt.strftime("%Y-%m-%d"), end_dt.strftime("%Y-%m-%d"))
        .filter(ee.Filter.lt("CLOUD_COVER", 15))
    )

    latest_img = col.sort("system:time_start", False).first()
    scene_date = ee.Date(latest_img.get("system:time_start")).format("YYYY-MM-dd").getInfo()

    composite = col.median().clip(REGION)

    # Convert Thermal Infrared Band 10 to Celsius
    lst = (
        composite.select("ST_B10")
        .multiply(0.00341802)
        .add(149.0)
        .subtract(273.15)
        .rename("LST")
    )

    # Compute NDVI vegetation index
    sr = composite.select(["SR_B4", "SR_B5"]).multiply(0.0000275).add(-0.2)
    ndvi = sr.normalizedDifference(["SR_B5", "SR_B4"]).rename("NDVI")

    vis_params = {
        "min": 28.0,
        "max": 42.0,
        "palette": ["#0284c7", "#10b981", "#facc15", "#f97316", "#ef4444"]
    }
    map_id = lst.getMapId(vis_params)
    tile_url = map_id["tile_fetcher"].url_format

    stats = lst.reduceRegion(
        reducer=ee.Reducer.minMax().combine(ee.Reducer.mean(), "", True),
        geometry=REGION,
        scale=90,
        maxPixels=1e8
    ).getInfo()

    return {
        "tile_url": tile_url,
        "latest_satellite_date": scene_date,
        "min_lst": round(stats.get("LST_min", 28.0), 1),
        "mean_lst": round(stats.get("LST_mean", 35.5), 1),
        "max_lst": round(stats.get("LST_max", 42.0), 1),
        "lst_image": lst,
        "ndvi_image": ndvi
    }

def build_or_load_osm_network(gee_data, force_refresh=False):
    """Downloads real OSM pedestrian sidewalks & weights them with live GEE LST and NDVI shade."""
    if os.path.exists(GRAPH_CACHE_PATH) and not force_refresh:
        print("Loading cached thermally-weighted Bengaluru OSM pedestrian network...")
        G = ox.load_graphml(GRAPH_CACHE_PATH)
        for u, v, k, data in G.edges(keys=True, data=True):
            data["length"] = float(data.get("length", 50.0))
            data["lst"] = float(data.get("lst", gee_data["mean_lst"]))
            data["ndvi"] = float(data.get("ndvi", 0.15))
            data["cool_cost"] = float(data.get("cool_cost", data["length"]))
        return G

    print("Syncing fresh OpenStreetMap pedestrian graph & sampling real GEE thermal data...")
    G = ox.graph_from_bbox(bbox=(77.5650, 12.9550, 77.6250, 12.9900), network_type="walk")

    geemap.ee_export_image(gee_data["lst_image"], filename="data/real_lst.tif", scale=60, region=REGION)
    geemap.ee_export_image(gee_data["ndvi_image"], filename="data/real_ndvi.tif", scale=60, region=REGION)

    edges = ox.graph_to_gdfs(G, nodes=False)
    lst_vals = rasterstats.zonal_stats(edges, "data/real_lst.tif", stats=["mean"], nodata=-9999)
    ndvi_vals = rasterstats.zonal_stats(edges, "data/real_ndvi.tif", stats=["mean"], nodata=-9999)

    for (u, v, k), l_stat, n_stat in zip(G.edges(keys=True), lst_vals, ndvi_vals):
        temp = l_stat["mean"] if l_stat["mean"] is not None else gee_data["mean_lst"]
        ndvi = n_stat["mean"] if n_stat["mean"] is not None else 0.15
        length = G.edges[u, v, k].get("length", 50.0)
        G.edges[u, v, k]["lst"] = round(temp, 2)
        G.edges[u, v, k]["ndvi"] = round(ndvi, 3)
        heat_penalty = max(1.0, (temp - 27.0) ** 2) * max(0.25, (1.0 - ndvi))
        G.edges[u, v, k]["cool_cost"] = round(length * heat_penalty, 2)

    ox.save_graphml(G, GRAPH_CACHE_PATH)
    return G

print("Starting urban_blr live backend...")
GEE_CACHE = get_live_gee_thermal()
OSM_GRAPH = build_or_load_osm_network(GEE_CACHE, force_refresh=False)

@app.route("/")
def index():
    return send_from_directory("web", "urban_blr.html")

@app.route("/api/live-gee")
def live_gee():
    global GEE_CACHE, OSM_GRAPH
    if request.args.get("refresh") == "1":
        GEE_CACHE = get_live_gee_thermal()
        OSM_GRAPH = build_or_load_osm_network(GEE_CACHE, force_refresh=True)
    return jsonify({
        "tile_url": GEE_CACHE["tile_url"],
        "latest_satellite_date": GEE_CACHE["latest_satellite_date"],
        "min_lst": GEE_CACHE["min_lst"],
        "mean_lst": GEE_CACHE["mean_lst"],
        "max_lst": GEE_CACHE["max_lst"],
        "synced_at": datetime.now(timezone.utc).isoformat()
    })

@app.route("/api/route")
def compute_route():
    orig_lat = float(request.args.get("orig_lat", 12.9767))
    orig_lng = float(request.args.get("orig_lng", 77.5725))
    dest_lat = float(request.args.get("dest_lat", 12.9756))
    dest_lng = float(request.args.get("dest_lng", 77.6067))

    orig_node = ox.distance.nearest_nodes(OSM_GRAPH, orig_lng, orig_lat)
    dest_node = ox.distance.nearest_nodes(OSM_GRAPH, dest_lng, dest_lat)

    hot_path = nx.shortest_path(OSM_GRAPH, orig_node, dest_node, weight="length")
    cool_path = nx.shortest_path(OSM_GRAPH, orig_node, dest_node, weight="cool_cost")

    def path_to_geojson(nodes):
        coords = [[float(OSM_GRAPH.nodes[n]["x"]), float(OSM_GRAPH.nodes[n]["y"])] for n in nodes]
        temps = []
        dist = 0.0
        for i in range(len(nodes) - 1):
            edge_data = list(OSM_GRAPH.get_edge_data(nodes[i], nodes[i+1]).values())[0]
            temps.append(float(edge_data.get("lst", 35.0)))
            dist += float(edge_data.get("length", 30.0))
        avg_temp = round(sum(temps) / max(1, len(temps)), 1)
        walk_mins = max(1, round(dist / 80.0))
        step = max(1, len(coords) // 4)
        waypoints = [f"{coords[j][1]},{coords[j][0]}" for j in range(step, len(coords) - step, step)][:3]
        return {
            "geojson": {"type": "Feature", "geometry": {"type": "LineString", "coordinates": coords}},
            "avg_temp": avg_temp,
            "minutes": walk_mins,
            "distance_km": round(dist / 1000.0, 2),
            "waypoints": "|".join(waypoints)
        }

    return jsonify({
        "hot": path_to_geojson(hot_path),
        "cool": path_to_geojson(cool_path)
    })

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8080, debug=False)
