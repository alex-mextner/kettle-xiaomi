"""Connection + polling coordinator for the Yunmi kettle."""
from __future__ import annotations

import asyncio
import logging
import time

from bleak import BleakClient
from bleak_retry_connector import establish_connection

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    CONF_MAC,
    CONF_TOKEN,
    DOMAIN,
    DURATION_UNIT_MIN,
    PROFILE_COUNT,
    PROP_ACTIVE_PROFILE,
    PROP_CURRENT_TEMP,
    PROP_ERR_STATE,
    PROP_KEEPWARM_SWITCH,
    PROP_KEEPWARM_MODE,
    PROP_KEEPWARM_REMAINING,
    PROP_PROFILE_DURATION,
    PROP_PROFILE_TEMP,
    PROP_STATUS,
    VTYPE_U8,
)
from .protocol import YunmiKettle

_LOGGER = logging.getLogger(__name__)

# Every BLE connect + login makes the kettle beep, so the coordinator never polls on a timer and
# never reconnects on its own. It connects when something asks for a refresh (first setup, the
# cutoff logic calling homeassistant.update_entity while a boil is running), keeps that one session
# for as long as refreshes keep coming, and disconnects once when they stop.
IDLE_DISCONNECT_S = 60
# Refreshes closer together than this are a burst (a boil being watched): read temperature only.
BURST_GAP_S = 15
# During a burst the status is read together with the temperature on every Nth poll only.
STATUS_EVERY = 5

# Healthy reads take ~0.35 s per property; connect + login about 5 s. A session that stops answering
# never recovers on its own (measured 2026-10-23: it goes silent 5-10 s after login while the link
# still looks up), so a late reply is not worth waiting for.
CONNECT_TIMEOUT = 40
BURST_READ_TIMEOUT = 4
FULL_READ_TIMEOUT = 12
BURST_COLLECT = 2.0

# Minimum gap between on-demand refreshes (update_entity); the poll itself takes about a second.
REFRESH_COOLDOWN = 0.5

# After a session failed, refuse new connects for this long, so a caller polling every second
# cannot turn one dead session into a login (beep) per second.
RECONNECT_BACKOFF_S = 5


class YunmiKettleCoordinator(DataUpdateCoordinator[dict]):
    """Owns the BLE session; reads status/temp on demand; sends commands."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.entry = entry
        self.address: str = entry.data[CONF_MAC]
        self._token = bytes.fromhex(entry.data[CONF_TOKEN])
        super().__init__(
            hass, _LOGGER, name=f"{DOMAIN}_{self.address}",
            update_interval=None,
            # The default 10 s cooldown swallowed homeassistant.update_entity calls made every second
            # while heating (the extra requests returned at once with the old value).
            request_refresh_debouncer=Debouncer(
                hass, _LOGGER, cooldown=REFRESH_COOLDOWN, immediate=True
            ),
        )
        self._client: BleakClient | None = None
        self._dev: YunmiKettle | None = None
        self._session_lock = asyncio.Lock()
        # One read at a time: subscribe_and_read() clears the shared inbox, so overlapping polls
        # would eat each other's replies and both would time out.
        self._poll_lock = asyncio.Lock()
        self._last_poll = float("-inf")
        self._no_connect_before = 0.0
        self._burst_polls = 0
        self._idle_timer: asyncio.TimerHandle | None = None
        self._closing = False

    async def _ensure_session(self) -> YunmiKettle:
        async with self._session_lock:
            dev = await self._ensure_session_locked()
        self._arm_idle_disconnect()
        return dev

    async def _ensure_session_locked(self) -> YunmiKettle:
        if self._closing:
            raise UpdateFailed("coordinator is shutting down")
        if self._dev and self._client and self._client.is_connected:
            return self._dev
        if time.monotonic() < self._no_connect_before:
            raise UpdateFailed("backing off after a failed session")
        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if not ble_device:
            raise UpdateFailed(f"{self.address} not in range of any Bluetooth adapter/proxy")
        client = await establish_connection(
            BleakClient, ble_device, self.address, disconnected_callback=self._on_disconnected
        )
        dev = YunmiKettle(client, self._token)
        try:
            await dev.start()
            await dev.login()
        except BaseException:
            # never keep a half-authenticated session: a retry would reuse it (KeyError 'app_key')
            # and a stale client blocks the next real login
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                pass
            raise
        self._client, self._dev = client, dev
        if self._closing:  # the entry was unloaded while this connect was in flight
            await self._drop()
            raise UpdateFailed("coordinator is shutting down")
        return dev

    def _on_disconnected(self, client: BleakClient) -> None:
        # Only forget the session; the next refresh request connects again. No background reconnect:
        # every login makes the kettle beep, and nobody is watching it while idle.
        if client is self._client:
            _LOGGER.debug("kettle link dropped")
            self._client = None
            self._dev = None

    def _arm_idle_disconnect(self) -> None:
        if self._idle_timer:
            self._idle_timer.cancel()
        if not self._closing:
            self._idle_timer = self.hass.loop.call_later(
                IDLE_DISCONNECT_S, lambda: self.hass.async_create_task(self._idle_disconnect())
            )

    async def _idle_disconnect(self) -> None:
        if not self._client:
            return
        if self._poll_lock.locked() or self._session_lock.locked():
            self._arm_idle_disconnect()  # busy right now: look again later
            return
        _LOGGER.debug("no refresh for %s s, disconnecting", IDLE_DISCONNECT_S)
        await self._drop()

    @staticmethod
    async def _read(dev: YunmiKettle, burst: bool, with_status: bool) -> dict:
        if burst:
            # Watching a boil: temperature only (one request), the status every STATUS_EVERY polls.
            pairs = [PROP_STATUS, PROP_CURRENT_TEMP] if with_status else [PROP_CURRENT_TEMP]
            return await dev.subscribe_and_read(collect=BURST_COLLECT, pairs=pairs)
        return await dev.subscribe_and_read()

    async def _poll(self) -> dict:
        now = time.monotonic()
        burst = now - self._last_poll < BURST_GAP_S
        self._burst_polls = self._burst_polls + 1 if burst else 0
        self._last_poll = now
        # Connecting and logging in (about 5 s) must not eat the read's time budget.
        dev = await asyncio.wait_for(self._ensure_session(), CONNECT_TIMEOUT)
        res = await asyncio.wait_for(
            self._read(dev, burst, self._burst_polls % STATUS_EVERY == 0),
            BURST_READ_TIMEOUT if burst else FULL_READ_TIMEOUT,
        )
        if PROP_CURRENT_TEMP not in res:
            # Carrying the previous temperature over would present a stale value as fresh.
            raise UpdateFailed("no temperature in the kettle's reply")
        # In a burst the status is read every STATUS_EVERY polls only, so it can lag by that many
        # polls; the temperature (the value that decides the cutoff) is always from this reply.
        data: dict = dict(self.data or {})
        data["fresh_at"] = dt_util.utcnow()
        data["current_temp"] = res[PROP_CURRENT_TEMP]
        if PROP_STATUS in res:
            data["status"] = res[PROP_STATUS]
        if PROP_KEEPWARM_SWITCH in res:
            data["keepwarm"] = res[PROP_KEEPWARM_SWITCH]
        if PROP_ACTIVE_PROFILE in res:
            data["active_profile"] = res[PROP_ACTIVE_PROFILE]
        for key, prop in (
            ("err_state", PROP_ERR_STATE),
            ("keepwarm_mode", PROP_KEEPWARM_MODE),
            ("keepwarm_remaining", PROP_KEEPWARM_REMAINING),
        ):
            if prop in res:
                data[key] = res[prop]
        for n in range(1, PROFILE_COUNT + 1):
            if PROP_PROFILE_TEMP(n) in res:
                data[f"profile_temp_{n}"] = res[PROP_PROFILE_TEMP(n)]
            if PROP_PROFILE_DURATION(n) in res:
                data[f"profile_duration_{n}"] = res[PROP_PROFILE_DURATION(n)] * DURATION_UNIT_MIN
        # active profile's temp, for the "current keep-warm temp" number
        active = data.get("active_profile", 0)
        if f"profile_temp_{active + 1}" in data:
            data["profile_temp"] = data[f"profile_temp_{active + 1}"]
        return data

    async def _async_update_data(self) -> dict:
        """Read once; a session that does not answer is dropped, the next request reconnects.

        There is no retry on the dead session and no background reconnect: every login makes the
        kettle beep (measured 2026-10-22), so a new one happens only when a refresh asks for it.
        """
        async with self._poll_lock:
            try:
                return await self._poll()
            except Exception as err:  # noqa: BLE001
                if isinstance(err, asyncio.TimeoutError):
                    err = UpdateFailed("poll timed out")
                _LOGGER.warning("poll failed (%s), dropping the session", err)
                self._no_connect_before = time.monotonic() + RECONNECT_BACKOFF_S
                await self._drop()
                raise UpdateFailed(str(err)) from err
            finally:
                self._arm_idle_disconnect()

    async def _drop(self) -> None:
        client, self._client, self._dev = self._client, None, None
        if client:
            try:
                await asyncio.wait_for(client.disconnect(), 5)
            except Exception:  # noqa: BLE001
                pass

    async def async_shutdown(self) -> None:  # type: ignore[override]
        self._closing = True
        if self._idle_timer:
            self._idle_timer.cancel()
        await super().async_shutdown()
        await self._drop()

    # --- commands used by entities ---

    def _apply(self, echo: dict, extra: dict | None = None) -> None:
        """Fold the device's post-set echo (op 0x04) + optimistic values into data."""
        data = dict(self.data or {})
        data.update(extra or {})
        for (siid, piid), val in echo.items():
            if (siid, piid) == PROP_CURRENT_TEMP:
                data["current_temp"] = val
            elif (siid, piid) == PROP_STATUS:
                data["status"] = val
            elif (siid, piid) == PROP_KEEPWARM_SWITCH:
                data["keepwarm"] = val
            elif (siid, piid) == PROP_ACTIVE_PROFILE:
                data["active_profile"] = val
            elif siid == 5 and 1 <= piid <= PROFILE_COUNT:
                data[f"profile_temp_{piid}"] = val
            elif siid == 5 and 6 <= piid <= 5 + PROFILE_COUNT:
                data[f"profile_duration_{piid - 5}"] = val * DURATION_UNIT_MIN
        active = data.get("active_profile", 0)
        if f"profile_temp_{active + 1}" in data:
            data["profile_temp"] = data[f"profile_temp_{active + 1}"]
        self.async_set_updated_data(data)

    async def _set(self, prop: tuple[int, int], value: int) -> dict:
        """Write one property under the poll lock, bounded like a poll."""
        async with self._poll_lock:
            dev = await asyncio.wait_for(self._ensure_session(), CONNECT_TIMEOUT)
            return await asyncio.wait_for(
                dev.set_property(*prop, value, VTYPE_U8), FULL_READ_TIMEOUT
            )

    async def async_set_profile_temp(self, profile: int, temp: int) -> None:
        """profile is 1-based."""
        echo = await self._set(PROP_PROFILE_TEMP(profile), int(temp))
        self._apply(echo, {f"profile_temp_{profile}": int(temp)})

    async def async_set_profile_duration(self, profile: int, minutes: int) -> None:
        """profile is 1-based; minutes is rounded to the device's 30-min units."""
        raw = max(1, round(int(minutes) / DURATION_UNIT_MIN))
        echo = await self._set(PROP_PROFILE_DURATION(profile), raw)
        self._apply(echo, {f"profile_duration_{profile}": raw * DURATION_UNIT_MIN})

    async def async_set_active_profile(self, profile: int) -> None:
        """profile is 1-based; on-device selector is 0-based."""
        echo = await self._set(PROP_ACTIVE_PROFILE, profile - 1)
        self._apply(echo, {"active_profile": profile - 1})

    async def async_set_keepwarm(self, on: bool) -> None:
        echo = await self._set(PROP_KEEPWARM_SWITCH, 1 if on else 0)
        self._apply(echo, {"keepwarm": 1 if on else 0})
