"""Render a RESCUE export to one self-contained, interactive 3D HTML file.

    python render_rescue_3d.py <RESCUE folder, main .bin file, or .zip of the export> [output.html] [--layer-step N]

Shows grid layers coloured by property (click a cell for its values), wells, faults and horizons.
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


def build_data(model, layer_step=3, min_cells=1500, horizon_step=4):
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
    pts = np.concatenate([t[2].reshape(-1, 3) for t in tops.values()])
    lo, hi = np.nanmin(pts, 0), np.nanmax(pts, 0)
    span = np.where(hi - lo > 0, hi - lo, 1)
    layers, blobs = [], {}
    for k in ks:
        jj, ii, top = tops.pop(k)
        q = np.round((np.nan_to_num(top, nan=0) - lo) / span * 65535).clip(0, 65535).astype("<u2")
        cols = []
        for e in enc:
            v = props[e["name"]][k, jj, ii]
            bad = np.isnan(v)
            if e["kind"] == "cont":
                w = np.nan_to_num(v, nan=1.0)
                w = np.log10(np.clip(w, 1e-6, None)) if e["log"] else w
                u = np.round((w - e["min"]) / (e["max"] - e["min"]) * 254).clip(0, 254)
            else:
                u = np.nan_to_num(v, nan=255).clip(0, 254)
            cols.append(np.where(bad, 255, u).astype(np.uint8))
        buf = (np.int32(len(ii)).tobytes() + np.stack([ii, jj], 1).astype("<u2").tobytes() + q.tobytes()
               + (np.stack(cols, 1).tobytes() if cols else b""))
        fn = f"layer_{k:03d}"
        blobs[fn] = base64.b64encode(gzip.compress(buf, 6)).decode()
        valid = [int(np.count_nonzero(c != 255)) for c in cols]
        layers.append(dict(k=int(k), file=fn, zone=g.zone_of_layer(k) or "", cells=int(len(ii)), valid=valid))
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


def render(path, out=None, layer_step=3):
    src = path
    path = unpack(path)
    model = read_rescue(path)
    data = build_data(model, layer_step=layer_step)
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
    a = ap.parse_args()
    out, model = render(a.path, a.out, a.layer_step)
    print(model.summary())
    print(f"3D view written to {out} ({os.path.getsize(out) / 1e6:.1f} MB)")
