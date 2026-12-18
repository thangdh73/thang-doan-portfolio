"""Render a RESCUE export to one self-contained, interactive 3D HTML file.

    python render_rescue_3d.py <RESCUE folder, main .bin file, or .zip of the export> [output.html] [--layer-step N] [--no-cube]

Shows grid layers, zones and the whole cube coloured by property (click a cell for its values), wells, faults and horizons.
Needs only Python 3 and NumPy; three.js is inlined from ../assets when present, otherwise
loaded from cdnjs when the page opens.
"""
import argparse
import base64
import gzip
import html as _html
import json
import os
import sys
import tempfile
import zipfile

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from rescue_reader import read_rescue  # noqa: E402

ASSETS = os.path.join(HERE, "..", "assets")
CDN = ('<script src="https://cdnjs.cloudflare.com/ajax/libs/three.js/r128/three.min.js"></script>\n'
       '<script src="https://cdn.jsdelivr.net/npm/three@0.128.0/examples/js/controls/OrbitControls.js"></script>')


def _surface(xyz, step):
    s = xyz[::step, ::step]
    return dict(ni=int(s.shape[1]), nj=int(s.shape[0]),
                xyz=[None if np.isnan(x) else round(float(x), 1) for x in s.reshape(-1)])


def _zone_faces(g, act, chunk=10):
    """Per zone: columns with active cells, top face of the topmost and base face of the bottommost
    active cell, and gross thickness (mean top z minus mean base z)."""
    ni, nj, nk = g.shape
    out = {}
    for z in g.zones:
        k0, k1 = int(z["k_bottom"]), int(z["k_top"])  # K counts from the base: k_bottom <= k_top
        za = act[k0:k1 + 1]
        has = za.any(0)
        if not has.any():
            continue
        jj, ii = np.nonzero(has)
        ktop = k0 + (za.shape[0] - 1 - np.argmax(za[::-1, jj, ii], 0))
        kbot = k0 + np.argmax(za[:, jj, ii], 0)
        top = np.full((len(ii), 4, 3), np.nan, np.float32)
        base = np.full((len(ii), 4, 3), np.nan, np.float32)
        for c0 in range(k0, k1 + 1, chunk):
            c1 = min(k1 + 1, c0 + chunk)
            sel_t = (ktop >= c0) & (ktop < c1)
            sel_b = (kbot >= c0) & (kbot < c1)
            if not (sel_t.any() or sel_b.any()):
                continue
            c = g.corners((c0, c1))  # (n, nj, ni, 8, 3)
            top[sel_t] = c[ktop[sel_t] - c0, jj[sel_t], ii[sel_t], 4:8]
            base[sel_b] = c[kbot[sel_b] - c0, jj[sel_b], ii[sel_b], 0:4]
        thick = np.nan_to_num(np.abs(np.nanmean(top[..., 2], 1) - np.nanmean(base[..., 2], 1)))
        out[z["name"]] = dict(jj=jj, ii=ii, k0=k0, k1=k1, top=top, base=base, thick=thick)
    return out


# corner rings (indices into a cell's 8 corners) for each face, ordered round the face
FACES = {"top": (4, 5, 6, 7), "base": (0, 1, 2, 3),
         "i-": (0, 3, 7, 4), "i+": (1, 2, 6, 5), "j-": (0, 1, 5, 4), "j+": (3, 2, 6, 7)}


def _cube_faces(g, act, chunk=10, tol=0.5):
    """Outer shell of the active grid: every cell face whose neighbour is inactive or outside the
    grid, plus faces across a fault (neighbour active but its face does not line up, > tol metres).
    Returns (ijk (n, 3) int, quads (n, 4, 3) float32)."""
    ni, nj, nk = g.shape
    ijk, quads = [], []
    for c0 in range(0, nk, chunk):
        c1 = min(nk, c0 + chunk)
        a = act[c0:c1]
        if not a.any():
            continue
        c = g.corners((c0, c1))  # (n, nj, ni, 8, 3)
        above = np.zeros_like(a); above[:-1] = act[c0 + 1:c1]
        if c1 < nk: above[-1] = act[c1]
        below = np.zeros_like(a); below[1:] = act[c0:c1 - 1]
        if c0 > 0: below[0] = act[c0 - 1]
        masks = {"top": a & ~above, "base": a & ~below}
        # sides: neighbour inactive/outside, or faces mismatch (fault)
        for ax, (lo_f, hi_f) in ((2, ("i-", "i+")), (1, ("j-", "j+"))):
            nb_hi = np.zeros_like(a); nb_lo = np.zeros_like(a)
            sl_a = [slice(None)] * 3; sl_b = [slice(None)] * 3
            sl_a[ax] = slice(0, -1); sl_b[ax] = slice(1, None)
            sl_a, sl_b = tuple(sl_a), tuple(sl_b)
            nb_hi[sl_a] = a[sl_b]; nb_lo[sl_b] = a[sl_a]
            # mismatch between this cell's hi face and the next cell's lo face
            fh = c[sl_a][..., list(FACES[hi_f]), 2]
            fl = c[sl_b][..., list(FACES[lo_f]), 2]
            mis = np.zeros_like(a)
            mis[sl_a] = np.nanmax(np.abs(fh - fl), -1) > tol
            mis_lo = np.zeros_like(a); mis_lo[sl_b] = mis[sl_a]
            masks[hi_f] = a & (~nb_hi | mis)
            masks[lo_f] = a & (~nb_lo | mis_lo)
        for f, m in masks.items():
            kk, jj, ii = np.nonzero(m)
            if not len(kk):
                continue
            quads.append(c[kk, jj, ii][:, list(FACES[f])])
            ijk.append(np.stack([ii, jj, kk + c0], 1))
        del c
    if not ijk:
        return np.zeros((0, 3), int), np.zeros((0, 4, 3), np.float32)
    return np.concatenate(ijk), np.concatenate(quads)


def build_data(model, layer_step=3, min_cells=1500, horizon_step=4, cube=True):
    g = model.grids[0]
    ni, nj, nk = g.shape
    act = g.active()
    props = g.properties
    enc = []
    for name, a in props.items():
        v = a[act & ~np.isnan(a)]
        if v.size == 0:
            continue
        labels = g.codes(name)
        integer = np.all(np.mod(v, 1) == 0) and v.max() < 255 and v.min() >= 0
        if labels or (integer and len(np.unique(v)) <= 64):
            e = dict(name=name, kind="cat", codes=sorted(int(x) for x in np.unique(v)))
            if labels:
                e["labels"] = {str(k): s for k, s in labels.items()}
        else:
            log = bool(name.lower().startswith("perm") and v.min() > 0)
            w = np.log10(v) if log else v
            e = dict(name=name, kind="cont", log=log, min=float(np.percentile(w, 0.5)), max=float(np.percentile(w, 99.5)))
            if e["max"] <= e["min"]:
                e["max"] = e["min"] + 1
        enc.append(e)
    cnt = act.sum((1, 2))
    ks = [k for k in range(nk - 1, -1, -1) if cnt[k] >= min(min_cells, cnt.max()) and (k % layer_step == 0 or k == nk - 1)]
    # top faces of the chosen layers only, one layer at a time (keeps memory low for big grids)
    tops = {}
    for k in ks:
        jj, ii = np.nonzero(act[k])
        tops[k] = (jj, ii, g.corners((k, k + 1))[0][jj, ii, 4:8, :])
    zfaces = _zone_faces(g, act)
    # whole cube, one shell per zone so zones can be switched on and off
    cubes = []
    if cube:
        for z in (g.zones or [dict(name="all", k_bottom=0, k_top=nk - 1)]):
            za = np.zeros_like(act)
            za[z["k_bottom"]:z["k_top"] + 1] = act[z["k_bottom"]:z["k_top"] + 1]
            c_ijk, c_q = _cube_faces(g, za)
            if len(c_ijk):
                cubes.append((z["name"], c_ijk, c_q))
    pts = np.concatenate([t[2].reshape(-1, 3) for t in tops.values()]
                         + [f[k].reshape(-1, 3) for f in zfaces.values() for k in ("top", "base")]
                         + [c[2].reshape(-1, 3) for c in cubes])
    lo, hi = np.nanmin(pts, 0), np.nanmax(pts, 0)
    span = np.where(hi - lo > 0, hi - lo, 1)
    quant = lambda xyz: np.round((np.nan_to_num(xyz, nan=0) - lo) / span * 65535).clip(0, 65535).astype("<u2")

    def encode(e, v):
        bad = np.isnan(v)
        if e["kind"] == "cont":
            w = np.nan_to_num(v, nan=1.0)
            w = np.log10(np.clip(w, 1e-6, None)) if e["log"] else w
            u = np.round((w - e["min"]) / (e["max"] - e["min"]) * 254).clip(0, 254)
        else:
            u = np.nan_to_num(v, nan=255).clip(0, 254)
        return np.where(bad, 255, u).astype(np.uint8)

    layers, blobs = [], {}
    for k in ks:
        jj, ii, top = tops.pop(k)
        cols = [encode(e, props[e["name"]][k, jj, ii]) for e in enc]
        buf = (np.int32(len(ii)).tobytes() + np.stack([ii, jj], 1).astype("<u2").tobytes() + quant(top).tobytes()
               + (np.stack(cols, 1).tobytes() if cols else b""))
        fn = f"layer_{k:03d}"
        blobs[fn] = base64.b64encode(gzip.compress(buf, 6)).decode()
        valid = [int(np.count_nonzero(c != 255)) for c in cols]
        layers.append(dict(k=int(k), file=fn, zone=g.zone_of_layer(k) or "", cells=int(len(ii)), valid=valid))

    # zones: top and base surface of each zone, coloured by the column average over the zone
    zones_out = []
    thick_all = np.concatenate([f["thick"] for f in zfaces.values()]) if zfaces else np.zeros(0)
    tmax = float(np.percentile(thick_all, 99.5)) if thick_all.size else 1.0
    thick = dict(min=0.0, max=tmax if tmax > 0 else 1.0)
    for zi, (name, f) in enumerate(zfaces.items()):
        jj, ii, k0, k1 = f["jj"], f["ii"], f["k0"], f["k1"]
        cols = []
        for e in enc:
            a = props[e["name"]][k0:k1 + 1, jj, ii]  # (nkz, n)
            m = act[k0:k1 + 1, jj, ii] & ~np.isnan(a)
            if e["kind"] == "cont":
                w = np.log10(np.clip(np.where(m, a, 1.0), 1e-6, None)) if e["log"] else np.where(m, a, 0.0)
                n = m.sum(0)
                with np.errstate(invalid="ignore", divide="ignore"):
                    mean = np.where(n > 0, (w * m).sum(0) / n, np.nan)
                v = 10 ** mean if e["log"] else mean  # log properties: geometric mean
            else:
                v = np.full(len(ii), np.nan)
                codes = np.array(e["codes"])
                if codes.size:
                    counts = np.stack([((a == c) & m).sum(0) for c in codes])  # most frequent code
                    v = np.where(counts.sum(0) > 0, codes[counts.argmax(0)].astype(float), np.nan)
            cols.append(encode(e, v.astype(np.float64)))
        zmax = float(np.percentile(f["thick"], 99.5)) if f["thick"].size else 0.0
        zmax = zmax if zmax > 0 else 1.0  # thickness colour range per zone, for contrast
        cols.append(np.round(np.clip(f["thick"] / zmax, 0, 1) * 254).astype(np.uint8))
        buf = (np.int32(len(ii)).tobytes() + np.stack([ii, jj], 1).astype("<u2").tobytes()
               + quant(f["top"]).tobytes() + quant(f["base"]).tobytes() + np.stack(cols, 1).tobytes())
        fn = f"zone_{zi:02d}"
        blobs[fn] = base64.b64encode(gzip.compress(buf, 6)).decode()
        zones_out.append(dict(name=name, file=fn, k_top=int(k1), k_bottom=int(k0), columns=int(len(ii)), thick_max=zmax,
                              valid=[int(np.count_nonzero(c != 255)) for c in cols[:-1]]))
    # whole cube: the outer shell of all active cells (top, base, grid edges, fault walls)
    cube_meta = []
    for ci, (name, c_ijk, c_q) in enumerate(cubes):
        ii, jj, kk = c_ijk.T
        cols = [encode(e, props[e["name"]][kk, jj, ii]) for e in enc]
        buf = (np.int32(len(ii)).tobytes() + c_ijk.astype("<u2").tobytes() + quant(c_q).tobytes()
               + (np.stack(cols, 1).tobytes() if cols else b""))
        fn = f"cube_{ci:02d}"
        blobs[fn] = base64.b64encode(gzip.compress(buf, 6)).decode()
        cube_meta.append(dict(name=name, file=fn, faces=int(len(ii)), valid=[int(np.count_nonzero(c != 255)) for c in cols]))
    del cubes
    wells = []
    for name, w in model.wells.items():
        p = np.asarray(w["xyz"], np.float64)
        if len(p) < 2:
            continue
        keep = [0]
        for i in range(1, len(p)):
            if np.linalg.norm(p[i] - p[keep[-1]]) > 15:
                keep.append(i)
        if keep[-1] != len(p) - 1:
            keep.append(len(p) - 1)
        wells.append(dict(name=name, xyz=np.round(p[keep], 1).ravel().tolist()))
    zones = [dict(unit=z["name"], top=z["k_top"], bottom=z["k_bottom"]) for z in g.zones] or [dict(unit="all", top=nk - 1, bottom=0)]
    meta = dict(model=model.name, origin=list(model.origin), cells=[ni, nj, nk], active=int(act.sum()),
                lo=lo.tolist(), hi=hi.tolist(), zones=zones, props=enc, layers=layers, wells=wells,
                zone_views=zones_out, thickness=thick, cube=cube_meta or None,
                faults=[dict(name=n, **_surface(s, 1)) for n, ss in model.faults.items() for s in ss],
                horizons=[dict(name=n, **_surface(s, horizon_step)) for n, ss in model.horizons.items() for s in ss])
    return dict(model=meta, layers=blobs)


def unpack(path):
    """If path is a .zip of a RESCUE export, extract it and return the folder holding the main .bin file."""
    if not (os.path.isfile(path) and zipfile.is_zipfile(path)):
        return path
    dest = tempfile.mkdtemp(prefix="rescue_")
    root = os.path.realpath(dest)
    with zipfile.ZipFile(path) as z:
        for m in z.infolist():
            target = os.path.realpath(os.path.join(dest, m.filename))
            if not target.startswith(root + os.sep):
                raise ValueError(f"unsafe path in zip: {m.filename}")
        z.extractall(dest)
    for d, _, files in os.walk(dest):
        if any(f.lower().endswith(".bin") for f in files):
            return d
    raise FileNotFoundError("no RESCUE .bin file found in the zip")


def render(path, out=None, layer_step=3, cube=True):
    src = path
    path = unpack(path)
    model = read_rescue(path)
    data = build_data(model, layer_step=layer_step, cube=cube)
    html = open(os.path.join(ASSETS, "viewer_template.html"), encoding="utf-8").read()
    libs = [os.path.join(ASSETS, f) for f in ("three.min.js", "OrbitControls.js")]
    if all(os.path.exists(p) for p in libs):
        three = "\n".join("<script>\n" + open(p, encoding="utf-8").read().replace("</script", "<\\/script") + "\n</script>" for p in libs)
    else:
        three = CDN
    payload = json.dumps(data, separators=(",", ":")).replace("</", "<\\/")
    html = html.replace("<!--THREE_JS-->", three).replace("/*RESCUE_DATA*/null", payload)
    html = html.replace("<title>RESCUE model 3D view</title>",
                        f"<title>{_html.escape(model.name)} – RESCUE 3D view</title>")
    if out is None:
        base = os.path.splitext(src)[0] if src != path else (path if os.path.isdir(path) else os.path.dirname(path))
        out = os.path.join(os.getcwd(), (os.path.basename(os.path.normpath(base)) or "rescue") + "_3d.html")
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        f.write(html)
    return out, model


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", help="RESCUE export folder, its main .bin file, or a .zip of the export")
    ap.add_argument("out", nargs="?", help="output HTML file (default: <folder>_3d.html in the current directory)")
    ap.add_argument("--layer-step", type=int, default=3, help="include every Nth K layer (default 3)")
    ap.add_argument("--no-cube", action="store_true", help="leave out the whole-cube view (smaller file)")
    a = ap.parse_args()
    out, model = render(a.path, a.out, a.layer_step, cube=not a.no_cube)
    print(model.summary())
    print(f"3D view written to {out} ({os.path.getsize(out) / 1e6:.1f} MB)")
