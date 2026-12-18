"""Only environment secrets in CI; Windows DPAPI for the existing user's desktop key."""
import ctypes
import os
import tempfile
from pathlib import Path


class Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_ulong), ("data", ctypes.POINTER(ctypes.c_ubyte))]


class KeyConfigurationError(ValueError):
    """Only static instructions are safe to show on the console."""


def _dpapi(data: bytes, *, encrypt: bool) -> bytes:
    buf = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte)))
    target = Blob()
    library = ctypes.windll.crypt32
    fn = library.CryptProtectData if encrypt else library.CryptUnprotectData
    fn.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                   ctypes.c_void_p, ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(Blob)]
    fn.restype = ctypes.c_int
    if not fn(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(target)):
        raise KeyConfigurationError("Windows 密钥加密或解密失败，请在当前 Windows 用户下运行 --setup-key。")
    try:
        return ctypes.string_at(target.data, target.size)
    finally:
        ctypes.windll.kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        ctypes.windll.kernel32.LocalFree(ctypes.cast(target.data, ctypes.c_void_p))


def decrypt_dpapi(data: bytes) -> str:
    return _dpapi(data, encrypt=False).decode() if os.name == "nt" else ""


def key_path():
    return Path(os.environ["LOCALAPPDATA"]) / "BrainsongTodayAgent" / "zhipu-key.dpapi"


def save_key(value):
    if os.name != "nt" or not value.strip():
        raise KeyConfigurationError("请在 Windows 下输入非空密钥，其他系统请设置 ZHIPU_API_KEY。")
    encrypted = _dpapi(value.strip().encode(), encrypt=True)
    if decrypt_dpapi(encrypted) != value.strip():
        raise KeyConfigurationError("本机密钥回读校验失败，未保存。")
    path = key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        handle.write(encrypted)
    try:
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def api_key() -> str:
    for name in ("ZHIPU_API_KEY", "REPO_LLM_API_KEY"):
        value = os.getenv(name, "").strip()
        if value:
            return value
    if os.name == "nt" and key_path().exists():
        return decrypt_dpapi(key_path().read_bytes()).strip()
    return ""
