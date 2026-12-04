import os
import tempfile

import pytest

# 必须在导入 app 之前指定临时数据库路径
_TMP_DB = os.path.join(tempfile.mkdtemp(prefix="yaw-test-"), "test.db")
os.environ["YAW_DB_PATH"] = _TMP_DB

from fastapi.testclient import TestClient  # noqa: E402

from app import database as db  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="session")
def client():
    db.init_db(_TMP_DB)
    with TestClient(app) as c:
        yield c
