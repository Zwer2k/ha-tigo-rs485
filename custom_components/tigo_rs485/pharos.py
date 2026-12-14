"""Client for the HTTP API of Pharos, a replacement for the Tigo CCA."""

import asyncio
from collections import Counter
from dataclasses import dataclass
from typing import Any

import aiohttp

from .const import guess_string

DEFAULT_PORT = 8787
REQUEST_TIMEOUT = 10
# Pharos only adds fields within a version of /api/v1/plant
API_VERSION = 1


class PharosError(Exception):
    """Pharos cannot be reached or sent an unexpected answer."""


@dataclass(frozen=True)
class PharosModule:
    """An optimizer as reported by Pharos."""

    label: str
    serial_number: str | None
    # MPPT and string number in the Pharos inventory
    group: tuple[int, int] | None
    string: str | None
    # False while Pharos has no current report, e.g. at night
    reporting: bool
    # Same keys as the power reports read from the bus
    data: dict[str, Any]
    energy_today: float | None  # Wh
    energy_total: float | None  # Wh


@dataclass(frozen=True)
class PharosPlant:
    """The installation as reported by Pharos."""

    version: str | None
    modules: list[PharosModule]
    energy_today: float | None  # Wh
    energy_total: float | None  # Wh
    # Changes when Pharos starts a new energy database
    energy_counter_id: str | None


def _number(value: Any) -> float | None:
    """Return a JSON number, None for anything else."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def _string_names(modules: list[dict[str, Any]]) -> dict[tuple[int, int], str]:
    """Return the names of the strings, keyed by MPPT and string number.

    Pharos numbers its strings. Where all labels of a string share a name
    that no other string uses, e.g. A for A1 to A8, that name is taken, as
    it is the one suggested when the bus is read directly.
    """
    guesses: dict[tuple[int, int], set[str | None]] = {}
    for module in modules:
        mppt, string = module.get("mppt"), module.get("string")
        if isinstance(mppt, int) and isinstance(string, int):
            guesses.setdefault((mppt, string), set()).add(guess_string(module["label"]))
    used = Counter(next(iter(names)) for names in guesses.values() if len(names) == 1)
    several_mppts = len({mppt for mppt, _ in guesses}) > 1
    result = {}
    for (mppt, string), names in guesses.items():
        name = next(iter(names)) if len(names) == 1 else None
        if name is None or used[name] > 1:
            name = f"{mppt}.{string}" if several_mppts else str(string)
        result[(mppt, string)] = name
    return result


def parse_plant(payload: Any, status: Any = None) -> PharosPlant:
    """Return the answer of /api/v1/plant, with the PWM taken from /api/status."""
    if (
        not isinstance(payload, dict)
        or payload.get("api_version") != API_VERSION
        or not isinstance(payload.get("modules"), list)
    ):
        raise PharosError("Unexpected answer, is this Pharos 0.2 or newer?")
    raw_modules = [
        module
        for module in payload["modules"]
        if isinstance(module, dict) and isinstance(module.get("label"), str)
    ]
    strings = _string_names(raw_modules)
    status_modules = status.get("modules") if isinstance(status, dict) else None
    if not isinstance(status_modules, dict):
        status_modules = {}

    modules = []
    for module in raw_modules:
        label = module["label"]
        reporting = module.get("state") not in (None, "no_data")
        data: dict[str, Any] = {}
        if reporting:
            status_module = status_modules.get(label)
            data = {
                "vin": _number(module.get("vin_v")),
                "vout": _number(module.get("vout_v")),
                "ampsin": _number(module.get("iin_a")),
                "power": _number(module.get("power_w")),
                "temp": _number(module.get("temperature_c")),
                "rssi": _number(module.get("rssi")),
                "duty": (
                    _number(status_module.get("pwm"))
                    if isinstance(status_module, dict)
                    else None
                ),
                "state": module.get("state"),
                "reason": module.get("reason"),
            }
        serial_number = module.get("id")
        group = (module.get("mppt"), module.get("string"))
        modules.append(
            PharosModule(
                label=label,
                serial_number=serial_number if isinstance(serial_number, str) else None,
                group=group if group in strings else None,
                string=strings.get(group),
                reporting=reporting,
                data=data,
                energy_today=_number(module.get("energy_today_wh")),
                energy_total=_number(module.get("energy_total_wh")),
            )
        )

    plant = payload.get("plant")
    if not isinstance(plant, dict):
        plant = {}
    version = payload.get("pharos_version")
    counter_id = plant.get("energy_counter_id")
    return PharosPlant(
        version=version if isinstance(version, str) else None,
        modules=modules,
        energy_today=_number(plant.get("energy_today_wh")),
        energy_total=_number(plant.get("energy_total_wh")),
        energy_counter_id=str(counter_id) if counter_id is not None else None,
    )


async def _async_get(session: aiohttp.ClientSession, url: str) -> Any:
    """Return the JSON answer of a GET request."""
    try:
        async with asyncio.timeout(REQUEST_TIMEOUT):
            async with session.get(url) as response:
                response.raise_for_status()
                return await response.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise PharosError(f"{url}: {err or type(err).__name__}") from err


async def async_fetch_plant(
    session: aiohttp.ClientSession, host: str, port: int
) -> PharosPlant:
    """Return the current values of all optimizers."""
    base = f"http://{host}:{port}"
    payload = await _async_get(session, f"{base}/api/v1/plant?lang=en")
    # The PWM is only part of /api/status, whose layout Pharos may change
    try:
        status = await _async_get(session, f"{base}/api/status")
    except PharosError:
        status = None
    return parse_plant(payload, status)
