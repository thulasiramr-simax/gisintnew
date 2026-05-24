# Indira Nagara 3D GIS — Data Requirements for the Survey / GIS Team

**Project:** Indira Nagar, Jewargi taluk, Kalaburgi (Gulbarga) District, Karnataka
**Reference CRS:** EPSG:32643 (WGS 84 / UTM Zone 43N)
**Status:** 3D mesh, orthophoto and KML boundary are integrated and working. The
items below are required to complete the GIS / plot layer.

---

## 1. The problem (please read — no fault on anyone's side)

GIS / web-map software can only read **open geospatial formats** where every
feature carries real-world coordinates and attributes (KML, Shapefile, GeoJSON,
GeoPackage, GeoTIFF, ECW).

| Delivered as | Format type | Usable in GIS? | Reason |
|---|---|---|---|
| Mesh, Ortho (ECW), **KML boundary** | GIS format | ✅ Yes | Open standards — loaded successfully |
| Plots & buildings → **`.dwg`** | CAD drafting | ❌ No | `.dwg` is Autodesk's proprietary closed format; open tools decode it corrupted (plot polygons collapse to 0,0). `P1/P2/P3.dwg` are a newer DWG version that will not open at all. |
| Plots & buildings → **`.pdf`** | Print format | ❌ No | A PDF is a picture of a printed map — its lines have no coordinates and no attributes. |

**The survey data is correct and complete.** The only issue is the **container
format**: the plot/building geometry is trapped inside CAD/print files. The KML
you sent works perfectly because it is a GIS format — the plots simply need to
be delivered the **same way**.

---

## 2. What we need — the plot & building polygons (PRIORITY)

Re-export from the **same AutoCAD drawing** that already has the plots, as **one** of:

- **ESRI Shapefile** — with all sidecars: `.shp`, `.shx`, `.dbf`, `.prj`, `.cpg` (UTF-8)
- **GeoJSON** (RFC 7946) — CRS stated explicitly
- **GeoPackage** (`.gpkg`) — *preferred* (CRS + attributes + layers in one file)

Geometry & topology:

- **One closed polygon per plot** and per **building** (no open polylines, no exploded line segments)
- **Valid** geometry — no self-intersections, no zero-area slivers, no duplicate vertices
- Parcels **topologically clean** — no gaps or overlaps between adjacent plots
- **Single-part** 2D polygons (drop Z unless heights are real)
- **Separate layer / file per feature class** — see Section 5

CRS:

- All coordinates in **EPSG:32643 (WGS 84 / UTM 43N)** — include the `.prj`
- If supplied in any other system, state the **exact EPSG code**

---

## 3. Ground Control Points (GCP) — currently MISSING

`GCP-20260519T055133Z-3-001.zip` contained **only an empty folder — no data**.

Please resend as **CSV / XLSX** with columns:

```
Point_ID, Easting, Northing, Height, CRS, Description
```

State the **CRS (EPSG:32643)** and whether `Height` is **ellipsoidal** or
**MSL / geoid** (and which geoid model — e.g. EGM2008).

---

## 4. Attribute dictionary (data schema)

For each feature class, provide the **field list** with **type, units and meaning**, e.g.:

- `plot_no` / `survey_no` (text — state the format)
- `owner` (text)
- `area` (number — **state units: sq.metres / sq.feet / guntas**)
- `usage` / `type` (house / commercial / public / religious / vacant — give the full code list)
- `khata_no`, `remarks`, building fields (`floors`, `roof_type`, `usage`)

Field names UTF-8; provide the value/domain list for any coded field.

---

## 5. Layer list

List every layer in the drawing so each can be a toggle in the viewer, e.g.:

- Plot / parcel boundaries
- Building footprints (the `Building_Shed`, `School`, `Hatch` layers seen in the drawing)
- Roads, drains, poles, water bodies, open spaces
- Survey boundary

---

## 6. Coordinate system & vertical datum (confirm explicitly)

- Confirm **every layer** (mesh, ortho, plots, GCP, point cloud) is **EPSG:32643** — exact code, not just "UTM 43N".
- Confirm the **vertical datum**: ellipsoidal WGS84 vs MSL/geoid (and which geoid). Needed so the plots, mesh (~320 m ellipsoidal) and ortho align in 3D.

---

## 7. PII / publishing compliance (important)

Do any plot/building attributes contain **PII** — Aadhaar, mobile, name, DOB,
caste, religion, ration / voter card numbers?

- If yes: deliver a **PII-free version**, **or** explicitly list the PII field
  names so we strip them on ingestion (PII must never reach the web map).

---

## 8. Ancillary

- Any **360° panoramas or geotagged ground photos**? (None in this delivery —
  Street View currently uses Google imagery.)
- Confirm ortho **GSD** (3 cm?) and capture date; confirm mesh covers the full
  site (single block `BlockR`?).
- Confirm `Indira Nagara.laz` point-cloud **CRS + vertical datum**, LAS/LAZ
  version, and whether it is **classified** (ground / building / vegetation).

---

## 9. Delivery & QA (to avoid empty / partial re-sends)

- Include a **manifest** (file list + sizes) and **checksums** (MD5 / SHA-256).
- Use a stable transfer — the GCP zip arrived empty and some folders were
  partial during download.

---

## One-paragraph summary to lead the email with

> Mesh + ortho + KML are integrated and working. To finish we need: **(1)** the
> **plot & building polygons** as **Shapefile / GeoJSON / GeoPackage in
> EPSG:32643**, topologically clean closed polygons, **with the attribute
> dictionary**; **(2)** the **GCP file** — the zip you sent was empty; plus
> explicit confirmation of **CRS, vertical datum, and any PII**. Please include
> a **file manifest + checksums**. The `.dwg`/`.pdf` cannot be read because they
> are CAD/print formats, not GIS formats — the same export that produced the
> working KML, applied to the plots, fully resolves this.
