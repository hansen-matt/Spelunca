import math
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

import _path  # noqa: F401
import fixtures
import passages
import shapefile
import survey_reader as sr

ROOT = Path(__file__).resolve().parent.parent


class PassageGeometryTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.dir = Path(cls.tmp.name)
        cls.mak = fixtures.utm_mak(cls.dir)
        cls.cave = sr.read_survey(cls.mak)
        cls.recs = passages.build_passages(cls.cave)
        cls.by = {(r.record["FR_STATION"], r.record["TO_STATION"]): r for r in cls.recs}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def assertPoint(self, p, q, places=6):
        self.assertAlmostEqual(p[0], q[0], places=places)
        self.assertAlmostEqual(p[1], q[1], places=places)

    def test_drawn_set(self):
        self.assertEqual(set(self.by), {("A0", "A1"), ("A1", "A2"), ("A1", "B1")})

    def test_vertex_order_and_z(self):
        st = self.cave.stations
        a0, a1, a2 = st["A0"], st["A1"], st["A2"]
        r = self.by[("A0", "A1")]
        p = r.shape.points
        self.assertEqual(len(p), 5)
        self.assertPoint(p[0], p[4])
        self.assertPoint(p[0], (a0.x - 2, a0.y))          # from-left: west of a north shot
        self.assertPoint(p[3], (a0.x + 3, a0.y))          # from-right
        # 90 deg turn: to end across the bisector, offsets averaged over the two shots'
        # perpendiculars ((L+R) * cos 45 wide), with the next line's LRUD (4, 5)
        self.assertPoint(p[1], (a1.x - 4 / 2, a1.y + 4 / 2))
        self.assertPoint(p[2], (a1.x + 5 / 2, a1.y - 5 / 2))
        z = self.by[("A1", "A2")].shape.z
        self.assertEqual(z, [a1.z, a2.z, a2.z, a1.z, a1.z])
        self.assertEqual(self.by[("A1", "A2")].record["ELEVATION"], math.trunc(a2.z))

    def test_joint_is_shared(self):
        a, b = self.by[("A0", "A1")].shape.points, self.by[("A1", "A2")].shape.points
        self.assertPoint(a[1], b[0])
        self.assertPoint(a[2], b[3])

    def test_branch_uses_own_perpendicular(self):
        a1 = self.cave.stations["A1"]
        p = self.by[("A1", "B1")].shape.points
        self.assertPoint(p[0], (a1.x, a1.y - 1))  # heading west: left is south
        self.assertPoint(p[3], (a1.x, a1.y + 1))

    def test_min_width(self):
        recs = passages.build_passages(self.cave, min_width=10)
        r = {(x.record["FR_STATION"], x.record["TO_STATION"]): x for x in recs}[("A1", "B1")]
        self.assertAlmostEqual(math.dist(r.shape.points[0], r.shape.points[3]), 10.0)

    def test_zero_lrud_drawn_four_feet_wide(self):
        a = sr.Station("a", "a", 0.0, 0.0, 0.0)
        b = sr.Station("b", "b", 0.0, 10.0, 0.0)
        shot = sr.Shot("a", "b", "a", "b", 10.0, 0.0, 0.0, (0, 0, 1, 1), (0, 3, 1, 1), "s")
        cave = sr.Cave("z", self.cave.crs, {"a": a, "b": b}, [shot])
        p = passages.build_passages(cave)[0].shape.points
        self.assertAlmostEqual(math.dist(p[0], p[3]), 4.0)   # L = R = 0 -> 2 ft each side
        self.assertAlmostEqual(math.dist(p[1], p[2]), 3.0)   # one wall measured: as surveyed
        p = passages.build_passages(cave, zero_width=0)[0].shape.points
        self.assertAlmostEqual(math.dist(p[0], p[3]), 0.0)

    def test_reader_interface(self):
        reader = passages.PassageReader(self.recs)
        with reader as shp:
            recs = list(shp.iterShapeRecords())
        self.assertEqual(recs[0].shape.shapeType, shapefile.POLYGONZ)
        xs = [x for r in recs for x, _ in r.shape.points]
        self.assertEqual(reader.bbox[0], min(xs))
        self.assertEqual(reader.zbox, [min(z for r in recs for z in r.shape.z),
                                       max(z for r in recs for z in r.shape.z)])

    def test_shapefile_export_roundtrip(self):
        out = self.dir / "tiny_3Dpas.zip"
        passages.SurveySource(self.cave).export_shapefile(str(out))
        with zipfile.ZipFile(out) as zf:
            self.assertIn("tiny_3Dpas.prj", zf.namelist())
        src = passages.open_input(str(out))
        self.assertIsInstance(src, passages.ShapefileSource)
        with src.open() as shp:
            shapes = shp.shapes()
            self.assertEqual(len(shapes), 3)
            self.assertEqual(shapes[0].shapeType, shapefile.POLYGONZ)
            self.assertEqual(len(shapes[0].points), 5)
            self.assertEqual(list(shapes[0].z), self.recs[0].shape.z)

    def test_zip_of_raw_survey(self):
        z = self.dir / "raw.zip"
        with zipfile.ZipFile(z, "w") as zf:
            zf.write(self.mak, "tiny.mak")
            zf.write(self.dir / "tiny.dat", "tiny.dat")
        self.assertIsInstance(passages.open_input(str(z)), passages.SurveySource)


class CommandLineTest(unittest.TestCase):
    def run_tool(self, *args):
        return subprocess.run([sys.executable, *args], cwd=ROOT, capture_output=True, text=True)

    def test_render_mak_tml_and_bbox(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            mak = fixtures.utm_mak(d)
            tml = fixtures.write_tml(d / "t.tml")
            for src in (mak, tml):
                out = d / (src.stem + ".svg")
                res = self.run_tool("spelunca.py", "-o", str(out), "--declination", "0",
                                    "--export-shapefile", str(d / (src.stem + "_3Dpas.zip")), str(src))
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertIn("<polygon", out.read_text())
            res = self.run_tool("spelunca.py", "-o", str(d / "again.svg"), str(d / "tiny_3Dpas.zip"))
            self.assertEqual(res.returncode, 0, res.stderr)
            res = self.run_tool("find_bounding_box.py", "--declination", "0", str(mak), str(tml))
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(len(res.stdout.split()), 6)

    def test_tag_surveys(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            mak = fixtures.utm_mak(d)
            plain, tagged = d / "plain.svg", d / "tagged.svg"
            for out, extra in ((plain, ()), (tagged, ("--tag-surveys",))):
                res = self.run_tool("spelunca.py", "-o", str(out), "--declination", "0", *extra, str(mak))
                self.assertEqual(res.returncode, 0, res.stderr)
            self.assertNotIn("data-survey", plain.read_text())
            text = tagged.read_text()
            self.assertEqual(text.count("data-survey="), text.count("<polygon"))


    def test_smooth_gradients(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            mak = fixtures.utm_mak(d)
            out = d / "smooth.svg"
            res = self.run_tool("spelunca.py", "-o", str(out), "--declination", "0", "--smooth-gradients", str(mak))
            self.assertEqual(res.returncode, 0, res.stderr)
            text = out.read_text()
            self.assertNotIn("objectBoundingBox", text)
            if "<linearGradient" in text:
                self.assertIn('gradientUnits="userSpaceOnUse"', text)


if __name__ == "__main__":
    unittest.main()
