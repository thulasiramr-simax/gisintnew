"""Convert the Bentley ContextCapture 3MX mesh to Cesium 3D Tiles.

No reliable open-source 3MX->3D Tiles converter exists, so this is a purpose
-built one for the Iqbal Nagar deliverable. It:

  * walks the 3MX node tree (``Production_1.3mx`` -> nested ``.3mxb`` files)
  * parses each 3mxb container (5-byte magic, uint32 JSON length, JSON, blobs)
  * decodes the OpenCTM geometry (vertices + UV) via the bundled libopenctm
  * emits one GLB per node (geometry + its JPEG texture, embedded)
  * builds ``tileset.json`` mirroring the LOD tree, with a root transform that
    places the local EPSG:32643 mesh onto the WGS84 globe (ENU->ECEF)

Output: data/raichur/mesh/3dtiles/  (tileset.json + *.glb)
Run:    python -m raichur.mesh_to_3dtiles
"""
from __future__ import annotations

import ctypes
import json
import math
import struct
import sys
import tempfile
from pathlib import Path

import numpy as np
from openctm.binding import _ctm_lib
from pyproj import Transformer

from raichur import config as C

# --- OpenCTM C API (pull vertices + UV; the pip wrapper drops UV) -----------
CTM_IMPORT = 0x0101
CTM_VERTEX_COUNT = 0x0301
CTM_TRIANGLE_COUNT = 0x0302
CTM_UV_MAP_COUNT = 0x0304
CTM_INDICES = 0x0601
CTM_VERTICES = 0x0602
CTM_UV_MAP_1 = 0x0700

_ctm_lib.ctmNewContext.restype = ctypes.c_void_p
_ctm_lib.ctmNewContext.argtypes = [ctypes.c_int]
_ctm_lib.ctmFreeContext.argtypes = [ctypes.c_void_p]
_ctm_lib.ctmLoad.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
_ctm_lib.ctmGetError.restype = ctypes.c_int
_ctm_lib.ctmGetError.argtypes = [ctypes.c_void_p]
_ctm_lib.ctmGetInteger.restype = ctypes.c_int
_ctm_lib.ctmGetInteger.argtypes = [ctypes.c_void_p, ctypes.c_int]
_ctm_lib.ctmGetIntegerArray.restype = ctypes.POINTER(ctypes.c_uint32)
_ctm_lib.ctmGetIntegerArray.argtypes = [ctypes.c_void_p, ctypes.c_int]
_ctm_lib.ctmGetFloatArray.restype = ctypes.POINTER(ctypes.c_float)
_ctm_lib.ctmGetFloatArray.argtypes = [ctypes.c_void_p, ctypes.c_int]


def decode_ctm(blob: bytes):
    """OpenCTM blob -> (vertices Nx3 f32, uv Nx2 f32 | None, indices M*3 u32)."""
    with tempfile.NamedTemporaryFile(suffix=".ctm", delete=False) as tf:
        tf.write(blob)
        tmp = tf.name
    ctx = _ctm_lib.ctmNewContext(CTM_IMPORT)
    try:
        _ctm_lib.ctmLoad(ctx, tmp.encode("utf-8"))
        if _ctm_lib.ctmGetError(ctx) != 0:
            raise RuntimeError("ctmLoad failed")
        nv = _ctm_lib.ctmGetInteger(ctx, CTM_VERTEX_COUNT)
        nt = _ctm_lib.ctmGetInteger(ctx, CTM_TRIANGLE_COUNT)
        vp = _ctm_lib.ctmGetFloatArray(ctx, CTM_VERTICES)
        verts = np.ctypeslib.as_array(vp, (nv * 3,)).astype(np.float32).reshape(nv, 3).copy()
        ip = _ctm_lib.ctmGetIntegerArray(ctx, CTM_INDICES)
        idx = np.ctypeslib.as_array(ip, (nt * 3,)).astype(np.uint32).copy()
        uv = None
        if _ctm_lib.ctmGetInteger(ctx, CTM_UV_MAP_COUNT) > 0:
            up = _ctm_lib.ctmGetFloatArray(ctx, CTM_UV_MAP_1)
            uv = np.ctypeslib.as_array(up, (nv * 2,)).astype(np.float32).reshape(nv, 2).copy()
        return verts, uv, idx
    finally:
        _ctm_lib.ctmFreeContext(ctx)
        Path(tmp).unlink(missing_ok=True)


# --- 3mxb container --------------------------------------------------------
def read_3mxb(path: Path):
    d = path.read_bytes()
    if d[:5] != b"3MXBO":
        raise ValueError(f"{path}: not a 3mxb")
    jl = struct.unpack("<I", d[5:9])[0]
    hdr = json.loads(d[9:9 + jl].decode("utf-8"))
    off = 9 + jl
    blobs = {}
    for r in hdr.get("resources", []):
        blobs[r["id"]] = (r, d[off:off + r["size"]])
        off += r["size"]
    return hdr.get("nodes", []), blobs


# --- GLB authoring ---------------------------------------------------------
def _pad(b: bytes, n=4, fill=b"\x00") -> bytes:
    return b + fill * ((-len(b)) % n)


def build_glb(verts, uv, idx, jpg: bytes | None) -> bytes:
    """Minimal textured GLB (POSITION, TEXCOORD_0, indices, embedded JPEG)."""
    textured = uv is not None and jpg is not None
    pos_b = verts.astype("<f4").tobytes()
    uv_arr = uv.copy() if textured else None
    if textured:
        uv_arr[:, 1] = 1.0 - uv_arr[:, 1]      # CTM bottom-left -> glTF top-left
        uv_b = uv_arr.astype("<f4").tobytes()
    idx_b = idx.astype("<u4").tobytes()
    img_b = jpg if textured else b""

    bin_parts, views, acc = [], [], []
    offset = 0

    def add_view(data, target=None):
        nonlocal offset
        data = _pad(data)
        bin_parts.append(data)
        v = {"buffer": 0, "byteOffset": offset, "byteLength": len(data)}
        if target:
            v["target"] = target
        views.append(v)
        offset += len(data)
        return len(views) - 1

    vpos = add_view(pos_b, 34962)
    acc.append({"bufferView": vpos, "componentType": 5126, "count": len(verts),
                "type": "VEC3",
                "min": verts.min(axis=0).tolist(),
                "max": verts.max(axis=0).tolist()})
    attrs = {"POSITION": 0}
    if textured:
        vuv = add_view(uv_b, 34962)
        acc.append({"bufferView": vuv, "componentType": 5126,
                    "count": len(verts), "type": "VEC2"})
        attrs["TEXCOORD_0"] = 1
    vidx = add_view(idx_b, 34963)
    acc.append({"bufferView": vidx, "componentType": 5125,
                "count": int(idx.size), "type": "SCALAR"})
    idx_acc = len(acc) - 1

    # Photogrammetry textures already have sunlight, shadows and ambient
    # occlusion baked in by the ContextCapture renderer -- they ARE photos
    # of the real lit ground. Wrapping them in a PBR material that re-shades
    # them with Cesium's headlight causes "double lighting" that flattens
    # contrast and makes the mesh look fake/synthetic. KHR_materials_unlit
    # tells the renderer "display the baseColorTexture exactly as is, no
    # shading" -- which is what every production photogrammetry viewer
    # (Cesium ion, Google Maps 3D, Apple Maps) uses for the same reason.
    material = {
        "pbrMetallicRoughness": {
            "metallicFactor": 0, "roughnessFactor": 1,
            **({"baseColorTexture": {"index": 0}} if textured
               else {"baseColorFactor": [0.6, 0.6, 0.6, 1]}),
        },
        "doubleSided": True,
    }
    if textured:
        # Unlit only makes sense when there's a texture to show through;
        # untextured stubs fall back to PBR with the grey baseColorFactor.
        material["extensions"] = {"KHR_materials_unlit": {}}
    gltf = {
        "asset": {"version": "2.0", "generator": "raichur.mesh_to_3dtiles"},
        "scene": 0, "scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0}],
        "meshes": [{"primitives": [{"attributes": attrs, "indices": idx_acc,
                                    "material": 0}]}],
        "materials": [material],
        "accessors": acc,
        "bufferViews": views,
    }
    if textured:
        gltf["extensionsUsed"] = ["KHR_materials_unlit"]
        gltf["extensionsRequired"] = ["KHR_materials_unlit"]
        img_view = add_view(img_b)
        gltf["images"] = [{"bufferView": img_view, "mimeType": "image/jpeg"}]
        # Trilinear filtering with mipmaps. magFilter=LINEAR (9729),
        # minFilter=LINEAR_MIPMAP_LINEAR (9987), wrap=CLAMP_TO_EDGE (33071)
        # so texture seams between adjacent tiles don't bleed.
        gltf["samplers"] = [{
            "magFilter": 9729, "minFilter": 9987,
            "wrapS": 33071, "wrapT": 33071,
        }]
        gltf["textures"] = [{"source": 0, "sampler": 0}]
    bin_blob = b"".join(bin_parts)
    gltf["buffers"] = [{"byteLength": len(bin_blob)}]

    json_b = _pad(json.dumps(gltf, separators=(",", ":")).encode("utf-8"), 4, b" ")
    bin_b = _pad(bin_blob, 4)
    glb = struct.pack("<III", 0x46546C67, 2, 12 + 8 + len(json_b) + 8 + len(bin_b))
    glb += struct.pack("<II", len(json_b), 0x4E4F534A) + json_b
    glb += struct.pack("<II", len(bin_b), 0x004E4942) + bin_b
    return glb


def to_b3dm(glb: bytes) -> bytes:
    """Wrap a GLB in a Batched 3D Model (.b3dm) — the most widely-supported
    3D Tiles content type across CesiumJS versions."""
    ft = b'{"BATCH_LENGTH":0}'
    while (28 + len(ft)) % 8 != 0:        # glb must start 8-byte aligned
        ft += b" "
    total = 28 + len(ft) + len(glb)
    pad = (-total) % 8
    total += pad
    head = b"b3dm" + struct.pack("<6I", 1, total, len(ft), 0, 0, 0)
    return head + ft + glb + b"\x00" * pad


# --- coordinate transform: local EPSG:32643 -> ECEF ------------------------
def root_transform(srs_origin):
    """Column-major 4x4 placing the local ENU mesh onto the WGS84 globe."""
    ex, ny, h = srs_origin
    lon, lat = Transformer.from_crs(
        "EPSG:32643", "EPSG:4326", always_xy=True).transform(ex, ny)
    x, y, z = Transformer.from_crs(
        "EPSG:4326", "EPSG:4978", always_xy=True).transform(lon, lat, h)
    rlon, rlat = math.radians(lon), math.radians(lat)
    sl, cl = math.sin(rlon), math.cos(rlon)
    sp, cp = math.sin(rlat), math.cos(rlat)
    east = (-sl, cl, 0.0)
    north = (-sp * cl, -sp * sl, cp)
    up = (cp * cl, cp * sl, sp)
    # column-major: [east|north|up|translation]
    return [east[0], east[1], east[2], 0.0,
            north[0], north[1], north[2], 0.0,
            up[0], up[1], up[2], 0.0,
            x, y, z, 1.0]


# --- tree walk -------------------------------------------------------------
class Builder:
    def __init__(self, out: Path):
        self.out = out
        self.n = 0
        self.tiles = 0

    def box(self, bb_min, bb_max):
        cx = [(a + b) / 2 for a, b in zip(bb_min, bb_max)]
        hx = [(b - a) / 2 or 1e-3 for a, b in zip(bb_min, bb_max)]
        return [cx[0], cx[1], cx[2],
                hx[0], 0, 0, 0, hx[1], 0, 0, 0, hx[2]]

    def geom_error(self, bb_min, bb_max, msd, leaf):
        # 3MX ships an authoritative LOD metric per node: ``maxScreenDiameter``
        # (pixels). Bentley's convention: refine when the tile's projected
        # bounding-sphere diameter on screen exceeds msd pixels. The matching
        # 3D Tiles geometric-error (metres) is ``diameter / msd`` -- it
        # reproduces the source's refinement decisions exactly when the viewer
        # runs at ``maximumScreenSpaceError = 1``. Pulling maxSSE lower in the
        # viewer pulls finer LODs than 3MX intended; raising it is coarser.
        # Leaves keep error=0 so they always remain shown by their parent.
        if leaf:
            return 0.0
        diameter = math.dist(bb_min, bb_max)
        if msd and msd > 0:
            return diameter / msd
        # Fallback for source nodes that omit msd (rare) -- coarse heuristic
        # so the tile still has *some* monotonic error.
        return diameter / 16.0

    def make_tile(self, node, blobs, base: Path):
        bb_min, bb_max = node["bbMin"], node["bbMax"]
        children_paths = node.get("children", [])
        leaf = not children_paths
        tile = {
            "boundingVolume": {"box": self.box(bb_min, bb_max)},
            "geometricError": self.geom_error(bb_min, bb_max,
                                              node.get("maxScreenDiameter", 0), leaf),
            "refine": "REPLACE",
        }
        # geometry -> glb
        for rid in node.get("resources", []):
            if rid not in blobs:
                continue
            meta, gblob = blobs[rid]
            if meta.get("type") != "geometryBuffer":
                continue
            try:
                verts, uv, idx = decode_ctm(gblob)
            except Exception as exc:
                print(f"  ! decode {rid} in {base.name}: {exc}")
                continue
            if len(verts) == 0 or idx.size == 0:
                continue
            jpg = None
            tid = meta.get("texture")
            if tid and tid in blobs and blobs[tid][0].get("type") == "textureBuffer":
                jpg = blobs[tid][1]
            glb = build_glb(verts, uv, idx, jpg)
            name = f"{self.n}.b3dm"
            self.n += 1
            (self.out / name).write_bytes(to_b3dm(glb))
            tile["content"] = {"uri": name}
            break   # one geometry per node in this dataset

        # children (each child path is another 3mxb relative to base dir)
        kids = []
        for cp in children_paths:
            child_file = (base / cp).resolve()
            if not child_file.exists():
                print(f"  ! missing child {child_file}")
                continue
            nodes, cblobs = read_3mxb(child_file)
            for cn in nodes:
                kids.append(self.make_tile(cn, cblobs, child_file.parent))
        if kids:
            tile["children"] = kids
        self.tiles += 1
        if self.tiles % 200 == 0:
            print(f"  ... {self.tiles} tiles, {self.n} glb")
        return tile


def build() -> None:
    if not C.MESH_3MX_ROOT or not C.MESH_3MX_ROOT.exists():
        sys.exit("ERROR: Production_1.3mx not found — run build_mesh first.")
    root_meta = json.loads(C.MESH_3MX_ROOT.read_text(encoding="utf-8"))
    layer = root_meta["layers"][0]
    srs_origin = layer.get("SRSOrigin", [0, 0, 0])
    root_3mxb = (C.MESH_3MX_ROOT.parent / layer["root"]).resolve()

    out = C.MESH_DIR / "3dtiles"
    import shutil
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)

    print(f"Converting 3MX -> 3D Tiles\n  root: {root_3mxb}\n  out:  {out}")
    b = Builder(out)
    nodes, blobs = read_3mxb(root_3mxb)
    roots = [b.make_tile(n, blobs, root_3mxb.parent) for n in nodes]

    # union bbox of the top nodes for the synthetic root
    mins = np.array([n["bbMin"] for n in nodes]).min(axis=0)
    maxs = np.array([n["bbMax"] for n in nodes]).max(axis=0)
    tileset = {
        "asset": {"version": "1.0", "gltfUpAxis": "Z"},
        "geometricError": float(math.dist(mins, maxs)),
        "root": {
            "transform": root_transform(srs_origin),
            "boundingVolume": {"box": b.box(mins.tolist(), maxs.tolist())},
            "geometricError": float(math.dist(mins, maxs)),
            "refine": "REPLACE",
            "children": roots,
        },
    }
    (out / "tileset.json").write_text(json.dumps(tileset), encoding="utf-8")
    print(f"\nDone. {b.tiles} tiles, {b.n} glb files -> {out/'tileset.json'}")


if __name__ == "__main__":
    C.parse_dataset_cli()
    build()
