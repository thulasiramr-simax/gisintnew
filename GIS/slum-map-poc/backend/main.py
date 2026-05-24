"""Multi-dataset Raichur 3D GIS Product · FastAPI backend.

Serves the web viewer and per-dataset data APIs. Each dataset (Indiranagara,
Iqbal Nagar, ...) lives at ``backend/data/datasets/<slug>/`` with its own
manifest, vectors, ortho tiles and 3D-tiles mesh. The viewer fetches
``/api/datasets`` for the picker, then ``/api/datasets/<slug>/manifest`` for
whichever the user selects.

Build the data first (per dataset):
    python -m raichur.build_kml          --dataset <slug>
    python -m raichur.build_ortho        --dataset <slug>
    python -m raichur.mesh_to_3dtiles    --dataset <slug>
    python -m raichur.build_dxf_vectors  --dataset <slug>   # if a DWG ships
    python -m raichur.build_manifest     --dataset <slug>

Run:  uvicorn main:app --port 8000
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR))

load_dotenv(BACKEND_DIR / ".env")

# Imported AFTER sys.path patch so `raichur` resolves.
from raichur import config as C  # noqa: E402
from raichur import db as DB  # noqa: E402

app = FastAPI(title="Multi-dataset Raichur 3D GIS")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
# Compress JSON/GeoJSON responses — vector payloads shrink ~7x over the wire.
app.add_middleware(GZipMiddleware, minimum_size=512)

FRONTEND_DIR = PROJECT_ROOT / "frontend"
INDEX_FILE = FRONTEND_DIR / "index.html"

# Processed, web-ready data (vector GeoJSON, ortho XYZ tiles, staged 3D mesh
# viewers) is served read-only. Built by the backend/raichur/build_*.py steps.
DATA_DIR = BACKEND_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
app.mount("/data", StaticFiles(directory=str(DATA_DIR)), name="data")

_NO_CACHE = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}


@app.get("/")
async def root():
    """Serves the unified 3-mode viewer (Ortho Map / 3D Mesh / Street View)."""
    if not INDEX_FILE.exists():
        return JSONResponse({"error": "frontend/index.html not found"}, status_code=500)
    return FileResponse(str(INDEX_FILE), headers=_NO_CACHE)


_GTILES: dict[str, dict] = {}  # kind -> {"url": ..., "exp": ...} Map Tiles sessions


@app.get("/api/google-tiles")
async def google_tiles(kind: str = "satellite"):
    """Google Maps base imagery for the viewer (Map Tiles API).

    `kind=satellite` -> hybrid satellite (imagery + road labels);
    `kind=roadmap`   -> the flat Google Maps road map.
    Creates + caches a Map Tiles session per kind and returns an XYZ URL
    template. If the key lacks the Map Tiles API (or billing), returns
    ok:false with the reason so the viewer falls back to OpenStreetMap.
    """
    key = os.getenv("GOOGLE_MAPS_API_KEY", "").strip()
    if not key or "your_" in key:
        return {"ok": False, "reason": "no_key"}

    kind = "roadmap" if kind == "roadmap" else "satellite"
    now = time.time()
    cached = _GTILES.get(kind)
    if cached and cached["exp"] > now + 60:
        return {"ok": True, "url": cached["url"]}

    if kind == "roadmap":
        payload = {"mapType": "roadmap", "language": "en-US", "region": "IN"}
    else:
        payload = {"mapType": "satellite", "layerTypes": ["layerRoadmap"],
                   "language": "en-US", "region": "IN"}
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        "https://tile.googleapis.com/v1/createSession?key=" + key,
        data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        resp = urllib.request.urlopen(req, timeout=20)
        d = json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        return {"ok": False, "reason": f"http_{exc.code}", "detail": detail}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": type(exc).__name__}

    session = d.get("session")
    if not session:
        return {"ok": False, "reason": "no_session"}
    url = (f"https://tile.googleapis.com/v1/2dtiles/{{z}}/{{x}}/{{y}}"
           f"?session={session}&key={key}")
    try:
        exp = float(d.get("expiry", now + 1200))
    except (TypeError, ValueError):
        exp = now + 1200
    _GTILES[kind] = {"url": url, "exp": exp}
    return {"ok": True, "url": url}


@app.get("/api/maps-key")
async def maps_key():
    """The Google Maps API key for the browser (Maps JavaScript API / Street
    View panoramas). Maps-JS keys are client-side by design — lock it down with
    an HTTP-referrer restriction in the GCP console, not by hiding it.
    """
    return {"key": os.getenv("GOOGLE_MAPS_API_KEY", "").strip()}


@app.get("/api/health")
async def health():
    """Backend status: which datasets are registered + which have a built
    manifest ready to serve."""
    ds = [
        {
            "slug": d.slug,
            "name": d.name,
            "manifest_built": d.manifest_path.exists(),
        }
        for d in C.DATASETS.values() if d.public
    ]
    return {"status": "ok", "datasets": ds, "default": C.DEFAULT_DATASET}


@app.get("/api/datasets")
async def datasets():
    """The dataset picker for the viewer's header dropdown.

    Returns each registered, public dataset as
    ``{slug, name, description, default, ready}`` — `ready=True` means its
    manifest.json is on disk (so the viewer can load it without 503-ing).
    """
    out = []
    for d in C.DATASETS.values():
        if not d.public:
            continue
        out.append({
            "slug": d.slug,
            "name": d.name,
            "description": d.description,
            "default": d.slug == C.DEFAULT_DATASET,
            "ready": d.manifest_path.exists(),
        })
    return {"datasets": out, "default": C.DEFAULT_DATASET}


@app.get("/api/datasets/{slug}/manifest")
async def dataset_manifest(slug: str):
    """Layer manifest for one dataset (vectors, ortho, mesh, home camera)."""
    if slug not in C.DATASETS:
        raise HTTPException(status_code=404, detail=f"unknown dataset '{slug}'")
    mf = C.DATASETS[slug].manifest_path
    if not mf.exists():
        return JSONResponse(
            {"error": f"manifest for '{slug}' not built — run: "
                      f"python -m raichur.build_manifest --dataset {slug}"},
            status_code=503,
        )
    return JSONResponse(json.loads(mf.read_text(encoding="utf-8")))


# --- Neon Postgres endpoints ---------------------------------------------
# These mirror the static-file vector layers via the DB so callers can hit
# the same GeoJSON shape, but querying Postgres instead of the on-disk file.
# The on-disk GeoJSON outputs remain authoritative; the DB is a mirror that
# enables queries / filters / mutation in later phases.


@app.get("/api/db/health")
async def db_health():
    """Probe the Neon connection. Returns whether it's configured, reachable,
    and whether PostGIS is enabled. Used by the build_db script and by the
    viewer's debug panel."""
    info = DB.health()
    return {
        "configured": info.configured,
        "reachable": info.reachable,
        "server_version": info.server_version,
        "postgis": info.postgis,
        "error": info.error,
    }


@app.get("/api/db/datasets")
async def db_datasets():
    """All datasets that have been ingested into Neon (with layer + feature
    counts). Distinct from /api/datasets which lists configured-in-code
    datasets; this one reports what's actually in the database."""
    try:
        return {"datasets": DB.list_datasets()}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/api/db/datasets/{slug}/layers")
async def db_layers(slug: str):
    """Layer index for a dataset as stored in Neon."""
    try:
        return {"slug": slug, "layers": DB.list_layers(slug)}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/api/db/datasets/{slug}/layers/{layer_id}.geojson")
async def db_layer_geojson(slug: str, layer_id: str, limit: int | None = None):
    """Stream one layer back out of Neon as a GeoJSON FeatureCollection.
    Equivalent in shape to ``/data/datasets/{slug}/vectors/{layer_id}.geojson``
    but sourced from Postgres."""
    try:
        fc = DB.fetch_geojson(slug, layer_id, limit=limit)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=503, detail=str(exc))
    if not fc.get("features"):
        return JSONResponse(
            {"type": "FeatureCollection", "features": [],
             "warning": f"no rows in gis_features for ({slug}, {layer_id}) — "
                        f"run: python -m raichur.build_db --dataset {slug}"},
        )
    return JSONResponse(fc)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8000"))
    uvicorn.run("main:app", host="0.0.0.0", port=port, reload=True)
