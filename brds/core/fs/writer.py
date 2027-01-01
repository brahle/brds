from datetime import datetime as _datetime
from json import dumps as _dumps
from os import O_RDONLY as _O_RDONLY
from os import close as _close
from os import fsync as _fsync
from os import name as _os_name
from os import open as _open_fd
from os import rename as _rename
from os import replace as _replace
from os import walk as _walk
from pathlib import Path as _Path
from shutil import rmtree as _rmtree
from time import time as _time
from typing import IO as _IO
from typing import Any as _Any
from typing import Callable as _Callable
from typing import Optional as _Optional
from typing import Set as _Set
from typing import Tuple as _Tuple
from typing import Type as _Type
from typing import TypeVar as _TypeVar
from typing import Union as _Union
from uuid import uuid4 as _uuid4

from aiohttp import ClientResponse as _ClientResponse
from pandas import DataFrame as _DataFrame
from requests import Response

from brds.core.environment import writer_folder_path as _writer_folder_path
from brds.core.logger import get_logger as _get_logger

T = _TypeVar("T", bound="FileWriter")
LOGGER = _get_logger()
WriterTypes = _Union[_DataFrame, _Any]

#: A version is built under `<dataset>/.brds-<uuid>.tmp/` and renamed into
#: place, so readers see either no version or a complete one. The name is
#: debris to every brds reader (hidden, `.tmp`).
STAGING_PREFIX = ".brds-"
STAGING_SUFFIX = ".tmp"

#: Staging left by a killed writer is removed once it has been untouched this
#: long; younger ones may belong to a writer still running in another process.
STALE_STAGING_SECONDS = 3600.0


class FileWriter:
    def __init__(self: "FileWriter", folder: str, timestamp_col: _Optional[str] = None) -> None:
        self._timestamp = _datetime.now()
        self._folder = _Path(folder)
        self._folder.mkdir(parents=True, exist_ok=True)
        self._timestamp_col = timestamp_col
        self._id = _uuid4()
        self._swept: _Set[str] = set()

    def write(self: "FileWriter", name: str, data: _Any) -> _Path:
        LOGGER.debug(f"[{self._id}] Writing file '{name}'")
        if isinstance(data, _DataFrame):
            return self.write_pandas(name, data)
        if isinstance(data, Response):
            return self.write_response(name, data)
        else:
            return self.write_json(name, data)

    def write_pandas(self: "FileWriter", name: str, data: _DataFrame) -> _Path:
        if self._timestamp_col:
            data[self._timestamp_col] = self._timestamp
        return self._publish(name, "data.parquet", "wb", data.to_parquet)

    def write_json(self: "FileWriter", name: str, data: _Any) -> _Path:
        if self._timestamp_col:
            if not isinstance(data, dict):
                data = {"data": data}
            data[self._timestamp_col] = self._timestamp.isoformat()
        return self._publish(name, "output.json", "w", lambda output: output.write(_dumps(data)))

    def write_response(self: "FileWriter", name: str, data: Response) -> _Path:
        return self._publish(name, "index.html", "w", lambda output: output.write(data.text))

    def write_bytes(self: "FileWriter", name: str, file_name: str, body: bytes) -> _Path:
        """Store `body` unchanged as `file_name` in this writer's version of `name`."""
        return self._publish(name, file_name, "wb", lambda output: output.write(body))

    async def stream_write(self: "FileWriter", name: str, output_file_name: str, response: _ClientResponse) -> _Path:
        stage, staged = self._stage(name, output_file_name)
        try:
            with open(staged, "wb") as output:
                while True:
                    chunk = await response.content.read(1024)  # Read in 1KB chunks
                    if not chunk:
                        break
                    output.write(chunk)
                _flush(output)
            return self._commit(name, stage, output_file_name)
        finally:
            _rmtree(stage, ignore_errors=True)

    @classmethod
    def from_environment(cls: _Type[T], **kwargs: _Any) -> T:
        return cls(_writer_folder_path(), **kwargs)

    def _get_file(self: "FileWriter", data_name: str, file_name: str) -> _Path:
        """The final path of `file_name`, with its directory created. Not atomic; the writers here do not use it."""
        file = self._version_dir(data_name).joinpath(file_name)
        file.parent.mkdir(parents=True, exist_ok=True)
        return file

    def _version_dir(self: "FileWriter", data_name: str) -> _Path:
        return self._folder.joinpath(data_name).joinpath(self._timestamp.strftime("%Y-%m-%d/%H_%M_%S"))

    def _publish(self: "FileWriter", name: str, file_name: str, mode: str, dump: _Callable[[_IO], _Any]) -> _Path:
        stage, staged = self._stage(name, file_name)
        try:
            LOGGER.info(f"[{self._id}] Writing file '{name}' to '{self._version_dir(name) / file_name}'.")
            with open(staged, mode) as output:
                dump(output)
                _flush(output)
            return self._commit(name, stage, file_name)
        finally:
            _rmtree(stage, ignore_errors=True)

    def _stage(self: "FileWriter", name: str, file_name: str) -> _Tuple[_Path, _Path]:
        dataset = self._folder.joinpath(name)
        dataset.mkdir(parents=True, exist_ok=True)
        if name not in self._swept:
            self._swept.add(name)
            sweep_staging(dataset)
        stage = dataset.joinpath(f"{STAGING_PREFIX}{_uuid4().hex}{STAGING_SUFFIX}")
        leaf = stage.joinpath(self._timestamp.strftime("%H_%M_%S"))
        leaf.mkdir(parents=True)
        return stage, leaf.joinpath(file_name)

    def _commit(self: "FileWriter", name: str, stage: _Path, file_name: str) -> _Path:
        """Move the staged version into place with renames only.

        Whole date directory if it is new, else the time directory, else (the
        version already exists) just the file. Each step is one rename, so a
        reader never sees a version directory without its payload.
        """
        dataset = self._folder.joinpath(name)
        date_dir = dataset.joinpath(self._timestamp.strftime("%Y-%m-%d"))
        leaf = self._timestamp.strftime("%H_%M_%S")
        final_dir = date_dir.joinpath(leaf)
        for source, target in ((stage, date_dir), (stage.joinpath(leaf), final_dir)):
            try:
                _rename(source, target)
                break
            except OSError:
                if not target.is_dir():
                    raise
        else:
            _replace(stage.joinpath(leaf, file_name), final_dir.joinpath(file_name))
        for directory in (final_dir, date_dir, dataset):
            _fsync_dir(directory)
        return final_dir.joinpath(file_name)


def sweep_staging(dataset: _Path, older_than: float = STALE_STAGING_SECONDS) -> int:
    """Remove staging directories under `dataset` untouched for `older_than` seconds."""
    removed = 0
    cutoff = _time() - older_than
    try:
        candidates = [
            entry
            for entry in dataset.iterdir()
            if entry.name.startswith(STAGING_PREFIX) and entry.name.endswith(STAGING_SUFFIX)
        ]
    except OSError:
        return 0
    for stage in candidates:
        try:
            if _newest_mtime(stage) > cutoff:
                continue
        except OSError:
            continue
        LOGGER.warning(f"Removing staging left by an interrupted write: '{stage}'.")
        _rmtree(stage, ignore_errors=True)
        removed += 1
    return removed


def _newest_mtime(path: _Path) -> float:
    newest = path.stat().st_mtime
    for root, dirs, files in _walk(path):
        for entry in dirs + files:
            newest = max(newest, _Path(root, entry).stat().st_mtime)
    return newest


def _flush(output: _IO) -> None:
    output.flush()
    _fsync(output.fileno())


def _fsync_dir(directory: _Path) -> None:
    if _os_name == "nt":
        return
    try:
        fd = _open_fd(str(directory), _O_RDONLY)
    except OSError:
        return
    try:
        _fsync(fd)
    except OSError:
        pass
    finally:
        _close(fd)


async def test_file_writer_stream_write():
    from brds.core.http.client import HttpClient

    async with HttpClient() as client:
        writer = FileWriter("/tmp/test-writer")
        response = await client.get("https://www.example.com")
        file = await writer.stream_write("test", "index.html", response)
        assert file.exists()
        assert file.name == "index.html"


if __name__ == "__main__":
    from asyncio import run as _run

    _run(test_file_writer_stream_write())
