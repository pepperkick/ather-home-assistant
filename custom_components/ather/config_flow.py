import base64
import hashlib
import logging
import secrets

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from .const import DOMAIN, CONF_PHONE, CONF_ATHER_TOKEN, CONF_SCOOTER_UUID, CONF_VIN, CONF_MODEL, BASE_URL, HEADERS_BASE

_LOGGER = logging.getLogger(__name__)

# Ather retired /auth/v2/generate-login-otp (HTTP 410 "Outdated App version") in Oct 2026.
# The current app logs in with a PKCE flow on these two endpoints.
GENERATE_OTP_URL = f"{BASE_URL}/api/v2/req/8h91"
VERIFY_OTP_URL = f"{BASE_URL}/api/v2/req/8h71"
LOGIN_HEADERS = {
    "Source": "ATHER_APP/13.6.0",
    "X-Platform": "android",
    "X-Platform-Version": "14",
    "X-Device-Info": "Google Pixel 8 Pro",
    "X-App-Name": "Ather",
    "X-App-Version": "13.6.0",
    "User-Agent": "okhttp/4.12.0",
    "Accept": "application/json",
    "Content-Type": "application/json",
    "X-Android-Package": "com.athermobileapp",
    "X-Android-Cert": "385607f06926ced3c0630914bc6b78ac2ba99211",
}


def _pkce_pair():
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _pick(data, *keys):
    """Return the first non-empty key from data or data['data']."""
    for src in (data, data.get("data") if isinstance(data.get("data"), dict) else {}):
        for k in keys:
            if src.get(k):
                return str(src[k])
    return None


class AtherConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    def __init__(self):
        self.phone = None
        self.country_code = "IN"
        self.verifier = None

    async def async_step_user(self, user_input=None):
        """Step 1: Ask for Phone Number, request an OTP (PKCE)."""
        errors = {}
        if user_input is not None:
            self.phone = "".join(c for c in str(user_input[CONF_PHONE]) if c.isdigit())[-10:]
            session = async_get_clientsession(self.hass)
            self.verifier, challenge = _pkce_pair()
            base = {"contact_no": self.phone, "country_code": self.country_code,
                    "code_challenge": challenge, "code_challenge_method": "S256"}
            try:
                payload = {**base, "notification_medium": {"whatsapp": False, "sms": True}}
                async with session.post(GENERATE_OTP_URL, json=payload, headers=LOGIN_HEADERS, timeout=15) as resp:
                    text = await resp.text()
                    if resp.status == 200:
                        _LOGGER.info("Ather OTP requested: %s", text[:200])
                        return await self.async_step_otp()
                    _LOGGER.error("Ather OTP request failed (HTTP %s): %s", resp.status, text[:300])
                errors["base"] = "api_error"
            except Exception as e:
                _LOGGER.error("Connection error during OTP generation: %s", e)
                errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema({vol.Required(CONF_PHONE, default=self.phone or ""): str}),
            errors=errors
        )

    async def async_step_otp(self, user_input=None):
        """Step 2: Verify OTP with the PKCE verifier, fetch token, resolve scooter."""
        errors = {}
        if user_input is not None:
            otp = str(user_input["otp"]).strip()
            session = async_get_clientsession(self.hass)
            payload = {
                "contact_no": self.phone,
                "country_code": self.country_code,
                "userOtp": otp,
                "is_mobile_login": True,
                "grant_type": "authorization_code",
                "client_id": "ather-app",
                "code_verifier": self.verifier,
            }
            try:
                async with session.post(VERIFY_OTP_URL, json=payload, headers=LOGIN_HEADERS, timeout=15) as resp:
                    text = await resp.text()
                    if resp.status != 200:
                        _LOGGER.error("Ather OTP verify failed (HTTP %s): %s", resp.status, text[:300])
                        errors["base"] = "invalid_otp" if resp.status in (400, 401, 403) else "api_error"
                    else:
                        data = await resp.json(content_type=None)
                        ather_token = _pick(data, "access_token", "token", "accessToken", "authToken", "auth_token") if isinstance(data, dict) else None
                        if not ather_token:
                            _LOGGER.error("Ather OTP verify: no token in response keys %s", list(data) if isinstance(data, dict) else type(data))
                            errors["base"] = "invalid_otp"
                        else:
                            return await self._finish(session, ather_token)
            except Exception as e:
                _LOGGER.error("Connection error during OTP verification: %s", e)
                errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="otp",
            data_schema=vol.Schema({vol.Required("otp"): str}),
            errors=errors
        )

    async def _finish(self, session, ather_token):
        auth_headers = HEADERS_BASE.copy()
        auth_headers["Authorization"] = f"Bearer {ather_token}"

        async with session.get(f"{BASE_URL}/api/v2/auth/user/scooters/firebase-dbs", headers=auth_headers, timeout=15) as shard_resp:
            if shard_resp.status != 200:
                _LOGGER.error("Ather scooter list failed (HTTP %s): %s", shard_resp.status, (await shard_resp.text())[:300])
                return self.async_show_form(step_id="otp", data_schema=vol.Schema({vol.Required("otp"): str}), errors={"base": "api_error"})
            scooters = (await shard_resp.json(content_type=None)).get("shardDetails", [])

        if not scooters:
            return self.async_abort(reason="no_scooters_found")
        if len(scooters) > 1:
            _LOGGER.warning("Multiple scooters detected. Setting up primary: %s", scooters[0].get("scooter"))
        scooter_uuid = scooters[0].get("scooter_uuid")

        async with session.get(f"{BASE_URL}/api/v1/devices/shadows/scooters/properties", headers=auth_headers, params={"uuid": scooter_uuid, "state": "reported"}, timeout=15) as props_resp:
            if props_resp.status != 200:
                _LOGGER.error("Ather scooter properties failed (HTTP %s)", props_resp.status)
                return self.async_show_form(step_id="otp", data_schema=vol.Schema({vol.Required("otp"): str}), errors={"base": "api_error"})
            props = (await props_resp.json(content_type=None)).get("data", {})
            vin = props.get("vin", "Unknown_VIN")
            scooter_model = props.get("model_type", "EV Scooter").strip()

        data = {
            CONF_PHONE: self.phone,
            CONF_ATHER_TOKEN: ather_token,
            CONF_SCOOTER_UUID: scooter_uuid,
            CONF_VIN: vin,
            CONF_MODEL: scooter_model
        }
        existing_entry = await self.async_set_unique_id(vin)
        if existing_entry:
            self.hass.config_entries.async_update_entry(existing_entry, data=data)
            self.hass.async_create_task(self.hass.config_entries.async_reload(existing_entry.entry_id))
            return self.async_abort(reason="reauth_successful")

        return self.async_create_entry(title=f"Ather {scooter_model} ({vin})", data=data)

    async def async_step_reauth(self, entry_data):
        self.phone = entry_data.get(CONF_PHONE)
        return await self.async_step_user()

    async def async_step_reconfigure(self, user_input=None):
        entry = self.hass.config_entries.async_get_entry(self.context.get("entry_id"))
        self.phone = entry.data.get(CONF_PHONE) if entry else None
        return await self.async_step_user()
