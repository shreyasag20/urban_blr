# urban\_blr — Bengaluru Urban Heat Island Intelligence Platform

A real-time 3D urban heat analysis and cooling intervention tool for
Greater Bengaluru, powered by **Google Earth Engine**, **Landsat 8 TIRS**,
**Sentinel-2 10 m TsHARP**, **Mapbox GL JS**, and **Open-Meteo**.

---

## What the app does

| Feature | Description |
|---|---|
| **Live LST raster** | Landsat 8 C02 T1\_L2 Land Surface Temperature tiles served via GEE, displayed as a full-city heat map on a Mapbox Standard 3D basemap |
| **TsHARP 10 m sharpening** | Sentinel-2 10 m NDVI-guided downscaling (TsHARP) of the 30 m LST raster, toggled with the **10m Sharp** button |
| **Multi-band layers** | Switch between LST (°C), Vegetation (NDVI 0–0.6), and Built-Up (NDBI −0.3–0.35) in one click |
| **Historical 2016 vs 2026** | Side-by-side Landsat 8 composites (median, cloud < 20 %) comparing surface temperatures 10 years apart |
| **Priority Heat Alerts** | 6-zone ranked thermal benchmark for Bengaluru's hottest corridors with HIGH RISK / MODERATE / COOL ZONE classification |
| **Cooling Intervention Simulator** | Interactive sliders (tree canopy, green roofs, permeable pavement) that compute projected °C drop, post-cooling LST, and estimated AC load savings |
| **Cool-Walk Navigation** | OSRM pedestrian routing between any two Bengaluru hubs, drawing both an exposed (orange dashed) and a shaded (emerald) route with real km / min / thermal estimates |
| **Open-Meteo live telemetry** | Real-time air temperature, humidity, and wind speed for the current map centre, refreshed every 5 minutes |
| **Click-to-inspect** | Click any pixel on the map to fetch GEE-sampled LST / NDVI / NDBI and open the Cooling Simulator pre-loaded with that point's thermal baseline |
| **Place search** | Multi-source autocomplete (Nominatim → Photon → Mapbox) bounded strictly to Greater Bengaluru, with 350 ms debounce; selecting a result flies the camera and opens the Simulator |
| **PDF Report** | One-click report (opens in a new tab, `@media print` ready) containing metadata, live telemetry, cooling simulation summary, and the full 6-zone benchmark table |

---

## Setup

### 1 — Clone and install Python dependencies

```bash
git clone https://github.com/shreyasag20/urban_blr.git
cd urban_blr
python -m venv .venv
# Windows
.venv\Scripts\activate
# macOS / Linux
source .venv/bin/activate

pip install -r requirements.txt
```

### 2 — Authenticate with Google Earth Engine

You need a GEE-enabled Google Cloud project. The project ID is hard-coded as
`urban-blr-3d`; change `PROJECT_ID` in `server.py` if you use your own.

```bash
earthengine authenticate
```

Follow the browser prompt, paste the authorisation code, and GEE credentials
are saved to `~/.config/earthengine/`.

### 3 — Set the Mapbox token

The front-end reads the token from the HTML file at build time. Create a
`.env` file (never committed — already in `.gitignore`):

```
MAPBOX_TOKEN=pk.eyJ1...your_token_here
```

Or set it as an environment variable before running the server:

```bash
# Windows PowerShell
$env:MAPBOX_TOKEN="pk.eyJ1..."

# macOS / Linux
export MAPBOX_TOKEN="pk.eyJ1..."
```

> **Note:** The current build has the Mapbox public token embedded directly
> in `web/urban_blr.html`. To rotate it without rebuilding, replace the
> `MAPBOX_TOKEN` constant near the top of the `<script>` block.

### 4 — Run the development server

```bash
python server.py
```

Open **http://127.0.0.1:5000** in Chrome or Edge (Mapbox GL JS requires
WebGL 2).

---

## API Endpoints

| Method | Path | Description |
|---|---|---|
| `GET` | `/` | Serves `web/urban_blr.html` |
| `GET` | `/api/live-gee` | Current GEE status, map centre LST, NDVI, NDBI |
| `GET` | `/api/meta` | Tile URLs for LST (2026), LST (2016), NDVI, NDBI, contours |
| `GET` | `/api/inspect?lat=&lng=` | GEE point sample: LST, LST\_2016, Δ10yr, NDVI, NDBI |
| `GET` | `/api/alerts` | 6-zone priority heat benchmark (cached after first call) |
| `GET` | `/api/route?orig_lat=&orig_lng=&dest_lat=&dest_lng=` | Cool-Walk vs exposed route geometry and thermal stats |

All endpoints return JSON. The `/api/alerts` response is cached in memory for
the lifetime of the server process.

---

## Repository layout

```
urban_blr/
├── server.py              # Flask app + all GEE logic
├── requirements.txt       # Python dependencies
├── .gitignore
├── .gitattributes         # Consistent LF line endings
├── web/
│   ├── urban_blr.html     # Single-page front-end (Mapbox GL JS)
│   └── models/            # Reserved for ML model artefacts
├── data/
│   └── bengaluru_walk_thermal.graphml   # OSMnx walk graph (not committed — large)
└── cache/                 # Runtime GEE tile-URL cache (not committed)
```

---

## Limitations

- **GEE cold start:** The first tile request after server boot can take
  10–30 s while Earth Engine initialises the Landsat composite. Subsequent
  requests are served from the in-memory cache.
- **OSRM public instance:** Cool-Walk routing uses
  `router.project-osrm.org`, a free public endpoint with no SLA. Under heavy
  load it may time out; the app falls back to the local `/api/route` endpoint
  automatically.
- **Nominatim usage policy:** The place-search feature calls the OSM
  Nominatim public API (max 1 req/s). For production use, host a local
  Nominatim instance or use the Mapbox Geocoding API exclusively.
- **Study area fixed to Greater Bengaluru** `[77.35, 12.75, 77.85, 13.32]`.
  Panning outside this bounding box is intentionally disabled.
- **No authentication:** The Flask server has no login layer. Do not expose
  it to the public internet without adding authentication.
- **Windows line endings:** The repo uses `* text=auto` in `.gitattributes`.
  Run `git add --renormalize .` once after first clone on Windows to
  normalise existing checked-out files.
