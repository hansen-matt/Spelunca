"""Magnetic declination lookup.

No geomagnetic model ships with Spelunca. If the pure-python pyIGRF14 (or the
older pyIGRF) package is importable, declination comes from IGRF; pass
--igrf-path to append a directory containing it to sys.path (for example the
site-packages of a SpeleoDB virtualenv). Without it, callers get None.
"""
from __future__ import annotations

import datetime
import sys

_module = None
_tried = False


def configure(igrf_path: str | None) -> None:
    global _tried
    if igrf_path and igrf_path not in sys.path:
        sys.path.append(igrf_path)  # appended: system packages keep priority
        _tried = False


def _load():
    global _module, _tried
    if not _tried:
        _tried = True
        for name in ("pyIGRF14", "pyIGRF"):
            try:
                _module = __import__(name)
                break
            except Exception:
                continue
    return _module


def available() -> bool:
    return _load() is not None


def decimal_year(date: datetime.date) -> float:
    start = datetime.date(date.year, 1, 1)
    days = (datetime.date(date.year + 1, 1, 1) - start).days
    return date.year + (date - start).days / days


def declination(lat: float, lon: float, date: datetime.date | None) -> float | None:
    """Declination in degrees (east positive), or None if no model is available."""
    mod = _load()
    if mod is None:
        return None
    if date is None:
        date = datetime.date.today()
    return float(mod.igrf_value(lat, lon, 0.0, decimal_year(date))[0])
