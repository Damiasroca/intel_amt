"""Tests for request serialization and login handling in the AMT client."""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest
import requests
from requests import Response

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.intel_amt.amt_client import AmtClient
from custom_components.intel_amt.const import DOMAIN

BASE_DATA = {
    "host": "192.0.2.10",
    "username": "admin",
    "password": "test-password",
    "protocol": "https",
    "name": "Workstation",
}


def amt_response(url: str, data: str) -> Response:
    """Build a successful WS-Man response."""
    response = Response()
    response.status_code = 200
    response.url = url
    response._content = (
        b'<s:Envelope xmlns:s="http://www.w3.org/2003/05/soap-envelope"><s:Body>'
        b"<ReturnValue>0</ReturnValue><PowerState>2</PowerState></s:Body></s:Envelope>"
    )
    return response


def unauthorized(url: str) -> Response:
    """Build the response AMT sends when it rejects a login."""
    response = Response()
    response.status_code = 401
    response.url = url
    response._content = b""
    return response


def recording_post(responses: list) -> tuple[MagicMock, list]:
    """Patch target for Session.post that records (session, auth) per call."""
    seen: list[tuple[object, object]] = []

    def respond(session: object, url: str, *, data: str, auth: object, **kwargs):
        seen.append((session, auth))
        result = responses.pop(0) if responses else "ok"
        if isinstance(result, Exception):
            raise result
        if result == 401:
            return unauthorized(url)
        return amt_response(url, data)

    return respond, seen


def client() -> AmtClient:
    return AmtClient("192.0.2.10", "pw", protocol="https", verify_tls=False)


def test_requests_to_a_device_never_overlap() -> None:
    """A power action waits for an in-flight poll request instead of colliding."""
    active = 0
    peak = 0
    guard = threading.Lock()

    def slow(url: str, *, data: str, **kwargs: object) -> Response:
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        time.sleep(0.02)
        with guard:
            active -= 1
        return amt_response(url, data)

    amt = client()
    with patch("requests.Session.post", side_effect=slow):
        threads = [
            threading.Thread(target=amt._send, args=("<x/>",)) for _ in range(4)
        ] + [threading.Thread(target=amt.set_power, args=("on",)) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

    assert peak == 1


def test_reads_reuse_the_session_and_login() -> None:
    """Polling keeps one connection pool and digest state instead of starting over."""
    respond, seen = recording_post([])
    amt = client()
    with patch("requests.Session.post", autospec=True, side_effect=respond):
        amt._send("<a/>")
        amt._send("<b/>")

    (session_a, auth_a), (session_b, auth_b) = seen
    assert session_a is session_b
    assert auth_a is auth_b


def test_rejected_login_is_retried_once_from_scratch() -> None:
    """A login lost to another client's handshake is retried with fresh state."""
    respond, seen = recording_post([401])
    amt = client()
    with patch("requests.Session.post", autospec=True, side_effect=respond):
        assert amt._post("<x/>").status_code == 200

    (session_a, auth_a), (session_b, auth_b) = seen
    assert session_a is not session_b
    assert auth_a is not auth_b


def test_wrong_password_is_not_retried_forever() -> None:
    """A real credential problem still surfaces after a single retry."""
    respond, seen = recording_post([401, 401, 401])
    amt = client()
    with (
        patch("requests.Session.post", autospec=True, side_effect=respond),
        pytest.raises(requests.HTTPError, match="401"),
    ):
        amt._post("<x/>")

    assert len(seen) == 2


def test_write_starts_on_a_new_connection() -> None:
    """A power action never rides on a pooled connection the device may have dropped."""
    respond, seen = recording_post([])
    amt = client()
    with patch("requests.Session.post", autospec=True, side_effect=respond):
        amt._send("<poll/>")
        amt.set_power("on")

    (poll_session, _), (power_session, _) = seen
    assert poll_session is not power_session


def test_write_is_not_resent_after_a_connection_error() -> None:
    """If the connection breaks mid-action, the action is not sent a second time."""
    respond, seen = recording_post([requests.ConnectionError("reset")])
    amt = client()
    with (
        patch("requests.Session.post", autospec=True, side_effect=respond),
        pytest.raises(requests.ConnectionError),
    ):
        amt.set_power("on")

    assert len(seen) == 1


def test_read_recovers_from_a_dropped_pooled_connection() -> None:
    """An idle connection closed by the device does not fail the next poll."""
    respond, seen = recording_post(["ok", requests.ConnectionError("reset")])
    amt = client()
    with patch("requests.Session.post", autospec=True, side_effect=respond):
        amt._post("<first/>")
        assert amt._post("<x/>").status_code == 200

    assert len(seen) == 3


@pytest.mark.parametrize(
    "error",
    [
        requests.ConnectionError("refused"),
        requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED"),
        requests.exceptions.ConnectTimeout("timed out"),
    ],
)
def test_failure_on_a_new_connection_is_not_retried(error: Exception) -> None:
    """An unreachable device or a TLS failure is reported at once, not doubled."""
    respond, seen = recording_post([error, error])
    amt = client()
    with (
        patch("requests.Session.post", autospec=True, side_effect=respond),
        pytest.raises(type(error)),
    ):
        amt._post("<x/>")

    assert len(seen) == 1


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED"),
        requests.exceptions.ConnectTimeout("timed out"),
    ],
)
def test_tls_errors_and_timeouts_are_not_retried_on_a_pooled_connection(
    error: Exception,
) -> None:
    """Only a dropped idle connection earns a retry, not a real failure."""
    respond, seen = recording_post(["ok", error, error])
    amt = client()
    with patch("requests.Session.post", autospec=True, side_effect=respond):
        amt._post("<first/>")
        with pytest.raises(type(error)):
            amt._post("<x/>")

    assert len(seen) == 2


@pytest.mark.usefixtures("skip_entity_platforms")
async def test_rejected_power_action_is_a_readable_error(
    hass: HomeAssistant, mock_amt_post: MagicMock
) -> None:
    """A power action AMT refuses shows a clear message, not an unexpected exception."""
    entry = MockConfigEntry(domain=DOMAIN, data=BASE_DATA)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    poll_response = mock_amt_post.side_effect

    def reject_power(url: str, *, data: str, **kwargs: object) -> Response:
        if "RequestPowerStateChange_INPUT" in data:
            return unauthorized(url)
        return poll_response(url, data=data, **kwargs)

    mock_amt_post.side_effect = reject_power
    coordinator = hass.data[DOMAIN][entry.entry_id]
    with pytest.raises(HomeAssistantError, match="rejected the username or password"):
        await coordinator.async_run_power("on")
