"""Browser entry point: read a RESCUE export written into Pyodide's file system and build the 3D view data."""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from rescue_reader import read_rescue  # noqa: E402
from render_rescue_3d import build_data, unpack  # noqa: E402


def run(path, layer_step=3):
    model = read_rescue(unpack(path))
    data = build_data(model, layer_step=layer_step)
    data["summary"] = model.summary()
    return json.dumps(data, separators=(",", ":"))
