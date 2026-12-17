"""Run with python -m unittest discover -s tests. No desktop CAD needed."""
import json
import math
from pathlib import Path
import sys
import tempfile
import unittest

import cv2
import ezdxf
import numpy as np
from PIL import Image

SCRIPTS = Path(__file__).resolve().parents[1]/"skills"/"autocad-image-redraw"/"scripts"
sys.path.insert(0, str(SCRIPTS))
import image_to_dxf_open_source as baseline
from preflight_image_redraw import sha256
from rectify_photo import calibration, load_calibration, rectify
from trace_plate import trace
from trace_sheet import convert


class PhotoTests(unittest.TestCase):
    def test_legacy_line_detection(self):
        mask = np.zeros((160, 240), dtype=np.uint8)
        cv2.line(mask, (20, 80), (210, 80), 255, 2)
        lines = baseline.detect_lines(mask, 40, 5, 20, 1.5)
        self.assertTrue(any(abs(x1-x2) > 150 and y1 == y2 for x1, y1, x2, y2 in lines))

    def test_perspective_and_anchor(self):
        paper = np.full((600, 900, 3), 255, dtype=np.uint8)
        for x in (231, 641):
            cv2.circle(paper, (x, 236), 54, (0, 0, 0), 5)
        src = np.float32([[0, 0], [899, 0], [899, 599], [0, 599]])
        dst = np.float32([[124, 81], [842, 115], [929, 700], [47, 631]])
        warp = cv2.getPerspectiveTransform(src, dst)
        photo = cv2.warpPerspective(paper, warp, (1000, 770))
        img, corners, matrix = rectify(photo, (3, 2), long_edge=900)
        self.assertLess(abs(corners-dst).max(), 2)
        anchor = cv2.perspectiveTransform(np.float64([[[100, 531], [800, 531]]]), warp)
        cal = calibration(matrix, (900, 600), anchor, 140, "mm", "source")
        cal.update(source="photo", source_sha256="example")
        doc, info, _ = convert(img, cal, [10, 10, 890, 590], 80, 12, 1)
        self.assertEqual(doc.units, 4)
        circles = list(doc.modelspace().query("CIRCLE"))
        self.assertEqual(len(circles), 2)
        self.assertAlmostEqual(math.dist(*(e.dxf.center for e in circles)), 82, delta=.35)
        self.assertEqual(info["status"], "needs_review")

    def test_no_dimension_no_scale(self):
        self.assertEqual(calibration(np.eye(3), (300, 400), None, None, None, "source")["units"], "unitless")
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)/"test.dxf"
            baseline.write_dxf(output, (100, 150, 3), 1, [], [], [], True)
            self.assertEqual(ezdxf.readfile(output).units, 0)

    def test_bad_corners_and_references(self):
        image = np.full((500, 500, 3), 255, dtype=np.uint8)
        for pts in (None, [0, 0, 450, 0, 0, 450, 450, 450], [-2, 0, 450, 0, 450, 450, 0, 450]):
            with self.assertRaises(ValueError):
                rectify(image, (1, 1), pts)
        for pts, length, unit in [([45, 5, 45, 5], 5, "mm"), ([1, 5, 140, 5], 5, "mm"),
                                  ([5, 5, 49, 5], None, "mm"), ([5, 5, 49, 5], -2, "mm"),
                                  ([5, 5, 49, 5], float("nan"), "mm"), ([5, 5, 49, 5], 50, None)]:
            with self.assertRaises(ValueError):
                calibration(np.eye(3), (100, 100), pts, length, unit, "rectified")

    def test_mismatched_image_and_calibration(self):
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp)/"图纸.png"
            Image.new("RGB", (400, 300), "white").save(file)
            ref = calibration(np.eye(3), (400, 300), [25, 25, 225, 25], 100, "mm", "rectified")
            ref["rectified_sha256"] = sha256(file)
            metadata = Path(tmp)/"ref.json"
            metadata.write_text(json.dumps(ref), encoding="utf8")
            self.assertEqual(load_calibration(metadata, file)["units_per_pixel"], .5)
            Image.new("RGB", (400, 300), "black").save(file)
            with self.assertRaises(ValueError):
                load_calibration(metadata, file)

    def test_concentric_no_duplicate_strokes(self):
        img = np.full((600, 600, 3), 255, dtype=np.uint8)
        for r in [130, 72]:
            cv2.circle(img, (300, 300), r, (0, 0, 0), 5)
        doc, info, _ = convert(img, self.data(), [5, 5, 595, 595], 38, 12, 1.2)
        self.assertEqual(info["counts"], {"CIRCLE": 2})
        self.assertFalse(doc.audit().has_errors)

    @staticmethod
    def data():
        return dict(source="synthetic.png", source_sha256="test", units="unitless",
                    units_per_pixel=1, calibration=[])

    def test_plate_slot(self):
        img = np.full((600, 600, 3), 255, dtype=np.uint8)
        cv2.rectangle(img, (60, 60), (540, 540), (0, 0, 0), 5)
        cv2.line(img, (130, 210), (130, 390), (0, 0, 0), 5)
        cv2.line(img, (210, 210), (210, 390), (0, 0, 0), 5)
        for y, angle in [(210, 180), (390, 0)]:
            cv2.ellipse(img, (170, y), (40, 40), 0, angle, angle+180, (0, 0, 0), 5)
        cv2.circle(img, (360, 300), 63, (0, 0, 0), 5)
        _, doc, _, skipped = trace(img, self.data(), [20, 20, 580, 580])
        self.assertFalse(skipped)
        m = doc.modelspace()
        self.assertTrue(m.query("LWPOLYLINE")[0].closed)
        self.assertEqual(len(m.query("CIRCLE")), 1)
        self.assertEqual(len(m.query("ARC")), 2)
        self.assertEqual(len(m.query("LINE")), 2)
        self.assertFalse(doc.audit().has_errors)


if __name__ == "__main__":
    unittest.main()
