"""Small repeatable, synthetic stress audit. Run from checkout root with python -m tools.terrain_audit."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import rasterio
from rasterio.transform import from_origin

from app.processing import process_dsm


def cases():
    # All coordinates are synthetic array indices. Sampling interval 0.5 m.
    y, x = np.indices((720, 720))
    for kind in ("broad", "edge", "cluster", "thin", "slope", "forest", "nodata", "rolling"):
        h = np.zeros(x.shape)
        terrain = -100.0 + h
        if kind == "broad":
            h[120:600, 120:600] = 45
        elif kind == "edge":
            h[:265, :265] = 47
        elif kind == "cluster":
            for i in range(4):
                for j in range(4):
                    h[61 + 150 * i : 210 + 150 * i, 61 + 150 * j : 210 + 150 * j] = 33 + i
        elif kind == "thin":
            h[5:680, 201] = 30.55
            h[450, 456] = 31
        elif kind == "slope":
            terrain += 0.07 * x + 0.03 * y
            h[180:450, 200:510] = 42
        elif kind == "forest":
            terrain += 0.012 * x + 0.009 * y
            rng = np.random.default_rng(604)
            h[120:600, 120:600] = rng.uniform(21, 42, (480, 480))
        elif kind == "nodata":
            h[110:570, 170:450] = 45
            terrain[:60] = np.nan
            terrain[340:406, 300:410] = np.nan
        else:
            terrain += 9 * np.sin(x / 105) + 4 * np.cos(y / 98)
            h[100:230, 120:250] = 32
            h[450:585, 450:590] = 28
        yield kind, terrain, h


def evaluate(kind, terrain, truth, folder):
    dsm = folder / "input.tif"
    with rasterio.open(
        dsm,
        "w",
        driver="GTiff",
        width=truth.shape[1],
        height=truth.shape[0],
        count=1,
        dtype="float32",
        nodata=np.nan,
        crs="EPSG:32639",
        transform=from_origin(500000, 4100000, 0.5, 0.5),
    ) as dst:
        dst.write((terrain + truth).astype("float32"), 1)
    report = process_dsm(dsm, folder / kind, threshold=30)
    with rasterio.open(folder / kind / "height.tif") as src:
        heights = src.read(1)
    with rasterio.open(folder / kind / "mask.tif") as src:
        selected = src.read(1) == 1
    valid = np.isfinite(terrain)
    positive = (truth > 30) & valid
    diff = (heights - truth)[(truth > 0) & valid & np.isfinite(heights)]
    return {
        "expected_px": int(positive.sum()),
        "tp_px": int((selected & positive).sum()),
        "fp_px": int((selected & ~positive).sum()),
        "object_pixels_mae_m": round(float(np.abs(diff).mean()), 4),
        "missing_px": int((valid & ~np.isfinite(heights)).sum()),
        "decision": report.get("decision", {}),
    }


if __name__ == "__main__":
    with TemporaryDirectory() as base:
        print(json.dumps({k: evaluate(k, t, h, Path(base)) for k, t, h in cases()}, indent=2))
