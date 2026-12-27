"""Browser regressions against a running offline launcher.

Run with MSU_TEST_URL=http://127.0.0.1:8000 python tests/browser_qa.py.
--baseline records defects on 0.6.0 without requiring new cancellation controls.
--canvas also supports machines without WebGL. No synthetic API responses.
"""

import argparse
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import ZipFile

import numpy as np
import rasterio
import shapefile
from playwright.sync_api import Error, expect, sync_playwright
from rasterio.transform import from_origin


def make_inputs(folder):
    for name, n in (("first", 160), ("second", 240)):
        scene = np.full((n, n), -100, "float32")
        scene[40:80, 40:80] += 45
        with rasterio.open(
            folder / (name + ".tif"),
            "w",
            driver="GTiff",
            width=n,
            height=n,
            count=1,
            crs="EPSG:32639",
            dtype="float32",
            transform=from_origin(500000, 4100000, 0.5, 0.5),
        ) as dst:
            dst.write(scene, 1)
    (folder / "unreadable.tif").write_bytes(b"not a TIFF")
    (folder / "wrong.csv").write_text("not,a,reference\n")
    with shapefile.Writer(str(folder / "first")) as shp:
        shp.field("id", "N")
        shp.poly(
            [[(500025, 4099970), (500025, 4099975), (500030, 4099975), (500030, 4099970), (500025, 4099970)]]
        )
        shp.record(1)
    (folder / "first.prj").write_text(rasterio.CRS.from_epsg(32639).to_wkt())
    with ZipFile(folder / "first.zip", "w") as bundle:
        for ext in ("shp", "shx", "dbf", "prj"):
            bundle.write(folder / ("first." + ext), "first." + ext)


def run_and_wait(page, button="#analyze-button"):
    page.locator(button).click()
    expect(page.locator("#processing-overlay")).to_be_hidden(timeout=90000)


def first_input(page, folder):
    page.locator("#dsm-file").set_input_files(folder / "first.tif")
    expect(page.locator("#viewer-status")).to_contain_text("first.tif", timeout=30000)


def invalid_aoi_replacement(page, folder):
    first_input(page, folder)
    aoi = page.locator("#aoi-files")
    aoi.set_input_files(folder / "first.zip")
    aoi.set_input_files([folder / "first.zip", folder / "first.dbf"])
    expect(page.locator("#error-message")).to_be_visible()
    submitted = []
    page.on("request", lambda req: submitted.append(req.url) if req.url.endswith("/api/jobs") else None)
    run_and_wait(page)
    if submitted:
        report = page.request.get(page.locator("#download-report").evaluate("a => a.href")).json()
        raise AssertionError(
            f"Invalid replacement submitted area {report['aoi']['layer']} with {report['aoi_pixels']} pixels"
        )
    page.locator("#aoi-remove").click()
    run_and_wait(page)
    expect(page.locator("#stat-pixels")).to_have_text("۱٬۶۰۰")


def malformed_tiff_replacement(page, folder):
    first_input(page, folder)
    page.locator("#dsm-file").set_input_files(folder / "unreadable.tif")
    expect(page.locator("#input-preview-status")).to_contain_text("پیش‌نمایش ساخته نشد", timeout=30000)
    assert not page.locator("#map-canvas").is_visible(), (
        "Previous DSM still displayed after malformed replacement"
    )
    assert "first.tif" not in page.locator("#viewer-status").inner_text()
    first_input(page, folder)


def interrupted_staging(page, folder):
    # Drop exactly one browser-to-loopback request. The retry must actually
    # reach the running binary and process the original file.
    page.route("**/api/inputs", lambda r: r.abort("connectionfailed"), times=1)
    page.locator("#dsm-file").set_input_files(folder / "first.tif")
    page.wait_for_function("""() => /fetch|ارتباط|بارگذاری|ارسال مجدد/i.test(
        document.querySelector('#input-preview-status').textContent)""")
    run_and_wait(page)
    assert page.locator("#result-details").is_visible(), "Failed upload promise reused on Analyze"
    expect(page.locator("#stat-pixels")).to_have_text("۱٬۶۰۰")


def refresh_restores_model(page, folder):
    first_input(page, folder)
    page.locator(".advanced > summary").click()
    page.locator("#dsm-unit").select_option("ft")
    page.locator("#ground-profile").select_option("mixed")
    page.locator("#ground-grid").fill("1.25")
    page.locator("#max-object-width").fill("63")
    page.locator("#threshold").fill("10.5")
    run_and_wait(page)
    expect(page.locator("#result-details")).to_be_visible()
    page.reload()
    expect(page.locator("#result-details")).to_be_visible(timeout=30000)
    actual = [
        page.locator("#" + x).input_value()
        for x in ("dsm-unit", "ground-profile", "ground-grid", "max-object-width", "threshold")
    ]
    assert actual == ["ft", "mixed", "1.25", "63", "10.5"], (
        f"Restored controls disagree with report: {actual}"
    )
    assert not page.locator("#dsm-remove").is_visible()


def failed_job_refresh(page, folder):
    first_input(page, folder)
    run_and_wait(page)
    original = page.locator("#download-report").get_attribute("href")
    assert original
    page.locator("#reference-options > summary").click()
    page.locator("#reference-file").set_input_files(folder / "wrong.csv")
    run_and_wait(page)
    expect(page.locator("#error-message")).to_be_visible()
    page.reload()
    expect(page.locator("#processing-overlay")).to_be_hidden(timeout=30000)
    assert page.locator("#result-details").is_visible(), (
        "Failure overwrote the last successful result on refresh"
    )
    assert page.locator("#download-report").get_attribute("href") == original


def missing_preview_recovery(page, folder):
    first_input(page, folder)
    run_and_wait(page)
    page.route("**/files/height.png", lambda r: r.abort("connectionfailed"), times=1)
    page.locator("#threshold").fill("60")
    run_and_wait(page)
    expect(page.locator("#error-message")).to_be_visible()
    expect(page.locator("#stat-pixels")).to_have_text("۰")
    assert not page.locator("#map-canvas").is_visible()
    page.locator('[data-input-layer="dsm"]').click()
    assert page.locator("#map-canvas").is_visible(), (
        "Valid DSM tab remained blank after interrupted output PNG"
    )
    page.locator("#dsm-remove").click()
    assert not page.locator("#map-canvas").is_visible(), (
        "Old output map returned after failure of current preview"
    )
    page.locator("#retry-preview").click()
    expect(page.locator("#map-canvas")).to_be_visible()
    expect(page.locator("#viewer-status")).to_contain_text("۶۰")


def invalid_optional_dem(page, folder):
    first_input(page, folder)
    page.locator("#dem-options > summary").click()
    page.locator("#dem-file").set_input_files(folder / "wrong.csv")
    expect(page.locator("#error-message")).to_be_visible()
    run_and_wait(page)
    assert not page.locator("#result-details").is_visible(), "Invalid DEM silently switched to DSM-only"
    page.locator("#dem-remove").click()
    run_and_wait(page)
    expect(page.locator("#stat-pixels")).to_have_text("۱٬۶۰۰")


def cancel_and_resume(page, folder):
    # Repeated tiles make processing long enough to cancel but the staged file small.
    block = np.full((512, 512), -100, "float32")
    block[100:180, 120:240] += 45
    with rasterio.open(
        folder / "large.tif",
        "w",
        driver="GTiff",
        width=4096,
        height=4096,
        count=1,
        tiled=True,
        blockxsize=512,
        blockysize=512,
        compress="deflate",
        crs="EPSG:32639",
        dtype="float32",
        transform=from_origin(500000, 4100000, 0.5, 0.5),
    ) as raster:
        for _, win in raster.block_windows(1):
            raster.write(block, 1, window=win)
    first_input(page, folder)
    run_and_wait(page)
    previous = page.locator("#download-report").get_attribute("href")
    page.locator("#dsm-file").set_input_files(folder / "large.tif")
    page.locator("#analyze-button").click()
    expect(page.locator("#cancel-job")).to_be_visible(timeout=30000)
    active = page.evaluate("sessionStorage.getItem('msu-job')")
    page.reload()
    expect(page.locator("#cancel-job")).to_be_visible(timeout=30000)
    with page.expect_response(lambda response: response.url.endswith("/cancel")) as reply:
        page.locator("#cancel-job").click()
    assert reply.value.status == 200
    assert reply.value.url.endswith(f"/api/jobs/{active}/cancel")
    expect(page.locator("#processing-overlay")).to_be_hidden(timeout=90000)
    cancelled = page.request.get(reply.value.url.removesuffix("/cancel")).json()
    assert cancelled["status"] == "cancelled"
    assert "result" not in cancelled or not cancelled["result"]
    page.reload()
    expect(page.locator("#result-details")).to_be_visible(timeout=30000)
    expect(page.locator("#processing-overlay")).to_be_hidden(timeout=30000)
    assert page.locator("#download-report").get_attribute("href") == previous
    first_input(page, folder)
    run_and_wait(page)
    assert page.locator("#download-report").get_attribute("href") != previous


def exercise(browser, url, root, case):
    errors = []
    page = browser.new_page(viewport={"width": 1366, "height": 900})
    page.set_default_timeout(15000)

    def offline(route):
        if urlsplit(route.request.url).netloc != urlsplit(url).netloc:
            errors.append("nonlocal request")
            route.abort()
        else:
            route.continue_()

    page.route("**/*", offline)
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    try:
        page.goto(url, timeout=45000)
        expect(page.locator("#hardware-status")).not_to_contain_text("در حال")
        case(page, root)
        assert not errors, errors
    finally:
        page.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", action="store_true")
    parser.add_argument("--canvas", action="store_true")
    opts = parser.parse_args()
    url = os.environ.get("MSU_TEST_URL", "http://127.0.0.1:8000")
    assert urlsplit(url).hostname in {"127.0.0.1", "::1", "localhost"}
    checks = [
        invalid_aoi_replacement,
        malformed_tiff_replacement,
        interrupted_staging,
        refresh_restores_model,
        failed_job_refresh,
        missing_preview_recovery,
        invalid_optional_dem,
    ]
    if not opts.baseline:
        checks.append(cancel_and_resume)
    failures = {}
    with TemporaryDirectory() as tmp, sync_playwright() as p:
        root = Path(tmp)
        make_inputs(root)
        browser = p.chromium.launch(
            executable_path=os.environ.get("CHROMIUM_PATH", "/usr/bin/chromium"),
            headless=True,
            args=["--disable-webgl" if opts.canvas else "--enable-unsafe-swiftshader"],
        )
        for case in checks:
            try:
                exercise(browser, url, root, case)
                print("PASS", case.__name__, flush=True)
            except (AssertionError, Error) as exc:
                failures[case.__name__] = str(exc)[:500]
                print("FAIL", case.__name__, str(exc)[:300], flush=True)
        browser.close()
    print(json.dumps({"tested": len(checks), "failed": failures}, ensure_ascii=False))
    if failures and not opts.baseline:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
