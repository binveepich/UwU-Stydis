"""pytest bootstrap for the captcha suite."""
import os
import shutil
import sys
import uuid

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

WORK_ROOT = os.path.join(ROOT, "tests", ".work")


@pytest.fixture(scope="session", autouse=True)
def _clean_work_root():
    shutil.rmtree(WORK_ROOT, ignore_errors=True)
    yield
    shutil.rmtree(WORK_ROOT, ignore_errors=True)


@pytest.fixture
def workdir():
    """Scratch directory inside the repo (the platform temp dir is not always writable).

    Created with mode 0o777 so Windows keeps the inherited ACL: a 0o700 directory can end up
    unreadable for the restricted test process, which would break tmp_path-style fixtures.
    """
    path = os.path.join(WORK_ROOT, uuid.uuid4().hex)
    os.makedirs(path, mode=0o777)
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)
