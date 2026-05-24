"""Fast in-place XY translation of the shapefile-derived GeoJSON layers.

Use this to *calibrate* the survey-to-ortho alignment offset. Run from
the backend dir, hard-refresh the viewer, look at how the polygons sit
on the ortho, then re-run with an adjusted offset until rooftops line
up. Once you're happy, bake the final value into the dataset's
``vector_offset_m`` in config.py so future ``build_shp`` runs keep it.

Examples (powershell):

    # Shift everything 3 m east and 2 m south
    .venv\\Scripts\\python.exe -m raichur.shift_shp --offset 3,-2

    # Use the dataset's configured offset (no override, just re-apply)
    .venv\\Scripts\\python.exe -m raichur.shift_shp

    # Reset every layer back to zero offset by reading from config(0,0)
    # and supplying the inverse of the last applied delta.

Default layers touched (the surveyor's shapefile-derived ones that
share the same systematic GPS offset):

    buildings, transport, hydrography, survey_lines, survey_points

The slum BOUNDARY is excluded by default because the indiranagara
dataset uses the KMZ-derived boundary which is already aligned to the
ortho -- shifting it would PUSH IT OFF the photo. If a dataset's
boundary IS from the surveyor's shapefile (e.g. indiranagara_new),
opt it back in: ``--layers=boundary,buildings,...``

The translation is RELATIVE to the file's current contents -- each call
shifts what's already on disk by the given delta. Track the cumulative
offset yourself, or revert with ``--offset -dx,-dy``.
"""
from __future__ import annotations

import argparse
import json
import sys

from raichur import config as C
from raichur.build_shp import _apply_offset, _translate_fc, _bbox


# Default layers shifted by shift_shp. Boundary is OMITTED on purpose:
# in the indiranagara dataset (and any dataset that ships a KMZ slum
# outline) the boundary already aligns with the ortho out of the box, so
# applying the surveyor's GPS-bias correction to it would PUSH IT OFF
# the ortho. Use `--layers=boundary,...` to opt the boundary back in
# (e.g. for indiranagara_new where the boundary IS from the surveyor's
# shapefile and shares the same systematic offset).
_LAYERS: tuple[str, ...] = (
    "buildings",
    "transport",
    "hydrography",
    "survey_lines",
    "survey_points",
)


def _parse_offset(spec: str) -> tuple[float, float]:
    try:
        dx_s, dy_s = spec.split(",")
        return float(dx_s.strip()), float(dy_s.strip())
    except Exception as exc:  # noqa: BLE001
        raise SystemExit(
            f"ERROR: --offset must be 'dx,dy' in metres, got {spec!r}: {exc}"
        )


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        description="Translate shapefile-derived geojson layers in place.",
    )
    p.add_argument("--dataset", "-d", default=None,
                   help="Dataset slug (default: active dataset).")
    p.add_argument("--offset", default=None,
                   help=("dx_east,dy_north in metres (relative shift). "
                         "Omit to use the dataset's configured "
                         "vector_offset_m as a one-shot apply."))
    p.add_argument("--layers", default=",".join(_LAYERS),
                   help=("Comma-separated layer ids to shift "
                         f"(default: {','.join(_LAYERS)})."))
    args = p.parse_args(argv)

    ds = C.parse_dataset_cli(["--dataset", args.dataset] if args.dataset else [])

    if args.offset is not None:
        dx, dy = _parse_offset(args.offset)
    else:
        dx, dy = getattr(ds, "vector_offset_m", (0.0, 0.0))

    if dx == 0.0 and dy == 0.0:
        print("offset (0, 0) -- nothing to do. Pass --offset dx,dy to shift.")
        return

    layer_ids = [s.strip() for s in args.layers.split(",") if s.strip()]
    print(f"Shifting layers by (dx={dx:+g} m east, dy={dy:+g} m north) "
          f"in dataset '{ds.slug}':")
    for lid in layer_ids:
        path = ds.vector_dir / f"{lid}.geojson"
        if not path.exists():
            print(f"  ! {lid:<18} missing ({path}) -- skipped")
            continue
        fc = json.loads(path.read_text(encoding="utf-8"))
        bb = _bbox(fc)
        if bb is None:
            print(f"  ! {lid:<18} empty -- skipped")
            continue
        ref_lat = (bb[1] + bb[3]) / 2.0
        n = _translate_fc(fc, dx, dy, ref_lat)
        path.write_text(json.dumps(fc, ensure_ascii=False), encoding="utf-8")
        print(f"  + {lid:<18} translated {n:>5} vertex(es)")

    print(f"\nDone. Hard-refresh the viewer (Ctrl+Shift+R) to see the shift.")
    print(f"Cumulative offset is NOT tracked -- re-running stacks on top.")
    print(f"If you over-shoot, run with --offset {-dx:+g},{-dy:+g} to undo.")


if __name__ == "__main__":
    main()
