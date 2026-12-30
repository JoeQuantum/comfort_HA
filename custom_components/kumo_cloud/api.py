"""API client for Kumo Cloud."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from random import uniform
from time import monotonic
from typing import Any

import aiohttp
from aiohttp import ClientResponseError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    API_APP_VERSION,
    API_BASE_URL,
    API_VERSION,
    DOMAIN,
    TOKEN_EXPIRY_MARGIN,
    TOKEN_REFRESH_INTERVAL,
)
from .hold import CloudClock

_LOGGER = logging.getLogger(__name__)


def _retry_delay(header: str, attempt: int) -> float:
    """Accept either HTTP representation of Retry-After."""
    if header.isascii() and header.isdecimal():
        return float(header)
    try:
        retry = parsedate_to_datetime(header)
        return max(0, (retry - datetime.now(UTC)).total_seconds())
    except (ValueError, TypeError, OverflowError):
        return 2 ** attempt


class KumoCloudError(HomeAssistantError):
    """Base exception for Kumo Cloud."""


class KumoCloudAuthError(KumoCloudError):
    """Authentication error."""


class KumoCloudConnectionError(KumoCloudError):
    """Connection error."""


class CommandRejected(KumoCloudConnectionError):
    """Expose only known command codes, never the cloud response."""

    def __init__(self, body: Any) -> None:
        error = body.get("error") if isinstance(body, dict) else None
        code = error.get("commands") if isinstance(error, dict) else error
        self.key = "command_rejected"
        if code == "invalidSpHeatIncrement":
            self.key = "heat_increment"
        elif code == "invalidSpCoolIncrement":
            self.key = "cool_increment"
        super().__init__("Cloud rejected the command")


class RateLimited(KumoCloudConnectionError):
    """The account's cooldown is too long to wait for. Nothing was sent."""

    def __init__(self) -> None:
        super().__init__("Cloud account rate limited")


class CommandSuperseded(KumoCloudError):
    """A command was not sent. It was no longer wanted when its turn came."""


class KumoCloudAPI:
    """Kumo Cloud API client."""

    def __init__(
        self, hass: HomeAssistant, on_token_update: Callable[[], None] | None = None
    ) -> None:
        """Initialize the API client."""
        self.hass = hass
        self.session = async_get_clientsession(hass)
        self.base_url = API_BASE_URL
        self.username: str | None = None
        self.access_token: str | None = None
        self.refresh_token: str | None = None
        self.token_expires_at: datetime | None = None
        self._on_token_update = on_token_update
        self._refresh_lock = asyncio.Lock()
        self._cooldowns: dict[str, float] = hass.data.setdefault(DOMAIN, {}).setdefault(
            "account_cooldowns", {}
        )
        self._token_generation = 0
        self._auth_failed = False
        self.clock = CloudClock()

    def _throttle(self, error: ClientResponseError, attempt: int) -> None:
        header = (error.headers or {}).get("Retry-After", "")
        delay = _retry_delay(header, attempt) + uniform(0.05, 0.35)
        account = (self.username or "").strip().casefold()
        self._cooldowns[account] = max(self._cooldowns.get(account, 0), monotonic() + delay)

    def _throttled(self) -> bool:
        account = (self.username or "").strip().casefold()
        return self._cooldowns.get(account, 0) > monotonic()

    async def _wait_for_account(self) -> None:
        """Honor long cooldowns by deferring work to the next poll."""
        deadline = monotonic() + 10
        account = (self.username or "").strip().casefold()
        while (delay := self._cooldowns.get(account, 0) - monotonic()) > 0:
            if self._cooldowns[account] > deadline:
                raise RateLimited
            await asyncio.sleep(delay)

    def _store_tokens(self, tokens: dict[str, Any]) -> None:
        """Publish and persist a complete token pair before another request runs."""
        if not isinstance(tokens, dict):
            raise KumoCloudConnectionError("Cloud returned an invalid token pair")
        access, refresh = tokens.get("access"), tokens.get("refresh")
        if (
            not isinstance(access, str)
            or not access
            or not isinstance(refresh, str)
            or not refresh
        ):
            raise KumoCloudConnectionError("Cloud returned an invalid token pair")
        self.access_token, self.refresh_token = access, refresh
        self.token_expires_at = datetime.now() + timedelta(
            seconds=TOKEN_REFRESH_INTERVAL
        )
        self._token_generation += 1
        self._auth_failed = False
        if self._on_token_update:
            self._on_token_update()

    async def login(self, username: str, password: str) -> dict[str, Any]:
        """Login to Kumo Cloud and return user data."""
        url = f"{self.base_url}/{API_VERSION}/login"
        headers = {
            "x-app-version": API_APP_VERSION,
            "Content-Type": "application/json",
        }
        data = {
            "username": username,
            "password": password,
            "appVersion": API_APP_VERSION,
        }

        self.username = username
        await self._wait_for_account()
        try:
            async with asyncio.timeout(30):
                async with self.session.post(
                    url, headers=headers, json=data
                ) as response:
                    if response.status in (401, 403):
                        raise KumoCloudAuthError("Invalid username or password")
                    response.raise_for_status()
                    result = await response.json()

                    self._store_tokens(result["token"])

                    return result

        except TimeoutError as err:
            raise KumoCloudConnectionError("Connection timeout") from err
        except ClientResponseError as err:
            if err.status in (401, 403):
                raise KumoCloudAuthError("Invalid credentials") from err
            if err.status == 429:
                self._throttle(err, 0)
            raise KumoCloudConnectionError(f"HTTP error: {err.status}") from err
        except KumoCloudError:
            raise
        except (ValueError, KeyError, TypeError) as err:
            raise KumoCloudConnectionError("Invalid login response") from err
        except Exception as err:
            raise KumoCloudConnectionError("Unexpected login error") from err

    @property
    def token_generation(self) -> int:
        """Count of stored token pairs; a rejected token names its generation."""
        return self._token_generation

    async def async_get_access_token(self) -> str:
        """Return a current access token, refreshing it first when it is near expiry."""
        await self._ensure_token_valid()
        if not self.access_token:
            raise KumoCloudAuthError("No access token available")
        return self.access_token

    async def refresh_access_token(self, *, generation: int | None = None) -> None:
        """Refresh once for concurrent callers using the same token generation."""
        if generation is None:
            generation = self._token_generation
        async with self._refresh_lock:
            if self._auth_failed:
                raise KumoCloudAuthError("Authentication requires reauthorization")
            if generation != self._token_generation:
                return
            try:
                await self._refresh_access_token()
            except KumoCloudAuthError:
                self._auth_failed = True
                raise

    async def _refresh_access_token(self) -> None:
        """Rotate tokens while holding the account refresh lock."""
        if not self.refresh_token:
            raise KumoCloudAuthError("No refresh token available")

        url = f"{self.base_url}/{API_VERSION}/refresh"
        headers = {
            "x-app-version": API_APP_VERSION,
            "Content-Type": "application/json",
        }
        data = {"refresh": self.refresh_token}

        try:
            for attempt in range(3):
                await self._wait_for_account()
                try:
                    async with asyncio.timeout(30):
                        async with self.session.post(
                            url, headers=headers, json=data
                        ) as response:
                            response.raise_for_status()
                            self._store_tokens(await response.json())
                            return
                except ClientResponseError as err:
                    if err.status != 429:
                        raise
                    self._throttle(err, attempt)
                    if attempt == 2:
                        raise
        except TimeoutError as err:
            raise KumoCloudConnectionError("Connection timeout during refresh") from err
        except ClientResponseError as err:
            if err.status in (401, 403):
                raise KumoCloudAuthError("Refresh token expired") from err
            raise KumoCloudConnectionError(
                f"HTTP error during refresh: {err.status}"
            ) from err
        except (aiohttp.ClientError, OSError) as err:
            raise KumoCloudConnectionError(
                "Connection error during refresh"
            ) from err
        except (ValueError, KeyError, TypeError) as err:
            raise KumoCloudConnectionError("Invalid token refresh response") from err

    async def _ensure_token_valid(self) -> None:
        """Ensure access token is valid, refresh if needed."""
        if self._auth_failed:
            raise KumoCloudAuthError("Authentication requires reauthorization")
        if not self.access_token:
            raise KumoCloudAuthError("No access token available")

        if (
            self.token_expires_at
            and datetime.now() + timedelta(seconds=TOKEN_EXPIRY_MARGIN)
            >= self.token_expires_at
        ):
            await self.refresh_access_token()

    async def _request(
        self,
        method: str,
        endpoint: str,
        data: dict[str, Any] | None = None,
        still_wanted: Callable[[], Awaitable[bool]] | None = None,
        started: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Recover a rejected token once, for both polls and commands."""
        await self._ensure_token_valid()
        for attempt in range(2):
            generation = self._token_generation
            try:
                return await self._request_with_retries(
                    method, endpoint, data, still_wanted, started
                )
            except KumoCloudAuthError:
                if attempt:
                    # Do not invalidate a newer token installed by another request.
                    if generation == self._token_generation:
                        self._auth_failed = True
                    raise
                await self.refresh_access_token(generation=generation)
        raise KumoCloudAuthError("Authentication failed")

    async def _request_with_retries(
        self,
        method: str,
        endpoint: str,
        data: dict[str, Any] | None,
        still_wanted: Callable[[], Awaitable[bool]] | None = None,
        started: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Retry reads and explicit throttling, never an ambiguous command timeout.

        still_wanted is asked right before each try, which can come after a cooldown.
        It may read the unit, and that read can run into the limit again: then it is
        asked again. `started` is called when an HTTP attempt does start, with nothing
        awaited between it and the request.
        """
        url = f"{self.base_url}/{API_VERSION}{endpoint}"
        headers = {
            "x-app-version": API_APP_VERSION,
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }

        max_retries = 2

        for attempt in range(max_retries + 1):
            for _ in range(3):
                await self._wait_for_account()
                if still_wanted and not await still_wanted():
                    raise CommandSuperseded("No longer wanted")
                if not self._throttled():
                    break
            else:  # Its reads, or other requests, ran into the limit again each time.
                raise RateLimited
            headers["Authorization"] = f"Bearer {self.access_token}"
            if started:
                started()
            sent_at = time.time()
            try:
                async with asyncio.timeout(30):
                    if method.upper() == "GET":
                        async with self.session.get(url, headers=headers) as response:
                            self.clock.note(response.headers, sent_at)
                            response.raise_for_status()
                            return await response.json()
                    elif method.upper() == "POST":
                        async with self.session.post(
                            url, headers=headers, json=data
                        ) as response:
                            self.clock.note(response.headers, sent_at)
                            if response.status in (400, 422):
                                try:
                                    body = await response.json()
                                except (aiohttp.ClientError, ValueError):
                                    body = None
                                raise CommandRejected(body)
                            response.raise_for_status()
                            if response.content_type == "application/json":
                                return await response.json()
                            return {}

            except TimeoutError as err:
                if method.upper() == "GET" and attempt < max_retries:
                    await asyncio.sleep(2**attempt + uniform(0.05, 0.35))
                    continue
                raise KumoCloudConnectionError("Request timeout") from err
            except ClientResponseError as err:
                if err.status in (401, 403):
                    raise KumoCloudAuthError("Authentication failed") from err
                if err.status == 429:
                    self._throttle(err, attempt)
                    if attempt < max_retries:
                        continue
                raise KumoCloudConnectionError(f"HTTP error: {err.status}") from err
            except ValueError:
                raise KumoCloudConnectionError("Invalid response from cloud") from None
            except (aiohttp.ClientError, OSError) as err:
                # Catches DNS failures (ClientConnectorDNSError), connection refused,
                # and other low-level socket errors that aren't ClientResponseError.
                raise KumoCloudConnectionError("Connection error") from err

    async def get_account_info(self) -> dict[str, Any]:
        """Get account information."""
        return await self._request("GET", "/accounts/me")

    async def get_sites(self) -> list[dict[str, Any]]:
        """Get list of sites."""
        return await self._request("GET", "/sites/")

    async def get_zones(self, site_id: str) -> list[dict[str, Any]]:
        """Get list of zones for a site."""
        return await self._request("GET", f"/sites/{site_id}/zones")

    async def get_device_details(self, device_serial: str) -> dict[str, Any]:
        """Get device details."""
        return await self._request("GET", f"/devices/{device_serial}")

    async def get_device_profile(self, device_serial: str) -> list[dict[str, Any]]:
        """Get device profile information."""
        return await self._request("GET", f"/devices/{device_serial}/profile")

    async def get_wireless_sensor(self, device_serial: str) -> dict[str, Any] | None:
        """Get wireless sensor data (battery, temperature, humidity, rssi).

        Returns None if the device has no wireless sensor attached.
        Endpoint: GET /v3/devices/{deviceSerial}/sensor
        """
        try:
            return await self._request("GET", f"/devices/{device_serial}/sensor")
        except KumoCloudConnectionError as err:
            if "404" in str(err):
                return None
            raise

    async def get_device_status(self, device_serial: str) -> dict[str, Any] | None:
        """Get device status (firmware version, WiFi signal, router info).

        Endpoint: GET /v3/devices/{deviceSerial}/status
        Returns: firmwareVersion, routerSsid, routerRssi, autoModeDisable,
                 roomTempDisplayOffset, modeHeat, modeDry, cryptoSerial, etc.
        """
        try:
            return await self._request("GET", f"/devices/{device_serial}/status")
        except KumoCloudConnectionError as err:
            if "404" in str(err):
                return None
            raise

    async def get_zone_notification_preferences(
        self, zone_id: str
    ) -> dict[str, Any] | None:
        """Get zone notification preferences (filter reminders, alert settings).

        Endpoint: GET /v3/zones/{zoneId}/notification-preferences
        Returns: filterDirtyReminderInterval, filterDirtyReminderLastSent,
                 sensorLowBattery, sensorSignalLost, lowTemp, highTemp, etc.
        """
        try:
            return await self._request(
                "GET", f"/zones/{zone_id}/notification-preferences"
            )
        except KumoCloudConnectionError as err:
            if "404" in str(err):
                return None
            raise

    async def send_command(
        self,
        device_serial: str,
        commands: dict[str, Any],
        still_wanted: Callable[[], Awaitable[bool]],
        started: Callable[[], None],
    ) -> dict[str, Any]:
        """Send command to device.

        Both are required. still_wanted is asked right before each HTTP attempt, after
        any cooldown or token refresh, so that nothing goes out that is no longer
        wanted. started is called when an attempt does go out, and only then: one
        that was let through can still wait for a cooldown its read ran into.
        """
        data = {"deviceSerial": device_serial, "commands": commands}
        response = await self._request(
            "POST", "/devices/send-command", data, still_wanted, started
        )
        if isinstance(response, dict) and (
            response.get("success") is False
            or response.get("error")
            or response.get("errors")
        ):
            raise CommandRejected(response)
        return response
