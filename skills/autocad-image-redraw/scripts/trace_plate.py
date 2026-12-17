#!/usr/bin/env python
"""Fit closed black strokes in ONE rectified plate view. Always review the overlay."""
from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import cv2
import ezdxf
import numpy as np
from PIL import Image

from rectify_photo import UNITS, load_calibration


def fit_circle(contour, inner=None):
    """Trim local spurs from touching leaders before checking radial residuals."""
    points = contour[:, 0].astype(float)
    if inner is not None:
        radii = np.linalg.norm(points - inner[:2], axis=1)
        keep = abs(radii - np.median(radii)) < max(2., inner[2]*.06)
        if keep.mean() < .73:
            return None
        points = points[keep]
    use = points
    for _ in range(4):
        a = np.column_stack((2 * use, np.ones(len(use))))
        x, y, k = np.linalg.lstsq(a, (use**2).sum(axis=1), rcond=None)[0]
        radius = math.sqrt(max(0, k+x*x+y*y))
        errors = abs(np.linalg.norm(points - [x, y], axis=1) - radius)
        use = points[errors <= max(np.quantile(errors, .85), 1.0)]
    if radius < 4 or np.quantile(errors, .85) > max(1.7, .025*radius):
        return None
    return np.array([x, y, radius])


def slot(contour):
    """Axis-aligned obround. Both caps must fit, not just its bounding rectangle."""
    points = contour[:, 0].astype(float)
    low, high = points.min(axis=0), points.max(axis=0)
    axis = int(np.argmax(high-low))
    length, width = sorted(high-low, reverse=True)
    if width < 10 or length < 1.4*width:
        return None
    r = width / 2
    center = (high+low)/2
    half = (length-width)/2
    offsets = abs(points - center)
    offsets[:, axis] = np.maximum(0, offsets[:, axis]-half)
    if np.quantile(abs(np.linalg.norm(offsets, axis=1)-r), .95) > max(2., r*.06):
        return None
    return axis, np.array([*center, half, r])


def polygon_centerline(outer, inner):
    """Fit each straight section to both ink edges, intersect adjacent lines."""
    perimeter = cv2.arcLength(outer, True)
    corners = cv2.approxPolyDP(outer, max(2., perimeter*.0018), True)[:, 0].astype(float)
    if not 3 <= len(corners) <= 96:
        raise ValueError("No clear polygonal outline. Check the ROI or use a semantic spec.")
    edges = np.concatenate((outer, inner))[:, 0]
    lines = []
    for start, end in zip(corners, np.roll(corners, -1, axis=0)):
        v = end - start
        length = np.linalg.norm(v)
        v /= length
        normal = np.array([-v[1], v[0]])
        along, across = (edges-start) @ v, (edges-start) @ normal
        mask = (along > length*.15) & (along < length*.85) & (abs(across) < min(length*.3, perimeter*.004))
        if mask.sum() < 6:
            raise ValueError("Outline too small to fit. Inspect the source.")
        dx, dy, x, y = cv2.fitLine(edges[mask], cv2.DIST_L2, 0, .01, .01).ravel()
        lines.append([-dy, dx, dy*x-dx*y])
    result = []
    for i, edge in enumerate(lines):
        x, y, w = np.cross(lines[i-1], edge)
        if abs(w) < .01 or math.dist((x/w, y/w), corners[i]) > perimeter*.01:
            raise ValueError("Unstable outline junction. Adjust threshold or crop.")
        result.append([float(x/w), float(y/w)])
    return result


def stroke_pairs(gray, threshold, kernel, min_area):
    mask = cv2.threshold(gray, threshold, 255, cv2.THRESH_BINARY_INV)[1]
    if kernel > 1:
        for op, size in ((cv2.MORPH_CLOSE, kernel | 1), (cv2.MORPH_OPEN, kernel)):
            shape = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))
            mask = cv2.morphologyEx(mask, op, shape)
    contours, tree = cv2.findContours(mask, cv2.RETR_TREE, cv2.CHAIN_APPROX_NONE)
    if tree is None:
        raise ValueError("No ink found in the selected region.")
    areas = [cv2.contourArea(c) for c in contours]
    root = int(np.argmax(areas))
    children = {}
    for i, (_, _, _, parent) in enumerate(tree[0]):
        if areas[i] >= min_area:
            children.setdefault(parent, []).append(i)
    if areas[root] < .1*mask.size or root not in children:
        raise ValueError("No large closed outline. Crop around one complete part.")
    pending = [root]
    while pending:
        i = pending.pop()
        holes = children.get(i, [])
        if len(holes) != 1 or areas[holes[0]] < .35*areas[i]:
            if i == root:
                raise ValueError("The outline must have two continuous stroke edges.")
            yield contours[i], None
            continue
        j = holes[0]
        yield contours[i], contours[j]
        pending.extend(children.get(j, []))


def trace(image, data, roi, threshold=175, kernel=3, min_area=120):
    x0, y0, x1, y1 = roi
    height, width = image.shape[:2]
    if not (0 <= x0 < x1 <= width and 0 <= y0 < y1 <= height):
        raise ValueError("ROI must be inside the rectified image.")
    if not 0 < threshold < 255 or not 1 <= kernel <= 21 or min_area < 1:
        raise ValueError("Check threshold, kernel and minimum area.")
    gray = cv2.cvtColor(image[y0:y1, x0:x1], cv2.COLOR_RGB2GRAY)
    scale = data["units_per_pixel"]
    entities, skipped = [], []
    doc = ezdxf.new("R2010")
    doc.units = UNITS[data["units"]]
    layers = [{"name": name, "color": aci} for name, aci in
              [("OBJECT", 7), ("BORE", 4), ("SLOT", 3)]]
    for layer in layers:
        doc.layers.add(**layer)
    model = doc.modelspace()
    overlay = image.copy()
    correction = int(kernel % 2 == 0)

    def cad(p):
        return [(x0+p[0]-correction)*scale, (height-1-y0-p[1]+correction)*scale]

    def px(p):
        return round(p[0]/scale), round(height-1-p[1]/scale)

    def add(kind, layer, **kw):
        entities.append(dict(id=f"fit-{len(entities)+1}", view_id="main", layer=layer,
                             type=kind, evidence_level="scaled" if data["calibration"] else "inferred",
                             source_refs=["length-1"] if data["calibration"] else ["rectified"], **kw))
        attrs = {"layer": layer}
        color = (0, 126, 228) if layer == "OBJECT" else (0, 170, 108)
        if kind == "polyline":
            model.add_lwpolyline(kw["points"], close=True, dxfattribs=attrs)
            cv2.polylines(overlay, [np.int32([px(p) for p in kw["points"]])], True, color, 3, cv2.LINE_AA)
        elif kind == "line":
            model.add_line(**kw, dxfattribs=attrs)
            cv2.line(overlay, px(kw["start"]), px(kw["end"]), color, 3, cv2.LINE_AA)
        else:
            if kind == "arc":
                model.add_arc(**kw, dxfattribs=attrs)
            else:
                model.add_circle(**kw, dxfattribs=attrs)
            r = round(kw["radius"]/scale)
            cv2.ellipse(overlay, px(kw["center"]), (r, r), 0, -kw.get("end_angle", 360),
                        -kw.get("start_angle", 0), color, 3, cv2.LINE_AA)

    for index, (outer, inner) in enumerate(stroke_pairs(gray, threshold, kernel, min_area)):
        if index == 0:
            points = [cad(p) for p in polygon_centerline(outer, inner)]
            add("polyline", "OBJECT", points=points, closed=True)
            continue
        if inner is not None:
            b = fit_circle(inner)
            a = fit_circle(outer, b) if b is not None else None
            if a is not None and b is not None and math.dist(a[:2], b[:2]) < max(3., .05*a[2]):
                x, y, r = (a+b)/2
                add("circle", "BORE", center=cad([x, y]), radius=r*scale)
                continue
            a, b = slot(outer), slot(inner)
            if a and b and a[0] == b[0] and math.dist(a[1][:3], b[1][:3]) < max(4., .08*a[1][3]):
                vertical = a[0] == 1
                x, y, half, r = (a[1]+b[1])/2
                cx, cy = cad([x, y])
                half, r = half*scale, r*scale
                for sign in (-1, 1):
                    center = [cx, cy+sign*half] if vertical else [cx+sign*half, cy]
                    angle = (0 if vertical else -90) + (180 if sign < 0 else 0)
                    add("arc", "SLOT", center=center, radius=r, start_angle=angle, end_angle=angle+180)
                    ends = ([[cx+sign*r, cy+t*half] for t in (-1, 1)] if vertical else
                            [[cx+t*half, cy+sign*r] for t in (-1, 1)])
                    add("line", "SLOT", start=ends[0], end=ends[1])
                continue
        x, y, w, h = cv2.boundingRect(outer)
        skipped.append([x+x0, y+y0, w, h])
        cv2.rectangle(overlay, (x+x0, y+y0), (x+x0+w, y+y0+h), (230, 60, 30), 3)
    spec = dict(schema_version="2.0", metadata={"units": data["units"], "profile": "geometry-only",
                "source_image": data["source"]}, source={"path": data["source"], "sha256": data["source_sha256"]},
                views=[{"id": "main", "rectified_roi": roi, "scale_group": "main"}],
                calibration=data["calibration"], layers=layers, entities=entities)
    return spec, doc, overlay, skipped


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--image", type=Path, required=True)
    ap.add_argument("--calibration", type=Path, required=True)
    ap.add_argument("--roi", type=int, nargs=4, required=True, metavar=("LEFT", "TOP", "RIGHT", "BOTTOM"))
    ap.add_argument("--threshold", type=int, default=175)
    ap.add_argument("--kernel", type=int, default=3)
    ap.add_argument("--min-area", type=int, default=120)
    ap.add_argument("--output-dir", type=Path, required=True)
    args = ap.parse_args()
    out = args.output_dir
    try:
        data = load_calibration(args.calibration, args.image)
        image = np.asarray(Image.open(args.image).convert("RGB"))
        spec, doc, overlay, skipped = trace(image, data, args.roi, args.threshold, args.kernel, args.min_area)
        if doc.audit().has_errors:
            ap.error("DXF audit failed.")
        if out.exists() and any(out.iterdir()):
            ap.error("Choose a new or empty output directory.")
        out.mkdir(exist_ok=True, parents=True)
        doc.saveas(out/"plate.dxf")
        Image.fromarray(overlay).save(out/"overlay.png")
        report = dict(status="needs_review", entity_total=len(spec["entities"]),
                      skipped_boxes_xywh=skipped, threshold=args.threshold, kernel=args.kernel,
                      min_area=args.min_area, rectified_roi=args.roi,
                      warnings=["Review the overlay for missing strokes and false detections.",
                                "Numbers and center marks are not read. Check independent dimensions."])
        for name, result in [("spec", spec), ("review", report)]:
            (out/f"{name}.json").write_text(json.dumps(result, indent=2, allow_nan=False), encoding="utf-8")
        print(out, report)
    except (ValueError, OSError, cv2.error) as exc:
        ap.error(str(exc))


if __name__ == "__main__":
    main()
