"""Audio storage abstraction. Swap LocalStorage for S3/MinIO without touching routers."""
import hashlib
import os
import re
import uuid
from pathlib import Path
from typing import BinaryIO, Iterator, Protocol

from ..config import get_settings


class Storage(Protocol):
    def save(self, stream: BinaryIO, suffix: str, max_bytes: int) -> tuple[str, int, str]: ...
    def open_range(self, key: str, start: int, end: int) -> Iterator[bytes]: ...
    def size(self, key: str) -> int: ...
    def delete(self, key: str) -> None: ...


class StorageTooLarge(Exception):
    pass


class LocalStorage:
    def __init__(self, root: str):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        p = (self.root / key).resolve()
        if self.root not in p.parents:  # path traversal guard
            raise ValueError("invalid storage key")
        return p

    def save(self, stream: BinaryIO, suffix: str, max_bytes: int) -> tuple[str, int, str]:
        suffix = re.sub(r"[^a-z0-9.]", "", suffix.lower())[:8] or ".bin"
        key = f"audio/{uuid.uuid4().hex}{suffix}"
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        h, total = hashlib.sha256(), 0
        try:
            with open(path, "wb") as f:
                while chunk := stream.read(1024 * 1024):
                    total += len(chunk)
                    if total > max_bytes:
                        raise StorageTooLarge()
                    h.update(chunk)
                    f.write(chunk)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        return key, total, h.hexdigest()

    def size(self, key: str) -> int:
        return self._path(key).stat().st_size

    def open_range(self, key: str, start: int, end: int) -> Iterator[bytes]:
        with open(self._path(key), "rb") as f:
            f.seek(start)
            remaining = end - start + 1
            while remaining > 0:
                data = f.read(min(1024 * 256, remaining))
                if not data:
                    break
                remaining -= len(data)
                yield data

    def delete(self, key: str) -> None:
        self._path(key).unlink(missing_ok=True)


_storage: Storage | None = None


def get_storage() -> Storage:
    global _storage
    if _storage is None:
        s = get_settings()
        if s.storage_backend != "local":
            raise RuntimeError("Only the 'local' storage backend is implemented; add S3Storage here.")
        _storage = LocalStorage(s.storage_dir)
    return _storage


def reset_storage():
    global _storage
    _storage = None
