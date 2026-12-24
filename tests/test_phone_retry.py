"""A busy operation retries only when the API supplies a usable delay."""
from unittest.mock import Mock

import pytest

from phone_harness_mcp.cloud import CloudError
from phone_harness_mcp.phone import PhoneError, Phones


@pytest.mark.parametrize("delay", ["NaN", "Infinity", "-Infinity", "-1"])
def test_invalid_busy_delay_preserves_the_cloud_error(monkeypatch, delay):
    cloud = Mock()
    cloud.request.side_effect = CloudError(409, {"error": "the phone is busy"}, {"Retry-After": delay})
    sleep = Mock(side_effect=AssertionError("invalid delay must not be slept on"))
    monkeypatch.setattr("phone_harness_mcp.phone.time.sleep", sleep)

    with pytest.raises(PhoneError, match="the phone is busy"):
        Phones(cloud).op("s_test", "screen.bounds")

    sleep.assert_not_called()
    cloud.request.assert_called_once()


def test_valid_busy_delay_is_retried(monkeypatch):
    cloud = Mock()
    cloud.request.side_effect = [
        CloudError(409, {"error": "the phone is busy", "retry_after_seconds": 0.5}),
        {"result": {"w": 390, "h": 844}},
    ]
    sleep = Mock()
    monkeypatch.setattr("phone_harness_mcp.phone.time.sleep", sleep)

    assert Phones(cloud).op("s_test", "screen.bounds") == {"w": 390, "h": 844}

    sleep.assert_called_once_with(0.5)
    assert cloud.request.call_count == 2
