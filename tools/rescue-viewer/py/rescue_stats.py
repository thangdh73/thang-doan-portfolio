"""Property statistics for a RESCUE model export (Petrel/RMS binary), by zone and facies.

    python rescue_stats.py <RESCUE folder | main .bin | .zip> [--out DIR]
                           [--cutoff "Porosity>=0.08"] [--cutoff "Perm>=1"]
                           [--zones T2,T3] [--facies-property NAME] [--weight volume|cell]

Writes to DIR (default ./<model>_stats/):
  report.html               self-contained report: tables, histograms, poro-perm crossplot (SVG)
  continuous_stats.csv      per property x zone (and "All"): count, min, P10, P50, P90, max,
                            mean, std, volume-weighted mean, geometric mean (perm-like)
  continuous_by_facies.csv  same, split by facies code
  discrete_stats.csv        per discrete property x zone: cell count, cell %, volume %
  net_stats.csv             per zone: bulk volume, net volume, NTG, net mean porosity,
                            pore volume (only when --cutoff is given)
  summary.json              everything above in one file
Needs Python 3 and NumPy only. Uses rescue_reader.py from the same folder.

Statistics use active cells with a value. Percentiles follow the oil-industry "exceedance"
convention only if --exceedance is given (P10 = high case); by default P10 is the 10th
percentile (low value).
"""
import argparse
import csv
import html
import json
import math
import os
import re
import sys
import tempfile
import zipfile

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from rescue_reader import read_rescue  # noqa: E402

# ---------------------------------------------------------------------------------------------
# input helpers
# ---------------------------------------------------------------------------------------------

def unpack(path):
    """Return a folder holding the RESCUE main file: extracts a .zip safely to a temp folder."""
    if not (os.path.isfile(path) and zipfile.is_zipfile(path)):
        return path
    dest = tempfile.mkdtemp(prefix="rescue_")
    root = os.path.realpath(dest)
    with zipfile.ZipFile(path) as z:
        for m in z.infolist():
            if not os.path.realpath(os.path.join(dest, m.filename)).startswith(root + os.sep):
                raise ValueError(f"unsafe path in zip: {m.filename}")
        z.extractall(dest)
    for d, _, files in os.walk(dest):
        if any(f.lower().endswith(".bin") for f in files):
            return d
    raise FileNotFoundError("no RESCUE .bin file found in the zip")


_CUT = re.compile(r"^\s*(.+?)\s*(>=|<=|>|<)\s*([-+0-9.eE]+)\s*$")


def parse_cutoff(text, names):
    m = _CUT.match(text)
    if not m:
        raise SystemExit(f'cut-off "{text}" must look like "Porosity>=0.08"')
    name, op, val = m.group(1), m.group(2), float(m.group(3))
    match = [n for n in names if n.lower() == name.lower()] or [n for n in names if name.lower() in n.lower()]
    if not match:
        raise SystemExit(f'cut-off property "{name}" not found; properties: {", ".join(names)}')
    return match[0], op, val


def apply_cut(values, op, val):
    with np.errstate(invalid="ignore"):
        return {">=": values >= val, "<=": values <= val, ">": values > val, "<": values < val}[op]


# ---------------------------------------------------------------------------------------------
# geometry: cell bulk volume from the 8 corners
# ---------------------------------------------------------------------------------------------

# six tetrahedra sharing the 0-6 diagonal; corners 0-3 one K face, 4-7 the other,
# both going round (i,j), (i+1,j), (i+1,j+1), (i,j+1)
_TETS = ((0, 1, 2, 6), (0, 2, 3, 6), (0, 3, 7, 6), (0, 7, 4, 6), (0, 4, 5, 6), (0, 5, 1, 6))


def cell_volumes(grid, chunk=20):
    """(nk, nj, ni) bulk volume of each cell (model units cubed), NaN where corners are undefined.

    Corners are read in chunks of K layers (far faster than one call per layer) and the result is
    cached on the grid object, so repeated runs with other cut-offs or zones reuse it.
    """
    cached = getattr(grid, "_cell_volumes", None)
    if cached is not None:
        return cached
    ni, nj, nk = grid.shape
    out = np.full((nk, nj, ni), np.nan, np.float64)
    for k0 in range(0, nk, chunk):
        k1 = min(nk, k0 + chunk)
        c = grid.corners((k0, k1))  # (n, nj, ni, 8, 3)
        X, Y, Z = (np.moveaxis(c[..., i], -1, 0).astype(np.float64) for i in range(3))  # each (8, n, nj, ni)
        v = np.zeros(X.shape[1:])
        for a, b, cc, d in _TETS:
            ux, uy, uz = X[b] - X[a], Y[b] - Y[a], Z[b] - Z[a]
            wx, wy, wz = X[cc] - X[a], Y[cc] - Y[a], Z[cc] - Z[a]
            tx, ty, tz = X[d] - X[a], Y[d] - Y[a], Z[d] - Z[a]
            v += (uy * wz - uz * wy) * tx + (uz * wx - ux * wz) * ty + (ux * wy - uy * wx) * tz
        out[k0:k1] = np.abs(v) / 6.0
    try:
        grid._cell_volumes = out
    except AttributeError:
        pass
    return out


# ---------------------------------------------------------------------------------------------
# statistics
# ---------------------------------------------------------------------------------------------

def is_discrete(grid, name, values):
    if grid.codes(name):
        return True
    v = values[~np.isnan(values)]
    return v.size > 0 and np.all(np.mod(v, 1) == 0) and len(np.unique(v[:200000])) <= 64 and "perm" not in name.lower()


def describe(v, w=None, exceedance=False, log_mean=False):
    v = v.astype(np.float64)
    n = int(v.size)
    if n == 0:
        return dict(count=0)
    p = np.percentile(v, [10, 50, 90])
    if exceedance:
        p = p[::-1]
    d = dict(count=n, min=float(v.min()), p10=float(p[0]), p50=float(p[1]), p90=float(p[2]),
             max=float(v.max()), mean=float(v.mean()), std=float(v.std(ddof=1)) if n > 1 else 0.0)
    if w is not None and np.nansum(w) > 0:
        ok = ~np.isnan(w)
        d["mean_volume_weighted"] = float(np.sum(v[ok] * w[ok]) / np.sum(w[ok]))
    if log_mean:
        pos = v[v > 0]
        d["geometric_mean"] = float(np.exp(np.mean(np.log(pos)))) if pos.size else None
        d["harmonic_mean"] = float(pos.size / np.sum(1.0 / pos)) if pos.size else None
    return d


def compute(model, cutoffs=(), zones=None, facies_property=None, weight="volume", exceedance=False):
    g = model.grids[0]
    ni, nj, nk = g.shape
    act = g.active()
    props = g.properties
    vol = cell_volumes(g) if weight == "volume" else None
    zone_of_k = np.array([g.zone_of_layer(k) or "" for k in range(nk)], dtype=object)
    zone_names = [z["name"] for z in g.zones] or ["all"]
    if zones:
        want = [z.strip().lower() for z in zones]
        zone_names = [z for z in zone_names if z.lower() in want]
        if not zone_names:
            raise SystemExit("none of the requested zones exist; zones are: " + ", ".join(z["name"] for z in g.zones))
    zone_mask = {z: act & (zone_of_k == z)[:, None, None] for z in zone_names}
    groups = [("All", act if not zones else np.logical_or.reduce(list(zone_mask.values())))] + list(zone_mask.items())

    discrete = [n for n in g.property_names if is_discrete(g, n, props[n])]
    continuous = [n for n in g.property_names if n not in discrete]
    if facies_property is None:
        named = [n for n in discrete if g.codes(n)]
        facies_property = next((n for n in named if "facies" in n.lower()), named[0] if named else None)
    elif facies_property not in g.property_names:
        raise SystemExit(f'facies property "{facies_property}" not found')

    res = dict(model=model.name, grid=dict(ni=ni, nj=nj, nk=nk, cells=ni * nj * nk, active=int(act.sum())),
               zones=[dict(name=z["name"], k_top=z["k_top"] + 1, k_bottom=z["k_bottom"] + 1) for z in g.zones],
               weight=weight, percentiles="exceedance (P10 high)" if exceedance else "P10 = 10th percentile",
               continuous=[], continuous_by_facies=[], discrete=[], net=[], crossplot=None, histograms={},
               facies_property=facies_property, cutoffs=[f"{n}{op}{v:g}" for n, op, v in cutoffs])

    for name in continuous:
        a = props[name]
        log = "perm" in name.lower()
        for zn, mask in groups:
            sel = mask & ~np.isnan(a)
            d = describe(a[sel], vol[sel] if vol is not None else None, exceedance, log)
            d.update(property=name, zone=zn, coverage_pct=100.0 * sel.sum() / max(1, mask.sum()))
            res["continuous"].append(d)
        allv = a[groups[0][1] & ~np.isnan(a)]
        if allv.size:
            res["histograms"][name] = _histogram(allv, log)
        if facies_property:
            f = props[facies_property]
            labels = g.codes(facies_property)
            for zn, mask in groups:
                for code in np.unique(f[mask & ~np.isnan(f)]).astype(int):
                    sel = mask & (f == code) & ~np.isnan(a)
                    if sel.sum() == 0:
                        continue
                    d = describe(a[sel], vol[sel] if vol is not None else None, exceedance, log)
                    d.update(property=name, zone=zn, facies_code=int(code), facies=labels.get(int(code), str(code)))
                    res["continuous_by_facies"].append(d)

    for name in discrete:
        a = props[name]
        labels = g.codes(name)
        for zn, mask in groups:
            sel = mask & ~np.isnan(a)
            tot_n = sel.sum()
            tot_v = np.nansum(vol[sel]) if vol is not None else None
            for code in np.unique(a[sel]).astype(int):
                s2 = sel & (a == code)
                row = dict(property=name, zone=zn, code=int(code), label=labels.get(int(code), str(code)),
                           cells=int(s2.sum()), cell_pct=100.0 * s2.sum() / max(1, tot_n))
                if vol is not None:
                    row["volume_pct"] = 100.0 * np.nansum(vol[s2]) / tot_v if tot_v else None
                res["discrete"].append(row)

    if cutoffs:
        poro = next((n for n in continuous if "poro" in n.lower()), None)
        net_mask = np.ones_like(act)
        for n, op, v in cutoffs:
            net_mask &= apply_cut(props[n], op, v)
        for zn, mask in groups:
            defined = mask.copy()
            for n, _, _ in cutoffs:
                defined &= ~np.isnan(props[n])
            net = defined & net_mask
            w = vol if vol is not None else np.ones(act.shape)
            bulk, netv = float(np.nansum(w[defined])), float(np.nansum(w[net]))
            scale = 1e6 if vol is not None else 1.0
            row = dict(zone=zn, cells_with_values=int(defined.sum()), net_cells=int(net.sum()),
                       bulk_volume=bulk / scale, net_volume=netv / scale, ntg=netv / bulk if bulk else None)
            if poro:
                p = props[poro]
                ok = net & ~np.isnan(p)
                row["net_mean_porosity"] = float(np.nansum(p[ok] * w[ok]) / np.nansum(w[ok])) if ok.any() else None
                row["net_pore_volume"] = float(np.nansum(p[ok] * w[ok])) / scale
            res["net"].append(row)

    poro = next((n for n in continuous if "poro" in n.lower()), None)
    perm = next((n for n in continuous if "perm" in n.lower()), None)
    if poro and perm:
        ok = groups[0][1] & ~np.isnan(props[poro]) & ~np.isnan(props[perm]) & (props[perm] > 0)
        x, y = props[poro][ok].astype(np.float64), np.log10(props[perm][ok].astype(np.float64))
        if x.size > 2:
            slope, icpt = np.polyfit(x, y, 1)
            rng = np.random.default_rng(0)
            pick = rng.choice(x.size, min(3000, x.size), replace=False)
            fz = props[facies_property][ok][pick] if facies_property else None
            res["crossplot"] = dict(x_name=poro, y_name=perm, n=int(x.size), r=float(np.corrcoef(x, y)[0, 1]),
                                    fit=f"log10({perm}) = {slope:.3f} * {poro} + {icpt:.3f}",
                                    slope=float(slope), intercept=float(icpt),
                                    x=x[pick].round(4).tolist(), y=y[pick].round(3).tolist(),
                                    facies=None if fz is None else [None if np.isnan(c) else int(c) for c in fz])
    return res


def _histogram(v, log):
    w = np.log10(v[v > 0]) if log else v
    lo, hi = np.percentile(w, [0.5, 99.5]) if w.size else (0, 1)
    if hi <= lo:
        hi = lo + 1
    counts, edges = np.histogram(np.clip(w, lo, hi), bins=30, range=(lo, hi))
    return dict(log=log, edges=edges.tolist(), counts=counts.tolist())


# ---------------------------------------------------------------------------------------------
# output
# ---------------------------------------------------------------------------------------------

def _fmt(x):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return ""
    if isinstance(x, float):
        a = abs(x)
        return f"{x:.4g}" if a < 1e5 else f"{x:.4e}"
    return str(x)


def write_csv(path, rows, cols):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for r in rows:
            w.writerow([_fmt(r.get(c)) for c in cols])


CONT_COLS = ["property", "zone", "count", "coverage_pct", "min", "p10", "p50", "p90", "max", "mean", "std",
             "mean_volume_weighted", "geometric_mean", "harmonic_mean"]
FAC_COLS = ["property", "zone", "facies_code", "facies", "count", "min", "p10", "p50", "p90", "max", "mean", "std",
            "mean_volume_weighted", "geometric_mean"]
DISC_COLS = ["property", "zone", "code", "label", "cells", "cell_pct", "volume_pct"]
NET_COLS = ["zone", "cells_with_values", "net_cells", "bulk_volume", "net_volume", "ntg", "net_mean_porosity", "net_pore_volume"]


def _table(rows, cols, title):
    if not rows:
        return ""
    head = "".join(f"<th>{html.escape(c.replace('_', ' '))}</th>" for c in cols)
    body = "".join("<tr>" + "".join(f"<td>{html.escape(_fmt(r.get(c)))}</td>" for c in cols) + "</tr>" for r in rows)
    return f"<h2>{html.escape(title)}</h2><div class=t><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>"


def _svg_hist(name, h):
    W, H, L, B = 440, 200, 30, 30
    c = h["counts"]
    mx = max(c) or 1
    bw = (W - L - 30) / len(c)
    bars = "".join(f'<rect x="{L + i * bw:.1f}" y="{H - B - (H - B - 10) * n / mx:.1f}" width="{bw - 1:.1f}" '
                   f'height="{(H - B - 10) * n / mx:.1f}" fill="#2a9d8f"/>' for i, n in enumerate(c))
    e = h["edges"]
    lab = (lambda x: f"{10 ** x:.3g}") if h["log"] else (lambda x: f"{x:.3g}")
    ticks = "".join(f'<text x="{L + (W - L - 30) * t:.1f}" y="{H - 10}" text-anchor="middle">{lab(e[0] + (e[-1] - e[0]) * t)}</text>'
                    for t in (0, 0.25, 0.5, 0.75, 1))
    return (f'<figure><svg viewBox="0 0 {W} {H}" role="img" aria-label="Histogram of {html.escape(name)}">'
            f'<line x1="{L}" y1="{H - B}" x2="{W - 30}" y2="{H - B}" stroke="#888"/>{bars}{ticks}</svg>'
            f'<figcaption>{html.escape(name)}{" (log scale)" if h["log"] else ""}, all selected zones</figcaption></figure>')


_CAT = ["#e6194b", "#3cb44b", "#ffe119", "#4363d8", "#f58231", "#911eb4", "#46f0f0", "#f032e6", "#bcf60c", "#008080"]


def _svg_cross(cp, labels):
    W, H, L, B = 460, 320, 50, 36
    xs, ys = cp["x"], cp["y"]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    sx = lambda x: L + (W - L - 12) * (x - x0) / ((x1 - x0) or 1)
    sy = lambda y: H - B - (H - B - 12) * (y - y0) / ((y1 - y0) or 1)
    codes = sorted({c for c in (cp["facies"] or []) if c is not None})
    col = {c: _CAT[i % len(_CAT)] for i, c in enumerate(codes)}
    pts = "".join(f'<circle cx="{sx(x):.1f}" cy="{sy(y):.1f}" r="1.6" fill="{col.get(f, "#2a9d8f") if cp["facies"] else "#2a9d8f"}" fill-opacity=".55"/>'
                  for x, y, f in zip(xs, ys, cp["facies"] or [None] * len(xs)))
    fit = f'<line x1="{sx(x0):.1f}" y1="{sy(cp["slope"] * x0 + cp["intercept"]):.1f}" x2="{sx(x1):.1f}" y2="{sy(cp["slope"] * x1 + cp["intercept"]):.1f}" stroke="#111" stroke-width="1.5"/>'
    ax = (f'<line x1="{L}" y1="{H - B}" x2="{W - 10}" y2="{H - B}" stroke="#888"/><line x1="{L}" y1="10" x2="{L}" y2="{H - B}" stroke="#888"/>'
          f'<text x="{(W + L) / 2}" y="{H - 6}" text-anchor="middle">{html.escape(cp["x_name"])} ({x0:.3g} to {x1:.3g})</text>'
          f'<text x="14" y="{(H - B) / 2}" text-anchor="middle" transform="rotate(-90 14 {(H - B) / 2})">{html.escape(cp["y_name"])} (log, {10 ** y0:.2g} to {10 ** y1:.3g})</text>')
    leg = "".join(f'<span><i style="background:{col[c]}"></i>{html.escape(labels.get(c, str(c)))}</span>' for c in codes)
    return (f'<figure><svg viewBox="0 0 {W} {H}" role="img" aria-label="Porosity-permeability crossplot">{ax}{pts}{fit}</svg>'
            f'<figcaption>{cp["n"]:,} cells with both values ({len(xs):,} plotted). r = {cp["r"]:.3f}. {html.escape(cp["fit"])}</figcaption>'
            f'<div class=leg>{leg}</div></figure>')


def write_report(res, out_dir, labels):
    css = ("body{font:14px/1.45 system-ui,sans-serif;margin:24px;max-width:1200px;color:#111}h1{margin:0 0 4px}"
           "h2{margin:28px 0 8px;font-size:18px}.lede{color:#555}.t{overflow-x:auto}table{border-collapse:collapse;font-size:13px}"
           "th,td{border-bottom:1px solid #ddd;padding:4px 8px;text-align:right;white-space:nowrap}th:nth-child(-n+2),td:nth-child(-n+2){text-align:left}"
           "thead th{background:#f3f5f5;position:sticky;top:0}figure{margin:0}.figs{display:flex;flex-wrap:wrap;gap:20px}"
           "svg{width:100%;max-width:460px;font-size:11px;fill:#444}figcaption{font-size:12px;color:#555}"
           ".leg span{margin-right:10px;font-size:12px}.leg i{display:inline-block;width:10px;height:10px;margin-right:4px;border-radius:2px}")
    g = res["grid"]
    zones = ", ".join(f'{z["name"]} (K {z["k_bottom"]}-{z["k_top"]})' for z in res["zones"])
    figs = "".join(_svg_hist(n, h) for n, h in res["histograms"].items())
    if res["crossplot"]:
        figs += _svg_cross(res["crossplot"], labels)
    notes = (f'Active cells with a value only. Weighting: {res["weight"]}. Percentiles: {res["percentiles"]}. '
             f'Volume-weighted means use cell bulk volume from the corner-point geometry.'
             + (f' Net cut-offs: {", ".join(res["cutoffs"])}.' if res["cutoffs"] else ''))
    doc = (f'<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
           f'<title>{html.escape(res["model"])} – property statistics</title><style>{css}</style></head><body>'
           f'<h1>Property statistics: {html.escape(res["model"])}</h1>'
           f'<p class=lede>{g["ni"]}×{g["nj"]}×{g["nk"]} grid, {g["active"]:,} active cells. Zones: {html.escape(zones)}.</p>'
           f'<p class=lede>{html.escape(notes)}</p><div class=figs>{figs}</div>'
           + _table(res["net"], NET_COLS, "Net-to-gross and pore volume" + (" (volumes in 10⁶ m³, model units)" if res["weight"] == "volume" else " (volumes as cell counts)"))
           + _table(res["continuous"], CONT_COLS, "Continuous properties by zone")
           + _table(res["continuous_by_facies"], FAC_COLS, f'Continuous properties by facies ({res["facies_property"]})')
           + _table(res["discrete"], DISC_COLS, "Discrete properties by zone")
           + "</body></html>")
    with open(os.path.join(out_dir, "report.html"), "w", encoding="utf-8") as f:
        f.write(doc)


def run(path, out_dir=None, cutoffs=(), zones=None, facies_property=None, weight="volume", exceedance=False, model=None):
    """Compute statistics and write the report. Pass an already read model to skip reading it again."""
    if model is None:
        model = read_rescue(unpack(path))
    g = model.grids[0]
    cuts = [parse_cutoff(c, g.property_names) for c in cutoffs]
    res = compute(model, cuts, zones, facies_property, weight, exceedance)
    if out_dir is None:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", model.name or "rescue").strip("_") or "rescue"
        out_dir = os.path.join(os.getcwd(), safe + "_stats")
    os.makedirs(out_dir, exist_ok=True)
    write_csv(os.path.join(out_dir, "continuous_stats.csv"), res["continuous"], CONT_COLS)
    write_csv(os.path.join(out_dir, "continuous_by_facies.csv"), res["continuous_by_facies"], FAC_COLS)
    write_csv(os.path.join(out_dir, "discrete_stats.csv"), res["discrete"], DISC_COLS)
    if res["net"]:
        write_csv(os.path.join(out_dir, "net_stats.csv"), res["net"], NET_COLS)
    labels = g.codes(res["facies_property"]) if res["facies_property"] else {}
    write_report(res, out_dir, labels)
    slim = {k: v for k, v in res.items() if k != "crossplot"}
    if res["crossplot"]:
        slim["crossplot"] = {k: v for k, v in res["crossplot"].items() if k not in ("x", "y", "facies")}
    with open(os.path.join(out_dir, "summary.json"), "w", encoding="utf-8") as f:
        json.dump(slim, f, indent=1)
    return out_dir, res


def print_summary(res):
    print(f'Model {res["model"]}: {res["grid"]["active"]:,} active cells')
    print("| property | zone | count | min | P10 | P50 | P90 | max | mean | vol-wt mean |")
    print("|---|---|---|---|---|---|---|---|---|---|")
    for r in res["continuous"]:
        if r.get("count"):
            print("| " + " | ".join(_fmt(r.get(c)) for c in ("property", "zone", "count", "min", "p10", "p50", "p90", "max", "mean", "mean_volume_weighted")) + " |")
    for r in res["net"]:
        print(f'NTG {r["zone"]}: {_fmt(r["ntg"])}  net mean porosity {_fmt(r.get("net_mean_porosity"))}')
    if res["crossplot"]:
        print(f'Poro-perm: r = {res["crossplot"]["r"]:.3f}; {res["crossplot"]["fit"]}')


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("path", help="RESCUE export folder, its main .bin file, or a .zip of the export")
    ap.add_argument("--out", help="output folder (default ./<model>_stats)")
    ap.add_argument("--cutoff", action="append", default=[], help='net cut-off such as "Porosity>=0.08"; repeat to combine (AND)')
    ap.add_argument("--zones", help="comma-separated zone names to include (default all)")
    ap.add_argument("--facies-property", help="discrete property to split by (default: the facies property with a lookup table)")
    ap.add_argument("--weight", choices=("volume", "cell"), default="volume", help="weight means and NTG by cell bulk volume (default) or cell count")
    ap.add_argument("--exceedance", action="store_true", help="report P10/P90 in the exceedance convention (P10 = high)")
    a = ap.parse_args()
    out, res = run(a.path, a.out, a.cutoff, a.zones.split(",") if a.zones else None, a.facies_property, a.weight, a.exceedance)
    print_summary(res)
    print(f"Report and CSV files written to {out}")
