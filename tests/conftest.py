import pytest

from fake_api import FakeCloud
from phone_harness_mcp import imessages


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def api():
    fake = FakeCloud().start()
    try:
        yield fake
    finally:
        fake.stop()


@pytest.fixture(autouse=True)
def no_api_is_remembered():
    """Which APIs could not hold a read is kept for the process. Each test starts with none, because a fake API's
    port can come round again."""
    imessages._unheld.clear()
    yield
    imessages._unheld.clear()
