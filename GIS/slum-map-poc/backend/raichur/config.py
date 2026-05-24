"""Central configuration for the multi-dataset Raichur 3D GIS product pipeline.

Each survey delivery is registered in DATASETS with its raw-data root and the
globs used to find its mesh / ortho / vector / DXF files. The build scripts
and the FastAPI app pick a "currently active" dataset (via
``set_active_dataset`` or env ``RAICHUR_DATASET`` / CLI ``--dataset``), and
the module-level convenience constants — RAW_DIR, MESH_3MX_ROOT, ECW_FULL,
KML_FILE, DATA_DIR, … — rebind to that dataset's paths.

Datasets ship to ``backend/data/datasets/<slug>/`` so two products can sit
side by side on disk and be switched in the viewer at runtime.
"""
from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

# --- Locations (shared across datasets) -----------------------------------
BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = BACKEND_DIR.parent                       # slum-map-poc/
GIS_ROOT = PROJECT_ROOT.parent                          # Desktop/GIS/

# Root of all per-dataset processed outputs.
DATASETS_ROOT = BACKEND_DIR / "data" / "datasets"

# --- Coordinate systems (every delivery so far is UTM 43N) ----------------
SOURCE_EPSG = 32643          # WGS 84 / UTM zone 43N — survey CRS
WEB_EPSG = 4326              # WGS 84 lon/lat — what the web viewer consumes

# --- PII policy (carried forward from the legacy shapefile pipeline) ------
# Field-name prefixes that MUST be stripped before any feature reaches the
# DB, API, GeoJSON or browser. Matched case-insensitively on a prefix so the
# truncated 10-char shapefile field names (e.g. "Aadhar_Num", "Date_Of_Bi")
# still match. The KMZ delivery additionally hides these fields inside an
# HTML `<description>` table — when ingesting those layers, parse the table
# and re-apply the same prefix check.
PII_FIELD_PREFIXES = (
    "aadhar", "aadhaar",     # Aadhaar national ID number
    "mobile",                # phone number
    "date_of_bi", "dob",     # date of birth
    "beneficiar",            # resident's name
    "father_hub", "father_huband",
    "gender", "caste", "religion",
    "ration_car", "ration_card",
    "labour_car", "labour_card",
    "election_c", "election_card",
)

# Non-PII fields worth keeping from the survey layers.
SURVEY_KEEP_FIELDS = (
    "Type_Of_Fe", "Type_Of_Feature", "Building_I", "Building_ID_KSDB",
    "Width_in_F", "Length_in_", "Area_in_Sq", "Area_in__1",
    "East", "West", "North", "South",
    "Remark", "Landmark", "SHAPE_Leng", "SHAPE_Area",
)


# --- Dataset registry -----------------------------------------------------
@dataclass
class Dataset:
    """A single survey delivery: where the raw bytes are, and how to find
    each artefact inside them."""
    slug: str
    name: str
    raw_dir: Path
    # Mesh: a Bentley ContextCapture 3MX (and sometimes a pre-baked Terra
    # b3dms set as fallback). Both globs are evaluated against raw_dir.
    mesh_3mx_glob: str = "**/Production_1.3mx"
    mesh_3dtiles_glob: str = "**/terra_b3dms"
    # Orthophoto ECW. Multiple globs tried in order; first hit wins.
    ecw_globs: tuple[str, ...] = ("**/*.ecw",)
    # Survey-boundary KML or KMZ (single polygon, EPSG:4326).
    kml_glob: str = "**/*.kmz"
    kml_alt_glob: str = "**/*.kml"
    # Cadastral DWG (gets converted DWG -> DXF via ODA File Converter inside
    # build_dxf_vectors before GDAL can read the polygons). None = not in
    # this delivery.
    dxf_dwg_glob: str | None = None
    # ESRI Shapefile sources (when the delivery ships shapefiles instead of
    # / alongside a KMZ). build_shp reads these and writes the matching
    # canonical GeoJSON outputs (boundary.geojson, buildings.geojson) into
    # the dataset's vectors/ dir. Both globs are evaluated against raw_dir;
    # leave as None when not in this delivery.
    shp_boundary_glob: str | None = None      # the SLUM outline polygon
    shp_buildings_glob: str | None = None     # building footprint polygons
    # Survey-vector translation in METRES (dx_east, dy_north). Applied to
    # the shapefile-derived layers (buildings, boundary, transport, hydro,
    # lines, points) AFTER reprojection -- used to align the shapefile to
    # the ortho when the surveyor's vectors are systematically offset from
    # the drone-ortho ground truth (a common issue when the shapefile was
    # digitized in a separate session with a different GPS unit). 0,0 = no
    # shift. Tune with ``python -m raichur.shift_shp --offset 1.5,-2.3``
    # for fast iteration, then bake the final value here so rebuilds keep
    # it.
    vector_offset_m: tuple[float, float] = (0.0, 0.0)
    # Show in the viewer's dataset dropdown.
    public: bool = True
    # Notes shown alongside the dataset name in the dropdown.
    description: str = ""

    @property
    def data_dir(self) -> Path:
        return DATASETS_ROOT / self.slug

    @property
    def vector_dir(self) -> Path:
        return self.data_dir / "vectors"

    @property
    def ortho_dir(self) -> Path:
        return self.data_dir / "ortho"

    @property
    def mesh_dir(self) -> Path:
        return self.data_dir / "mesh"

    @property
    def pano_dir(self) -> Path:
        return self.data_dir / "panoramas"

    @property
    def dxf_workdir(self) -> Path:
        return self.data_dir / "_dxf_out"

    @property
    def ortho_cog(self) -> Path:
        return self.ortho_dir / f"{self.slug}_ortho.tif"

    @property
    def manifest_path(self) -> Path:
        return self.data_dir / "manifest.json"

    # --- Raw-file resolution: glob raw_dir, return first match ---------
    def _first(self, pat: str | None) -> Path | None:
        if not pat:
            return None
        matches = sorted(self.raw_dir.glob(pat))
        return matches[0] if matches else None

    @property
    def mesh_3mx_root(self) -> Path | None:
        return self._first(self.mesh_3mx_glob)

    @property
    def mesh_3dtiles_dir(self) -> Path | None:
        return self._first(self.mesh_3dtiles_glob)

    @property
    def mesh_tileset(self) -> Path | None:
        d = self.mesh_3dtiles_dir
        return (d / "tileset.json") if d else None

    @property
    def ecw_file(self) -> Path | None:
        for g in self.ecw_globs:
            hit = self._first(g)
            if hit:
                return hit
        return None

    @property
    def kml_file(self) -> Path | None:
        return self._first(self.kml_glob) or self._first(self.kml_alt_glob)

    @property
    def dxf_dwg(self) -> Path | None:
        return self._first(self.dxf_dwg_glob)

    @property
    def shp_boundary(self) -> Path | None:
        return self._first(self.shp_boundary_glob)

    @property
    def shp_buildings(self) -> Path | None:
        return self._first(self.shp_buildings_glob)

    def ensure_dirs(self) -> None:
        for d in (self.data_dir, self.vector_dir, self.ortho_dir,
                  self.mesh_dir, self.pano_dir):
            d.mkdir(parents=True, exist_ok=True)


# Registered datasets. Slug is the URL/path segment; order = display order.
# Mark exactly ONE dataset default=True; it's what the viewer loads on first
# visit and what build scripts default to when --dataset is omitted.
DATASETS: dict[str, Dataset] = {
    "indiranagara": Dataset(
        slug="indiranagara",
        name="Municipal Corporation",
        description="2 cm orthophoto + 3MX mesh + slum boundary (KMZ)",
        raw_dir=GIS_ROOT / "new_data_use_this_for_3dMESH_Ortho_KML",
        # The delivery's folder layout puts ECW one level deeper than the
        # legacy `Ortho - ECW/*.ecw`: it now sits at
        # `Ortho - ECW-<date>/Ortho - ECW/INDRANAGAR.ecw`. The double-`ECW`
        # glob below handles both -- so build_ortho can re-render this
        # dataset's tiles (e.g. with a tighter cutline) without changing
        # the slug or moving the existing built outputs.
        ecw_globs=("Ortho*ECW*/Ortho*ECW*/*.ecw", "Ortho*ECW*/*.ecw"),
        mesh_3mx_glob="3MX*/3MX*/Production_1/Scene/Production_1.3mx",
        kml_glob="KML*/*.kmz",
        # build_shp needs these to find the shapefile-derived layers
        # (boundary + buildings; the *Boundaries/* layers are auto-
        # discovered by build_shp._EXTRA_LAYERS without any glob).
        shp_boundary_glob="Shapefile*/Shapefile/Boundary.shp",
        shp_buildings_glob="Shapefile*/Shapefile/Polygon.shp",
        dxf_dwg_glob=None,
        # Survey-to-ortho calibration: cumulative shift derived from
        # three calibration passes (2026-05-23) via the viewer's
        # Calibrate tool. (1) 24-pair coarse mean baked first, dropped
        # polygons that fell off the ortho after the shift; (2) 39-pair
        # refined mean on the freshly rebuilt set; (3) 4-pair fine
        # touch-up (mean +0.59, -0.88 m; stddev 0.07, 0.12 m -- spread
        # small enough that a single translation fits everywhere). Final
        # shift is sub-metre-precise across the slum. Re-measure if a
        # future delivery bundles a new shapefile.
        vector_offset_m=(-2.50, -12.85),
    ),
    # New delivery for Indiranagara — same physical area, fresh ZIP exports
    # arranged into four date-stamped sibling folders (3MX, Ortho-ECW,
    # Boundaries, Shapefile). Globs are pinned to that nesting so the
    # original `indiranagara` outputs in data/datasets/indiranagara/ are
    # untouched — this build writes to data/datasets/indiranagara_new/.
    #
    # IMPORTANT: this delivery has NO slum-level KMZ.  The "State.kmz" in
    # Boundaries/ is the entire Karnataka state outline (centred at lat 15)
    # and would mis-frame the viewer if used as the slum boundary.  The
    # canonical slum boundary therefore comes from Boundary.shp via the
    # build_shp script (kml_glob is left unset).
    "indiranagara_new": Dataset(
        slug="indiranagara_new",
        name="Municipal Corporation",
        description=("Fresh ECW ortho + 3MX mesh + boundary & building "
                     "shapefiles, ingested into Neon Postgres"),
        raw_dir=GIS_ROOT / "new_data_use_this_for_3dMESH_Ortho_KML",
        # Production_1.3mx lives at:
        #   3MX -3D MODEL-*/3MX -3D MODEL/Production_1/Scene/Production_1.3mx
        mesh_3mx_glob="3MX*/3MX*/Production_1/Scene/Production_1.3mx",
        # INDRANAGAR.ecw lives at:
        #   Ortho - ECW-*/Ortho - ECW/INDRANAGAR.ecw
        ecw_globs=("Ortho*ECW*/Ortho*ECW*/*.ecw",),
        # No KMZ for the slum outline -- shapefiles drive boundary + buildings.
        kml_glob="__none__",
        kml_alt_glob="__none__",
        # Shapefile sources (canonical for this dataset):
        #   Shapefile-*/Shapefile/Boundary.shp -> the slum outline polygon
        #   Shapefile-*/Shapefile/Polygon.shp  -> building footprint polygons
        shp_boundary_glob="Shapefile*/Shapefile/Boundary.shp",
        shp_buildings_glob="Shapefile*/Shapefile/Polygon.shp",
        dxf_dwg_glob=None,
    ),
}
DEFAULT_DATASET = "indiranagara"


# --- Active dataset (rebinds the module-level convenience constants) ------
_active_slug: str = os.getenv("RAICHUR_DATASET", DEFAULT_DATASET)


def get_dataset(slug: str | None = None) -> Dataset:
    """Resolve a dataset by slug, defaulting to the active one."""
    s = slug or _active_slug
    if s not in DATASETS:
        raise KeyError(f"Unknown dataset '{s}'. Known: {list(DATASETS)}")
    return DATASETS[s]


def set_active_dataset(slug: str) -> None:
    """Switch the module-level convenience constants to a different dataset.

    Build scripts call this in `__main__` after parsing `--dataset`, so the
    rest of the script can read C.RAW_DIR / C.MESH_3MX_ROOT / etc. without
    knowing which dataset is active.
    """
    global _active_slug
    if slug not in DATASETS:
        raise KeyError(f"Unknown dataset '{slug}'. Known: {list(DATASETS)}")
    _active_slug = slug
    _rebind_module_constants()


def _rebind_module_constants() -> None:
    """Re-export the active dataset's paths as module-level names."""
    d = DATASETS[_active_slug]
    g = globals()
    g.update(
        RAW_DIR=d.raw_dir,
        DATA_DIR=d.data_dir,
        VECTOR_DIR=d.vector_dir,
        ORTHO_DIR=d.ortho_dir,
        MESH_DIR=d.mesh_dir,
        PANO_DIR=d.pano_dir,
        DXF_WORKDIR=d.dxf_workdir,
        MESH_3MX_ROOT=d.mesh_3mx_root,
        MESH_3DTILES_DIR=d.mesh_3dtiles_dir,
        MESH_TILESET=d.mesh_tileset,
        ECW_FULL=d.ecw_file,
        ECW_FILE=d.ecw_file,
        KML_FILE=d.kml_file,
        DXF_DWG=d.dxf_dwg,
        ORTHO_COG=d.ortho_cog,
        MANIFEST_PATH=d.manifest_path,
        ACTIVE_DATASET=d,
    )


_rebind_module_constants()


def ensure_dirs() -> None:
    """Create the active dataset's processed-output dirs if they don't exist."""
    DATASETS[_active_slug].ensure_dirs()


# --- CLI helper used by every build script --------------------------------
def parse_dataset_cli(argv: list[str] | None = None) -> Dataset:
    """`--dataset SLUG` (or env RAICHUR_DATASET) -> activate it & return it.

    Build scripts call this first thing in `__main__` so the user can pick
    which dataset to (re)build. Defaults to DEFAULT_DATASET.
    """
    import argparse
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--dataset", "-d", default=None,
                        choices=list(DATASETS) + [None])
    args, _ = parser.parse_known_args(argv)
    slug = args.dataset or os.getenv("RAICHUR_DATASET") or DEFAULT_DATASET
    set_active_dataset(slug)
    return DATASETS[slug]


# --- Tool discovery (shared) ----------------------------------------------
def find_gdal_bin() -> Path | None:
    """Locate a GDAL ``bin`` directory (ogr2ogr, gdalinfo, …)."""
    env = os.getenv("GDAL_BIN")
    if env and (Path(env) / "ogr2ogr.exe").exists():
        return Path(env)
    for qgis in sorted(Path("C:/Program Files").glob("QGIS*/bin"), reverse=True):
        if (qgis / "ogr2ogr.exe").exists():
            return qgis
    found = shutil.which("ogr2ogr")
    return Path(found).parent if found else None


def gdal_tool(name: str) -> str:
    gdal_bin = find_gdal_bin()
    if gdal_bin:
        exe = gdal_bin / (name if name.endswith(".exe") else f"{name}.exe")
        if exe.exists():
            return str(exe)
    return name


def gdal_env() -> dict:
    """Env wired up for the QGIS-bundled GDAL (GDAL_DATA, PROJ_LIB, ECW
    driver plugin, DLL search path)."""
    env = dict(os.environ)
    gdal_bin = find_gdal_bin()
    if not gdal_bin:
        return env
    root = gdal_bin.parent
    for key, path in {
        "GDAL_DATA": root / "apps" / "gdal" / "share" / "gdal",
        "PROJ_LIB": root / "share" / "proj",
        "GDAL_DRIVER_PATH": root / "apps" / "gdal" / "lib" / "gdalplugins",
    }.items():
        if path.is_dir():
            env[key] = str(path)
    path_dirs = [
        gdal_bin, root / "apps" / "Python312", root / "apps" / "Python312" / "Scripts",
    ]
    env["PATH"] = os.pathsep.join(
        [str(d) for d in path_dirs if d.is_dir()] + [env.get("PATH", "")]
    )
    return env


def gdal2tiles_cmd() -> list[str]:
    gdal_bin = find_gdal_bin()
    if gdal_bin:
        root = gdal_bin.parent
        py = root / "apps" / "Python312" / "python.exe"
        script = root / "apps" / "Python312" / "Scripts" / "gdal2tiles.py"
        if py.exists() and script.exists():
            return [str(py), str(script)]
    return [gdal_tool("gdal2tiles")]
