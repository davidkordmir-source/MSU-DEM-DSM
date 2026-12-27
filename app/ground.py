"""Windowed DSM-derived terrain: multiscale opening and local candidate-ground planes.

This is an estimate, not a bare-earth measurement or a semantic classifier. A DSM
containing only a roof is indistinguishable from a flat patch of bare terrain.
"""

import math
import shutil
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.features import geometry_window
from rasterio.vrt import WarpedVRT
from rasterio.warp import calculate_default_transform, transform
from rasterio.windows import Window
from scipy import ndimage

from app.aoi import load_aoi
from app.errors import ProcessingError
from app.resources import resource_budget

PROFILES = {"urban": (0.08, 3.0), "mixed": (0.2, 6.0), "steep": (0.4, 12.0)}
TILE_SIZE = 512
LIMITATION = (
    "زمین از روی داده‌های ورودی تخمین زده شده و اندازه‌گیری مستقیم زمین نیست. زیر ساختمان‌های پهن، "
    "پوشش متراکم، لبهٔ فایل و زمین ناهموار ممکن است ارتفاع کم یا زیاد برآورد شود. "
    "اگر زمین در DSM دیده نشود، ارتفاع واقعی از این فایل به‌تنهایی قابل تعیین نیست."
)


def validate_options(profile, max_width, grid_size):
    if profile not in PROFILES:
        raise ProcessingError("نوع زمین معتبر نیست.")
    if not math.isfinite(max_width) or not 2 <= max_width <= 5000:
        raise ProcessingError("عرض بزرگ‌ترین عارضه باید بین ۲ و ۵۰۰۰ متر باشد.")
    if not math.isfinite(grid_size) or not 0.25 <= grid_size <= 100:
        raise ProcessingError("گام تخمین زمین باید بین ۰٫۲۵ و ۱۰۰ متر باشد.")


def _grid(src, requested_step):
    if src.crs.is_projected:
        factor = src.crs.linear_units_factor[1]
        fx, fy = [max(1, math.ceil(requested_step / (res * factor))) for res in src.res]
        affine = src.transform * rasterio.Affine.scale(fx, fy)
        return src.crs, affine, math.ceil(src.width / fx), math.ceil(src.height / fy)
    longitude, latitude = transform(
        src.crs,
        "EPSG:4326",
        [(src.bounds.left + src.bounds.right) / 2],
        [(src.bounds.bottom + src.bounds.top) / 2],
    )
    lon, lat = longitude[0], latitude[0]
    if not math.isfinite(lon + lat):
        raise ProcessingError("تبدیل مختصات DSM به شبکهٔ متری ممکن نشد.")
    if lat > 84:
        crs = rasterio.CRS.from_epsg(3413)
    elif lat < -80:
        crs = rasterio.CRS.from_epsg(3031)
    else:
        zone = max(1, min(60, int((lon + 180) / 6) + 1))
        crs = rasterio.CRS.from_epsg((32600 if lat >= 0 else 32700) + zone)
    native, _, _ = calculate_default_transform(src.crs, crs, src.width, src.height, *src.bounds)
    step = max(requested_step, abs(native.a), abs(native.e))
    affine, width, height = calculate_default_transform(
        src.crs, crs, src.width, src.height, *src.bounds, resolution=step
    )
    return crs, affine, width, height


def _radii(max_width, dx, dy):
    end = max(1, math.ceil(max_width / (2 * min(dx, dy))))
    values, radius = [], 1
    while radius < end:
        values.append(radius * min(dx, dy))
        radius *= 2
    values.append(max_width / 2 + min(dx, dy))
    return [(max(1, math.ceil(m / dy)), max(1, math.ceil(m / dx))) for m in values]


def _local_plane(weights, z, x, y, box):
    """Moving least squares, leverage and vertical residual from bounded sums."""

    def mean(a):
        return ndimage.uniform_filter(a, size=box, mode="constant", cval=0)

    mass = mean(weights)
    denominator = np.maximum(mass, 1e-12)
    mx, my = mean(weights * x) / denominator, mean(weights * y) / denominator
    seed_z = np.where(weights, z, 0)
    mz = mean(seed_z) / denominator
    xx = np.maximum(0, mean(weights * x * x) / denominator - mx * mx)
    yy = np.maximum(0, mean(weights * y * y) / denominator - my * my)
    xy = mean(weights * x * y) / denominator - mx * my
    xz = mean(seed_z * x) / denominator - mx * mz
    yz = mean(seed_z * y) / denominator - my * mz
    determinant = xx * yy - xy * xy
    full_rank = determinant > np.maximum(xx * yy * 1e-8, 1e-8)
    safe_det = np.where(full_rank, determinant, 1)
    sx = np.where(full_rank, (xz * yy - yz * xy) / safe_det, 0)
    sy = np.where(full_rank, (yz * xx - xz * xy) / safe_det, 0)
    sx = np.where(~full_rank & (xx > yy) & (xx > 1e-8), xz / np.maximum(xx, 1e-8), sx)
    sy = np.where(~full_rank & (yy >= xx) & (yy > 1e-8), yz / np.maximum(yy, 1e-8), sy)
    u, v = x - mx, y - my
    fitted = mz + sx * u + sy * v
    leverage = (yy * u * u - 2 * xy * u * v + xx * v * v) / safe_det
    variance = mean(seed_z * seed_z) / denominator - mz * mz - sx * xz - sy * yz
    scatter = np.sqrt(np.maximum(variance, 0))
    stable = (mass * box[0] * box[1] >= 8 - 1e-6) & full_rank & (leverage < 4)
    return fitted, stable, scatter, mass


def estimate_tile(values, *, dx, dy, max_width, profile, diagnostics=False, mixed=None):
    """Bounded metric tiles. Keep ground seeds and native-height selection separate."""
    valid = np.isfinite(values)
    if not valid.any():
        empty = np.full(values.shape, np.nan, "float32")
        result = (empty, np.zeros(values.shape, "uint8"))
        return result + (empty,) if diagnostics else result
    reference = float(np.median(values[valid]))
    z = values.astype("float64") - reference
    if not valid.all():
        indices = ndimage.distance_transform_edt(~valid, return_distances=False, return_indices=True)
        filled = z[tuple(indices)]
    else:
        filled = z
    # A single deep pit must not depress every local fit within the search radius.
    low = ndimage.rank_filter(filled, rank=1, size=3, mode="nearest")
    # Isolated openings through tree cover can be real ground, not pits.
    # Require a low outlier relative to the wider lower envelope too.
    surroundings = ndimage.rank_filter(filled, rank=2, size=7, mode="nearest")
    pits = (low - filled > max(3, 1.5 * max(dx, dy))) & (surroundings - filled > max(5, 2 * max(dx, dy)))
    filled = np.where(pits, low, filled)
    candidates = valid & ~pits
    slope, cap = PROFILES[profile]
    ry, rx = max(1, math.ceil(max_width / dy)), max(1, math.ceil(max_width / dx))
    radii = _radii(max_width, dx, dy)
    # Test another scale for a roof clipped by the image edge or wider than
    # the nominal diameter. Use a higher cut here to protect rolling ground.
    for i, (hy, hx) in enumerate([*radii, (ry, rx)]):
        size = (2 * hy + 1, 2 * hx + 1)
        opened = ndimage.maximum_filter(
            ndimage.minimum_filter(filled, size=size, mode="nearest"), size=size, mode="nearest"
        )
        radius = max(hy * dy, hx * dx)
        tolerance = min(cap * 4, 0.5 + slope * radius)
        if i == len(radii):
            tolerance = max(14, cap * 2)
        candidates &= filled - opened <= tolerance
        if i == min(2, len(radii) - 1):
            # Large openings also cut through natural ridges. A local lower
            # envelope on the near scale can follow continuous slopes, but
            # does not bridge a high roof edge.
            local_seeds = candidates.copy()
            envelope = opened
    span = ndimage.maximum_filter(envelope, size=3) - ndimage.minimum_filter(envelope, size=3)
    traversable = valid & (span <= max(2, min(dx, dy) * (2 + 2 * slope)))
    reached = ndimage.binary_dilation(
        candidates & traversable,
        iterations=max(ry, rx),
        mask=traversable,
        structure=ndimage.generate_binary_structure(2, 1),
    )
    candidates |= reached & local_seeds
    y, x = np.indices(values.shape, dtype="float64")
    x *= dx
    y *= dy
    weights = candidates.astype("float64")
    box = (2 * ry + 1, 2 * rx + 1)
    # Cross-check candidate elevation against a smaller neighborhood. High
    # isolated returns within a canopy can survive a morphological filter.
    check_box = (2 * max(2, round(ry * 0.12)) + 1, 2 * max(2, round(rx * 0.12)) + 1)
    for _ in range(2):
        check, reliable, scatter, density = _local_plane(weights, z, x, y, check_box)
        outlier = (
            reliable & (density > 0.02) & (density < 0.45) & (z - check > np.maximum(0.6, 0.45 * scatter))
        )
        candidates &= ~outlier
        weights = candidates.astype("float64")
    del check, reliable, scatter, density, outlier
    wide, stable, error, mass = _local_plane(weights, z, x, y, box)
    terrain = np.where(mass > 1e-10, wide, opened)
    # Start with wide context, then prefer the nearest well-conditioned fit.
    # Do not allow a strip of samples on one side to replace a supported fit.
    for fraction in (0.33, 0.15, 0.06):
        local_box = (2 * max(2, round(ry * fraction)) + 1, 2 * max(2, round(rx * fraction)) + 1)
        near, reliable, scatter, density = _local_plane(weights, z, x, y, local_box)
        use = reliable & (density > 0.01) & (scatter <= error + 1)
        error = np.where(use, np.maximum(scatter, np.minimum(np.abs(near - terrain), error)), error)
        terrain = np.where(use, near, terrain)
        stable |= use
    quality = np.where(candidates, 1, np.where(stable, 2, 3)).astype("uint8")
    # Even a perfect fit to a featureless crop cannot identify bare ground.
    relief = ndimage.maximum_filter(filled, size=box) - ndimage.minimum_filter(filled, size=box)
    if mixed is not None:
        # A thin feature may disappear from a coarse Q1 grid even if there is
        # clear subcell contrast at native resolution.
        relief = np.maximum(relief, ndimage.maximum_filter(mixed, size=box))
    quality[(relief < 0.5) | (mass < 1e-10)] = 4
    quality[~valid] = 0
    terrain = np.where(candidates, z, terrain) + reference
    terrain[~valid] = np.nan
    error = np.where(candidates, 0, np.where(mass > 1e-10, error, 0))
    error[~valid] = np.nan
    result = (terrain, quality)
    return result + (error.astype("float32"),) if diagnostics else result


def build_ground(
    dsm_path: Path,
    output: Path,
    *,
    dsm_unit="m",
    profile="urban",
    max_width=200.0,
    grid_size=2.0,
    aoi_directory=None,
    progress=lambda *_: None,
):
    from app.processing import UNIT_FACTORS, check_z_unit, validate_raster

    validate_options(profile, max_width, grid_size)
    if dsm_unit not in UNIT_FACTORS:
        raise ProcessingError("واحد ارتفاع نامعتبر است.")
    budget = resource_budget()
    # Bound stencil memory even for very large objects; extraction stays native.
    step = max(grid_size, max_width / 128)
    output.mkdir(parents=True, exist_ok=True)
    with (
        rasterio.Env(
            GDAL_NUM_THREADS=str(budget["cpu_threads"]),
            GDAL_CACHEMAX=budget["gdal_cache_mb"] * 1024**2,
            GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        ),
        ExitStack() as stack,
    ):
        src = stack.enter_context(rasterio.open(dsm_path, driver="GTiff"))
        validate_raster(src, "DSM")
        check_z_unit(src, dsm_unit, "DSM")
        crs, affine, width, height = _grid(src, step)
        grid = stack.enter_context(
            WarpedVRT(
                src,
                crs=crs,
                transform=affine,
                width=width,
                height=height,
                resampling=Resampling.average,
                dtype="float64",
                nodata=float("nan"),
                warp_mem_limit=budget["warp_memory_mb"],
                NUM_THREADS=str(budget["cpu_threads"]),
            )
        )
        # A mean alone mixes high roofs with exposed ground in the same
        # model cell. Prefer Q1 on heterogeneous cells only; pure slopes
        # retain the centre-of-cell average.
        quartile = None
        if crs != src.crs or affine != src.transform:
            quartile = stack.enter_context(
                WarpedVRT(
                    src,
                    crs=crs,
                    transform=affine,
                    width=width,
                    height=height,
                    resampling=Resampling.q1 if src.scales[0] > 0 else Resampling.q3,
                    dtype="float64",
                    nodata=float("nan"),
                    warp_mem_limit=budget["warp_memory_mb"],
                )
            )
        region = Window(0, 0, width, height)
        if aoi_directory:
            aoi = load_aoi(aoi_directory, crs)
            try:
                region = geometry_window(grid, [aoi.geometry], pad_x=2, pad_y=2)
            except rasterio.errors.WindowError as exc:
                raise ProcessingError("محدودهٔ شیپ‌فایل با DSM هم‌پوشانی ندارد.") from exc
        cols, rows = int(region.width), int(region.height)
        required = cols * rows * 13 + 32 * 1024**2
        if shutil.disk_usage(output).free < required:
            raise ProcessingError("فضای دیسک برای ذخیرهٔ زمین تخمینی کافی نیست؛ پوشه یا محدوده را تغییر دهید.")
        options = {
            "driver": "GTiff",
            "crs": crs,
            "transform": grid.window_transform(region),
            "width": cols,
            "height": rows,
            "count": 1,
            "tiled": True,
            "blockxsize": 512,
            "blockysize": 512,
            "compress": "deflate",
            "BIGTIFF": "IF_SAFER",
            "NUM_THREADS": str(budget["cpu_threads"]),
        }
        # A float32 terrain can move an exactly 30 m roof across the threshold.
        terrain = stack.enter_context(
            rasterio.open(
                output / "ground.tif", "w", **options, dtype="float64", nodata=float("nan"), predictor=3
            )
        )
        quality = stack.enter_context(
            rasterio.open(output / "ground_quality.tif", "w", **options, dtype="uint8", nodata=0)
        )
        errors = stack.enter_context(
            rasterio.open(
                output / "ground_error.tif", "w", **options, dtype="float32", nodata=float("nan"), predictor=3
            )
        )
        errors.set_band_description(1, "Terrain fit dispersion and model disagreement (m); uncalibrated")
        errors.set_band_unit(1, "m")
        terrain.set_band_description(1, "Estimated local terrain from DSM, NOT measured bare earth")
        terrain.set_band_unit(1, "m")
        quality.set_band_description(
            1, "0=invalid, 1=candidate ground, 2=local plane, 3=limited, 4=ambiguous, 5=DEM, 6=conflict"
        )
        terrain.update_tags(
            method="adaptive_opening_local_planes_v2",
            profile=profile,
            max_object_width_m=max_width,
            ground_is_estimated="YES",
        )
        factor = crs.linear_units_factor[1]
        dx, dy = (res * factor for res in grid.res)
        rmax_y, rmax_x = math.ceil(max_width / dy), math.ceil(max_width / dx)
        # Include both morphology passes, bounded slope propagation, two
        # candidate refinement windows, the widest plane and the pit filter.
        halo_y = 3 * rmax_y + max(rmax_y, rmax_x) + math.ceil(0.24 * rmax_y) + 7
        halo_x = 3 * rmax_x + max(rmax_y, rmax_x) + math.ceil(0.24 * rmax_x) + 7
        size = min(TILE_SIZE, 256 if budget["memory_mb"] < 2048 else TILE_SIZE)
        bytes_per_tile = (size + 2 * halo_y) * (size + 2 * halo_x) * 320
        workers = max(1, min(budget["cpu_threads"], budget["memory_mb"] * 1024**2 // 4 // bytes_per_tile))
        # Include only pixels actually present in the clipped halo. Refuse
        # stencils which cannot fit even a single worker on low-memory hosts.
        working_set = min(width, size + 2 * halo_x) * min(height, size + 2 * halo_y) * 320
        if working_set > budget["memory_mb"] * 1024**2 // 2:
            raise ProcessingError("حافظه برای تخمین زمین کافی نیست. گام تخمین را بیشتر کنید.")
        executor = stack.enter_context(ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ground"))
        pending = deque()
        counts = np.zeros(7, dtype="int64")
        total = math.ceil(cols / size) * math.ceil(rows / size)
        completed = 0
        fallback_cells = 0

        def write_one():
            nonlocal completed, fallback_cells
            future, window, crop, fallback = pending.popleft()
            heights, codes, dispersion = future.result()
            if fallback is not None:
                fallback_cells += int(fallback.sum())
                tile_codes = codes[crop]
                tile_codes[fallback & ((tile_codes == 1) | (tile_codes == 2))] = 3
            errors.write(dispersion[crop], 1, window=window)
            heights, codes = heights[crop], codes[crop]
            terrain.write(heights, 1, window=window)
            quality.write(codes, 1, window=window)
            counts[:] += np.bincount(codes.ravel(), minlength=7)
            completed += 1
            progress(round(100 * completed / total), "تخمین سطح زمین از DSM و محیط اطراف عوارض")

        for row in range(0, rows, size):
            for col in range(0, cols, size):
                window = Window(col, row, min(size, cols - col), min(size, rows - row))
                x, y = int(region.col_off) + col, int(region.row_off) + row
                left, top = max(0, x - halo_x), max(0, y - halo_y)
                right, bottom = (
                    min(width, x + int(window.width) + halo_x),
                    min(height, y + int(window.height) + halo_y),
                )
                progress(round(100 * completed / total), "خواندن کاشی‌های تخمین زمین")
                sample = grid.read(1, window=Window(left, top, right - left, bottom - top), masked=True)
                values = (sample.filled(np.nan) * src.scales[0] + src.offsets[0]) * UNIT_FACTORS[dsm_unit]
                mixed = fallback = None
                if quartile is not None:
                    first = quartile.read(
                        1, window=Window(left, top, right - left, bottom - top), masked=True
                    )
                    q = (first.filled(np.nan) * src.scales[0] + src.offsets[0]) * UNIT_FACTORS[dsm_unit]
                    mixed = np.isfinite(q) & np.isfinite(values) & (values - q > max(0.7, 0.2 * max(dx, dy)))
                    # Undeclared NaN/Inf can poison a GDAL average even when
                    # neighbouring DSM cells are valid. Recover only a finite
                    # lower quartile, mark its support limited, and leave the
                    # individual invalid DSM pixels masked at native resolution.
                    fallback = ~np.isfinite(values) & np.isfinite(q)
                    values = np.where(mixed | fallback, q, values)
                crop = (
                    slice(y - top, y - top + int(window.height)),
                    slice(x - left, x - left + int(window.width)),
                )
                pending.append(
                    (
                        executor.submit(
                            estimate_tile,
                            values,
                            dx=dx,
                            dy=dy,
                            max_width=max_width,
                            profile=profile,
                            diagnostics=True,
                            mixed=mixed,
                        ),
                        window,
                        crop,
                        fallback[crop].copy() if fallback is not None else None,
                    )
                )
                # Only one input and one result per worker can be in flight.
                if len(pending) >= workers:
                    write_one()
        while pending:
            write_one()
    return {
        "method": "adaptive_opening_local_planes_v2",
        "estimated": True,
        "profile": profile,
        "max_object_width_m": max_width,
        "requested_grid_m": grid_size,
        "grid_resolution_m": [dx, dy],
        "crs": crs.to_string(),
        "worker_threads": workers,
        "nonfinite_average_fallback_cells": fallback_cells,
        "quality_codes": {
            "0": "invalid",
            "1": "candidate ground",
            "2": "local plane",
            "3": "limited support",
            "4": "ambiguous relief or absent ground support",
            "5": "bias-adjusted coarse DEM, review",
            "6": "DEM disagreement, DSM retained",
        },
        "quality_pixels": counts.tolist(),
        "limitation": LIMITATION,
        "quality_note": "Support codes are internal model diagnostics, not confidence or verified ground.",
        "context_outside_aoi": True,
    }
