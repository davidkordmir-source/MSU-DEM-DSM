"""Portable checks for the Windows picker process boundary."""

import subprocess

import pytest

from app import desktop


def test_picker_cancel_then_retry_keeps_full_unicode_path(tmp_path, monkeypatch):
    executable = tmp_path / "runtime" / "pythonw.exe"
    monkeypatch.setattr(desktop.sys, "executable", str(executable))
    folder = tmp_path / "آزمون & نمونه" / ("پوشهٔ فارسی" * 8)
    raster = folder / "مدل سطح نیم متر.tif"
    answers = iter([b"", str(folder).encode(), str(raster).encode()])
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert kwargs["check"]
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stdout"] == subprocess.PIPE
        return subprocess.CompletedProcess(command, 0, next(answers))

    monkeypatch.setattr(desktop.subprocess, "run", run)
    assert desktop._request("folder", "ذخیره") is None
    assert desktop._request("folder", "ذخیره") == folder
    assert desktop._request("raster", "انتخاب سطح") == raster
    assert calls[-1] == [
        str(executable.with_name("python.exe")),
        "-I",
        "-B",
        desktop.__file__,
        "raster",
        "انتخاب سطح",
    ]


@pytest.mark.parametrize(
    "failure",
    [
        subprocess.CalledProcessError(1, "dialog"),
        OSError("dialog unavailable"),
        b"relative.tif",
        b"/invalid\x00.tif",
        b"\xff",
    ],
)
def test_dialog_failure_is_actionable_and_allows_retry(tmp_path, monkeypatch, failure):
    answers = iter([failure, str(tmp_path).encode()])

    def run(command, **kwargs):
        answer = next(answers)
        if isinstance(answer, BaseException):
            raise answer
        return subprocess.CompletedProcess(command, 0, answer)

    monkeypatch.setattr(desktop.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="دوباره تلاش"):
        desktop._request("folder", "ذخیره")
    assert desktop._request("folder", "ذخیره") == tmp_path
