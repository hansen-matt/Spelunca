"""Read raw survey data (Compass .mak/.dat, Ariane .tml) into one georeferenced model.

Coordinates follow the Compass 3D-passage shapefile convention: x, y are UTM
easting/northing in international feet in the cave's own UTM zone, and z is
elevation in feet (negative below the reference, e.g. -Depth for Ariane), so
the depth colormap in spelunca.py works unchanged.

Azimuths are reduced to UTM grid north: grid = magnetic + declination
(+ Compass CORRECTIONS) - convergence.
"""
from __future__ import annotations

import datetime
import math
import re
import sys
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pyproj

import compass_parser
import magnetic

FT = 0.3048  # metres per international foot (Compass and proj "ft")


class SurveyError(Exception):
    pass


@dataclass
class Station:
    key: str
    name: str
    x: float
    y: float
    z: float


@dataclass
class Shot:
    from_key: str
    to_key: str
    from_name: str
    to_name: str
    length: float                 # feet
    azimuth: float | None         # grid degrees
    inclination: float            # degrees, negative = down
    lrud_from: tuple[float, float, float, float]  # L, R, U, D at the from end (feet)
    lrud_to: tuple[float, float, float, float]
    survey: str
    drawn: bool = True            # False: excluded / plot-excluded / virtual
    comment: str = ""


@dataclass
class Cave:
    name: str
    crs: pyproj.CRS
    stations: dict[str, Station]
    shots: list[Shot]             # survey order, used for wall mitering
    anchors: list[tuple[str, float, float]] = field(default_factory=list)  # name, lat, lon
    warnings: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)     # informational (e.g. --fix-station)


@dataclass
class ReaderOptions:
    # None -> source default (Compass: file DECLINATION; Ariane: IGRF from date).
    # "file", "igrf", or a number of degrees to force for every survey.
    declination: str | float | None = None
    grid_convergence: bool = True
    anchor: tuple[float, float, float] | None = None   # lat, lon, elevation ft
    anchor_station: str | None = None
    default_zone: int | None = None
    # Ariane LRUD belong to the shot's end ("to"). "from" treats them as the from
    # station's, as files converted from Compass FORMAT F data (e.g. by speleoconvert) hold them.
    ariane_lrud: str = "to"
    # passages narrower than this (L+R, feet) are widened symmetrically; 0 = as surveyed
    min_width: float = 0.0
    # an end with Left = Right = 0 is drawn this wide (Compass's 3D export: 4 ft)
    zero_lrud_width: float = 4.0
    # least-squares loop closure; stations on no loop keep their traverse position
    loop_closure: bool = True
    # extra stations held during loop closure: (name, lat, lon, elevation ft or None).
    # Without an elevation the hold is plan-only and depths stay as surveyed.
    fix_stations: list[tuple[str, float, float, float | None]] = field(default_factory=list)


# ---------------------------------------------------------------- helpers

def utm_zone_for(lon: float) -> int:
    return int((lon + 180.0) // 6.0) % 60 + 1


_DATUMS = {"WGS1984": "WGS84", "WGS84": "WGS84", "NORTHAMERICAN1983": "NAD83",
           "NAD83": "NAD83", "NORTHAMERICAN1927": "NAD27", "NAD27": "NAD27"}


def _proj_datum(datum: str | None) -> str:
    if not datum:
        return "WGS84"
    key = datum.upper().replace(" ", "")
    if key not in _DATUMS:
        raise SurveyError(f"unsupported datum {datum!r}")
    return _DATUMS[key]


def utm_crs(zone: int, datum: str = "WGS84", units: str = "ft") -> pyproj.CRS:
    south = " +south" if zone < 0 else ""
    return pyproj.CRS.from_proj4(
        f"+proj=utm +zone={abs(zone)}{south} +datum={datum} +units={units} +no_defs")


def grid_convergence(crs: pyproj.CRS, lat: float, lon: float) -> float:
    """Grid azimuth of true north at (lat, lon): grid_az = true_az + this."""
    return -pyproj.Proj(crs).get_factors(lon, lat).meridian_convergence


def shot_vector(length: float, azimuth: float | None, inclination: float):
    inc = math.radians(inclination)
    h = length * math.cos(inc)
    az = math.radians(azimuth or 0.0)
    return h * math.sin(az), h * math.cos(az), length * math.sin(inc)


def adjust_network(stations: dict[str, Station],
                   edges: list[tuple[str, str, tuple[float, float, float], float]],
                   fixed: set[str], axes: tuple[int, ...] = (0, 1, 2)) -> float:
    """Least-squares loop closure, in place.

    Minimises sum(w * |p_b - p_a - v|^2) over every edge (a, b, v, w) with the
    fixed stations held. Weight 1/length spreads misclosure in proportion to shot
    length, as Compass does. Solved per axis by Jacobi-preconditioned conjugate
    gradients from the traverse positions. Returns the largest station move (ft).
    """
    free = [k for k in stations if k not in fixed]
    if not free:
        return 0.0
    idx = {k: i for i, k in enumerate(free)}
    n = len(free)
    ea, eb, ew, ev, pa_fix, pb_fix = [], [], [], [], [], []
    for a, b, v, w in edges:
        if a == b or a not in stations or b not in stations:
            continue
        ea.append(idx.get(a, -1))
        eb.append(idx.get(b, -1))
        ew.append(w)
        ev.append(v)
        pa_fix.append(stations[a])
        pb_fix.append(stations[b])
    if not ea:
        return 0.0
    ea, eb, ew, ev = np.array(ea), np.array(eb), np.array(ew, float), np.array(ev, float)
    both = (ea >= 0) & (eb >= 0)
    diag = np.zeros(n)
    np.add.at(diag, ea[ea >= 0], ew[ea >= 0])
    np.add.at(diag, eb[eb >= 0], ew[eb >= 0])
    diag[diag == 0] = 1.0
    a2, b2, w2 = ea[both], eb[both], ew[both]

    def matvec(x):
        y = diag * x
        np.add.at(y, a2, -w2 * x[b2])
        np.add.at(y, b2, -w2 * x[a2])
        return y

    moved = np.zeros(n)
    for axis in axes:
        coord = lambda s: (s.x, s.y, s.z)[axis]  # noqa: E731
        x0 = np.array([coord(stations[k]) for k in free])
        fa = np.array([coord(s) for s in pa_fix])
        fb = np.array([coord(s) for s in pb_fix])
        # Solve for the correction from the traverse positions, so that UTM-sized
        # coordinates never enter the residual: r = -gradient at the traverse.
        res = ew * (fb - fa - ev[:, axis])          # weighted misfit of each edge
        r = np.zeros(n)
        np.add.at(r, eb[eb >= 0], -res[eb >= 0])
        np.add.at(r, ea[ea >= 0], res[ea >= 0])
        delta = np.zeros(n)
        z = r / diag
        p = z.copy()
        rz = r @ z
        tol = 1e-24 * max(1.0, float(r @ r))
        for _ in range(20 * n + 100):
            if r @ r <= tol:
                break
            q = matvec(p)
            alpha = rz / (p @ q)
            delta += alpha * p
            r -= alpha * q
            z = r / diag
            rz, rz_old = r @ z, rz
            p = z + (rz / rz_old) * p
        moved = np.maximum(moved, np.abs(delta))
        for k, d in zip(free, delta):
            s = stations[k]
            if axis == 0:
                s.x += float(d)
            elif axis == 1:
                s.y += float(d)
            else:
                s.z += float(d)
    return float(moved.max())


def parse_fix_station(spec: str) -> tuple[str, float, float, float | None]:
    """'NAME=LAT,LON[,ELEV_FT]' -> (name, lat, lon, elevation or None)."""
    name, _, coords = spec.rpartition("=")
    try:
        vals = [float(v) for v in coords.split(",")]
    except ValueError:
        vals = []
    if not name or len(vals) not in (2, 3):
        raise SurveyError(f"--fix-station {spec!r}: expected NAME=LAT,LON[,ELEV_FT]")
    return name, vals[0], vals[1], vals[2] if len(vals) > 2 else None


def hold_stations(stations: dict[str, Station], edges, fixes, from_ll,
                  held_xy: set[str], held_z: set[str]) -> list[str]:
    """Re-run the loop closure with extra stations held at given positions, in place.

    fixes: (name, lat, lon, elevation ft or None); a name matches a station key or
    name. Stations start from their loop-closed positions, so the reported shift of
    each held station is the misclosure the hold puts into the network.
    """
    if not fixes:
        return []
    by_name: dict[str, list[str]] = defaultdict(list)
    for k, s in stations.items():
        by_name[s.name].append(k)
    held_xy, held_z = set(held_xy), set(held_z)
    before = {k: (s.x, s.y, s.z) for k, s in stations.items()}
    notes, targets = [], []
    for name, lat, lon, elev in fixes:
        keys = [name] if name in stations else by_name.get(name, [])
        if len(keys) != 1:
            raise SurveyError(f"--fix-station {name}: " + (
                "no such station" if not keys else f"{len(keys)} stations have this name"))
        k = keys[0]
        st = stations[k]
        st.x, st.y = from_ll.transform(lon, lat)
        held_xy.add(k)
        if elev is not None:
            st.z = elev
            held_z.add(k)
        targets.append((name, k))
    adjust_network(stations, edges, held_xy, axes=(0, 1))
    if any(f[3] is not None for f in fixes):
        adjust_network(stations, edges, held_z, axes=(2,))
    others = [math.dist(before[k], (s.x, s.y, s.z)) for k, s in stations.items()
              if k not in {k for _, k in targets}]
    for name, k in targets:
        s, (x0, y0, z0) = stations[k], before[k]
        dx, dy, dz = s.x - x0, s.y - y0, s.z - z0
        d = math.hypot(dx, dy, dz)
        notes.append(f"fix-station {name}: held {dx:+.2f} E {dy:+.2f} N {dz:+.2f} Z ft "
                     f"({d:.2f} ft = {d * FT:.2f} m) from its loop-closed position")
    if others:
        notes.append(f"fix-station: other stations moved up to {max(others):.2f} ft "
                     f"(median {float(np.median(others)):.2f} ft)")
    return notes


def _shot_weight(length: float) -> float:
    return 1.0 / max(length, 0.5)


def _parse_declination_option(opt, default: str):
    if opt is None:
        return default
    if isinstance(opt, (int, float)):
        return float(opt)
    s = str(opt).strip().lower()
    if s in ("file", "igrf"):
        return s
    try:
        return float(s)
    except ValueError:
        raise SurveyError(f"--declination must be a number, 'file' or 'igrf', not {opt!r}")


def read_survey(path: str | Path, options: ReaderOptions | None = None) -> Cave:
    path = Path(path)
    options = options or ReaderOptions()
    suffix = path.suffix.lower()
    if suffix == ".mak":
        return read_compass_mak(path, options)
    if suffix == ".dat":
        return read_compass_dat(path, options)
    if suffix in (".tml", ".tmlu", ".xml"):
        return read_ariane(path, options)
    raise SurveyError(f"unsupported survey file type: {path.name}")


# ---------------------------------------------------------------- Compass

def _compass_date(raw: str) -> datetime.date | None:
    nums = re.findall(r"\d+", raw or "")
    if len(nums) < 3:
        return None
    m, d, y = (int(n) for n in nums[:3])
    if y < 100:
        y += 1900
    try:
        date = datetime.date(y, m, d)
    except ValueError:
        return None
    return date if _plausible_date(date) else None


def _plausible_date(date: datetime.date) -> bool:
    return 1900 <= date.year <= datetime.date.today().year + 1


def _lrud(sh) -> tuple[float, float, float, float]:
    return (sh.left_ft or 0.0, sh.right_ft or 0.0, sh.up_ft or 0.0, sh.down_ft or 0.0)


def read_compass_mak(path: Path, options: ReaderOptions) -> Cave:
    try:
        project = compass_parser.load_project(path)
    except compass_parser.ParseError as e:
        raise SurveyError(str(e)) from e
    return _build_compass(project, path.stem, options)


def read_compass_dat(path: Path, options: ReaderOptions) -> Cave:
    try:
        dat = compass_parser.parse_dat(path)
    except compass_parser.ParseError as e:
        raise SurveyError(str(e)) from e
    if options.anchor is None:
        raise SurveyError(f"{path.name}: a lone .dat has no georeference; pass --anchor LAT,LON[,ELEV_FT]")
    project = compass_parser.CompassProject(
        mak_path="", base_easting_m=None, base_northing_m=None, base_elevation_m=None,
        base_zone=None, convergence_deg=None, datum=None, flags_raw=None, comments=(),
        links=(compass_parser.DatLink(path=path.name, datum=None, utm_zone=None),),
        dat_files=(dat,))
    return _build_compass(project, path.stem, options)


def _build_compass(project, name: str, options: ReaderOptions) -> Cave:
    warnings: list[str] = []
    decl_mode = _parse_declination_option(options.declination, "file")

    # ---- georeference: fixed stations -> (lat, lon, z_ft)
    fixed_ll: list[tuple[str, float, float, float]] = []
    # "@0.000,0.000,0.000,0,0.000;" is Compass's unset base location: zone 0 is no zone
    base_set = bool(project.base_zone)
    zone = next((l.utm_zone for l in project.links if l.utm_zone), None) or project.base_zone or None
    all_fixed = [(link, fs) for link in project.links for fs in link.fixed_stations]
    looks_lonlat = bool(all_fixed) and zone is None and all(
        -180 <= fs.x <= 180 and -90 <= fs.y <= 90 for _, fs in all_fixed)
    if looks_lonlat:
        # Ariane's Compass export writes lon/lat in the fixed-station brackets
        warnings.append("Compass fixed stations read as longitude/latitude (no UTM zone in .mak)")
        for _, fs in all_fixed:
            fixed_ll.append((fs.name, fs.y, fs.x, fs.z if fs.unit == "f" else fs.z / FT))
    elif all_fixed:
        if zone is None:
            zone = options.default_zone or 17
            warnings.append(f"no UTM zone in .mak; assuming zone {zone}")
        for link, fs in all_fixed:
            lzone = link.utm_zone or zone
            datum = _proj_datum(link.datum or project.datum)
            scale = FT if fs.unit == "f" else 1.0
            to_ll = pyproj.Transformer.from_crs(utm_crs(lzone, datum, "m"), "EPSG:4326", always_xy=True)
            lon, lat = to_ll.transform(fs.x * scale, fs.y * scale)
            fixed_ll.append((fs.name, lat, lon, fs.z * scale / FT))
    if options.anchor is not None:
        first = None
        for dat in project.dat_files:
            for sv in dat.surveys:
                if sv.shots:
                    first = sv.shots[0].from_station
                    break
            if first:
                break
        lat, lon, z = options.anchor
        fixed_ll.insert(0, (options.anchor_station or first, lat, lon, z))
    if not fixed_ll:
        raise SurveyError("no fixed stations in the .mak; pass --anchor LAT,LON[,ELEV_FT] "
                          "(and --anchor-station NAME)")

    if looks_lonlat or zone is None:
        zone = utm_zone_for(fixed_ll[0][2])
    datum = "WGS84" if looks_lonlat else _proj_datum(project.datum)
    crs = utm_crs(zone, datum)
    from_ll = pyproj.Transformer.from_crs("EPSG:4326", crs, always_xy=True)
    lat0, lon0 = fixed_ll[0][1], fixed_ll[0][2]

    convergence = 0.0
    if options.grid_convergence:
        if base_set and project.convergence_deg is not None:
            convergence = project.convergence_deg  # Compass: grid = az + decl - convergence
        else:  # no base location (or lon/lat fixes): compute it at the first fix
            convergence = -grid_convergence(crs, lat0, lon0)

    # ---- shots
    shots: list[Shot] = []
    vectors: list[tuple[float, float, float]] = []
    positioning: list[bool] = []
    positioning_noadj: list[bool] = []
    decl_cache: dict = {}
    missing_igrf = False
    for dat in project.dat_files:
        for sv in dat.surveys:
            survey_id = f"{Path(dat.path).name}:{sv.name}"
            if decl_mode == "file":
                decl = sv.declination_deg
            elif decl_mode == "igrf":
                date = _compass_date(sv.date_raw)
                k = date
                if k not in decl_cache:
                    decl_cache[k] = magnetic.declination(lat0, lon0, date)
                decl = decl_cache[k]
                if decl is None:
                    missing_igrf = True
                    decl = sv.declination_deg
            else:
                decl = decl_mode
            caz, cinc, clen = sv.corrections or (0.0, 0.0, 0.0)
            caz2, cinc2 = sv.corrections2 or (0.0, 0.0)
            conv = compass_parser.detect_backsight_convention(sv)
            raw = sv.shots
            fmt_t = sv.format.lrud_association == "T"
            for i, sh in enumerate(raw):
                fore_az = None if sh.bearing_deg is None else sh.bearing_deg + caz
                fore_inc = None if sh.inclination_deg is None else sh.inclination_deg + cinc
                back_az = None if sh.azm2_deg is None else sh.azm2_deg + caz2
                back_inc = None if sh.inc2_deg is None else sh.inc2_deg + cinc2
                eff = compass_parser.CompassShot(
                    sh.from_station, sh.to_station, sh.length_ft, fore_az, fore_inc,
                    None, None, None, None, back_az, back_inc)
                az, inc = compass_parser.effective_measurements(eff, conv)
                inc = inc or 0.0
                grid_az = None if az is None else (az + decl - convergence) % 360.0
                length = max(sh.length_ft + clen, 0.0)
                own = _lrud(sh)
                # Compass FORMAT F: LRUD at the from station; the to end takes the next
                # line's LRUD when that line continues from this one. T: mirror image.
                if fmt_t:
                    prev = raw[i - 1] if i > 0 and raw[i - 1].to_station == sh.from_station else None
                    lrud_from, lrud_to = (_lrud(prev) if prev else own), own
                else:
                    nxt = raw[i + 1] if i + 1 < len(raw) and raw[i + 1].from_station == sh.to_station else None
                    lrud_from, lrud_to = own, (_lrud(nxt) if nxt else own)
                excluded_all = sh.flags.exclude_all
                shots.append(Shot(
                    from_key=sh.from_station, to_key=sh.to_station,
                    from_name=sh.from_station, to_name=sh.to_station,
                    length=length, azimuth=grid_az, inclination=inc,
                    lrud_from=lrud_from, lrud_to=lrud_to, survey=survey_id,
                    drawn=not (excluded_all or sh.flags.exclude_plot),
                    comment=sh.comment))
                vectors.append(shot_vector(length, grid_az, inc))
                positioning.append(not excluded_all)
                positioning_noadj.append(sh.flags.no_adjust)
    surveys = [sv for dat in project.dat_files for sv in dat.surveys]
    if (decl_mode == "file" and surveys and all(sv.declination_deg == 0 for sv in surveys)
            and any("ariane" in (sv.comment or "").lower() for sv in surveys)):
        warnings.append("this Compass data was exported from Ariane with DECLINATION 0 on "
                        "magnetic bearings; pass --declination igrf (or degrees) to correct")
    if missing_igrf:
        warnings.append("--declination igrf requested but no IGRF model is importable "
                        "(see --igrf-path); used file declinations")

    # ---- positions: breadth-first from fixed stations, no loop adjustment
    stations: dict[str, Station] = {}
    queue: deque[str] = deque()
    for sname, lat, lon, z in fixed_ll:
        if sname in stations:
            continue
        x, y = from_ll.transform(lon, lat)
        stations[sname] = Station(sname, sname, x, y, z)
        queue.append(sname)
    adj: dict[str, list[tuple[int, bool]]] = defaultdict(list)
    for i, s in enumerate(shots):
        if positioning[i]:
            adj[s.from_key].append((i, True))
            adj[s.to_key].append((i, False))
    unknown_fixed = [n for n, *_ in fixed_ll if n not in adj]
    if unknown_fixed:
        warnings.append(f"fixed stations not found in any shot: {unknown_fixed}")
    while queue:
        a = queue.popleft()
        pa = stations[a]
        for i, fwd in adj[a]:
            other = shots[i].to_key if fwd else shots[i].from_key
            if other in stations:
                continue
            dx, dy, dz = vectors[i]
            sgn = 1.0 if fwd else -1.0
            stations[other] = Station(other, other, pa.x + sgn * dx, pa.y + sgn * dy, pa.z + sgn * dz)
            queue.append(other)
    unplaced = {k for s in shots for k in (s.from_key, s.to_key)} - stations.keys()
    if unplaced:
        warnings.append(f"{len(unplaced)} stations are not connected to a fixed station "
                        f"and were dropped (e.g. {sorted(unplaced)[:5]})")
    if options.loop_closure:
        edges = [(s.from_key, s.to_key, vectors[i],
                  _shot_weight(s.length) * (1e6 if positioning_noadj[i] else 1.0))
                 for i, s in enumerate(shots) if positioning[i]]
        held = {n for n, *_ in fixed_ll}
        adjust_network(stations, edges, held)
        notes = hold_stations(stations, edges, options.fix_stations, from_ll, held, held)
    elif options.fix_stations:
        raise SurveyError("--fix-station needs loop closure")
    else:
        notes = []

    anchors = [(n, lat, lon) for n, lat, lon, _ in fixed_ll]
    return Cave(name=name, crs=crs, stations=stations, shots=shots, anchors=anchors,
                warnings=warnings, notes=notes)


# ---------------------------------------------------------------- Ariane

def _read_ariane_xml(path: Path) -> ET.Element:
    data = path.read_bytes()
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            names = [n for n in zf.namelist() if n.lower().endswith(".xml")]
            if not names:
                raise SurveyError(f"{path.name}: no XML inside the .tml container")
            data = zf.read("Data.xml" if "Data.xml" in names else names[0])
    try:
        return ET.fromstring(data)
    except ET.ParseError as e:
        raise SurveyError(f"{path.name}: bad Ariane XML: {e}") from e


# Ariane .tmlu stores the same records as .tml under abbreviated tags.
_TMLU_TAGS = {"AZ": "Azimut", "CID": "ClosureToID", "CM": "Comment", "DT": "Date",
              "DP": "Depth", "DPI": "DepthIn", "D": "Down", "EXC": "Excluded",
              "FRID": "FromID", "ID": "ID", "INC": "Inclination", "LT": "Latitude",
              "L": "Left", "LG": "Length", "LGT": "Longitude", "NM": "Name", "R": "Right",
              "SC": "Section", "TY": "Type", "U": "Up"}


def _survey_records(root: ET.Element) -> list[dict]:
    recs = [{c.tag: (c.text or "") for c in sd} for sd in root.iter("SurveyData")]
    for sd in root.iter("SRVD"):
        recs.append({_TMLU_TAGS[c.tag]: (c.text or "") for c in sd if c.tag in _TMLU_TAGS})
    return recs


# Ariane depth-gauge shots keep Inclination 0 and carry the vertical in Depth; an
# Inclination is trusted only when it agrees with the depth change this closely (ft).
_DEPTH_TOLERANCE_FT = 0.6


def _latlon(d: dict) -> tuple[float, float] | None:
    """A record's coordinates; Ariane writes 0.0/0.0 on stations it has not fixed."""
    lat, lon = _num(d.get("Latitude")), _num(d.get("Longitude"))
    if lat is None or lon is None or abs(lat) < 1e-7 or abs(lon) < 1e-7:
        return None
    return lat, lon


def _num(text: str | None) -> float | None:
    if text is None or not text.strip():
        return None
    try:
        return float(text)
    except ValueError:
        return None


def read_ariane(path: Path, options: ReaderOptions) -> Cave:
    root = _read_ariane_xml(path)
    warnings: list[str] = []
    unit = (root.findtext("unit") or "ft").strip().lower()
    scale = 1.0 / FT if unit in ("m", "meter", "meters", "metre") else 1.0
    elev0 = (_num(root.findtext("firstStartAbsoluteElevation")) or 0.0) * scale
    magnetic_az = (root.findtext("useMagneticAzimuth") or "true").strip().lower() == "true"
    cave_name = (root.findtext("caveName") or path.stem).strip()
    decl_mode = _parse_declination_option(options.declination, "igrf" if magnetic_az else 0.0)
    if decl_mode == "file":
        decl_mode = "igrf" if magnetic_az else 0.0

    recs = _survey_records(root)
    if not recs:
        raise SurveyError(f"{path.name}: no SurveyData records")
    by_id: dict[str, dict] = {}
    children: dict[str, list[str]] = defaultdict(list)
    for d in recs:
        sid = d.get("ID", "").strip()
        by_id[sid] = d
    for d in recs:
        children[d.get("FromID", "-1").strip()].append(d["ID"].strip())

    roots = [d["ID"].strip() for d in recs
             if d.get("Type", "").upper() == "START" or d.get("FromID", "-1").strip() not in by_id]
    anchored = []
    for rid in roots:
        d = by_id[rid]
        lat, lon = _latlon(d) or (None, None)
        if lat is None or lon is None:
            if options.anchor is not None and (options.anchor_station in (None, d.get("Name"))):
                lat, lon = options.anchor[0], options.anchor[1]
        if lat is not None and lon is not None:
            anchored.append((rid, lat, lon))
        else:
            warnings.append(f"start {d.get('Name')!r} (ID {rid}) has no latitude/longitude; "
                            "its shots were dropped")
    if not anchored:
        raise SurveyError(f"{path.name}: no START station has coordinates; pass --anchor LAT,LON")

    zone = utm_zone_for(anchored[0][2])
    crs = utm_crs(zone)
    from_ll = pyproj.Transformer.from_crs("EPSG:4326", crs, always_xy=True)

    def lrud_of(d: dict) -> tuple[float, float, float, float]:
        return tuple((_num(d.get(k)) or 0.0) * scale for k in ("Left", "Right", "Up", "Down"))

    def parse_date(d: dict) -> datetime.date | None:
        try:
            date = datetime.date.fromisoformat(d.get("Date", "").strip()[:10])
        except ValueError:
            return None
        return date if _plausible_date(date) else None

    valid_dates = sorted(x for x in (parse_date(d) for d in recs) if x)
    median_date = valid_dates[len(valid_dates) // 2] if valid_dates else None
    bad_dates = sum(1 for d in recs if d.get("Type", "").upper() != "START" and parse_date(d) is None)
    if bad_dates and isinstance(decl_mode, str):
        warnings.append(f"{bad_dates} shots have a missing or implausible date; "
                        f"their declination uses {median_date or 'today'}")

    def date_of(d: dict) -> datetime.date | None:
        return parse_date(d) or median_date

    decl_cache: dict = {}
    missing_igrf = False

    def declination_for(rid: str, lat: float, lon: float, d: dict) -> float:
        nonlocal missing_igrf
        if not isinstance(decl_mode, str):
            return decl_mode
        date = date_of(d)
        key = (rid, date)
        if key not in decl_cache:
            decl_cache[key] = magnetic.declination(lat, lon, date)
        if decl_cache[key] is None:
            missing_igrf = True
            return 0.0
        return decl_cache[key]

    stations: dict[str, Station] = {}
    shot_of: dict[str, Shot] = {}
    edges: list[tuple[str, str, tuple[float, float, float], float]] = []
    order: dict[str, int] = {d["ID"].strip(): i for i, d in enumerate(recs)}
    depth_of: dict[str, float | None] = {}   # recorded Depth, file units
    for rid, lat, lon in anchored:
        d = by_id[rid]
        x, y = from_ll.transform(lon, lat)
        depth = _num(d.get("Depth"))
        z = elev0 - depth * scale if depth is not None else elev0
        stations[rid] = Station(rid, d.get("Name") or rid, x, y, z)
        depth_of[rid] = depth
        conv = grid_convergence(crs, lat, lon) if options.grid_convergence else 0.0
        queue = deque([rid])
        while queue:
            pid = queue.popleft()
            parent = stations[pid]
            for cid in children.get(pid, ()):
                if cid in stations:
                    continue
                d = by_id[cid]
                length = (_num(d.get("Length")) or 0.0) * scale
                inc = _num(d.get("Inclination"))
                depth, depth_in = _num(d.get("Depth")), _num(d.get("DepthIn"))
                depth_of[cid] = depth
                parent_depth = depth_of.get(pid)
                if depth is not None and parent_depth is not None:
                    # Depth wins, as in Ariane and openspeleo_lib: depth-gauge shots
                    # keep Inclination 0, so the plan length comes from the depth change.
                    rise = (parent_depth - depth) * scale
                    if inc is None or abs(length * math.sin(math.radians(inc)) - rise) > _DEPTH_TOLERANCE_FT:
                        ratio = max(-1.0, min(1.0, rise / length)) if length > 0 else 0.0
                        inc = math.degrees(math.asin(ratio))
                elif inc is None:
                    if depth is not None and depth_in is not None and length > 0:
                        ratio = max(-1.0, min(1.0, (depth_in - depth) * scale / length))
                        inc = math.degrees(math.asin(ratio))
                    else:
                        inc = 0.0
                az = _num(d.get("Azimut"))
                grid_az = None if az is None else (az + declination_for(rid, lat, lon, d) + conv) % 360.0
                dx, dy, dz = shot_vector(length, grid_az, inc)
                z = elev0 - depth * scale if depth is not None else parent.z + dz
                stations[cid] = Station(cid, d.get("Name") or cid, parent.x + dx, parent.y + dy, z)
                queue.append(cid)
                typ = d.get("Type", "REAL").upper()
                to_key = cid
                weight = _shot_weight(length)
                vec = (dx, dy, z - parent.z)  # vertical from Depth where recorded
                edges.append((pid, cid, vec, weight))
                closure = (d.get("ClosureToID") or "-1").strip()
                if closure not in ("", "-1") and closure in by_id:
                    to_key = closure  # loop closure: draw onto the existing station
                    if d.get("Excluded", "").lower() != "true":
                        edges.append((pid, closure, vec, weight))
                parent_shot = shot_of.get(pid)
                own = lrud_of(d)
                sh = Shot(
                    from_key=pid, to_key=to_key,
                    from_name=parent.name, to_name=d.get("Name") or cid,
                    length=length, azimuth=grid_az, inclination=inc,
                    lrud_from=parent_shot.lrud_to if parent_shot else own, lrud_to=own,
                    survey=d.get("Section", ""),
                    drawn=typ in ("REAL", "CLOSURE") and d.get("Excluded", "").lower() != "true",
                    comment=d.get("Comment", ""))
                shot_of[cid] = sh
    # Latitude/Longitude on a non-START record: a second fix in an already-anchored
    # tree (Ariane allows coordinates on any station). Held in plan during loop closure.
    starts = {rid for rid, _, _ in anchored}
    fixed_xy = set(starts)
    for sid, st in stations.items():
        if sid in starts:
            continue
        ll = _latlon(by_id.get(sid, {}))
        if ll is not None:
            lat, lon = ll
            fixed_xy.add(sid)
            if options.loop_closure:
                st.x, st.y = from_ll.transform(lon, lat)
    if options.loop_closure:
        # a tree keeps z = elevation - Depth exactly; only loops spread a misclosure
        adjust_network(stations, edges, fixed_xy, axes=(0, 1))
        adjust_network(stations, edges, starts, axes=(2,))
        notes = hold_stations(stations, edges, options.fix_stations, from_ll, fixed_xy, starts)
    elif options.fix_stations:
        raise SurveyError("--fix-station needs loop closure")
    else:
        notes = []
    # survey (file) order drives the wall-mitering rule
    shots = [shot_of[i] for i in sorted(shot_of, key=order.__getitem__)]
    if options.ariane_lrud == "from":
        shifted = []
        for i, sh in enumerate(shots):
            nxt = shots[i + 1] if i + 1 < len(shots) else None
            cont = nxt is not None and nxt.survey == sh.survey and nxt.from_key == sh.to_key
            shifted.append((sh.lrud_to, nxt.lrud_to if cont else sh.lrud_to))
        for sh, (lf, lt) in zip(shots, shifted):
            sh.lrud_from, sh.lrud_to = lf, lt
    elif options.ariane_lrud != "to":
        raise SurveyError(f"ariane_lrud must be 'to' or 'from', not {options.ariane_lrud!r}")
    for sh in shots:
        if sh.to_key not in stations:
            warnings.append(f"closure target of {sh.to_name!r} was not placed")
    lost = len(recs) - len(stations)
    if lost:
        warnings.append(f"{lost} Ariane records are not connected to an anchored start")
    if missing_igrf:
        warnings.append("no IGRF model importable (see --igrf-path): magnetic azimuths used "
                        "without declination; pass --declination DEG to correct")
    anchors = [(by_id[r].get("Name", r), lat, lon) for r, lat, lon in anchored]
    return Cave(name=cave_name, crs=crs, stations=stations, shots=shots, anchors=anchors,
                warnings=warnings, notes=notes)


if __name__ == "__main__":  # quick inspection: python3 survey_reader.py FILE
    cave = read_survey(sys.argv[1])
    print(cave.name, cave.crs.to_proj4(), len(cave.stations), "stations", len(cave.shots), "shots")
    for w in cave.warnings:
        print("warning:", w)
