"""Client for the JSON API behind an NISC SmartHub customer portal.

SmartHub has no published API. These are the endpoints its own web application
calls, so they can change without notice.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any

import aiohttp

from .const import SCREEN_NET_METER_ANALYSIS

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=60)

# A usage request is answered with PENDING until the portal has built the data.
POLL_INTERVAL = 1.5
POLL_ATTEMPTS = 40

# Tokens last about five minutes; renew a little before that.
TOKEN_MARGIN = 30.0
DEFAULT_TOKEN_LIFETIME = 299.0

_STATUS_COMPLETE = "COMPLETE"
_STATUS_PENDING = "PENDING"


class SmartHubError(Exception):
    """The portal answered in a way this client cannot use."""


class SmartHubConnectionError(SmartHubError):
    """The portal could not be reached."""


class SmartHubAuthError(SmartHubError):
    """The portal rejected the sign-in."""


class SmartHubClient:
    """Sign in to one SmartHub portal and read account data."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        host: str,
        username: str,
        password: str,
    ) -> None:
        """Create a client for ``host`` (for example ``example.smarthub.coop``)."""
        self.host = host
        self._session = session
        self._username = username
        self._password = password
        self._user_id = username
        self._token: str | None = None
        self._token_expires = 0.0
        self._login_lock = asyncio.Lock()

    def _url(self, path: str) -> str:
        return f"https://{self.host}{path}"

    async def async_login(self) -> None:
        """Sign in with the email and password and keep the bearer token."""
        try:
            async with self._session.post(
                self._url("/services/oauth/auth/v2"),
                data={"userId": self._username, "password": self._password},
                timeout=REQUEST_TIMEOUT,
            ) as response:
                status = response.status
                payload = (
                    await response.json(content_type=None) if status == 200 else None
                )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise SmartHubConnectionError(
                f"Could not reach {self.host}: {err}"
            ) from err
        except ValueError as err:
            raise SmartHubError("The sign-in response was not JSON") from err

        if status in (401, 403):
            raise SmartHubAuthError("The portal rejected the email or password")
        if status != 200:
            raise SmartHubConnectionError(f"Sign-in failed with HTTP {status}")

        token = payload.get("authorizationToken") if isinstance(payload, dict) else None
        if not token:
            reported = payload.get("status") if isinstance(payload, dict) else None
            raise SmartHubAuthError(
                f"Sign-in did not return a token (portal status: {reported})"
            )

        lifetime = payload.get("expiresIn")
        if not isinstance(lifetime, int | float) or lifetime <= 0:
            lifetime = DEFAULT_TOKEN_LIFETIME
        self._token = token
        self._token_expires = (
            time.monotonic() + lifetime - min(TOKEN_MARGIN, lifetime / 2)
        )
        self._user_id = payload.get("primaryUsername") or self._username

    async def _async_token(self, *, force: bool) -> str:
        async with self._login_lock:
            if force or self._token is None or time.monotonic() >= self._token_expires:
                await self.async_login()
            assert self._token is not None
            return self._token

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json: dict[str, Any] | None = None,
    ) -> Any:
        """Call a secured endpoint, signing in again once if the token is refused."""
        for attempt in range(2):
            token = await self._async_token(force=attempt == 1)
            try:
                async with self._session.request(
                    method,
                    self._url(path),
                    params=params,
                    json=json,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "X-NISC-SmartHub-Username": self._username,
                        "Accept": "application/json",
                    },
                    timeout=REQUEST_TIMEOUT,
                ) as response:
                    if response.status == 401 and attempt == 0:
                        continue
                    if response.status != 200:
                        raise SmartHubError(f"{path} returned HTTP {response.status}")
                    return await response.json(content_type=None)
            except (aiohttp.ClientError, TimeoutError) as err:
                raise SmartHubConnectionError(
                    f"Could not reach {self.host}: {err}"
                ) from err
            except ValueError as err:
                raise SmartHubError(f"{path} did not return JSON") from err
        raise SmartHubError(f"{path} refused a freshly issued token")

    async def _async_user_id(self) -> str:
        """Return the user id the portal reported at sign-in."""
        await self._async_token(force=False)
        return self._user_id

    async def async_get_user_data(self) -> list[dict[str, Any]]:
        """Return the accounts and service locations of the signed-in user."""
        payload = await self._request(
            "GET",
            "/services/secured/user-data",
            params={"userId": await self._async_user_id()},
        )
        return payload if isinstance(payload, list) else []

    async def async_poll_usage(
        self,
        *,
        account: str,
        service_location: str,
        screen: str,
        time_frame: str,
        start: datetime,
        end: datetime,
    ) -> dict[str, Any]:
        """Return the ``data`` object of a usage request once it is complete."""
        body: dict[str, Any] = {
            "timeFrame": time_frame,
            "userId": await self._async_user_id(),
            "screen": screen,
            "includeDemand": True,
            "serviceLocationNumber": str(service_location),
            "accountNumber": str(account),
            "industries": ["ELECTRIC"],
            "startDateTime": int(start.timestamp() * 1000),
            "endDateTime": int(end.timestamp() * 1000),
        }
        if screen == SCREEN_NET_METER_ANALYSIS:
            body["selectedIndustry"] = "ELECTRIC"

        for _ in range(POLL_ATTEMPTS):
            payload = await self._request(
                "POST", "/services/secured/utility-usage/poll", json=body
            )
            status = payload.get("status") if isinstance(payload, dict) else None
            if status == _STATUS_COMPLETE:
                data = payload.get("data")
                return data if isinstance(data, dict) else {}
            if status != _STATUS_PENDING:
                raise SmartHubError(f"Usage request ended with status {status!r}")
            await asyncio.sleep(POLL_INTERVAL)
        raise SmartHubError(
            f"Usage data was still pending after {POLL_ATTEMPTS} attempts"
        )

    async def async_get_billing_history(self, account: str) -> list[dict[str, Any]]:
        """Return the bills of an account."""
        payload = await self._request(
            "GET",
            "/services/secured/billing/history/overview",
            params={"acctNbr": str(account)},
        )
        return payload if isinstance(payload, list) else []

    async def async_get_customer_overview(self) -> list[dict[str, Any]]:
        """Return balance and due-date summaries for the signed-in user."""
        payload = await self._request(
            "GET",
            "/services/secured/exposed/customer-overview",
            params={"email": await self._async_user_id()},
        )
        return payload if isinstance(payload, list) else []

    async def async_get_utility_name(self) -> str | None:
        """Return the utility's display name, or None when it is not published."""
        domain = self.host.split(".", 1)[0]
        try:
            async with self._session.get(
                self._url("/services/memberLookup/domain"),
                params={"domain": domain},
                timeout=REQUEST_TIMEOUT,
            ) as response:
                if response.status != 200:
                    return None
                payload = await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            _LOGGER.debug("Utility name lookup failed: %s", err)
            return None
        if isinstance(payload, list) and payload and isinstance(payload[0], dict):
            name = payload[0].get("name")
            return name.strip() if isinstance(name, str) and name.strip() else None
        return None
