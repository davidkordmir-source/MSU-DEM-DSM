"""AOI record integrity. A malformed component must not change the selected region."""

from zipfile import ZipFile

import pytest
import rasterio
from shapely.geometry import box, shape

from app.aoi import load_aoi
from app.errors import ProcessingError

CRS = rasterio.CRS.from_epsg(32639)


@pytest.mark.parametrize("zipped", [True, False])
def test_deleted_record_with_live_geometry_is_ignored(aoi, tmp_path, zipped):
    first, second = box(0, 0, 5, 5), box(10, 0, 15, 5)
    folder = aoi([first, second])
    dbf = folder / "boundary.dbf"
    data = bytearray(dbf.read_bytes())
    data[int.from_bytes(data[8:10], "little")] = ord("*")
    dbf.write_bytes(data)
    if zipped:
        zipped_folder = tmp_path / "zip"
        zipped_folder.mkdir()
        with ZipFile(zipped_folder / "aoi.zip", "w") as z:
            for path in folder.iterdir():
                z.write(path, "region/" + path.name)
        folder = zipped_folder
    area = load_aoi(folder, CRS)
    assert shape(area.geometry).equals(second)
    assert area.info["feature_count"] == area.info["deleted_count"] == 1
    assert dbf.read_bytes() == data


@pytest.mark.parametrize("case", ["short_shx", "short_dbf", "truncated_shp", "empty_dbf", "count", "index"])
def test_inconsistent_components_never_silently_drop_features(aoi, case):
    folder = aoi([box(0, 0, 5, 5), box(10, 0, 15, 5)])
    dbf = folder / "boundary.dbf"
    shp = folder / "boundary.shp"
    shx = folder / "boundary.shx"
    if case == "short_shx":
        data = bytearray(shx.read_bytes()[:-8])
        data[24:28] = (len(data) // 2).to_bytes(4, "big")
        shx.write_bytes(data)
    elif case == "short_dbf":
        dbf.write_bytes(dbf.read_bytes()[:-20])
    elif case == "empty_dbf":
        dbf.write_bytes(b"")
    elif case == "truncated_shp":
        shp.write_bytes(shp.read_bytes()[:-16])
    elif case == "count":
        data = bytearray(dbf.read_bytes())
        data[4:8] = (1).to_bytes(4, "little")
        dbf.write_bytes(data)
    elif case == "index":
        data = bytearray(shx.read_bytes())
        data[108:112] = data[100:104]
        shx.write_bytes(data)
    with pytest.raises(ProcessingError, match="شیپ‌فایل"):
        load_aoi(folder, CRS)
