"""Windowed, datum-independent above-ground extraction on the native DSM grid."""

import json
import math
import shutil
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

import numpy as np
import rasterio
from PIL import Image
from rasterio.enums import Resampling
from rasterio.errors import RasterioError, WindowError
from rasterio.features import geometry_mask, geometry_window
from rasterio.vrt import WarpedVRT
from rasterio.warp import calculate_default_transform
from rasterio.windows import Window

from app.aoi import load_aoi
from app.errors import ProcessingError
from app.resources import resource_budget
from app.vectors import VectorBuilder

UNIT_FACTORS = {"m": 1.0, "ft": 0.3048, "us-ft": 1200 / 3937}


def _shares_directory(source, output):
    if source is None or not output.exists():
        return False
    path = Path(source)
    return path.parent.samefile(output) or (path.is_symlink() and path.resolve().parent.samefile(output))


def validate_raster(src, label: str) -> None:
    if src.driver != "GTiff" or src.count != 1:
        raise ProcessingError(f"فایل {label} باید یک GeoTIFF تک‌باند ارتفاعی باشد.")
    if src.crs is None:
        raise ProcessingError(f"سیستم مختصات فایل {label} مشخص نیست؛ ابتدا CRS صحیح را به فایل اختصاص دهید.")
    if np.dtype(src.dtypes[0]).kind not in "fiu":
        raise ProcessingError(f"نوع دادهٔ ارتفاعی {label} پشتیبانی نمی‌شود.")
    if not all(math.isfinite(x) for x in (*src.transform[:6], src.scales[0], src.offsets[0])):
        raise ProcessingError(f"مشخصات مکانی یا ضریب ارتفاع فایل {label} معتبر نیست.")
    if not (src.crs.is_projected or src.crs.is_geographic) or src.scales[0] == 0:
        raise ProcessingError(f"CRS یا مقیاس ارتفاعی {label} معتبر نیست.")
    # Even windowed reads require decompressing a whole TIFF tile or strip.
    bytes_per_block = math.prod(src.block_shapes[0]) * np.dtype(src.dtypes[0]).itemsize
    if bytes_per_block > min(512, max(32, resource_budget()["memory_mb"] // 8)) * 1024**2:
        raise ProcessingError(f"بلوک فشرده‌گشایی‌شدهٔ {label} برای حافظه بزرگ است. یک کپی کاشی‌بندی‌شده بسازید.")
    if not math.isfinite(src.transform.determinant) or abs(src.transform.determinant) == 0:
        raise ProcessingError(f"اندازهٔ پیکسل فایل {label} معتبر نیست.")


def check_z_unit(src, unit, label):
    aliases = {
        "metre": "m",
        "meter": "m",
        "meters": "m",
        "metres": "m",
        "feet": "ft",
        "foot": "ft",
        "international foot": "ft",
        "us survey foot": "us-ft",
        "foot_us": "us-ft",
        "us_survey_foot": "us-ft",
    }
    stated = (src.units[0] or "").lower().strip()
    if stated and aliases.get(stated, stated) != unit:
        raise ProcessingError(f"واحد ارتفاع {label} در فایل ({stated}) با واحد انتخابی سازگار نیست.")


def raster_info(src, unit: str, filename: str) -> dict:
    return {
        "filename": filename,
        "width": src.width,
        "height": src.height,
        "crs": src.crs.to_string(),
        "resolution": list(src.res),
        "horizontal_unit": src.crs.linear_units if src.crs.is_projected else "degree",
        "vertical_unit": unit,
        "vertical_unit_metadata": src.units[0],
        "nodata": str(src.nodata) if src.nodata is not None else None,
        "mask_flags": [flag.name for flag in src.mask_flag_enums[0]],
        "scale": src.scales[0],
        "offset": src.offsets[0],
        "transform": list(src.transform)[:6],
    }


def choose_resampling(dem, dsm, method: str) -> tuple[str, bool]:
    aligned = dem.crs == dsm.crs and dem.transform == dsm.transform and dem.shape == dsm.shape
    if aligned:
        return "none", True
    if method != "auto":
        return method, False
    transform = dem.transform
    if dem.crs != dsm.crs:
        transform, _, _ = calculate_default_transform(dem.crs, dsm.crs, dem.width, dem.height, *dem.bounds)
    source_area = abs(transform.determinant)
    target_area = abs(dsm.transform.determinant)
    return ("average" if target_area > source_area * 1.01 else "bilinear"), False


def _preview(
    path: Path, out: Path, kind: str, max_size: int, *, window=None, validity=None, reference=None
) -> None:
    with ExitStack() as stack:
        src = stack.enter_context(rasterio.open(path))
        if reference:
            ref = stack.enter_context(rasterio.open(reference))
            src = stack.enter_context(
                WarpedVRT(
                    src,
                    crs=ref.crs,
                    transform=ref.transform,
                    width=ref.width,
                    height=ref.height,
                    resampling=Resampling.bilinear,
                    nodata=float("nan"),
                )
            )
        width, height = (window.width, window.height) if window else (src.width, src.height)
        scale = min(1, max_size / max(width, height))
        shape = (max(1, round(height * scale)), max(1, round(width * scale)))
        sample = src.read(1, window=window, out_shape=shape, masked=True, resampling=Resampling.nearest)
        values = np.asarray(sample.filled(0), dtype="float64")
        if kind == "surface":
            values = values * src.scales[0] + src.offsets[0]
        valid = ~np.ma.getmaskarray(sample) & np.isfinite(values)
        if validity:
            with rasterio.open(validity) as mask_src:
                valid &= mask_src.read_masks(1, out_shape=shape, resampling=Resampling.nearest) != 0
        colors = np.zeros((*shape, 4), dtype="uint8")
        if kind == "decision":
            palette = np.array(
                [[0, 0, 0, 0], [42, 224, 166, 240], [255, 181, 60, 246], [189, 141, 255, 215]], dtype="uint8"
            )
            colors = palette[np.where(valid, values, 0).astype("uint8")]
        elif kind == "mask":
            colors[..., :3] = (42, 224, 166)
            colors[..., 3] = np.where(valid & (values == 1), 240, 0)
        else:
            actual = values[valid]
            values[~valid] = 0
            low, high = np.percentile(actual, (2, 98)) if actual.size else (0, 1)
            if actual.size and high <= low:
                low, high = actual.min(), actual.max()
            norm = np.clip((values - low) / max(float(high - low), 1e-6), 0, 1)
            stops = np.array(
                [[24, 47, 57], [35, 86, 97], [44, 140, 137], [119, 183, 141], [220, 220, 156]], dtype=float
            )
            if kind == "height":
                norm = np.clip(values / max(float(high), 1), 0, 1)
                stops = np.array(
                    [[22, 40, 52], [27, 95, 111], [37, 177, 160], [162, 210, 132], [246, 220, 119]],
                    dtype=float,
                )
            for channel in range(3):
                colors[..., channel] = np.interp(norm, np.linspace(0, 1, len(stops)), stops[:, channel])
            colors[..., 3] = valid * 255
        Image.fromarray(colors).save(out, optimize=True)


def process_rasters(
    dem_path: Path,
    dsm_path: Path,
    output: Path,
    *,
    threshold: float = 30,
    inclusive: bool = False,
    dem_unit: str = "m",
    dsm_unit: str = "m",
    resampling: str = "auto",
    progress: Callable[[int, str], None] = lambda *_: None,
    filenames: tuple[str, str] = ("dem.tif", "dsm.tif"),
    aoi_directory: Path | None = None,
    ground_metadata: dict | None = None,
    review_margin: float = 2.0,
    reference_path: Path | None = None,
    reference_complete: bool = False,
) -> dict:
    if not math.isfinite(review_margin) or not 0.1 <= review_margin <= 100:
        raise ProcessingError("حاشیهٔ بازبینی باید بین ۰٫۱ و ۱۰۰ متر باشد.")
    if not math.isfinite(threshold) or threshold < 0:
        raise ProcessingError("آستانه باید عددی متناهی و نامنفی بر حسب متر باشد.")
    if dem_unit not in UNIT_FACTORS or dsm_unit not in UNIT_FACTORS:
        raise ProcessingError("واحد ارتفاع نامعتبر است.")
    if resampling not in ("auto", "bilinear", "average", "nearest"):
        raise ProcessingError("روش بازنمونه‌برداری نامعتبر است.")
    # In library mode an input may itself be named height.tif or mask.tif.
    for source in (dem_path if not ground_metadata else None, dsm_path, reference_path):
        if _shares_directory(source, output):
            raise ProcessingError("پوشهٔ خروجی جدا از محل فایل‌های ورودی انتخاب کنید.")
    started = time.monotonic()
    budget = resource_budget()
    output.mkdir(parents=True, exist_ok=True)
    progress(3, "بررسی فایل‌ها و شبکهٔ مکانی")
    try:
        with (
            rasterio.Env(
                GDAL_NUM_THREADS=str(budget["cpu_threads"]),
                GDAL_CACHEMAX=budget["gdal_cache_mb"] * 1024**2,
                GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
            ),
            ExitStack() as stack,
        ):
            # Restrict the driver so a renamed VRT cannot access arbitrary server paths/URLs.
            dem = stack.enter_context(rasterio.open(dem_path, driver="GTiff"))
            dsm = stack.enter_context(rasterio.open(dsm_path, driver="GTiff"))
            validate_raster(dem, "DEM")
            validate_raster(dsm, "DSM")
            check_z_unit(dsm, dsm_unit, "DSM")
            check_z_unit(dem, dem_unit, "DEM")
            if not ground_metadata:
                from app.anchor import vertical_datum

                datums = [vertical_datum(dataset) for dataset in (dem, dsm)]
                if all(datums) and datums[0].casefold() != datums[1].casefold():
                    raise ProcessingError("مبنای ارتفاعی ثبت‌شده در DEM و DSM متفاوت است.")
            anchor = ground_metadata.get("anchor") if ground_metadata else None
            source_name = (
                "DSM_DEM"
                if anchor and anchor["status"] == "active"
                else "DSM_EST"
                if ground_metadata
                else "DEM"
            )
            aoi = load_aoi(aoi_directory, dsm.crs) if aoi_directory else None
            source_window = Window(0, 0, dsm.width, dsm.height)
            if aoi:
                try:
                    source_window = geometry_window(dsm, [aoi.geometry])
                except WindowError as exc:
                    raise ProcessingError("محدودهٔ شیپ‌فایل با DSM هم‌پوشانی ندارد.") from exc
            width, height = int(source_window.width), int(source_window.height)
            output_transform = dsm.window_transform(source_window)
            vectors = stack.enter_context(
                VectorBuilder(
                    output,
                    output_transform,
                    dsm.crs,
                    threshold,
                    inclusive,
                    ground_source=source_name,
                )
            )
            method, aligned = choose_resampling(dem, dsm, resampling)
            # Six native-grid outputs. ZIP is streamed on demand.
            required = width * height * 23 + 32 * 1024**2
            if shutil.disk_usage(output).free < required:
                raise ProcessingError(
                    f"برای خروجی این محدوده حدود {required / 1024**3:.1f} گیگابایت فضای آزاد لازم است؛ "
                    "پوشهٔ خروجی را روی درایو بزرگ‌تر انتخاب کنید یا محدوده را کوچک‌تر کنید."
                )
            ground = (
                dem
                if aligned
                else stack.enter_context(
                    WarpedVRT(
                        dem,
                        crs=dsm.crs,
                        transform=dsm.transform,
                        width=dsm.width,
                        height=dsm.height,
                        resampling=Resampling[method],
                        dtype="float64",
                        nodata=float("nan"),
                        warp_mem_limit=budget["warp_memory_mb"],
                        NUM_THREADS=str(budget["cpu_threads"]),
                        UNIFIED_SRC_NODATA="YES",
                    )
                )
            )
            info = {
                "ground" if ground_metadata else "dem": raster_info(dem, dem_unit, filenames[0]),
                "dsm": raster_info(dsm, dsm_unit, filenames[1]),
            }
            support = None
            if ground_metadata:
                codes = stack.enter_context(rasterio.open(output / "ground_quality.tif"))
                support = stack.enter_context(
                    WarpedVRT(
                        codes,
                        crs=dsm.crs,
                        transform=dsm.transform,
                        width=dsm.width,
                        height=dsm.height,
                        resampling=Resampling.nearest,
                        nodata=0,
                        warp_mem_limit=budget["warp_memory_mb"],
                        NUM_THREADS=str(budget["cpu_threads"]),
                    )
                )
                error_src = stack.enter_context(rasterio.open(output / "ground_error.tif"))
                error_grid = stack.enter_context(
                    WarpedVRT(
                        error_src,
                        crs=dsm.crs,
                        transform=dsm.transform,
                        width=dsm.width,
                        height=dsm.height,
                        resampling=Resampling.bilinear,
                        nodata=float("nan"),
                        warp_mem_limit=64,
                    )
                )
            profile = {
                "driver": "GTiff",
                "width": width,
                "height": height,
                "count": 1,
                "crs": dsm.crs,
                "transform": output_transform,
                "tiled": True,
                "blockxsize": 512,
                "blockysize": 512,
                "compress": "deflate",
                "BIGTIFF": "IF_SAFER",
                "NUM_THREADS": str(budget["cpu_threads"]),
            }
            writers = {}
            for name in ("height", "extracted", "mask", "decision", "uncertainty", "provenance"):
                is_mask = name in ("mask", "decision", "provenance")
                writers[name] = stack.enter_context(
                    rasterio.open(
                        output / f"{name}.tif",
                        "w",
                        **profile,
                        dtype="uint8" if is_mask else "float32" if name == "uncertainty" else "float64",
                        nodata=255 if is_mask else float("nan"),
                        predictor=1 if is_mask else 3,
                    )
                )
                writers[name].set_band_description(
                    1,
                    {
                        "height": "DSM minus estimated ground, metres"
                        if ground_metadata
                        else "DSM minus DEM, metres",
                        "extracted": "Selected height above local ground in metres",
                        "mask": "1=selected, 0=not selected, 255=invalid or no overlap",
                        "decision": "0=below, 1=model-confirmed, 2=review, 3=unsupported, 255=NoData",
                        "uncertainty": "Review half-width (m), heuristic, not a calibrated confidence interval",
                        "provenance": "1=seed 2=plane 3=limited 4=ambiguous 5=anchor 6=conflict 7=direct DEM 255=NoData",
                    }[name],
                )
                if not is_mask:
                    writers[name].set_band_unit(1, "m")
                writers[name].update_tags(
                    threshold_m=threshold,
                    comparison=">=" if inclusive else ">",
                    dem_resampling=method,
                    vertical_reference="local_ground",
                    ground_source=source_name,
                )
            valid_count = selected_count = negative_count = inside_count = 0
            weak_selected_count = uncertain_selected = unsupported_selected = 0
            decisions = np.zeros(4, dtype="int64")
            provenance = np.zeros(8, dtype="int64")
            selected_sum = 0.0
            selected_min, selected_max = math.inf, -math.inf
            histogram_edges = np.array([0, 5, 10, 20, 30, 50, 75, 100, np.inf])
            histogram = np.zeros(8, dtype="int64")
            size = budget["block_size"]
            total = math.ceil(width / size) * math.ceil(height / size)
            completed = 0
            for row in range(0, height, size):
                for col in range(0, width, size):
                    window = Window(col, row, min(size, width - col), min(size, height - row))
                    read_window = Window(
                        col + source_window.col_off, row + source_window.row_off, window.width, window.height
                    )
                    shape = (int(window.height), int(window.width))
                    inside = (
                        geometry_mask(
                            [aoi.geometry],
                            out_shape=shape,
                            transform=dsm.window_transform(read_window),
                            invert=True,
                        )
                        if aoi
                        else np.ones(shape, dtype=bool)
                    )
                    inside_count += int(inside.sum())
                    if not inside.any():
                        for name in ("height", "extracted", "uncertainty"):
                            writers[name].write(np.full(shape, np.nan, dtype="float32"), 1, window=window)
                        for name in ("mask", "decision", "provenance"):
                            writers[name].write(np.full(shape, 255, dtype="uint8"), 1, window=window)
                        completed += 1
                        progress(5 + round(78 * completed / total), "برش محدوده و استخراج ارتفاع")
                        continue
                    terrain = ground.read(1, window=read_window, masked=True, out_dtype="float64")
                    surface = dsm.read(1, window=read_window, masked=True, out_dtype="float64")
                    terrain_values = (terrain.data * dem.scales[0] + dem.offsets[0]) * UNIT_FACTORS[dem_unit]
                    surface_values = (surface.data * dsm.scales[0] + dsm.offsets[0]) * UNIT_FACTORS[dsm_unit]
                    heights = surface_values - terrain_values
                    zero_epsilon = (
                        np.finfo("float64").eps * 8 * (np.abs(surface_values) + np.abs(terrain_values) + 1)
                    )
                    heights[np.isfinite(heights) & (np.abs(heights) <= zero_epsilon)] = 0
                    valid = (
                        ~np.ma.getmaskarray(terrain)
                        & ~np.ma.getmaskarray(surface)
                        & np.isfinite(terrain_values)
                        & np.isfinite(surface_values)
                        & np.isfinite(heights)
                        & (np.abs(heights) <= np.finfo("float32").max)
                        & inside
                    )
                    # Bilinear warping can leave ~1e-14 noise even on constant terrain.
                    # Bound float64 roundoff so exact threshold values stay on the boundary.
                    epsilon = (
                        np.finfo("float64").eps
                        * 8
                        * (np.abs(surface_values) + np.abs(terrain_values) + abs(threshold) + 1)
                    )
                    delta = heights - threshold
                    # Serialize the same boundary that was used for selection. Otherwise
                    # a strict mask cannot be reproduced from the exported heights.
                    heights[valid & (np.abs(delta) <= epsilon)] = threshold
                    selected = valid & (heights >= threshold if inclusive else heights > threshold)
                    margin = np.full(shape, review_margin, dtype="float32")
                    codes = np.full(shape, 7, dtype="uint8")
                    if support:
                        codes = support.read(1, window=read_window)
                        dispersion = error_grid.read(1, window=read_window)
                        np.fmax(margin, 2 * dispersion, out=margin)
                    weak = (codes == 0) | (codes == 3) | (codes == 4) | (codes == 5) | (codes == 6)
                    weak_selected_count += int((selected & weak).sum())
                    # A decision never edits the numeric mask. Keep both sides of
                    # the threshold, all extrapolations and anchor conflicts reviewable.
                    review = (np.abs(delta) <= margin + epsilon) | weak
                    decision = np.where(review, 2, selected).astype("uint8")
                    decision[(codes == 0) | (codes == 4) | ~valid] = 3
                    usable_surface = inside & ~np.ma.getmaskarray(surface) & np.isfinite(surface_values)
                    decision[~usable_surface] = 255
                    decisions += np.bincount(decision[usable_surface], minlength=4)
                    provenance += np.bincount(codes[valid], minlength=8)
                    uncertain_selected += int((selected & (decision == 2)).sum())
                    unsupported_selected += int((selected & (decision == 3)).sum())
                    writers["decision"].write(decision, 1, window=window)
                    writers["uncertainty"].write(np.where(decision < 3, margin, np.nan), 1, window=window)
                    writers["provenance"].write(np.where(valid, codes, 255).astype("uint8"), 1, window=window)
                    vectors.add(
                        window,
                        selected,
                        heights,
                        weak,
                        decision,
                        checkpoint=lambda completed=completed: progress(
                            5 + round(78 * completed / total), "تبدیل عوارض به بردار"
                        ),
                    )
                    valid_count += int(valid.sum())
                    selected_count += int(selected.sum())
                    negative_count += int((valid & (heights < 0)).sum())
                    values = heights[selected]
                    if values.size:
                        selected_sum += float(values.sum())
                        selected_min = min(selected_min, float(values.min()))
                        selected_max = max(selected_max, float(values.max()))
                    histogram += np.histogram(heights[valid & (heights >= 0)], bins=histogram_edges)[0]
                    writers["height"].write(np.where(valid, heights, np.nan), 1, window=window)
                    writers["extracted"].write(np.where(selected, heights, np.nan), 1, window=window)
                    writers["mask"].write(np.where(valid, selected, 255).astype("uint8"), 1, window=window)
                    completed += 1
                    progress(5 + round(78 * completed / total), "هم‌مکان‌سازی و استخراج ارتفاع")
            if not valid_count:
                raise ProcessingError(
                    "در محدودهٔ انتخاب‌شده پیکسل معتبر مشترک وجود ندارد. محدوده، CRS و NoData را بررسی کنید."
                )
            pixel_area = None
            if dsm.crs.is_projected:
                pixel_area = abs(dsm.transform.determinant) * dsm.crs.linear_units_factor[1] ** 2
            warnings = [
                "ارتفاع نسبی به‌تنهایی ساختمان را از درخت یا سایر عوارض بلند تفکیک نمی‌کند.",
            ]
            for dataset, label in ((dsm, "DSM"), (dem, "DEM")):
                if not dataset.units[0]:
                    warnings.append(f"واحد ارتفاع {label} در فایل مشخص نیست. واحد انتخابی کاربر اعمال شد.")
            if anchor:
                warnings.append(
                    "DEM قدیمی تنها مرجع تقریبی است. هم‌مکانی و مبنا با تأیید کاربر، بدون تبدیل مبنای ارتفاعی یا تصحیح خودکار جابه‌جایی افقی است."
                )
                if anchor["reason"]:
                    warnings.append("DEM کنار گذاشته شد. " + anchor["reason"])
                if anchor["coverage_percent"] < 99.99:
                    warnings.append("پوشش DEM ناقص است. در نقاط فاقد پوشش، مدل DSM حفظ شد.")
                if not anchor["source"]["vertical_unit_metadata"]:
                    warnings.append("واحد ارتفاع DEM در فایل مشخص نیست. واحد انتخابی کاربر اعمال شد.")
            if ground_metadata:
                warnings.append(ground_metadata["limitation"])
                if ground_metadata.get("nonfinite_average_fallback_cells"):
                    warnings.append(
                        "در سلول‌های دارای میانگین نامعتبر از چارک پایین موجود استفاده شد. این ناحیه‌ها را بازبینی کنید."
                    )
                warnings.append("کدهای پشتیبانی زمین، تشخیص داخلی مدل هستند؛ کد خوب هم تضمین صحت زمین نیست.")
                if not dsm.crs.is_projected:
                    warnings.append(
                        "تخمین زمین در تصویر متری محلی انجام شد؛ برای محدوده‌های بسیار وسیع از برش‌های محلی استفاده کنید."
                    )
                if weak_selected_count:
                    warnings.append(
                        f"تخمین زمین در {weak_selected_count} پیکسل منتخب پشتیبانی محدودی دارد؛ WEAK_PX را بررسی کنید."
                    )
            else:
                warnings.append(
                    "دو ورودی باید مبنای ارتفاعی یکسان داشته باشند؛ تبدیل مبنای ارتفاعی انجام نمی‌شود."
                )
            if not aligned and not ground_metadata:
                warnings.append(
                    "DEM روی شبکهٔ DSM بازنمونه‌برداری شد؛ این تبدیل دقت واقعی دادهٔ مبنا را افزایش نمی‌دهد."
                )
            if negative_count:
                warnings.append(
                    "برخی مقادیر DSM پایین‌تر از سطح زمین مبنا هستند؛ این مقادیر در nDSM حفظ و از انتخاب نامنفی حذف شده‌اند."
                )
            if aoi:
                warnings.append(
                    "خروجی به کادر محدوده برش خورده است؛ فقط پیکسل‌هایی که مرکز آن‌ها داخل چندضلعی است معتبرند. حفره‌ها و بیرون مرز NoData هستند."
                )
            if valid_count < inside_count:
                warnings.append("پیکسل‌های NoData و نواحی فاقد پوشش مشترک در خروجی نامعتبر هستند.")
            if pixel_area is None:
                warnings.append("محاسبهٔ مساحت فقط برای شبکهٔ خروجی با سیستم مختصات تصویرشده انجام می‌شود.")
            vector_report = vectors.finish(progress)
            report = {
                "version": "0.6.1",
                "vector": vector_report,
                "decision": {
                    "review_margin_m": review_margin,
                    "confirmed_pixels": int(decisions[1]),
                    "below_pixels": int(decisions[0]),
                    "uncertain_pixels": int(decisions[2]),
                    "unsupported_pixels": int(decisions[3]),
                    "uncertain_selected_pixels": uncertain_selected,
                    "unsupported_selected_pixels": unsupported_selected,
                    "nodata_or_outside_pixels": int(width * height - decisions.sum()),
                    "provenance_pixels": provenance.tolist(),
                    "provenance_codes": {
                        "0": "unknown",
                        "1": "seed",
                        "2": "plane",
                        "3": "limited",
                        "4": "ambiguous",
                        "5": "DEM anchor",
                        "6": "DEM disagreement",
                        "7": "direct DEM",
                    },
                    "method": "Numeric mask is independent. Review half-width = max(user margin, 2 x terrain diagnostic). Limited fits, anchor use and disagreement require review. Flat or absent support is unknown. No calibrated coverage probability.",
                },
                "validation": None,
                "threshold_m": threshold,
                "comparison": ">=" if inclusive else ">",
                "formula": "DSM - estimated ground" if ground_metadata else "DSM - DEM",
                "ground_estimation": ground_metadata,
                "weak_selected_pixels": weak_selected_count,
                "resampling": method,
                "aligned": aligned,
                "inputs": info,
                "aoi": aoi.info if aoi else None,
                "grid": {
                    "crs": dsm.crs.to_string(),
                    "width": width,
                    "height": height,
                    "resolution": list(dsm.res),
                    "horizontal_unit": info["dsm"]["horizontal_unit"],
                    "bounds": list(rasterio.transform.array_bounds(height, width, output_transform)),
                    "transform": list(output_transform)[:6],
                },
                "valid_pixels": valid_count,
                "selected_pixels": selected_count,
                "invalid_pixels": width * height - valid_count,
                "aoi_pixels": inside_count,
                "outside_aoi_pixels": width * height - inside_count,
                "negative_pixels": negative_count,
                "selected_percent": 100 * selected_count / valid_count,
                "selected_area_m2": selected_count * pixel_area if pixel_area is not None else None,
                "min_height_m": selected_min if selected_count else None,
                "max_height_m": selected_max if selected_count else None,
                "mean_height_m": selected_sum / selected_count if selected_count else None,
                "histogram": {
                    "labels": ["0–5", "5–10", "10–20", "20–30", "30–50", "50–75", "75–100", "100+"],
                    "counts": histogram.tolist(),
                },
                "resources": budget,
                "warnings": warnings,
            }
        progress(94, "ساخت پیش‌نمایش و خروجی‌ها")
        for name, kind in (("height", "height"), ("mask", "mask"), ("decision", "decision")):
            progress(94, "ساخت پیش‌نمایش و خروجی‌ها")
            _preview(output / f"{name}.tif", output / f"{name}.png", kind, budget["preview_max_size"])
        _preview(
            dsm_path,
            output / "surface.png",
            "surface",
            budget["preview_max_size"],
            window=source_window,
            validity=output / "height.tif",
        )
        if ground_metadata:
            progress(96, "ساخت نمای زمین محلی")
            _preview(
                output / "ground.tif",
                output / "ground.png",
                "surface",
                budget["preview_max_size"],
                reference=output / "height.tif",
                validity=output / "height.tif",
            )
        if aoi:
            with Image.open(output / "height.png") as preview:
                pw, ph = preview.size
            transform = output_transform * rasterio.Affine.scale(width / pw, height / ph)
            inside = geometry_mask([aoi.geometry], out_shape=(ph, pw), transform=transform, invert=True)
            padded = np.pad(inside, 1, constant_values=False)
            interior = inside & padded[:-2, 1:-1] & padded[2:, 1:-1] & padded[1:-1, :-2] & padded[1:-1, 2:]
            border = inside & ~interior
            rgba = np.zeros((ph, pw, 4), dtype="uint8")
            rgba[border] = [251, 254, 255, 255]
            Image.fromarray(rgba).save(output / "aoi.png")
        else:
            Image.new("RGBA", (1, 1), (0, 0, 0, 0)).save(output / "aoi.png")
        if reference_path is not None:
            from app.validation import validate_reference

            progress(97, "ارزیابی عوارض و خطای ارتفاع با دادهٔ مرجع")
            report["validation"] = validate_reference(
                reference_path,
                output,
                threshold,
                inclusive,
                reference_complete,
                progress=lambda p, msg: progress(97 + round(0.02 * p), msg),
            )
        report["elapsed_seconds"] = round(time.monotonic() - started, 2)
        (output / "report.json").write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        progress(100, "پردازش کامل شد")
        return report
    except RasterioError as exc:
        raise ProcessingError(
            "خواندن یا تبدیل فایل ارتفاعی ممکن نشد؛ GeoTIFF، CRS و سلامت فایل را بررسی کنید."
        ) from exc


def process_dsm(
    dsm_path: Path,
    output: Path,
    *,
    threshold=30,
    inclusive=False,
    dsm_unit="m",
    ground_profile="urban",
    dem_path=None,
    dem_unit="m",
    dem_filename="dem.tif",
    datum_confirmed=False,
    review_margin=2.0,
    reference_path=None,
    reference_complete=False,
    max_object_width=200.0,
    ground_grid=2.0,
    filename="dsm.tif",
    aoi_directory=None,
    progress=lambda *_: None,
):
    from app.ground import build_ground

    if not math.isfinite(review_margin) or not 0.1 <= review_margin <= 100:
        raise ProcessingError("حاشیهٔ بازبینی باید بین ۰٫۱ و ۱۰۰ متر باشد.")
    if not math.isfinite(threshold) or threshold < 0:
        raise ProcessingError("آستانه باید عددی متناهی و نامنفی بر حسب متر باشد.")
    for source in (dsm_path, dem_path, reference_path):
        if _shares_directory(source, output):
            raise ProcessingError("پوشهٔ خروجی جدا از محل فایل‌های ورودی انتخاب کنید.")
    started = time.monotonic()
    if dem_path and not datum_confirmed:
        raise ProcessingError("تأیید مبنای ارتفاعی و هم‌مکانی DEM الزامی است.")
    progress(1, "آماده‌سازی تخمین زمین از DSM")
    try:
        metadata = build_ground(
            dsm_path,
            output,
            dsm_unit=dsm_unit,
            profile=ground_profile,
            max_width=max_object_width,
            grid_size=ground_grid,
            aoi_directory=aoi_directory,
            progress=lambda p, m: progress(1 + round(p * 0.39), m),
        )
        metadata["anchor"] = None
        if dem_path:
            from app.anchor import assist

            metadata["anchor"] = assist(
                dsm_path,
                dem_path,
                output,
                metadata,
                unit=dem_unit,
                confirmed=datum_confirmed,
                filename=dem_filename,
                progress=lambda p, m: progress(40 + round(p * 0.1), m),
            )
        report = process_rasters(
            output / "ground.tif",
            dsm_path,
            output,
            threshold=threshold,
            inclusive=inclusive,
            dsm_unit=dsm_unit,
            resampling="bilinear",
            filenames=("ground.tif", filename),
            aoi_directory=aoi_directory,
            ground_metadata=metadata,
            progress=lambda p, m: progress(50 + round(p * 0.5), m),
            review_margin=review_margin,
            reference_path=reference_path,
            reference_complete=reference_complete,
        )
    except RasterioError as exc:
        raise ProcessingError(
            "خواندن DSM برای تخمین زمین ممکن نشد؛ فایل و سیستم مختصات را بررسی کنید."
        ) from exc
    report["elapsed_seconds"] = round(time.monotonic() - started, 2)
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
