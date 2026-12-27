"""Quality gates for a co-registered, potentially old coarse elevation model.

The full DSM never enters a resampled DEM grid. Work on the much smaller
terrain grid, keeping a single vote per *source* cell for calibration.
"""

import math
import re
from contextlib import ExitStack
from pathlib import Path

import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.vrt import WarpedVRT
from rasterio.warp import calculate_default_transform, transform

from app.errors import ProcessingError
from app.processing import UNIT_FACTORS, check_z_unit, raster_info, validate_raster

MAX_SAMPLES = 65536


def vertical_datum(src):
    for tags in (src.tags(), src.tags(1)):
        for key in ("VERTICAL_DATUM", "VERT_DATUM", "VERTICAL_REFERENCE", "VERT_DATUM_NAME"):
            if tags.get(key):
                return tags[key].strip()
    name = re.search(r'(?:VERT_DATUM|VDATUM)\["([^"]+)"', src.crs.to_wkt())
    return name[1] if name else None


def _resolution(src, grid):
    if src.crs == grid.crs:
        res = src.res
    else:
        affine, _, _ = calculate_default_transform(src.crs, grid.crs, src.width, src.height, *src.bounds)
        res = abs(affine.a), abs(affine.e)
    return [v * grid.crs.linear_units_factor[1] for v in res]


def _samples(src, grid, window, select, coarse, heights, spacing):
    # Stratified by fixed global grid positions, independent of tile boundaries.
    stride = max(1, math.ceil(math.sqrt(grid.width * grid.height / MAX_SAMPLES)), spacing)
    y0 = int(stride // 2 - window.row_off) % stride
    x0 = int(stride // 2 - window.col_off) % stride
    rows, cols = np.nonzero(select[y0::stride, x0::stride])
    if not len(rows):
        return {}
    rows, cols = rows * stride + y0, cols * stride + x0
    xs, ys = rasterio.transform.xy(grid.window_transform(window), rows, cols)
    if src.crs != grid.crs:
        xs, ys = transform(grid.crs, src.crs, xs, ys)
    iy, ix = rasterio.transform.rowcol(src.transform, xs, ys)
    return {
        (int(i), int(j)): (float(old), float(local))
        for i, j, old, local in zip(iy, ix, coarse[rows, cols], heights[rows, cols], strict=True)
        if 0 <= i < src.height and 0 <= j < src.width
    }


def _lag_check(samples):
    """Test cardinal one-cell lags on common controls, never shift data.

    Flat land and a uniform slope cannot distinguish XY from Z bias.
    A negative test cannot establish registration.
    """
    results = []
    for di, dj in ((0, 1), (0, -1), (1, 0), (-1, 0)):
        pairs = [
            (old - local, samples[i + di, j + dj][0] - local)
            for (i, j), (old, local) in samples.items()
            if (i + di, j + dj) in samples
        ]
        if len(pairs) < 24:
            continue
        values = np.asarray(pairs)
        here, shifted = np.median(np.abs(values - np.median(values, axis=0)), axis=0)
        results.append(
            {
                "row": di,
                "col": dj,
                "pairs": len(pairs),
                "aligned_mad_m": float(here),
                "shifted_mad_m": float(shifted),
                "suspect": bool(here - shifted > 0.75 and shifted < 0.5 * here),
            }
        )
    return results


def _assess(samples, controls):
    data = np.asarray([old - local for old, local in samples.values()])
    if len(controls) < 9:
        return None, None, "کمتر از ۹ سلول متفاوت DEM با شواهد محلی زمین برای تطبیق وجود دارد."
    if min(len({k[axis] for k in controls}) for axis in (0, 1)) < 3:
        return None, None, "پراکندگی مکانی نقاط مقایسه برای تطبیق DEM کافی نیست."
    bias = float(np.median([old - local for old, local in controls.values()]))
    errors = np.abs(data - bias)
    scatter = 1.4826 * float(np.median(errors))
    problem = ""
    if abs(bias) > 12:
        problem = "اختلاف میانه بیش از ۱۲ متر است. مبنا، واحد و هم‌مکانی را بررسی کنید."
    elif scatter > 3 or np.mean(errors > 6) > 0.25:
        problem = "پراکندگی اختلاف زیاد است. جابه‌جایی، تغییر زمین یا پوشش سطحی محتمل است."
    return bias, scatter, problem


def assist(dsm_path, dem_path, output, metadata, *, unit, confirmed, filename, progress):
    if unit not in UNIT_FACTORS or not confirmed:
        raise ProcessingError("واحد و هم‌مکانی افقی و سازگاری مبنای ارتفاعی DEM و DSM را تأیید کنید.")
    if Path(dem_path).samefile(dsm_path):
        raise ProcessingError("برای DEM و DSM دو فایل مستقل انتخاب کنید.")
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", PROJ_NETWORK="OFF"), ExitStack() as stack:
        dsm = stack.enter_context(rasterio.open(dsm_path, driver="GTiff"))
        src = stack.enter_context(rasterio.open(dem_path, driver="GTiff"))
        validate_raster(src, "DEM")
        check_z_unit(src, unit, "DEM")
        datums = [vertical_datum(r) for r in (src, dsm)]
        if all(datums) and datums[0].casefold() != datums[1].casefold():
            raise ProcessingError("مبنای ارتفاعی ثبت‌شده در DEM و DSM متفاوت است. تبدیل ارتفاع خودکار نیست.")
        grid, quality, error = [
            stack.enter_context(rasterio.open(output / f"{name}.tif", "r+"))
            for name in ("ground", "ground_quality", "ground_error")
        ]
        resolution = _resolution(src, grid)
        native = _resolution(dsm, grid)
        if not all(math.isfinite(n) and n > 0 for n in (*native, *resolution)):
            raise ProcessingError("تفکیک مکانی یا تبدیل CRS معتبر نیست.")
        settings = {
            "crs": grid.crs,
            "transform": grid.transform,
            "width": grid.width,
            "height": grid.height,
            "dtype": "float64",
            "nodata": float("nan"),
            "tolerance": 0.01,
            "warp_mem_limit": 64,
        }
        anchor = stack.enter_context(WarpedVRT(src, resampling=Resampling.bilinear, **settings))
        coverage = stack.enter_context(WarpedVRT(src, resampling=Resampling.nearest, **settings))
        spacing = max(1, int(min(resolution) / max(metadata["grid_resolution_m"])))
        total = math.ceil(grid.width / 512) * math.ceil(grid.height / 512)

        def blocks(start):
            for i, (_, window) in enumerate(grid.block_windows(1)):
                heights = grid.read(1, window=window)
                codes = quality.read(1, window=window)
                coarse = (
                    anchor.read(1, window=window, masked=True).filled(np.nan) * src.scales[0] + src.offsets[0]
                ) * UNIT_FACTORS[unit]
                valid = (
                    np.isfinite(coarse)
                    & (codes != 0)
                    & np.isfinite(heights)
                    & (coverage.read_masks(1, window=window) != 0)
                )
                progress(
                    start + round(50 * (i + 1) / total), "کنترل هم‌پوشانی و اختلاف ارتفاع DEM با زمین محلی"
                )
                yield window, heights, codes, coarse, valid

        samples, controls = {}, {}
        supported = common = 0
        for window, heights, codes, coarse, valid in blocks(0):
            supported += int((codes != 0).sum())
            common += int(valid.sum())
            # Code 4 includes wholly unobservable roofs/canopies. Such cells
            # can receive a reviewed estimate, but must never establish the
            # offset used to supply their own missing ground.
            seeds = valid & (codes == 1)
            controls.update(_samples(src, grid, window, seeds, coarse, heights, spacing))
            # Evaluate dispersion over the wider overlap, including flat
            # surroundings. Sampling only edges overweights large roof rims.
            samples.update(_samples(src, grid, window, valid & (codes == 4), coarse, heights, spacing))
        if not common:
            raise ProcessingError(
                "DEM پوشش معتبر مشترک با زمین محدوده ندارد. CRS، محل فایل و NoData را بررسی کنید."
            )
        samples.update(controls)
        bias, scatter, reason = _assess(samples, controls)
        lag = _lag_check(samples)
        if any(item["suspect"] for item in lag):
            reason = "اختلاف ارتفاع با جابه‌جایی یک پیکسل DEM کمتر می‌شود. هم‌مکانی افقی را بررسی کنید."
        summary = {
            "registration_diagnostics": lag,
            "registration_limit": "Cardinal one-cell lag test only when 24+ pairs exist. Flat surfaces, systematic slopes or small shifts may be indeterminate.",
            "status": "rejected" if reason else "active",
            "reason": reason,
            "bias_m": bias,
            "scatter_m": scatter,
            "samples": len(controls),
            "diagnostic_samples": len(samples),
            "coverage_percent": 100 * common / supported,
            "coverage_basis": "valid terrain model cells within the model extent, including any AOI padding",
            "resolution_m": resolution,
            "dsm_resolution_m": native,
            "spacing_ratio": [a / b for a, b in zip(resolution, native, strict=True)],
            "source": raster_info(src, unit, filename),
            "datum_dem": datums[0],
            "datum_dsm": datums[1],
            "datum_and_registration": "confirmed by user; no vertical transformation or automatic shift correction",
            "calibration": "median DEM minus supported DSM terrain seeds (code 1), at most one vote per sampled DEM cell; scatter = 1.4826 median absolute deviation from bias on codes 1 and 4",
            "resampling": "bilinear on terrain grid; nearest validity mask; no increase in vertical or horizontal detail",
        }
        if reason:
            return summary
        counts = np.zeros(7, dtype="int64")
        for window, heights, codes, coarse, valid in blocks(50):
            baseline = coarse - bias
            difference = np.abs(heights - baseline)
            conflict = valid & (difference > max(4.0, 3 * scatter))
            dispersion = error.read(1, window=window)
            # Never replace good local ground outright. A coarse source can
            # bridge a gap, or flag a roof absorbed into the candidate set.
            use = valid & (
                ((codes == 3) | (codes == 4))
                | ((codes == 1) & (heights - baseline > max(12, 4 * scatter)))
                | ((codes == 2) & (dispersion > 4) & ~conflict)
            )
            codes[conflict] = 6
            codes[use] = 5
            heights[use] = baseline[use]
            dispersion[conflict] = np.maximum(dispersion[conflict], difference[conflict])
            dispersion[use] = np.maximum(dispersion[use], max(3, 2 * scatter))
            grid.write(heights, 1, window=window)
            quality.write(codes, 1, window=window)
            error.write(dispersion, 1, window=window)
            counts += np.bincount(codes.ravel(), minlength=7)
        grid.update_tags(anchor="coarse_DEM", bias_subtracted_m=bias)
        grid.set_band_description(1, "Estimated terrain, DSM + gated coarse DEM; see ground_quality")
        metadata["quality_pixels"] = counts.tolist()
        summary.update(used_cells=int(counts[5]), conflict_cells=int(counts[6]))
        return summary
