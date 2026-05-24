"""Neon Postgres integration for the Raichur 3D GIS pipeline.

Wires up a managed Postgres backend (Neon) that sits alongside the on-disk
processed-data tree. Each dataset's vector layers can be ingested into the
DB so the API can serve them from Postgres (queryable, filterable) instead
of static GeoJSON files — without ever touching the existing JSON outputs
on disk (the on-disk data remains the source of truth and the DB is a
mirror / query overlay).

Why JSONB-by-default, PostGIS-when-available:
  Neon ships with PostGIS as an installable extension but it may not be
  enabled on every project. This module attempts CREATE EXTENSION postgis
  during init; if that fails, it falls back to JSONB-only storage. Either
  way the API surface is identical (features come out as GeoJSON Feature
  objects), so callers don't need to care.

Connection comes from env ``NEON_DATABASE_URL`` (a postgres:// URL with
``sslmode=require``). The module is import-safe even without the env var
present — ``health()`` reports the missing-config state instead of crashing
the backend on startup.
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator

try:
    import psycopg
    from psycopg import sql
except ImportError:  # pragma: no cover - psycopg should be in requirements
    psycopg = None  # type: ignore[assignment]
    sql = None      # type: ignore[assignment]


# --- Config ---------------------------------------------------------------
def database_url() -> str | None:
    """The Neon connection string, or None if not configured.

    Reads ``NEON_DATABASE_URL`` first (project convention) and falls back
    to the standard ``DATABASE_URL`` so generic Postgres tooling works too.
    """
    raw = os.getenv("NEON_DATABASE_URL") or os.getenv("DATABASE_URL") or ""
    raw = raw.strip()
    return raw or None


@dataclass
class DBInfo:
    configured: bool
    reachable: bool
    server_version: str | None = None
    postgis: bool = False
    error: str | None = None


# Cache the PostGIS availability flag after the first init pass so we don't
# re-query for every ingest call.
_postgis_available: bool | None = None


# --- Connection ----------------------------------------------------------
@contextmanager
def connect() -> Iterator["psycopg.Connection"]:
    """Open a short-lived Neon connection. Raises RuntimeError if not configured
    or if psycopg is not installed — callers ($API endpoints, ingest scripts)
    should catch and surface a friendly message."""
    if psycopg is None:
        raise RuntimeError(
            "psycopg is not installed. Run: pip install -r requirements.txt"
        )
    url = database_url()
    if not url:
        raise RuntimeError(
            "NEON_DATABASE_URL is not set. Add it to backend/.env."
        )
    # autocommit=False so multi-statement ingest can be wrapped in a tx by
    # the caller; per-call commit/rollback handled at the with-block boundary.
    with psycopg.connect(url, connect_timeout=15) as conn:
        yield conn


# --- Health probe --------------------------------------------------------
def health() -> DBInfo:
    """Probe the Neon connection. Used by /api/db/health and by ingest
    scripts so they can fail fast with a useful message."""
    url = database_url()
    if not url:
        return DBInfo(configured=False, reachable=False,
                      error="NEON_DATABASE_URL not set")
    if psycopg is None:
        return DBInfo(configured=True, reachable=False,
                      error="psycopg not installed")
    try:
        with connect() as conn, conn.cursor() as cur:
            cur.execute("SELECT version()")
            ver = cur.fetchone()[0]
            cur.execute(
                "SELECT 1 FROM pg_extension WHERE extname='postgis'"
            )
            postgis = cur.fetchone() is not None
            return DBInfo(configured=True, reachable=True,
                          server_version=ver, postgis=postgis)
    except Exception as exc:  # noqa: BLE001
        return DBInfo(configured=True, reachable=False,
                      error=f"{type(exc).__name__}: {exc}")


# --- Schema --------------------------------------------------------------
_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS gis_datasets (
    slug         TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    description  TEXT,
    source_crs   TEXT,
    web_crs      TEXT,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS gis_layers (
    id              SERIAL PRIMARY KEY,
    dataset_slug    TEXT NOT NULL REFERENCES gis_datasets(slug) ON DELETE CASCADE,
    layer_id        TEXT NOT NULL,
    label           TEXT,
    kind            TEXT,
    source_path     TEXT,
    feature_count   INTEGER NOT NULL DEFAULT 0,
    bbox            JSONB,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (dataset_slug, layer_id)
);

CREATE TABLE IF NOT EXISTS gis_features (
    id              BIGSERIAL PRIMARY KEY,
    dataset_slug    TEXT NOT NULL,
    layer_id        TEXT NOT NULL,
    properties      JSONB NOT NULL DEFAULT '{}'::jsonb,
    geometry        JSONB,
    centroid_lon    DOUBLE PRECISION,
    centroid_lat    DOUBLE PRECISION,
    FOREIGN KEY (dataset_slug, layer_id)
        REFERENCES gis_layers(dataset_slug, layer_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS gis_features_dataset_layer_idx
    ON gis_features(dataset_slug, layer_id);
CREATE INDEX IF NOT EXISTS gis_features_centroid_idx
    ON gis_features(centroid_lon, centroid_lat);
CREATE INDEX IF NOT EXISTS gis_features_properties_gin
    ON gis_features USING GIN (properties);
"""

# Optional PostGIS-flavoured spatial column. Added in a second pass after
# the extension is enabled, so the JSONB-only schema still works without it.
_POSTGIS_AUGMENT_SQL = """
ALTER TABLE gis_features
    ADD COLUMN IF NOT EXISTS geom geometry(Geometry, 4326);

CREATE INDEX IF NOT EXISTS gis_features_geom_gix
    ON gis_features USING GIST (geom);
"""


def init_schema() -> DBInfo:
    """Create the gis_* tables (idempotent). Tries to enable PostGIS too;
    on Neon, ``CREATE EXTENSION IF NOT EXISTS postgis`` works on most
    projects but may require enabling the extension via the Neon console
    first — we degrade gracefully to JSONB-only when not available.
    """
    global _postgis_available
    info = health()
    if not info.reachable:
        return info

    with connect() as conn:
        with conn.cursor() as cur:
            # Try PostGIS; swallow failure so JSONB-only deployments still work.
            try:
                cur.execute("CREATE EXTENSION IF NOT EXISTS postgis")
                _postgis_available = True
            except Exception:  # noqa: BLE001
                conn.rollback()
                _postgis_available = False

            cur.execute(_SCHEMA_SQL)
            if _postgis_available:
                try:
                    cur.execute(_POSTGIS_AUGMENT_SQL)
                except Exception:  # noqa: BLE001
                    # Extension reported as installed but the geometry type
                    # is missing — degrade.
                    conn.rollback()
                    _postgis_available = False
                    cur.execute(_SCHEMA_SQL)
        conn.commit()

    info.postgis = bool(_postgis_available)
    return info


# --- Ingest --------------------------------------------------------------
def _centroid(geom: dict | None) -> tuple[float, float] | None:
    """Cheap centroid of a GeoJSON geometry — bbox midpoint for non-point
    types. Used to populate the cheap (lon, lat) index columns so callers
    can do near-by lookups without PostGIS."""
    if not geom:
        return None
    t = geom.get("type")
    coords = geom.get("coordinates")
    if t == "Point" and isinstance(coords, (list, tuple)) and len(coords) >= 2:
        return float(coords[0]), float(coords[1])
    xs: list[float] = []
    ys: list[float] = []

    def walk(c: Any) -> None:
        if isinstance(c, (list, tuple)):
            if c and isinstance(c[0], (int, float)) and len(c) >= 2:
                xs.append(float(c[0])); ys.append(float(c[1]))
            else:
                for x in c:
                    walk(x)

    walk(coords)
    if not xs:
        # GeometryCollection
        for g in (geom.get("geometries") or []):
            r = _centroid(g)
            if r:
                xs.append(r[0]); ys.append(r[1])
        if not xs:
            return None
    return ((min(xs) + max(xs)) / 2.0, (min(ys) + max(ys)) / 2.0)


def _bbox_of(features: list[dict]) -> list[float] | None:
    """Tight bounding box over EVERY vertex of EVERY feature in the FC.
    (Walking only centroids underestimates the layer extent for polygons
    and lines.) Returns [minLon, minLat, maxLon, maxLat] or None when
    no feature has a geometry."""
    xs: list[float] = []
    ys: list[float] = []

    def walk(c: Any) -> None:
        if isinstance(c, (list, tuple)):
            if c and isinstance(c[0], (int, float)) and len(c) >= 2:
                xs.append(float(c[0])); ys.append(float(c[1]))
            else:
                for x in c:
                    walk(x)

    def walk_geom(g: Any) -> None:
        if not isinstance(g, dict):
            return
        if g.get("type") == "GeometryCollection":
            for child in (g.get("geometries") or []):
                walk_geom(child)
        else:
            walk(g.get("coordinates"))

    for f in features:
        walk_geom(f.get("geometry"))
    if not xs:
        return None
    return [min(xs), min(ys), max(xs), max(ys)]


def upsert_dataset(slug: str, name: str, description: str = "",
                   source_crs: str = "EPSG:32643",
                   web_crs: str = "EPSG:4326") -> None:
    """Insert-or-update the dataset row. Safe to call repeatedly."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO gis_datasets (slug, name, description, source_crs, web_crs)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (slug) DO UPDATE
              SET name = EXCLUDED.name,
                  description = EXCLUDED.description,
                  source_crs = EXCLUDED.source_crs,
                  web_crs = EXCLUDED.web_crs,
                  updated_at = now()
            """,
            (slug, name, description, source_crs, web_crs),
        )
        conn.commit()


def ingest_geojson(dataset_slug: str, layer_id: str, *,
                   label: str | None = None,
                   kind: str | None = None,
                   source_path: str | None = None,
                   geojson: dict) -> int:
    """Replace this dataset/layer's features with the given GeoJSON.

    Returns the number of features written. The on-disk GeoJSON file is
    NOT touched — this just mirrors its contents into Postgres so the
    backend can serve the layer from the DB.
    """
    feats = geojson.get("features") if isinstance(geojson, dict) else None
    if not isinstance(feats, list):
        feats = []

    bbox = _bbox_of(feats)

    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO gis_layers (dataset_slug, layer_id, label, kind,
                                    source_path, feature_count, bbox)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (dataset_slug, layer_id) DO UPDATE
              SET label = EXCLUDED.label,
                  kind = EXCLUDED.kind,
                  source_path = EXCLUDED.source_path,
                  feature_count = EXCLUDED.feature_count,
                  bbox = EXCLUDED.bbox
            """,
            (dataset_slug, layer_id, label, kind, source_path,
             len(feats), json.dumps(bbox) if bbox else None),
        )
        # Wipe + re-insert is simplest and gives us deterministic ids per
        # ingest run. For real-time edits a per-feature upsert would be
        # better, but this script is run as a batch.
        cur.execute(
            "DELETE FROM gis_features WHERE dataset_slug=%s AND layer_id=%s",
            (dataset_slug, layer_id),
        )

        rows: list[tuple] = []
        for f in feats:
            if not isinstance(f, dict):
                continue
            geom = f.get("geometry") if isinstance(f.get("geometry"), dict) else None
            props = f.get("properties") if isinstance(f.get("properties"), dict) else {}
            cc = _centroid(geom)
            rows.append((
                dataset_slug,
                layer_id,
                json.dumps(props, ensure_ascii=False),
                json.dumps(geom) if geom else None,
                cc[0] if cc else None,
                cc[1] if cc else None,
            ))

        if rows:
            cur.executemany(
                """
                INSERT INTO gis_features
                  (dataset_slug, layer_id, properties, geometry,
                   centroid_lon, centroid_lat)
                VALUES (%s, %s, %s::jsonb, %s::jsonb, %s, %s)
                """,
                rows,
            )

            # If PostGIS is available, populate the typed geometry column.
            # Strategy: a single server-side PL/pgSQL loop that runs one
            # ST_GeomFromGeoJSON per feature with a BEGIN/EXCEPTION block
            # so bad GeoJSON (e.g. GeometryCollection, self-intersecting
            # polygons) is skipped on the SERVER instead of round-tripping
            # to Python -- this turns N round-trips into 1 even for layers
            # with mixed-quality geometries.
            #
            # ST_Force2D strips the Z dimension that shapefiles ship with
            # (every coord here is [lon, lat, 0.0] from the drone survey).
            # Without it, PostGIS rejects the row because the target column
            # is declared 2-D and "Geometry has Z dimension but column does
            # not".
            if _postgis_available:
                cur.execute(
                    """
                    DO $do$
                    DECLARE
                        rec RECORD;
                    BEGIN
                        FOR rec IN
                            SELECT id, geometry FROM gis_features
                             WHERE dataset_slug = %s AND layer_id = %s
                               AND geometry IS NOT NULL AND geom IS NULL
                        LOOP
                            BEGIN
                                UPDATE gis_features
                                   SET geom = ST_Force2D(
                                         ST_SetSRID(
                                           ST_GeomFromGeoJSON(rec.geometry::text),
                                           4326))
                                 WHERE id = rec.id;
                            EXCEPTION WHEN OTHERS THEN
                                -- swallow bad-geom rows; geom stays NULL
                                NULL;
                            END;
                        END LOOP;
                    END
                    $do$;
                    """ % (sql.Literal(dataset_slug).as_string(conn),
                           sql.Literal(layer_id).as_string(conn))
                )
        conn.commit()
    return len(rows)


# --- Query ---------------------------------------------------------------
def list_datasets() -> list[dict]:
    """All registered datasets + their layer counts (for /api/db/datasets)."""
    out: list[dict] = []
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT d.slug, d.name, d.description, d.source_crs, d.web_crs,
                   d.created_at, d.updated_at,
                   COUNT(l.id) AS layer_count,
                   COALESCE(SUM(l.feature_count), 0) AS feature_count
              FROM gis_datasets d
              LEFT JOIN gis_layers l ON l.dataset_slug = d.slug
             GROUP BY d.slug
             ORDER BY d.slug
            """
        )
        for row in cur.fetchall():
            out.append({
                "slug": row[0], "name": row[1], "description": row[2],
                "source_crs": row[3], "web_crs": row[4],
                "created_at": row[5].isoformat() if row[5] else None,
                "updated_at": row[6].isoformat() if row[6] else None,
                "layer_count": int(row[7] or 0),
                "feature_count": int(row[8] or 0),
            })
    return out


def list_layers(dataset_slug: str) -> list[dict]:
    """Layer index for one dataset."""
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT layer_id, label, kind, source_path, feature_count, bbox,
                   created_at
              FROM gis_layers
             WHERE dataset_slug = %s
             ORDER BY layer_id
            """,
            (dataset_slug,),
        )
        return [
            {
                "layer_id": r[0], "label": r[1], "kind": r[2],
                "source_path": r[3], "feature_count": int(r[4] or 0),
                "bbox": r[5],
                "created_at": r[6].isoformat() if r[6] else None,
            }
            for r in cur.fetchall()
        ]


def fetch_geojson(dataset_slug: str, layer_id: str,
                  limit: int | None = None) -> dict:
    """Reassemble a GeoJSON FeatureCollection out of the DB rows.

    The FC includes a top-level ``bbox`` (RFC 7946 §5) and the matching
    ``gis_layers`` row's saved bbox in metadata, so a viewer can zoom-to
    the layer without re-walking every feature client-side.
    """
    feats: list[dict] = []
    layer_bbox = None
    with connect() as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT bbox FROM gis_layers WHERE dataset_slug=%s AND layer_id=%s",
            (dataset_slug, layer_id),
        )
        row = cur.fetchone()
        if row and row[0]:
            layer_bbox = row[0]

        q = """
            SELECT properties, geometry
              FROM gis_features
             WHERE dataset_slug = %s AND layer_id = %s
        """
        params: tuple = (dataset_slug, layer_id)
        if limit and limit > 0:
            q += " LIMIT %s"
            params = params + (int(limit),)
        cur.execute(q, params)
        for props, geom in cur.fetchall():
            feats.append({
                "type": "Feature",
                "geometry": geom,
                "properties": props or {},
            })
    out: dict = {"type": "FeatureCollection", "features": feats}
    if layer_bbox:
        out["bbox"] = layer_bbox
    return out
