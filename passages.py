"""Compass-style 3D passage quads from survey data, and input loading for spelunca.

Each drawn shot becomes one POLYGONZ quad with the vertex order Compass uses in
its 3D passage shapefile export:

    [from-left, to-left, to-right, from-right, from-left]

with z = [z_from, z_to, z_to, z_from, z_from] (elevation, feet). Walls are offset
horizontally by Left/Right perpendicular to the shot. Where one shot continues
straight on from the previous one in the same survey, the two shots' offsets are
averaged, so the shared edge lies across the bisector, (L+R)*cos(turn/2) wide.

PassageReader mimics the parts of shapefile.Reader that spelunca.py uses (bbox,
zbox, iterShapeRecords, context manager), so the renderer is source-agnostic.
"""
from __future__ import annotations

import io
import math
import os
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pyproj
import shapefile

import survey_reader

SHAPEFILE_ENCODING = "ISO8859-1"
SPELEODB_PREFIX = "speleodb:"


@dataclass
class PassageShape:
    points: list[tuple[float, float]]
    z: list[float]
    shapeType: int = shapefile.POLYGONZ
    parts: tuple[int, ...] = (0,)


@dataclass
class PassageRecord:
    shape: PassageShape
    record: dict


def _left(heading_deg: float) -> tuple[float, float]:
    a = math.radians(heading_deg)
    return -math.cos(a), math.sin(a)


def _mean_left(a: float, b: float) -> tuple[float, float]:
    (ax, ay), (bx, by) = _left(a), _left(b)
    return (ax + bx) / 2, (ay + by) / 2


def _widen(left: float, right: float, min_width: float) -> tuple[float, float]:
    short = min_width - (left + right)
    return (left + short / 2, right + short / 2) if short > 0 else (left, right)


# Compass's 3D passage export draws an end whose Left and Right are both zero or
# missing 4 ft wide (2 ft each side): every such end in MBSP_3Dpas.zip measures 4.0 ft.
COMPASS_ZERO_LRUD_WIDTH = 4.0


def _zero_lrud(left: float, right: float, zero_width: float) -> tuple[float, float]:
    if left == 0 and right == 0:
        return zero_width / 2, zero_width / 2
    return left, right


def build_passages(cave: survey_reader.Cave, min_width: float = 0.0,
                   zero_width: float = COMPASS_ZERO_LRUD_WIDTH) -> list[PassageRecord]:
    st = cave.stations
    drawn = [s for s in cave.shots if s.drawn and s.from_key in st and s.to_key in st]

    def heading(s) -> float:
        a, b = st[s.from_key], st[s.to_key]
        dx, dy = b.x - a.x, b.y - a.y
        if math.hypot(dx, dy) > 1e-6:
            return math.degrees(math.atan2(dx, dy)) % 360.0
        return s.azimuth or 0.0  # vertical shot: Compass uses the azimuth field

    headings = [heading(s) for s in drawn]
    out: list[PassageRecord] = []
    for i, s in enumerate(drawn):
        prev_ok = i > 0 and drawn[i - 1].survey == s.survey and drawn[i - 1].to_key == s.from_key
        next_ok = (i + 1 < len(drawn) and drawn[i + 1].survey == s.survey
                   and drawn[i + 1].from_key == s.to_key)
        h = headings[i]
        # At a joint Compass averages the two shots' wall offsets, so the shared
        # edge lies across the bisector at (L+R)*cos(turn/2) (checked on MBSP_3Dpas.zip).
        lf = _mean_left(headings[i - 1], h) if prev_ok else _left(h)
        lt = _mean_left(h, headings[i + 1]) if next_ok else _left(h)
        f, t = st[s.from_key], st[s.to_key]
        Lf, Rf = _widen(*_zero_lrud(s.lrud_from[0], s.lrud_from[1], zero_width), min_width)
        Lt, Rt = _widen(*_zero_lrud(s.lrud_to[0], s.lrud_to[1], zero_width), min_width)
        from_l = (f.x + Lf * lf[0], f.y + Lf * lf[1])
        from_r = (f.x - Rf * lf[0], f.y - Rf * lf[1])
        to_l = (t.x + Lt * lt[0], t.y + Lt * lt[1])
        to_r = (t.x - Rt * lt[0], t.y - Rt * lt[1])
        shape = PassageShape([from_l, to_l, to_r, from_r, from_l],
                             [f.z, t.z, t.z, f.z, f.z])
        record = {"SURVEY": s.survey, "FR_STATION": s.from_name, "TO_STATION": s.to_name,
                  "ELEVATION": math.trunc(t.z), "AZIMUTH": s.azimuth if s.azimuth is not None else h,
                  "INCLINATIO": s.inclination, "LENGTH": s.length, "COMMENT": s.comment}
        out.append(PassageRecord(shape, record))
    return out


class PassageReader:
    """In-memory stand-in for shapefile.Reader over generated passage quads."""

    def __init__(self, records: list[PassageRecord]):
        self._records = records
        xs = [x for r in records for x, _ in r.shape.points]
        ys = [y for r in records for _, y in r.shape.points]
        zs = [z for r in records for z in r.shape.z]
        if not xs:
            raise survey_reader.SurveyError("survey produced no drawable passage")
        self.bbox = [min(xs), min(ys), max(xs), max(ys)]
        self.zbox = [min(zs), max(zs)]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __len__(self):
        return len(self._records)

    def iterShapeRecords(self):
        return iter(self._records)

    def close(self):
        pass


def write_shapefile_zip(records: list[PassageRecord], crs: pyproj.CRS, zip_path: str) -> None:
    """Write quads as a Compass-like 3D passage shapefile zip (same layout as *_3Dpas.zip)."""
    base = Path(zip_path).stem
    shp, shx, dbf = io.BytesIO(), io.BytesIO(), io.BytesIO()
    w = shapefile.Writer(shp=shp, shx=shx, dbf=dbf, shapeType=shapefile.POLYGONZ,
                         encoding=SHAPEFILE_ENCODING, encodingErrors="replace")
    w.field("SURVEY", "C", 40)
    w.field("FR_STATION", "C", 20)
    w.field("TO_STATION", "C", 20)
    w.field("ELEVATION", "N", 10, 0)
    w.field("AZIMUTH", "N", 8, 2)
    w.field("INCLINATIO", "N", 8, 2)
    w.field("LENGTH", "N", 10, 2)
    w.field("COMMENT", "C", 80)
    for r in records:
        w.polyz([[(x, y, z) for (x, y), z in zip(r.shape.points, r.shape.z)]])
        rec = r.record
        w.record(rec["SURVEY"][:40], rec["FR_STATION"][:20], rec["TO_STATION"][:20],
                 rec["ELEVATION"], round(rec["AZIMUTH"], 2), round(rec["INCLINATIO"], 2),
                 round(rec["LENGTH"], 2), (rec["COMMENT"] or "")[:80])
    w.close()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(base + ".shp", shp.getvalue())
        zf.writestr(base + ".shx", shx.getvalue())
        zf.writestr(base + ".dbf", dbf.getvalue())
        zf.writestr(base + ".prj", crs.to_wkt(pyproj.enums.WktVersion.WKT1_ESRI))


# ---------------------------------------------------------------- input sources

class ShapefileSource:
    """A Compass 3D passage shapefile zip, handled exactly as spelunca always has."""

    def __init__(self, path: str):
        self.path = path
        temp_dir = tempfile.mkdtemp()
        with zipfile.ZipFile(path, "r") as zip_file:
            zip_file.extractall(temp_dir)
        basename = os.path.basename(path)
        prj_path = temp_dir + "/" + basename.replace("zip", "prj")
        if not os.path.exists(prj_path):
            prjs = [n for n in os.listdir(temp_dir) if n.lower().endswith(".prj")]
            if not prjs:
                raise survey_reader.SurveyError(f"{basename}: no .prj in the zip")
            prj_path = os.path.join(temp_dir, prjs[0])
        with open(prj_path, "r") as f:
            self.proj = pyproj.Proj(f.read())
        self.warnings: list[str] = []
        self.notes: list[str] = []

    def open(self):
        return shapefile.Reader(self.path, encoding=SHAPEFILE_ENCODING)


class SurveySource:
    """Raw survey data (Compass or Ariane) turned into passage quads."""

    def __init__(self, cave: survey_reader.Cave, min_width: float = 0.0,
                 zero_width: float = COMPASS_ZERO_LRUD_WIDTH):
        self.cave = cave
        self.records = build_passages(cave, min_width, zero_width)
        self.proj = pyproj.Proj(cave.crs)
        self.warnings = list(cave.warnings)
        self.notes = list(cave.notes)

    def open(self):
        return PassageReader(self.records)

    def export_shapefile(self, zip_path: str) -> None:
        write_shapefile_zip(self.records, self.cave.crs, zip_path)


def resolve_speleodb(spec: str, commit: str | None = None, cache_dir: str | None = None) -> Path:
    import speleodb_client
    client = speleodb_client.SpeleoDBClient()
    return client.fetch_survey(spec, commit=commit, cache_dir=cache_dir)


def open_input(spec: str, options: survey_reader.ReaderOptions | None = None,
               speleodb_commit: str | None = None, cache_dir: str | None = None):
    """Return a ShapefileSource or SurveySource for a path or 'speleodb:<name-or-uuid>'."""
    if spec.startswith(SPELEODB_PREFIX):
        spec = str(resolve_speleodb(spec[len(SPELEODB_PREFIX):], speleodb_commit, cache_dir))
    if spec.lower().endswith(".zip"):
        with zipfile.ZipFile(spec) as zf:
            names = zf.namelist()
        if any(n.lower().endswith(".shp") for n in names):
            return ShapefileSource(spec)
        # a zip of raw survey files (e.g. a SpeleoDB compass_zip or dump download)
        import speleodb_client
        temp_dir = Path(tempfile.mkdtemp())
        with zipfile.ZipFile(spec) as zf:
            speleodb_client._safe_extract(zf, temp_dir)
        found = speleodb_client.find_survey_file(temp_dir)
        if found is None:
            raise survey_reader.SurveyError(f"{spec}: no .shp, .mak or .tml inside")
        spec = str(found)
    options = options or survey_reader.ReaderOptions()
    return SurveySource(survey_reader.read_survey(spec, options), options.min_width,
                        options.zero_lrud_width)
