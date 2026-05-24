"""Convert the Indiranagara KMZ survey boundary to web-ready GeoJSON.

The delivery's KMZ contains six layers (Boundary, Line, Location, Point,
Centroid, Polygon). The LIBKML driver exposes each as an empty wrapper + a
``(#2)`` variant holding the real features (a LIBKML quirk).

This script extracts ONLY the ``Boundary`` layer — the single Indiranagar slum
outline with aggregate, non-personal stats (Slum_Name, District, Ward,
building counts, population). The other layers carry per-parcel attributes
including PII (Beneficiary_Name, Aadhar_Number, Mobile_Number, …) which is
why they are deliberately left out until a PII-strip pass is written.

The KML description is an HTML table; this script parses it into normal
properties so the viewer info card shows clean key/value rows instead of an
HTML blob.

Run:  python -m raichur.build_kml
"""
from __future__ import annotations

import json
import re
import subprocess
import sys

from raichur import config as C

# Aggregate-only fields kept on the boundary feature. Anything else from the
# description HTML is dropped (defensive — and there is no PII at this level
# because the boundary is the whole slum, not a household).
_KEEP_KEYS = {
    "Slum_Name", "Country_Name", "State_Name", "District_Name",
    "Assembly_Constituency", "Ward_Number", "Owner",
    "Area_In_Acres", "Survey_Number", "Stage",
    "Notification_Number", "Notification_Date",
    "Building_RCC", "Building_Shed", "Building_Tiled",
    "Building_Under_Cons", "Open_Site", "Roof_Extension",
    "Temporary_Shed", "Water_Tank", "Population",
}

_ROW_RE = re.compile(
    r"<tr[^>]*>\s*<td[^>]*>\s*([^<:]+?)\s*:?\s*</td>\s*"
    r"<td[^>]*>\s*:?\s*([^<]*?)\s*</td>\s*</tr>",
    re.IGNORECASE | re.DOTALL,
)


def _parse_description(html: str) -> dict[str, str]:
    """Pull `<tr><td>key</td><td>value</td></tr>` pairs into a dict.

    The KML stores per-feature attributes inside an HTML table in the
    `<description>`. Empty values and `<Null>` placeholders are dropped.
    """
    out: dict[str, str] = {}
    for k, v in _ROW_RE.findall(html or ""):
        k = k.strip().replace(" ", "_")
        v = v.strip().lstrip(":").strip()
        if not v or v.lower() in ("<null>", "&lt;null&gt;", "null", "n/a"):
            continue
        if k in _KEEP_KEYS:
            out[k] = v
    return out


def build() -> None:
    C.ensure_dirs()
    if not C.KML_FILE or not C.KML_FILE.exists():
        sys.exit(f"ERROR: no .kml/.kmz found under {C.RAW_DIR}/KML*/")

    out = C.VECTOR_DIR / "boundary.geojson"
    tmp = C.VECTOR_DIR / "_boundary_raw.geojson"
    out.unlink(missing_ok=True)
    tmp.unlink(missing_ok=True)

    # The KMZ may expose its boundary as one of several layers — the
    # Indiranagara delivery has 12 (`Boundary`, `Boundary (#2)`, …) with the
    # real features in the `(#2)` variants; the Iqbal Nagar delivery's
    # standalone "Ikbal Nagar.kmz" has a single layer. Find the first layer
    # that yields any features.
    env = C.gdal_env()
    info = subprocess.run(
        [C.gdal_tool("ogrinfo"), str(C.KML_FILE)],
        capture_output=True, text=True, env=env, check=True,
    )
    layers: list[str] = []
    for line in info.stdout.splitlines():
        line = line.strip()
        if not line or not line[0].isdigit() or ":" not in line:
            continue
        name = line.split(":", 1)[1].strip()
        # drop the parenthesised geometry-type suffix LIBKML appends
        if " (" in name and name.rsplit(" (", 1)[1].endswith(")"):
            name = name.rsplit(" (", 1)[0] if "#" not in name else name
        layers.append(name)
    # Try the explicit "Boundary (#2)" first if present (Indiranagara case),
    # then anything else, until something has features.
    candidates = ([n for n in layers if n.lower().startswith("boundary")]
                  + [n for n in layers if not n.lower().startswith("boundary")])
    chosen: str | None = None
    for cand in candidates:
        # `-overwrite` is unreliable for LIBKML->GeoJSON on Windows: it
        # silently corrupts the second-and-later writes. Manually unlink
        # before each call so ogr2ogr always sees a clean target.
        tmp.unlink(missing_ok=True)
        r = subprocess.run([
            C.gdal_tool("ogr2ogr"),
            "-f", "GeoJSON",
            "-t_srs", f"EPSG:{C.WEB_EPSG}",
            "-dim", "XY",
            "-nlt", "MULTIPOLYGON",
            str(tmp), str(C.KML_FILE), cand,
        ], capture_output=True, text=True, env=env)
        if r.returncode != 0:
            continue
        if tmp.exists():
            fc = json.loads(tmp.read_text(encoding="utf-8"))
            if fc.get("features"):
                chosen = cand
                break
    if not chosen:
        sys.exit(f"ERROR: no layer in {C.KML_FILE.name} produced features "
                 f"(tried {len(candidates)} layers).")
    print(f"  using layer: {chosen}")

    fc = json.loads(tmp.read_text(encoding="utf-8"))
    cleaned: list[dict] = []
    for feat in fc.get("features", []):
        raw = feat.get("properties") or {}
        props = _parse_description(raw.get("description", ""))
        # Place name comes from the KML <name>, not the HTML table.
        nm = raw.get("Name") or raw.get("name")
        if nm:
            props["name"] = nm
        cleaned.append({
            "type": "Feature",
            "geometry": feat.get("geometry"),
            "properties": props,
        })

    out.write_text(json.dumps(
        {"type": "FeatureCollection", "features": cleaned},
        ensure_ascii=False, indent=1,
    ), encoding="utf-8")
    tmp.unlink(missing_ok=True)

    n = len(cleaned)
    print(f"Wrote {out}  ({n} boundary polygon{'s' if n != 1 else ''})")
    if cleaned:
        keys = sorted({k for f in cleaned for k in f["properties"]})
        print(f"  attributes: {', '.join(keys)}")


if __name__ == "__main__":
    C.parse_dataset_cli()
    build()
