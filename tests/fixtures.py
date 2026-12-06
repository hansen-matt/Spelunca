"""Small synthetic survey files for the tests."""
from __future__ import annotations

import zipfile
from pathlib import Path

DAT_HEADER = """TINY
SURVEY NAME: {name}
SURVEY DATE: 6 1 2020  COMMENT:test
SURVEY TEAM:
A Caver
DECLINATION: {decl:7.2f}  FORMAT: DDDDLUDRLADN{assoc}  CORRECTIONS:  {caz:.2f} 0.00 0.00

    FROM       TO   LENGTH  BEARING      INC     LEFT       UP     DOWN    RIGHT   FLAGS  COMMENTS

"""

# A0 -> A1 north 10 ft level, A1 -> A2 east 10 ft and down 6 (inc -36.87, L 10),
# A1 -> B1 branch west, A2 -> A3 excluded (X), A2 -> A4 plot-excluded (P),
# Z1 -> Z2 is disconnected from the fixed station.
DAT_SHOTS = """A0 A1 10.00 0.00 0.00 2.00 1.00 1.00 3.00
A1 A2 10.00 90.00 -36.87 4.00 1.00 1.00 5.00
A1 B1 8.00 270.00 0.00 1.00 1.00 1.00 1.00
A2 A3 5.00 0.00 0.00 1.00 1.00 1.00 1.00 #|X#
A2 A4 5.00 180.00 0.00 1.00 1.00 1.00 1.00 #|P# plot excluded
Z1 Z2 5.00 0.00 0.00 1.00 1.00 1.00 1.00
"""


def write_dat(path: Path, decl: float = 0.0, assoc: str = "", caz: float = 0.0,
              shots: str = DAT_SHOTS, name: str = "s1") -> Path:
    path.write_text(DAT_HEADER.format(name=name, decl=decl, assoc=assoc, caz=caz) + shots
                    + "\x0c\n", encoding="cp437")
    return path


def write_mak(path: Path, dat_name: str, fixed: str, preamble: str = "") -> Path:
    path.write_text(f"{preamble}#{dat_name},{fixed};\n", encoding="cp437")
    return path


def utm_mak(directory: Path, **dat_kwargs) -> Path:
    """UTM zone 17 WGS84, A0 fixed at (300000 m, 3370000 m, -10 m)."""
    write_dat(directory / "tiny.dat", **dat_kwargs)
    return write_mak(directory / "tiny.mak", "tiny.dat", "A0[m,300000,3370000,-10]",
                     preamble="@300000.000,3370000.000,0.000,17,0.000;\n&WGS 1984;\n$17;\n")


def _sd(**f) -> str:
    keys = ["Azimut", "ClosureToID", "Comment", "Date", "Depth", "DepthIn", "Down",
            "Excluded", "FromID", "ID", "Inclination", "Latitude", "Left", "Length",
            "Longitude", "Name", "Right", "Section", "Type", "Up"]
    defaults = {"ClosureToID": "-1", "Comment": "", "Date": "2020-06-01", "Excluded": "false",
                "Section": "main", "Type": "REAL", "Up": "1", "Down": "1"}
    out = []
    for k in keys:
        v = f.get(k, defaults.get(k, ""))
        out.append(f"<{k}>{v}</{k}>" if v != "" else f"<{k}/>")
    return "<SurveyData>" + "".join(out) + "</SurveyData>"


def ariane_records(lat=29.95, lon=-82.69):
    return [
        _sd(ID=0, FromID=-1, Name="E", Type="START", Depth=0, Length=0, Azimut=0,
            Latitude=lat, Longitude=lon),
        # E -> 1: 10 ft north, 6 ft down (Depth 6), LRUD at station 1
        _sd(ID=1, FromID=0, Name="1", Length=10, Azimut=0, Inclination=-36.87,
            Depth=6, DepthIn=0, Left=2, Right=3),
        # 1 -> 2: 10 ft east level
        _sd(ID=2, FromID=1, Name="2", Length=10, Azimut=90, Inclination=0,
            Depth=6, DepthIn=6, Left=4, Right=5),
        # 2 -> 3 excluded
        _sd(ID=3, FromID=2, Name="3", Length=5, Azimut=90, Inclination=0,
            Depth=6, DepthIn=6, Left=1, Right=1, Excluded="true"),
        # 2 -> 4 closes back onto station 1
        _sd(ID=4, FromID=2, Name="1", Length=14.1, Azimut=225, Inclination=0,
            Depth=6, DepthIn=6, Left=1, Right=1, ClosureToID=1),
    ]


def write_tml(path: Path, records=None, unit: str = "ft", magnetic: str = "true",
              elevation: float = 0.0) -> Path:
    records = records if records is not None else ariane_records()
    xml = ('<?xml version="1.0" encoding="utf-8"?><CaveFile><Data>' + "".join(records)
           + f"</Data><caveName>tiny</caveName><firstStartAbsoluteElevation>{elevation}"
           f"</firstStartAbsoluteElevation><unit>{unit}</unit>"
           f"<useMagneticAzimuth>{magnetic}</useMagneticAzimuth></CaveFile>")
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Data.xml", xml)
    return path
