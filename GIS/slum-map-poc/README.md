# Iqbal Nagar — Raichur 3D GIS Product

A web-based 3D GIS viewer for the **Iqbal Nagar** drone survey (Raichur,
Karnataka). All deliverables are **superimposed in one CesiumJS scene**:

- **3D photogrammetry mesh** — the ContextCapture model, converted from 3MX to
  Cesium 3D Tiles and georeferenced onto the globe
- **3 cm drone orthophoto** — bounded raster tiles
- **Survey vectors** — boundary, 780 buildings, roads, points (click to inspect)
- Toggle any layer; **Aerial** and **Street View** camera presets

Built entirely on **open-source** tools — no paid licences or tokens.

> This repo started as a synthetic "Slum Map POC". That work is archived under
> [`legacy/`](legacy/) and is no longer part of the product. (The folder is
> still named `slum-map-poc` for path stability.)

## Stack

- **Backend** — FastAPI (Python 3.11), serves the viewer + data APIs
- **Map engine** — CesiumJS (Apache-2.0) for the ortho + vector scene
- **3D mesh** — 3MX converted to Cesium 3D Tiles (`raichur.mesh_to_3dtiles`)
- **Vector store** — Neon Postgres + PostGIS (gzip-compressed GeoJSON API)
- **Geo-processing** — GDAL (via the local QGIS install)

## Quick start

```powershell
# 1. one-time: Python 3.11 venv + deps
py -3.11 -m venv backend\.venv
backend\.venv\Scripts\pip install -r backend\requirements.txt

# 2. build the data layers (see RAICHUR_PIPELINE.md for detail)
cd backend
.venv\Scripts\python -m raichur.build_vectors    # SHP  -> PII-stripped GeoJSON
.venv\Scripts\python -m raichur.build_ortho      # ECW  -> COG -> XYZ tiles
.venv\Scripts\python -m raichur.mesh_to_3dtiles  # 3MX  -> Cesium 3D Tiles
.venv\Scripts\python -m raichur.db_ingest        # GeoJSON -> Neon PostGIS
.venv\Scripts\python -m raichur.build_manifest   # layer manifest

# 3. run
.venv\Scripts\python -m uvicorn main:app --port 8000
```

Open <http://localhost:8000>.

## Data

Raw survey deliverables live read-only in `../data_raychur/` (3D mesh, ECW
ortho, shapefiles, GCP, CAD). All are **EPSG:32643** (WGS84 / UTM 43N).
Processed web-ready outputs are written to `backend/data/raichur/` and can be
regenerated any time from the raw data.

> **PII:** the survey vectors contain Aadhaar numbers, mobile numbers, DOB,
> names, caste and religion. `build_vectors.py` **strips every PII field on
> ingestion** — PII never reaches the GeoJSON, the database, or the browser.

## Project layout

```
slum-map-poc/
├── README.md                 # this file
├── RAICHUR_PIPELINE.md       # detailed data-pipeline runbook
├── backend/
│   ├── main.py               # FastAPI app (viewer + data APIs)
│   ├── requirements.txt
│   ├── raichur/              # the data pipeline package
│   │   ├── config.py         #   paths, CRS, PII rules, GDAL discovery
│   │   ├── build_vectors.py  #   SHP  -> PII-stripped GeoJSON
│   │   ├── build_ortho.py    #   ECW  -> COG -> XYZ tiles
│   │   ├── mesh_to_3dtiles.py#   3MX  -> Cesium 3D Tiles (CTM decode + glTF)
│   │   ├── db.py             #   Neon PostGIS connection + queries
│   │   ├── db_ingest.py      #   GeoJSON -> Neon
│   │   └── build_manifest.py #   writes the layer manifest
│   └── data/raichur/         # generated web-ready data (not source)
├── frontend/
│   └── index.html            # the unified 3-mode viewer
└── legacy/                   # archived original Slum Map POC
```

## API

| Endpoint | Purpose |
|---|---|
| `GET /` | The 3-mode viewer |
| `GET /api/health` | Backend + database status |
| `GET /api/raichur/manifest` | Layer manifest (what is built/ready) |
| `GET /api/raichur/features?layer=&bbox=&type=` | Vector layer as GeoJSON (from PostGIS, gzip) |
| `GET /data/...` | Static ortho tiles + 3D Tiles mesh (`*.glb` + tileset.json) |

## Honest limitations

- **The 3MX viewer the survey shipped was an empty shell** (missing all its
  resources). So the mesh is converted in-house, 3MX → 3D Tiles, by
  `raichur/mesh_to_3dtiles.py` (parses 3mxb, decodes OpenCTM, emits glTF).
- **Street View is a 3D-mesh walkthrough, not 360° photos.** No equirectangular
  panoramas exist in the dataset; it's a ground-level camera in the mesh.
- **Vertical datum:** the mesh is placed via its EPSG:32643 SRS origin; with no
  terrain model loaded, mesh height vs the draped ortho can differ by the local
  geoid offset. Both are visible and correctly positioned in plan.

See [RAICHUR_PIPELINE.md](RAICHUR_PIPELINE.md) for the full pipeline detail.
