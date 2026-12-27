"""Focused regressions reproduced on the tagged 0.6.0 implementation."""

import threading
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import rasterio
from fastapi.testclient import TestClient
from PIL import Image
from rasterio.transform import from_origin

from app import ground, main
from app.processing import ProcessingError, process_dsm, process_rasters

GRID = from_origin(500000, 4100000, 0.5, 0.5)


@pytest.mark.parametrize(
    "z,rise,inclusive,scale,count",
    [
        (-100.3, 30, False, 1, 0),
        (-100.1, 30, True, 1, 1024),
        (-1003, 300, False, 0.1, 0),
        (-100, 30.0000003, False, 1, 1024),
        (-100, 29.9999997, True, 1, 0),
    ],
)
def test_fractional_ground_mask_survives_reopen(raster, tmp_path, z, rise, inclusive, scale, count):
    a = np.full((128, 128), z, dtype="float64")
    a[32:64, 32:64] += rise
    result = tmp_path / "result"
    report = process_dsm(raster("scene.tif", a, transform=GRID, scale=scale), result, inclusive=inclusive)
    assert report["selected_pixels"] == count
    with rasterio.open(result / "height.tif") as src, rasterio.open(result / "mask.tif") as mask:
        z = src.read(1)
        expected = (z >= 30) if inclusive else (z > 30)
        np.testing.assert_array_equal(mask.read(1), expected)
        assert src.transform == GRID


@pytest.mark.parametrize("invalid", [np.nan, np.inf, -np.inf])
def test_isolated_undeclared_nan_inf_does_not_erase_valid_neighbours(raster, tmp_path, invalid):
    a = np.full((128, 128), -100.0)
    a[32:64, 32:64] = -55
    a[40, 40] = invalid
    out = tmp_path / "out"
    r = process_dsm(raster("s.tif", a, transform=GRID, nodata=None), out)
    assert (r["invalid_pixels"], r["selected_pixels"]) == (1, 1023)
    assert r["ground_estimation"]["nonfinite_average_fallback_cells"] == 1
    with rasterio.open(out / "decision.tif") as src:
        codes = src.read(1)
        assert codes[40, 40] == 255 and codes[40, 41] == 2


def test_flat_unobservable_crop_does_not_calibrate_its_own_bias(raster, tmp_path):
    dsm = raster("s.tif", np.full((240, 240), -100.0), transform=GRID)
    dem = raster("d.tif", np.full((4, 4), -96.0), transform=from_origin(500000, 4100000, 30, 30))
    r = process_dsm(dsm, tmp_path / "out", dem_path=dem, datum_confirmed=True)
    assert r["ground_estimation"]["anchor"]["status"] == "rejected"
    assert r["decision"]["unsupported_pixels"] == 240 * 240


def test_direct_datum_conflict_stops_legacy_subtraction(raster, tmp_path):
    dem, dsm = raster("d.tif", [[-100]]), raster("s.tif", [[-55]])
    for path, datum in ((dem, "EGM96"), (dsm, "ellipsoid")):
        with rasterio.open(path, "r+") as src:
            src.update_tags(VERTICAL_DATUM=datum)
    with pytest.raises(ProcessingError, match="مبنای"):
        process_rasters(dem, dsm, tmp_path / "out")


def test_negative_scale_has_consistent_surface_colors(raster, tmp_path):
    a = np.zeros((32, 32))
    a[:, 16:] = 45
    p = raster("scene.tif", a, scale=-1, offset=-55)
    process_dsm(p, tmp_path / "out")
    with Image.open(tmp_path / "out/surface.png") as image:
        assert image.getpixel((1, 1))[0] > image.getpixel((22, 1))[0]


def test_source_collision_blocked_without_opening_writers(raster, tmp_path, monkeypatch):
    # Never write over an input, even if a future regression removes the guard.
    dem, dsm = raster("d.tif", [[-100]]), raster("height.tif", [[-55]])
    original = rasterio.open

    def read_only(name, mode="r", **kwargs):
        assert "w" not in mode, "writer attempted in input directory"
        return original(name, mode, **kwargs)

    monkeypatch.setattr(rasterio, "open", read_only)
    with pytest.raises(ProcessingError, match="جدا"):
        process_rasters(dem, dsm, tmp_path)


def test_low_disk_and_low_ram_fail_before_tile_submission(raster, tmp_path, monkeypatch):
    src = raster("s.tif", np.full((1200, 1200), 40.0))
    with monkeypatch.context() as m:
        m.setattr(ground.shutil, "disk_usage", lambda _: SimpleNamespace(free=32 * 1024**2 + 10 * 1200**2))
        with pytest.raises(ProcessingError, match="دیسک"):
            ground.build_ground(src, tmp_path / "lowdisk", grid_size=1, max_width=100)
    budget = {**ground.resource_budget(), "memory_mb": 192, "cpu_threads": 1}
    monkeypatch.setattr(ground, "resource_budget", lambda: budget)
    with pytest.raises(ProcessingError, match="حافظه"):
        ground.build_ground(src, tmp_path / "lowmemory", grid_size=1, max_width=100)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DATA", tmp_path / "jobs")
    monkeypatch.setattr(main, "jobs", {})
    with TestClient(main.app) as c:
        yield c


def wait(c, j):
    for _ in range(600):
        state = c.get(f"/api/jobs/{j}").json()
        if state["status"] in ("complete", "cancelled", "error"):
            return state
        time.sleep(0.05)
    pytest.fail("Job timeout")


def test_queued_and_running_cancel_no_partial_results_or_input_loss(client, raster, monkeypatch, tmp_path):
    source = raster("source.tif", np.full((32, 32), -100.0))
    before = source.read_bytes()
    start, release = threading.Event(), threading.Event()
    outputs = tmp_path / "results"
    outputs.mkdir()
    (outputs / "keep.txt").write_text("intact")

    def hold(path, out, progress, **options):
        (out / "height.tif").write_bytes(b"partial")
        start.set()
        assert release.wait(10)
        progress(10, "checkpoint")
        pytest.fail("Cancellation should propagate through progress")

    monkeypatch.setattr(main.app.state, "desktop_session", "test", raising=False)
    monkeypatch.setattr(main.app.state, "output_folders", {"result": outputs}, raising=False)
    headers = {"X-MSU-Session": "test"}
    staged = client.post("/api/inputs", files={"file": ("ص" * 182 + ".tif", before)})
    assert staged.status_code == 201
    token = staged.json()["token"]
    with monkeypatch.context() as m:
        m.setattr(main, "process_dsm", hold)
        first = client.post(
            "/api/jobs", headers=headers, data={"dsm_token": token, "output_token": "result"}
        ).json()["id"]
        try:
            assert start.wait(5)
            second = client.post("/api/jobs", files={"dsm": ("test.tif", before)}).json()["id"]
            assert client.post(f"/api/jobs/{second}/cancel").json()["status"] == "cancelled"
            assert not (main.DATA / second / "dsm.tif").exists()
            assert client.post(f"/api/jobs/{first}/cancel").json()["status"] == "cancelling"
        finally:
            release.set()
        assert wait(client, first)["status"] == "cancelled"
        assert client.get(f"/api/jobs/{first}/files/results.zip").status_code == 404
    assert list(outputs.iterdir()) == [outputs / "keep.txt"]
    assert source.read_bytes() == before
    retry = client.post("/api/jobs", data={"dsm_token": token}).json()["id"]
    result = wait(client, retry)
    assert result["result"]["inputs"]["dsm"]["filename"] == "ص" * 182 + ".tif"
    assert "input_paths" not in result
    assert client.post(f"/api/jobs/{retry}/cancel").status_code == 409


@pytest.mark.parametrize("part", ["features_001.shx", "decision.tif", "ground_error.tif"])
def test_partial_zip_rejected_before_streaming(client, part):
    j = client.post("/api/demo").json()["id"]
    job = wait(client, j)
    (Path(job["output_directory"]) / part).unlink()
    assert client.get(f"/api/jobs/{j}/files/results.zip").status_code == 404


def test_history_write_failure_keeps_finished_data(client, monkeypatch, tmp_path):
    original = Path.write_text

    def write(p, *a, **kwargs):
        if p.name in {"job.json", "job.tmp"}:
            raise OSError("simulated full history drive")
        return original(p, *a, **kwargs)

    monkeypatch.setattr(Path, "write_text", write)
    destination = tmp_path / "permanent"
    destination.mkdir()
    j, d = main._reserve()
    main._run(j, d, {"threshold": 30}, demo=True, destination=destination)
    job = wait(client, j)
    assert job["status"] == "complete" and "ذخیره نشد" in job["message"]
    assert (destination / ("MSU-" + j) / "report.json").is_file()
    assert client.get(f"/api/jobs/{j}/files/results.zip").status_code == 200


def test_offline_policy_allows_bound_local_origin_only(client, monkeypatch):
    monkeypatch.setattr(main.app.state, "offline_authorities", {"127.0.0.1:8080"}, raising=False)
    valid = {"host": "127.0.0.1:8080", "origin": "http://127.0.0.1:8080"}
    assert client.get("/api/health", headers=valid).status_code == 200
    assert client.get("/api/health", headers={**valid, "origin": "http://127.0.0.1:8081"}).status_code == 403
    assert client.get("/api/health", headers={"host": "localhost:9090"}).status_code == 403


def test_staging_reports_low_disk_and_allows_retry(client, raster, monkeypatch):
    source = raster("height.tif", [[10.0]])
    files = {"file": ("file.tif", source.read_bytes())}
    with monkeypatch.context() as m:
        m.setattr(main.shutil, "disk_usage", lambda _: SimpleNamespace(free=12))
        assert client.post("/api/inputs", files=files).status_code == 507
    assert not list((main.DATA / "inputs").iterdir())
    assert client.post("/api/inputs", files=files).status_code == 201
