"""Ingest the active dataset's vector layers into Neon Postgres.

Sources, in priority order:

  1. ``backend/data/datasets/<slug>/vectors/*.geojson`` -- whatever the
     other build scripts have already produced (boundary.geojson,
     buildings.geojson, …). These are clean, PII-stripped, and in WGS84,
     so they're the preferred input.

  2. Raw shapefiles + KMZ under the dataset's ``raw_dir`` -- used when
     the on-disk GeoJSON doesn't exist yet. ``ogr2ogr`` converts to
     EPSG:4326 GeoJSON in a temp file, the PII strip runs, then the
     result goes to Postgres.

The on-disk GeoJSON files are NEVER deleted or overwritten by this
script -- it only writes to the gis_* tables. So you can re-ingest the
DB freely without losing any built outputs.

Run:
    python -m raichur.build_db --dataset indiranagara_new
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable

from raichur import config as C
from raichur import db as DB


# --- Shapefiles + KMZ layers shipped in this delivery --------------------
# (file_stem, raw_glob, output layer_id, label, kind, geometry_type_hint)
# Globs are evaluated against ``dataset.raw_dir`` -- the same root used by
# the existing ECW / 3MX globs.
#
# Boundary.shp and Polygon.shp are deliberately NOT listed here -- the
# canonical on-disk versions (vectors/boundary.geojson + buildings.geojson,
# produced by raichur.build_shp) feed the viewer manifest, and the on-disk
# ingest pass copies them into Neon as `boundary` and `buildings`.
_RAW_LAYERS: tuple[tuple[str, str, str, str, str], ...] = (
    ("Boundary_Centroid", "Shapefile*/Shapefile/Boundary_Centroid.shp",
     "boundary_centroid", "Boundary Centroid",                "point"),
    ("Centroid",          "Shapefile*/Shapefile/Centroid.shp",
     "centroid",          "Feature Centroids",                "point"),
    ("Point",             "Shapefile*/Shapefile/Point.shp",
     "points",            "Survey Points",                    "point"),
    ("Line",              "Shapefile*/Shapefile/Line.shp",
     "lines",             "Survey Lines",                     "line"),
    ("Hydrography",       "Shapefile*/Shapefile/Hydrography.shp",
     "hydrography",       "Hydrography",                      "line"),
    ("Transport",         "Shapefile*/Shapefile/Transport.shp",
     "transport",         "Transport (roads & paths)",        "line"),
    # Administrative boundaries -- larger context layers.
    ("Cadastral",         "Boundaries*/Boundaries/Cadastral*.shp",
     "cadastral",         "Cadastral Map — Indiranagar",      "polygon"),
    ("Ward",              "Boundaries*/Boundaries/Ward Boundary*.shp",
     "ward_boundary",     "Ward Boundary — Jewargi",          "polygon"),
    ("Town",              "Boundaries*/Boundaries/Town Boundary*.shp",
     "town_boundary",     "Town Boundary — Jewargi",          "polygon"),
    ("District",          "Boundaries*/Boundaries/District Boundary.shp",
     "district_boundary", "District Boundary",                "polygon"),
    # NOTE: State.kmz (Karnataka outline, lat ~15) is NOT ingested.  It
    # sits ~200 km from the actual slum (lat ~17) and would mis-frame any
    # viewer that defaulted to "first boundary it found". Keep it on disk
    # for reference, leave it out of the DB.
)

# Already-built GeoJSON layers inside data/datasets/<slug>/vectors/.
# These mirror raichur.build_manifest._VECTOR_CATALOG and are picked up
# automatically if they exist; no need to enumerate them statically.


def _ogr2ogr_to_geojson(src: Path, out: Path,
                        src_layer: str | None = None) -> bool:
    """Convert any OGR-readable vector source to WGS84 GeoJSON.

    Returns True on success. Uses the QGIS-bundled GDAL if available so the
    ECW / LIBKML / shapefile drivers all just work.
    """
    env = C.gdal_env()
    cmd = [
        C.gdal_tool("ogr2ogr"),
        "-f", "GeoJSON",
        # Source CRS isn't always declared on KMZ; let GDAL infer for .kmz/.kml.
        "-t_srs", f"EPSG:{C.WEB_EPSG}",
        "-lco", "RFC7946=NO",  # keep GeometryCollection support
        str(out),
        str(src),
    ]
    if src.suffix.lower() == ".shp":
        cmd[3:3] = ["-s_srs", f"EPSG:{C.SOURCE_EPSG}"]
    if src_layer:
        cmd.append(src_layer)
    r = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if r.returncode != 0:
        tail = (r.stderr or "").splitlines()
        msg = tail[-1][:200] if tail else ""
        print(f"  ! ogr2ogr {src.name}: exit {r.returncode}: {msg}")
        return False
    return out.exists() and out.stat().st_size > 0


def _strip_pii(fc: dict) -> int:
    """Remove any property whose key starts with one of the PII prefixes
    (case-insensitive). Returns the count of fields dropped."""
    pii = tuple(p.lower() for p in C.PII_FIELD_PREFIXES)
    dropped = 0
    for feat in fc.get("features", []):
        props = feat.get("properties") or {}
        for k in list(props):
            if any(k.lower().startswith(p) for p in pii):
                props.pop(k)
                dropped += 1
        feat["properties"] = props
    return dropped


def _first(raw_dir: Path, pattern: str) -> Path | None:
    matches = sorted(raw_dir.glob(pattern))
    return matches[0] if matches else None


def _resolve_kml_layer(kml: Path) -> str | None:
    """Pick the first KML/KMZ layer that yields features. Mirrors the
    smaller resolver in build_kml.py but simpler -- the State.kmz here
    has a single boundary layer."""
    env = C.gdal_env()
    info = subprocess.run(
        [C.gdal_tool("ogrinfo"), str(kml)],
        capture_output=True, text=True, env=env,
    )
    if info.returncode != 0:
        return None
    for line in info.stdout.splitlines():
        line = line.strip()
        if not line or not line[0].isdigit() or ":" not in line:
            continue
        return line.split(":", 1)[1].strip().split(" (")[0]
    return None


def _ingest_existing_geojson(dataset_slug: str) -> set[str]:
    """Push every .geojson under data/datasets/<slug>/vectors/ into Neon.
    Returns the set of layer_ids that were touched (for prune-later)."""
    ds = C.DATASETS[dataset_slug]
    if not ds.vector_dir.exists():
        return set()
    touched: set[str] = set()
    for path in sorted(ds.vector_dir.glob("*.geojson")):
        if path.name.startswith("_"):
            continue   # skip intermediates
        try:
            fc = json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"  ! skip {path.name}: {exc}")
            continue
        stripped = _strip_pii(fc)
        count = DB.ingest_geojson(
            dataset_slug=dataset_slug,
            layer_id=path.stem,
            label=path.stem.replace("_", " ").title(),
            kind="vector",
            source_path=f"data/datasets/{dataset_slug}/vectors/{path.name}",
            geojson=fc,
        )
        tag = f" (PII fields stripped: {stripped})" if stripped else ""
        print(f"  + {path.stem:<22} {count:>5} features{tag}")
        touched.add(path.stem)
    return touched


def _prune_orphan_layers(dataset_slug: str, keep: set[str]) -> int:
    """Delete any gis_layers row for this dataset whose layer_id wasn't
    touched in the current ingest run. CASCADE drops its features too.
    Used to clean out layers that have been removed from _RAW_LAYERS or
    deleted from disk between runs.
    """
    import psycopg  # local import; psycopg is optional at module level
    url = DB.database_url()
    if not url:
        return 0
    removed: list[str] = []
    with psycopg.connect(url) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT layer_id FROM gis_layers WHERE dataset_slug = %s",
            (dataset_slug,),
        )
        existing = {r[0] for r in cur.fetchall()}
        orphans = existing - keep
        for layer_id in sorted(orphans):
            cur.execute(
                "DELETE FROM gis_layers WHERE dataset_slug=%s AND layer_id=%s",
                (dataset_slug, layer_id),
            )
            removed.append(layer_id)
        conn.commit()
    if removed:
        print(f"  - pruned {len(removed)} orphan layer(s): "
              f"{', '.join(removed)}")
    return len(removed)


def _ingest_raw_layers(dataset_slug: str, *,
                       skip: set[str] | None = None) -> set[str]:
    """For every shapefile / KMZ in _RAW_LAYERS that exists under the
    dataset's raw_dir, convert -> GeoJSON in a temp file, strip PII,
    push to Neon. Layer ids already produced by the on-disk GeoJSON pass
    are skipped (they'd already be in the DB with cleaner names).
    Returns the set of layer_ids touched."""
    ds = C.DATASETS[dataset_slug]
    if not ds.raw_dir.exists():
        print(f"  ! raw_dir does not exist: {ds.raw_dir}")
        return set()

    skip = skip or set()
    touched: set[str] = set()
    with tempfile.TemporaryDirectory(prefix=f"db_ingest_{dataset_slug}_") as td:
        tmp_root = Path(td)
        for _stem, glob, layer_id, label, kind in _RAW_LAYERS:
            if layer_id in skip:
                continue
            src = _first(ds.raw_dir, glob)
            if not src:
                continue
            tmp = tmp_root / f"{layer_id}.geojson"
            if src.suffix.lower() in (".kmz", ".kml"):
                kml_layer = _resolve_kml_layer(src)
                ok = _ogr2ogr_to_geojson(src, tmp, src_layer=kml_layer)
            else:
                ok = _ogr2ogr_to_geojson(src, tmp)
            if not ok or not tmp.exists():
                continue
            try:
                fc = json.loads(tmp.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                print(f"  ! parse {tmp.name}: {exc}")
                continue
            stripped = _strip_pii(fc)
            count = DB.ingest_geojson(
                dataset_slug=dataset_slug,
                layer_id=layer_id,
                label=label,
                kind=f"vector/{kind}",
                source_path=str(src.relative_to(ds.raw_dir)).replace("\\", "/"),
                geojson=fc,
            )
            tag = f" (PII fields stripped: {stripped})" if stripped else ""
            print(f"  + {layer_id:<22} {count:>5} features  [{src.name}]{tag}")
            touched.add(layer_id)
    return touched


def build(*, slugs: Iterable[str] | None = None) -> dict:
    """Initialise the schema, then ingest each requested dataset.

    Default behaviour (when ``slugs`` is None): ingest only the *active*
    dataset (the one set via --dataset / RAICHUR_DATASET / DEFAULT_DATASET).
    """
    print("\n--- Neon DB ingest ---")
    info = DB.health()
    if not info.configured:
        sys.exit("ERROR: NEON_DATABASE_URL is not set in backend/.env.")
    if not info.reachable:
        sys.exit(f"ERROR: cannot reach Neon: {info.error}")
    print(f"  connected   : {info.server_version}")
    print(f"  postgis     : {info.postgis}")

    print("  init schema …")
    info = DB.init_schema()
    print(f"  postgis-ext : {'yes (geom column populated)' if info.postgis else 'no (jsonb only)'}")

    if slugs is None:
        slugs = [C.ACTIVE_DATASET.slug]
    out: dict[str, dict[str, int]] = {}
    for slug in slugs:
        if slug not in C.DATASETS:
            print(f"  ! skip unknown dataset: {slug}")
            continue
        ds = C.DATASETS[slug]
        print(f"\nDataset: {slug}  ({ds.name})")
        # Scaffold the per-dataset processed-output dirs so future build
        # steps (build_ortho, mesh_to_3dtiles, build_manifest) can write
        # into them without separate prep. Empty until those steps run --
        # this script only populates the DB.
        ds.ensure_dirs()
        DB.upsert_dataset(
            slug=slug, name=ds.name, description=ds.description,
            source_crs=f"EPSG:{C.SOURCE_EPSG}", web_crs=f"EPSG:{C.WEB_EPSG}",
        )
        existing = _ingest_existing_geojson(slug)
        # Don't re-ingest raw shapefiles for ids the on-disk pass already
        # covered (avoids overwriting boundary/buildings with the unaligned
        # raw shp_buildings_glob output if it had Z dim / PII).
        raw = _ingest_raw_layers(slug, skip=existing)
        pruned = _prune_orphan_layers(slug, keep=existing | raw)
        out[slug] = {"prebuilt_geojson_layers": len(existing),
                     "raw_layers": len(raw),
                     "pruned_layers": pruned}
        print(f"  total       : {len(existing) + len(raw)} layers ingested"
              f"{f', {pruned} pruned' if pruned else ''}")
    return out


if __name__ == "__main__":
    # Make sure backend/.env is loaded even when called directly (not via
    # uvicorn / main.py).
    try:
        from dotenv import load_dotenv
        load_dotenv(C.BACKEND_DIR / ".env")
    except ImportError:
        pass

    # Allow --all to ingest every public dataset; otherwise just the active one.
    extra_all = "--all" in sys.argv
    if extra_all:
        sys.argv = [a for a in sys.argv if a != "--all"]

    C.parse_dataset_cli()
    if extra_all:
        slugs = [s for s, d in C.DATASETS.items() if d.public]
    else:
        slugs = None
    summary = build(slugs=slugs)

    total_layers = sum(v["prebuilt_geojson_layers"] + v["raw_layers"]
                       for v in summary.values())
    print(f"\nDone. {total_layers} layer(s) ingested across {len(summary)} dataset(s).")
    print("Verify with:")
    print("  GET /api/db/health")
    print("  GET /api/db/datasets")
    for slug in summary:
        print(f"  GET /api/db/datasets/{slug}/layers")
