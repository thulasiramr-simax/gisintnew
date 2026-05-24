"""Generate the layer manifest the web viewer reads on load.

Scans the active dataset's processed-output dir for whatever the build steps
produced so far and writes ``manifest.json`` next to them. The frontend renders
a layer only when ``ready`` is true, so the viewer works incrementally as
conversions complete.

All public URLs in the manifest are prefixed with the dataset slug —
``/data/datasets/<slug>/...`` — so the same FastAPI static mount serves every
dataset side-by-side without collisions.

Run:  python -m raichur.build_manifest --dataset <slug>
"""
from __future__ import annotations

import json
import subprocess

from raichur import config as C


def _ortho_bounds() -> list[float] | None:
    """The active orthophoto's extent [W, S, E, N] in WGS84 — bounds the
    imagery layer so Cesium doesn't try to fetch it globally."""
    cog = C.ORTHO_COG
    if not cog.exists():
        return None
    try:
        out = subprocess.run(
            [C.gdal_tool("gdalinfo"), "-json", str(cog)],
            capture_output=True, text=True, env=C.gdal_env(), check=True,
        )
        cc = json.loads(out.stdout)["cornerCoordinates"]
        ul, lr = cc["upperLeft"], cc["lowerRight"]
        return [min(ul[0], lr[0]), min(ul[1], lr[1]),
                max(ul[0], lr[0]), max(ul[1], lr[1])]
    except Exception as exc:
        print(f"  warning: could not read ortho bounds ({exc})")
        return None


def _vector_bbox(vector_dir, stem: str) -> list[float] | None:
    """Walk every vertex in vectors/<stem>.geojson and return the tight
    bbox [W, S, E, N]. Used to frame the home camera before the ortho is
    built -- so a dataset that ships only shapefiles still opens centred
    on the survey area instead of the global fallback."""
    p = vector_dir / f"{stem}.geojson"
    if not p.exists():
        return None
    try:
        fc = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    xs: list[float] = []
    ys: list[float] = []

    def walk(c):
        if isinstance(c, list) and c:
            if isinstance(c[0], (int, float)) and len(c) >= 2:
                xs.append(float(c[0])); ys.append(float(c[1]))
            else:
                for x in c:
                    walk(x)

    for f in fc.get("features", []) or []:
        g = f.get("geometry")
        if isinstance(g, dict):
            walk(g.get("coordinates"))
    if not xs:
        return None
    return [min(xs), min(ys), max(xs), max(ys)]


# Fallback camera home — used only if neither the ortho nor a boundary
# vector exists (so the manifest has SOMETHING to centre on). Both
# deliveries to date sit on the same physical patch in UTM 43N, so a
# single fallback works.
FALLBACK_CENTER = [76.770035, 17.009323]


def _home(ortho_bounds: list[float] | None,
          vector_bounds: list[float] | None = None) -> dict:
    """Pick a home camera. Priority: ortho extent > boundary vector bbox
    > project-level fallback. The boundary bbox gets a small padding
    so the slum outline isn't flush against the viewport edges."""
    if ortho_bounds:
        w, s, e, n = ortho_bounds
        return {"center": [(w + e) / 2, (s + n) / 2], "bbox": ortho_bounds}
    if vector_bounds:
        w, s, e, n = vector_bounds
        # 10 % pad so the polygon edges aren't glued to the viewport.
        dx = (e - w) * 0.10 or 0.001
        dy = (n - s) * 0.10 or 0.001
        bbox = [w - dx, s - dy, e + dx, n + dy]
        return {"center": [(w + e) / 2, (s + n) / 2], "bbox": bbox}
    lon, lat = FALLBACK_CENTER
    return {"center": FALLBACK_CENTER,
            "bbox": [lon - 0.003, lat - 0.003, lon + 0.003, lat + 0.003]}


# Vector layers we know how to display. Each row: (file-stem, viewer label).
# If the GeoJSON exists in this dataset's vectors/ dir, the layer is wired in.
# Order matters -- the viewer renders + lists them in this order.
_VECTOR_CATALOG = (
    # Big-extent admin / cadastral context layers (render BELOW the slum
    # boundary so the boundary outline isn't visually swallowed by them).
    ("district_boundary", "District Boundary"),
    ("town_boundary",     "Town Boundary"),
    ("ward_boundary",     "Ward Boundary"),
    ("cadastral",         "Cadastral Plots"),
    # Slum-level layers.
    ("aoi",               "Survey AOI"),
    ("boundary",          "Survey Boundary"),
    ("buildings",         "Building Footprints"),
    ("building_outlines", "Building Outlines"),
    ("roads",             "Roads & Paths"),
    ("transport",         "Transport"),
    ("hydrography",       "Hydrography"),
    ("infrastructure",    "Walls / Ditches / Steps"),
    ("survey_lines",      "Survey Lines"),
    ("survey_points",     "Survey Points"),
    ("pois",              "Points of Interest"),
    ("building_labels",   "Building Numbers"),
)


def _db_layers_for(slug: str) -> list[dict]:
    """If this dataset has rows in Neon (gis_layers), surface them as
    manifest vector entries that point at the DB-backed API endpoint
    instead of a static file. Falls back to an empty list whenever the
    DB module/connection isn't available so the manifest still builds."""
    try:
        from raichur import db as DB  # local import: DB is optional
        rows = DB.list_layers(slug)
    except Exception:  # noqa: BLE001
        return []
    out: list[dict] = []
    for r in rows:
        out.append({
            "id": f"db:{r['layer_id']}",
            "label": r.get("label") or r["layer_id"].replace("_", " ").title(),
            "url": f"/api/db/datasets/{slug}/layers/{r['layer_id']}.geojson",
            "feature_count": r.get("feature_count", 0),
            "source": "neon",
            "ready": (r.get("feature_count", 0) or 0) > 0,
        })
    return out


def build() -> dict:
    ds = C.ACTIVE_DATASET
    ds.ensure_dirs()
    base_url = f"/data/datasets/{ds.slug}"

    vectors: list[dict] = []
    for vid, label in _VECTOR_CATALOG:
        if (ds.vector_dir / f"{vid}.geojson").exists():
            vectors.append({
                "id": vid,
                "label": label,
                "url": f"{base_url}/vectors/{vid}.geojson",
                "source": "file",
                "ready": True,
            })

    # Append any DB-backed layers (build_db ingest results). De-dup against
    # file-backed layers so the same layer name doesn't appear twice.
    file_ids = {v["id"] for v in vectors}
    for v in _db_layers_for(ds.slug):
        bare = v["id"][3:] if v["id"].startswith("db:") else v["id"]
        if bare in file_ids:
            continue
        vectors.append(v)

    ortho_tiles = ds.ortho_dir / "tiles"
    ortho_ready = ortho_tiles.exists() and any(ortho_tiles.iterdir())

    mesh_tileset = ds.mesh_dir / "3dtiles" / "tileset.json"

    ortho_bounds = _ortho_bounds()
    # Boundary vector bbox -- used to centre the home camera when the
    # ortho hasn't been built yet (e.g. shapefile-only first pass).
    vector_bounds = _vector_bbox(ds.vector_dir, "boundary")

    manifest = {
        "project": {
            "name": ds.name,
            "slug": ds.slug,
            "description": ds.description,
            "crs_source": f"EPSG:{C.SOURCE_EPSG}",
            "crs_web": f"EPSG:{C.WEB_EPSG}",
        },
        "home": _home(ortho_bounds, vector_bounds),
        "layers": {
            "vectors": vectors,
            "ortho": {
                "id": "ortho",
                "label": "Drone Orthophoto",
                "type": "xyz",
                "url": f"{base_url}/ortho/tiles/{{z}}/{{x}}/{{y}}.png",
                "minZoom": 16,
                "maxZoom": 23,
                "bounds": ortho_bounds,
                "ready": ortho_ready,
            },
            "mesh": {
                "id": "mesh",
                "label": "3D Photogrammetry Mesh",
                "type": "3dtiles",
                "url": f"{base_url}/mesh/3dtiles/tileset.json",
                "ready": mesh_tileset.exists(),
            },
            "streetview": {
                "id": "streetview",
                "label": "Street View",
                "type": "camera",
                "ready": mesh_tileset.exists(),
                "note": "Google Street View at the nearest road within 2 km.",
            },
        },
    }

    out = ds.manifest_path
    out.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"Wrote {out}")
    for layer in (*manifest["layers"]["vectors"],
                  manifest["layers"]["ortho"],
                  manifest["layers"]["mesh"],
                  manifest["layers"]["streetview"]):
        print(f"  {'READY ' if layer['ready'] else 'pending'} {layer['id']}")
    return manifest


if __name__ == "__main__":
    C.parse_dataset_cli()
    build()
