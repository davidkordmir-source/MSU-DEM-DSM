"""Regression scenes for local-height selection, uncertainty and a stale DEM."""

import hashlib

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

from app.errors import ProcessingError
from app.processing import process_dsm

NATIVE = from_origin(500000, 4100000, 0.5, 0.5)
COARSE = from_origin(500000, 4100000, 30, 30)


def read(output, name):
    with rasterio.open(output / (name + ".tif")) as src:
        return src.read(1)


def scene(raster, values=None):
    if values is None:
        values = np.full((480, 480), -100.0)
        for col, h in [(40, 45), (120, 30), (200, 29), (280, 31), (360, 20)]:
            values[200:240, col : col + 40] += h
    return raster("dsm.tif", values, transform=NATIVE)


def anchor(raster, z):
    return raster("dem.tif", np.broadcast_to(z, (8, 8)), transform=COARSE)


def run(dsm, dem, folder, **kwargs):
    return process_dsm(dsm, folder, dem_path=dem, datum_confirmed=True, **kwargs)


def test_unequal_grids_and_strict_boundary(raster, tmp_path):
    dsm, dem = scene(raster), anchor(raster, -94.0)

    def checksums():
        return [hashlib.sha256(path.read_bytes()).hexdigest() for path in (dem, dsm)]

    before = checksums()
    out = tmp_path / "strict"
    report = run(dsm, dem, out)
    check = report["ground_estimation"]["anchor"]
    assert check["spacing_ratio"] == [60, 60] and check["bias_m"] == 6
    assert check["coverage_percent"] == 100 and 9 <= check["samples"] <= 64
    assert check["status"] == "active" and check["scatter_m"] == 0
    points = (220, [60, 140, 220, 300, 380])
    np.testing.assert_allclose(read(out, "height")[points], [45, 30, 29, 31, 20])
    np.testing.assert_array_equal(read(out, "mask")[points], [1, 0, 0, 1, 0])
    np.testing.assert_array_equal(read(out, "decision")[points], [1, 2, 2, 2, 0])
    for name in ("decision", "provenance", "uncertainty", "height", "mask", "extracted"):
        with rasterio.open(out / f"{name}.tif") as src:
            assert src.shape == (480, 480) and src.transform == NATIVE
    assert report["decision"]["confirmed_pixels"] == 1600
    assert report["decision"]["uncertain_selected_pixels"] == 1600
    assert report["decision"]["uncertain_pixels"] == 4800
    assert report["selected_pixels"] == 3200
    assert run(dsm, dem, tmp_path / "equal", inclusive=True)["selected_pixels"] == 4800
    assert checksums() == before


def test_anchor_rescues_overwide_unresolved_roof_for_review(raster, tmp_path):
    values = np.full((720, 720), -100.0)
    values[260:460, 260:460] = -55
    dsm = scene(raster, values)
    dem = raster("anchor.tif", np.full((12, 12), -96.0), transform=COARSE)
    out = tmp_path / "assist"
    process_dsm(dsm, tmp_path / "single", max_object_width=40)
    assert read(tmp_path / "single", "decision")[360, 360] == 3
    report = run(dsm, dem, out, max_object_width=40)
    assert report["ground_estimation"]["anchor"]["used_cells"] > 0
    assert read(out, "provenance")[360, 360] == 5
    assert read(out, "height")[360, 360] == 45
    assert read(out, "decision")[360, 360] == 2
    assert read(out, "mask")[360, 360] == 1
    assert report["decision"]["confirmed_pixels"] == 0


@pytest.mark.parametrize("z", [-70, np.tile([-110.0, -90.0], (8, 4))])
def test_reject_excessive_bias_or_unstable_dem(raster, tmp_path, z):
    dsm, dem = scene(raster), anchor(raster, z)
    report = run(dsm, dem, tmp_path / "out")
    assert report["ground_estimation"]["anchor"]["status"] == "rejected"
    assert report["selected_pixels"] == 3200
    assert not np.any(read(tmp_path / "out", "provenance") == 5)


def test_coverage_holes_and_lateral_offset(raster, tmp_path):
    dsm = scene(raster)
    # Shift by half a coarse pixel and include a missing source cell.
    grid = np.full((8, 8), -100.0)
    grid[1, 1] = -9999
    dem = raster("dem.tif", grid, transform=from_origin(500015, 4100000, 30, 30))
    report = run(dsm, dem, tmp_path / "out")
    assert 90 < report["ground_estimation"]["anchor"]["coverage_percent"] < 94
    assert report["selected_pixels"] == 3200
    far = raster("far.tif", grid, transform=from_origin(520000, 4100000, 30, 30))
    with pytest.raises(ProcessingError, match="مشترک"):
        run(dsm, far, tmp_path / "far")


def test_disagreement_requires_review_but_keeps_local_fit(raster, tmp_path):
    grid = np.full((8, 8), -100.0)
    grid[3:5, 0:2] = -87
    report = run(scene(raster), anchor(raster, grid), tmp_path / "out")
    assert report["ground_estimation"]["anchor"]["conflict_cells"] > 0
    assert read(tmp_path / "out", "decision")[220, 60] == 2
    assert read(tmp_path / "out", "provenance")[220, 60] == 6
    assert read(tmp_path / "out", "height")[220, 60] == 45


def test_explicit_datum_units_and_missing_control(raster, tmp_path):
    dsm, dem = scene(raster), anchor(raster, -100.0)
    with pytest.raises(ProcessingError, match="مبنای"):
        process_dsm(dsm, tmp_path / "skip", dem_path=dem)
    with rasterio.open(dsm, "r+") as src:
        src.update_tags(VERTICAL_DATUM="EGM96")
    with rasterio.open(dem, "r+") as src:
        src.update_tags(VERTICAL_DATUM="ellipsoid")
    with pytest.raises(ProcessingError, match="مبنای"):
        run(dsm, dem, tmp_path / "bad")
    with rasterio.open(dem, "r+") as src:
        src.update_tags(VERTICAL_DATUM="EGM96")
        src.set_band_unit(1, "ft")
    with pytest.raises(ProcessingError, match="واحد"):
        run(dsm, dem, tmp_path / "unit")
    tiny = raster("tiny.tif", np.full((2, 2), -100), transform=COARSE)
    result = run(dsm, tiny, tmp_path / "few")
    assert result["ground_estimation"]["anchor"]["status"] == "rejected"
    assert result["ground_estimation"]["anchor"]["bias_m"] is None


def test_broad_and_edge_roofs_retain_native_pixels(raster, tmp_path):
    for name, (a, b) in (("wide", (120, 600)), ("corner", (0, 265))):
        values = np.full((720, 720), -100.0)
        values[a:b, a:b] = -55.0
        dsm = scene(raster, values)
        report = process_dsm(dsm, tmp_path / name)
        assert report["selected_pixels"] == (b - a) ** 2
        if name == "corner":
            assert report["decision"]["uncertain_selected_pixels"] > 0
        assert report["min_height_m"] == 45


def test_unobservable_and_nodata_are_distinct(raster, tmp_path):
    z = np.full((80, 80), -55.0)
    z[:4] = -9999
    report = process_dsm(scene(raster, z), tmp_path / "out")
    d = read(tmp_path / "out", "decision")
    assert np.all(d[:4] == 255) and np.all(d[4:] == 3)
    assert report["decision"]["below_pixels"] == 0
    assert report["validation"] is None


def test_one_cell_offset_on_curved_ground_is_rejected(raster, tmp_path):
    y, x = np.indices((720, 720))
    dsm = scene(raster, -100 + 5 * np.sin((x + 0.5) / 60) + 0.005 * y)
    # Intentionally displace the continuous relief pattern by one 30 m column.
    yy, xx = np.indices((12, 12))
    old = -100 + 5 * np.sin(xx - 0.5) + 0.005 * (60 * yy + 29.5)
    dem = raster("shifted.tif", old, transform=COARSE)
    check = run(dsm, dem, tmp_path / "assisted")["ground_estimation"]["anchor"]
    assert check["status"] == "rejected"
    assert any(lag["suspect"] and lag["col"] == 1 for lag in check["registration_diagnostics"])


def test_thin_feature_and_false_low_spike(raster, tmp_path):
    values = np.full((380, 380), -100.0)
    values[75:130, 61] = -69.5
    values[110, 112] = -400.0
    values[100, 123] = -55
    out = tmp_path / "out"
    report = process_dsm(scene(raster, values), out)
    assert report["selected_pixels"] == 56
    assert read(out, "decision")[110, 61] == 2
    assert read(out, "mask")[100, 123] == 1
    assert read(out, "height")[110, 112] < -100


def test_different_crs_anchor_and_feet(raster, tmp_path):
    from rasterio.transform import from_bounds
    from rasterio.warp import transform_bounds

    dsm = scene(raster)
    bounds = transform_bounds("EPSG:32639", "EPSG:4326", 500000, 4099760, 500240, 4100000)
    dem = raster(
        "feet.tif", np.full((8, 8), -97 / 0.3048), crs="EPSG:4326", transform=from_bounds(*bounds, 8, 8)
    )
    with rasterio.open(dem, "r+") as src:
        src.set_band_unit(1, "ft")
    result = run(dsm, dem, tmp_path / "feet", dem_unit="ft")
    assert result["ground_estimation"]["anchor"]["bias_m"] == pytest.approx(3, abs=0.01)
    assert result["selected_pixels"] == 3200
