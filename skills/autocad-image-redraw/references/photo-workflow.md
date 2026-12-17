# 斜拍图纸的校正、定尺和复测

适用于四角可见、基本平整的纸张。卷曲、严重反光、遮挡或镜头畸变可能使局部尺寸失真。校正只能恢复一个平面。无可靠纸张宽高比时，先确认纸张规格，或找实际宽高比已知的矩形作为四角基准。

## 直接使用

```text
请用 $autocad-image-redraw 处理这张横版 A3 图。
核对四角并校正透视，用主视图底座总宽 480 mm 定尺，输出分层 DWG 和 DXF。
在保存的图纸里复核两根轴最内圈的中心距，报告未识别、断线和推测内容。
只使用提供的图片和已知尺寸，测量前不读取设计答案。
```

## 从样张复现

仓库根目录的 `examples/gearbox` 提供了自制斜拍样张和人工复核的文字框。它用于测试识图和几何复核。先运行以下 PowerShell 命令。独立安装时，把 `$s` 改成技能目录下的 scripts 路径。输出目录须为空，每次试验可换目录名。

```powershell
python -m pip install numpy pillow opencv-python ezdxf pymupdf scikit-image
# 需要 DWG 时在装有 AutoCAD 的 Windows 上安装
python -m pip install pywin32
$s = "skills/autocad-image-redraw/scripts"
$src = "examples/gearbox"
python "$s/preflight_image_redraw.py" --image "$src/input.jpg" --output reports/input.json
python "$s/rectify_photo.py" --image "$src/input.jpg" --aspect 420 297 --long-edge 4200 --output-dir review
```

1. 查看 `review/corners.jpg`。四角应按左上、右上、右下、左下排列。自动检测面向深色背景上的完整亮纸。若选错纸角，可指定 `--corners x1 y1 x2 y2 x3 y3 x4 y4`。原始坐标以应用 EXIF 方向后的图片左上角为原点。旋转较大的照片请按预期阅读方向手动排序。
2. 确认 `review/rectified.png` 的方向、纸张长宽比和尺寸界线。若校正后明显变形，先检查角点和横竖方向。纸张比例只用于校正。打印比例、缩印比例和零件真实尺寸需要单独核对。
3. 在校正图的同一视图选一条足够长的已知尺寸，记录两端像素坐标。保留一处其他尺寸作复测。以下端点、范围、文字框和阈值仅对应样张，换图后重新选择。若在原图选点，加 `--anchor-space source`。不传 `--anchor`、`--length`、`--units` 时，输出仍为无单位像素。

```powershell
python "$s/rectify_photo.py" --image "$src/input.jpg" --aspect 420 297 --long-edge 4200 --anchor 281 2070 2678 2070 --length 480 --units mm --output-dir cal
python "$s/trace_sheet.py" --image cal/rectified.png --calibration cal/calibration.json --main-view 135 95 2700 2150 --contrast 23 --min-radius 12 --labels "$src/labels.json" --output-dir result --dwg-output result/JSQ-028.dwg
python "$s/render_dxf_preview.py" --dxf result/sheet.dxf --png result/preview.png --pdf result/preview.pdf --report result/audit.json
```

不需要 AutoCAD 时省去 `--dwg-output`。相机、光照和分辨率变化都会影响描线效果。保留与标定文件匹配的原始校正 PNG，另存或压缩会改变文件哈希。

- `--main-view` 用校正图像素的左、上、右、下界定采用该比例的区域，须包括标尺两端。CAD 原点在校正图左下方，Y 轴向上。只有主视图区的量距可按此比例解释。其余内容在 SHEET_REFERENCE 层，仅供对照。其他视图要定尺时另做一份标定。
- `--contrast` 是局部灰度差。漏线时可降低，噪点太多时可调高。默认以单线描绘轮廓。相交的细线可能分段或粘连。独立闭合的圆环才尝试拟合原生圆。轴线穿过圆边、齿形、填充线和小字可能仍为线段或多段线。
- `--labels` 可选。JSON 数组的每项形如 `{"box":[930,85,1500,178],"text":"主传动装配图"}`。先确认原文，框内所有像素会被清掉，再插入可编辑 TEXT。框不要碰到图形或表格线。中文样式使用 simhei.ttf。未提供文字框的文字和尺寸仅描线。
- 看 `result/overlay.png` 和 `trace.json`。蓝色为描线，绿色为拟合圆，橙框为录入文字区域。检查漏线、重复圆和错字。若需原生标注或严格约束，按 `image-redraw-spec.md` 另建语义规格再校验。

## 在 DWG 中复核两圆心

保存并重开本次生成的文件。核对 `trace.json` 中的图层、位置和半径，用实际 DWG 句柄选中两个圆。以下句柄仅供本样张参考，转换软件和版本可能改变句柄。不要复用到其他图纸。

```powershell
python "$s/inspect_dwg_output.py" --dwg result/JSQ-028.dwg --report result/inspection.json --required-layers VIEW_CIRCLES,VIEW_LINES,SHEET_REFERENCE,LABELS --expected-units mm --measure-circles 6A 7A
```

读取 `circle_measurement.distance`，保留未取整读数。独立核实后再与设计值比较。结构检查通过只表示所检项目通过。一个测点的误差不代表整张图的精度。

## 其他描线入口

若目标是单个板件，且外轮廓为闭合直边多边形、孔或水平竖直长圆槽有两侧连续墨迹，可用下列命令。裁剪区域要包住完整零件，避开图框。检查 `review.json` 和叠图中的红框，未闭合笔画可能完全缺失。

```powershell
python "$s/trace_plate.py" --image cal/rectified.png --calibration cal/calibration.json --roi 335 350 2240 1430 --threshold 186 --kernel 4 --min-area 1500 --output-dir plate
python "$s/validate_image_redraw_spec.py" --spec plate/spec.json --report plate/check.json
python "$s/draw_image_spec.py" --spec plate/spec.json --output plate/plate.dwg
```

旧版粗描脚本 `image_to_dxf_open_source.py` 也支持 `--calibration cal/calibration.json`。不指定物理单位时写为无单位。手工换算须同时提供 `--scale` 和 `--units` 才会写入物理单位。该入口可裁切并改变原点，复测时以长度为准。
