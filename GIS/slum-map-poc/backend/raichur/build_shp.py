"""Build the canonical viewer GeoJSON layers from this delivery's shapefiles.

The `indiranagara_new` delivery does NOT ship a slum-level KMZ -- the only
KMZ in Boundaries/ is Karnataka *state* (centred at lat 15, ~200 km from
the actual slum at lat 17), and pulling it as the boundary would mis-frame
the viewer and let the building polygons drift away from the survey area.

Instead, the survey boundary + building footprints come from shapefiles:

  Shapefile-*/Shapefile/Boundary.shp     -> vectors/boundary.geojson
  Shapefile-*/Shapefile/Polygon.shp      -> vectors/buildings.geojson

Both go through:
  1. ogr2ogr  EPSG:32643 -> EPSG:4326   (UTM 43N to WGS84 for the web)
  2. ST_Force2D  (drop the Z=0 dimension the shapefiles carry)
  3. PII strip  (Aadhar / Mobile / DOB / Beneficiary_Name / ...)

Output paths use the same names the existing build_manifest._VECTOR_CATALOG
already knows (boundary, buildings), so the viewer picks them up with no
manifest changes.

After this runs, the building polygons are spatially aligned with the slum
boundary because they both originate from the SAME survey CRS pass -- no
reprojection drift between them.

Run:  python -m raichur.build_shp --dataset indiranagara_new
"""
from __future__ import annotations

import json
import math
import subprocess
import sys

from raichur import config as C


# --- Shapefile-to-ortho alignment offset ---------------------------------
# Surveyor shapefiles often sit a few metres off the drone-orthophoto even
# when both claim EPSG:32643 -- different GPS units / acquisition sessions
# bake in a systematic offset. We translate every shapefile-derived layer
# by the dataset's `vector_offset_m = (dx_east, dy_north)` in metres,
# applied AFTER ogr2ogr reprojected to EPSG:4326.
#
# At ~17 deg N, the small-offset (< ~50 m) conversion to degrees is
# accurate to better than 1 cm without invoking pyproj:
#     deg_lon_per_m = 1 / (111_320 * cos(lat))
#     deg_lat_per_m = 1 / 110_574
# We use the dataset bbox centre's latitude so the same scale is used
# for every feature in the layer (consistent translation).

def _translate_fc(fc: dict, dx_m: float, dy_m: float, ref_lat: float) -> int:
    """Translate every coordinate in the FeatureCollection in place by
    (dx_m east, dy_m north) metres. Returns the vertex count touched.

    ``ref_lat`` is the latitude used to scale eastings -> degrees of
    longitude (cos(lat) shrinks the degree at higher latitudes).
    Operates in EPSG:4326 lon/lat space.
    """
    if dx_m == 0.0 and dy_m == 0.0:
        return 0
    dlon = dx_m / (111_320.0 * max(math.cos(math.radians(ref_lat)), 1e-9))
    dlat = dy_m / 110_574.0
    n = 0

    def walk(c):
        nonlocal n
        if isinstance(c, list) and c:
            if isinstance(c[0], (int, float)) and len(c) >= 2:
                c[0] += dlon
                c[1] += dlat
                n += 1
            else:
                for x in c:
                    walk(x)

    for f in fc.get("features", []) or []:
        g = f.get("geometry")
        if isinstance(g, dict):
            walk(g.get("coordinates"))
    return n


def _apply_offset(fc: dict, label: str) -> None:
    """Apply the active dataset's ``vector_offset_m`` to ``fc`` in place,
    using the layer's own bbox-centre latitude as the cos(lat) reference.
    No-op when the offset is (0, 0). Logs the touched-vertex count so the
    operator can see the translation actually happened."""
    dx, dy = getattr(C.ACTIVE_DATASET, "vector_offset_m", (0.0, 0.0))
    if dx == 0.0 and dy == 0.0:
        return
    bb = _bbox(fc)
    if bb is None:
        return
    ref_lat = (bb[1] + bb[3]) / 2.0
    n = _translate_fc(fc, dx, dy, ref_lat)
    print(f"  offset      : {label} translated ({dx:+g}, {dy:+g}) m "
          f"-> {n} vertex(es)")


def _ogr2ogr_shp_to_geojson(src, out, *, clipdst=None) -> bool:
    """Convert one EPSG:32643 shapefile -> EPSG:4326 GeoJSON.

    ``clipdst`` is an optional EPSG:4326 polygon datasource (e.g. the slum
    boundary.geojson). When set, ogr2ogr clips every output feature to that
    polygon AFTER reprojection -- so lines get cut at the boundary edge and
    points outside the boundary are dropped. Used for the survey-internal
    extra layers (transport / hydrography / lines / points) so they don't
    sprawl ~1 km beyond the ortho footprint.

    Returns True on success. Stderr's last line is surfaced on failure
    so the operator can act on it (e.g. missing .prj sidecar).
    """
    if out.exists():
        out.unlink()
    cmd = [
        C.gdal_tool("ogr2ogr"),
        "-f", "GeoJSON",
        "-s_srs", f"EPSG:{C.SOURCE_EPSG}",
        "-t_srs", f"EPSG:{C.WEB_EPSG}",
        # -dim XY drops the Z=0 that shapefiles ship with. Keeps the GeoJSON
        # 2-D so downstream consumers (Cesium clamp-to-ground, PostGIS 2-D
        # geometry column) don't trip over the Z dimension.
        "-dim", "XY",
        "-lco", "RFC7946=NO",   # allow arbitrary properties + 6 decimals+
    ]
    if clipdst is not None:
        # -clipdst runs AFTER reprojection in the destination SRS, so it
        # matches the EPSG:4326 boundary.geojson directly (no UTM reproject
        # of the cutline needed). -nlt PROMOTE_TO_MULTI keeps things sane
        # when the clip splits a line into multiple pieces.
        cmd += ["-clipdst", str(clipdst), "-nlt", "PROMOTE_TO_MULTI"]
    cmd += [str(out), str(src)]
    env = C.gdal_env()
    r = subprocess.run(cmd, env=env, capture_output=True, text=True)
    if r.returncode != 0:
        tail = (r.stderr or "").strip().splitlines()
        print(f"  ! ogr2ogr {src.name}: exit {r.returncode}: "
              f"{tail[-1] if tail else ''}")
        return False
    return out.exists() and out.stat().st_size > 0


def _strip_pii(fc: dict) -> int:
    """Drop any property whose key starts with one of C.PII_FIELD_PREFIXES."""
    pii = tuple(p.lower() for p in C.PII_FIELD_PREFIXES)
    dropped = 0
    for feat in fc.get("features", []) or []:
        props = feat.get("properties") or {}
        for k in list(props):
            if any(k.lower().startswith(p) for p in pii):
                props.pop(k)
                dropped += 1
        feat["properties"] = props
    return dropped


# --- Building property harmonisation -------------------------------------
# The new Polygon.shp uses DBF 10-character-truncated field names that the
# existing viewer (which was written against the build_dxf_vectors output)
# does not understand. Rename and de-truncate so the same STY palette, the
# legend, and the info card all light up without frontend changes.

# DBF truncated value -> full type-string (must match the viewer's BTY
# palette keys verbatim).
_BUILDING_TYPE_DETRUNCATE: dict[str, str] = {
    "Building Under Con":   "Building Under Cons",
    "Building Under Cons":  "Building Under Cons",
    "Building RCC":         "Building RCC",
    "Building Shed":        "Building Shed",
    "Building Tiled":       "Building Tiled",
    "Building Ruin":        "Building Ruin",
    "Temporary Shed":       "Temporary Shed",
    "Roof Extension":       "Roof Extension",
}

# Polygon types that are NOT standalone buildings — they're sub-parts of
# buildings (the steps leading up to one, a small roof projection over a
# courtyard) or non-building survey artefacts. The shapefile carries them
# alongside real building footprints; keeping them in the buildings layer
# creates two problems in the viewer: (1) they get their own auto-label
# ("266 · 4 m²") right on top of the parent building's label, making the
# map unreadable, and (2) the typed-colour palette ends up styling steps
# as if they were independent structures.
_NON_BUILDING_TYPES: frozenset[str] = frozenset({
    "Steps",
    "Roof Extension",
    "Vacant Land",
})


def _harmonise_buildings(fc: dict) -> int:
    """Rewrite the buildings layer so its properties match the keys the
    existing viewer was already coded against (build_dxf_vectors output).

    Renames applied per-feature:
      Type_Of_Fe   -> type        (and de-truncates ``Building Under Con``)
      Building_I   -> name        (if non-null)
      ID           -> name        (fallback when Building_I is null/missing)
      Area_in_Sq   -> area_m2     (square metres, kept as float)
      Area_in__1   -> area_sqft   (square feet -- second area column)
      SHAPE_Leng   -> perimeter_m
      SHAPE_Area   -> shape_area_m2

    Also drops keys whose value is None / empty string -- the GDAL DBF
    reader emits explicit nulls for every blank cell, which clutters the
    viewer info card otherwise. Returns the number of features touched.
    """
    n = 0
    for feat in fc.get("features", []) or []:
        props = feat.get("properties") or {}
        new: dict = {}

        t_raw = props.get("Type_Of_Fe") or props.get("Type_Of_Feature")
        if t_raw:
            new["type"] = _BUILDING_TYPE_DETRUNCATE.get(t_raw, t_raw)

        name = props.get("Building_I") or props.get("Building_ID_KSDB") \
            or props.get("ID")
        if name not in (None, "", "0"):
            new["name"] = str(name)

        for src, dst in (("Area_in_Sq", "area_m2"),
                         ("Area_in__1", "area_sqft"),
                         ("SHAPE_Leng", "perimeter_m"),
                         ("SHAPE_Area", "shape_area_m2")):
            v = props.get(src)
            if v is None or v == "":
                continue
            try:
                new[dst] = float(v)
            except (TypeError, ValueError):
                new[dst] = v

        for k in ("Class", "Sub_Class", "Floor", "Landmark", "Remark"):
            v = props.get(k)
            if v not in (None, "", "None"):
                new[k.lower()] = v

        # Provenance so the viewer can tell shapefile-source rows apart.
        new["source"] = "shapefile"
        feat["properties"] = new
        n += 1
    return n


# --- Boundary property harmonisation -------------------------------------
# Boundary.shp's DBF has 10-char-truncated field names matching the
# canonical Slum-Census schema used in the legacy KMZ pipeline. Rename
# them back so the viewer info card looks the same regardless of source.
_BOUNDARY_RENAME: dict[str, str] = {
    "Area_In_Ac":  "Area_In_Acres",
    "Assembly_C":  "Assembly_Constituency",
    "Country_Na":  "Country_Name",
    "State_Name":  "State_Name",
    "District_N":  "District_Name",
    "Ward_Numbe":  "Ward_Number",
    "Notificati":  "Notification_Number",
    "Notifica_1":  "Notification_Date",
    "Survey_Num":  "Survey_Number",
    "Building_R":  "Building_RCC",
    "Building_S":  "Building_Shed",
    "Building_T":  "Building_Tiled",
    "Building_U":  "Building_Under_Cons",
    "Building_1":  "Building_Total",
    "Roof_Exten":  "Roof_Extension",
    "Temporary_":  "Temporary_Shed",
    "Water_Tank": "Water_Tank",
    "Open_Site":  "Open_Site",
    "Population": "Population",
    "Female":     "Female",
    "Male":       "Male",
    "Owner":      "Owner",
    "Stage":      "Stage",
    "Slum_Name":  "Slum_Name",
}


def _harmonise_boundary(fc: dict) -> int:
    """Rename DBF-truncated keys back to their canonical Slum-Census
    names, drop None / empty values, and tag provenance."""
    n = 0
    for feat in fc.get("features", []) or []:
        props = feat.get("properties") or {}
        new: dict = {}
        for k, v in props.items():
            if v in (None, "", "<Null>", "None"):
                continue
            new[_BOUNDARY_RENAME.get(k, k)] = v
        new["source"] = "shapefile"
        feat["properties"] = new
        n += 1
    return n


def _bbox(fc: dict) -> list[float] | None:
    """Tight [minLon, minLat, maxLon, maxLat] of every vertex in the FC.
    Used to print an alignment summary so the operator can eyeball that
    buildings sit inside the boundary."""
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


def _point_in_polygon(px, py, ring) -> bool:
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


def _polygon_contains(geom, px, py) -> bool:
    if not geom:
        return False
    t = geom.get("type")
    coords = geom.get("coordinates") or []
    if t == "Polygon":
        if not coords or not _point_in_polygon(px, py, coords[0]):
            return False
        return not any(_point_in_polygon(px, py, h) for h in coords[1:])
    if t == "MultiPolygon":
        for poly in coords:
            if poly and _point_in_polygon(px, py, poly[0]) \
                    and not any(_point_in_polygon(px, py, h) for h in poly[1:]):
                return True
    return False


def _feature_centroid(geom: dict) -> tuple[float, float] | None:
    """bbox-centroid of a Polygon / MultiPolygon GeoJSON geometry. None if
    the geometry has no vertices. Used by the boundary-clip filter."""
    if not isinstance(geom, dict):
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

    walk(geom.get("coordinates"))
    if not xs:
        return None
    return (min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0


def _filter_buildings(buildings_fc: dict, boundary_fc: dict | None) -> dict:
    """Drop two classes of features from the buildings layer in place:

      1. Sub-parts of buildings (Steps, Roof Extension) and non-building
         survey artefacts (Vacant Land) — see ``_NON_BUILDING_TYPES``.
      2. Footprints whose bbox-centroid falls OUTSIDE the boundary's
         BOUNDING BOX (envelope). Polygon.shp covers the whole taluk
         (~1300 m tall) while the surveyed slum + its ortho photo are
         one small patch — the out-of-area footprints just clutter the
         scene.

    NOTE: this used to test against the slum boundary POLYGON, but that
    drops every building visible in the orthophoto that happens to sit
    just outside the irregular slum outline — leaving rooftops in the
    photo with no overlay (looked like the buildings were misaligned).
    The boundary's bbox is essentially the ortho's footprint, so testing
    against the bbox keeps every photo-visible rooftop while still
    dropping the far-off (~1 km away) taluk-wide footprints.

    ``boundary_fc=None`` skips the clip-to-boundary pass (callers that
    haven't loaded a boundary yet).

    Returns ``{"kept": …, "dropped_type": …, "dropped_outside": …}``."""
    feats = buildings_fc.get("features", []) or []

    bbox = _bbox(boundary_fc) if boundary_fc is not None else None

    kept: list[dict] = []
    dropped_type = 0
    dropped_outside = 0
    for f in feats:
        t = (f.get("properties") or {}).get("type")
        if t in _NON_BUILDING_TYPES:
            dropped_type += 1
            continue
        if bbox is not None:
            c = _feature_centroid(f.get("geometry") or {})
            if c is None:
                dropped_outside += 1
                continue
            cx, cy = c
            if not (bbox[0] <= cx <= bbox[2] and bbox[1] <= cy <= bbox[3]):
                dropped_outside += 1
                continue
        kept.append(f)

    buildings_fc["features"] = kept
    return {
        "kept": len(kept),
        "dropped_type": dropped_type,
        "dropped_outside": dropped_outside,
    }


def _alignment_summary(boundary_fc: dict, buildings_fc: dict) -> dict:
    """How many building polygons fall inside the slum boundary?

    Reads each building's bbox-centroid (cheap, fine for footprint-sized
    polygons) and tests against every boundary polygon. Reported so the
    operator can confirm the two layers sit on the same patch of ground.
    """
    bpolys = [f.get("geometry") for f in boundary_fc.get("features", [])
              if isinstance(f.get("geometry"), dict)]

    inside = 0
    total = 0
    for f in buildings_fc.get("features", []):
        g = f.get("geometry")
        if not isinstance(g, dict):
            continue
        total += 1
        # bbox centroid of the building polygon
        xs: list[float] = []
        ys: list[float] = []

        def walk(c):
            if isinstance(c, list) and c:
                if isinstance(c[0], (int, float)) and len(c) >= 2:
                    xs.append(float(c[0])); ys.append(float(c[1]))
                else:
                    for x in c:
                        walk(x)
        walk(g.get("coordinates"))
        if not xs:
            continue
        cx = (min(xs) + max(xs)) / 2.0
        cy = (min(ys) + max(ys)) / 2.0
        if any(_polygon_contains(bp, cx, cy) for bp in bpolys):
            inside += 1
    return {"buildings_total": total, "buildings_inside_boundary": inside}


# --- Extra-layer catalog --------------------------------------------------
# (layer_id, glob-relative-to-raw_dir, label-shown-in-panel)
# These are discovered best-effort: a glob that finds nothing is skipped
# silently, so a dataset that doesn't ship (e.g.) a hydrography layer
# still builds cleanly. The IDs MUST also appear in build_manifest's
# _VECTOR_CATALOG so the manifest exposes them to the frontend.
# Extras whose features are SURVEY-INTERNAL (roads/paths/water/lines/
# points inside the slum) and must be clipped to the slum boundary --
# without this clip they extend ~1 km beyond the ortho footprint because
# the surveyor captured a much wider area than the slum itself. The
# administrative layers (cadastral / ward / town / district) are kept
# un-clipped on purpose so they can show wider context when toggled on.
_CLIP_TO_BOUNDARY: frozenset[str] = frozenset({
    "hydrography",
    "transport",
    "survey_lines",
    "survey_points",
})


_EXTRA_LAYERS: tuple[tuple[str, tuple[str, ...], str], ...] = (
    # Administrative / cadastral boundaries (Boundaries/ folder).
    ("cadastral",         ("Boundaries*/Boundaries/Cadastral*.shp",),
     "Cadastral Plots"),
    ("ward_boundary",     ("Boundaries*/Boundaries/Ward Boundary*.shp",),
     "Ward Boundary"),
    ("town_boundary",     ("Boundaries*/Boundaries/Town Boundary*.shp",),
     "Town Boundary"),
    ("district_boundary", ("Boundaries*/Boundaries/District Boundary.shp",),
     "District Boundary"),
    # Survey-internal vector layers (Shapefile/ folder).
    ("hydrography",       ("Shapefile*/Shapefile/Hydrography.shp",),
     "Hydrography"),
    ("transport",         ("Shapefile*/Shapefile/Transport.shp",),
     "Roads & Paths"),
    ("survey_lines",      ("Shapefile*/Shapefile/Line.shp",),
     "Survey Lines"),
    ("survey_points",     ("Shapefile*/Shapefile/Point.shp",),
     "Survey Points"),
)


def _first_match(raw_dir, globs):
    for g in globs:
        matches = sorted(raw_dir.glob(g))
        if matches:
            return matches[0]
    return None


def _build_extras(ds) -> list[dict]:
    """Convert each known extra shapefile (cadastral, ward, …) under the
    dataset's raw_dir into a GeoJSON file in vectors/. Returns a list of
    per-layer status dicts for the printed summary. PII fields are
    stripped (defensive — most of these admin layers don't carry PII,
    but the survey points/lines might)."""
    results: list[dict] = []
    # Boundary used for the per-layer clip below. Falls back to None if
    # boundary.geojson isn't on disk yet -- in that case survey-internal
    # extras just won't be clipped (logged in the per-layer status).
    boundary_path = ds.vector_dir / "boundary.geojson"
    boundary_for_clip = boundary_path if boundary_path.exists() else None
    for layer_id, globs, label in _EXTRA_LAYERS:
        src = _first_match(ds.raw_dir, globs)
        if not src:
            results.append({"id": layer_id, "skipped": "no file"})
            continue
        out = ds.vector_dir / f"{layer_id}.geojson"
        clip = boundary_for_clip if layer_id in _CLIP_TO_BOUNDARY else None
        ok = _ogr2ogr_shp_to_geojson(src, out, clipdst=clip)
        if not ok or not out.exists():
            results.append({"id": layer_id, "error": "ogr2ogr failed"})
            continue
        try:
            fc = json.loads(out.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            results.append({"id": layer_id, "error": f"parse failed: {exc}"})
            continue
        stripped = _strip_pii(fc)
        # Tag every feature with its source layer so the viewer's info
        # card can show a "Layer" / "Type" row for points/lines.
        for f in fc.get("features", []) or []:
            props = f.get("properties") or {}
            # Drop null/empty values for cleaner info cards.
            props = {k: v for k, v in props.items()
                     if v not in (None, "", "<Null>", "None")}
            props.setdefault("source", "shapefile")
            props.setdefault("layer", label)
            f["properties"] = props
        # Apply the survey-to-ortho calibration offset to the SAME layers
        # we clip to the boundary -- those come from the surveyor's
        # shapefile and share the systematic GPS offset with the
        # buildings layer. Admin / cadastral layers (ward, town, etc.)
        # have authoritative geo-referencing and are NOT shifted.
        if layer_id in _CLIP_TO_BOUNDARY:
            _apply_offset(fc, layer_id)
        out.write_text(json.dumps(fc, ensure_ascii=False), encoding="utf-8")
        n = len(fc.get("features", []))
        results.append({
            "id": layer_id, "label": label, "src": src.name,
            "features": n, "pii_stripped": stripped,
            "clipped": layer_id in _CLIP_TO_BOUNDARY and clip is not None,
        })
    return results


def build() -> dict:
    ds = C.ACTIVE_DATASET
    ds.ensure_dirs()

    src_b = ds.shp_boundary
    src_p = ds.shp_buildings
    if not src_b or not src_b.exists():
        sys.exit(
            f"ERROR: no boundary shapefile found under {ds.raw_dir}\n"
            f"       (expected glob: {ds.shp_boundary_glob})"
        )
    if not src_p or not src_p.exists():
        sys.exit(
            f"ERROR: no building-polygons shapefile found under {ds.raw_dir}\n"
            f"       (expected glob: {ds.shp_buildings_glob})"
        )

    boundary_out = ds.vector_dir / "boundary.geojson"
    buildings_out = ds.vector_dir / "buildings.geojson"

    print(f"[1/3] boundary  : {src_b.name} -> {boundary_out.name}")
    if not _ogr2ogr_shp_to_geojson(src_b, boundary_out):
        sys.exit("ERROR: boundary ogr2ogr failed")

    print(f"[2/3] buildings : {src_p.name} -> {buildings_out.name}")
    if not _ogr2ogr_shp_to_geojson(src_p, buildings_out):
        sys.exit("ERROR: buildings ogr2ogr failed")

    # PII strip + property harmonisation + re-write
    b_fc = json.loads(boundary_out.read_text(encoding="utf-8"))
    p_fc = json.loads(buildings_out.read_text(encoding="utf-8"))
    nb_pii = _strip_pii(b_fc)
    np_pii = _strip_pii(p_fc)
    nb_h = _harmonise_boundary(b_fc)
    np_h = _harmonise_buildings(p_fc)
    print(f"  harmonised  : {nb_h} boundary, {np_h} building feature(s)")
    # Apply the survey-to-ortho calibration offset BEFORE the boundary-
    # bbox clip so the translation moves the boundary AND the buildings
    # together (same systematic shift). Otherwise the clip would be
    # against the un-shifted bbox and drop buildings near the edge.
    _apply_offset(b_fc, "boundary")
    _apply_offset(p_fc, "buildings")
    flt = _filter_buildings(p_fc, b_fc)
    print(f"  filtered    : kept {flt['kept']}, dropped "
          f"{flt['dropped_type']} sub-parts (Steps/Roof Extension/Vacant Land), "
          f"{flt['dropped_outside']} outside slum boundary")
    boundary_out.write_text(json.dumps(b_fc, ensure_ascii=False),
                            encoding="utf-8")
    buildings_out.write_text(json.dumps(p_fc, ensure_ascii=False),
                             encoding="utf-8")

    bb = _bbox(b_fc); pb = _bbox(p_fc)
    print(f"\n  boundary    : {len(b_fc.get('features', []))} feature(s), "
          f"bbox={bb}, PII stripped={nb_pii}")
    print(f"  buildings   : {len(p_fc.get('features', []))} feature(s), "
          f"bbox={pb}, PII stripped={np_pii}")

    summary = _alignment_summary(b_fc, p_fc)
    print(f"  alignment   : {summary['buildings_inside_boundary']} of "
          f"{summary['buildings_total']} building centroids fall inside the "
          f"boundary polygon")

    # [3/3] Extra layers (cadastral / ward / town / district + survey
    # hydrography / transport / lines / points). Each is independent --
    # missing source files are silently skipped, so this same build
    # script works for both `indiranagara` (has all of them) and a
    # future delivery that ships only a subset.
    print(f"\n[3/3] extra layers (cadastral, ward, town, district, "
          f"hydrography, transport, lines, points)")
    extras = _build_extras(ds)
    for r in extras:
        if "features" in r:
            extra_pii = f", PII stripped={r['pii_stripped']}" \
                        if r['pii_stripped'] else ""
            extra_clip = " [clipped to boundary]" if r.get("clipped") else ""
            print(f"  + {r['id']:<22} {r['features']:>5} features  "
                  f"[{r['src']}]{extra_pii}{extra_clip}")
        elif "skipped" in r:
            pass   # silent: not all datasets ship every layer
        else:
            print(f"  ! {r['id']:<22} {r.get('error', 'failed')}")

    return {
        "boundary_features": len(b_fc.get("features", [])),
        "boundary_bbox": bb,
        "buildings_features": len(p_fc.get("features", [])),
        "buildings_bbox": pb,
        "extras": extras,
        **summary,
    }


def build_extras_only() -> list[dict]:
    """Build ONLY the extra layers (cadastral / ward / town / district /
    hydrography / transport / lines / points) -- leave the canonical
    boundary.geojson + buildings.geojson on disk untouched.

    Used when a dataset already has a hand-curated boundary + buildings
    (e.g. ``indiranagara`` whose boundary came from the legacy KMZ with
    rich Slum-Census fields) and we only want to ADD the new admin /
    survey layers around it.
    """
    ds = C.ACTIVE_DATASET
    ds.ensure_dirs()
    print(f"Building extras only for dataset '{ds.slug}' "
          f"(boundary + buildings on disk untouched)")
    extras = _build_extras(ds)
    for r in extras:
        if "features" in r:
            extra_pii = f", PII stripped={r['pii_stripped']}" \
                        if r['pii_stripped'] else ""
            extra_clip = " [clipped to boundary]" if r.get("clipped") else ""
            print(f"  + {r['id']:<22} {r['features']:>5} features  "
                  f"[{r['src']}]{extra_pii}{extra_clip}")
        elif "error" in r:
            print(f"  ! {r['id']:<22} {r.get('error', 'failed')}")
    return extras


def build_no_boundary() -> dict:
    """Build buildings + all extras, but DON'T touch boundary.geojson.

    Used when ``indiranagara``'s legacy KMZ-derived ``boundary.geojson``
    must stay (it has the rich Slum-Census Population/Notification/Owner
    fields parsed from the KML description HTML, which the shapefile's
    DBF doesn't carry) while we still need the building footprints from
    ``Polygon.shp`` because the legacy pipeline never produced them.
    """
    ds = C.ACTIVE_DATASET
    ds.ensure_dirs()
    src_p = ds.shp_buildings
    if not src_p or not src_p.exists():
        sys.exit(
            f"ERROR: no building-polygons shapefile found under {ds.raw_dir}\n"
            f"       (expected glob: {ds.shp_buildings_glob})"
        )
    buildings_out = ds.vector_dir / "buildings.geojson"
    boundary_path = ds.vector_dir / "boundary.geojson"
    print(f"[1/2] buildings : {src_p.name} -> {buildings_out.name}")
    if not _ogr2ogr_shp_to_geojson(src_p, buildings_out):
        sys.exit("ERROR: buildings ogr2ogr failed")
    p_fc = json.loads(buildings_out.read_text(encoding="utf-8"))
    np_pii = _strip_pii(p_fc)
    np_h = _harmonise_buildings(p_fc)
    # Reload the existing boundary so the clip-to-boundary filter has a
    # polygon to test against. build_no_boundary leaves boundary.geojson
    # alone, so this read just picks up whatever's on disk.
    b_fc = None
    if boundary_path.exists():
        try:
            b_fc = json.loads(boundary_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"  ! could not read {boundary_path.name} for clip: {exc}")
    # Apply the survey-to-ortho offset to the freshly-built buildings.
    # We do NOT shift the on-disk boundary here -- in build_no_boundary
    # the boundary comes from the legacy KMZ which is already aligned to
    # the ortho. Shifting only the buildings preserves that alignment.
    _apply_offset(p_fc, "buildings")
    flt = _filter_buildings(p_fc, b_fc)
    print(f"  harmonised {np_h} feature(s), PII stripped={np_pii}")
    print(f"  filtered    : kept {flt['kept']}, dropped "
          f"{flt['dropped_type']} sub-parts (Steps/Roof Extension/Vacant Land), "
          f"{flt['dropped_outside']} outside slum boundary")
    buildings_out.write_text(json.dumps(p_fc, ensure_ascii=False),
                             encoding="utf-8")

    print(f"\n[2/2] extras")
    extras = _build_extras(ds)
    for r in extras:
        if "features" in r:
            extra_pii = f", PII stripped={r['pii_stripped']}" \
                        if r['pii_stripped'] else ""
            extra_clip = " [clipped to boundary]" if r.get("clipped") else ""
            print(f"  + {r['id']:<22} {r['features']:>5} features  "
                  f"[{r['src']}]{extra_pii}{extra_clip}")
        elif "error" in r:
            print(f"  ! {r['id']:<22} {r.get('error', 'failed')}")
    return {"buildings_features": len(p_fc.get("features", [])),
            "extras": extras}


if __name__ == "__main__":
    import sys as _sys
    extras_only = "--extras-only" in _sys.argv
    no_boundary = "--no-boundary" in _sys.argv
    for f in ("--extras-only", "--no-boundary"):
        _sys.argv = [a for a in _sys.argv if a != f]
    C.parse_dataset_cli()
    if extras_only:
        build_extras_only()
    elif no_boundary:
        build_no_boundary()
    else:
        build()
