import os
import shutil
import tempfile
from pathlib import Path

import pytest

from opentrader.surfaces import remote


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    """Keep every test away from the real ~/.opentrader, and its scrypt quick."""
    monkeypatch.setenv("OPENTRADER_HOME", str(tmp_path / "opentrader-home"))
    for var in (
        "OPENTRADER_JOURNAL",
        "OPENTRADER_PUBLIC_URL",
        "OPENTRADER_HOSTED_ROOT",
        "OPENTRADER_HOSTED_KEYS",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(remote, "SCRYPT", {"n": 2**14, "r": 8, "p": 1})
    monkeypatch.setattr(remote, "_DUMMY", {})


@pytest.fixture
def run_dir():
    """A short folder for unix sockets (their paths are at most about 100 bytes)."""
    folder = Path(tempfile.mkdtemp(prefix="ot"))
    os.chmod(folder, 0o700)
    yield folder
    shutil.rmtree(folder, ignore_errors=True)
