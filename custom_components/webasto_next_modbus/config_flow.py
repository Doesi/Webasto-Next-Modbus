"""Config and options flow for the Webasto Next Modbus integration."""

from __future__ import annotations

import ipaddress
import logging
import re
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.modbus import async_get_temporary_unit
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from modbus_connection import ModbusTcpParams

from .const import (
    CONF_CHARGING_CONTROL,
    CONF_MODBUS_ENABLED,
    CONF_MODEL,
    CONF_NAME,
    CONF_REST_ENABLED,
    CONF_REST_HOST,
    CONF_REST_PASSWORD,
    CONF_REST_USERNAME,
    CONF_SCAN_INTERVAL,
    CONF_UNIT_ID,
    CONF_VARIANT,
    DEFAULT_MODBUS_ENABLED,
    DEFAULT_MODEL,
    DEFAULT_PORT,
    DEFAULT_REST_USERNAME,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_UNIT_ID,
    DEFAULT_VARIANT,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    MODEL_LABELS,
    MODEL_UNITE,
    VARIANT_LABELS,
    get_readable_registers,
    rest_host,
)
from .hub import ModbusBridge, WebastoModbusError
from .rest_client import AuthenticationError, RestClient, RestClientError

_LOGGER = logging.getLogger(__name__)

# One or more DNS labels: letters, digits and hyphens, no hyphen at either end.
_HOSTNAME_RE = re.compile(
    r"(?=.{1,253}\.?\Z)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*\.?"
)


def _is_valid_rest_host(value: str) -> bool:
    """Return True for a bare hostname or IP address (no scheme, port or path)."""
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return _HOSTNAME_RE.fullmatch(value) is not None
    return True


class WebastoConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a Webasto Next Modbus config flow."""

    VERSION = 1
    MINOR_VERSION = 3

    async def async_step_user(
        self, user_input: Mapping[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Choose whether this wallbox is accessed through Modbus or REST only."""

        if user_input is not None:
            # Keep accepting the legacy direct Modbus submission shape.
            if CONF_HOST in user_input:
                return await self.async_step_modbus(user_input)
            if bool(user_input[CONF_MODBUS_ENABLED]):
                return await self.async_step_modbus()
            return await self.async_step_rest()

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_MODBUS_ENABLED, default=DEFAULT_MODBUS_ENABLED
                    ): bool
                }
            ),
        )

    async def async_step_rest(
        self, user_input: Mapping[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Configure a wallbox without creating or probing a Modbus connection."""

        errors: dict[str, str] = {}
        if user_input is not None:
            host = str(user_input[CONF_REST_HOST]).strip()
            username = str(
                user_input.get(CONF_REST_USERNAME, DEFAULT_REST_USERNAME)
            ).strip()
            password = str(user_input.get(CONF_REST_PASSWORD, ""))
            model = str(user_input.get(CONF_MODEL, DEFAULT_MODEL))
            if not _is_valid_rest_host(host):
                errors[CONF_REST_HOST] = "invalid_rest_host"
            else:
                try:
                    await _async_validate_rest(self.hass, host, username, password, model)
                except AuthenticationError:
                    errors["base"] = "invalid_auth"
                except RestClientError as err:
                    _LOGGER.warning("REST API validation failed: %s", err)
                    errors["base"] = "rest_cannot_connect"
                else:
                    unique_id = f"rest-{host.lower()}"
                    await self.async_set_unique_id(unique_id)
                    self._abort_if_unique_id_configured(reload_on_update=False)
                    name = str(user_input.get(CONF_NAME, "")).strip()
                    data = {
                        CONF_MODBUS_ENABLED: False,
                        CONF_REST_ENABLED: True,
                        CONF_REST_HOST: host,
                        CONF_REST_USERNAME: username,
                        CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                        CONF_MODEL: model,
                        CONF_VARIANT: user_input.get(CONF_VARIANT, DEFAULT_VARIANT),
                    }
                    if name:
                        data[CONF_NAME] = name
                    return self.async_create_entry(
                        title=name or f"{host} (REST)",
                        data=data,
                        options={
                            CONF_MODBUS_ENABLED: False,
                            CONF_REST_ENABLED: True,
                            CONF_REST_HOST: host,
                            CONF_REST_USERNAME: username,
                            CONF_REST_PASSWORD: password,
                            CONF_SCAN_INTERVAL: data[CONF_SCAN_INTERVAL],
                            CONF_MODEL: model,
                            CONF_VARIANT: data[CONF_VARIANT],
                        },
                    )

        schema = vol.Schema(
            {
                vol.Required(CONF_REST_HOST): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
                ),
                vol.Required(
                    CONF_REST_USERNAME, default=DEFAULT_REST_USERNAME
                ): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
                ),
                vol.Required(CONF_REST_PASSWORD): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Required(CONF_MODEL, default=DEFAULT_MODEL): vol.In(MODEL_LABELS),
                vol.Required(CONF_VARIANT, default=DEFAULT_VARIANT): vol.In(VARIANT_LABELS),
                vol.Required(
                    CONF_SCAN_INTERVAL, default=DEFAULT_SCAN_INTERVAL
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_SCAN_INTERVAL,
                        max=MAX_SCAN_INTERVAL,
                        step=1,
                        mode=selector.NumberSelectorMode.SLIDER,
                    )
                ),
                vol.Optional(CONF_NAME, default=""): vol.All(str, vol.Length(max=100)),
            }
        )
        return self.async_show_form(step_id="rest", data_schema=schema, errors=errors)

    async def async_step_modbus(
        self, user_input: Mapping[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle the initial configuration step."""

        errors: dict[str, str] = {}

        normalized_input: dict[str, Any] | None = None

        if user_input is not None:
            normalized_input = _normalize_config_entry(user_input)
            try:
                await self._async_validate_and_connect(normalized_input)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except TimeoutError:
                errors["base"] = "cannot_connect"
            except Exception as err:  # pragma: no cover - defensive
                errors["base"] = "unknown"
                _LOGGER.exception("Unexpected error validating config: %s", err)
            else:
                assert normalized_input is not None
                await self.async_set_unique_id(
                    _build_unique_id(normalized_input[CONF_HOST], normalized_input[CONF_UNIT_ID])
                )
                self._abort_if_unique_id_configured(reload_on_update=False)

                name = normalized_input.get(CONF_NAME, "")

                data = {
                    CONF_HOST: normalized_input[CONF_HOST],
                    CONF_PORT: normalized_input[CONF_PORT],
                    CONF_UNIT_ID: normalized_input[CONF_UNIT_ID],
                    CONF_SCAN_INTERVAL: normalized_input[CONF_SCAN_INTERVAL],
                    CONF_VARIANT: normalized_input[CONF_VARIANT],
                    CONF_MODEL: normalized_input[CONF_MODEL],
                }
                if name:
                    data[CONF_NAME] = name

                host = normalized_input[CONF_HOST]
                unit_id = normalized_input[CONF_UNIT_ID]
                title = name or f"{host} (unit {unit_id})"

                return self.async_create_entry(
                    title=title,
                    data=data,
                    options={
                        CONF_SCAN_INTERVAL: normalized_input[CONF_SCAN_INTERVAL],
                        CONF_VARIANT: normalized_input[CONF_VARIANT],
                        CONF_MODEL: normalized_input[CONF_MODEL],
                    },
                )

        defaults = normalized_input or {}

        data_schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=defaults.get(CONF_HOST, "")): vol.All(
                    str,
                    vol.Length(min=1),
                ),
                vol.Required(
                    CONF_PORT,
                    default=defaults.get(CONF_PORT, DEFAULT_PORT),
                ): vol.All(
                    vol.Coerce(int),
                    vol.Range(min=1, max=65535),
                ),
                vol.Required(
                    CONF_UNIT_ID,
                    default=defaults.get(CONF_UNIT_ID, DEFAULT_UNIT_ID),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1,
                        max=255,
                        step=1,
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_SCAN_INTERVAL,
                    default=defaults.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_SCAN_INTERVAL,
                        max=MAX_SCAN_INTERVAL,
                        step=1,
                        mode=selector.NumberSelectorMode.SLIDER,
                    )
                ),
                vol.Required(
                    CONF_MODEL,
                    default=defaults.get(CONF_MODEL, DEFAULT_MODEL),
                ): vol.In(MODEL_LABELS),
                vol.Required(
                    CONF_VARIANT,
                    default=defaults.get(CONF_VARIANT, DEFAULT_VARIANT),
                ): vol.In(VARIANT_LABELS),
                vol.Optional(CONF_NAME, default=defaults.get(CONF_NAME, "")): vol.All(
                    str,
                    vol.Length(max=100),
                ),
            }
        )

        return self.async_show_form(step_id="modbus", data_schema=data_schema, errors=errors)

    async def async_step_reconfigure(
        self, user_input: Mapping[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Let the user change the connection settings of an existing entry.

        The new settings are tested before they are saved. Probing the same
        wallbox the entry already talks to shares the entry's connection, so
        the single Modbus TCP slot is not an obstacle.
        """

        entry = self._get_reconfigure_entry()
        if not entry.options.get(
            CONF_MODBUS_ENABLED,
            entry.data.get(CONF_MODBUS_ENABLED, DEFAULT_MODBUS_ENABLED),
        ):
            return await self.async_step_reconfigure_rest(user_input)
        errors: dict[str, str] = {}

        if user_input is not None:
            host = str(user_input[CONF_HOST]).strip()
            port = int(user_input[CONF_PORT])
            unit_id = int(user_input[CONF_UNIT_ID])
            name = str(user_input.get(CONF_NAME, "")).strip()

            new_unique_id = _build_unique_id(host, unit_id)
            for other in self._async_current_entries():
                if other.entry_id != entry.entry_id and other.unique_id == new_unique_id:
                    return self.async_abort(reason="already_configured")

            try:
                await self._async_validate_and_connect(
                    {
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_UNIT_ID: unit_id,
                        # The options flow can change the model; setup uses
                        # that one, so test against the same register map.
                        CONF_MODEL: entry.options.get(
                            CONF_MODEL, entry.data.get(CONF_MODEL, DEFAULT_MODEL)
                        ),
                    }
                )
            except CannotConnect:
                errors["base"] = "cannot_connect"
            else:
                new_data = dict(entry.data)
                new_data[CONF_HOST] = host
                new_data[CONF_PORT] = port
                new_data[CONF_UNIT_ID] = unit_id
                if name:
                    new_data[CONF_NAME] = name
                    title = name
                else:
                    new_data.pop(CONF_NAME, None)
                    title = f"{host} (unit {unit_id})"

                # Update the entry and let the existing update listener perform
                # the single reload. We deliberately do not use a reloading
                # config-flow helper here: combining it with the update listener
                # is deprecated (HA 2026.6, error from 2026.12) because it
                # reloads twice.
                self.hass.config_entries.async_update_entry(
                    entry,
                    data=new_data,
                    title=title,
                    unique_id=new_unique_id,
                )
                return self.async_abort(reason="reconfigure_successful")

        current = entry.data
        data_schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=current.get(CONF_HOST, "")): vol.All(
                    str,
                    vol.Length(min=1),
                ),
                vol.Required(
                    CONF_PORT,
                    default=current.get(CONF_PORT, DEFAULT_PORT),
                ): vol.All(
                    vol.Coerce(int),
                    vol.Range(min=1, max=65535),
                ),
                vol.Required(
                    CONF_UNIT_ID,
                    default=current.get(CONF_UNIT_ID, DEFAULT_UNIT_ID),
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1,
                        max=255,
                        step=1,
                        mode=selector.NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(CONF_NAME, default=current.get(CONF_NAME, "")): vol.All(
                    str,
                    vol.Length(max=100),
                ),
            }
        )

        if user_input is not None:
            # Keep what the user typed when the test failed.
            data_schema = self.add_suggested_values_to_schema(data_schema, user_input)
        return self.async_show_form(step_id="reconfigure", data_schema=data_schema, errors=errors)

    async def async_step_reconfigure_rest(
        self, user_input: Mapping[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Reconfigure a REST-only wallbox without touching Modbus."""

        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        current_host = rest_host(entry.data, entry.options)
        current_username = entry.options.get(
            CONF_REST_USERNAME, entry.data.get(CONF_REST_USERNAME, DEFAULT_REST_USERNAME)
        )
        if user_input is not None:
            host = str(user_input[CONF_REST_HOST]).strip()
            username = str(user_input[CONF_REST_USERNAME]).strip()
            password = str(user_input.get(CONF_REST_PASSWORD, "")).strip() or str(
                entry.options.get(CONF_REST_PASSWORD, entry.data.get(CONF_REST_PASSWORD, ""))
            )
            name = str(user_input.get(CONF_NAME, "")).strip()
            model = entry.options.get(CONF_MODEL, entry.data.get(CONF_MODEL, DEFAULT_MODEL))
            if not _is_valid_rest_host(host):
                errors[CONF_REST_HOST] = "invalid_rest_host"
            elif not password:
                errors["base"] = "rest_password_required"
            else:
                try:
                    await _async_validate_rest(self.hass, host, username, password, model)
                except AuthenticationError:
                    errors["base"] = "invalid_auth"
                except RestClientError as err:
                    _LOGGER.warning("REST API validation failed during reconfigure: %s", err)
                    errors["base"] = "rest_cannot_connect"
                else:
                    unique_id = f"rest-{host.lower()}"
                    for other in self._async_current_entries():
                        if other.entry_id != entry.entry_id and other.unique_id == unique_id:
                            return self.async_abort(reason="already_configured")
                    new_data = dict(entry.data)
                    new_data.pop(CONF_HOST, None)
                    new_data.pop(CONF_PORT, None)
                    new_data.pop(CONF_UNIT_ID, None)
                    new_data.update(
                        {
                            CONF_MODBUS_ENABLED: False,
                            CONF_REST_ENABLED: True,
                            CONF_REST_HOST: host,
                            CONF_REST_USERNAME: username,
                        }
                    )
                    if name:
                        new_data[CONF_NAME] = name
                    else:
                        new_data.pop(CONF_NAME, None)
                    new_options = dict(entry.options)
                    new_options.update(
                        {
                            CONF_MODBUS_ENABLED: False,
                            CONF_REST_ENABLED: True,
                            CONF_REST_HOST: host,
                            CONF_REST_USERNAME: username,
                            CONF_REST_PASSWORD: password,
                        }
                    )
                    self.hass.config_entries.async_update_entry(
                        entry,
                        data=new_data,
                        options=new_options,
                        title=name or f"{host} (REST)",
                        unique_id=unique_id,
                    )
                    return self.async_abort(reason="reconfigure_successful")

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_REST_HOST, default=current_host
                ): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
                ),
                vol.Required(
                    CONF_REST_USERNAME, default=current_username
                ): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
                ),
                vol.Optional(CONF_REST_PASSWORD): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Optional(CONF_NAME, default=entry.data.get(CONF_NAME, "")): vol.All(
                    str, vol.Length(max=100)
                ),
            }
        )
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(
            step_id="reconfigure_rest", data_schema=schema, errors=errors
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> config_entries.ConfigFlowResult:
        """Handle re-authentication when the REST API rejects the credentials."""

        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: Mapping[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Ask the user for new REST API credentials and validate them."""

        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        current_username = entry.options.get(
            CONF_REST_USERNAME, entry.data.get(CONF_REST_USERNAME, DEFAULT_REST_USERNAME)
        )

        if user_input is not None:
            username = str(user_input.get(CONF_REST_USERNAME, current_username)).strip()
            password = str(user_input.get(CONF_REST_PASSWORD, ""))
            try:
                await _async_validate_rest(
                    self.hass,
                    rest_host(entry.data, entry.options),
                    username,
                    password,
                    entry.options.get(CONF_MODEL, entry.data.get(CONF_MODEL, DEFAULT_MODEL)),
                )
            except AuthenticationError:
                errors["base"] = "invalid_auth"
            except RestClientError as err:
                _LOGGER.warning("REST API validation failed during reauth: %s", err)
                errors["base"] = "rest_cannot_connect"
            else:
                new_options = dict(entry.options)
                new_options[CONF_REST_ENABLED] = True
                new_options[CONF_REST_USERNAME] = username
                new_options[CONF_REST_PASSWORD] = password
                # The update listener performs the single reload (see the note
                # in async_step_reconfigure). With unchanged credentials (for
                # example after a temporary account lock) the listener does not
                # fire, but REST polling stopped on the rejected login, so
                # reload explicitly.
                if not self.hass.config_entries.async_update_entry(entry, options=new_options):
                    self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_abort(reason="reauth_successful")

        data_schema = vol.Schema(
            {
                vol.Required(CONF_REST_USERNAME, default=current_username): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
                ),
                vol.Required(CONF_REST_PASSWORD): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
            }
        )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=data_schema,
            errors=errors,
            description_placeholders={"host": rest_host(entry.data, entry.options)},
        )

    async def _async_validate_and_connect(self, data: Mapping[str, Any]) -> None:
        """Validate user input with a single Modbus test read.

        The temporary unit shares the connection of an entry that already
        talks to this wallbox (its only Modbus TCP slot), and opens and closes
        its own one otherwise.
        """
        host = data[CONF_HOST]
        port = int(data[CONF_PORT])
        unit_id = int(data[CONF_UNIT_ID])
        params = ModbusTcpParams(host=host, port=port)

        try:
            async with async_get_temporary_unit(self.hass, params, unit_id) as unit:
                bridge = ModbusBridge(
                    unit,
                    host=host,
                    port=port,
                    unit_id=unit_id,
                    registers=get_readable_registers(data.get(CONF_MODEL, DEFAULT_MODEL)),
                )
                await bridge.async_test_connection()
        except (WebastoModbusError, HomeAssistantError) as err:
            raise CannotConnect from err

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Return the options flow handler."""

        return WebastoOptionsFlow()


class WebastoOptionsFlow(config_entries.OptionsFlow):
    """Handle Webasto Next options flow.

    Home Assistant injects ``self.config_entry`` on the instance after
    construction (since 2024.12); we deliberately do not store our own
    reference, which avoids the deprecation warning about explicit
    options-flow ``config_entry`` assignment.
    """

    async def async_step_init(
        self, user_input: Mapping[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Manage the options."""

        config_entry = self.config_entry

        current_modbus_enabled = bool(
            config_entry.options.get(
                CONF_MODBUS_ENABLED,
                config_entry.data.get(CONF_MODBUS_ENABLED, DEFAULT_MODBUS_ENABLED),
            )
        )
        if user_input is None:
            return self.async_show_form(
                step_id="init",
                data_schema=vol.Schema(
                    {
                        vol.Required(
                            CONF_MODBUS_ENABLED, default=current_modbus_enabled
                        ): bool
                    }
                ),
            )
        if set(user_input) == {CONF_MODBUS_ENABLED}:
            requested_modbus = bool(user_input[CONF_MODBUS_ENABLED])
            if requested_modbus != current_modbus_enabled:
                if requested_modbus:
                    return await self.async_step_enable_modbus()
                return await self.async_step_disable_modbus()
            user_input = None

        errors: dict[str, str] = {}
        current_interval = config_entry.options.get(
            CONF_SCAN_INTERVAL,
            config_entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        )
        current_variant = config_entry.options.get(
            CONF_VARIANT,
            config_entry.data.get(CONF_VARIANT, DEFAULT_VARIANT),
        )
        current_model = config_entry.options.get(
            CONF_MODEL,
            config_entry.data.get(CONF_MODEL, DEFAULT_MODEL),
        )
        current_name = config_entry.data.get(CONF_NAME, "")
        current_rest_enabled = config_entry.options.get(
            CONF_REST_ENABLED,
            config_entry.data.get(CONF_REST_ENABLED, False),
        )
        current_rest_username = config_entry.options.get(
            CONF_REST_USERNAME,
            config_entry.data.get(CONF_REST_USERNAME, DEFAULT_REST_USERNAME),
        )
        current_rest_host = config_entry.options.get(
            CONF_REST_HOST, config_entry.data.get(CONF_REST_HOST, "")
        )
        current_charging_control = bool(config_entry.options.get(CONF_CHARGING_CONTROL, False))

        if user_input is not None:
            interval = int(user_input[CONF_SCAN_INTERVAL])
            variant = user_input[CONF_VARIANT]
            model = user_input.get(CONF_MODEL, current_model)
            name = str(user_input.get(CONF_NAME, "")).strip()
            rest_enabled = user_input.get(CONF_REST_ENABLED, False)
            rest_username = str(user_input.get(CONF_REST_USERNAME, DEFAULT_REST_USERNAME)).strip()
            rest_password = user_input.get(CONF_REST_PASSWORD, "")
            # Empty means "same host as Modbus".
            rest_host_override = str(user_input.get(CONF_REST_HOST, "")).strip()

            modbus_enabled = config_entry.options.get(
                CONF_MODBUS_ENABLED,
                config_entry.data.get(CONF_MODBUS_ENABLED, DEFAULT_MODBUS_ENABLED),
            )
            if interval < MIN_SCAN_INTERVAL or interval > MAX_SCAN_INTERVAL:
                errors["base"] = "invalid_interval"
            elif not modbus_enabled and not rest_enabled:
                errors["base"] = "rest_required_for_rest_only"
            elif (
                rest_enabled and rest_host_override and not _is_valid_rest_host(rest_host_override)
            ):
                errors[CONF_REST_HOST] = "invalid_rest_host"
            elif rest_enabled and not rest_password:
                # Check if password was previously set (we don't show it)
                existing_password = config_entry.options.get(
                    CONF_REST_PASSWORD,
                    config_entry.data.get(CONF_REST_PASSWORD, ""),
                )
                if not existing_password:
                    errors["base"] = "rest_password_required"
                else:
                    rest_password = existing_password

            # Validate the REST connection if enabled.
            if not errors and rest_enabled and rest_password:
                try:
                    await _async_validate_rest(
                        self.hass,
                        rest_host_override or rest_host(config_entry.data, config_entry.options),
                        rest_username,
                        rest_password,
                        model,
                    )
                except AuthenticationError:
                    errors["base"] = "invalid_auth"
                except RestClientError as err:
                    _LOGGER.warning("REST API validation failed: %s", err)
                    errors["base"] = "rest_cannot_connect"

            if not errors:
                updated_data = dict(config_entry.data)
                if name:
                    updated_data[CONF_NAME] = name
                elif CONF_NAME in updated_data:
                    updated_data.pop(CONF_NAME)
                options_data: dict[str, Any] = {
                    CONF_SCAN_INTERVAL: interval,
                    CONF_VARIANT: variant,
                    CONF_MODEL: model,
                    CONF_REST_ENABLED: rest_enabled,
                    # Unite only; ignored (and not stored) for the Next.
                    CONF_CHARGING_CONTROL: model == MODEL_UNITE
                    and bool(user_input.get(CONF_CHARGING_CONTROL, False)),
                }
                if not modbus_enabled:
                    options_data[CONF_MODBUS_ENABLED] = False
                if rest_enabled:
                    options_data[CONF_REST_USERNAME] = rest_username
                    if rest_host_override:
                        options_data[CONF_REST_HOST] = rest_host_override
                    if rest_password:
                        options_data[CONF_REST_PASSWORD] = rest_password
                title = name or (
                    f"{updated_data[CONF_HOST]} (unit {updated_data[CONF_UNIT_ID]})"
                    if options_data.get(CONF_MODBUS_ENABLED, DEFAULT_MODBUS_ENABLED)
                    else f"{rest_host(updated_data, options_data)} (REST)"
                )

                # Apply data, title and options in one update so the update
                # listener reloads the entry once. Finishing the flow with the
                # same options afterwards is then a no-op. Saving unchanged
                # options fires no listener, so reload explicitly: it is the
                # way to resume REST polling after a rejected login.
                if not self.hass.config_entries.async_update_entry(
                    config_entry,
                    data=updated_data,
                    title=title,
                    options=options_data,
                ):
                    self.hass.config_entries.async_schedule_reload(config_entry.entry_id)
                return self.async_create_entry(title="", data=options_data)

        data_schema = vol.Schema(
            {
                vol.Required(CONF_SCAN_INTERVAL, default=current_interval): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_SCAN_INTERVAL,
                        max=MAX_SCAN_INTERVAL,
                        step=1,
                        mode=selector.NumberSelectorMode.SLIDER,
                    )
                ),
                vol.Required(CONF_MODEL, default=current_model): vol.In(MODEL_LABELS),
                vol.Required(CONF_VARIANT, default=current_variant): vol.In(VARIANT_LABELS),
                vol.Optional(CONF_NAME, default=current_name): vol.All(
                    str,
                    vol.Length(max=100),
                ),
                vol.Optional(CONF_CHARGING_CONTROL, default=current_charging_control): bool,
                vol.Optional(CONF_REST_ENABLED, default=current_rest_enabled): bool,
                vol.Optional(
                    CONF_REST_HOST, description={"suggested_value": current_rest_host}
                ): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
                ),
                vol.Optional(
                    CONF_REST_USERNAME, default=current_rest_username
                ): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
                ),
                vol.Optional(CONF_REST_PASSWORD): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
            }
        )

        return self.async_show_form(step_id="init", data_schema=data_schema, errors=errors)

    async def async_step_disable_modbus(
        self, user_input: Mapping[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Switch to REST-only and remove all Modbus connection settings."""

        entry = self.config_entry
        host = rest_host(entry.data, entry.options)
        username = entry.options.get(
            CONF_REST_USERNAME,
            entry.data.get(CONF_REST_USERNAME, DEFAULT_REST_USERNAME),
        )
        password = entry.options.get(
            CONF_REST_PASSWORD, entry.data.get(CONF_REST_PASSWORD, "")
        )
        if user_input is None and entry.options.get(
            CONF_REST_ENABLED, entry.data.get(CONF_REST_ENABLED, False)
        ) and password:
            user_input = {
                CONF_REST_HOST: host,
                CONF_REST_USERNAME: username,
                CONF_REST_PASSWORD: password,
            }

        errors: dict[str, str] = {}
        if user_input is not None:
            host = str(user_input[CONF_REST_HOST]).strip()
            username = str(user_input[CONF_REST_USERNAME]).strip()
            password = str(user_input.get(CONF_REST_PASSWORD, password))
            if not _is_valid_rest_host(host):
                errors[CONF_REST_HOST] = "invalid_rest_host"
            elif not password:
                errors["base"] = "rest_password_required"
            else:
                try:
                    await _async_validate_rest(
                        self.hass,
                        host,
                        username,
                        password,
                        entry.options.get(CONF_MODEL, entry.data.get(CONF_MODEL, DEFAULT_MODEL)),
                    )
                except AuthenticationError:
                    errors["base"] = "invalid_auth"
                except RestClientError as err:
                    _LOGGER.warning("REST validation failed while disabling Modbus: %s", err)
                    errors["base"] = "rest_cannot_connect"
                else:
                    new_data = dict(entry.data)
                    for key in (CONF_HOST, CONF_PORT, CONF_UNIT_ID):
                        new_data.pop(key, None)
                    new_data.update(
                        {
                            CONF_MODBUS_ENABLED: False,
                            CONF_REST_ENABLED: True,
                            CONF_REST_HOST: host,
                            CONF_REST_USERNAME: username,
                        }
                    )
                    new_options = dict(entry.options)
                    new_options.update(
                        {
                            CONF_MODBUS_ENABLED: False,
                            CONF_REST_ENABLED: True,
                            CONF_REST_HOST: host,
                            CONF_REST_USERNAME: username,
                            CONF_REST_PASSWORD: password,
                        }
                    )
                    title = new_data.get(CONF_NAME) or f"{host} (REST)"
                    self.hass.config_entries.async_update_entry(
                        entry,
                        data=new_data,
                        options=new_options,
                        title=title,
                        unique_id=f"rest-{host.lower()}",
                    )
                    return self.async_create_entry(title="", data=new_options)

        schema = vol.Schema(
            {
                vol.Required(CONF_REST_HOST, default=host): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
                ),
                vol.Required(CONF_REST_USERNAME, default=username): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.TEXT)
                ),
                vol.Optional(CONF_REST_PASSWORD): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(
            step_id="disable_modbus", data_schema=schema, errors=errors
        )

    async def async_step_enable_modbus(
        self, user_input: Mapping[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Enable Modbus after validating the requested TCP endpoint."""

        entry = self.config_entry
        errors: dict[str, str] = {}
        if user_input is not None:
            host = str(user_input[CONF_HOST]).strip()
            port = int(user_input[CONF_PORT])
            unit_id = int(user_input[CONF_UNIT_ID])
            try:
                await self._async_validate_and_connect(
                    {
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_UNIT_ID: unit_id,
                        CONF_MODEL: entry.options.get(
                            CONF_MODEL, entry.data.get(CONF_MODEL, DEFAULT_MODEL)
                        ),
                    }
                )
            except (CannotConnect, TimeoutError):
                errors["base"] = "cannot_connect"
            else:
                new_data = dict(entry.data)
                new_data.update(
                    {
                        CONF_HOST: host,
                        CONF_PORT: port,
                        CONF_UNIT_ID: unit_id,
                        CONF_MODBUS_ENABLED: True,
                    }
                )
                new_options = dict(entry.options)
                new_options[CONF_MODBUS_ENABLED] = True
                title = new_data.get(CONF_NAME) or f"{host} (unit {unit_id})"
                self.hass.config_entries.async_update_entry(
                    entry,
                    data=new_data,
                    options=new_options,
                    title=title,
                    unique_id=_build_unique_id(host, unit_id),
                )
                return self.async_create_entry(title="", data=new_options)

        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=entry.data.get(CONF_HOST, "")): vol.All(
                    str, vol.Length(min=1)
                ),
                vol.Required(
                    CONF_PORT, default=entry.data.get(CONF_PORT, DEFAULT_PORT)
                ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                vol.Required(
                    CONF_UNIT_ID, default=entry.data.get(CONF_UNIT_ID, DEFAULT_UNIT_ID)
                ): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=1, max=255, step=1, mode=selector.NumberSelectorMode.BOX
                    )
                ),
            }
        )
        if user_input is not None:
            schema = self.add_suggested_values_to_schema(schema, user_input)
        return self.async_show_form(
            step_id="enable_modbus", data_schema=schema, errors=errors
        )


async def _async_validate_rest(
    hass: HomeAssistant, host: str, username: str, password: str, model: str
) -> None:
    """Confirm REST credentials by logging in to the wallbox web interface.

    Raises ``AuthenticationError`` for rejected credentials and another
    ``RestClientError`` if the wallbox can't be reached. Uses Home Assistant's
    shared aiohttp session; ``disconnect()`` only clears the token.
    """

    session = async_get_clientsession(hass, verify_ssl=False)
    client = RestClient(host, username, password, session, model=model)
    try:
        await client.connect()
    finally:
        await client.disconnect()


def _build_unique_id(host: str, unit_id: int) -> str:
    """Create a unique identifier for a wallbox connection."""

    return f"{host.lower()}-{unit_id}"


class CannotConnect(HomeAssistantError):
    """Error raised when the Modbus bridge cannot connect."""


def _normalize_config_entry(data: Mapping[str, Any]) -> dict[str, Any]:
    """Return a sanitized copy of user supplied configuration values."""

    return {
        CONF_HOST: str(data[CONF_HOST]).strip(),
        CONF_PORT: int(data[CONF_PORT]),
        CONF_UNIT_ID: int(data[CONF_UNIT_ID]),
        CONF_SCAN_INTERVAL: int(data[CONF_SCAN_INTERVAL]),
        CONF_MODEL: data.get(CONF_MODEL, DEFAULT_MODEL),
        CONF_VARIANT: data.get(CONF_VARIANT, DEFAULT_VARIANT),
        CONF_NAME: str(data.get(CONF_NAME, "")).strip(),
    }
