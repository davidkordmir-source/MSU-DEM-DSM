"""Independent footprint validation. Reference data never enter the terrain fit."""

import csv
import math
import re
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

import numpy as np
import rasterio
import shapefile
from rasterio.errors import RasterioError
from rasterio.features import geometry_mask, geometry_window
from rasterio.windows import Window
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import min_weight_full_bipartite_matching
from shapely import STRtree, from_wkt, get_coordinates
from shapely.errors import GEOSException
from shapely.geometry import Polygon, shape
from shapely.geometry.base import BaseGeometry

from app.errors import ProcessingError
from app.vectors import VectorBuilder

MAX_REFERENCE_BYTES = 32 * 1024**2
MIN_IOU = 0.5
MIN_COVERAGE = 0.9


@dataclass
class Reference:
    identity: str
    category: str
    footprint: BaseGeometry
    height: float


def _read_labels(path, src):
    if path.stat().st_size > MAX_REFERENCE_BYTES:
        raise ProcessingError("فایل مرجع باید حداکثر ۳۲ مگابایت باشد.")
    boundary = Polygon(
        [src.transform @ p for p in ((0, 0), (src.width, 0), (src.width, src.height), (0, src.height))]
    )
    refs, seen = [], set()
    epsg = src.crs.to_epsg()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        fields = reader.fieldnames or []
        if not {"id", "wkt", "height_m", "crs"} <= set(fields) or len(fields) != len(set(fields)):
            raise ProcessingError("ستون‌های id,wkt,height_m,crs باید در CSV مرجع وجود داشته و یکتا باشند.")
        for row in reader:
            prefix = f"سطر {reader.line_num} فایل مرجع — "
            if None in row or None in row.values():
                raise ProcessingError(prefix + "تعداد ستون‌ها نادرست است. دور WKT گیومهٔ دوتایی بگذارید.")
            identity, category = row["id"].strip(), row.get("class", "").strip()
            if not identity or identity in seen or len(identity) > 128 or len(category) > 128:
                raise ProcessingError(prefix + "شناسه باید یکتا و غیرخالی و طول شناسه و رده حداکثر ۱۲۸ باشد.")
            if len(seen) >= 100_000:
                raise ProcessingError("بیش از ۱۰۰٬۰۰۰ عارضه در مرجع است. محدوده را کوچک‌تر کنید.")
            seen.add(identity)
            code = re.fullmatch(r"EPSG:(\d{1,8})", row["crs"].strip(), re.IGNORECASE)
            if not code or int(code[1]) != epsg:
                raise ProcessingError(prefix + "کد EPSG مرجع باید با DSM یکسان باشد.")
            try:
                height = float(row["height_m"])
                if not 0 <= height <= float(np.finfo("float32").max):
                    raise ValueError
            except ValueError as exc:
                raise ProcessingError(prefix + "ارتفاع باید عددی نامنفی و بر حسب متر باشد.") from exc
            try:
                geom = from_wkt(row["wkt"])
                if (
                    geom.geom_type not in ("Polygon", "MultiPolygon")
                    or geom.is_empty
                    or geom.has_z
                    or geom.has_m
                    or not np.isfinite(get_coordinates(geom)).all()
                    or not geom.is_valid
                ):
                    raise ValueError
            except (ValueError, GEOSException) as exc:
                raise ProcessingError(prefix + "WKT باید یک چندضلعی دوبعدی سالم باشد.") from exc
            if not boundary.covers(geom):
                raise ProcessingError(
                    prefix + "مرز عارضه خارج از کادر خروجی است. محدوده و ترتیب x,y را بررسی کنید."
                )
            refs.append(Reference(identity, category, geom, height))
    if not refs:
        raise ProcessingError("فایل مرجع خالی است.")
    tree = STRtree([ref.footprint for ref in refs])
    for i, ref in enumerate(refs):
        for j in tree.query(ref.footprint):
            if j < i and ref.footprint.relate_pattern(refs[j].footprint, "2********"):
                raise ProcessingError("سطح چندضلعی‌های مرجع نباید هم‌پوشانی داشته باشد.")
    return refs


def _sample(ref, height, decision, mask, directory):
    """Exact linear P95. Use bounded raster reads and spill large samples to disk."""
    bounds = geometry_window(height, [ref.footprint])
    counts = np.zeros(4, dtype="int64")
    footprint = selected = n = 0
    size = int(bounds.width * bounds.height)
    with TemporaryFile(dir=directory) if size > 1_048_576 else nullcontext() as scratch:
        samples = (
            np.empty(size, "float32")
            if scratch is None
            else np.memmap(scratch, dtype="float32", shape=size, mode="w+")
        )
        for i in range(0, int(bounds.height), 512):
            for j in range(0, int(bounds.width), 512):
                win = Window(
                    bounds.col_off + j,
                    bounds.row_off + i,
                    min(512, bounds.width - j),
                    min(512, bounds.height - i),
                )
                inside = geometry_mask(
                    [ref.footprint],
                    out_shape=(int(win.height), int(win.width)),
                    transform=height.window_transform(win),
                    invert=True,
                )
                footprint += int(inside.sum())
                if not inside.any():
                    continue
                z = height.read(1, window=win, masked=True)
                d = decision.read(1, window=win)
                selected += int(np.count_nonzero(inside & (mask.read(1, window=win) == 1)))
                valid = inside & ~np.ma.getmaskarray(z) & np.isfinite(z.data) & (d < 3)
                counts += np.bincount(d[valid], minlength=4)
                # A missing estimate with an explicit support flag still has
                # a different provenance than a missing DSM cell.
                counts[3] += np.count_nonzero(inside & (d == 3))
                values = z.data[valid]
                samples[n : n + values.size] = values
                n += values.size
        coverage = n / footprint if footprint else 0.0
        estimate = None
        if coverage >= MIN_COVERAGE:
            estimate = float(np.percentile(samples[:n], 95, overwrite_input=True))
        del samples
    return {
        "status": "unsupported" if estimate is None else "uncertain" if counts[2] else "supported",
        "pixels": footprint,
        "selected_px": selected,
        "confirmed_px": int(counts[1]),
        "uncertain_px": int(counts[2]),
        "unsupported_px": int(counts[3]),
        "nodata_px": footprint - int(counts.sum()),
        "coverage": coverage,
        "estimated_p95_m": estimate,
        "error_m": None if estimate is None else estimate - ref.height,
    }


def _assign(edges, n):
    """Sparse maximum-cardinality assignment, maximizing total IoU among ties."""
    if not edges:
        return {}
    # Assign an unmatched reference to its private dummy column. A dummy
    # costs more than the total possible improvement of all real edges.
    columns = sorted({pid for _, pid, _ in edges})
    lookup = {pid: j for j, pid in enumerate(columns)}
    rows = [i for i, _, _ in edges] + list(range(n))
    cols = [lookup[pid] for _, pid, _ in edges] + list(range(len(columns), len(columns) + n))
    costs = [2 - iou for _, _, iou in edges] + [n + 2.0] * n
    graph = csr_matrix((costs, (rows, cols)), shape=(n, len(columns) + n))
    a, b = min_weight_full_bipartite_matching(graph)
    return {
        int(i): (columns[j], float(2 - graph[i, j])) for i, j in zip(a, b, strict=True) if j < len(columns)
    }


def _wilson(k, n):
    if not n:
        return None
    z = 1.959963984540054
    p = k / n
    center = p + z * z / (2 * n)
    margin = z * math.sqrt((p * (1 - p) + z * z / (4 * n)) / n)
    return [
        0.0 if k == 0 else (center - margin) / (1 + z * z / n),
        1.0 if k == n else (center + margin) / (1 + z * z / n),
    ]


def _detect(directory, positives, complete):
    # VectorBuilder has already dissolved tile fragments, preserving holes
    # and assigning a distinct global OBJ_ID even when a layer is split.
    tree = STRtree([ref.footprint for ref in positives])
    edges, count = [], 0
    files = sorted(directory.glob("features_[0-9]*.shp"))
    if not files:
        raise ProcessingError("برای اعتبارسنجی، شیپ‌فایل خروجی لازم است.")
    for path in files:
        with shapefile.Reader(str(path)) as reader:
            for obj in reader.iterShapeRecords():
                count += 1
                candidate = shape(obj.shape.__geo_interface__)
                for i in tree.query(candidate):
                    target = positives[i].footprint
                    overlap = target.intersection(candidate).area
                    score = overlap / (target.area + candidate.area - overlap)
                    if score >= MIN_IOU:
                        edges.append((int(i), int(obj.record["OBJ_ID"]), score))
    matches = _assign(edges, len(positives))
    hits, n = len(matches), len(positives)
    return {
        "complete": complete,
        "positive_count": n,
        "prediction_count": count,
        "matched_count": hits,
        "missed_count": n - hits,
        "false_positives": count - hits if complete else None,
        "recall": hits / n if n else None,
        "precision": hits / count if complete and count else None,
        "recall_ci95": _wilson(hits, n),
        "precision_ci95": _wilson(hits, count) if complete else None,
    }, {positives[i].identity: match for i, match in matches.items()}


def _confirmed(directory, decision, height, positives, complete, threshold, inclusive):
    with TemporaryDirectory(dir=directory) as temp:
        work = Path(temp)
        with VectorBuilder(work, height.transform, height.crs, threshold, inclusive) as builder:
            for _, window in decision.block_windows(1):
                selected = decision.read(1, window=window) == 1
                if selected.any():
                    builder.add(window, selected, height.read(1, window=window))
            builder.finish(lambda *_: None)
        return _detect(work, positives, complete)


def _errors(differences):
    data = np.array(differences, dtype="float64")
    n = data.size
    close = int(np.count_nonzero(np.abs(data) <= 1))
    return {
        "height_count": n,
        "bias_m": float(data.mean()) if n else None,
        "mae_m": float(np.abs(data).mean()) if n else None,
        "rmse_m": float(np.sqrt(np.mean(data**2))) if n else None,
        "within_1m_fraction": close / n if n else None,
        "within_1m_ci95": _wilson(close, n),
    }


def _safe(text):
    # Do not turn free-form identifiers into executable spreadsheet formulas.
    return "'" + text if text.startswith(("=", "+", "-", "@")) else text


def validate_reference(
    path: Path, output: Path, threshold: float, inclusive: bool, complete: bool = False
) -> dict:
    """Report observed scores for the supplied inventory only. Rates are 0–1."""
    dest = output / "validation.csv"
    if not math.isfinite(threshold) or threshold < 0:
        raise ProcessingError("آستانهٔ ارتفاع نامعتبر است.")
    try:
        if dest.exists() and dest.samefile(path):
            raise ProcessingError("فایل ورودی مرجع و خروجی اعتبارسنجی نباید یکسان باشند.")
        with (
            rasterio.open(output / "height.tif") as height,
            rasterio.open(output / "mask.tif") as mask,
            rasterio.open(output / "decision.tif") as decision,
        ):
            if any(
                (s.crs, s.shape, s.transform) != (height.crs, height.shape, height.transform)
                for s in (mask, decision)
            ):
                raise ProcessingError("شبکهٔ فایل‌های خروجی اعتبارسنجی یکسان نیست.")
            refs = _read_labels(path, height)
            positives = [r for r in refs if r.height > threshold or (inclusive and r.height == threshold)]
            scores, matches = _detect(output, positives, complete)
            confirmed, certain = _confirmed(
                output, decision, height, positives, complete, threshold, inclusive
            )
            positive_ids = {r.identity for r in positives}
            rows = []
            for ref in refs:
                obj, score = matches.get(ref.identity, (None, None))
                confirmed_id, confirmed_score = certain.get(ref.identity, (None, None))
                rows.append(
                    {
                        "id": _safe(ref.identity),
                        "class": _safe(ref.category),
                        "height_m": ref.height,
                        "positive": int(ref.identity in positive_ids),
                        "matched_obj_id": obj,
                        "iou": score,
                        "confirmed_id": confirmed_id,
                        "confirmed_iou": confirmed_score,
                        **_sample(ref, height, decision, mask, output),
                    }
                )
        with dest.open("w", encoding="utf-8-sig", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)
        return {
            **scores,
            "confirmed": confirmed,
            "reference_count": len(refs),
            **_errors([r["error_m"] for r in rows if r["error_m"] is not None]),
            "unsupported_count": sum(r["status"] == "unsupported" for r in rows),
            "uncertain_count": sum(r["status"] == "uncertain" for r in rows),
            "min_iou": MIN_IOU,
            "min_supported_coverage": MIN_COVERAGE,
            "comparison": ">=" if inclusive else ">",
            "threshold_m": threshold,
            "selection": "mask=1 vs decision=1 (confirmed), 4-connected, one-to-one maximum cardinality, then IoU",
            "height_statistic": "P95 of supported footprint pixel centers, including missed objects. Error = estimate - reference (m).",
            "confidence_interval": "Wilson 95%, assumes independent sampled objects; spatial correlation can narrow intervals artificially.",
            "scope": "Provided inventory only. Independence, completeness and representativeness require external verification.",
        }
    except (UnicodeError, csv.Error) as exc:
        raise ProcessingError("فایل مرجع باید CSV با کدگذاری UTF-8 و ستون‌های معتبر باشد.") from exc
    except (OSError, RasterioError, shapefile.ShapefileException, GEOSException) as exc:
        raise ProcessingError(
            "اعتبارسنجی انجام نشد. فایل مرجع، هندسهٔ عوارض و فضای آزاد را بررسی کنید."
        ) from exc
