"""Native Windows pickers. Keep shell extensions and dialog failures outside the GIS process."""

import os
import subprocess
import sys
from pathlib import Path

_PICK_FAILED = (
    "ویندوز نتوانست مسیر را انتخاب کند. اگر مسیر طولانی است، پوشه‌ای با مسیر کوتاه‌تر "
    "انتخاب کنید و دوباره تلاش کنید."
)


def _request(kind: str, title: str) -> Path | None:
    # pythonw.exe need not have usable standard streams. Run the sibling
    # console interpreter without a console, with a separate pipe for the result.
    python = Path(sys.executable)
    if python.name.lower() == "pythonw.exe":
        python = python.with_name("python.exe")
    try:
        result = subprocess.run(
            [str(python), "-I", "-B", __file__, kind, title],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            check=True,
        )
        if not result.stdout:  # The user cancelled the dialog.
            return None
        value = result.stdout.decode("utf-8")
        if "\0" in value or not Path(value).is_absolute():
            raise ValueError("Invalid native selection")
        return Path(value)
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise RuntimeError(_PICK_FAILED) from exc


def pick_raster(title: str) -> Path | None:
    if os.name != "nt":
        raise RuntimeError("انتخاب مستقیم فایل فقط در نسخهٔ ویندوز در دسترس است.")
    return _request("raster", title)


def pick_output_directory() -> Path | None:
    if os.name != "nt":
        raise RuntimeError("انتخاب پوشه فقط در نسخهٔ ویندوز در دسترس است.")
    return _request("folder", "پوشهٔ ذخیرهٔ نتایج را روی درایوی با فضای کافی انتخاب کنید")


def _show(folder: bool, title: str) -> str | None:
    """Common Item Dialog for both files and folders, returning the actual filesystem path."""
    import ctypes as c
    import uuid
    from ctypes import POINTER, byref, c_void_p, wintypes

    def invoke(obj, slot, *params):
        # COM vtables are zero-based. Signatures below follow ShObjIdl.h.
        types = [t for t, _ in params]
        values = [v for _, v in params]
        table = c.cast(obj, POINTER(POINTER(c_void_p))).contents
        method = c.WINFUNCTYPE(c.c_long, c_void_p, *types)(table[slot])
        return method(obj, *values)

    def check(hr):
        if hr < 0:
            raise c.WinError(hr)

    ole = c.windll.ole32
    dialog, item, text = c_void_p(), c_void_p(), c_void_p()
    clsid = c.create_string_buffer(uuid.UUID("DC1C5A9C-E88A-4DDE-A5A1-60F82A20AEF7").bytes_le)
    iid = c.create_string_buffer(uuid.UUID("D57C7288-D4AD-4768-BE02-9D969532D960").bytes_le)
    check(ole.CoInitializeEx(None, 2))  # COINIT_APARTMENTTHREADED
    try:
        check(ole.CoCreateInstance(clsid, None, 1, iid, byref(dialog)))  # CLSID_FileOpenDialog
        options = wintypes.DWORD()
        check(invoke(dialog, 10, (c_void_p, byref(options))))  # GetOptions
        # NOCHANGEDIR | FORCEFILESYSTEM | PATHMUSTEXIST | DONTADDTORECENT
        flags = options.value | 0x08 | 0x40 | 0x800 | 0x02000000
        flags |= 0x20 if folder else 0x1000  # PICKFOLDERS or FILEMUSTEXIST
        check(invoke(dialog, 9, (wintypes.DWORD, flags)))  # SetOptions
        check(invoke(dialog, 17, (wintypes.LPCWSTR, title)))  # SetTitle
        if not folder:
            spec = (wintypes.LPCWSTR * 2)("GeoTIFF (*.tif;*.tiff)", "*.tif;*.tiff")
            check(invoke(dialog, 4, (wintypes.UINT, 1), (c_void_p, spec)))  # SetFileTypes
        hr = invoke(dialog, 3, (c_void_p, None))  # Show
        if hr & 0xFFFFFFFF == 0x800704C7:  # HRESULT_FROM_WIN32(ERROR_CANCELLED)
            return None
        check(hr)
        check(invoke(dialog, 20, (c_void_p, byref(item))))  # GetResult
        # IShellItem.GetDisplayName(SIGDN_FILESYSPATH) allocates the complete Unicode string.
        check(invoke(item, 5, (wintypes.DWORD, 0x80058000), (c_void_p, byref(text))))
        if not text:
            raise RuntimeError(_PICK_FAILED)
        return c.wstring_at(text)
    finally:
        if text:
            ole.CoTaskMemFree(text)
        if item:
            invoke(item, 2)  # IUnknown.Release
        if dialog:
            invoke(dialog, 2)
        ole.CoUninitialize()


if __name__ == "__main__" and os.name == "nt":
    selected = _show(sys.argv[1] == "folder", sys.argv[2])
    if selected:
        sys.stdout.buffer.write(selected.encode("utf-8"))
