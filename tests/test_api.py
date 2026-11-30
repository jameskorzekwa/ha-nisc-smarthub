"""Tests for the SmartHub HTTP client."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import aiohttp
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)
from yarl import URL

from custom_components.nisc_smarthub.api import (
    SmartHubAuthError,
    SmartHubClient,
    SmartHubConnectionError,
    SmartHubError,
)
from custom_components.nisc_smarthub.const import (
    SCREEN_NET_METER_ANALYSIS,
    SCREEN_USAGE_EXPLORER,
    TIME_FRAME_INTERVAL,
)

from .common import ACCOUNT, HOST, LOCATION, PASSWORD, USERNAME

BASE = f"https://{HOST}"
LOGIN_URL = f"{BASE}/services/oauth/auth/v2"
POLL_URL = f"{BASE}/services/secured/utility-usage/poll"
USER_DATA_URL = f"{BASE}/services/secured/user-data?userId={USERNAME}"

START = datetime(2026, 6, 1, 6, tzinfo=UTC)
END = datetime(2026, 6, 2, 6, tzinfo=UTC)

POLL = {
    "account": ACCOUNT,
    "service_location": LOCATION,
    "screen": SCREEN_USAGE_EXPLORER,
    "time_frame": TIME_FRAME_INTERVAL,
    "start": START,
    "end": END,
}


def login_ok(token: str = "token-1", expires_in: int = 299) -> dict[str, Any]:
    """Return a successful sign-in response."""
    return {
        "status": "SUCCESS",
        "authorizationToken": token,
        "expiresIn": expires_in,
        "primaryUsername": USERNAME,
    }


class Portal:
    """Scripted HTTP answers: each endpoint replies in order, the last repeating."""

    def __init__(self) -> None:
        """Start with no endpoints."""
        self.mocker = AiohttpClientMocker()
        self._queues: dict[tuple[str, str], list[AiohttpClientMockResponse]] = {}

    def reply(
        self,
        method: str,
        url: str,
        *,
        status: int = 200,
        json: Any = None,
        exc: Exception | None = None,
    ) -> None:
        """Queue one answer for an endpoint."""
        key = (method, url)
        if key not in self._queues:
            queue = self._queues[key] = []

            async def answer(*_: Any) -> AiohttpClientMockResponse:
                return queue.pop(0) if len(queue) > 1 else queue[0]

            self.mocker.request(method, url, side_effect=answer)
        self._queues[key].append(
            AiohttpClientMockResponse(
                method, URL(url), status=status, json=json, text="", exc=exc
            )
        )

    def calls(self, method: str, url: str) -> list[tuple[Any, Any]]:
        """Return the (body, headers) of every call made to an endpoint."""
        return [
            (data, headers)
            for called, called_url, data, headers in self.mocker.mock_calls
            if called.lower() == method and called_url == URL(url)
        ]


@pytest.fixture
def portal() -> Portal:
    """Return a scripted portal."""
    return Portal()


@pytest.fixture
async def client(portal: Portal) -> AsyncIterator[SmartHubClient]:
    """Return a client whose requests go to the scripted portal."""
    session = portal.mocker.create_session(asyncio.get_running_loop())
    yield SmartHubClient(session, HOST, USERNAME, PASSWORD)
    await session.close()


async def test_signs_in_once_and_sends_the_token(
    portal: Portal, client: SmartHubClient
) -> None:
    """The email and password are posted as a form; later calls carry the token."""
    portal.reply("post", LOGIN_URL, json=login_ok())
    portal.reply("get", USER_DATA_URL, json=[{"account": ACCOUNT}])

    assert await client.async_get_user_data() == [{"account": ACCOUNT}]
    assert await client.async_get_user_data() == [{"account": ACCOUNT}]

    assert [body for body, _ in portal.calls("post", LOGIN_URL)] == [
        {"userId": USERNAME, "password": PASSWORD}
    ]
    calls = portal.calls("get", USER_DATA_URL)
    assert len(calls) == 2
    assert calls[0][1]["Authorization"] == "Bearer token-1"
    assert calls[0][1]["X-NISC-SmartHub-Username"] == USERNAME


@pytest.mark.parametrize(
    ("response", "error"),
    [
        ({"status": 401}, SmartHubAuthError),
        ({"status": 403}, SmartHubAuthError),
        ({"status": 500}, SmartHubConnectionError),
        ({"json": {"status": "TWO_FACTOR_REQUIRED"}}, SmartHubAuthError),
        ({"exc": aiohttp.ClientConnectionError("down")}, SmartHubConnectionError),
        ({"exc": TimeoutError()}, SmartHubConnectionError),
    ],
)
async def test_sign_in_failures(
    portal: Portal,
    client: SmartHubClient,
    response: dict[str, Any],
    error: type[Exception],
) -> None:
    """A rejected sign-in and an unreachable portal are told apart."""
    portal.reply("post", LOGIN_URL, **response)

    with pytest.raises(error) as raised:
        await client.async_login()

    assert type(raised.value) is error


async def test_signs_in_again_when_the_token_is_refused(
    portal: Portal, client: SmartHubClient
) -> None:
    """A 401 on a data call triggers one fresh sign-in and a retry."""
    portal.reply("post", LOGIN_URL, json=login_ok("token-1"))
    portal.reply("post", LOGIN_URL, json=login_ok("token-2"))
    portal.reply("get", USER_DATA_URL, status=401)
    portal.reply("get", USER_DATA_URL, json=[])

    assert await client.async_get_user_data() == []

    assert len(portal.calls("post", LOGIN_URL)) == 2
    assert [
        headers["Authorization"] for _, headers in portal.calls("get", USER_DATA_URL)
    ] == [
        "Bearer token-1",
        "Bearer token-2",
    ]


async def test_gives_up_when_a_fresh_token_is_refused(
    portal: Portal, client: SmartHubClient
) -> None:
    """Two refusals in a row are an error, not an endless loop or a reauth."""
    portal.reply("post", LOGIN_URL, json=login_ok())
    portal.reply("get", USER_DATA_URL, status=401)

    with pytest.raises(SmartHubError) as raised:
        await client.async_get_user_data()

    assert not isinstance(raised.value, SmartHubAuthError)
    assert len(portal.calls("get", USER_DATA_URL)) == 2


async def test_signs_in_again_once_the_token_is_about_to_expire(
    portal: Portal, client: SmartHubClient
) -> None:
    """A token is reused until its last half minute, then replaced."""
    portal.reply("post", LOGIN_URL, json=login_ok(expires_in=299))
    portal.reply("get", USER_DATA_URL, json=[])
    clock = SimpleNamespace(now=1000.0)

    with patch(
        "custom_components.nisc_smarthub.api.time",
        SimpleNamespace(monotonic=lambda: clock.now),
    ):
        await client.async_get_user_data()
        clock.now += 260
        await client.async_get_user_data()
        assert len(portal.calls("post", LOGIN_URL)) == 1

        clock.now += 15
        await client.async_get_user_data()

    assert len(portal.calls("post", LOGIN_URL)) == 2


async def test_usage_poll_waits_until_complete(
    portal: Portal, client: SmartHubClient
) -> None:
    """PENDING answers are retried; the completed data object is returned."""
    portal.reply("post", LOGIN_URL, json=login_ok())
    portal.reply("post", POLL_URL, json={"status": "PENDING"})
    portal.reply("post", POLL_URL, json={"status": "PENDING"})
    portal.reply(
        "post", POLL_URL, json={"status": "COMPLETE", "data": {"ELECTRIC": []}}
    )

    assert await client.async_poll_usage(**POLL) == {"ELECTRIC": []}

    calls = portal.calls("post", POLL_URL)
    assert len(calls) == 3
    assert calls[0][0] == {
        "timeFrame": "HOURLY",
        "userId": USERNAME,
        "screen": "USAGE_EXPLORER",
        "includeDemand": True,
        "serviceLocationNumber": LOCATION,
        "accountNumber": ACCOUNT,
        "industries": ["ELECTRIC"],
        "startDateTime": 1780293600000,
        "endDateTime": 1780380000000,
    }


async def test_net_meter_poll_names_the_industry(
    portal: Portal, client: SmartHubClient
) -> None:
    """The Net Meter Analysis screen is asked the way the portal asks it."""
    portal.reply("post", LOGIN_URL, json=login_ok())
    portal.reply("post", POLL_URL, json={"status": "COMPLETE", "data": None})

    data = await client.async_poll_usage(
        **{**POLL, "screen": SCREEN_NET_METER_ANALYSIS}
    )

    assert data == {}
    ((body, _),) = portal.calls("post", POLL_URL)
    assert body["screen"] == "NET_METER_ANALYSIS"
    assert body["selectedIndustry"] == "ELECTRIC"


@pytest.mark.parametrize(
    ("response", "error", "message"),
    [
        ({"json": {"status": "FAILED"}}, SmartHubError, "FAILED"),
        ({"json": {"status": "PENDING"}}, SmartHubError, "pending"),
        ({"status": 500}, SmartHubError, "HTTP 500"),
        (
            {"exc": aiohttp.ClientConnectionError("down")},
            SmartHubConnectionError,
            "down",
        ),
    ],
)
async def test_usage_poll_errors(
    portal: Portal,
    client: SmartHubClient,
    response: dict[str, Any],
    error: type[Exception],
    message: str,
) -> None:
    """An unknown status, endless PENDING, an HTTP error and an outage all raise."""
    portal.reply("post", LOGIN_URL, json=login_ok())
    portal.reply("post", POLL_URL, **response)

    with (
        patch("custom_components.nisc_smarthub.api.POLL_ATTEMPTS", 3),
        pytest.raises(error, match=message),
    ):
        await client.async_poll_usage(**POLL)


async def test_billing_endpoints(portal: Portal, client: SmartHubClient) -> None:
    """Bills and balances are read with the account and the user's email."""
    portal.reply("post", LOGIN_URL, json=login_ok())
    portal.reply(
        "get",
        f"{BASE}/services/secured/billing/history/overview?acctNbr={ACCOUNT}",
        json=[{"adjustedBillAmount": 1.0}],
    )
    portal.reply(
        "get",
        f"{BASE}/services/secured/exposed/customer-overview?email={USERNAME}",
        json={"unexpected": "shape"},
    )

    assert await client.async_get_billing_history(ACCOUNT) == [
        {"adjustedBillAmount": 1.0}
    ]
    assert await client.async_get_customer_overview() == []


@pytest.mark.parametrize(
    ("response", "name"),
    [
        (
            {"json": [{"domain": "example", "name": " Example Electric "}]},
            "Example Electric",
        ),
        ({"status": 404}, None),
        ({"exc": aiohttp.ClientConnectionError("down")}, None),
        ({"json": []}, None),
    ],
)
async def test_utility_name_lookup(
    portal: Portal, client: SmartHubClient, response: dict[str, Any], name: str | None
) -> None:
    """The utility's name is optional: any failure just means no name."""
    portal.reply(
        "get", f"{BASE}/services/memberLookup/domain?domain=example", **response
    )

    assert await client.async_get_utility_name() == name
    assert portal.calls("post", LOGIN_URL) == []
