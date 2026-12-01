import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture
def conn(tmp_path):
    import database as db
    c = db.connect(tmp_path / "t.db")
    yield c
    c.close()
