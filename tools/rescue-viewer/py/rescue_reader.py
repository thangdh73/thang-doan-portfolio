"""Pure-Python reader for RESCUE v37 binary model exports (for example from Petrel).

The byte layout follows the Energistics RESCUE C++ class library v37.8 (RescueModel::UnArchive and
the UnArchive routines of each class). A model is a main file ``name.bin`` plus sub-files
``name.bin.<id>`` holding grid geometry, property arrays and surface/well coordinates.

Usage::

    from rescue_reader import read_rescue
    model = read_rescue(r"D:/1-Projects/New folder/New folder.bin")
    print(model.summary())
    grid = model.grids[0]
    corners = grid.corners()            # (nk, nj, ni, 8, 3) float32, local coordinates
    poro = grid.properties["Porosity"]  # (nk, nj, ni) float32 with NaN where null
    active = grid.active()              # (nk, nj, ni) bool
    well = model.wells["A10"]["xyz"]    # (n, 3) trajectory, local coordinates

Arrays are indexed [k, j, i]; K counts from the base of the model, as RESCUE stores it.
Add ``model.origin`` to local x, y to get project coordinates.

Not supported yet (raises RescueFormatError when met): ASCII and little-endian files, wellbore
logs (samplings), wellbore-cell / surface-cell relationship records, triangulated surfaces,
geobodies, fault intersections, reservoirs and LGR geometry.
"""
from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

__all__ = ["read_rescue", "RescueModel", "RescueFormatError"]

# _RescueObjectType values used in the file (position in the enum in RescueObject.h)
R_RescueArrayByte = 40
R_RescueArrayShort = 41
R_RescueArrayFloat = 43
R_RescueArray2dVector = 51
R_RescueArray3dVector = 52
R_RescueArrayInt = 75
R_RescueLookupString = 37
R_RescueLookupTable = 38

# Pillar ("vertex") types in the geometry file, RescueGeometry::RescueVertexType
R_EQUAL_AXIS, R_UNEQUAL_AXIS, R_COORDINATE_LINE, R_COORDINATE_POLYLINE, R_SPLIT_LINE, R_SPLINE_LINE = range(6)


class RescueFormatError(Exception):
    pass


class _Reader:
    """Big-endian primitive reader matching myfscanf/myfgets in binary mode."""

    def __init__(self, data: bytes, pos: int = 0, int_size: int = 4, version: int = 37, trace=None):
        self.b = data
        self.pos = pos
        self.int_size = int_size
        self.version = version
        self.trace = trace

    def _take(self, n: int) -> bytes:
        if self.pos + n > len(self.b):
            raise RescueFormatError(f"unexpected end of file at byte {self.pos} (wanted {n})")
        if self.trace is not None:
            self.trace.append((self.pos, n))
        v = self.b[self.pos:self.pos + n]
        self.pos += n
        return v

    def i(self) -> int:  # RESCUEINT64 / RESCUEUINT64 written with the file's int size
        if self.int_size == 8:
            return struct.unpack(">q", self._take(8))[0]
        return struct.unpack(">i", self._take(4))[0]

    def i32(self) -> int:
        return struct.unpack(">i", self._take(4))[0]

    def u32(self) -> int:
        return struct.unpack(">I", self._take(4))[0]

    def h(self) -> int:  # RESCUESHORT, also RESCUEBOOL
        return struct.unpack(">h", self._take(2))[0]

    def c(self) -> int:
        return self._take(1)[0]

    def f(self) -> float:
        return struct.unpack(">f", self._take(4))[0]

    def d(self) -> float:
        return struct.unpack(">d", self._take(8))[0]

    def s(self) -> str:
        n = self.h()
        raw = self._take(n) if n > 0 else b""
        return raw.split(b"\0", 1)[0].decode("latin-1")

    def eod(self, handlers=None) -> dict:
        """v37 self-describing trailer: (name, buffer) pairs ending with 'EOD'."""
        out = {}
        if self.version < 37:
            return out
        name = self.s()
        while name != "EOD":
            n = self.i()
            out[name] = self._take(n)
            name = self.s()
        return out

    # arrays ---------------------------------------------------------------
    def floats(self, n: int, compress: bool, dtype=">f4") -> np.ndarray:
        size = np.dtype(dtype).itemsize
        if not compress:
            return np.frombuffer(self._take(n * size), dtype).astype(np.dtype(dtype).newbyteorder("="))
        out = np.empty(n, np.dtype(dtype).newbyteorder("="))
        pos = 0
        while pos < n:
            tag = self.c()
            if tag in (253, 254):
                cnt = self.c() if tag == 253 else self.i()
                out[pos:pos + cnt] = np.frombuffer(self._take(cnt * size), dtype)
            else:
                cnt = self.i() if tag == 255 else tag
                out[pos:pos + cnt] = np.frombuffer(self._take(size), dtype)[0]
            pos += cnt
        return out

    def ints(self, n: int, compress: bool) -> np.ndarray:
        return self.floats(n, compress, ">i4" if self.int_size == 4 else ">i8")


# ---------------------------------------------------------------------------------------------
# object model (only what is needed to navigate and to load the sub-files)
# ---------------------------------------------------------------------------------------------

@dataclass
class GridAxis:
    related_axis_id: int
    low_bound: int
    count: int
    origin: float
    step: float


@dataclass
class Grid:
    id: int
    axes: list


@dataclass
class ArrayHeader:
    kind: int
    name: str
    type: str
    unit: str
    cell_centered: bool
    id: int
    null: float = float("nan")
    lookup_id: int = 0


@dataclass
class Property:
    id: int
    array: ArrayHeader
    geometry_id: int


@dataclass
class Surface:
    id: int
    name: str
    type: int
    ij_surfaces: list
    properties: list


@dataclass
class IJSurface:
    id: int
    grid: Grid
    triplet_id: int
    missing: float


@dataclass
class Wellbore:
    id: int
    name: str
    grid: Grid
    quad_id: int
    missing: float


@dataclass
class GeometryUnit:
    id: int
    unit_id: int
    top: int
    bottom: int


@dataclass
class Geometry:
    id: int
    grid: Grid
    units: list
    properties: list
    lgr_type: int = 0
    lgr_grid_type: int = 0


@dataclass
class Unit:
    id: int
    name: str


@dataclass
class Horizon:
    id: int
    name: str
    surfaces: list = field(default_factory=list)


@dataclass
class BlockUnit:
    id: int
    block_id: int
    unit_id: int
    geometries: list


@dataclass
class Block:
    id: int
    name: str
    block_units: list


class _MainParser:
    def __init__(self, r: _Reader):
        self.r = r

    # -- small helpers --
    def grid(self) -> Grid:
        r = self.r
        gid = r.i()
        if r.version < 32:
            r.f()
        r.i()  # display orientation
        n = r.i()
        axes = []
        for _ in range(n):
            axes.append(GridAxis(r.i(), r.i(), r.i(), r.f(), r.f()))
            r.eod()
        if 5 <= r.version < 32:
            if r.i() == 1:
                self.vertex()
        r.eod()
        return Grid(gid, axes)

    def vertex(self):
        r = self.r
        name = r.s()
        x, y, z = r.d(), r.d(), r.d()
        if r.i() == 1:
            self.coordinate_system()
        r.eod()
        return dict(name=name, x=x, y=y, z=z)

    def coordinate_system(self):
        r = self.r
        cs = {}
        if r.version >= 20:
            cs["id"] = r.i()
        cs["name"] = r.s()
        cs["orientation"] = r.i()
        cs["axes"] = []
        for _ in range(3):
            aid = r.i()
            cs["axes"].append(dict(id=aid, name=r.s(), unit=r.s()))
            r.eod()
        cs["vertex"] = self.vertex() if r.i() == 1 else None
        if r.version >= 6:
            cs["projection"] = dict(insys=r.i(), inzone=r.i(), inunit=r.i(), insph=r.i(),
                                    params=[r.d() for _ in range(8)])
        extra = r.eod()
        if "epsgId" in extra:
            cs["epsg"] = _Reader(extra["epsgId"], int_size=r.int_size).i()
        return cs

    def color(self):
        r = self.r
        name = r.s()
        rgb = (r.f(), r.f(), r.f())
        r.eod()
        return name, rgb

    def color_table(self):
        r = self.r
        tid, role = r.i(), r.i()
        r.eod()
        return dict(id=tid, role=role)

    def rch(self) -> str:
        n = self.r.i()
        return self.r.s() if n > 0 else ""

    def history(self):
        r = self.r
        r.i(); self.rch(); self.rch(); self.rch()
        for _ in range(r.i()):
            r.i()
        for _ in range(2):
            for _ in range(r.i()):
                r.i(); r.i()
        r.eod()

    def array_header(self, kind) -> ArrayHeader:
        r = self.r
        a = ArrayHeader(kind, r.s(), r.s(), r.s(), bool(r.h()), r.i() if r.version >= 12 else 0)
        if kind == R_RescueArrayByte:
            r.eod()
            a.null = r.c()
            a.lookup_id = r.i()
        elif kind == R_RescueArrayFloat or kind not in (R_RescueArrayShort, R_RescueArrayInt, R_RescueArray2dVector, R_RescueArray3dVector):
            a.kind = R_RescueArrayFloat
            r.eod()
            a.null = r.f()
        else:
            raise RescueFormatError(f"property array type {kind} is not supported yet")
        return a

    def prop(self) -> Property:
        r = self.r
        pid = r.i() if r.version >= 11 else 0
        if r.version >= 21:
            r.h()  # locked
        type_flag = 1
        if r.version >= 20:
            type_flag = r.i()
            if r.version >= 27:
                r.i()  # attached to
            if type_flag == 3:
                r.h()  # triangulated surface
                if r.version >= 21:
                    if r.version < 27:
                        r.i()
                    r.i()
        kind = r.i()
        if r.version >= 23 and type_flag == 3:
            r.i()  # ij surface id
        arr = self.array_header(kind)
        geom_id = r.i() if (r.version >= 18 and type_flag not in (3, 4)) else 0
        if r.version >= 20 and r.i() == 1:
            self.color_table()
        r.eod()
        return Property(pid, arr, geom_id)

    def props(self):
        return [self.prop() for _ in range(self.r.i())]

    def time_step_group(self):
        r = self.r
        tid, name = r.i(), r.s()
        if r.version >= 21:
            r.h()
        prop_ids = [r.i() for _ in range(r.i())]
        r.eod()
        return dict(id=tid, name=name, property_ids=prop_ids)

    def property_group(self):
        r = self.r
        gid, name = r.i(), r.s()
        if r.version >= 21:
            r.h()
        bu = r.i()  # block unit id
        steps = [self.time_step_group() for _ in range(r.i())]
        r.eod()
        return dict(id=gid, name=name, block_unit_id=bu, time_steps=steps)

    def property_groups(self):
        return [self.property_group() for _ in range(self.r.i())]

    def geometry_unit(self):
        r = self.r
        g = GeometryUnit(r.i(), r.i(), r.i(), r.i())
        r.eod()
        return g

    def geometry(self) -> Geometry:
        r = self.r
        gid = r.i()
        grid = self.grid()
        units = [self.geometry_unit() for _ in range(r.i())]
        props = self.props()
        g = Geometry(gid, grid, units, props)
        if r.version >= 33:
            r.i()  # reference id
            g.lgr_type = r.i()
            g.lgr_grid_type = r.i()
            for _ in range(6):
                r.i()
            for _ in range(3):
                n = r.i()
                if n > 0:
                    r.floats(n, True, ">f8" if r.version >= 36 else ">f4")
            for _ in range(r.i()):
                self.geometry()  # LGRs, ignored for now
        r.eod()
        return g

    def macro_volume(self):
        r = self.r
        if r.version >= 20:
            r.i()
        for _ in range(r.i()):
            r.i()
        if r.i() != 0:
            raise RescueFormatError("block-unit sides are not supported yet")
        r.eod()

    def block_unit(self) -> BlockUnit:
        r = self.r
        bid, block_id, unit_id = r.i(), r.i(), r.i()
        r.i(), r.i()  # surfaces above / below
        for _ in range(r.i()):
            r.i()
        geoms = [self.geometry() for _ in range(r.i())]
        for _ in range(r.i()):
            self.macro_volume()
        if r.version >= 22 and r.i() == 1:
            self.color()
        r.eod()
        return BlockUnit(bid, block_id, unit_id, geoms)

    def bu_horizon_surface(self) -> Surface:
        stype, props, ijs = self.surface_common()
        r = self.r
        sid, above, below = r.i(), r.i(), r.i()
        r.eod()
        s = Surface(sid, "", stype, ijs, props)
        s.unit_above_id, s.unit_below_id = above, below
        return s

    def triplet_header(self):
        r = self.r
        missing = r.f()
        tid = r.i()
        return tid, missing

    def ij_surface(self) -> IJSurface:
        r = self.r
        sid = r.i()
        grid = self.grid()
        tid, missing = self.triplet_header()
        r.eod()  # triplet array trailer
        r.eod()  # ij surface trailer
        return IJSurface(sid, grid, tid, missing)

    def surface_common(self):
        r = self.r
        stype = r.i()
        if r.i() == 1:
            self.color()
        props = self.props()
        self.property_groups()
        if r.i() == 1:
            raise RescueFormatError("triangulated surfaces are not supported yet")
        ijs = [self.ij_surface() for _ in range(r.i())]
        r.eod()
        return stype, props, ijs

    def section(self) -> Surface:
        stype, props, ijs = self.surface_common()
        r = self.r
        sid, name = r.i(), r.s()
        r.eod()
        return Surface(sid, name, stype, ijs, props)

    def wellbore(self) -> Wellbore:
        r = self.r
        grid = self.grid()
        wid = r.i()
        missing = r.f()
        qid = r.i()
        r.eod()
        name = r.s()
        if r.i() != 0:
            raise RescueFormatError("wellbore samplings (logs) are not supported yet")
        if r.i() != 0:
            raise RescueFormatError("wellbore-surface intersections are not supported yet")
        r.eod()
        return Wellbore(wid, name, grid, qid, missing)

    def lookup(self):
        r = self.r
        lid, name = r.i(), r.s()
        items = []
        for _ in range(r.i()):
            flag = r.i()
            if flag == 0:
                items.append(None)
            elif flag == R_RescueLookupString:
                r.i(); items.append(r.s()); r.eod()
            elif flag == R_RescueLookupTable:
                r.i(); rows = r.i()
                items.append(r.floats(rows * 2, False).reshape(rows, 2) if rows else np.zeros((0, 2), np.float32)); r.eod()
            else:
                raise RescueFormatError(f"lookup item type {flag} is not supported")
        r.eod()
        return dict(id=lid, name=name, items=items)

    def empty_set(self, what):
        n = self.r.i()
        if n:
            raise RescueFormatError(f"{what} ({n}) are not supported yet")

    def parse(self):
        r = self.r
        m = {}
        m["main_file_version"] = r.i() if r.version >= 14 else 0
        m["name"] = r.s()
        m["coordinate_system"] = self.coordinate_system()
        units = []
        for _ in range(r.i()):
            uid, name = r.i(), r.s()
            self.property_groups()
            r.eod()
            units.append(Unit(uid, name))
        blocks = []
        for _ in range(r.i()):
            bid, name = r.i(), r.s()
            bus = [self.block_unit() for _ in range(r.i())]
            r.eod()
            blocks.append(Block(bid, name, bus))
        horizons = []
        for _ in range(r.i()):
            hid, name = r.i(), r.s()
            surfs = [self.bu_horizon_surface() for _ in range(r.i())]
            r.eod()
            horizons.append(Horizon(hid, name, surfs))
        wells = [self.wellbore() for _ in range(r.i())]
        sections = [self.section() for _ in range(r.i())]
        self.empty_set("reference surfaces")
        lookups = [self.lookup() for _ in range(r.i())]
        nv = r.i()
        pairs = {}
        for _ in range(nv):
            k = self.rch(); pairs[k] = self.rch()
        self.empty_set("model property groups")
        for _ in range(r.i()):
            self.history()
        for _ in range(r.i()):
            self.rch()
            self.color_table()
        r.eod()  # colour table list trailer
        self.empty_set("geobodies")
        self.empty_set("event descriptions")
        self.empty_set("fault intersections")
        m["rotation"] = r.f()
        geoms = [self.geometry() for _ in range(r.i())]
        local_groups = self.property_groups()
        self.empty_set("reservoirs")
        order = [(r.i(), r.i()) for _ in range(r.i())]
        r.eod()  # logical order trailer
        r.eod()  # model trailer
        m.update(property_groups=local_groups, lookups=lookups, units=units, blocks=blocks, horizons=horizons, wells=wells, sections=sections,
                 name_values=pairs, geometries=geoms, logical_order=order, end=r.pos)
        return m


def _detect_int_size(data: bytes) -> int:
    tail = data[-90:]
    k = tail.find(b"written by code version ")
    if k < 0:
        return 4
    marker = tail[k - 22:k - 2]
    first = marker[0]
    if first == 1:
        return 4
    if first == 0:
        return 8
    if first == 4:
        raise RescueFormatError("little-endian RESCUE files are not supported yet")
    return 4


def parse_main(path: str, trace=None) -> dict:
    data = open(path, "rb").read()
    version = data[0]
    if data[1:18] != b"Rescue Model File":
        raise RescueFormatError("not a binary RESCUE model file (ASCII files are not supported yet)")
    r = _Reader(data, 18, _detect_int_size(data), version, trace)
    return _MainParser(r).parse()


# ---------------------------------------------------------------------------------------------
# sub-files
# ---------------------------------------------------------------------------------------------

def _open_sub(base: str, ident: int, magic: bytes, int_size: int, version: int, trace=None) -> tuple:
    path = f"{base}.{ident}"
    data = open(path, "rb").read()
    if data[1:1 + len(magic)] != magic:
        raise RescueFormatError(f"{os.path.basename(path)} is not a {magic.decode()}")
    file_version = data[0]
    r = _Reader(data, 1 + len(magic), int_size, version, trace)
    return r, file_version


class _SplinePillar:
    """RescuePillar: control points + cubic spline in x(z), y(z), and z per node (per direction)."""

    def __init__(self, r: _Reader, compress: bool):
        n = r.i()
        self.pts = np.array([(r.f(), r.f(), r.f()) for _ in range(n)], np.float32).reshape(-1, 3)
        nc = r.i()
        coef = np.array([(r.f(), r.f(), r.f()) for _ in range(nc * 2)], np.float32).reshape(-1, 3)
        self.xcoef, self.ycoef = coef[:nc], coef[nc:]
        self.trunc = []
        for _ in range(2):
            if r.i() == 1:
                self.trunc.append((r.i(), r.i(), r.i(), r.f())); r.eod()
            else:
                self.trunc.append(None)
        self.vertical = bool(r.h())
        zc = r.i()
        dc = r.i() if r.version >= 35 else (1 if zc > 0 else 0)
        self.z = np.stack([r.floats(zc, compress) for _ in range(dc)]) if zc > 0 else None
        r.eod()

    def xyz_at(self, z: np.ndarray) -> np.ndarray:
        """RescuePillar::getRefByZ for an array of z values (float32 arithmetic)."""
        with np.errstate(all="ignore"):  # unused nodes carry FLT_MAX z values
            return self._xyz_at(np.asarray(z, np.float32))

    def _xyz_at(self, z: np.ndarray) -> np.ndarray:
        out = np.empty(z.shape + (3,), np.float32)
        out[..., 2] = z
        p = self.pts
        if len(p) == 2:
            if self.vertical:
                out[..., 0], out[..., 1] = p[0, 0], p[0, 1]
            else:
                t = ((z - p[0, 2]) / (p[1, 2] - p[0, 2])).astype(np.float32)
                out[..., 0] = p[0, 0] + (p[1, 0] - p[0, 0]) * t
                out[..., 1] = p[0, 1] + (p[1, 1] - p[0, 1]) * t
            return out
        zs = p[:, 2]
        # interior: segment i with zs[i] < z <= zs[i+1]
        i = np.clip(np.searchsorted(zs, z, side="left") - 1, 0, len(p) - 2)
        dz = (z - zs[i]) / (zs[i + 1] - zs[i])
        for a, coef in ((0, self.xcoef), (1, self.ycoef)):
            b, c, d = coef[i, 0], coef[i, 1], coef[i, 2]
            out[..., a] = p[i, a] + (b + (c + d * dz) * dz) * dz
        lo, hi = z <= zs[0], z >= zs[-1]
        for mask, k, seg, end in ((lo, 0, 0, 0.0), (hi, len(p) - 1, len(p) - 2, 1.0)):
            if not mask.any():
                continue
            Dz = zs[seg + 1] - zs[seg]
            tx = (self.xcoef[seg, 0] + (2 * self.xcoef[seg, 1] + 3 * self.xcoef[seg, 2] * end) * end) / Dz
            ty = (self.ycoef[seg, 0] + (2 * self.ycoef[seg, 1] + 3 * self.ycoef[seg, 2] * end) * end) / Dz
            ln = np.sqrt(tx * tx + ty * ty + 1)
            t = (z[mask] - zs[k]) / (1 / ln)
            out[mask, 0] = p[k, 0] + tx / ln * t
            out[mask, 1] = p[k, 1] + ty / ln * t
        return out


class _GeometryData:
    """Pillar geometry of one corner-point grid (RescueGeometry::UnArchiveData)."""

    def __init__(self, r: _Reader, file_version: int, grid: Grid):
        if file_version >= 3:
            r.i()  # main file version
        self.missing = r.f()
        ni, nj, nk = r.i(), r.i(), r.i()
        self.n_nodes = (ni, nj, nk)
        compress = file_version > 1
        self.pillar_type = np.zeros((ni, nj), np.int8)
        self.lines = {}   # (i, j) -> (top xyz, bottom xyz, middle z array)
        self.zstack = {}  # (i, j) -> z per node
        self.split = {}   # (i, j) -> (nk, 8, 3) node positions seen from each adjacent cell
        self.pillars = {}  # (i, j) -> _SplinePillar (Petrel listric/curved pillars)
        for i in range(ni):
            for j in range(nj):
                t = r.i()
                self.pillar_type[i, j] = t
                if t == R_EQUAL_AXIS:
                    continue
                if t == R_UNEQUAL_AXIS:
                    self.zstack[i, j] = r.floats(nk, compress); r.eod()
                elif t == R_COORDINATE_LINE:
                    top = (r.f(), r.f(), r.f()); bot = (r.f(), r.f(), r.f())
                    mid = r.floats(r.i(), compress); r.eod()
                    self.lines[i, j] = (top, bot, mid)
                elif t == R_SPLIT_LINE:
                    self.split[i, j] = r.floats(nk * 24, compress).reshape(nk, 8, 3); r.eod()
                elif t == R_SPLINE_LINE:
                    self.pillars[i, j] = _SplinePillar(r, compress)
                else:
                    raise RescueFormatError(f"pillar type {t} at ({i},{j}) is not supported yet")
        self.surface_cells = self._cells(r, "surface")
        self.wellbore_cells = self._cells(r, "wellbore")
        self.k_layer_ids = [r.i() for _ in range(nk)]
        self.ref_surface_ids = (r.i(), r.i())
        r.f(), r.f(), r.f()  # offsets, thickness
        r.i()  # on/off lap
        count, width = r.i(), r.i32()
        per_int = 32 // width
        words = np.frombuffer(r._take((count // per_int + 1) * 4), ">u4").astype(np.uint32)
        r.eod()
        shifts = (np.arange(count) % per_int) * width
        self.cell_status = ((words[np.arange(count) // per_int] >> shifts) & ((1 << width) - 1)).astype(np.uint8)
        self.grid = grid

    def _cells(self, r, what):
        n = r.i()
        if n:
            raise RescueFormatError(f"{what}-cell relationships ({n}) are not supported yet")
        return []

    def _tables(self):
        """Base node table (ni, nj, nk, 3) plus per-corner overrides for split/multi-direction pillars."""
        if getattr(self, "_cache", None) is not None:
            return self._cache
        ni, nj, nk = self.n_nodes
        ax = self.grid.axes
        val = lambda a, n: np.float32(a.origin) + (np.arange(n) - a.low_bound).astype(np.float32) * np.float32(a.step)
        base = np.empty((ni, nj, nk, 3), np.float32)
        base[..., 0] = val(ax[0], ni)[:, None, None]
        base[..., 1] = val(ax[1], nj)[None, :, None]
        base[..., 2] = val(ax[2], nk)[None, None, :]
        corner_override = {}  # (i, j) -> (8, nk, 3): position used for cell-corner c
        for (i, j), z in self.zstack.items():
            base[i, j, :, 2] = z
        for (i, j), (top, bot, mid) in self.lines.items():
            top = np.float32(top); bot = np.float32(bot)
            z = np.concatenate([[top[2]], mid, [bot[2]]]).astype(np.float32)
            dz = bot[2] - top[2]
            ratio = (z - top[2]) / dz if dz != 0 else np.zeros_like(z)
            base[i, j, :, 0] = top[0] + (bot[0] - top[0]) * ratio
            base[i, j, :, 1] = top[1] + (bot[1] - top[1]) * ratio
            base[i, j, :, 2] = z
            base[i, j, 0] = top; base[i, j, -1] = bot
        for (i, j), p in self.pillars.items():
            if p.z is None:
                continue
            xyz = p.xyz_at(p.z)  # (dirs, nk, 3)
            base[i, j] = xyz[0]
            if xyz.shape[0] > 1:
                corner_override[i, j] = np.stack([xyz[c] if c < xyz.shape[0] else xyz[0] for c in range(8)])
        self._cache = (base, corner_override)
        return self._cache

    def node_xyz(self) -> np.ndarray:
        """(ni, nj, nk, 3) position of every pillar node (first direction where nodes are split)."""
        return self._tables()[0]

    def corners(self, k_range=None) -> np.ndarray:
        """(nk, nj, ni, 8, 3) cell corners in local coordinates, same order as RescueGeometry::Values.

        Corners 0-3 lie on the cell's lower-K face and 4-7 on its upper-K face, going round
        (i, j), (i+1, j), (i+1, j+1), (i, j+1).  k_range=(k0, k1) limits the layers returned.
        """
        ni, nj, nk = self.n_nodes
        ks = np.arange(nk - 1) if k_range is None else np.arange(*k_range)
        base, override = self._tables()
        out = np.empty((len(ks), nj - 1, ni - 1, 8, 3), np.float32)
        I, J = np.meshgrid(np.arange(ni - 1), np.arange(nj - 1), indexing="xy")
        for c in range(8):
            cc = c % 4
            di, dj, dk = int(cc in (1, 2)), int(cc in (2, 3)), int(c >= 4)
            out[:, :, :, c, :] = base[I + di, J + dj][:, :, ks + dk, :].transpose(2, 0, 1, 3)
        for c in range(8):
            cc = c % 4
            di, dj, dk = int(cc in (1, 2)), int(cc in (2, 3)), int(c >= 4)
            for (pi, pj), a in override.items():
                ci, cj = pi - di, pj - dj
                if 0 <= ci < ni - 1 and 0 <= cj < nj - 1:
                    out[:, cj, ci, c, :] = a[c, ks + dk, :]
            for (pi, pj), a in self.split.items():
                ci, cj = pi - di, pj - dj
                if 0 <= ci < ni - 1 and 0 <= cj < nj - 1:
                    ndx = (0 if pi == ci else 2) + (0 if pj == cj else 1) + (4 if c >= 4 else 0)
                    out[:, cj, ci, c, :] = a[ks + dk, ndx, :]
        out[~(np.abs(out) < 1e20)] = np.nan  # unused nodes hold FLT_MAX-derived values
        return out

    def status(self) -> np.ndarray:
        """(nk, nj, ni) RESCUE cell status: 0 active, 1 inactive, 2 truncated, 3 inactivated by pillar."""
        ni, nj, nk = self.n_nodes
        k, j, i = np.meshgrid(np.arange(nk - 1), np.arange(nj - 1), np.arange(ni - 1), indexing="ij")
        return self.cell_status[(i * nj + j) * nk + k]

    def active(self) -> np.ndarray:
        """(nk, nj, ni) bool, True where the cell status is ACTIVE."""
        return self.status() == 0


def _read_property(base, arr: ArrayHeader, int_size, version, n_cells, trace=None) -> np.ndarray:
    r, fv = _open_sub(base, arr.id, b"Rescue Property File", int_size, version, trace)
    if fv >= 2:
        r.i()  # array version
    n = r.i()
    if arr.kind == R_RescueArrayByte:
        v = np.frombuffer(r._take(n), np.uint8).astype(np.float32)
    else:
        v = r.floats(n, fv > 1).astype(np.float32)
    bad = v == np.float32(arr.null)
    if arr.kind != R_RescueArrayByte:
        bad |= ~np.isfinite(v) | (np.abs(v) > 1e30)
    v[bad] = np.nan
    return v


def _read_triplet(base, ident, int_size, version, quad=False, trace=None) -> np.ndarray:
    r, fv = _open_sub(base, ident, b"Rescue Triplet File", int_size, version, trace)
    r.i()  # array version
    cols = []
    for _ in range(3):
        n = r.i()
        cols.append(r.floats(n, fv > 1) if n else None)
    if fv >= 3:
        inodes = r.i()
        if inodes > 0:
            jn = r.i()
            for _ in range(inodes * jn):
                if r.i():
                    r.floats(12, fv > 1); r.eod()
    r.eod()
    if quad and r.version >= 30:
        n = r.i()
        cols.append(r.floats(n, True) if n else None)
    return cols


# ---------------------------------------------------------------------------------------------
# public API
# ---------------------------------------------------------------------------------------------

class GridModel:
    """One corner-point grid (a RESCUE global geometry)."""

    def __init__(self, model: "RescueModel", geom: Geometry):
        self._m, self._g = model, geom
        self.id = geom.id
        n = [a.count for a in geom.grid.axes]
        self.node_shape = tuple(n)                      # (ni, nj, nk) pillar nodes
        self.shape = (n[0] - 1, n[1] - 1, n[2] - 1)     # (ni, nj, nk) cells
        units = {u.id: u.name for u in model.units}
        self.zones = [dict(name=units.get(u.unit_id, f"unit {u.unit_id}"), k_top=u.top, k_bottom=u.bottom)
                      for u in sorted(geom.units, key=lambda u: -u.top)]
        self.property_names = [p.array.name for p in geom.properties]
        self._props = {}
        self._data = None

    def _geometry(self) -> _GeometryData:
        if self._data is None:
            r, fv = _open_sub(self._m.path, self.id, b"Rescue Geometry File", self._m._int_size, self._m.version)
            self._data = _GeometryData(r, fv, self._g.grid)
        return self._data

    def corners(self, k_range=None) -> np.ndarray:
        """Cell corners, shape (nk, nj, ni, 8, 3), local x, y, z in model units. Arrays index [k, j, i]."""
        return self._geometry().corners(k_range)

    def status(self) -> np.ndarray:
        return self._geometry().status()

    def active(self) -> np.ndarray:
        return self._geometry().active()

    @property
    def properties(self) -> dict:
        """Property name -> (nk, nj, ni) float32 array with NaN for null cells (loaded on first use)."""
        ni, nj, nk = self.shape
        for p in self._g.properties:
            if p.array.name not in self._props:
                v = _read_property(self._m.path, p.array, self._m._int_size, self._m.version, ni * nj * nk)
                self._props[p.array.name] = v.reshape(nk, nj, ni) if p.array.cell_centered else v
        return self._props

    def codes(self, name: str) -> dict:
        """Code -> label for a discrete property that has a RESCUE lookup table (e.g. facies names)."""
        p = next(p for p in self._g.properties if p.array.name == name)
        lk = next((l for l in self._m._lookups if l["id"] == p.array.lookup_id), None)
        if lk is None:
            return {}
        labels = {i: v for i, v in enumerate(lk["items"]) if isinstance(v, str)}
        if all(v == f"Byte {i}" for i, v in labels.items()):
            return {}  # Petrel's generic byte table carries no names
        return labels

    def zone_of_layer(self, k: int) -> Optional[str]:
        return next((z["name"] for z in self.zones if z["k_bottom"] <= k <= z["k_top"]), None)


class RescueModel:
    """A RESCUE model read from disk. Coordinates are local; add ``origin`` for project coordinates."""

    def __init__(self, path: str):
        self.path = path
        data = open(path, "rb").read()
        self._int_size = _detect_int_size(data)
        m = parse_main(path)
        self.version = data[0]
        self.name = m["name"]
        cs = m["coordinate_system"]
        v = cs.get("vertex") or {}
        self.origin = (v.get("x", 0.0), v.get("y", 0.0), v.get("z", 0.0))
        self.coordinate_system = cs
        self.units = m["units"]
        self.blocks = m["blocks"]
        self._lookups = m["lookups"]
        self.name_values = m["name_values"]
        self.grids = [GridModel(self, g) for g in m["geometries"]]
        for b in self.blocks:
            for bu in b.block_units:
                self.grids += [GridModel(self, g) for g in bu.geometries]
        self.wells = {}
        for w in m["wells"]:
            cols = _read_triplet(path, w.quad_id, self._int_size, self.version, quad=True)
            xyz = np.stack(cols[:3], 1) if cols[0] is not None else np.zeros((0, 3), np.float32)
            md = cols[3] if len(cols) > 3 and cols[3] is not None else None
            self.wells[w.name] = dict(xyz=xyz, md=md)
        self.faults = {s.name: [self._surface(ij) for ij in s.ij_surfaces] for s in m["sections"]}
        self.horizons = {h.name: [self._surface(ij) for s in h.surfaces for ij in s.ij_surfaces] for h in m["horizons"]}

    def _surface(self, ij: IJSurface) -> np.ndarray:
        ni, nj = ij.grid.axes[0].count, ij.grid.axes[1].count
        cols = _read_triplet(self.path, ij.triplet_id, self._int_size, self.version)
        xyz = np.stack(cols[:3], 1).reshape(nj, ni, 3).astype(np.float32)
        xyz[(np.abs(xyz) > 1e30).any(-1) | (xyz == np.float32(ij.missing)).any(-1)] = np.nan
        return xyz

    def summary(self) -> str:
        lines = [f"RESCUE model '{self.name}' (file version {self.version})",
                 f"  origin (model vertex): {self.origin}"]
        for g in self.grids:
            ni, nj, nk = g.shape
            lines.append(f"  grid {g.id}: {ni} x {nj} x {nk} cells; properties: {', '.join(g.property_names)}")
            lines.append("    zones: " + ", ".join(f"{z['name']} (K {z['k_bottom'] + 1}-{z['k_top'] + 1})" for z in g.zones))
        lines.append(f"  wells: {len(self.wells)}  faults: {len(self.faults)}  horizons: {len(self.horizons)}")
        return "\n".join(lines)


def read_rescue(path: str) -> RescueModel:
    """Read a binary RESCUE v37 model. ``path`` is the main file (e.g. ``Model.bin``) or its folder."""
    if os.path.isdir(path):
        mains = [f for f in os.listdir(path) if f.endswith(".bin") and os.path.isfile(os.path.join(path, f))]
        if len(mains) != 1:
            raise RescueFormatError(f"expected one .bin main file in {path}, found {mains}")
        path = os.path.join(path, mains[0])
    return RescueModel(path)
