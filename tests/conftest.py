import os
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="session")
def pack() -> Path:
    p = Path(os.environ.get("STARR_PACK", ROOT / "data_raw"))
    if not (p / "claims_index.json").exists():
        pytest.skip("claims pack not available (set STARR_PACK)")
    return p
