# Raichur — Iqbal Nagar 3D GIS Viewer

A web viewer for the Iqbal Nagar (Raichur) drone survey, built on open-source
tools: **CesiumJS** (3D globe + vectors + ortho), the bundled **Acute3D**
viewer (3D mesh), and **Pannellum** (360° street view).

This replaces the old synthetic-data POC. The synthetic generator and the
Neon DB flow are legacy and not used here.

## Data source

Raw survey deliverables live (read-only) in `../data_raychur/`:

| Deliverable | Format | Used as |
|---|---|---|
| 3D Meshmodel | Bentley ContextCapture **3MX** | 3D mesh layer |
| Ortho - ECW | **ECW** raster, 3 cm GSD | Orthophoto layer |
| Shape | ESRI Shapefiles + File GDB | Vector layers |
| KML, GCP, AutoCAD | KMZ / CSV / DWG | reference only |

All deliverables are **EPSG:32643** (WGS84 / UTM 43N). Location: Raichur,
Karnataka — lat ≈ 16.2027, lon ≈ 77.3662.

> **PII:** the Polygon/Centroid survey layers contain Aadhaar numbers, mobile
> numbers, DOB, names, caste and religion. `build_vectors.py` **strips every
> PII field on ingestion** — see `config.PII_FIELD_PREFIXES`. PII never
> reaches the GeoJSON, the API, or the browser.

## One-time setup

```powershell
# Python 3.11 venv (3.14 lacks some GIS wheels)
py -3.11 -m venv backend\.venv
backend\.venv\Scripts\pip install -r backend\requirements.txt
```

GDAL comes from the QGIS install (`C:\Program Files\QGIS 3.44.9`) and is
auto-discovered by `raichur/config.py` — no separate GDAL needed. The ECW
driver plugin ships with QGIS; the pipeline sets `GDAL_DRIVER_PATH` itself.

## Build the data layers

Run from `backend/` with the venv Python:

```powershell
cd backend
.venv\Scripts\python -m raichur.build_vectors    # SHP  -> PII-stripped GeoJSON
.venv\Scripts\python -m raichur.build_ortho      # ECW  -> COG -> XYZ tiles
.venv\Scripts\python -m raichur.mesh_to_3dtiles  # 3MX  -> Cesium 3D Tiles
.venv\Scripts\python -m raichur.db_ingest        # GeoJSON -> Neon PostGIS
.venv\Scripts\python -m raichur.build_manifest   # writes manifest.json
```

Outputs go to `backend/data/raichur/` (generated artifacts — regenerate any
time from the raw data). `build_manifest` prints `READY` vs `pending` layers.

### Neon database (vector store)

`db_ingest` loads the PII-stripped vectors into a `raichur_features` table on
Neon Postgres + PostGIS (connection from `NEON_DATABASE_URL` in `backend/.env`).

**Bulk layer load** uses the static GeoJSON files directly — a file read is
~20-50× faster than a live PostGIS `jsonb_agg` query (measured: 0.12 s for all
6 layers vs 2.7 s from Neon). So the viewer's `manifest.url` points at
`/data/raichur/vectors/<layer>.geojson`.

**The Neon endpoint** `GET /api/raichur/features?layer=<layer>` is for what a
database is actually good at — *filtered* queries:

- `&bbox=minx,miny,maxx,maxy` returns only features in the viewport
- `&type=<Type_Of_Fe>` filters server-side via an index
- responses gzip-compressed; a connection pool keeps Neon connections warm

`db_ingest` is idempotent — re-run it any time after `build_vectors`. Rasters
(ortho) and the 3D mesh stay file-based by
design — they do not belong in a database.

## Run

```powershell
cd backend
.venv\Scripts\python -m uvicorn main:app --port 8000
```

Open <http://localhost:8000>.

Everything is in **one CesiumJS scene** (no separate modes). The left panel
toggles each layer; the header has **Aerial** and **Street View** camera
presets.

| Layer | Status |
|---|---|
| 3D photogrammetry mesh (3MX → 3D Tiles, 2,536 textured tiles) | ✅ converted |
| Orthophoto (3 cm, zoom 16–23, bounded) | ✅ built |
| Vectors (boundary, 780 buildings, 193 roads, points) | ✅ built · in Neon |

`raichur/mesh_to_3dtiles.py` parses the 3mxb containers, decodes the OpenCTM
geometry + UV via the bundled libopenctm, emits one textured GLB per node, and
writes a `tileset.json` with an ENU→ECEF root transform (EPSG:32643 origin).

## Notes / honest limitations

- **The survey-shipped 3MX viewer was an empty shell** — its resource folders
  (css, icons, the CTM decoder, textures) were delivered empty. That's why the
  mesh is converted to 3D Tiles in-house instead of using a bundled viewer.
- **Street View is a 3D-mesh walkthrough, not 360° photos.** No equirectangular
  panoramas exist in the dataset; it's a ground-level camera in the same scene.
- **Vertical datum:** the mesh is placed via its EPSG:32643 SRS origin; with no
  terrain model, mesh elevation vs the ortho (draped on the ellipsoid) can
  differ by the local geoid offset. Both are correctly positioned in plan.
- The viewer uses free OpenStreetMap basemap imagery — no Cesium ion token.
