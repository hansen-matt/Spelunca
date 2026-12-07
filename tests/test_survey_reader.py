import math
import tempfile
import unittest
from pathlib import Path

import numpy as np

import _path  # noqa: F401
import fixtures
import survey_reader as sr

FT = 0.3048
X0, Y0, Z0 = 300000 / FT, 3370000 / FT, -10 / FT


class CompassReaderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def read(self, opts=None, **dat_kwargs):
        return sr.read_survey(fixtures.utm_mak(self.dir, **dat_kwargs), opts or sr.ReaderOptions())

    def test_fixed_station_and_traverse(self):
        cave = self.read()
        st = cave.stations
        self.assertAlmostEqual(st["A0"].x, X0, places=3)
        self.assertAlmostEqual(st["A0"].y, Y0, places=3)
        self.assertAlmostEqual(st["A0"].z, Z0, places=6)
        self.assertAlmostEqual(st["A1"].y - Y0, 10.0, places=6)
        self.assertAlmostEqual(st["A2"].x - st["A1"].x, 8.0, places=3)
        self.assertAlmostEqual(st["A2"].z - st["A1"].z, -6.0, places=3)
        self.assertAlmostEqual(st["B1"].x - st["A1"].x, -8.0, places=6)
        self.assertIn("+units=ft", cave.crs.srs)

    def test_flags_and_disconnected(self):
        cave = self.read()
        by = {(s.from_key, s.to_key): s for s in cave.shots}
        self.assertNotIn("A3", cave.stations)            # X: excluded from everything
        self.assertIn("A4", cave.stations)               # P: positioned ...
        self.assertFalse(by[("A2", "A4")].drawn)         # ... but not drawn
        self.assertNotIn("Z1", cave.stations)
        self.assertTrue(any("not connected" in w for w in cave.warnings))

    def test_declination_and_corrections(self):
        cave = self.read(decl=10.0, caz=2.0)
        a0, a1 = cave.stations["A0"], cave.stations["A1"]
        az = math.degrees(math.atan2(a1.x - a0.x, a1.y - a0.y))
        self.assertAlmostEqual(az, 12.0, places=6)
        cave = self.read(sr.ReaderOptions(declination="-3"), decl=10.0)
        a0, a1 = cave.stations["A0"], cave.stations["A1"]
        self.assertAlmostEqual(math.degrees(math.atan2(a1.x - a0.x, a1.y - a0.y)), -3.0, places=6)

    def test_lrud_association(self):
        f = {(s.from_key, s.to_key): s for s in self.read().shots}
        self.assertEqual(f[("A0", "A1")].lrud_from[:2], (2.0, 3.0))
        self.assertEqual(f[("A0", "A1")].lrud_to[:2], (4.0, 5.0))   # next line continues
        self.assertEqual(f[("A1", "B1")].lrud_to[:2], (1.0, 1.0))   # terminal: own
        t = {(s.from_key, s.to_key): s for s in self.read(assoc="T").shots}
        self.assertEqual(t[("A1", "A2")].lrud_from[:2], (2.0, 3.0))
        self.assertEqual(t[("A1", "A2")].lrud_to[:2], (4.0, 5.0))

    def test_lonlat_fixed_stations(self):
        fixtures.write_dat(self.dir / "x.dat")
        mak = fixtures.write_mak(self.dir / "x.mak", "x.dat", "A0[F,-82.69,29.95,0]")
        cave = sr.read_survey(mak, sr.ReaderOptions(grid_convergence=False))
        self.assertEqual(cave.anchors[0][1:], (29.95, -82.69))
        self.assertIn("+zone=17", cave.crs.srs)
        self.assertTrue(any("longitude/latitude" in w for w in cave.warnings))

    def test_unset_base_location_still_reduces_to_grid(self):
        # "@0,0,0,0,0" is Compass's blank base location (e.g. Lafayette Blue's .mak):
        # its zone 0 and convergence 0 must not suppress the grid reduction
        fixtures.write_dat(self.dir / "u.dat")
        mak = fixtures.write_mak(self.dir / "u.mak", "u.dat", "A0[m,300000,3370000,-10]",
                                 preamble="@0.000,0.000,0.000,0,0.000;\n&WGS 1984;\n$17;\n")
        cave = sr.read_survey(mak)
        a0, a1 = cave.stations["A0"], cave.stations["A1"]
        lon, lat = sr.pyproj.Transformer.from_crs(cave.crs, "EPSG:4326", always_xy=True).transform(a0.x, a0.y)
        expect = sr.grid_convergence(cave.crs, lat, lon)
        self.assertGreater(expect, 0.5)
        self.assertAlmostEqual(math.degrees(math.atan2(a1.x - a0.x, a1.y - a0.y)), expect, places=4)
        # no $ line either: zone 0 is no zone, so the default zone applies
        mak = fixtures.write_mak(self.dir / "v.mak", "u.dat", "A0[m,300000,3370000,-10]",
                                 preamble="@0.000,0.000,0.000,0,0.000;\n&WGS 1984;\n")
        cave = sr.read_survey(mak)
        self.assertIn("+zone=17", cave.crs.srs)
        self.assertAlmostEqual(cave.stations["A0"].x, X0, places=3)

    def test_lone_dat_needs_anchor(self):
        dat = fixtures.write_dat(self.dir / "lone.dat")
        with self.assertRaises(sr.SurveyError):
            sr.read_survey(dat)
        cave = sr.read_survey(dat, sr.ReaderOptions(anchor=(29.95, -82.69, -5.0)))
        self.assertAlmostEqual(cave.stations["A0"].z, -5.0)


class ArianeReaderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.opts = sr.ReaderOptions(declination=0.0, grid_convergence=False)

    def tearDown(self):
        self.tmp.cleanup()

    def test_geometry_depth_and_lrud(self):
        cave = sr.read_survey(fixtures.write_tml(self.dir / "t.tml"), self.opts)
        st = cave.stations
        self.assertAlmostEqual(st["1"].y - st["0"].y, 8.0, places=3)
        self.assertAlmostEqual(st["1"].x - st["0"].x, 0.0, places=6)
        self.assertEqual(st["1"].z, -6.0)                 # z = -Depth
        shots = {s.to_name + s.from_key: s for s in cave.shots}
        self.assertEqual(shots["10"].lrud_from[:2], (2.0, 3.0))
        self.assertEqual(shots["21"].lrud_from[:2], (2.0, 3.0))  # parent shot's end
        self.assertEqual(shots["21"].lrud_to[:2], (4.0, 5.0))
        self.assertFalse(shots["32"].drawn)               # Excluded
        closure = shots["12"]
        self.assertEqual(closure.to_key, "1")             # drawn onto station 1

    def test_lrud_from_mode(self):
        opts = sr.ReaderOptions(declination=0.0, grid_convergence=False, ariane_lrud="from")
        cave = sr.read_survey(fixtures.write_tml(self.dir / "t.tml"), opts)
        first = cave.shots[0]
        self.assertEqual(first.lrud_from[:2], (2.0, 3.0))
        self.assertEqual(first.lrud_to[:2], (4.0, 5.0))

    def test_metres_and_elevation(self):
        cave = sr.read_survey(fixtures.write_tml(self.dir / "m.tml", unit="m", elevation=10), self.opts)
        st = cave.stations
        self.assertAlmostEqual(st["1"].y - st["0"].y, 8.0 / FT, places=3)
        self.assertAlmostEqual(st["1"].z, (10 - 6) / FT, places=6)

    def test_convergence_sign(self):
        # west of the zone-17 central meridian, true north points east of grid north
        cave = sr.read_survey(fixtures.write_tml(self.dir / "t.tml"),
                              sr.ReaderOptions(declination=0.0))
        a, b = cave.stations["0"], cave.stations["1"]
        grid_az = math.degrees(math.atan2(b.x - a.x, b.y - a.y))
        self.assertAlmostEqual(grid_az, 0.84, delta=0.05)

    def test_depth_gauge_shots_and_unfixed_zero_coordinates(self):
        # Genuine Ariane depth-mode data (SpeleoDB's test_simple.tml): Inclination 0,
        # the vertical in Depth, DepthIn -1, and Latitude/Longitude 0.0 on every
        # station that is not fixed.
        recs = [
            fixtures._sd(ID=0, FromID=-1, Name="E", Type="START", Depth=0, Length=0, Azimut=0,
                         Inclination=0, Latitude=29.95, Longitude=-82.69),
            fixtures._sd(ID=1, FromID=0, Name="1", Length=13, Azimut=0, Inclination=0,
                         Depth=5, DepthIn=-1, Latitude="0.0", Longitude="0.0"),
            fixtures._sd(ID=2, FromID=1, Name="2", Length=10, Azimut=90, Inclination=0,
                         Depth=5, DepthIn=-1, Latitude="0.0", Longitude="0.0"),
        ]
        path = fixtures.write_tml(self.dir / "g.tml", recs)
        for lc in (True, False):
            opts = sr.ReaderOptions(declination=0.0, grid_convergence=False, loop_closure=lc)
            st = sr.read_survey(path, opts).stations
            self.assertAlmostEqual(st["1"].y - st["0"].y, 12.0, places=6)  # sqrt(13^2 - 5^2)
            self.assertAlmostEqual(st["1"].x - st["0"].x, 0.0, places=6)
            self.assertAlmostEqual(st["2"].x - st["1"].x, 10.0, places=6)
            self.assertEqual(st["1"].z, -5.0)
        shots = sr.read_survey(path, opts).shots
        self.assertAlmostEqual(shots[0].inclination, -math.degrees(math.asin(5 / 13)), places=6)
        # null-island start: no coordinates, so it needs --anchor
        recs[0] = recs[0].replace("<Latitude>29.95</Latitude>", "<Latitude>0.0</Latitude>")
        recs[0] = recs[0].replace("<Longitude>-82.69</Longitude>", "<Longitude>0.0</Longitude>")
        with self.assertRaises(sr.SurveyError):
            sr.read_survey(fixtures.write_tml(self.dir / "z.tml", recs), self.opts)

    def test_tmlu(self):
        tags = {v: k for k, v in sr._TMLU_TAGS.items()}
        xml = fixtures.write_tml(self.dir / "t.tml").read_bytes()
        import zipfile, re
        with zipfile.ZipFile(self.dir / "t.tml") as zf:
            xml = zf.read("Data.xml").decode()
        xml = xml.replace("SurveyData>", "SRVD>")
        xml = re.sub(r"<(/?)(\w+)(/?)>", lambda m: f"<{m[1]}{tags.get(m[2], m[2])}{m[3]}>", xml)
        (self.dir / "t.tmlu").write_text(xml)
        a = sr.read_survey(self.dir / "t.tml", self.opts)
        b = sr.read_survey(self.dir / "t.tmlu", self.opts)
        self.assertEqual({k: (s.x, s.y, s.z) for k, s in a.stations.items()},
                         {k: (s.x, s.y, s.z) for k, s in b.stations.items()})
        self.assertEqual([(s.from_key, s.to_key, s.drawn) for s in a.shots],
                         [(s.from_key, s.to_key, s.drawn) for s in b.shots])

    def test_needs_coordinates(self):
        recs = fixtures.ariane_records(lat="", lon="")
        with self.assertRaises(sr.SurveyError):
            sr.read_survey(fixtures.write_tml(self.dir / "n.tml", recs), self.opts)
        opts = sr.ReaderOptions(declination=0.0, anchor=(29.95, -82.69, 0.0))
        self.assertIn("1", sr.read_survey(self.dir / "n.tml", opts).stations)


class LoopClosureTest(unittest.TestCase):
    def network(self, n=40, extra=15, seed=3):
        rng = np.random.default_rng(seed)
        st = {"F": sr.Station("F", "F", X0, Y0, 0.0)}
        edges = []
        for i in range(1, n):
            a = "F" if i == 1 else str(rng.integers(1, i))
            v = tuple(rng.normal(0, 20, 3))
            p = st[a]
            st[str(i)] = sr.Station(str(i), str(i), p.x + v[0], p.y + v[1], p.z + v[2])
            edges.append((a, str(i), v, 1 / float(np.linalg.norm(v))))
        for _ in range(extra):  # loop shots carrying a few feet of misclosure
            a, b = (str(k) for k in rng.choice(np.arange(1, n), 2, replace=False))
            v = tuple(np.array([st[b].x - st[a].x, st[b].y - st[a].y, st[b].z - st[a].z])
                      + rng.normal(0, 3, 3))
            edges.append((a, b, v, 1 / max(float(np.linalg.norm(v)), 0.5)))
        return st, edges

    def test_matches_dense_least_squares(self):
        st, edges = self.network()
        free = [k for k in st if k != "F"]
        col = {k: i for i, k in enumerate(free)}
        expect = []
        for axis in range(3):
            A = np.zeros((len(edges), len(free)))
            rhs = np.zeros(len(edges))
            for r, (a, b, v, w) in enumerate(edges):
                sw = math.sqrt(w)
                rhs[r] = sw * v[axis]
                for k, sign in ((b, 1.0), (a, -1.0)):
                    if k == "F":
                        rhs[r] -= sw * sign * (X0, Y0, 0.0)[axis]
                    else:
                        A[r, col[k]] += sw * sign
            expect.append(np.linalg.lstsq(A, rhs, rcond=None)[0])
        sr.adjust_network(st, edges, {"F"})
        for axis in range(3):
            got = np.array([(st[k].x, st[k].y, st[k].z)[axis] for k in free])
            np.testing.assert_allclose(got, expect[axis], atol=1e-6)
        self.assertEqual((st["F"].x, st["F"].y), (X0, Y0))

    def test_tree_is_unchanged(self):
        st, edges = self.network(extra=0)
        before = {k: (s.x, s.y, s.z) for k, s in st.items()}
        self.assertLess(sr.adjust_network(st, edges, {"F"}), 1e-6)
        for k, s in st.items():
            np.testing.assert_allclose((s.x, s.y, s.z), before[k], atol=1e-6)

    def test_ariane_closure_spreads_misclosure(self):
        # fixture loop 1 -> 2 -> back to 1 misses by ~10 ft north; station 1 hangs
        # off the start by one shot, so only 2 (and what hangs off it) may move
        with tempfile.TemporaryDirectory() as d:
            path = fixtures.write_tml(Path(d) / "t.tml")
            opts = sr.ReaderOptions(declination=0.0, grid_convergence=False)
            st = sr.read_survey(path, opts).stations
            raw = sr.read_survey(path, sr.ReaderOptions(declination=0.0, grid_convergence=False,
                                                        loop_closure=False)).stations
        self.assertAlmostEqual(st["1"].y, raw["1"].y, places=6)
        w1, w2 = 1 / 10, 1 / 14.1
        dy = (w2 * 14.1 / math.sqrt(2)) / (w1 + w2)   # weighted mean of 0 and +9.97
        self.assertAlmostEqual(st["2"].y - st["1"].y, dy, delta=0.01)
        self.assertEqual(st["2"].z, raw["2"].z)        # depths agree around the loop


class FixStationTest(unittest.TestCase):
    # A0 (fixed) -> A1 -> A2 -> A3: 10, 20 and 30 ft due north, level
    SHOTS = ("A0 A1 10.00 0.00 0.00 1.00 1.00 1.00 1.00\n"
             "A1 A2 20.00 0.00 0.00 1.00 1.00 1.00 1.00\n"
             "A2 A3 30.00 0.00 0.00 1.00 1.00 1.00 1.00\n")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.mak = fixtures.utm_mak(Path(self.tmp.name), shots=self.SHOTS)
        self.opts = dict(declination=0.0, grid_convergence=False)

    def tearDown(self):
        self.tmp.cleanup()

    def latlon(self, crs, x, y):
        import pyproj
        to_ll = pyproj.Transformer.from_crs(crs, "EPSG:4326", always_xy=True)
        lon, lat = to_ll.transform(x, y)
        return lat, lon

    def test_traverse_between_fixes_spreads_shift_by_length(self):
        raw = sr.read_survey(self.mak, sr.ReaderOptions(**self.opts))
        a3 = raw.stations["A3"]
        lat, lon = self.latlon(raw.crs, a3.x + 6.0, a3.y)
        cave = sr.read_survey(self.mak, sr.ReaderOptions(
            **self.opts, fix_stations=[("A3", lat, lon, None)]))
        st = cave.stations
        self.assertAlmostEqual(st["A0"].x, X0, places=3)
        for k, share in (("A1", 10 / 60), ("A2", 30 / 60), ("A3", 1.0)):
            self.assertAlmostEqual(st[k].x - raw.stations[k].x, 6.0 * share, places=3)
            self.assertAlmostEqual(st[k].y, raw.stations[k].y, places=3)
            self.assertEqual(st[k].z, raw.stations[k].z)    # plan-only: depths as surveyed
        self.assertTrue(any("A3" in n and "+6.00 E" in n for n in cave.notes))

    def test_elevation_fix_and_errors(self):
        raw = sr.read_survey(self.mak, sr.ReaderOptions(**self.opts))
        a3 = raw.stations["A3"]
        lat, lon = self.latlon(raw.crs, a3.x, a3.y)
        cave = sr.read_survey(self.mak, sr.ReaderOptions(
            **self.opts, fix_stations=[("A3", lat, lon, a3.z - 12.0)]))
        self.assertAlmostEqual(cave.stations["A2"].z - a3.z, -6.0, places=6)
        with self.assertRaises(sr.SurveyError):
            sr.read_survey(self.mak, sr.ReaderOptions(**self.opts, fix_stations=[("NOPE", lat, lon, None)]))
        with self.assertRaises(sr.SurveyError):
            sr.read_survey(self.mak, sr.ReaderOptions(**self.opts, loop_closure=False,
                                                      fix_stations=[("A3", lat, lon, None)]))

    def test_ariane_fix_by_name(self):
        path = fixtures.write_tml(Path(self.tmp.name) / "t.tml")
        raw = sr.read_survey(path, sr.ReaderOptions(**self.opts))
        s2 = raw.stations["2"]
        lat, lon = self.latlon(raw.crs, s2.x, s2.y - 3.0)
        cave = sr.read_survey(path, sr.ReaderOptions(**self.opts, fix_stations=[("2", lat, lon, None)]))
        self.assertAlmostEqual(cave.stations["2"].y - s2.y, -3.0, places=3)
        self.assertEqual(cave.stations["2"].z, s2.z)
        self.assertAlmostEqual(cave.stations["0"].y, raw.stations["0"].y, places=6)


if __name__ == "__main__":
    unittest.main()
