"""Extract georeferenced vector layers from the topographic-survey AutoCAD DWG.

QGIS' bundled GDAL CAD driver (libopencad) decodes the AC1015 DWG corruptly —
most vertices collapse to the origin. The reliable path is DWG -> DXF via the
Open Design Alliance "ODA File Converter" (free), then GDAL's solid DXF driver.

This module does both halves:

  1. **Convert DWG -> DXF** by invoking ``ODAFileConverter.exe`` headlessly on a
     staged input folder (skipped if a newer DXF already exists).
  2. **Extract layer groups** with ``ogr2ogr`` filtering by the DXF ``Layer``
     attribute, reprojecting EPSG:32643 (UTM 43N) -> EPSG:4326, writing one
     GeoJSON file per group into ``data/raichur/vectors/``:

       * ``buildings.geojson``  -- ``Hatch`` polygons (904 building footprints)
       * ``building_outlines.geojson`` -- all ``Building XXX`` linestrings
       * ``aoi.geojson``        -- ``Boundary (AOI)`` linestring
       * ``roads.geojson``      -- road centerlines + paved/dirt roads + paths
       * ``infrastructure.geojson`` -- walls, ditches, steps, roof extensions

Run: ``python -m raichur.build_dxf_vectors``
"""
from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
import time
from pathlib import Path

from raichur import config as C

# --- ODA File Converter discovery -----------------------------------------
def _find_oda() -> Path | None:
    for root in (Path("C:/Program Files/ODA"), Path("C:/Program Files (x86)/ODA")):
        if not root.exists():
            continue
        for exe in root.rglob("ODAFileConverter.exe"):
            return exe
    return None


# --- DWG -> DXF (one-shot, headless) --------------------------------------
# The DWG path comes from the active Dataset; resolved lazily inside build()
# so switching datasets between runs picks up the right file.
def _dwg_master() -> Path | None:
    """The active dataset's cadastral DWG, or None if not bundled."""
    return C.DXF_DWG


def _dxf_paths() -> tuple[Path, Path, Path]:
    """(stage_in, stage_out, master.dxf) for the ACTIVE dataset."""
    base = C.DATA_DIR
    return base / "_dwg_in", base / "_dxf_out", base / "_dxf_out" / "master.dxf"


def convert_dwg_to_dxf() -> Path:
    """Run ODAFileConverter to produce ``master.dxf`` from the master DWG.

    Idempotent: if ``master.dxf`` exists and is newer than the source DWG,
    returns the existing path without re-running.
    """
    dwg_master = _dwg_master()
    if not dwg_master or not dwg_master.exists():
        sys.exit("ERROR: this dataset has no cadastral DWG configured "
                 "(C.DXF_DWG is None). Skip this step or pick a dataset "
                 "with a DWG.")
    stage_in, stage_out, dxf_file = _dxf_paths()
    if dxf_file.exists() and dxf_file.stat().st_mtime >= dwg_master.stat().st_mtime:
        print(f"DXF already up-to-date: {dxf_file} "
              f"({dxf_file.stat().st_size:,} bytes)")
        return dxf_file

    oda = _find_oda()
    if not oda:
        sys.exit("ERROR: ODAFileConverter.exe not found. Install via "
                 "`winget install ODA.ODAFileConverter`.")

    for d in (stage_in, stage_out):
        if d.exists():
            shutil.rmtree(d)
        d.mkdir(parents=True)
    shutil.copy2(dwg_master, stage_in / "master.dwg")

    # CLI: ODAFileConverter In Out OutVer OutType Recurse Audit Filter
    print(f"Converting {dwg_master.name} -> DXF (ACAD2018) ...")
    proc = subprocess.Popen(
        [str(oda), str(stage_in), str(stage_out),
         "ACAD2018", "DXF", "0", "1", "*.DWG"])

    # ODAFileConverter is a Qt GUI app; it processes the folder then leaves a
    # results dialog open. Watch for the output file to settle, then kill it.
    deadline = time.time() + 240
    last_size = -1
    stable = 0
    while time.time() < deadline:
        if dxf_file.exists():
            size = dxf_file.stat().st_size
            if size > 0 and size == last_size:
                stable += 1
                if stable >= 2:                 # ~6 s of no growth -> done
                    break
            else:
                stable = 0
            last_size = size
        time.sleep(3)
    proc.terminate()
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        proc.kill()

    if not dxf_file.exists() or dxf_file.stat().st_size == 0:
        sys.exit("ERROR: ODA conversion produced no DXF.")
    print(f"  DXF ready: {dxf_file} ({dxf_file.stat().st_size:,} bytes)")
    return dxf_file


# --- Layer-group extraction ------------------------------------------------
# (file_stem, list-of-DXF-Layer-names, optional geometry-type override)
GROUPS = [
    # The 'Hatch' layer carries the actual filled building-footprint polygons
    # (904 of them). The 'Building XXX' line layers are open outlines.
    ("buildings",            ["Hatch"]),
    ("building_outlines",    ["Building RCC", "Building Shed", "Building Tiled",
                              "Building Under Cons", "Building Ruin",
                              "Temporary Shed", "Roof Extension"]),
    ("aoi",                  ["Boundary (AOI)"]),
    ("roads",                ["Road Centerline", "Asphalt Road",
                              "Concrete Road", "Dirt Road", "Path"]),
    ("infrastructure",       ["Wall", "Steps", "Ditch Open", "Ditch Close"]),
]


def _ogr2ogr() -> Path:
    bin_ = C.find_gdal_bin()
    if not bin_:
        sys.exit("ERROR: QGIS-bundled ogr2ogr not found.")
    return bin_ / "ogr2ogr.exe"


def _sql_in(layers: list[str]) -> str:
    # OGRSQL: geometry is implicit; naming it as a field errors out. Selecting
    # only Layer keeps a single useful property (the DXF source layer) on each
    # output feature.
    quoted = ",".join("'" + n.replace("'", "''") + "'" for n in layers)
    return f"SELECT Layer FROM entities WHERE Layer IN ({quoted})"


# Indira Nagara AOI in EPSG:4326, with a generous 0.01 degree (~1 km) buffer.
# A few Hatch polygons in the DXF have a stray vertex at junk coordinates;
# the centroid-in-AOI check drops them without touching the real footprints.
_AOI_BBOX = (76.760, 16.990, 76.776, 17.015)  # (minLon, minLat, maxLon, maxLat)


def _centroid(coords) -> tuple[float, float]:
    xs: list[float] = []
    ys: list[float] = []

    def walk(c) -> None:
        if c is None:
            return
        if isinstance(c, (list, tuple)) and c and isinstance(c[0], (int, float)):
            xs.append(c[0])
            ys.append(c[1])
        elif isinstance(c, (list, tuple)):
            for x in c:
                walk(x)

    walk(coords)
    if not xs:
        return (0.0, 0.0)
    return (sum(xs) / len(xs), sum(ys) / len(ys))


def _drop_aoi_outliers(geojson_path: Path) -> int:
    fc = json.loads(geojson_path.read_text(encoding="utf-8"))
    minLon, minLat, maxLon, maxLat = _AOI_BBOX
    kept: list = []
    dropped = 0
    for f in fc.get("features", []):
        g = f.get("geometry")
        if not g:
            dropped += 1
            continue
        cx, cy = _centroid(g.get("coordinates"))
        if minLon <= cx <= maxLon and minLat <= cy <= maxLat:
            kept.append(f)
        else:
            dropped += 1
    fc["features"] = kept
    geojson_path.write_text(json.dumps(fc, ensure_ascii=False),
                            encoding="utf-8")
    return dropped


def _strip_pii(geojson_path: Path) -> int:
    """Drop any PII fields from feature properties. The topo DXF has none,
    but enforce the project policy defensively."""
    if not geojson_path.exists():
        return 0
    fc = json.loads(geojson_path.read_text(encoding="utf-8"))
    pii_prefixes = tuple(p.lower() for p in C.PII_FIELD_PREFIXES)
    dropped = 0
    for f in fc.get("features", []):
        props = f.get("properties") or {}
        for k in list(props):
            if any(k.lower().startswith(p) for p in pii_prefixes):
                props.pop(k); dropped += 1
        f["properties"] = props
    geojson_path.write_text(json.dumps(fc, ensure_ascii=False),
                            encoding="utf-8")
    return dropped


def extract_groups(dxf: Path) -> dict[str, int]:
    """Run ogr2ogr once per group; return ``{file_stem: feature_count}``."""
    C.VECTOR_DIR.mkdir(parents=True, exist_ok=True)
    o2o = _ogr2ogr()
    env = {**__import__("os").environ, **{k: str(v)
           for k, v in C.gdal_env().items()}}

    results: dict[str, int] = {}
    for stem, layers in GROUPS:
        out = C.VECTOR_DIR / f"{stem}.geojson"
        if out.exists():
            out.unlink()
        sql = _sql_in(layers)
        cmd = [str(o2o), "-f", "GeoJSON",
               "-s_srs", "EPSG:32643", "-t_srs", "EPSG:4326",
               "-dialect", "OGRSQL", "-sql", sql,
               "-lco", "RFC7946=YES",
               str(out), str(dxf)]
        print(f"  extracting {stem:<22} ({len(layers)} layer(s))")
        r = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if r.returncode != 0:
            print(f"    ! ogr2ogr exit {r.returncode}: "
                  f"{(r.stderr or '').splitlines()[-1][:200]}")
            continue
        if out.exists():
            dropped = _drop_aoi_outliers(out)
            fc = json.loads(out.read_text(encoding="utf-8"))
            n = len(fc.get("features", []))
            results[stem] = n
            stripped = _strip_pii(out)
            extras = []
            if dropped:
                extras.append(f"dropped {dropped} outliers")
            if stripped:
                extras.append(f"PII fields stripped: {stripped}")
            tag = "  (" + ", ".join(extras) + ")" if extras else ""
            print(f"    {n:>5} features -> {out.name}{tag}")
    return results


# --- Refinement passes (run after raw extraction) -------------------------
# Two DXF text layers carry semantic info we want on the building footprints:
#   * ``Building ID``   -- a 1..N integer label per building (POINT + Text)
#   * ``Building Area`` -- the footprint area in m^2 as text (POINT + Text)
# These are point-in-polygon-joined onto the ``Hatch`` polygons so each
# building footprint gets ``name`` (building number) and ``area_m2``.

_TEXT_LAYERS = ("Building ID", "Building Area")

# POI layers -> single ``pois.geojson`` with one Point per source feature
# (using the geometry centroid for line/multilinestring/geometrycollection
# entities). ``type`` carries the source-layer label.
_POI_LAYERS = ("Tree", "Light Pole", "Manhole", "Well", "Water Tank",
               "School", "Temple", "Landmark", "GCP")

# When a group's features come from multiple DXF layers, rename the raw
# ``Layer`` property to something semantic instead of dropping it.
_LAYER_PROP_RENAME: dict[str, str] = {
    "roads":             "surface",
    "infrastructure":    "kind",
    "building_outlines": "type",
}


def _point_in_polygon(px: float, py: float, ring) -> bool:
    """Ray-casting test on a single ring (a list of [x, y, ...] vertices)."""
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if ((yi > py) != (yj > py)) and \
           (px < (xj - xi) * (py - yi) / (yj - yi + 1e-30) + xi):
            inside = not inside
        j = i
    return inside


def _polygon_contains(geom: dict, px: float, py: float) -> bool:
    if not geom:
        return False
    t = geom["type"]
    if t == "Polygon":
        rings = geom["coordinates"]
        if not rings:
            return False
        if not _point_in_polygon(px, py, rings[0]):
            return False
        for hole in rings[1:]:
            if _point_in_polygon(px, py, hole):
                return False
        return True
    if t == "MultiPolygon":
        for poly in geom["coordinates"]:
            if poly and _point_in_polygon(px, py, poly[0]):
                if not any(_point_in_polygon(px, py, h) for h in poly[1:]):
                    return True
        return False
    return False


def _bbox(geom: dict) -> tuple[float, float, float, float]:
    xs: list[float] = []
    ys: list[float] = []

    def walk(c) -> None:
        if c and isinstance(c[0], (int, float)):
            xs.append(c[0]); ys.append(c[1])
        else:
            for x in c:
                walk(x)

    walk(geom.get("coordinates"))
    if not xs:
        return (0.0, 0.0, 0.0, 0.0)
    return (min(xs), min(ys), max(xs), max(ys))


def _extract_text_points(dxf: Path) -> Path:
    """Pull ``Building ID`` and ``Building Area`` points (with their Text) to
    a temporary GeoJSON, reprojected to EPSG:4326."""
    o2o = _ogr2ogr()
    env = {**__import__("os").environ,
           **{k: str(v) for k, v in C.gdal_env().items()}}
    out = C.VECTOR_DIR / "_text_pts.geojson"
    if out.exists():
        out.unlink()
    quoted = ",".join("'" + n + "'" for n in _TEXT_LAYERS)
    sql = (f"SELECT Layer, Text FROM entities "
           f"WHERE Layer IN ({quoted}) AND Text IS NOT NULL")
    cmd = [str(o2o), "-f", "GeoJSON",
           "-s_srs", "EPSG:32643", "-t_srs", "EPSG:4326",
           "-dialect", "OGRSQL", "-sql", sql,
           "-lco", "RFC7946=YES",
           str(out), str(dxf)]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if r.returncode != 0:
        print(f"    ! text extract failed: "
              f"{(r.stderr or '').splitlines()[-1][:200]}")
    return out


def _promote_outlines_to_polygons() -> int:
    """The 866 ``Building XXX`` features are LINESTRINGs, but many are CLOSED
    polylines (first == last vertex) representing buildings whose footprint
    isn't filled in the ``Hatch`` layer. Promote each closed one to a Polygon
    and merge into ``buildings.geojson`` — skipping any whose centroid sits
    within 4 m of an existing Hatch polygon (avoid double-counting buildings
    that have both a Hatch fill and a Building XXX outline).

    Result: ``buildings.geojson`` covers the full set of survey buildings, not
    just the Hatch-filled subset, so every Building ID has a polygon to land
    on during the subsequent spatial-join enrichment.
    """
    op = C.VECTOR_DIR / "building_outlines.geojson"
    bp = C.VECTOR_DIR / "buildings.geojson"
    if not (op.exists() and bp.exists()):
        return 0

    o_fc = json.loads(op.read_text(encoding="utf-8"))
    b_fc = json.loads(bp.read_text(encoding="utf-8"))

    existing_centroids: list[tuple[float, float]] = []
    for f in b_fc.get("features", []):
        if not f.get("geometry"):
            continue
        bb = _bbox(f["geometry"])
        existing_centroids.append(((bb[0] + bb[2]) / 2,
                                   (bb[1] + bb[3]) / 2))

    R_DEG = 4.0 / 111320.0      # 4 m -> degrees (planar approx at this lat)
    R_DEG_SQ = R_DEG * R_DEG
    added = 0
    for f in o_fc.get("features", []):
        g = f.get("geometry")
        if not g or g.get("type") != "LineString":
            continue
        coords = g.get("coordinates") or []
        if len(coords) < 4:
            continue
        first, last = coords[0], coords[-1]
        # closed-ring tolerance: 0.1 m == ~9e-7 deg
        if abs(first[0] - last[0]) > 9e-7 or abs(first[1] - last[1]) > 9e-7:
            continue
        cx, cy = _centroid(coords)
        too_close = False
        for ex, ey in existing_centroids:
            dx = ex - cx
            dy = ey - cy
            if dx * dx + dy * dy < R_DEG_SQ:
                too_close = True
                break
        if too_close:
            continue

        new_props = dict(f.get("properties") or {})
        # outline came through with `type` (semantic rename runs later, so the
        # raw `Layer` may still be present too — drop it).
        if "Layer" in new_props:
            new_props["type"] = new_props.pop("Layer")
        new_props.setdefault("source", "outline")
        b_fc["features"].append({
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [coords]},
            "properties": new_props,
        })
        existing_centroids.append((cx, cy))
        added += 1

    # Mark the original Hatch polygons so the info card can tell them apart.
    for f in b_fc["features"]:
        if "source" not in (f.get("properties") or {}):
            f.setdefault("properties", {})["source"] = "hatch"

    bp.write_text(json.dumps(b_fc, ensure_ascii=False), encoding="utf-8")
    return added


def _build_label_orphans(assigned_names: set[str]) -> int:
    """Any Building ID text point whose label couldn't be attached to a
    polygon (within the 8 m radius) becomes its own Point feature in
    ``building_labels.geojson`` so every building number from the DXF still
    appears on the map as a floating text label."""
    tpath = C.VECTOR_DIR / "_text_pts.geojson"
    if not tpath.exists():
        return 0
    out = C.VECTOR_DIR / "building_labels.geojson"
    minLon, minLat, maxLon, maxLat = _AOI_BBOX
    fc = json.loads(tpath.read_text(encoding="utf-8"))
    points = []
    for f in fc.get("features", []):
        props = f.get("properties") or {}
        if props.get("Layer") != "Building ID":
            continue
        name = (props.get("Text") or "").strip()
        if not name or name.lower() in ("000", "0") or name in assigned_names:
            continue
        g = f.get("geometry")
        if not g or g.get("type") != "Point":
            continue
        x, y = g["coordinates"][0], g["coordinates"][1]
        if not (minLon <= x <= maxLon and minLat <= y <= maxLat):
            continue
        points.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [x, y]},
            "properties": {"name": name},
        })
    out.write_text(json.dumps(
        {"type": "FeatureCollection", "features": points},
        ensure_ascii=False), encoding="utf-8")
    return len(points)


def _enrich_buildings() -> tuple[int, int, set[str]]:
    """Spatial-join Building ID + Building Area text points onto the building
    footprint polygons. Returns ``(named_count, area_tagged_count,
    assigned_names)`` — the third element lets the caller compute orphans."""
    bpath = C.VECTOR_DIR / "buildings.geojson"
    tpath = C.VECTOR_DIR / "_text_pts.geojson"
    if not (bpath.exists() and tpath.exists()):
        return (0, 0, set())

    bfc = json.loads(bpath.read_text(encoding="utf-8"))
    tfc = json.loads(tpath.read_text(encoding="utf-8"))

    ids: list[tuple[float, float, str]] = []
    areas: list[tuple[float, float, float]] = []
    for f in tfc.get("features", []):
        g = f.get("geometry")
        if not g or g.get("type") != "Point":
            continue
        x, y = g["coordinates"][0], g["coordinates"][1]
        props = f.get("properties") or {}
        layer = props.get("Layer")
        txt = (props.get("Text") or "").strip()
        if not txt or txt.lower() in ("000", "0"):
            continue
        if layer == "Building ID":
            ids.append((x, y, txt))
        elif layer == "Building Area":
            try:
                areas.append((x, y, float(txt)))
            except ValueError:
                pass

    # Pre-compute polygon bboxes + bbox-centroids for fast lookup. AutoCAD
    # text-anchor points often sit near but not inside the building polygon
    # (anchor = baseline corner, not centroid), so a strict contains-test only
    # hits ~4 % of labels. Strategy: try contains first; if no hit, fall back
    # to the polygon whose bbox-centroid is nearest within ~8 m (planar approx
    # in EPSG:4326 degrees: 8 m ≈ 8/111320 ≈ 7.2e-5 deg).
    poly_bbox = [_bbox(f["geometry"]) if f.get("geometry") else None
                 for f in bfc["features"]]
    poly_centroid = [
        ((bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2) if bb else None
        for bb in poly_bbox
    ]
    R_DEG = 8.0 / 111320.0
    R_DEG_SQ = R_DEG * R_DEG

    assigned_names: set[str] = set()

    def _assign(label: str, items: list[tuple[float, float, object]]) -> int:
        hits = 0
        for (x, y, value) in items:
            # 1) contains
            chosen = -1
            for i, bb in enumerate(poly_bbox):
                if not bb:
                    continue
                if bb[0] <= x <= bb[2] and bb[1] <= y <= bb[3] and \
                   _polygon_contains(bfc["features"][i]["geometry"], x, y):
                    chosen = i
                    break
            # 2) nearest centroid within R
            if chosen < 0:
                best = R_DEG_SQ * 1.000001
                for i, c in enumerate(poly_centroid):
                    if c is None:
                        continue
                    dx = c[0] - x; dy = c[1] - y
                    d2 = dx * dx + dy * dy
                    if d2 < best:
                        best = d2
                        chosen = i
            if chosen >= 0:
                props = bfc["features"][chosen].setdefault("properties", {})
                if label not in props:
                    props[label] = value
                    hits += 1
                    if label == "name":
                        assigned_names.add(str(value))
        return hits

    named = _assign("name", ids)
    tagged = _assign("area_m2", areas)

    bpath.write_text(json.dumps(bfc, ensure_ascii=False), encoding="utf-8")
    # NOTE: do NOT unlink _text_pts.geojson here — _build_label_orphans
    # reads it after this pass. The caller deletes it at the end of refine().
    return (named, tagged, assigned_names)


def _build_pois(dxf: Path) -> int:
    """One ``pois.geojson`` with a Point per source feature (centroid for
    non-point geometries), each tagged with ``type`` = source DXF layer."""
    o2o = _ogr2ogr()
    env = {**__import__("os").environ,
           **{k: str(v) for k, v in C.gdal_env().items()}}
    tmp = C.VECTOR_DIR / "_pois_raw.geojson"
    out = C.VECTOR_DIR / "pois.geojson"
    if tmp.exists():
        tmp.unlink()
    quoted = ",".join("'" + n + "'" for n in _POI_LAYERS)
    sql = f"SELECT Layer FROM entities WHERE Layer IN ({quoted})"
    # NOTE: NO ``-lco RFC7946=YES`` here — RFC 7946 forbids GeometryCollection
    # in Feature geometries, so the 51 Light Pole block-references (which are
    # ``GEOMETRYCOLLECTION Z`` in the DXF) would silently get dropped. The
    # default GDAL GeoJSON output keeps them, and ``_centroid`` walks the
    # nested geometry to extract a single anchor point.
    cmd = [str(o2o), "-f", "GeoJSON",
           "-s_srs", "EPSG:32643", "-t_srs", "EPSG:4326",
           "-dialect", "OGRSQL", "-sql", sql,
           str(tmp), str(dxf)]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if r.returncode != 0 or not tmp.exists():
        print(f"    ! pois extract failed")
        return 0

    fc = json.loads(tmp.read_text(encoding="utf-8"))
    minLon, minLat, maxLon, maxLat = _AOI_BBOX

    def _any_centroid(g: dict) -> tuple[float, float] | None:
        if not g:
            return None
        if g["type"] == "GeometryCollection":
            xs: list[float] = []
            ys: list[float] = []
            for child in g.get("geometries", []) or []:
                cc = _any_centroid(child)
                if cc:
                    xs.append(cc[0]); ys.append(cc[1])
            if not xs:
                return None
            return (sum(xs) / len(xs), sum(ys) / len(ys))
        return _centroid(g.get("coordinates"))

    points = []
    for f in fc.get("features", []):
        cc = _any_centroid(f.get("geometry"))
        if cc is None:
            continue
        cx, cy = cc
        if not (minLon <= cx <= maxLon and minLat <= cy <= maxLat):
            continue
        layer = (f.get("properties") or {}).get("Layer", "")
        points.append({
            "type": "Feature",
            "geometry": {"type": "Point", "coordinates": [cx, cy]},
            "properties": {"type": layer},
        })
    out.write_text(json.dumps(
        {"type": "FeatureCollection", "features": points},
        ensure_ascii=False), encoding="utf-8")
    try:
        tmp.unlink()
    except OSError:
        pass
    return len(points)


def _rename_layer_prop() -> None:
    """For groups that come from multiple DXF layers, rename the raw
    ``Layer`` feature property to a semantic key (``surface`` / ``kind`` /
    ``type``) so the viewer's info card reads sensibly."""
    for stem, new_key in _LAYER_PROP_RENAME.items():
        p = C.VECTOR_DIR / f"{stem}.geojson"
        if not p.exists():
            continue
        fc = json.loads(p.read_text(encoding="utf-8"))
        for f in fc.get("features", []):
            props = f.get("properties") or {}
            if "Layer" in props:
                props[new_key] = props.pop("Layer")
            f["properties"] = props
        p.write_text(json.dumps(fc, ensure_ascii=False), encoding="utf-8")


def _outer_ring(geom: dict) -> list | None:
    """Return the outer ring of the (largest, for MultiPolygon) polygon."""
    if not geom:
        return None
    t = geom["type"]
    if t == "Polygon":
        return geom["coordinates"][0] if geom["coordinates"] else None
    if t == "MultiPolygon":
        biggest = None
        best_area = -1.0
        for poly in geom["coordinates"]:
            if not poly:
                continue
            ring = poly[0]
            xs = [p[0] for p in ring]
            ys = [p[1] for p in ring]
            a = (max(xs) - min(xs)) * (max(ys) - min(ys))  # bbox area heuristic
            if a > best_area:
                best_area = a
                biggest = ring
        return biggest
    return None


def _mabr_length_width_m(ring: list) -> tuple[float, float]:
    """Minimum-area bounding rectangle (length, width) in METRES for a lon/lat
    ring. Projects to a local equirectangular tangent plane (good to <0.1 %
    over ~1 km) and rotates through each edge direction to find the smallest
    enclosing rectangle. length = the longer side, width = the shorter."""
    if not ring or len(ring) < 3:
        return (0.0, 0.0)
    lat0 = sum(p[1] for p in ring) / len(ring)
    lon0 = sum(p[0] for p in ring) / len(ring)
    cos_lat = math.cos(math.radians(lat0))
    pts = [((p[0] - lon0) * 111320.0 * cos_lat,
            (p[1] - lat0) * 111320.0) for p in ring]

    best_area = None
    best_w = best_h = 0.0
    n = len(pts)
    for i in range(n):
        j = (i + 1) % n
        dx = pts[j][0] - pts[i][0]
        dy = pts[j][1] - pts[i][1]
        edge_len = math.hypot(dx, dy)
        if edge_len < 1e-9:
            continue
        ux = dx / edge_len
        uy = dy / edge_len
        xs: list[float] = []
        ys: list[float] = []
        for (px, py) in pts:
            xs.append(px * ux + py * uy)         # rotated X (along edge)
            ys.append(-px * uy + py * ux)        # rotated Y (perpendicular)
        w = max(xs) - min(xs)
        h = max(ys) - min(ys)
        a = w * h
        if best_area is None or a < best_area:
            best_area = a
            best_w, best_h = w, h
    if best_area is None:
        return (0.0, 0.0)
    return (max(best_w, best_h), min(best_w, best_h))


def _compute_dimensions() -> int:
    """Add ``length_m`` + ``width_m`` to every building polygon, computed from
    the minimum-area bounding rectangle of its outer ring."""
    bp = C.VECTOR_DIR / "buildings.geojson"
    if not bp.exists():
        return 0
    fc = json.loads(bp.read_text(encoding="utf-8"))
    n = 0
    for f in fc.get("features", []):
        ring = _outer_ring(f.get("geometry"))
        if not ring:
            continue
        L, W = _mabr_length_width_m(ring)
        if L > 0:
            f.setdefault("properties", {})["length_m"] = round(L, 2)
            f["properties"]["width_m"] = round(W, 2)
            n += 1
    bp.write_text(json.dumps(fc, ensure_ascii=False), encoding="utf-8")
    return n


# Placeholder tax-status distribution. PLACEHOLDER means: the drone-survey
# DXF carries no tax-paid information. Real data would come from a municipal
# property-tax register. To demo the visualisation, each building's status is
# derived deterministically from its `type` and `name` so the same building
# always gets the same status across runs. When real data arrives, replace
# this pass with a CSV-join (building_no -> tax_status).
_TAX_PCT_PAID = {
    "Building RCC":         70,
    "Building Tiled":       60,
    "Building Shed":        30,
    "Temporary Shed":       20,
    "Roof Extension":       50,
    "Building Under Cons":   0,    # 0 paid -> falls into "pending"
}


def _det_pct(name: str) -> int:
    import hashlib
    return int(hashlib.md5(name.encode("utf-8")).hexdigest()[:8], 16) % 100


def _placeholder_tax_status(btype: str, name: str | None) -> str:
    if btype == "Building Ruin":
        return "exempt"
    if btype == "Building Under Cons":
        return "pending"
    if not name or not btype:
        return "unknown"
    pct = _TAX_PCT_PAID.get(btype)
    if pct is None:
        return "unknown"
    return "paid" if _det_pct(name) < pct else "unpaid"


def _add_tax_status() -> dict[str, int]:
    """Tag every building with a PLACEHOLDER tax_status. Returns the
    per-status counts so the caller can print a summary."""
    bp = C.VECTOR_DIR / "buildings.geojson"
    if not bp.exists():
        return {}
    fc = json.loads(bp.read_text(encoding="utf-8"))
    counts: dict[str, int] = {}
    for f in fc.get("features", []):
        props = f.setdefault("properties", {})
        s = _placeholder_tax_status(
            props.get("type", ""),
            str(props["name"]) if "name" in props else None,
        )
        props["tax_status"] = s
        props.setdefault("tax_status_source", "placeholder")  # honest provenance
        counts[s] = counts.get(s, 0) + 1
    bp.write_text(json.dumps(fc, ensure_ascii=False), encoding="utf-8")
    return counts


def _tag_hatch_types_from_outlines() -> int:
    """The `Hatch` polygons are visually the building fills but carry no
    building TYPE on their own — type lives on the matching `Building XXX`
    outline polyline. For each Hatch polygon, find the nearest Building XXX
    outline whose centroid is within 6 m and copy its source layer as `type`
    (so colour-coding has data for the 867 Hatch polygons, not only the 88
    promoted-outline ones).
    """
    bp = C.VECTOR_DIR / "buildings.geojson"
    op = C.VECTOR_DIR / "building_outlines.geojson"
    if not (bp.exists() and op.exists()):
        return 0
    b_fc = json.loads(bp.read_text(encoding="utf-8"))
    o_fc = json.loads(op.read_text(encoding="utf-8"))

    # Outlines split into MAIN building types and SECONDARY ("Roof Extension"
    # is an auxiliary annotation drawn around buildings — it'd otherwise win
    # the nearest-neighbour search and obscure the real building type below).
    MAIN = {"Building RCC", "Building Shed", "Building Tiled",
            "Building Under Cons", "Building Ruin", "Temporary Shed"}
    main_pts: list[tuple[float, float, str]] = []
    secondary_pts: list[tuple[float, float, str]] = []
    for f in o_fc.get("features", []):
        g = f.get("geometry")
        if not g:
            continue
        cx, cy = _centroid(g.get("coordinates"))
        if cx == 0.0 and cy == 0.0:
            continue
        # The rename pass renames Layer -> type, but this pass runs BEFORE
        # it, so accept either key.
        props = f.get("properties") or {}
        layer = props.get("type") or props.get("Layer") or ""
        (main_pts if layer in MAIN else secondary_pts).append((cx, cy, layer))

    R_DEG = 6.0 / 111320.0
    R_DEG_SQ = R_DEG * R_DEG

    def _nearest(cx: float, cy: float,
                 pts: list[tuple[float, float, str]]) -> str:
        best = R_DEG_SQ * 1.000001
        best_type = ""
        for (ox, oy, ot) in pts:
            dx = ox - cx
            dy = oy - cy
            d2 = dx * dx + dy * dy
            if d2 < best:
                best = d2
                best_type = ot
        return best_type

    tagged = 0
    for f in b_fc.get("features", []):
        props = f.setdefault("properties", {})
        if props.get("type"):                  # already tagged (promoted outline)
            continue
        g = f.get("geometry")
        if not g:
            continue
        bb = _bbox(g)
        cx, cy = (bb[0] + bb[2]) / 2, (bb[1] + bb[3]) / 2
        # main building types win; only fall back to secondary if nothing found
        best_type = _nearest(cx, cy, main_pts)
        if not best_type:
            best_type = _nearest(cx, cy, secondary_pts)
        if best_type:
            props["type"] = best_type
            tagged += 1

    bp.write_text(json.dumps(b_fc, ensure_ascii=False), encoding="utf-8")
    return tagged


def refine(dxf: Path) -> dict[str, int]:
    """Run the post-extraction refinement passes."""
    print("\nRefining…")
    promoted = _promote_outlines_to_polygons()
    print(f"  promoted outlines       : {promoted} closed polylines -> polygons")
    _extract_text_points(dxf)
    named, tagged, assigned = _enrich_buildings()
    print(f"  buildings enriched      : {named} named, {tagged} with area_m2")
    orphans = _build_label_orphans(assigned)
    print(f"  building_labels         : {orphans} orphan IDs -> building_labels.geojson")
    typed = _tag_hatch_types_from_outlines()
    print(f"  Hatch polygons typed    : {typed} from nearest outline")
    dims = _compute_dimensions()
    print(f"  dimensions (length/width): {dims} polygons measured via MABR")
    tax_counts = _add_tax_status()
    print(f"  tax_status [PLACEHOLDER]: {tax_counts}")
    npoi = _build_pois(dxf)
    print(f"  pois                    : {npoi} -> pois.geojson")
    _rename_layer_prop()
    print(f"  renamed Layer property   : roads.surface, infrastructure.kind, "
          f"building_outlines.type")
    # Final cleanup of the shared temp file used by enrich + label-orphans.
    tpath = C.VECTOR_DIR / "_text_pts.geojson"
    try:
        tpath.unlink()
    except OSError:
        pass
    return {"promoted_outlines": promoted, "buildings_named": named,
            "buildings_area": tagged, "label_orphans": orphans, "pois": npoi}


def build() -> dict[str, int]:
    dxf = convert_dwg_to_dxf()
    out = extract_groups(dxf)
    refine(dxf)
    return out


if __name__ == "__main__":
    C.parse_dataset_cli()
    counts = build()
    print("\nDone. Vector outputs:")
    for stem, n in counts.items():
        print(f"  {stem:<22} {n:>5} features")
