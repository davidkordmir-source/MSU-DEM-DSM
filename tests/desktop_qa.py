"""Exercise a running, isolated MSU desktop backend with public/synthetic data only.

Run with a local port, e.g. python tests/desktop_qa.py 18601 --baseline.
Optional --neon takes the public NEON HARV_dsmCrop.tif for a read-only crop.
"""

import argparse
import hashlib
import io
import json
import time
from pathlib import Path
from zipfile import ZipFile

import httpx
import numpy as np
import rasterio
import shapefile
from rasterio.transform import from_origin
from rasterio.windows import Window

GRID = from_origin(500000, 4100000, 0.5, 0.5)


def tiff(z, grid=GRID, crs="EPSG:32639", unit="m", scale=1, nodata=None):
    with rasterio.MemoryFile() as mem:
        with mem.open(
            driver="GTiff",
            width=z.shape[-1],
            height=z.shape[-2],
            count=1 if z.ndim == 2 else z.shape[0],
            dtype=z.dtype,
            crs=crs,
            transform=grid,
            nodata=nodata,
            compress="deflate",
        ) as dst:
            dst.write(z[None] if z.ndim == 2 else z)
            dst.set_band_unit(1, unit)
            dst.scales = (scale,) * dst.count
        return mem.read()


def roof(z=-100.0, height=45.0, n=128):
    a = np.full((n, n), z, "float64")
    a[32:64, 32:64] += height
    return a


def wait(client, job):
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        response = client.get(f"/api/jobs/{job}").raise_for_status().json()
        if response["status"] in ("error", "complete", "cancelled"):
            return response
        time.sleep(0.1)
    raise TimeoutError("Processing did not finish in three minutes")


def submit(client, data, name="آزمون.tif", extra=None, **options):
    files = {"dsm": (name, data), **(extra or {})}
    response = client.post("/api/jobs", data=options, files=files)
    if response.status_code != 202:
        return {"status": "rejected", "http": response.status_code}
    return wait(client, response.json()["id"])


def reopen(client, job, transform=GRID):
    data = client.get(f"/api/jobs/{job['id']}/files/results.zip").raise_for_status().content
    with ZipFile(io.BytesIO(data)) as archive:
        assert archive.testzip() is None
        r = json.loads(archive.read("report.json"))
        assert r == job["result"]
        arrays = {}
        for name in ("mask", "height", "decision", "provenance", "uncertainty", "extracted"):
            with rasterio.MemoryFile(archive.read(name + ".tif")) as mem, mem.open() as src:
                assert src.transform == transform and src.crs == rasterio.CRS.from_string(r["grid"]["crs"])
                assert src.shape == (r["grid"]["height"], r["grid"]["width"])
                arrays[name] = src.read(1)
        selected = arrays["mask"] == 1
        assert np.sum(selected) == r["selected_pixels"]
        assert np.array_equal(np.isfinite(arrays["extracted"]), selected)
        np.testing.assert_array_equal(arrays["height"][selected], arrays["extracted"][selected])
        pixels = 0
        for shp in (n for n in archive.namelist() if n.endswith(".shp")):
            with shapefile.Reader(
                **{ext: io.BytesIO(archive.read(shp[:-3] + ext)) for ext in ("shp", "dbf", "shx")}
            ) as reader:
                pixels += sum(rec["PIXELS"] for rec in reader.iterRecords())
                assert sum(1 for _ in reader.iterShapes()) == len(reader)
        assert pixels == r["selected_pixels"]
        if r["validation"]:
            assert len(archive.read("validation.csv").decode("utf-8-sig").splitlines()) >= 2
        return arrays


def run(client, neon, baseline):
    tests = {}

    def check(case, observed, expected):
        tests[case] = observed == expected
        print(
            json.dumps(
                {"case": case, "observed": observed, "expected": expected, "ok": tests[case]},
                ensure_ascii=False,
            ),
            flush=True,
        )

    client.get("/").raise_for_status()
    check("health", client.get("/api/health").json()["status"], "ok")
    check("picker_without_desktop_session", client.post("/api/desktop/pick-raster").status_code, 403)
    for name, data, options in (
        ("truncated", tiff(roof())[:100], {}),
        ("missing_crs", tiff(roof(), crs=None), {}),
        ("conflicting_unit", tiff(roof(), unit="ft"), {}),
        ("multiband", tiff(np.stack([roof(), roof()])), {}),
        ("all_nodata", tiff(np.full((128, 128), -9999.0), nodata=-9999), {}),
        (
            "malformed_reference",
            tiff(roof()),
            {"extra": {"reference": ("r.csv", b"id,wkt,height_m,crs\nx,point,45,EPSG:32639")}},
        ),
    ):
        check(name, submit(client, data, **options)["status"], "error")
    check("empty_upload", submit(client, b"").get("http"), 422)
    check("bad_extension", submit(client, b"bad", name="a.txt").get("http"), 422)
    check("negative_threshold", submit(client, tiff(roof()), threshold=-1).get("http"), 422)
    check(
        "long_unicode_filename", submit(client, tiff(roof()), name="گ" * 182 + ".tif")["status"], "complete"
    )
    for name, z, inclusive, scale, expected in (
        ("strict_at_30", roof(-100.3, 30), False, 1, 0),
        ("inclusive_at_30", roof(-100.1, 30), True, 1, 1024),
        ("scaled_int_at_30", roof(-1003, 300).astype("int16"), False, 0.1, 0),
        ("real_above_30", roof(-100, 30.0000003), False, 1, 1024),
    ):
        job = submit(client, tiff(z, scale=scale), inclusive=inclusive)
        a = reopen(client, job)
        check(name, job["result"]["selected_pixels"], expected)
        if name == "real_above_30":
            check("height_mask_consistent", int(np.count_nonzero(a["height"] > 30)), expected)
    for v in (np.nan, np.inf, -np.inf, -9999.0):
        z = roof()
        z[40, 40] = v
        job = submit(client, tiff(z, nodata=-9999 if v == -9999 else None))
        check(
            f"single_invalid_{v}",
            [job["result"][k] for k in ("invalid_pixels", "selected_pixels")],
            [1, 1023],
        )
    reference = b'id,wkt,height_m,crs\nA,"POLYGON ((500016 4099968,500032 4099968,500032 4099984,500016 4099984,500016 4099968))",45,EPSG:32639\n'
    dem = tiff(np.full((8, 8), -94.0), from_origin(500000, 4100000, 30, 30))
    job = submit(
        client,
        tiff(roof(n=480)),
        extra={"dem": ("زمین.tif", dem), "reference": ("مرجع.csv", reference)},
        datum_confirmed=True,
    )
    a = reopen(client, job)
    check(
        "minus_55_over_minus_100",
        [float(a["height"][45, 45]), int(a["mask"][45, 45]), job["result"]["selected_pixels"]],
        [45, 1, 1024],
    )
    check("coarse_anchor_bias", job["result"]["ground_estimation"]["anchor"]["bias_m"], 6)
    check("partial_labels_precision_unknown", job["result"]["validation"]["precision"], None)
    if neon:
        digest = hashlib.sha256(neon.read_bytes()).digest()
        with rasterio.open(neon) as src:
            window = Window(200, 200, 768, 768)
            grid = src.window_transform(window)
            crop = tiff(src.read(1, window=window), grid, src.crs, nodata=src.nodata)
        job = submit(client, crop, name="HARV.tif")
        a = reopen(client, job, grid)
        check("NEON_HARV_768_unchanged", hashlib.sha256(neon.read_bytes()).digest() == digest, True)
        check("NEON_HARV_768_mask_height", int(np.sum(a["height"] > 30)), job["result"]["selected_pixels"])
    staged = client.post("/api/inputs", files={"file": ("زمین.tif", tiff(roof(n=2048)))})
    token = staged.raise_for_status().json()["token"]
    params = {"dsm_token": token, "ground_grid": 1, "max_object_width": 60}
    job_id = client.post("/api/jobs", data=params).raise_for_status().json()["id"]
    for _ in range(100):
        if client.get(f"/api/jobs/{job_id}").json()["status"] == "processing":
            break
        time.sleep(0.02)
    response = client.post(f"/api/jobs/{job_id}/cancel")
    status = wait(client, job_id)["status"]
    check("cancel_processing", [response.status_code, status], [200, "cancelled"])
    if status == "cancelled":
        check("cancelled_zip", client.get(f"/api/jobs/{job_id}/files/results.zip").status_code, 404)
        retry = wait(
            client,
            client.post("/api/jobs", data={**params, "ground_grid": 2}).raise_for_status().json()["id"],
        )
        check("retry_same_input", retry["result"]["selected_pixels"], 1024)
    print("passed", sum(tests.values()), "of", len(tests))
    if not baseline and not all(tests.values()):
        raise AssertionError([name for name, ok in tests.items() if not ok])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("port", type=int)
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--neon", type=Path)
    args = parser.parse_args()
    with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", trust_env=False, timeout=180) as client:
        run(client, args.neon, args.baseline)
