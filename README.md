# urban_blr — Real-Time 3D Urban Heat Island & Cool-Walk Navigation

## Optional Mapbox public token

The app reads an optional Mapbox public token from the `MAPBOX_PUBLIC_TOKEN`
environment variable at runtime. Without it, the map uses the MapLibre
OpenFreeMap style.

On Windows PowerShell, set the variable before starting the Flask server:

```powershell
$env:MAPBOX_PUBLIC_TOKEN = "pk.your-restricted-public-token"
python server.py
```

For deployments, configure `MAPBOX_PUBLIC_TOKEN` in the hosting provider's
environment settings. Use a Mapbox **public** (`pk`) token restricted to your
site's URL and only the scopes the app needs. The runtime config endpoint
serves it to the browser, so it is visible to users; never use a secret (`sk`)
token here or commit a token to Git.
