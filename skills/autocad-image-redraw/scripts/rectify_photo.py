#!/usr/bin/env python
"""Rectify one flat sheet. Only an explicit drawing dimension establishes units."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps

from preflight_image_redraw import sha256

UNITS = {"unitless": 0, "in": 1, "ft": 2, "mm": 4, "cm": 5, "m": 6}


def validate_quad(points, width, height):
    q = np.asarray(points, np.float32).reshape(4, 2)
    if not np.isfinite(q).all() or (q < 0).any() or (q > [width-1, height-1]).any():
        raise ValueError("Corners must be finite and inside the EXIF-normalized photo.")
    if not cv2.isContourConvex(q) or cv2.contourArea(q, oriented=True) < 0.01 * width * height:
        raise ValueError("Use four distinct sheet corners in TL, TR, BR, BL order.")
    edges = np.roll(q, -1, axis=0) - q
    if np.min(np.linalg.norm(edges, axis=1)) < 20:
        raise ValueError("A sheet edge is too short for reliable rectification.")
    return q


def detect_sheet(gray):
    """Largest bright, fully visible quadrilateral. No fallback to a bounding box."""
    height, width = gray.shape
    blur = cv2.GaussianBlur(gray, (5, 5), 0)
    threshold, _ = cv2.threshold(blur, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    candidates = []
    for level in (threshold, 160, 190):
        mask = cv2.threshold(blur, level, 255, cv2.THRESH_BINARY)[1]
        for c in cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]:
            area = cv2.contourArea(c)
            if area < .12 * width * height:
                continue
            q = cv2.approxPolyDP(c, .015 * cv2.arcLength(c, True), True).reshape(-1, 2)
            if len(q) != 4 or (q < 3).any() or (q > [width-4, height-4]).any():
                continue
            if abs(cv2.contourArea(q) - area) > .045 * area:
                continue
            if cv2.contourArea(q, oriented=True) < 0:
                q = q[::-1]
            q = np.roll(q, -np.argmin(q.sum(axis=1)), axis=0).astype(np.float32)
            if not cv2.isContourConvex(q):
                continue
            window = min(11, max(3, min(width, height)//180))
            cv2.cornerSubPix(gray, q, (window, window), (-1, -1),
                             (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 35, .01))
            candidates.append((area, q))
    if not candidates:
        raise ValueError("No complete bright page found. Check cropping or supply --corners.")
    return validate_quad(max(candidates, key=lambda v: v[0])[1], width, height)


def rectify(image, aspect, corners=None, long_edge=2970):
    w, h = aspect
    if not all(math.isfinite(v) and v > 0 for v in aspect) or not .2 <= w/h <= 5:
        raise ValueError("Supply the actual sheet width:height ratio, e.g. --aspect 297 210.")
    if not 300 <= long_edge <= 8000:
        raise ValueError("--long-edge must be 300..8000 pixels.")
    q = (detect_sheet(cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)) if corners is None
         else validate_quad(corners, image.shape[1], image.shape[0]))
    width, height = [round(long_edge * (v/max(w, h))) for v in aspect]
    target = np.float32([[0, 0], [width-1, 0], [width-1, height-1], [0, height-1]])
    matrix = cv2.getPerspectiveTransform(q, target)
    result = cv2.warpPerspective(image, matrix, (width, height), flags=cv2.INTER_CUBIC)
    return result, q, matrix


def calibration(matrix, size, anchor, length, units, space):
    if anchor is None and length is None and units is None:
        return {"units": "unitless", "units_per_pixel": 1., "calibration": []}
    if anchor is None or length is None or units not in UNITS or units == "unitless":
        raise ValueError("Supply --anchor, --length and --units together.")
    pts = np.asarray(anchor, np.float64).reshape(2, 2)
    if not np.isfinite(pts).all() or not math.isfinite(length) or length <= 0:
        raise ValueError("Invalid anchor or known length.")
    if space == "source":
        flat = cv2.perspectiveTransform(pts[None], matrix)[0]
        source = pts
    else:
        flat = pts
        source = cv2.perspectiveTransform(pts[None], np.linalg.inv(matrix))[0]
    width, height = size
    if not np.isfinite(flat).all() or (flat < -1e-5).any() or (flat > [width-1+1e-5, height-1+1e-5]).any():
        raise ValueError("Both anchor endpoints must be on the rectified sheet.")
    distance = math.dist(*flat)
    if distance < 10:
        raise ValueError("Anchor spans fewer than 10 rectified pixels. Choose a longer reference.")
    scale = length/distance
    cad = [[x*scale, (height-1-y)*scale] for x, y in flat]
    return {"units": units, "units_per_pixel": scale, "calibration": [{
        "id": "length-1", "view_id": "main", "method": "dimension-anchor",
        "source_points": source.tolist(), "rectified_points": flat.tolist(),
        "cad_points": cad, "pixel_length": distance, "value": length, "units": units,
        "evidence_level": "known", "source_refs": ["provided length and endpoints"]}]}


def load_calibration(path, image):
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or data.get("rectified_sha256") != sha256(Path(image)):
        raise ValueError("Use the exact rectified PNG belonging to this calibration.")
    scale = data.get("units_per_pixel")
    if (type(scale) not in (float, int) or not math.isfinite(scale) or scale <= 0
            or not isinstance(data.get("units"), str) or data["units"] not in UNITS
            or not isinstance(data.get("calibration"), list)):
        raise ValueError("Invalid scale or unit.")
    if data["units"] == "unitless" and (data["calibration"] or scale != 1):
        raise ValueError("A unitless photo must keep its original rectified pixel scale.")
    if data["units"] != "unitless":
        if len(data.get("calibration", [])) != 1:
            raise ValueError("Missing physical length reference.")
        ref = data["calibration"][0]
        try:
            expected = math.dist(*ref["rectified_points"])*scale
            matches = ref["units"] == data["units"] and math.isclose(expected, ref["value"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("Invalid length reference.") from exc
        if not matches:
            raise ValueError("Scale does not match its reference.")
    return data


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--image", type=Path, required=True)
    ap.add_argument("--output-dir", type=Path, required=True)
    ap.add_argument("--aspect", type=float, nargs=2, required=True, metavar=("WIDTH", "HEIGHT"))
    ap.add_argument("--long-edge", type=int, default=2970)
    ap.add_argument("--corners", type=float, nargs=8, help="EXIF-normalized TL TR BR BL pixel pairs")
    ap.add_argument("--anchor", type=float, nargs=4, help="Two endpoints x1 y1 x2 y2")
    ap.add_argument("--anchor-space", choices=["source", "rectified"], default="rectified")
    ap.add_argument("--length", type=float)
    ap.add_argument("--units", choices=sorted(set(UNITS) - {"unitless"}))
    args = ap.parse_args()
    out = args.output_dir
    try:
        with Image.open(args.image) as raw:
            source = np.asarray(ImageOps.exif_transpose(raw).convert("RGB"))
        flat, corners, matrix = rectify(source, args.aspect, args.corners, args.long_edge)
        size = flat.shape[1::-1]
        result = calibration(matrix, size, args.anchor, args.length, args.units, args.anchor_space)
        if out.exists() and any(out.iterdir()):
            ap.error("Choose a new or empty output directory.")
        out.mkdir(exist_ok=True, parents=True)
        Image.fromarray(flat).save(out/"rectified.png")
        overlay = source.copy()
        cv2.polylines(overlay, [np.int32(corners)], True, (0, 190, 160), 4, cv2.LINE_AA)
        for i, p in enumerate(corners):
            cv2.circle(overlay, tuple(np.int32(p)), 13, (240, 90, 10), -1, cv2.LINE_AA)
            cv2.putText(overlay, str(i+1), tuple(np.int32(p)+[18, 12]), 0, 1.2, (255, 95, 0), 3)
        if result["calibration"]:
            a, b = np.int32(result["calibration"][0]["source_points"])
            cv2.line(overlay, a, b, (230, 50, 25), 4, cv2.LINE_AA)
        Image.fromarray(overlay).save(out/"corners.jpg", quality=94)
        result.update(tool="rectify_photo/1.0", status="needs_review",
                      source=args.image.name, source_sha256=sha256(args.image),
                      rectified_sha256=sha256(out/"rectified.png"), rectified_size=size,
                      normalized_size=source.shape[1::-1], aspect=args.aspect,
                      corners=corners.tolist(), automatic=args.corners is None,
                      source_to_rectified=matrix.tolist(),
                      warnings=["Check paper corners, orientation and selected view.",
                                "Paper aspect alone does not establish part dimensions."])
        (out/"calibration.json").write_text(json.dumps(result, indent=2, allow_nan=False), encoding="utf-8")
        print(out/"calibration.json", result["units"], result["units_per_pixel"])
    except (ValueError, OSError, cv2.error) as exc:
        ap.error(str(exc))


if __name__ == "__main__":
    main()
