#!/usr/bin/env bash
# Download YOLO26n (COCO, 80 classes) and export ONNX (+ NCNN for comparison) at several input sizes.
#   models/yolo26n_<size>.onnx, models/yolo26n_<size>_ncnn_model/
# Usage: scripts/export_model.sh [sizes...]   (default: 320 416 640)
set -euo pipefail
cd "$(dirname "$0")/../models"
PY=${PY:-$HOME/venvs/edge/bin/python}
SIZES=${*:-320 416 640}
$PY - $SIZES <<'PYEOF'
import shutil, sys
from ultralytics import YOLO
for s in map(int, sys.argv[1:]):
    p = YOLO("yolo26n.pt").export(format="onnx", imgsz=s, simplify=True)
    shutil.move(p, f"yolo26n_{s}.onnx")
    p = YOLO("yolo26n.pt").export(format="ncnn", imgsz=s)
    shutil.rmtree(f"yolo26n_{s}_ncnn_model", ignore_errors=True)
    shutil.move(p, f"yolo26n_{s}_ncnn_model")
    print(f"exported {s}")
PYEOF
