"""Config flow for Tigo RS485 integration."""
from __future__ import annotations
import asyncio
import contextlib
import logging
import os
from typing import Any
import voluptuous as vol
import serial
import serial.tools.list_ports
from homeassistant import config_entries
from homeassistant.const import CONF_HOST, CONF_PORT
CONF_CONNECTION_TYPE = "connection_type"
CONF_SERIAL_PORT = "serial_port"
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)
from .const import (
    CONF_BUS_LABELS,
    CONF_BUS_STRINGS,
    CONF_LABELS,
    CONF_SCAN_INTERVAL,
    CONF_STRINGS,
    CONF_UPDATE_INTERVAL,
    CONNECTION_PHAROS,
    CONNECTION_SERIAL,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    SCAN_INTERVALS,
    UPDATE_INTERVALS,
    guess_string,
)
from .pharos import DEFAULT_PORT as PHAROS_PORT, PharosError, async_fetch_plant

_LOGGER = logging.getLogger(__name__)

BY_ID_DIR = "/dev/serial/by-id"
DEFAULT_SERIAL_PORT = "/dev/ttyUSB0"
CONNECT_TIMEOUT = 10


def _list_serial_ports() -> list[SelectOptionDict]:
    """Return the serial ports, stable /dev/serial/by-id paths first.

    The by-id path stays the same when the adapter is plugged into another
    USB port, while /dev/ttyUSB* numbers may change after a restart.
    """
    by_id: list[SelectOptionDict] = []
    if os.path.isdir(BY_ID_DIR):
        for entry in sorted(os.scandir(BY_ID_DIR), key=lambda e: e.name):
            label = entry.name
            if (target := os.path.realpath(entry.path)) != entry.path:
                label = f"{entry.name} ({target})"
            by_id.append({"value": entry.path, "label": label})

    other: list[SelectOptionDict] = []
    for port in sorted(serial.tools.list_ports.comports(), key=lambda p: p.device):
        label = port.device
        if port.description and port.description != "n/a":
            label = f"{port.device} ({port.description})"
        other.append({"value": port.device, "label": label})

    ports = by_id + other
    if not ports:
        ports = [{"value": DEFAULT_SERIAL_PORT, "label": DEFAULT_SERIAL_PORT}]
    return ports

async def _async_test_connection(
    hass, connection_type: str, user_input: dict[str, Any]
) -> None:
    """Open the TCP connection or serial port briefly, raise OSError if it fails.

    No data is awaited, as the optimizers do not report at night. Pharos
    is asked for its optimizers and raises PharosError.
    """
    if connection_type == CONNECTION_PHAROS:
        await async_fetch_plant(
            async_get_clientsession(hass), user_input[CONF_HOST], user_input[CONF_PORT]
        )
        return
    if CONF_HOST in user_input:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(user_input[CONF_HOST], user_input[CONF_PORT]),
            CONNECT_TIMEOUT,
        )
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
        return

    def _open_and_close() -> None:
        # SerialException is an OSError
        serial.Serial(user_input[CONF_SERIAL_PORT], baudrate=38400).close()

    await hass.async_add_executor_job(_open_and_close)


class TigoRS485ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Tigo RS485."""

    VERSION = 1
    MINOR_VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> TigoRS485OptionsFlow:
        """Return the options flow."""
        return TigoRS485OptionsFlow()


    async def async_step_user(self, user_input=None):
        """Choose the connection type of a new entry."""
        if user_input is not None:
            self.connection_type = user_input[CONF_CONNECTION_TYPE]
            return await self.async_step_connection()
        return self.async_show_form(
            step_id="user", data_schema=_connection_type_schema("serial")
        )

    async def async_step_reconfigure(self, user_input=None):
        """Change the connection of an entry, its entities and energy stay."""
        entry = self._get_reconfigure_entry()
        if user_input is not None:
            self.connection_type = user_input[CONF_CONNECTION_TYPE]
            return await self.async_step_connection()
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_connection_type_schema(
                entry.data.get(CONF_CONNECTION_TYPE, "serial")
            ),
        )

    async def async_step_connection(self, user_input=None):
        """Enter port or host, then create or change the entry."""
        errors = {}
        connection_type = self.connection_type
        reconfigure = self.source == config_entries.SOURCE_RECONFIGURE
        entry = self._get_reconfigure_entry() if reconfigure else None
        if user_input is not None:
            unique, title, data = _entry_data(connection_type, user_input)
            # Checked first, the configured port may be in use by this entry
            if reconfigure:
                for other in self._async_current_entries(include_ignore=False):
                    if other.unique_id == unique and other.entry_id != entry.entry_id:
                        return self.async_abort(reason="already_configured")
            else:
                await self.async_set_unique_id(unique)
                self._abort_if_unique_id_configured()
            try:
                # The running entry may hold the port or the only connection
                if not reconfigure or data != dict(entry.data):
                    await _async_test_connection(
                        self.hass, connection_type, user_input
                    )
            except (OSError, PharosError) as err:
                _LOGGER.debug("Cannot connect to %s: %s", title, err)
                errors["base"] = "cannot_connect"
            else:
                if not reconfigure:
                    return self.async_create_entry(title=title, data=data)
                # The update listener reloads the entry
                self.hass.config_entries.async_update_entry(
                    entry,
                    unique_id=unique,
                    title=title,
                    data=data,
                    options=_switch_options(
                        dict(entry.options),
                        entry.data.get(CONF_CONNECTION_TYPE, "serial"),
                        connection_type,
                    ),
                )
                return self.async_abort(reason="reconfigure_successful")

        current = dict(entry.data) if reconfigure else {}
        if current.get(CONF_CONNECTION_TYPE, "serial") != connection_type:
            current = {}
        if user_input is not None:
            current = user_input
        if connection_type in ("tcp", CONNECTION_PHAROS):
            default_port = PHAROS_PORT if connection_type == CONNECTION_PHAROS else 502
            data_schema = vol.Schema(
                {
                    vol.Required(
                        CONF_HOST, default=current.get(CONF_HOST, vol.UNDEFINED)
                    ): str,
                    vol.Required(
                        CONF_PORT, default=current.get(CONF_PORT, default_port)
                    ): vol.All(vol.Coerce(int), vol.Range(min=1, max=65535)),
                }
            )
        else:
            ports = await self.hass.async_add_executor_job(_list_serial_ports)
            data_schema = vol.Schema(
                {
                    vol.Required(
                        CONF_SERIAL_PORT,
                        default=current.get(CONF_SERIAL_PORT, ports[0]["value"]),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=ports,
                            custom_value=True,
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                }
            )
        return self.async_show_form(
            step_id="connection", data_schema=data_schema, errors=errors
        )


def _connection_type_schema(default: str) -> vol.Schema:
    """Return the form to choose the connection type."""
    return vol.Schema(
        {
            vol.Required(CONF_CONNECTION_TYPE, default=default): SelectSelector(
                SelectSelectorConfig(
                    options=["serial", "tcp", CONNECTION_PHAROS],
                    translation_key=CONF_CONNECTION_TYPE,
                    mode=SelectSelectorMode.LIST,
                )
            ),
        }
    )


def _entry_data(
    connection_type: str, user_input: dict[str, Any]
) -> tuple[str, str, dict[str, Any]]:
    """Return unique ID, title and data of an entry."""
    if connection_type == CONNECTION_SERIAL:
        port = user_input[CONF_SERIAL_PORT]
        return (
            f"tigo_serial_{port}",
            f"Tigo RS485 Serial {port}",
            {CONF_CONNECTION_TYPE: connection_type, CONF_SERIAL_PORT: port},
        )
    host, port = user_input[CONF_HOST], user_input[CONF_PORT]
    data = {CONF_CONNECTION_TYPE: connection_type, CONF_HOST: host, CONF_PORT: port}
    if connection_type == CONNECTION_PHAROS:
        return f"tigo_pharos_{host}_{port}", f"Tigo Pharos {host}", data
    return f"tigo_tcp_{host}_{port}", f"Tigo RS485 TCP {host}", data


def _switch_options(options: dict[str, Any], old: str, new: str) -> dict[str, Any]:
    """Return the options after a change of the connection type.

    The labels of the bus are keyed by serial number or node ID, those of
    Pharos by label. Those of the bus are kept while Pharos is used, so they
    are back when switching back.
    """
    if (old == CONNECTION_PHAROS) == (new == CONNECTION_PHAROS):
        return options
    if new == CONNECTION_PHAROS:
        options[CONF_BUS_LABELS] = options.get(CONF_LABELS, {})
        options[CONF_BUS_STRINGS] = options.get(CONF_STRINGS)
        return options
    if CONF_BUS_LABELS in options:
        options[CONF_LABELS] = options.pop(CONF_BUS_LABELS)
        options[CONF_STRINGS] = options.pop(CONF_BUS_STRINGS, None)
        if options[CONF_STRINGS] is None:
            del options[CONF_STRINGS]
    return options


class TigoRS485OptionsFlow(config_entries.OptionsFlow):
    """Assign panel labels to the discovered optimizers and their strings."""

    def __init__(self) -> None:
        """Initialize the options flow."""
        self._options: dict[str, Any] = {}

    async def async_step_init(self, user_input=None):
        """Show the update interval and one label field per known optimizer."""
        if self.config_entry.data.get(CONF_CONNECTION_TYPE) == CONNECTION_PHAROS:
            return await self.async_step_pharos()
        old_labels: dict[str, str] = self.config_entry.options.get(CONF_LABELS, {})
        update_interval: int = self.config_entry.options.get(
            CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL
        )
        coordinator = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
        if coordinator is None:
            return self.async_abort(reason="not_loaded")

        # One field per optimizer, keyed by its long address once known
        node_ids = sorted(set(coordinator.optimizer_data) | set(coordinator.addresses))
        keys = {coordinator.label_key(node_id): node_id for node_id in node_ids}
        labels = {
            key: label
            for key, node_id in keys.items()
            if (label := coordinator.label_for(node_id)) is not None
        }
        # Keep labels of optimizers that have not reported since the restart
        for key, label in old_labels.items():
            if key in coordinator.legacy_keys:
                continue  # Wrongly decoded address, now listed under its node
            if key not in keys and label not in labels.values():
                keys[key] = None
                labels[key] = label

        errors: dict[str, str] = {}
        if user_input is not None:
            update_interval = int(user_input[CONF_UPDATE_INTERVAL])
            new_labels = {
                key: label
                for key in keys
                if (label := user_input.get(key, "").strip())
            }
            if len(set(new_labels.values())) != len(new_labels):
                errors["base"] = "duplicate_label"
            else:
                self._options = {
                    CONF_LABELS: new_labels,
                    CONF_UPDATE_INTERVAL: update_interval,
                }
                if not new_labels:
                    return self.async_create_entry(
                        data={**self._options, CONF_STRINGS: {}}
                    )
                return await self.async_step_strings()
            labels = new_labels

        # List what is known about each optimizer to help identify it
        lines = []
        for key, node_id in keys.items():
            data = coordinator.optimizer_data.get(node_id, {})
            details = [f"`{key}`"]
            if node_id is not None:
                details.append(f"node {node_id}")
            if data.get("vin") is not None:
                details.append(f"Vin {data['vin']:.1f} V")
            if data.get("ampsin") is not None:
                details.append(f"I {data['ampsin']:.2f} A")
            if node_id is None or not data:
                details.append("no data yet")
            lines.append("- " + ", ".join(details))
        if not lines:
            lines.append("- none yet")

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_UPDATE_INTERVAL, default=str(update_interval)
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[str(seconds) for seconds in UPDATE_INTERVALS],
                        translation_key=CONF_UPDATE_INTERVAL,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                **{
                    vol.Optional(
                        key, description={"suggested_value": labels.get(key, "")}
                    ): str
                    for key in keys
                },
            }
        )
        return self.async_show_form(
            step_id="init",
            data_schema=schema,
            errors=errors,
            description_placeholders={"optimizers": "\n".join(lines)},
        )

    async def async_step_pharos(self, user_input=None):
        """Show the request interval, labels and strings come from Pharos."""
        if user_input is not None:
            return self.async_create_entry(
                data={
                    **self.config_entry.options,
                    CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL]),
                }
            )
        scan_interval: int = self.config_entry.options.get(
            CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL
        )
        schema = vol.Schema(
            {
                vol.Required(
                    CONF_SCAN_INTERVAL, default=str(scan_interval)
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=[str(seconds) for seconds in SCAN_INTERVALS],
                        translation_key=CONF_SCAN_INTERVAL,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
            }
        )
        return self.async_show_form(step_id="pharos", data_schema=schema)

    async def async_step_strings(self, user_input=None):
        """Assign each labeled optimizer to a string."""
        labels = sorted(self._options[CONF_LABELS].values())
        if user_input is not None:
            strings = {
                label: string
                for label in labels
                if (string := user_input.get(label, "").strip())
            }
            return self.async_create_entry(data={**self._options, CONF_STRINGS: strings})

        old_labels = set(self.config_entry.options.get(CONF_LABELS, {}).values())
        old_strings: dict[str, str] | None = self.config_entry.options.get(CONF_STRINGS)
        suggested: dict[str, str] = {}
        for label in labels:
            # Kept labels show their saved string, even when it was cleared
            if old_strings is not None and label in old_labels:
                suggested[label] = old_strings.get(label, "")
            else:
                suggested[label] = guess_string(label) or ""

        schema = vol.Schema(
            {
                vol.Optional(
                    label, description={"suggested_value": suggested[label]}
                ): str
                for label in labels
            }
        )
        return self.async_show_form(step_id="strings", data_schema=schema)
