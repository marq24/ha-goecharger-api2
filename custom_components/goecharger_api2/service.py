import asyncio
import datetime
import logging
from numbers import Number
from copy import deepcopy

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import ServiceCall, HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from custom_components.goecharger_api2.const import WAN
from custom_components.goecharger_api2.pygoecharger_ha.const import INTG_TYPE, SCHEDULE_RULE_COUNT, \
    SCHEDULE_WEEKDAY_BITS
from custom_components.goecharger_api2.pygoecharger_ha.keys import Tag, is_finite_number

_LOGGER: logging.Logger = logging.getLogger(__package__)

_COORDINATOR_PER_CONFIG_ENTRY_ID_MAP: dict[str, DataUpdateCoordinator] = {}

def add_config_entry_to_service(config: ConfigEntry, coordinator: DataUpdateCoordinator):
    global _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP
    _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP[config.entry_id] = coordinator
    _LOGGER.debug(f"add_config_entry_to_service(): Added config entry {config.entry_id} to _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP now: {len(_COORDINATOR_PER_CONFIG_ENTRY_ID_MAP)} entries")

def remove_config_entry_from_service(config: ConfigEntry):
    global _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP
    if config.entry_id in _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP:
        _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP.pop(config.entry_id)
        _LOGGER.debug(f"remove_config_entry_from_service(): Removed config entry {config.entry_id} from _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP now: {len(_COORDINATOR_PER_CONFIG_ENTRY_ID_MAP)} entries")

class GoeChargerApiV2Service():
    def __init__(self, hass: HomeAssistant, config: ConfigEntry, coordinator: DataUpdateCoordinator):  # pylint: disable=unused-argument
        """Initialize the sensor."""
        self._hass = hass
        self._config = config
        # when we create a new instance of the service, we will reset the map, so that only
        # the last config entry is used for the service calls
        global _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP
        _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP = {}
        _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP[config.entry_id] = coordinator
        _LOGGER.debug(f"__init__(): Added config entry {config.entry_id} to _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP now: {len(_COORDINATOR_PER_CONFIG_ENTRY_ID_MAP)} entries")

        self._stop_in_progress = False

    async def _write_schedule_rules(self, coordinator, rules):
        try:
            result = await coordinator.async_write_key(Tag.SCH_RULES.key, rules, require_ack=True)
        except (ValueError, TypeError) as exc:
            raise ServiceValidationError(f"Failed to write schedule: {exc}") from exc
        if not isinstance(result, dict) or Tag.SCH_RULES.key not in result:
            raise ServiceValidationError("Charger did not acknowledge schedule write")
        # Update the sensor immediately; later charger updates remain authoritative.
        if coordinator.data is not None:
            coordinator.data[Tag.SCH_RULES.key] = deepcopy(result[Tag.SCH_RULES.key]) if isinstance(result[Tag.SCH_RULES.key], list) else deepcopy(rules)
            coordinator.async_update_listeners()
        return result

    async def delete_schedule(self, call: ServiceCall):
        """Delete a 1-based slot, compacting later slots; last deletion writes []."""
        _, coordinator = self.get_coordinator(call)
        current = (coordinator.data or {}).get(Tag.SCH_RULES.key)
        if not isinstance(current, list):
            raise ServiceValidationError("Schedule rules require charger firmware 60+")
        index = call.data.get("index")
        if type(index) is not int or not 1 <= index <= len(current):
            raise ServiceValidationError("index must reference an existing schedule slot")
        rules = deepcopy(current)
        rules.pop(index - 1)
        result = await self._write_schedule_rules(coordinator, rules)
        if call.return_response:
            return {"success": True, "response": result}
        return None

    async def set_schedule(self, call: ServiceCall):
        """Set one schedule slot with human-friendly days, times and behavior."""
        _, coordinator = self.get_coordinator(call)
        if Tag.SCH_RULES.key not in coordinator.data:
            raise ServiceValidationError("Schedule rules require charger firmware 60+")

        current = coordinator.data.get(Tag.SCH_RULES.key)
        if not isinstance(current, list):
            raise ServiceValidationError("No schedule rules available from charger")

        index = call.data.get("index")
        if type(index) is not int or not 1 <= index <= min(len(current) + 1, SCHEDULE_RULE_COUNT):
            raise ServiceValidationError(
                "index must be an existing slot or the next free slot (1-based)"
            )

        rules = deepcopy(current)
        if index == len(rules) + 1:
            rules.append({
                "enabled": False,
                "weekdays": 0,
                "begin": [0, 0, 0],
                "end": [0, 0, 0],
                "control": 1,
        })
        rule = dict(rules[index - 1])

        if not isinstance(rule, dict):
            raise ServiceValidationError("Selected schedule slot is invalid")
        rule = dict(rule)

        if "enabled" in call.data:
            enabled = call.data["enabled"]
            if type(enabled) is not bool:
                raise ServiceValidationError("enabled must be a boolean")
            rule["enabled"] = enabled

        if "days" in call.data:
            days = call.data["days"]
            if not isinstance(days, list) or any(not isinstance(d, str) or d not in SCHEDULE_WEEKDAY_BITS for d in days):
                raise ServiceValidationError("days must be a list of weekday names")
            rule["weekdays"] = 0
            for day in days:
                rule["weekdays"] |= SCHEDULE_WEEKDAY_BITS[day]

        for field, api_field in (("start", "begin"), ("end", "end")):
            if field in call.data:
                value = call.data[field]
                if isinstance(value, datetime.time):
                    parsed = value
                elif isinstance(value, str):
                    try:
                        parsed = datetime.time.fromisoformat(value)
                    except ValueError as exc:
                        raise ServiceValidationError(f"{field} must be HH:MM or HH:MM:SS") from exc
                else:
                    raise ServiceValidationError(f"{field} must be a time")
                if parsed.tzinfo is not None:
                    raise ServiceValidationError(f"{field} must not include a timezone")
                rule[api_field] = [parsed.hour, parsed.minute, parsed.second]

        if "behavior" in call.data or "pv_surplus" in call.data:
            old_control = rule.get("control")
            if type(old_control) is not int or old_control not in (1, 2, 3, 4):
                raise ServiceValidationError("Existing control value is invalid")
            behavior = call.data.get("behavior", "allow" if old_control in (1, 3) else "block")
            pv_surplus = call.data.get("pv_surplus", old_control in (3, 4))
            if behavior not in ("allow", "block") or type(pv_surplus) is not bool:
                raise ServiceValidationError("behavior must be allow/block and pv_surplus boolean")
            rule["control"] = (1 if behavior == "allow" else 2) + (2 if pv_surplus else 0)

        if not any(k in call.data for k in ("enabled", "days", "start", "end", "behavior", "pv_surplus")):
            raise ServiceValidationError("No schedule values provided")
        rules[index - 1] = rule
        result = await self._write_schedule_rules(coordinator, rules)
        if call.return_response:
            return {"success": True, "response": result}
        return None

    async def set_pv_data(self, call: ServiceCall):
        config_id, coordinator = self.get_coordinator(call)
        _LOGGER.debug(f"Service-set_pv_data(): Provided config_id: {config_id} -> using {coordinator.name} serial: {coordinator._serial}")

        require_ack = call.data.get('require_ack', False)
        if not isinstance(require_ack, bool):
            raise ServiceValidationError("require_ack must be a boolean")

        # before we're going to 'post' any data to the cloud, we will check if there is ANY vehicle connected
        if coordinator.intg_type == INTG_TYPE.CHARGER.value and coordinator.mode == WAN:
            # see also binary_sensor.py.is_on()
            a_car_state = coordinator.data.get(Tag.CAR_CONNECTED.key, -1)
            if isinstance(a_car_state, Number):
                if int(a_car_state) < 2:
                    _LOGGER.debug(f"Service-set_pv_data(): No CAR CONNECTED to the Wallbox: API returned 'car' value '{a_car_state}'")
                    message = f"No CAR CONNECTED to the Wallbox: API returned 'car' value '{a_car_state}'"
                    if call.return_response:
                        return {"error": message}
                    if require_ack:
                        raise ServiceValidationError(message)
                    return None

        pgrid = call.data.get('pgrid', None)
        ppv = call.data.get('ppv', 0)
        pakku = call.data.get('pakku', 0)
        if pgrid is not None and is_finite_number(pgrid):
            if not is_finite_number(ppv):
                ppv = 0
            if not is_finite_number(pakku):
                pakku = 0

            payload = {
                "pGrid": float(pgrid),
                "pPv": float(ppv),
                "pAkku": float(pakku)
            }
            _LOGGER.debug(f"Service-set_pv_data(): set PV data: {payload}")
            try:
                resp = await coordinator.async_write_key(Tag.IDS.key, payload, require_ack=require_ack)
                if require_ack and (not isinstance(resp, dict) or resp.get(Tag.IDS.key) != payload):
                    raise ValueError("The charger did not acknowledge PV data")
                if call.return_response:
                    return {
                        "success": "true",
                        "date": str(datetime.datetime.now().time()),
                        "response": resp
                    }

            except (ValueError, TypeError) as exc:
                _LOGGER.debug(f"Service-set_pv_data(): Error {type(exc).__name__}: {exc}")
                if call.return_response:
                    return {"error": str(exc), "date": str(datetime.datetime.now().time())}
                if require_ack:
                    raise ServiceValidationError(str(exc)) from exc

            return None
        if call.return_response:
            return {"error": "No Grid Power provided (or false data)", "date": str(datetime.datetime.now().time())}
        if require_ack:
            raise ServiceValidationError("No Grid Power provided (or false data)")

    async def stop_charging(self, call: ServiceCall):
        if not self._stop_in_progress:
            _LOGGER.debug(f"Service-stop_charging(): Force STOP_CHARGING")
            config_id, coordinator = self.get_coordinator(call)
            self._stop_in_progress = True
            _LOGGER.debug(f"Service-stop_charging(): Provided config_id: {config_id} -> using {coordinator.name} serial: {coordinator._serial}")
            try:
                resp = await coordinator.async_write_key(Tag.FRC.key, 1, require_ack=True)
                if Tag.FRC.key in resp:
                    _LOGGER.debug(f"Service-stop_charging(): STOP_CHARGING: waiting for 5 minutes...")
                    await asyncio.sleep(300)
                    _LOGGER.debug(f"Service-stop_charging(): STOP_CHARGING: 5 minutes are over... disable charging LOCK again")
                    resp = await coordinator.async_write_key(Tag.FRC.key, 0, require_ack=True)

                    self._stop_in_progress = False
                    if call.return_response:
                        return {
                            "success": "true",
                            "date": str(datetime.datetime.now().time()),
                            "response": resp
                        }

                else:
                    _LOGGER.debug(f"response does not contain {Tag.FRC.key}: {resp}")
                    self._stop_in_progress = False
                    if call.return_response:
                        return {"error": "A STOP_CHARGING request could not be send", "date": str(datetime.datetime.now().time())}

            except (ValueError, TypeError) as exc:
                _LOGGER.debug(f"Service-stop_charging(): Error {type(exc).__name__}: {exc}")
                if call.return_response:
                    return {"error": str(exc), "date": str(datetime.datetime.now().time())}
            finally:
                self._stop_in_progress = False
        else:
            if call.return_response:
                return {"error": "A STOP_CHARGING request is already in progress", "date": str(datetime.datetime.now().time())}

    def get_coordinator(self, call):
        global _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP
        config_id = call.data.get('configid', None)
        if config_id is None:
            if len(_COORDINATOR_PER_CONFIG_ENTRY_ID_MAP) == 1:
                coordinator = next(iter(_COORDINATOR_PER_CONFIG_ENTRY_ID_MAP.values()))
            else:
                _LOGGER.warning(f"get_coordinator(): no 'config_id' provided but length of _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP != 1: {len(_COORDINATOR_PER_CONFIG_ENTRY_ID_MAP)}")
                raise ServiceValidationError(f"No 'config_id' provided BUT zero (or multiple) goecharger_api2 config entries registered with the service.")
        else:
            # Fetch the config entry
            entry = self._hass.config_entries.async_get_entry(config_id)
            # Check if it exists and is not disabled
            if entry is not None and not entry.disabled_by:
                if config_id in _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP:
                    coordinator = _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP[config_id]
                else:
                    _LOGGER.warning(f"get_coordinator(): Provided config_id: {config_id} does not exist in _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP")
                    raise ServiceValidationError(f"The selected goecharger_api2 config entry ({config_id}) is not in the internal _COORDINATOR_PER_CONFIG_ENTRY_ID_MAP dictionary.")
            else:
                _LOGGER.warning(f"get_coordinator(): Provided config_id: {config_id} does not exist or is disabled in config entries")
                raise ServiceValidationError(f"The selected goecharger_api2 config entry ({config_id}) is disabled or invalid.")

        return config_id, coordinator