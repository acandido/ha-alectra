"""The Alectra Green Button integration."""

from __future__ import annotations

import logging
import secrets
import time

from aiohttp import web

from homeassistant.components import webhook
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_entry_oauth2_flow

from .api import AlectraApiClient
from .auth import AlectraOAuth2Implementation
from .const import (
    CONF_API_URL,
    CONF_SUBSCRIPTION_URI,
    CONF_WEBHOOK_ID,
    DEFAULT_API_URL,
    DEFAULT_WEBHOOK_ID,
    DOMAIN,
)
from .coordinator import AlectraCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.SENSOR]

type AlectraConfigEntry = ConfigEntry[AlectraCoordinator]

_WEBHOOK_COOLDOWN = 300  # Minimum seconds between webhook-triggered refreshes
_last_webhook_refresh: float = 0


async def async_setup_entry(hass: HomeAssistant, entry: AlectraConfigEntry) -> bool:
    """Set up Alectra Green Button from a config entry."""
    config_entry_oauth2_flow.async_register_implementation(
        hass,
        DOMAIN,
        AlectraOAuth2Implementation(hass),
    )

    implementation = await config_entry_oauth2_flow.async_get_config_entry_implementation(
        hass, entry
    )
    session = config_entry_oauth2_flow.OAuth2Session(hass, entry, implementation)

    subscription_uri = entry.data.get(CONF_SUBSCRIPTION_URI, "")
    api_url = entry.data.get(CONF_API_URL, DEFAULT_API_URL)

    _LOGGER.debug("Subscription URI: %s", subscription_uri)
    _LOGGER.debug("API URL: %s", api_url)

    if not subscription_uri:
        _LOGGER.error(
            "No subscription URI configured. "
            "The OAuth token response should have included a resourceURI"
        )
        return False

    # Migrate predictable webhook ID to a random one
    webhook_id = entry.data.get(CONF_WEBHOOK_ID)
    if not webhook_id or webhook_id == DEFAULT_WEBHOOK_ID:
        webhook_id = secrets.token_hex(16)
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_WEBHOOK_ID: webhook_id}
        )
        _LOGGER.info("Migrated webhook ID to random value")

    client = AlectraApiClient(session, subscription_uri, api_url)
    coordinator = AlectraCoordinator(hass, client, entry)

    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator

    webhook.async_register(
        hass,
        DOMAIN,
        "Alectra Green Button",
        webhook_id,
        _handle_webhook,
        allowed_methods=["POST"],
    )
    _LOGGER.debug(
        "Alectra Green Button webhook registered at: %s",
        webhook.async_generate_url(hass, webhook_id),
    )

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: AlectraConfigEntry) -> bool:
    """Unload an Alectra Green Button config entry."""
    webhook_id = entry.data.get(CONF_WEBHOOK_ID, DEFAULT_WEBHOOK_ID)
    webhook.async_unregister(hass, webhook_id)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _handle_webhook(
    hass: HomeAssistant, webhook_id: str, request: web.Request
) -> web.Response:
    """Handle incoming Green Button push notification."""
    global _last_webhook_refresh  # noqa: PLW0603
    now = time.monotonic()
    if now - _last_webhook_refresh < _WEBHOOK_COOLDOWN:
        _LOGGER.debug("Webhook cooldown active, ignoring notification")
        return web.Response(status=429, text="Too soon")

    try:
        body = await request.text()
        _LOGGER.debug(
            "Received Green Button notification (webhook_id=%s): %s",
            webhook_id,
            body[:500],
        )
    except Exception:
        _LOGGER.exception("Error reading webhook body")
        return web.Response(status=400)

    _last_webhook_refresh = now

    for entry in hass.config_entries.async_entries(DOMAIN):
        coordinator = getattr(entry, "runtime_data", None)
        if isinstance(coordinator, AlectraCoordinator):
            _LOGGER.debug(
                "Green Button notification received, triggering data refresh "
                "for entry %s",
                entry.entry_id,
            )
            await coordinator.async_request_refresh()

    return web.Response(status=200, text="OK")
