"""Make the Indiranagara ECW orthophoto web-ready.

ECW is a proprietary raster — browsers cannot read it and stock GDAL ships
without the ECW driver. This script:

  1. translates the ECW's first 3 bands to a 3-band RGB GeoTIFF
  2. reprojects EPSG:32643 -> EPSG:4326
  3. runs nearblack to detect the near-white rectangular collar around the
     drone-survey polygon and add a true alpha band that masks it OUT
  4. builds an XYZ/PNG tile pyramid the web viewer can consume directly

WHY ONLY 3 BANDS + NEARBLACK (and NOT band 4 as the alpha):
The Indiranagara ECW ships as 4 bands tagged ColorInterp=Undefined. Band 4
LOOKS like it might be an alpha, but every pixel in it is 255 — including
where the drone footprint ends and the white collar begins. Using it as alpha
leaves the white rectangle fully opaque and it hides the satellite basemap
underneath the polygon (the "white plate" effect). nearblack is the only
reliable way to mask the irregular polygonal edge of a drone ortho.

PREREQUISITE: the GDAL ECW driver plugin must be present. With the QGIS
bundled GDAL it already is; ``$GDAL_BIN`` is auto-discovered via
``config.find_gdal_bin``. Verify with ``gdalinfo --formats | findstr ECW``.

Run:  python -m raichur.build_ortho [--dataset <slug>]
"""
from __future__ import annotations

import subprocess
import sys

from raichur import config as C


def _ecw_driver_available() -> bool:
    out = subprocess.run(
        [C.gdal_tool("gdalinfo"), "--formats"],
        capture_output=True, text=True, env=C.gdal_env(),
    )
    return "ECW" in out.stdout


def _boundary_cutline() -> "Path | None":
    """Return the slum-boundary GeoJSON path if the active dataset has one
    already built on disk -- used by gdalwarp's -cutline option to hard-clip
    the ortho to the actual survey outline, so empty / near-white ground
    inside the rectangular ECW is forced transparent."""
    p = C.VECTOR_DIR / "boundary.geojson"
    return p if p.exists() else None


def _qgis_python() -> Path | None:
    """The QGIS-bundled Python (which has osgeo.gdal). The project venv
    intentionally does NOT carry the GDAL bindings -- they're heavy and
    QGIS already ships them with the matching libgdal."""
    bin_ = C.find_gdal_bin()
    if not bin_:
        return None
    py = bin_.parent / "apps" / "Python312" / "python.exe"
    return py if py.exists() else None


def _mask_interior_near_white(cog_path, *,
                              lo: int = 205,
                              hi: int = 250) -> None:
    """SOFT alpha-fade for interior near-white pixels (no hard binary cut).

    Hard binary masks (``alpha[white] = 0``) leave a cookie-cutout edge
    where the ortho meets the basemap -- visible as a hairline halo even
    after gdal2tiles downsamples. Instead, we ramp the alpha multiplier
    smoothly with the pixel's "whiteness":

        whiteness = clip( (min(R,G,B) - lo) / (hi - lo),  0..1 )
        new_alpha = old_alpha * (1 - whiteness)

    Effect at typical drone values (after nearblack):
        min(R,G,B)   alpha multiplier      result
            <= 205      1.00              fully opaque (untouched)
            220         0.67              ~⅔ opaque, gentle fade
            235         0.33              ~⅓ opaque, almost-translucent
            >= 250      0.00              fully transparent

    The transition band (lo..hi) is what makes it look natural — bright
    sandy paths bleed into the basemap rather than disappearing into a
    polygon-shaped hole. Tune `lo` upward to keep light-grey content,
    `hi` downward to be more aggressive on bright pixels.

    Runs in tile-sized chunks (1024×1024) via the QGIS-bundled Python's
    osgeo.gdal so the project venv doesn't need GDAL bindings.
    """
    py = _qgis_python()
    if not py:
        print("  warning: QGIS python not found; skipping interior mask "
              "(white patches will remain visible)")
        return
    script = (
        "from osgeo import gdal\n"
        "import numpy as np\n"
        f"ds = gdal.Open(r'{cog_path}', gdal.GA_Update)\n"
        "rb = ds.GetRasterBand(1); gb = ds.GetRasterBand(2)\n"
        "bb = ds.GetRasterBand(3); ab = ds.GetRasterBand(4)\n"
        "W = ds.RasterXSize; H = ds.RasterYSize\n"
        "BS = 1024\n"
        f"LO = {int(lo)}; HI = {int(hi)}; SPAN = HI - LO\n"
        "touched = 0; faded_total = 0\n"
        "for y in range(0, H, BS):\n"
        "    rows = min(BS, H - y)\n"
        "    for x in range(0, W, BS):\n"
        "        cols = min(BS, W - x)\n"
        "        r = rb.ReadAsArray(x, y, cols, rows).astype(np.float32)\n"
        "        g = gb.ReadAsArray(x, y, cols, rows).astype(np.float32)\n"
        "        b = bb.ReadAsArray(x, y, cols, rows).astype(np.float32)\n"
        "        a = ab.ReadAsArray(x, y, cols, rows).astype(np.float32)\n"
        "        m = np.minimum(np.minimum(r, g), b)\n"
        "        whiteness = np.clip((m - LO) / SPAN, 0.0, 1.0)\n"
        "        factor = 1.0 - whiteness\n"
        "        # Only touch already-opaque pixels (alpha > 0) so the\n"
        "        # cutline polygon's hard zeros stay zero.\n"
        "        opaque = a > 0\n"
        "        new_a = np.where(opaque, a * factor, a)\n"
        "        new_a = np.clip(new_a, 0, 255).astype(np.uint8)\n"
        "        # Only write blocks where something actually changed.\n"
        "        old_a8 = a.astype(np.uint8)\n"
        "        diff = new_a != old_a8\n"
        "        if diff.any():\n"
        "            ab.WriteArray(new_a, x, y)\n"
        "            touched += int(diff.sum())\n"
        "            faded_total += int(diff.sum())\n"
        "ds.FlushCache(); ds = None\n"
        "print(f'  soft-faded {touched:,} pixel(s) (gradient {LO}..{HI})')\n"
    )
    subprocess.run([str(py), "-c", script], check=True, env=C.gdal_env())


def build(*, near: int = 60) -> None:
    C.ensure_dirs()
    src = C.ECW_FULL or C.ECW_FILE
    if not src or not src.exists():
        sys.exit("ERROR: no .ecw ortho found under the active RAW_DIR — "
                 "expected at Ortho*ECW*/*.ecw")

    if not _ecw_driver_available():
        sys.exit(
            "ERROR: GDAL has no ECW driver.\n"
            "  Fix: install QGIS (its bundled GDAL includes the ECW driver),\n"
            "       or point $GDAL_BIN at a GDAL build with ECW support.\n"
            "  Verify with:  gdalinfo --formats | findstr ECW"
        )

    cog = C.ORTHO_COG
    rgb = C.ORTHO_DIR / "_rgb.tif"
    warp = C.ORTHO_DIR / "_warp.tif"
    tiles = C.ORTHO_DIR / "tiles"

    env = C.gdal_env()
    cutline = _boundary_cutline()

    print(f"[1/4] ECW -> 3-band RGB GeoTIFF "
          f"(bands 1-3, tagged R/G/B; drop the bogus 'alpha' band)")
    # Pull only bands 1-3 and tag them red/green/blue. We DO NOT carry over
    # band 4 — it's all 255s in this ECW and confuses every downstream step.
    # The real edge mask comes from cutline + nearblack in steps [2/4]/[3/4].
    subprocess.run([
        C.gdal_tool("gdal_translate"),
        "-of", "GTiff",
        "-b", "1", "-b", "2", "-b", "3",
        "-colorinterp", "red,green,blue",
        "-co", "TILED=YES", "-co", "COMPRESS=LZW", "-co", "BIGTIFF=YES",
        str(src), str(rgb),
    ], check=True, env=env)

    print(f"[2/4] reproject -> EPSG:{C.WEB_EPSG}"
          + (f", clip to {cutline.name}" if cutline else ", no cutline"))
    # If a slum-boundary GeoJSON exists on disk, use it as a cutline so
    # gdalwarp produces a 4-band RGBA output that's fully transparent
    # outside the polygon -- this kills the "white plate" outside the
    # surveyed area without depending on nearblack's near-white heuristic.
    # The cutline GeoJSON is in EPSG:4326 (WGS84), independent of the
    # source EPSG:32643; -cutline_srs tells gdalwarp.
    warp_cmd = [
        C.gdal_tool("gdalwarp"),
        "-s_srs", f"EPSG:{C.SOURCE_EPSG}",
        "-t_srs", f"EPSG:{C.WEB_EPSG}",
        "-of", "GTiff",
        "-co", "TILED=YES", "-co", "COMPRESS=LZW", "-co", "BIGTIFF=YES",
        "-overwrite",
    ]
    if cutline:
        warp_cmd += [
            "-cutline", str(cutline),
            "-cutline_srs", f"EPSG:{C.WEB_EPSG}",
            "-crop_to_cutline",
            # -dstalpha adds the alpha band; pixels outside the polygon
            # get alpha=0 (fully transparent), inside get alpha=255.
            "-dstalpha",
            # -cblend feathers the cutline edge across N pixels so the
            # ortho fades smoothly into the basemap instead of snapping
            # at the polygon outline. 8 px is just visible at zoom 23
            # (~10 cm of ground each) -- enough to look natural without
            # over-blurring the slum boundary.
            "-cblend", "8",
            # Don't INIT_DEST=255 here -- with -dstalpha the cutline
            # already controls the alpha. Filling the destination with
            # white would just give nearblack more work later.
        ]
    else:
        warp_cmd += ["-wo", "INIT_DEST=255"]
    warp_cmd += [str(rgb), str(warp)]
    subprocess.run(warp_cmd, check=True, env=env)
    rgb.unlink(missing_ok=True)

    print(f"[3/4] nearblack -near {near} : near-white -> transparent "
          f"(catches empty-ground pixels inside the polygon)")
    # Even with a cutline, the drone survey contains pockets of bright /
    # near-white ground (sandy paths, concrete, washed-out sky reflections
    # on flat roofs). nearblack scans from every edge inward and marks
    # pixels within `-near N` RGB units of white as transparent.
    # We bump -near from the old 27 to 60 because the new delivery has a
    # lighter overall exposure: edges that read as (240, 240, 240) were
    # being kept as opaque "white plate". 60 catches them without eating
    # legitimate light-coloured roofs (those have at least one channel
    # below 195).
    nearblack_cmd = [
        C.gdal_tool("nearblack"),
        "-of", "GTiff",
        "-co", "TILED=YES", "-co", "COMPRESS=LZW", "-co", "BIGTIFF=YES",
        "-white", "-near", str(int(near)),
        "-o", str(cog),
        str(warp),
    ]
    # If the warp step already added a -dstalpha band, nearblack should
    # update that band in place -- DO NOT pass -setalpha (it'd append a
    # second alpha and produce a 5-band TIFF gdal2tiles refuses to slice).
    if not cutline:
        nearblack_cmd.insert(-2, "-setalpha")
    subprocess.run(nearblack_cmd, check=True, env=env)
    warp.unlink(missing_ok=True)

    # nearblack only walks the COLLAR -- it stops at the first non-white
    # pixel as it scans inward. Interior white pockets (open ground,
    # sandy paths, washed-out concrete roofs) survive its sweep and show
    # as "white patches" inside the polygon when the basemap is on top.
    #
    # Soft-fade those pixels instead of hard-cutting them: a hard binary
    # alpha=0 mask leaves visible cookie-cutter edges where the ortho
    # meets the basemap (every pixel either fully opaque or fully gone).
    # The gradient `_mask_interior_near_white(lo, hi)` ramps alpha
    # smoothly between the two thresholds so bright sandy paths bleed
    # into the basemap instead of vanishing through a polygon-shaped
    # hole, which looks like a real aerial photograph rather than a
    # cropped sticker.
    print(f"[3b/4] soft-fade interior near-white pixels "
          f"(gradient min(R,G,B) 205..250 -> alpha 100%..0%)")
    _mask_interior_near_white(cog, lo=205, hi=250)

    print("[4/4] -> XYZ tile pyramid (zooms 16-23)")
    # gdal2tiles can emit PNG tiles with 4 bands (RGBA); the alpha from
    # cutline + nearblack carries through, so collar tiles end up fully
    # transparent and the Cesium globe / basemap show through under the
    # polygon edges.
    subprocess.run(C.gdal2tiles_cmd() + [
        "--xyz", "--zoom=16-23", "--processes=4",
        "--webviewer=none",
        str(cog), str(tiles),
    ], check=True, env=env)

    print(f"\nDone. COG: {cog}\n      Tiles: {tiles}/{{z}}/{{x}}/{{y}}.png")


if __name__ == "__main__":
    C.parse_dataset_cli()
    build()
