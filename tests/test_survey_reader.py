import math
import tempfile
import unittest
from pathlib import Path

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

    def test_needs_coordinates(self):
        recs = fixtures.ariane_records(lat="", lon="")
        with self.assertRaises(sr.SurveyError):
            sr.read_survey(fixtures.write_tml(self.dir / "n.tml", recs), self.opts)
        opts = sr.ReaderOptions(declination=0.0, anchor=(29.95, -82.69, 0.0))
        self.assertIn("1", sr.read_survey(self.dir / "n.tml", opts).stations)


if __name__ == "__main__":
    unittest.main()
