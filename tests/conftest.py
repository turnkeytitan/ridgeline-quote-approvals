"""Session guard: the test suite must not create, change or delete files in data/ or outputs/.

Tests write only to pytest's tmp_path (temporary folders outside the project).
"""

import hashlib
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
GUARDED = [PROJECT_ROOT / "data", PROJECT_ROOT / "outputs"]


def snapshot() -> dict[str, str]:
    files = {}
    for folder in GUARDED:
        for p in sorted(folder.rglob("*")):
            if p.is_file():
                files[p.relative_to(PROJECT_ROOT).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return files


@pytest.fixture(scope="session", autouse=True)
def guard_data_and_outputs():
    before = snapshot()
    yield
    after = snapshot()
    added = sorted(after.keys() - before.keys())
    removed = sorted(before.keys() - after.keys())
    changed = sorted(k for k in before.keys() & after.keys() if before[k] != after[k])
    if added or removed or changed:
        pytest.fail(
            f"tests modified guarded folders: added={added} removed={removed} changed={changed}",
            pytrace=False,
        )
