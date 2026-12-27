"""Offline, full-extent NEON comparison, no reference supplied to process_dsm.

Usage: python -m tools.neon_audit NEON-DS-Airborne-Remote-Sensing.zip
Data: NEON Data Skills Teaching Data Subsets, Leah Wasser, Megan A. Jones.
NEON Spatio-temporal Teaching Data Subset, doi:10.6084/m9.figshare.2009586.v10.
File 3701578, CC BY 4.0. Derived metrics, no data distributed.
"""

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import numpy as np
import rasterio
from rasterio.vrt import WarpedVRT

from app.processing import process_dsm

ARCHIVE_MD5 = "78135b4fd4b9be7447077bcf4108eabe"


def extract(archive, site, kind, base):
    name = f"{site}_{kind}Crop.tif"
    path = base / name
    with (
        archive.open(f"NEON-DS-Airborne-Remote-Sensing/{site}/{kind.upper()}/{name}") as src,
        path.open("xb") as dst,
    ):
        shutil.copyfileobj(src, dst)
    return path


def read(path, grid):
    with rasterio.open(path) as src:
        if (src.shape, src.transform, src.crs) != grid or src.count != 1:
            raise ValueError(f"Different grid or band count: {path.name}")
        return src.read(1, masked=True, out_dtype="float64").filled(np.nan) * src.scales[0] + src.offsets[0]


def detection(reference, prediction, valid):
    # Missing estimates count as missed positives. Ignore cells without a valid reference.
    n = int(np.count_nonzero(reference))
    m = int(np.count_nonzero(prediction & valid))
    hits = int(np.count_nonzero(reference & prediction))
    return {
        "tp": hits,
        "fp": m - hits,
        "fn": n - hits,
        "recall": hits / n if n else None,
        "precision": hits / m if m else None,
    }


def evaluate(archive, site, base):
    print(f"Processing {site}", file=sys.stderr)
    dsm = extract(archive, site, "dsm", base)
    output = base / site
    report = process_dsm(dsm, output)
    if report["comparison"] != ">" or report["threshold_m"] != 30:
        raise ValueError("This audit requires the default strict >30 m threshold.")
    dtm = extract(archive, site, "dtm", base)
    with rasterio.open(dsm) as src:
        grid = src.shape, src.transform, src.crs
        if src.res != (1.0, 1.0) or not src.crs.is_projected:
            raise ValueError("Expected the 1 m projected teaching grid.")
    truth = read(dsm, grid) - read(dtm, grid)
    estimates = read(output / "height.tif", grid)
    valid = np.isfinite(truth)
    tall = valid & (truth > 30)
    selected = read(output / "mask.tif", grid) == 1
    decision = read(output / "decision.tif", grid) if (output / "decision.tif").exists() else None

    # Same nearest-neighbour diagnostic reprojection used by the extraction stage.
    with (
        rasterio.open(output / "ground_quality.tif") as source,
        WarpedVRT(
            source,
            crs=grid[2],
            transform=grid[1],
            width=grid[0][1],
            height=grid[0][0],
            resampling=rasterio.enums.Resampling.nearest,
            nodata=0,
        ) as vr,
    ):
        quality = vr.read(1)

    def errors(subset):
        denominator = int(subset.sum())
        usable = subset & np.isfinite(estimates)
        error = estimates[usable] - truth[usable]
        result = {
            "reference_pixels": denominator,
            "estimated_pixels": error.size,
            "coverage": error.size / denominator if denominator else None,
            "ground_quality_pixels": {
                name: int(np.count_nonzero(subset & (quality == int(code))))
                for code, name in report["ground_estimation"]["quality_codes"].items()
            },
            "bias_m": float(error.mean()) if error.size else None,
            "mae_m": float(np.abs(error).mean()) if error.size else None,
            "rmse_m": float(np.sqrt(np.mean(error**2))) if error.size else None,
        }
        if decision is not None:
            result["decision"] = {
                label: int(np.count_nonzero(subset & (decision == code)))
                for code, label in enumerate(("below", "confirmed", "uncertain", "unsupported"))
            }
            result["decision"]["nodata"] = denominator - sum(result["decision"].values())
            result["supported_fraction"] = (
                int(np.count_nonzero(usable & (decision < 3))) / denominator if denominator else None
            )
        return result

    return {
        "shape": grid[0],
        "crs": grid[2].to_string(),
        "settings": report["ground_estimation"],
        "all": errors(valid),
        "tall": errors(tall),
        "near_threshold": errors(valid & (np.abs(truth - 30) <= 2)),
        "selected": detection(tall, selected, valid),
        "confirmed": detection(tall, decision == 1, valid) if decision is not None else None,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    with args.archive.open("rb") as src:
        if hashlib.file_digest(src, lambda: hashlib.md5(usedforsecurity=False)).hexdigest() != ARCHIVE_MD5:
            raise ValueError("Use the original Figshare ZIP file 3701578.")
    with TemporaryDirectory() as temp, ZipFile(args.archive) as archive:
        data = {
            "source": "NEON Data Skills Teaching Data Subsets, Leah Wasser & Megan A. Jones, CC BY 4.0",
            "doi": "https://doi.org/10.6084/m9.figshare.2009586.v10",
            "zip_md5": ARCHIVE_MD5,
            "protocol": "DSM-only defaults, >30 m. Native 1 m pixels, DSM - DTM reference, estimate minus reference. Includes negative values and all finite estimates regardless of support. Near-threshold range [28,32] m.",
            "limits": "Shared LiDAR source. This is pixel agreement with reference terrain, not independent surveyed building heights or object accuracy.",
        }
        for site in ("HARV", "SJER"):
            data[site] = evaluate(archive, site, Path(temp))
        print(json.dumps(data, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
