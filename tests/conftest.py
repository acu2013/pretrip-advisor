import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.chdir(ROOT)

import pytest


@pytest.fixture(autouse=True)
def _isolated_notam_state(tmp_path, monkeypatch):
    """Each test gets its own DATA_DIR, empty NOTAM cache and limiter."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("NMS_MIN_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("NMS_CACHE_SECONDS", raising=False)
    from pretrip import notam_store
    notam_store.cache.clear()
    notam_store.configure(None, notam_store.DEFAULT_BASE)
    yield
    notam_store.cache.clear()
