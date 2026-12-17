#!/usr/bin/env python
"""Trace dense drawings as single strokes plus fitted circles on separate layers."""
from __future__ import annotations

import argparse
import json
import math
from collections import Counter
from pathlib import Path

import cv2
import ezdxf
import numpy as np
from PIL import Image
from skimage.morphology import skeletonize

from rectify_photo import load_calibration, UNITS
from trace_plate import fit_circle


def extract_rings(mask, min_radius):
    """Only replace matched circular stroke edges. Leave uncertain ink for tracing."""
    contours, tree = cv2.findContours(mask, cv2.RETR_TREE, cv2.CHAIN_APPROX_NONE)
    if tree is None:
        return []
    rings = []
    for i, (_, _, j, _) in enumerate(tree[0]):
        if j < 0 or cv2.contourArea(contours[i], oriented=True) > 0:
            continue
        _, _, w, h = cv2.boundingRect(contours[i])
        if min(w, h) < min_radius*2 or max(w, h) > 1.1*min(w, h):
            continue
        inner = fit_circle(contours[j])
        if inner is None:
            continue
        outer = fit_circle(contours[i], inner)
        if outer is None or math.dist(outer[:2], inner[:2]) > max(1.4, .018*w):
            continue
        stroke = outer[2]-inner[2]
        if not .4 <= stroke <= min(16, .35*outer[2]):
            continue
        x, y, radius = (outer+inner)*.5
        if radius < min_radius:
            continue
        # Do not erase an adjoining contour or other nested strokes.
        cv2.fillPoly(mask, [contours[i], contours[j]], 0)
        rings.append((float(x), float(y), float(radius)))
    return rings


def chains(mask):
    """Walk the skeleton between endpoints/junctions, then walk residual cycles."""
    skel = skeletonize(mask > 0)
    width = skel.shape[1]
    pixels = set(np.flatnonzero(skel).tolist())
    def neighbors(i):
        x = i % width
        for dy in (-width, 0, width):
            for dx in (-1, 0, 1):
                j = i+dy+dx
                if i == j or j not in pixels or not 0 <= x+dx < width:
                    continue
                if dx and dy and (i+dx in pixels or i+dy in pixels):
                    continue
                yield j
    graph = {p: set(neighbors(p)) for p in sorted(pixels)}
    nodes = {p for p, edges in graph.items() if len(edges) != 2}
    for start in [*sorted(nodes), *graph]:
        while graph[start]:
            p = start
            path = [p]
            while graph[p]:
                q = min(graph[p])
                graph[p].remove(q)
                graph[q].remove(p)
                path.append(q)
                p = q
                if p in nodes or p == start:
                    break
            yield np.int32([(p % width, p // width) for p in path])


def convert(image, data, view, contrast, min_radius, tolerance, labels=()):
    h, w = image.shape[:2]
    x0, y0, x1, y1 = view
    if not (0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h):
        raise ValueError("Select the main view inside the rectified PNG.")
    if not (1 <= contrast <= 250 and min_radius >= 5 and 0 < tolerance <= 5):
        raise ValueError("Invalid contrast, radius or simplification tolerance.")
    if data["calibration"]:
        for x, y in data["calibration"][0]["rectified_points"]:
            if not (x0 <= x < x1 and y0 <= y < y1):
                raise ValueError("The known endpoints must lie in the selected main view.")
    gray = cv2.cvtColor(image, cv2.COLOR_RGB2GRAY)
    bg = cv2.morphologyEx(gray, cv2.MORPH_CLOSE, np.ones((29, 29), np.uint8))
    mask = cv2.threshold(cv2.subtract(bg, gray), contrast, 255, cv2.THRESH_BINARY)[1]
    # Ignore edge interpolation around the paper corners.
    mask[:4] = mask[-4:] = 0
    mask[:, :4] = mask[:, -4:] = 0
    scale = data["units_per_pixel"]
    doc = ezdxf.new("R2010")
    doc.units = UNITS[data["units"]]
    for name, color in (("VIEW_LINES", 7), ("VIEW_CIRCLES", 4), ("SHEET_REFERENCE", 9)):
        doc.layers.add(name=name, color=color)
    msp = doc.modelspace()
    def point(x, y):
        return float(x)*scale, (h-1-float(y))*scale
    if not isinstance(labels, (list, tuple)):
        raise ValueError("Labels must be a list of {box, text} objects.")
    if labels:
        doc.layers.add(name="LABELS", color=7)
        doc.styles.add("REVIEWED", font="simhei.ttf")
    for label in labels:
        if (not isinstance(label, dict) or not isinstance(label.get("text"), str)
                or not isinstance(label.get("box"), list) or len(label["box"]) != 4
                or not all(type(i) is int for i in label["box"])):
            raise ValueError("A reviewed label needs text and four integer coordinates.")
        l, t, r, b = label["box"]
        if not (0 <= l < r <= w and 0 <= t < b <= h and label["text"].strip()):
            raise ValueError("Expected a reviewed label and a tight box excluding nearby lines.")
        mask[t:b, l:r] = 0
        height = min(.56*(b-t), .65*(r-l)/max(1, len(label["text"])))
        msp.add_text(label["text"], height=height*scale,
                     dxfattribs={"style": "REVIEWED", "layer": "LABELS"}).set_placement(
                         point((l+r)/2, (t+b)/2), align=ezdxf.enums.TextEntityAlignment.MIDDLE_CENTER)
    rings = extract_rings(mask, min_radius)
    centers = []
    overlay = image.copy()
    for label in labels:
        l, t, r, b = label["box"]
        cv2.rectangle(overlay, (l,t), (r,b), (234, 105, 23), 2)
    for x, y, r in rings:
        main = x0 <= x-r and x+r < x1 and y0 <= y-r and y+r < y1
        layer = "VIEW_CIRCLES" if main else "SHEET_REFERENCE"
        ent = msp.add_circle(point(x, y), r*scale, dxfattribs={"layer": layer})
        centers.append(dict(handle=ent.dxf.handle, layer=layer, rectified_center=[x, y],
                            cad_center=point(x, y), radius=r*scale))
        cv2.circle(overlay, (round(x), round(y)), round(r), (0, 165, 125), 2, cv2.LINE_AA)
    for path in chains(mask):
        if len(path) < 3:
            continue
        closed = bool(np.array_equal(path[0], path[-1]))
        points = cv2.approxPolyDP(path, tolerance, closed).reshape(-1, 2)
        if len(points) < 2:
            continue
        x, y, dx, dy = cv2.boundingRect(points)
        main = x >= x0 and y >= y0 and x+dx <= x1 and y+dy <= y1
        attrs = {"layer": "VIEW_LINES" if main else "SHEET_REFERENCE"}
        coords = [point(*p) for p in points]
        if len(coords) == 2:
            msp.add_line(*coords, dxfattribs=attrs)
        else:
            msp.add_lwpolyline(coords, close=closed, dxfattribs=attrs)
        cv2.polylines(overlay, [points], closed, (10, 113, 198), 2, cv2.LINE_AA)
    if len(msp) <= len(labels) or doc.audit().has_errors:
        raise ValueError("Empty or corrupt trace. Check contrast and input.")
    counts = Counter(e.dxftype() for e in msp)
    layers = Counter(e.dxf.layer for e in msp)
    report = dict(status="needs_review", units=data["units"], main_view=view,
                  contrast=contrast, min_radius=min_radius, tolerance=tolerance,
                  counts=counts, layers=layers, circles=centers, reviewed_labels=labels,
                  source_sha256=data["source_sha256"],
                  warnings=["Only the selected view uses the reference dimension.",
                            "Check broken/merged strokes. Only supplied labels become TEXT. Dimensions are traced.",
                            "Check fitted circles and dimensions independently before use."])
    return doc, report, overlay


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--image", type=Path, required=True)
    ap.add_argument("--calibration", type=Path, required=True)
    ap.add_argument("--main-view", type=int, nargs=4, required=True, metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"))
    ap.add_argument("--contrast", type=int, default=38, help="Local dark stroke contrast above background")
    ap.add_argument("--min-radius", type=int, default=12)
    ap.add_argument("--tolerance", type=float, default=1.2, help="Simplification in rectified pixels")
    ap.add_argument("--output-dir", type=Path, required=True)
    ap.add_argument("--labels", type=Path, help="Reviewed transcription boxes in rectified pixels.")
    ap.add_argument("--dwg-output", type=Path, help="Also save a new DWG using desktop AutoCAD.")
    args = ap.parse_args()
    out = args.output_dir
    try:
        if out.exists() and any(out.iterdir()):
            ap.error("Choose a new or empty output directory.")
        data = load_calibration(args.calibration, args.image)
        with Image.open(args.image) as raw:
            image = np.asarray(raw.convert("RGB"))
        labels = json.loads(args.labels.read_text(encoding="utf-8-sig")) if args.labels else []
        doc, report, overlay = convert(image, data, args.main_view, args.contrast,
                                       args.min_radius, args.tolerance, labels)
        out.mkdir(parents=True, exist_ok=True)
        doc.saveas(out/"sheet.dxf")
        Image.fromarray(overlay).save(out/"overlay.png")
        (out/"trace.json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
        print(out, report["counts"], report["layers"])
        if args.dwg_output:
            from image_to_dxf_open_source import convert_dxf_to_dwg
            print(convert_dxf_to_dwg((out/"sheet.dxf").resolve(), args.dwg_output.resolve()))
    except (ValueError, OSError, cv2.error) as exc:
        ap.error(str(exc))


if __name__ == "__main__":
    main()
