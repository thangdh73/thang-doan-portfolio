"""Browser entry points: read a RESCUE export written into Pyodide's file system."""
import base64
import io
import json
import os
import sys
import zipfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rescue_reader import read_rescue  # noqa: E402
from render_rescue_3d import build_data, unpack  # noqa: E402

_folder = {}


def run(path, layer_step=3):
    """Build the 3D view data for the export at path (folder, main .bin or .zip)."""
    folder = unpack(path)
    _folder["path"] = folder
    model = read_rescue(folder)
    _folder["model"] = model  # kept so statistics reuse it (and its cached cell volumes)
    data = build_data(model, layer_step=layer_step)
    data["summary"] = model.summary()
    return json.dumps(data, separators=(",", ":"))


def stats(cutoffs="", zones="", weight="volume", exceedance=False):
    """Run rescue_stats on the model loaded by run(); returns the report HTML and a zip of all outputs."""
    import rescue_stats
    if "path" not in _folder:
        raise ValueError("load a model first")
    cuts = [c.strip() for c in cutoffs.replace(",", ";").split(";") if c.strip()]
    zl = [z for z in zones.split(",") if z.strip()] or None
    out = "/tmp/rescue_stats_out"
    if os.path.isdir(out):
        for f in os.listdir(out):
            os.remove(os.path.join(out, f))
    import time
    t0 = time.perf_counter()
    if weight == "volume" and _folder.get("model") is not None:
        rescue_stats.cell_volumes(_folder["model"].grids[0])  # cached after the first run
    t1 = time.perf_counter()
    out, res = rescue_stats.run(_folder["path"], out, cuts, zl, None, weight, bool(exceedance), model=_folder.get("model"))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(os.listdir(out)):
            z.write(os.path.join(out, f), f)
    report = open(os.path.join(out, "report.html"), encoding="utf-8").read()
    t2 = time.perf_counter()
    return json.dumps(dict(report=report, zip=base64.b64encode(buf.getvalue()).decode(),
                           timing=dict(volumes=t1 - t0, stats=t2 - t1)))
