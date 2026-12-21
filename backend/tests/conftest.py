import os
import socket
import tempfile
import threading
import time

# Point the app at a throwaway DB *before* any app module is imported.
_tmpdir = tempfile.mkdtemp(prefix="twiggy-test-")
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL") or f"sqlite:///{_tmpdir}/test.db"
os.environ.setdefault("JWT_SECRET", "test-secret-" + "x" * 32)
os.environ["SIM_SPEED"] = "10"
os.environ["LLM_API_KEY"] = "test-key"
os.environ["ADMIN_KEY"] = "test-admin"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


_PORT = _free_port()
os.environ["GENIE_MCP_URL"] = f"http://127.0.0.1:{_PORT}/mcp"
os.environ["PUBLIC_BASE_URL"] = f"http://127.0.0.1:{_PORT}"

import pytest  # noqa: E402
import uvicorn  # noqa: E402

from app.db import session_scope  # noqa: E402
from app.seed import seed  # noqa: E402
from app.services import users  # noqa: E402

seed()


@pytest.fixture(scope="session")
def live_server():
    """Real uvicorn server in a thread, so MCP is exercised over actual HTTP."""
    from app.main import app

    config = uvicorn.Config(app, host="127.0.0.1", port=_PORT, log_level="warning")
    server = uvicorn.Server(config)
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://127.0.0.1:{_PORT}"
    server.should_exit = True
    t.join(timeout=5)


_counter = {"n": 0}


@pytest.fixture
def make_user():
    def _make(diet="veg", allergens=None, city="Bengaluru", budget=500):
        _counter["n"] += 1
        with session_scope() as db:
            u = users.create_user(db, f"user{_counter['n']}-{time.time_ns()}@test.local", "password123",
                                  diet=diet, allergens=allergens or [], city=city, default_budget=budget)
            return u.id
    return _make
