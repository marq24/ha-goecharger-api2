import logging
from copy import deepcopy
from typing import Literal

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_ON, STATE_OFF, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from custom_components.goecharger_api2.pygoecharger_ha import INTG_TYPE
from custom_components.goecharger_api2.pygoecharger_ha.const import SCHEDULE_RULE_COUNT
from custom_components.goecharger_api2.pygoecharger_ha.keys import Tag

from . import GoeChargerDataUpdateCoordinator, GoeChargerBaseEntity
from .const import DOMAIN, SWITCH_SENSORS, CONTROLLER_SWITCH_SENSORS, ExtSwitchEntityDescription

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry, add_entity_cb: AddEntitiesCallback):
    _LOGGER.debug("SWITCH async_setup_entry")
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    entities = []

    if coordinator.intg_type == INTG_TYPE.CHARGER.value:
        for description in SWITCH_SENSORS:
            if coordinator.is_valid_charger_entity(description):
                entity = GoeChargerSwitch(coordinator, description)
                entities.append(entity)

        if coordinator.has_schedule_rules:
            for a_idx in range(SCHEDULE_RULE_COUNT):
                description = ExtSwitchEntityDescription(
                    key=Tag.SCH_RULES.key,
                    idx=a_idx,
                    icon="mdi:calendar-clock",
                    icon_off="mdi:calendar-remove",
                )
                entity = GoeChargerSwitch(coordinator, description)
                entities.append(entity)
    else:
        for description in CONTROLLER_SWITCH_SENSORS:
            entity = GoeChargerSwitch(coordinator, description)
            entities.append(entity)

    add_entity_cb(entities)


class GoeChargerSwitch(GoeChargerBaseEntity, SwitchEntity):
    def __init__(self, coordinator: GoeChargerDataUpdateCoordinator, description: ExtSwitchEntityDescription):
        super().__init__(entity_type=Platform.SWITCH, coordinator=coordinator, description=description)
        self._attr_icon_off = self.entity_description.icon_off

    async def async_turn_on(self, **kwargs):
        """Turn on the switch."""
        try:
            if self.entity_description.idx is not None:
                if self.data_key in self.coordinator.data:
                    # we have to write all values of the object... [not only the set one]
                    obj = self.coordinator.data[self.data_key]
                    if self.data_key == Tag.SCH_RULES.key:
                        if isinstance(obj, list) and len(obj) > int(self.entity_description.idx):
                            obj = deepcopy(obj)
                            obj[int(self.entity_description.idx)]["enabled"] = True
                        else:
                            _LOGGER.warning(f"async_turn_on: for {self.data_key} with index not found in data: {len(self.coordinator.data)}")
                            return "unavailable"
                    else:
                        if self.entity_description.is_zero_or_one:
                            obj[self.entity_description.idx] = 1
                        else:
                            obj[self.entity_description.idx] = True
                else:
                    _LOGGER.warning(f"async_turn_on: for {self.data_key} with index not found in data: {len(self.coordinator.data)}")
                    return "unavailable"
            else:
                if self.entity_description.is_zero_or_one:
                    obj = 1
                else:
                    obj = True

            await self.coordinator.async_write_key(self.data_key, obj, self)
            return self.coordinator.data[self.data_key]

        except ValueError:
            return "unavailable"

    async def async_turn_off(self, **kwargs):
        """Turn off the switch."""
        try:
            if self.entity_description.idx is not None:
                if self.data_key in self.coordinator.data:
                    # we have to write all values of the object... [not only the set one]
                    obj = self.coordinator.data[self.data_key]
                    if self.data_key == Tag.SCH_RULES.key:
                        if isinstance(obj, list) and len(obj) > int(self.entity_description.idx):
                            obj = deepcopy(obj)
                            obj[int(self.entity_description.idx)]["enabled"] = False
                        else:
                            _LOGGER.warning(f"async_turn_on: for {self.data_key} with index not found in data: {len(self.coordinator.data)}")
                            return "unavailable"
                    else:
                        if self.entity_description.is_zero_or_one:
                            obj[self.entity_description.idx] = 0
                        else:
                            obj[self.entity_description.idx] = False
                else:
                    _LOGGER.warning(f"async_turn_off: for {self.data_key} with index not found in data: {len(self.coordinator.data)}")
                    return "unavailable"
            else:
                if self.entity_description.is_zero_or_one:
                    obj = 0
                else:
                    obj = False

            await self.coordinator.async_write_key(self.data_key, obj, self)
            return self.coordinator.data[self.data_key]
        except ValueError:
            return "unavailable"

    @property
    def is_on(self) -> bool | None:
        try:
            value = None
            if self.coordinator.data is not None:
                if self.data_key in self.coordinator.data:
                    if self.entity_description.idx is not None:
                        if self.data_key == Tag.SCH_RULES.key:
                            # return the boolean value instantly...
                            value = self.coordinator.data[self.data_key]
                            if isinstance(value, list) and len(value) > int(self.entity_description.idx):
                                value = value[self.entity_description.idx]
                                if isinstance(value, dict) and "enabled" in value:
                                    return bool(value["enabled"])
                            return False
                        else:
                            value = self.coordinator.data[self.data_key][self.entity_description.idx]
                    else:
                        value = self.coordinator.data[self.data_key]
                else:
                    if len(self.coordinator.data) > 0:
                        _LOGGER.info(f"is_on: for `{self.data_key}` not found in data: {len(self.coordinator.data)}")
                if value is None or value == "":
                    value = None

        except KeyError:
            _LOGGER.warning(f"is_on caused KeyError for: {self.data_key}")
            value = None
        except TypeError:
            return None

        if not isinstance(value, bool):
            if isinstance(value, int):
                if value > 0:
                    value = True
                else:
                    value = False
            elif isinstance(value, str):
                # parse anything else then 'on' to False!
                if value.lower() == 'on':
                    value = True
                else:
                    value = False
            else:
                value = False

        return value

    @property
    def state(self) -> Literal["on", "off"] | None:
        """Return the state."""
        if (is_on := self.is_on) is None:
            return None
        return STATE_ON if is_on else STATE_OFF

    @property
    def icon(self):
        """Return the icon of the sensor."""
        if self._attr_icon_off is not None and self.state == STATE_OFF:
            return self._attr_icon_off
        else:
            return super().icon

    @property
    def available(self):
        """Return True if entity is available."""
        if self.data_key == Tag.SCH_RULES.key and self.entity_description.idx is not None:
            if self.coordinator.data is not None and self.data_key in self.coordinator.data:
                value = self.coordinator.data[self.data_key]
                if isinstance(value, list):
                    if len(value) <= int(self.entity_description.idx):
                        return False
        return super().available

    def _name_internal(self, device_class_name, platform_translations):
        name = super()._name_internal(device_class_name, platform_translations)
        if isinstance(name, str) and self.data_key == Tag.SCH_RULES.key and self.entity_description.idx is not None:
            if self.coordinator.data is not None and self.data_key in self.coordinator.data:
                sched_string = self.coordinator.schedule_rule_summary(self.coordinator.data[self.data_key], int(self.entity_description.idx))
                if sched_string is not None and len(sched_string) > 0:
                    return f"{name} [{sched_string}]"

        return name