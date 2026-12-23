import asyncio
import aiohttp
import logging
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from .const import (
    DOMAIN,
    CONF_ATHER_TOKEN,
    CONF_ATHER_REFRESH_TOKEN,
    CONF_SCOOTER_UUID,
    CONF_VIN,
    BASE_URL,
    WS_ENDPOINT,
    REFRESH_URL,
    REFRESH_CLIENT_ID,
    HEADERS_BASE,
)

_LOGGER = logging.getLogger(__name__)

PLATFORMS = ["sensor", "binary_sensor", "device_tracker", "button", "switch"]

# Cap on consecutive refresh attempts within a single WS reconnect loop, so that
# if the WS gateway rejects even a freshly-refreshed token for some unrelated
# reason, we don't burn through refresh-token rotations in a tight loop.
MAX_CONSECUTIVE_REFRESH_ATTEMPTS = 3


async def async_refresh_ather_token(hass: HomeAssistant, entry: ConfigEntry, coordinator: "AtherDataCoordinator") -> bool:
    """Exchange the stored refresh token for a new access/refresh token pair.

    Ather's refresh tokens are single-use (rotated on every call): a reused
    token returns HTTP 200 with a sentinel {"access_token": "ALREADY_ISSUED", ...}
    body rather than a clean error, so that case is treated as a failure here.
    On success, both the config entry and the live coordinator are updated.
    """
    refresh_token = entry.data.get(CONF_ATHER_REFRESH_TOKEN)
    if not refresh_token:
        _LOGGER.warning("No Ather refresh token stored; cannot refresh token.")
        return False

    session = async_get_clientsession(hass)
    headers = {k: v for k, v in HEADERS_BASE.items() if k != "Accept-Encoding"}
    headers["Content-Type"] = "application/json"
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": REFRESH_CLIENT_ID,
    }

    try:
        async with session.post(REFRESH_URL, json=payload, headers=headers, timeout=10) as resp:
            status = resp.status
            try:
                body = await resp.json(content_type=None)
            except Exception:
                body = {}
    except Exception as err:
        _LOGGER.error("Ather token refresh request failed: %s", err)
        return False

    if status != 200:
        _LOGGER.error("Ather token refresh failed. Status: %s, body: %s", status, body)
        return False

    new_access = body.get("access_token")
    new_refresh = body.get("refresh_token")

    if not new_access or not new_refresh or new_access == "ALREADY_ISSUED" or new_refresh == "ALREADY_ISSUED":
        _LOGGER.error("Ather token refresh returned an unusable response: %s", body)
        return False

    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, CONF_ATHER_TOKEN: new_access, CONF_ATHER_REFRESH_TOKEN: new_refresh},
    )
    coordinator.token = new_access
    _LOGGER.info("Successfully refreshed Ather access token.")
    return True


class AtherDataCoordinator:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        self.hass = hass
        self.entry = entry
        self.data = {
            "telemetry.bike": {},
            "telemetry.charging": {},
            "telemetry.tpms": {},
            "scooters.remote_charging": {},
            "scooters.ping_my_scooter": {},
            "scooters.remote_shutdown": {},
            "app.ather_stack_features": {}
        }
        self.last_synced_time = 0
        self.vin = entry.data[CONF_VIN]
        self.scooter_uuid = entry.data[CONF_SCOOTER_UUID]
        self.token = entry.data[CONF_ATHER_TOKEN]
        self.signal_name = f"{DOMAIN}_update_{self.vin}"

    async def async_send_shadow_command(self, shadow_key: str, shadow_payload: dict) -> bool:
        """Send a mutation command to the Ather Device Shadow endpoint."""
        session = async_get_clientsession(self.hass)
        url = f"{BASE_URL}/api/v1/devices/shadows/scooters?uuid={self.scooter_uuid}"

        payload = {
            "state": {
                "desired": {
                    shadow_key: shadow_payload
                }
            },
            "request_id": f"ma_{self.scooter_uuid}"
        }

        for attempt in range(2):
            headers = HEADERS_BASE.copy()
            headers["Authorization"] = f"Bearer {self.token}"

            try:
                async with session.post(url, json=payload, headers=headers, timeout=10) as resp:
                    if resp.status == 200:
                        _LOGGER.info("Successfully executed %s command for Ather scooter", shadow_key)
                        return True
                    if resp.status in (401, 403) and attempt == 0:
                        _LOGGER.warning("Ather shadow command got %s; attempting token refresh", resp.status)
                        if await async_refresh_ather_token(self.hass, self.entry, self):
                            continue
                    _LOGGER.error("Failed to execute %s. Status code: %s", shadow_key, resp.status)
                    return False
            except Exception as err:
                _LOGGER.error("Error executing %s command: %s", shadow_key, err)
                return False
        return False

    def update_data(self, delta_data):
        bike_data = delta_data.get("telemetry.bike", {})
        new_timestamp = bike_data.get("last_synced_time")
        if new_timestamp:
            try:
                ts = int(new_timestamp)
                if ts < self.last_synced_time:
                    _LOGGER.debug("Dropped stale Ather telemetry packet. TS: %s < %s", ts, self.last_synced_time)
                    return
                self.last_synced_time = ts
            except (ValueError, TypeError):
                pass

        for parent_key, child_dict in delta_data.items():
            if parent_key in self.data and isinstance(child_dict, dict):
                self.data[parent_key].update(child_dict)

        async_dispatcher_send(self.hass, self.signal_name)

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    hass.data.setdefault(DOMAIN, {})
    coordinator = AtherDataCoordinator(hass, entry)
    hass.data[DOMAIN][entry.entry_id] = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    coordinator.loop_task = hass.loop.create_task(ather_websocket_loop(hass, entry, coordinator))
    return True

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator = hass.data[DOMAIN][entry.entry_id]
        coordinator.loop_task.cancel()
        hass.data[DOMAIN].pop(entry.entry_id)
    return unload_ok

async def ather_websocket_loop(hass: HomeAssistant, entry: ConfigEntry, coordinator: AtherDataCoordinator):
    session = async_get_clientsession(hass)
    uuid = entry.data[CONF_SCOOTER_UUID]

    url = f"{WS_ENDPOINT}?uuid={uuid}"
    consecutive_refresh_attempts = 0

    while True:
        headers = HEADERS_BASE.copy()
        headers["Authorization"] = f"Bearer {coordinator.token}"

        try:
            async with session.ws_connect(url, headers=headers, heartbeat=30) as ws:
                _LOGGER.info("Connected to Ather WebSocket!")
                consecutive_refresh_attempts = 0
                await ws.send_json({
                    "paths": [
                        "telemetry.bike",
                        "telemetry.charging",
                        "telemetry.tpms",
                        "app.ather_stack_features"
                    ]
                })

                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        data = msg.json()
                        coordinator.update_data(data)
                    elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                        _LOGGER.warning("Ather WebSocket closed. Code: %s", ws.close_code)
                        if ws.close_code in [401, 403, 4000, 4001]:
                            if consecutive_refresh_attempts < MAX_CONSECUTIVE_REFRESH_ATTEMPTS:
                                consecutive_refresh_attempts += 1
                                _LOGGER.warning(
                                    "Ather WebSocket closed with auth error (%s); attempting token refresh (%s/%s)",
                                    ws.close_code, consecutive_refresh_attempts, MAX_CONSECUTIVE_REFRESH_ATTEMPTS,
                                )
                                if await async_refresh_ather_token(hass, entry, coordinator):
                                    break
                            _LOGGER.error("Ather token refresh failed or exhausted retries. Triggering HA Re-Auth.")
                            entry.async_start_reauth(hass)
                            return
                        break
        except aiohttp.WSServerHandshakeError as e:
            _LOGGER.error("WebSocket Handshake Error (Status %s). Token might be expired.", e.status)
            if e.status in [401, 403]:
                if consecutive_refresh_attempts < MAX_CONSECUTIVE_REFRESH_ATTEMPTS:
                    consecutive_refresh_attempts += 1
                    _LOGGER.warning(
                        "Attempting Ather token refresh after WS handshake %s (%s/%s)",
                        e.status, consecutive_refresh_attempts, MAX_CONSECUTIVE_REFRESH_ATTEMPTS,
                    )
                    if await async_refresh_ather_token(hass, entry, coordinator):
                        continue
                _LOGGER.error("Ather token refresh failed or exhausted retries. Triggering HA Re-Auth.")
                entry.async_start_reauth(hass)
                return
            await asyncio.sleep(10)
        except Exception as e:
            _LOGGER.debug("Ather WebSocket connection broke: %s. Reconnecting in 10s...", e)
            await asyncio.sleep(10)
