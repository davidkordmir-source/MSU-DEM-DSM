# Windows x64 offline package checks

## Building release 0.6.0

Build with Python 3.11 or later, MinGW-w64 and NSIS 3.11. Use a fresh checkout without development files in `app/`. The installer, native launcher resource and Windows uninstall entry read their version from `pyproject.toml`. A fully populated cache allows a disconnected rebuild. Hashes in `packaging/windows-lock.json` pin CPython and every Windows wheel.

```sh
python tools/build_installer.py --cache /path/to/cache --tool-root /path/to/extracted-debian-tools
cd downloads
sha256sum --check MSU-Terrain-Setup-0.6.0-x64.exe.sha256
```

Omit `--tool-root` for system tools. An independent release receipt or a trusted build is needed to authenticate a checksum. The unsigned setup and its adjacent checksum alone cannot establish publisher identity.

## Testing a clean installation

Install in a disposable Windows x64 account. Compare the setup digest with the release checksum and check the 64-bit file version on both executables. Verify the desktop and Start menu shortcuts. In the installation directory run the following commands.

```bat
runtime\python.exe -I -B verify_payload.py
runtime\python.exe -I -B offline_smoke.py
MSU-Terrain.exe --no-browser --port 18361
```

The first command returns a nonzero exit code for missing or altered listed files. It ignores extra files, including application data. For build validation, add `--trusted-manifest` followed by a separate, trusted copy of the build's `MANIFEST.sha256.json`. The second command checks the bundled Python and geospatial libraries on synthetic inputs. The last command launches the desktop backend, allowing the browser test suite to use its local URL without auto-opening Edge or Chrome.

In a separate shell use a development environment with the browser dependency group and Chromium. Set `MSU_TEST_URL=http://127.0.0.1:18361` and `CHROMIUM_PATH` to the local Chromium executable, then run `python tests/browser_smoke.py`. Check a direct native DSM selection and optional coarse DEM selection as well. Confirm that local results and unrecognized user files survive uninstall. Keep original inputs and compare their bytes after processing.

These checks do not establish real-world height accuracy. The independent reference workflow and metric definitions are in [docs/validation.md](../docs/validation.md).

## Release 0.6.0 verification

The unsigned AMD64 setup contains 69,198,861 bytes. Its SHA-256 digest is `8e3271cc692ef08f7853643178ac69edd00fea65090f8dff26c63e2bc2c5aede`. The 0.5.0 setup still matched its original checksum after this build.

- The build used MinGW-w64 GCC 14.2 and NSIS 3.11. The setup and native launcher are PE32+ AMD64 executables with version 0.6.0.
- The 4,995 runtime files match the contents of the separately hash-checked CPython 3.12.10 package and 25 locked wheels. The app, static assets, documentation, launcher and utilities bring the total to 5,029 entries in the SHA-256 manifest.
- A silent per-user installation under Wine 10 produced the matching 5,029 files, the manifest and the uninstaller. All installed files matched the staged payload and the application sources matched the build checkout. The desktop, Start menu and uninstall shortcuts were present.
- Running `verify_payload.py` with the installed Windows Python and the trusted staging manifest found zero mismatches. The installed `offline_smoke.py` passed, including the 0.5 m DSM with a biased 30 m DEM, strict threshold, uncertainty, CSV reference, AOI, vector and GeoTIFF outputs, offline CRS conversion and blocking of external Python connections.
- The installed native launcher ran with `--no-browser`. Headless Linux Chromium connected to the Windows backend on loopback. The browser suite passed with no page errors or observed external requests. It covered DSM-only and assisted workflows, datum confirmation, four viewport widths, linked comparison, review overlays and downloaded diagnostic and validation files.
- Both native Windows raster dialogs selected generated inputs. At a strict 30 m threshold, a 90 × 90 pixel roof at −55 m over −100 m ground returned 8,100 selected 0.5 m pixels at 45 m. The test checked one synthetic reference polygon in the downloaded CSV workflow, and verified that both input files were byte-identical afterward.
- The same extraction passed on a 360 × 360 pixel AOI of a sparse 262,144 × 131,072 BigTIFF, with a 30 m DEM. The 128 GiB logical file occupied 13,635,584 bytes. This tests direct input, bounded preview and AOI handling only. Full-raster throughput at 128 GiB was not measured.
- The app exited cleanly through its local exit endpoint. Uninstall removed the application and shortcut while preserving the existing test reports and an unrelated test file.

Testing used Debian 13, Wine 10, a virtual display and the Microsoft Windows SDK 10.0.22621.2428 x64 Universal C Runtime in the test prefix. Wine's built-in runtime lacks `crealf`. Neither Wine nor the test-only SDK runtime ships with the app. Actual Windows 10/11 hardware, native Edge or Chrome app-window launch, SmartScreen and hardware GPU acceleration remain unverified.

## Historical validation of installer 0.4.0

Target: Windows 10/11 x64. Official CPython 3.12.10, GDAL/PROJ/GEOS, SQLite and 24 locked wheels are included; there are no runtime downloads.

- 53 unit/API tests passed. New coverage includes attributed shapefiles, merging across raster/tile boundaries, holes, diagonal separation, empty vector layers, geographic null areas, splitting at the shapefile component-size limit, input previews, overviews, sampled large-grid previews and single-upload reuse.
- Strict threshold tests select 31, 50, 200, 1,000 and 10,000 m above ground for a 30 m threshold and exclude exactly 30 m. There is no upper extraction threshold. A further cross-tile connectivity check passed on 30 generated scenes.
- Ruff checks, formatting checks and git whitespace checks passed.
- All 3,488 files in the installed payload were compared with the SHA-256 manifest. Installed source, frontend, README and offline self-check were compared with this checkout. Upstream runtime/wheel hashes are locked in packaging/windows-lock.json.
- The actual Windows runtime passed offline_smoke.py under Wine 10: negative sea-level elevations, 10 m / 0.5 m grids, shapefile AOI, attributed shapefile output, input preview, GeoTIFF values, offline CRS conversion and external Python socket blocking.
- The complete browser suite passed against both Linux and the installed Windows backend: independent DEM/DSM previews before extraction, map controls, validation, sample processing, real upload, attributed SHP/DBF download, AOI ZIP/components, cropped output values, ZIP64 downloads, refresh and four viewport widths. External browser requests were blocked and none were attempted.
- Large-raster checks use sparse fixtures with 128 GiB logical size and a 262,144 × 131,072-pixel grid. They validate size handling, direct native selection, bounded preview sampling and AOI extraction; they do not measure processing 100 GB of actual raster samples across a full image.
- The final installed build passed the Win32 file/folder-dialog flow with two such 128 GiB fixtures: each input preview appeared before extraction, a 2 × 2 AOI produced one attributed polygon with H_MAX_M=50, the ZIP64 download contained SHP/DBF and the app exited through its UI. Original input files were preserved.
- Polygonization uses 256-pixel tiles and disk-backed connectivity, then merges each connected feature. Geometry complexity still affects disk and memory consumption; a single exceptionally complex geometry is subject to Shapefile's format limit. Output layers roll over before a component reaches 2 GB.
- Windows validation is through Linux/Wine and headless Chromium. A physical Windows machine, Edge/Chrome app-window integration on Windows and physical GPU throughput have not been tested. Wine and the test-only Microsoft SDK/UCRT are not included in the installer.

The installer is unsigned. Download tag: v0.4.0-desktop. Older releases remain available through their version tags.

```text
47,830,140 bytes
17ad3d239db8be3772aa2bc8bd6e9151a2093f63bc38190d8074d9ce08ed4bfe  MSU-Terrain-Setup-0.4.0-x64.exe
```
