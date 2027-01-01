"""A writer killed mid-write must leave readers on the previous complete version.

The kill is real: a child process starts a write, puts half the bytes on disk
and calls `os._exit`, so no `finally`, `atexit` or cleanup of any kind runs.
"""

import os
import subprocess
import sys
import textwrap
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest
from pandas.testing import assert_frame_equal

from brds.core.datasets.list_datasets import list_datasets
from brds.core.fs.reader import FileReader
from brds.core.fs.writer import STAGING_PREFIX, FileWriter, sweep_staging
from tests.core.test_security import reader_root  # noqa: F401

DATASET = "model/club_form"
OLD = datetime(2026, 12, 9, 12, 0, 0)
NEW = datetime(2026, 12, 10, 12, 0, 0)

KILLED_WRITER = textwrap.dedent(
    """
    import io, os, sys
    from datetime import datetime
    import pandas as pd
    from brds.core.fs.writer import FileWriter

    root, dataset, stamp = sys.argv[1:4]
    frame = pd.DataFrame({"element_id": range(50_000), "points": [1.5] * 50_000})
    buffer = io.BytesIO()
    frame.to_parquet(buffer)
    payload = buffer.getvalue()

    def die_halfway(self, handle, *args, **kwargs):
        handle.write(payload[: len(payload) // 2])
        handle.flush()
        os._exit(9)

    pd.DataFrame.to_parquet = die_halfway
    writer = FileWriter(root)
    writer._timestamp = datetime.fromisoformat(stamp)
    writer.write(dataset, frame)
    """
)


def write_at(root: Path, stamp: datetime, frame: pd.DataFrame) -> Path:
    writer = FileWriter(str(root))
    writer._timestamp = stamp
    return writer.write(DATASET, frame)


def kill_mid_write(root: Path, stamp: datetime) -> None:
    done = subprocess.run([sys.executable, "-c", KILLED_WRITER, str(root), DATASET, stamp.isoformat()])
    assert done.returncode == 9


def staging(root: Path):
    return sorted(p for p in (root / DATASET).iterdir() if p.name.startswith(STAGING_PREFIX))


def version_files(root: Path):
    return sorted(str(p.relative_to(root / DATASET)) for p in (root / DATASET).glob("[0-9]*/*/*"))


@pytest.fixture
def old_frame():
    return pd.DataFrame({"element_id": [1, 2, 3], "points": [4.0, 5.0, 6.0]})


@pytest.mark.parametrize("stamp", [NEW, OLD], ids=["new-version", "same-version"])
def test_killed_writer_leaves_previous_version_intact(tmp_path, old_frame, stamp):
    old = write_at(tmp_path, OLD, old_frame)
    old_bytes = old.read_bytes()

    kill_mid_write(tmp_path, stamp)

    assert version_files(tmp_path) == [os.path.join("2026-12-09", "12_00_00", "data.parquet")]
    assert old.read_bytes() == old_bytes
    reader = FileReader(str(tmp_path / DATASET))
    assert reader.get() == str(old)
    assert_frame_equal(reader.load(), old_frame)
    assert len(staging(tmp_path)) == 1


def test_reader_ignores_staging_when_it_is_the_only_entry(tmp_path):
    kill_mid_write(tmp_path, NEW)
    with pytest.raises(FileNotFoundError):
        FileReader(str(tmp_path / DATASET)).load()


def test_next_writer_sweeps_stale_staging_but_not_a_live_one(tmp_path, old_frame):
    kill_mid_write(tmp_path, NEW)
    (stale,) = staging(tmp_path)
    long_ago = time.time() - 2 * 3600
    for path in [stale, *stale.rglob("*")]:
        os.utime(path, (long_ago, long_ago))
    live = tmp_path / DATASET / f"{STAGING_PREFIX}live.tmp"
    (live / "12_00_00").mkdir(parents=True)
    (live / "12_00_00" / "data.parquet").write_bytes(b"in progress")

    written = write_at(tmp_path, NEW, old_frame)

    assert staging(tmp_path) == [live]
    assert_frame_equal(pd.read_parquet(written), old_frame)
    assert sweep_staging(tmp_path / DATASET, older_than=0) == 1
    assert staging(tmp_path) == []


def test_failed_write_leaves_no_version_and_no_staging(tmp_path, old_frame):
    class Unwritable(pd.DataFrame):
        def to_parquet(self, *args, **kwargs):
            raise RuntimeError("disk full")

    with pytest.raises(RuntimeError):
        write_at(tmp_path, NEW, Unwritable(old_frame))
    assert list((tmp_path / DATASET).iterdir()) == []


def test_second_file_in_an_existing_version_lands_beside_the_first(tmp_path, old_frame):
    writer = FileWriter(str(tmp_path))
    writer._timestamp = NEW
    parquet = writer.write(DATASET, old_frame)
    raw = writer.write_bytes(DATASET, "raw.json", b'{"a": 1}')
    assert raw.parent == parquet.parent
    assert raw.read_bytes() == b'{"a": 1}'
    assert staging(tmp_path) == []


def test_catalog_skips_staging(reader_root, old_frame):  # noqa: F811
    write_at(reader_root, OLD, old_frame)
    kill_mid_write(reader_root, NEW)
    assert [(ds.name, ds.old_versions, ds.timestamp) for ds in list_datasets()] == [("club_form", 1, OLD)]
