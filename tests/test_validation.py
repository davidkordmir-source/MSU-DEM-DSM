"""Independent label import, detection assignment and height error metrics."""

import csv
import json
import math

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from rasterio.windows import Window
from shapely.geometry import box

from app import vectors
from app.errors import ProcessingError
from app.validation import _assign, validate_reference
from app.vectors import VectorBuilder


def _write(path, labels):
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(["id", "wkt", "height_m", "crs", "class"])
        for identity, geom, height in labels:
            writer.writerow([identity, geom.wkt, height, "EPSG:32639", "ساختمان"])
    return path


def _scene(output, z, codes, threshold=30, inclusive=False):
    selected = z >= threshold if inclusive else z > threshold
    mask = np.where(np.isfinite(z), selected, 255).astype("uint8")
    transform = from_origin(0, z.shape[0], 1, 1)
    for name, data, missing in (("height", z, np.nan), ("decision", codes, 255), ("mask", mask, 255)):
        with rasterio.open(
            output / f"{name}.tif",
            "w",
            driver="GTiff",
            height=z.shape[0],
            width=z.shape[1],
            count=1,
            crs="EPSG:32639",
            transform=transform,
            nodata=missing,
            dtype=data.dtype,
            tiled=True,
            blockxsize=256,
            blockysize=256,
        ) as dst:
            dst.write(data, 1)
    with VectorBuilder(output, transform, rasterio.CRS.from_epsg(32639), threshold, inclusive) as builder:
        builder.add(Window(0, 0, z.shape[1], z.shape[0]), selected, z)
        builder.finish(lambda *_: None)


def test_detection_precision_and_height_are_separate(tmp_path, monkeypatch):
    # An uncertain prediction, one miss, a NoData footprint, a below-threshold
    # negative and an extra prediction. Two real shapes span 256-pixel seams.
    monkeypatch.setattr(vectors, "SHAPEFILE_BYTES", 550)
    z = np.zeros((32, 550), "float32")
    codes = np.zeros(z.shape, "uint8")
    z[:, 250:265], codes[:, 250:265] = 46, 1
    z[:, 500:520], codes[:, 500:520] = 31, 2
    z[:, 50:60], codes[:, 50:60] = 50, 1
    z[:, 60:70], codes[:, 60:70] = 29, 2
    z[:, 70:80], codes[:, 70:80] = 30, 2
    z[:, 80:90], codes[:, 80:90] = np.nan, 255
    z[:, 90:100], codes[:, 90:100] = 0, 3
    _scene(tmp_path, z, codes)
    assert len(list(tmp_path.glob("features_*.shp"))) > 1
    src = _write(
        tmp_path / "labels.csv",
        [
            ("A", box(250, 0, 265, 32), 45),
            ("B", box(500, 0, 520, 32), 32),
            ("C", box(60, 0, 70, 32), 33),
            ("D", box(70, 0, 80, 32), 30),
            ("E", box(80, 0, 90, 32), 40),
            ("F", box(90, 0, 100, 32), 49),
        ],
    )
    before = src.read_bytes()
    summary = validate_reference(src, tmp_path, 30, False, True)
    json.dumps(summary, allow_nan=False)
    assert src.read_bytes() == before
    assert summary["reference_count"] == 6 and summary["positive_count"] == 5
    assert summary["prediction_count"] == 3 and summary["matched_count"] == 2
    assert summary["missed_count"] == 3 and summary["false_positives"] == 1
    assert summary["recall"] == 2 / 5 and summary["precision"] == 2 / 3
    assert summary["recall_ci95"] == pytest.approx([0.117621, 0.769276], abs=1e-6)
    assert summary["confirmed"]["precision"] == 0.5 and summary["confirmed"]["recall"] == 0.2
    assert summary["height_count"] == 4
    assert summary["unsupported_count"] == 2 and summary["uncertain_count"] == 3
    assert summary["bias_m"] == -1 and summary["mae_m"] == 1.5
    assert summary["rmse_m"] == pytest.approx(math.sqrt(4.5))
    assert summary["within_1m_fraction"] == 0.75
    with (tmp_path / "validation.csv").open(encoding="utf-8-sig") as stream:
        results = list(csv.DictReader(stream))
    assert results[0]["iou"] == "1.0"
    assert results[1]["confirmed_id"] == ""
    assert results[2]["error_m"] == "-4.0" and not results[2]["matched_obj_id"]
    assert results[3]["positive"] == "0"
    assert results[4]["estimated_p95_m"] == "" and results[4]["nodata_px"] == "320"
    assert results[5]["unsupported_px"] == "320"
    partial = validate_reference(src, tmp_path, 30, False)
    assert partial["recall"] == summary["recall"]
    assert partial["precision"] is partial["precision_ci95"] is partial["false_positives"] is None
    assert partial["confirmed"]["precision"] is None


def test_single_merged_object_cannot_claim_two_hits(tmp_path):
    _scene(tmp_path, np.full((10, 20), 45, "float32"), np.ones((10, 20), "uint8"))
    src = _write(tmp_path / "inventory.csv", [("A", box(0, 0, 10, 10), 45), ("B", box(10, 0, 20, 10), 45)])
    summary = validate_reference(src, tmp_path, 30, False, True)
    assert summary["matched_count"] == 1 and summary["recall"] == 0.5
    assert summary["confirmed"]["recall"] == 0.5
    assert summary["height_count"] == 2 and summary["mae_m"] == 0


def test_maximum_cardinality_assignment_and_iou_tiebreak():
    got = _assign([(0, 1, 0.99), (0, 2, 0.6), (1, 1, 0.7)], 3)
    assert got[0][0] == 2 and got[1][0] == 1 and 2 not in got
    assert _assign([(0, 1, 0.9), (0, 2, 0.6), (1, 1, 0.7), (1, 2, 0.95)], 2)[0][0] == 1


@pytest.mark.parametrize("inclusive", [False, True])
def test_exact_threshold_and_empty_denominators(tmp_path, inclusive):
    _scene(tmp_path, np.full((10, 10), 30, "float32"), np.full((10, 10), 2, "uint8"), inclusive=inclusive)
    src = _write(tmp_path / "labels.csv", [("=1+2", box(0, 0, 10, 10), 30)])
    summary = validate_reference(src, tmp_path, 30, inclusive, True)
    assert summary["recall"] == summary["precision"] == (1 if inclusive else None)
    assert summary["confirmed"]["precision"] is None
    assert "'=1+2" in (tmp_path / "validation.csv").read_text()


def test_large_footprint_percentile_tiled_coverage(tmp_path):
    z = np.zeros((1050, 1050), "float32")
    z[:105, :] = np.nan
    z[105:200, :] = 26
    z[105, 1] = 29
    codes = np.where(np.isfinite(z), 0, 255).astype("uint8")
    _scene(tmp_path, z, codes)
    src = _write(tmp_path / "labels.csv", [("A", box(0, 0, 1050, 1050), 26)])
    summary = validate_reference(src, tmp_path, 30, False)
    assert summary["height_count"] == 1 and summary["mae_m"] == 0


@pytest.mark.parametrize(
    "mode", ["duplicate", "overlap", "outside", "nan", "bad_crs", "bad_wkt", "empty", "collision"]
)
def test_invalid_reference_is_actionable_and_read_only(tmp_path, mode):
    _scene(tmp_path, np.zeros((10, 10), "float32"), np.zeros((10, 10), "uint8"))
    rows = [("id", box(0, 0, 5, 5), 50)]
    if mode == "duplicate":
        rows.append(("id", box(5, 0, 10, 5), 40))
    elif mode == "overlap":
        rows.append(("second", box(1, 1, 6, 6), 43))
    elif mode == "nan":
        rows = [("id", box(0, 0, 5, 5), float("nan"))]
    elif mode == "outside":
        rows = [("id", box(9, 1, 11, 3), 30)]
    elif mode == "empty":
        rows = []
    path = _write(tmp_path / ("validation.csv" if mode == "collision" else "source.csv"), rows)
    if mode == "bad_crs":
        path.write_text(path.read_text().replace("EPSG:32639", "EPSG:4326"))
    if mode == "bad_wkt":
        path.write_text(path.read_text().replace("POLYGON", "XYZ"))
    before = path.read_bytes()
    with pytest.raises(ProcessingError):
        validate_reference(path, tmp_path, 30, False)
    assert path.read_bytes() == before


def test_dsm_entry_point_reference_cannot_change_predictions(raster, tmp_path):
    """A deliberately wrong label changes only validation, never the fit."""
    from app.processing import process_dsm

    surface = np.full((100, 100), -100.0)
    surface[20:40, 20:40] = -55
    dsm = raster("negative.tif", surface)
    footprint = box(500020, 4099960, 500040, 4099980)
    for tag, reference_height in (("correct", 45), ("wrong", 12)):
        ref = _write(tmp_path / f"{tag}.csv", [("roof", footprint, reference_height)])
        result = process_dsm(dsm, tmp_path / tag, reference_path=ref, reference_complete=True)
        stored = json.loads((tmp_path / tag / "report.json").read_text(encoding="utf-8"))["validation"]
        assert result["validation"] == stored
        assert stored["prediction_count"] == 1
        assert stored["precision"] == (1 if tag == "correct" else 0)
        assert stored["bias_m"] == pytest.approx(45 - reference_height)
    for name in ("ground", "height", "decision", "mask"):
        with (
            rasterio.open(tmp_path / "correct" / f"{name}.tif") as a,
            rasterio.open(tmp_path / "wrong" / f"{name}.tif") as b,
        ):
            np.testing.assert_array_equal(a.read(), b.read())


def test_utm_dimension_roundoff_at_iou_boundary(tmp_path):
    from app.validation import Reference, _detect

    transform = from_origin(500000, 4100000, 0.1, 0.1)
    with VectorBuilder(tmp_path, transform, rasterio.CRS.from_epsg(32639), 30, False) as builder:
        builder.add(Window(0, 0, 2, 1), np.ones((1, 2), bool), np.full((1, 2), 45.0))
        builder.finish(lambda *_: None)
    for width, expected in ((0.1, 1), (0.09999, 0)):
        target = box(500000, 4099999.9, 500000 + width, 4100000)
        scores, _ = _detect(tmp_path, [Reference("id", "", target, 45)], True)
        assert scores["matched_count"] == expected


def test_submillimetre_error_never_rounds_inside_one_metre(tmp_path):
    z = np.full((10, 10), 30.0000001, dtype="float64")
    d = np.ones(z.shape, dtype="uint8")
    d[0] = 3
    _scene(tmp_path, z, d)
    src = _write(tmp_path / "inventory.csv", [("A", box(0, 0, 10, 10), 29)])
    scores = validate_reference(src, tmp_path, 30, False, True)
    assert scores["within_1m_fraction"] == 0
    assert scores["bias_m"] == pytest.approx(1.0000001, abs=1e-12)
    assert scores["partial_coverage_count"] == scores["uncertain_count"] == 1
    assert scores["unsupported_count"] == 0


def test_positive_without_any_ground_support_stays_in_denominator(tmp_path):
    z = np.full((10, 10), np.nan, "float64")
    d = np.full(z.shape, 3, "uint8")
    _scene(tmp_path, z, d)
    src = _write(tmp_path / "inventory.csv", [("A", box(0, 0, 10, 10), 45)])
    scores = validate_reference(src, tmp_path, 30, False, True)
    assert scores["unsupported_positive_count"] == scores["missed_count"] == 1
    assert scores["recall"] == 0 and scores["precision"] is None
    assert scores["height_count"] == 0 and scores["mae_m"] is None
    with (tmp_path / "validation.csv").open(encoding="utf-8-sig") as stream:
        row = next(csv.DictReader(stream))
        assert row["unsupported_px"] == "100" and row["nodata_px"] == "0"


@pytest.mark.parametrize("cancel_at", [1, 24, 44, 54, 70, 98, 100, None])
def test_progress_and_cleanup_on_cancellation(tmp_path, cancel_at):
    class Stop(Exception):
        pass

    _scene(tmp_path, np.full((10, 10), 45.0), np.ones((10, 10), "uint8"))
    src = _write(tmp_path / "inventory.csv", [("A", box(0, 0, 10, 10), 45)])
    progress = []

    def callback(value, message):
        progress.append(value)
        assert message
        if cancel_at is not None and value >= cancel_at:
            raise Stop

    previous = tmp_path / "validation.csv"
    previous.write_text("prior", encoding="utf-8")
    initial = sorted(tmp_path.iterdir())
    if cancel_at:
        with pytest.raises(Stop):
            validate_reference(src, tmp_path, 30, False, progress=callback)
        assert previous.read_text() == "prior"
    else:
        validate_reference(src, tmp_path, 30, False, progress=callback)
        assert progress[-1] == 100
    assert progress[0] == 0 and progress == sorted(progress)
    assert sorted(tmp_path.iterdir()) == initial


def test_disjoint_multipolygon_avoids_spooling_its_bounding_box(tmp_path, monkeypatch):
    from shapely.geometry import MultiPolygon

    from app import validation

    # 2048 x 2048 bounding box, only 8 actual cells.
    z = np.zeros((2048, 2048), "float64")
    z[:2, :2] = z[-2:, -2:] = 40
    _scene(tmp_path, z, (z > 30).astype("uint8"))
    geom = MultiPolygon([box(0, 2046, 2, 2048), box(2046, 0, 2048, 2)])
    src = _write(tmp_path / "reference.csv", [("A", geom, 40)])
    original = validation.np.memmap

    def limited(*args, **kwargs):
        assert kwargs["shape"] <= 8
        return original(*args, **kwargs)

    monkeypatch.setattr(validation.np, "memmap", limited)
    scores = validate_reference(src, tmp_path, 30, False)
    assert scores["height_count"] == 1 and scores["mae_m"] == 0
