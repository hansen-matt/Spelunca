"""Compass .mak/.dat parsing (stdlib only).

Vendored from speleoconvert (src/speleoconvert/compass/{model,parser_dat,
parser_mak,backsights}.py at commit f06d008), merged into one module with the
package imports removed. Behaviour is unchanged.

Compass stores .dat values in fixed internal units (decimal feet, degrees) and a
fixed column order whatever the FORMAT string says; FORMAT only affects display.
"""
from __future__ import annotations

import math
import re
import statistics
from dataclasses import dataclass, field, replace
from pathlib import Path

AZIMUTH_UNITS = frozenset("DQR")       # degrees, quads, grads
LENGTH_UNITS = frozenset("DIM")        # decimal feet, feet+inches, meters
INCLINATION_UNITS = frozenset("DGMWR")  # degrees, %grade, deg+min, depth-gauge, grads


class ParseError(Exception):
    def __init__(self, file: str, line_no: int, message: str) -> None:
        self.file, self.line_no, self.message = file, line_no, message
        super().__init__(f"{file}:{line_no}: {message}")


@dataclass(frozen=True)
class ShotFlags:
    exclude_length: bool = False  # L
    exclude_plot: bool = False    # P
    exclude_all: bool = False     # X
    no_adjust: bool = False       # C
    raw: str = ""

    @classmethod
    def parse(cls, token: str) -> ShotFlags:
        # whitespace-only flag tokens ("#| #") occur in old files; they carry
        # no information, so raw is stored stripped
        inner = token.removeprefix("#|").removesuffix("#").strip()
        return cls(
            exclude_length="L" in inner,
            exclude_plot="P" in inner,
            exclude_all="X" in inner,
            no_adjust="C" in inner,
            raw=inner,
        )


@dataclass(frozen=True)
class FormatSpec:
    raw: str
    azimuth_unit: str
    length_unit: str
    lrud_unit: str
    inclination_unit: str
    lrud_order: str
    item_order: str
    backsight_flag: str      # 'B' or 'N'
    lrud_association: str    # 'F' or 'T'

    @classmethod
    def parse(cls, raw: str, *, file: str, line_no: int) -> FormatSpec:
        def fail(msg: str) -> ParseError:
            return ParseError(file, line_no, f"FORMAT {raw!r}: {msg}")

        if len(raw) < 11:
            raise fail("too short")
        az, ln, pa, inc = raw[0], raw[1], raw[2], raw[3]
        if az not in AZIMUTH_UNITS:
            raise fail(f"unknown azimuth unit {az!r}")
        if ln not in LENGTH_UNITS:
            raise fail(f"unknown length unit {ln!r}")
        if pa not in LENGTH_UNITS:
            raise fail(f"unknown passage unit {pa!r}")
        if inc not in INCLINATION_UNITS:
            raise fail(f"unknown inclination unit {inc!r}")
        lrud_order = raw[4:8]
        if sorted(lrud_order) != ["D", "L", "R", "U"]:
            raise fail(f"bad LRUD order {lrud_order!r}")
        rest = raw[8:]
        assoc = "F"
        if rest and rest[-1] in "FT":
            assoc, rest = rest[-1], rest[:-1]
        backsight = "N"
        if rest and rest[-1] in "BN":
            backsight, rest = rest[-1], rest[:-1]
        if sorted(rest) not in (["A", "D", "L"], ["A", "D", "L", "a", "d"]):
            raise fail(f"bad item order {rest!r}")
        return cls(raw, az, ln, pa, inc, lrud_order, rest, backsight, assoc)


@dataclass(frozen=True)
class CompassShot:
    from_station: str
    to_station: str
    length_ft: float
    bearing_deg: float | None
    inclination_deg: float | None
    left_ft: float | None
    up_ft: float | None
    down_ft: float | None
    right_ft: float | None
    azm2_deg: float | None = None
    inc2_deg: float | None = None
    flags: ShotFlags = field(default_factory=ShotFlags)
    comment: str = ""
    line_no: int = 0


@dataclass(frozen=True)
class CompassSurvey:
    cave_name: str
    name: str
    date_raw: str
    comment: str
    team: tuple[str, ...]
    declination_deg: float
    format: FormatSpec
    corrections: tuple[float, float, float] | None
    corrections2: tuple[float, float] | None
    discovery_raw: str | None
    has_backsight_columns: bool
    shots: tuple[CompassShot, ...]
    source_file: str
    # line numbers of skipped Compass-editor placeholder rows
    # ("From Station   To Station   0.00 ...")
    placeholder_lines: tuple[int, ...] = ()


@dataclass(frozen=True)
class CompassDatFile:
    path: str
    surveys: tuple[CompassSurvey, ...]


@dataclass(frozen=True)
class FixedStation:
    name: str
    unit: str  # 'f' feet | 'm' meters
    x: float
    y: float
    z: float
    raw: str


@dataclass(frozen=True)
class DatLink:
    path: str
    datum: str | None
    utm_zone: int | None
    fixed_stations: tuple[FixedStation, ...] = ()
    link_stations: tuple[str, ...] = ()  # bare station names, no coordinates
    raw_params: tuple[str, ...] = ()


@dataclass(frozen=True)
class CompassProject:
    mak_path: str
    base_easting_m: float | None
    base_northing_m: float | None
    base_elevation_m: float | None
    base_zone: int | None
    convergence_deg: float | None
    datum: str | None
    flags_raw: str | None
    comments: tuple[str, ...]
    links: tuple[DatLink, ...]
    dat_files: tuple[CompassDatFile, ...] = ()


_DECL_RE = re.compile(
    r"DECLINATION:\s*(?P<decl>-?[\d.]+)\s+"
    r"FORMAT:\s*(?P<fmt>\S+)"
    r"(?:\s+CORRECTIONS:\s*(?P<c1>-?[\d.]+)\s+(?P<c2>-?[\d.]+)\s+(?P<c3>-?[\d.]+))?"
    r"(?:\s+CORRECTIONS2:\s*(?P<d1>-?[\d.]+)\s+(?P<d2>-?[\d.]+))?"
    r"(?:\s+DISCOVERY:\s*(?P<disc>.*?))?\s*$"
)
_HEADER_BASE = ["FROM", "TO", "LENGTH", "BEARING", "INC", "LEFT", "UP", "DOWN", "RIGHT"]
_LRUD_SENTINEL = -9.85       # values <= this are "absent" (-9.90, -999.25)
_BACKSIGHT_SENTINEL = -900.0


def parse_dat(path: str | Path) -> CompassDatFile:
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("cp437")
    except UnicodeDecodeError as e:
        raise ParseError(str(path), 0, f"undecodable byte: {e}") from e
    return parse_dat_text(text, file=str(path))


_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0e-\x1f]")


def parse_dat_text(text: str, *, file: str) -> CompassDatFile:
    text = text.rstrip("\x1a\r\n \t").replace("\x1a", "")
    if m := _CONTROL_CHARS_RE.search(text):
        line_no = text.count("\n", 0, m.start()) + 1
        raise ParseError(file, line_no,
                         f"control character 0x{ord(m.group(0)):02x} in survey "
                         "data (would corrupt the XML output)")
    surveys: list[CompassSurvey] = []
    offset = 0  # running line offset for error locations
    for block in text.split("\x0c"):
        block_lines = block.splitlines()
        # skip leading blank lines (common after form feed)
        while block_lines and not block_lines[0].strip():
            block_lines.pop(0)
            offset += 1
        if block_lines:
            surveys.append(_parse_survey(block_lines, file=file, line_offset=offset))
        offset += len(block_lines)
    if not surveys:
        raise ParseError(file, 0, "no surveys found")
    return CompassDatFile(path=file, surveys=tuple(surveys))


def _get(lines: list[str], idx: int, file: str, off: int, what: str) -> str:
    if idx >= len(lines):
        raise ParseError(file, off + len(lines), f"unexpected end of survey: missing {what}")
    return lines[idx]


def _parse_survey(lines: list[str], *, file: str, line_offset: int) -> CompassSurvey:
    def ln(i: int) -> int:  # 1-based file line number
        return line_offset + i + 1

    # The cave-name line may be blank or absent; anchor on the SURVEY NAME line
    # instead of assuming a fixed position (seen in real files, e.g. Region_4.DAT).
    name_idx = next(
        (i for i, line in enumerate(lines[:4]) if "SURVEY NAME:" in line), None
    )
    if name_idx is None:
        raise ParseError(file, ln(0), f"no SURVEY NAME line near {lines[0]!r}")
    cave_name = lines[name_idx - 1].strip() if name_idx >= 1 else ""
    name = lines[name_idx].split("SURVEY NAME:", 1)[1].strip()
    base = name_idx  # header lines are positioned relative to SURVEY NAME

    date_line = _get(lines, base + 1, file, line_offset, "SURVEY DATE")
    if "SURVEY DATE:" not in date_line:
        raise ParseError(file, ln(base + 1), f"expected SURVEY DATE, got {date_line!r}")
    date_part = date_line.split("SURVEY DATE:", 1)[1]
    if "COMMENT:" in date_part:
        date_raw, comment = date_part.split("COMMENT:", 1)
    else:
        date_raw, comment = date_part, ""
    date_raw, comment = date_raw.strip(), comment.strip()

    team_hdr = _get(lines, base + 2, file, line_offset, "SURVEY TEAM")
    if "SURVEY TEAM:" not in team_hdr:
        raise ParseError(file, ln(base + 2), f"expected SURVEY TEAM, got {team_hdr!r}")
    team_line = _get(lines, base + 3, file, line_offset, "team names").strip()
    team: tuple[str, ...] = ()
    if team_line and team_line != "?":
        team = tuple(t.strip() for t in team_line.split(",") if t.strip())

    decl_line = _get(lines, base + 4, file, line_offset, "DECLINATION")
    m = _DECL_RE.search(decl_line)
    if not m:
        raise ParseError(file, ln(base + 4), f"cannot parse DECLINATION line: {decl_line!r}")
    fmt = FormatSpec.parse(m["fmt"], file=file, line_no=ln(base + 4))
    corrections = None
    if m["c1"] is not None:
        corrections = (float(m["c1"]), float(m["c2"]), float(m["c3"]))
    corrections2 = None
    if m["d1"] is not None:
        corrections2 = (float(m["d1"]), float(m["d2"]))

    # find column header row
    hdr_idx = None
    for i in range(base + 5, len(lines)):
        if "FROM" in lines[i] and "TO" in lines[i] and "LENGTH" in lines[i]:
            hdr_idx = i
            break
    if hdr_idx is None:
        raise ParseError(file, ln(base + 5), "missing shot column header row")
    cols = lines[hdr_idx].split()
    has_backsights = "AZM2" in cols
    expected = _HEADER_BASE + (["AZM2", "INC2"] if has_backsights else [])
    if cols[: len(expected)] != expected:
        raise ParseError(
            file, ln(hdr_idx),
            f"unexpected column header {cols!r} (expected {expected} [FLAGS COMMENTS])",
        )

    shots: list[CompassShot] = []
    placeholder_lines: list[int] = []
    n_numeric = 7 + (2 if has_backsights else 0)
    for i in range(hdr_idx + 1, len(lines)):
        line = lines[i]
        if not line.strip():
            continue
        if _is_placeholder_row(line):
            placeholder_lines.append(ln(i))
            continue
        shots.append(_parse_shot(line, n_numeric, has_backsights, file=file, line_no=ln(i)))

    return CompassSurvey(
        cave_name=cave_name,
        name=name,
        date_raw=date_raw,
        comment=comment,
        team=team,
        declination_deg=float(m["decl"]),
        format=fmt,
        corrections=corrections,
        corrections2=corrections2,
        discovery_raw=(m["disc"].strip() if m["disc"] else None),
        has_backsight_columns=has_backsights,
        shots=tuple(shots),
        source_file=file,
        placeholder_lines=tuple(placeholder_lines),
    )


def _is_placeholder_row(line: str) -> bool:
    """Compass's editor writes a template row 'From Station  To Station  0.00 ...'
    into fresh files; it is not survey data. Only this exact pattern is skipped —
    any other malformed line is still a hard error."""
    tokens = line.split()
    if tokens[:4] != ["From", "Station", "To", "Station"]:
        return False
    try:
        return all(float(t) == 0.0 for t in tokens[4:])
    except ValueError:
        return False


def _parse_shot(
    line: str, n_numeric: int, has_backsights: bool, *, file: str, line_no: int
) -> CompassShot:
    parts = line.split(None, 2 + n_numeric)
    if len(parts) < 2 + n_numeric:
        raise ParseError(file, line_no, f"shot line has too few fields: {line.strip()!r}")
    frm, to = parts[0], parts[1]
    try:
        nums = [float(x) for x in parts[2 : 2 + n_numeric]]
    except ValueError as e:
        raise ParseError(file, line_no, f"non-numeric shot value: {e}") from e
    length, bearing, inc, left, up, down, right = nums[:7]
    # The -999 missing-measurement sentinel applies to the FORESIGHT columns
    # too (a backsight-only shot records BEARING/INC as -999.00); passing it
    # through would silently average -999 into the output.
    bearing_v = None if bearing <= _BACKSIGHT_SENTINEL else bearing
    inc_v = None if inc <= _BACKSIGHT_SENTINEL else inc
    if length < 0:
        raise ParseError(file, line_no,
                         f"negative shot length {length}: invalid tape reading")
    azm2 = inc2 = None
    if has_backsights:
        azm2 = None if nums[7] <= _BACKSIGHT_SENTINEL else nums[7]
        inc2 = None if nums[8] <= _BACKSIGHT_SENTINEL else nums[8]

    flags = ShotFlags()
    comment = ""
    if len(parts) > 2 + n_numeric:
        rest = parts[2 + n_numeric].strip()
        if rest.startswith("#|"):
            end = rest.find("#", 2)
            if end == -1:
                raise ParseError(file, line_no, f"unterminated flags token: {rest!r}")
            flags = ShotFlags.parse(rest[: end + 1])
            comment = rest[end + 1 :].strip()
        else:
            comment = rest

    def lrud(v: float) -> float | None:
        if v <= _LRUD_SENTINEL:
            return None
        if v < 0:
            raise ParseError(file, line_no,
                             f"negative passage dimension {v} (not a known "
                             "missing-value sentinel)")
        return v

    return CompassShot(
        from_station=frm,
        to_station=to,
        length_ft=length,
        bearing_deg=bearing_v,
        inclination_deg=inc_v,
        left_ft=lrud(left),
        up_ft=lrud(up),
        down_ft=lrud(down),
        right_ft=lrud(right),
        azm2_deg=azm2,
        inc2_deg=inc2,
        flags=flags,
        comment=comment,
        line_no=line_no,
    )


_STATION_RE = re.compile(
    r"\s*(?P<name>[^,\[\]]+?)\s*\[\s*(?P<unit>[fm])\s*,"
    r"\s*(?P<x>-?[\d.]+)\s*,\s*(?P<y>-?[\d.]+)\s*,\s*(?P<z>-?[\d.]+)\s*\]\s*",
    re.IGNORECASE,
)


def _split_station_entries(rest: str) -> list[str]:
    """Split a link's station list on commas that are outside [brackets]."""
    entries: list[str] = []
    depth, cur = 0, ""
    for ch in rest:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        if ch == "," and depth == 0:
            entries.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        entries.append(cur)
    return entries


def parse_mak(path: str | Path) -> CompassProject:
    path = Path(path)
    try:
        text = path.read_bytes().decode("cp437")
    except UnicodeDecodeError as e:
        raise ParseError(str(path), 0, f"undecodable byte: {e}") from e
    text = text.replace("\x1a", "")

    base = None
    file_datum: str | None = None
    cur_datum: str | None = None
    cur_zone: int | None = None
    flags_raw: str | None = None
    comments: list[str] = []
    pending_params: list[str] = []
    links: list[DatLink] = []

    # split into statements: comments are whole lines starting with '/',
    # everything else accumulates until ';'
    statements: list[tuple[int, str]] = []  # (line_no, stmt)
    buf, buf_line = "", 0
    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if stripped.startswith("/"):
            if buf:
                raise ParseError(
                    str(path), line_no,
                    "comment line inside an unterminated statement (would be "
                    f"swallowed into {buf[:40]!r})")
            comments.append(stripped)
            continue
        if not stripped and not buf:
            continue
        if not buf:
            buf_line = line_no
        buf += (" " if buf else "") + stripped
        while ";" in buf:
            stmt, buf = buf.split(";", 1)
            buf = buf.strip()
            statements.append((buf_line, stmt.strip()))
            buf_line = line_no
    if buf.strip():
        raise ParseError(str(path), buf_line, f"unterminated statement: {buf.strip()!r}")

    for line_no, stmt in statements:
        if not stmt:
            continue
        head, body = stmt[0], stmt[1:]
        if head == "@":
            vals = [v.strip() for v in body.split(",")]
            if len(vals) != 5:
                raise ParseError(str(path), line_no, f"bad base location: {stmt!r}")
            try:
                base = (float(vals[0]), float(vals[1]), float(vals[2]),
                        int(vals[3]), float(vals[4]))
            except ValueError as e:
                raise ParseError(str(path), line_no,
                                 f"bad base location value: {e}") from e
        elif head == "&":
            cur_datum = body.strip()
            if file_datum is None:
                file_datum = cur_datum
        elif head == "$":
            try:
                cur_zone = int(body.strip())
            except ValueError as e:
                raise ParseError(str(path), line_no,
                                 f"bad UTM zone {body.strip()!r}") from e
        elif head == "!":
            if flags_raw is None:
                flags_raw = body.strip()
            else:
                pending_params.append(stmt)
        elif head in ("*", "%"):
            pending_params.append(stmt)
        elif head == "#":
            fname, _, rest = body.partition(",")
            stations: list[FixedStation] = []
            link_stations: list[str] = []
            if rest.strip():
                for entry in _split_station_entries(rest):
                    m = _STATION_RE.fullmatch(entry)
                    if m:
                        stations.append(
                            FixedStation(
                                name=m["name"].strip(),
                                unit=m["unit"].lower(),
                                x=float(m["x"]),
                                y=float(m["y"]),
                                z=float(m["z"]),
                                raw=entry.strip(),
                            )
                        )
                    elif entry.strip() and "[" not in entry:
                        # bare station name: a link station without coordinates
                        link_stations.append(entry.strip())
                    else:
                        raise ParseError(
                            str(path), line_no, f"bad fixed station near {entry[:40]!r}"
                        )
            links.append(
                DatLink(
                    path=fname.strip(),
                    datum=cur_datum,
                    utm_zone=cur_zone,
                    fixed_stations=tuple(stations),
                    link_stations=tuple(link_stations),
                    raw_params=tuple(pending_params),
                )
            )
            pending_params = []
        else:
            raise ParseError(str(path), line_no, f"unknown .mak directive: {stmt!r}")

    if not links:
        raise ParseError(str(path), 0, "no #linked .dat files")

    return CompassProject(
        mak_path=str(path),
        base_easting_m=base[0] if base else None,
        base_northing_m=base[1] if base else None,
        base_elevation_m=base[2] if base else None,
        base_zone=base[3] if base else None,
        convergence_deg=base[4] if base else None,
        datum=file_datum,
        flags_raw=flags_raw,
        comments=tuple(comments),
        links=tuple(links),
    )


def _resolve_case_insensitive(directory: Path, name: str) -> Path | None:
    cand = directory / name
    if cand.exists():
        return cand
    lower = name.lower()
    for p in directory.iterdir():
        if p.name.lower() == lower:
            return p
    return None


def load_project(mak_path: str | Path) -> CompassProject:
    mak_path = Path(mak_path)
    project = parse_mak(mak_path)
    dat_files = []
    for link in project.links:
        resolved = _resolve_case_insensitive(mak_path.parent, link.path)
        if resolved is None:
            raise ParseError(str(mak_path), 0, f"linked file not found: {link.path!r}")
        dat_files.append(parse_dat(resolved))
    return replace(project, dat_files=tuple(dat_files))


# fore/back disagreement (after convention correction) above this is reported
DISCREPANCY_DEG = 5.0


@dataclass(frozen=True)
class BacksightConvention:
    azimuth_corrected: bool      # True: back az recorded in the foresight sense
    inclination_corrected: bool  # True: back inc recorded in the foresight sense


def _folded_diff(a: float, b: float) -> float:
    """Angular difference folded to [0, 180]."""
    d = abs((a - b) % 360.0)
    return min(d, 360.0 - d)


def detect_backsight_convention(survey: CompassSurvey) -> BacksightConvention:
    az_folds = [
        _folded_diff(sh.azm2_deg, sh.bearing_deg)
        for sh in survey.shots
        if sh.azm2_deg is not None and sh.bearing_deg is not None
    ]
    # raw/uncorrected backsights sit near 180; corrected near 0
    az_corrected = bool(az_folds) and statistics.median(az_folds) < 90.0

    inc_votes = []
    for sh in survey.shots:
        if sh.inc2_deg is None or sh.inclination_deg is None:
            continue
        if abs(sh.inclination_deg) < 2.0 and abs(sh.inc2_deg) < 2.0:
            continue  # too flat to distinguish sign conventions
        inc_votes.append(abs(sh.inc2_deg - sh.inclination_deg)
                         < abs(sh.inc2_deg + sh.inclination_deg))
    inc_corrected = bool(inc_votes) and (sum(inc_votes) > len(inc_votes) / 2)

    return BacksightConvention(az_corrected, inc_corrected)


def average_azimuth(fore: float, back: float, *, corrected: bool) -> float:
    """Circular mean of foresight and (convention-corrected) backsight."""
    b = back if corrected else (back + 180.0) % 360.0
    x = math.cos(math.radians(fore)) + math.cos(math.radians(b))
    y = math.sin(math.radians(fore)) + math.sin(math.radians(b))
    if abs(x) < 1e-9 and abs(y) < 1e-9:
        return fore  # antipodal pair: no meaningful mean, keep the foresight
    return round(math.degrees(math.atan2(y, x)) % 360.0, 4)


def average_inclination(fore: float, back: float, *, corrected: bool) -> float:
    b = back if corrected else -back
    return round((fore + b) / 2.0, 4)


def azimuth_discrepancy(fore: float, back: float, *, corrected: bool) -> float:
    b = back if corrected else (back + 180.0) % 360.0
    return _folded_diff(fore, b)


def effective_measurements(shot, conv: BacksightConvention):
    """(bearing, inclination) after backsight averaging; None stays None only
    when neither a foresight nor a backsight reading exists."""
    bearing, inc = shot.bearing_deg, shot.inclination_deg
    if shot.azm2_deg is not None:
        if bearing is not None:
            bearing = average_azimuth(bearing, shot.azm2_deg,
                                      corrected=conv.azimuth_corrected)
        else:
            bearing = (shot.azm2_deg if conv.azimuth_corrected
                       else (shot.azm2_deg + 180.0) % 360.0)
    if shot.inc2_deg is not None:
        if inc is not None:
            inc = average_inclination(inc, shot.inc2_deg,
                                      corrected=conv.inclination_corrected)
        else:
            inc = shot.inc2_deg if conv.inclination_corrected else -shot.inc2_deg
    return bearing, inc
