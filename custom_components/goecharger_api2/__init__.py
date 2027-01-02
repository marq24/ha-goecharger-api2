import asyncio
import json
import logging
import random
import time as time_module
from collections import ChainMap
from datetime import timedelta
from pathlib import Path
from typing import Any, Final

from aiohttp import ClientConnectionError

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_HOST,
    CONF_TYPE,
    CONF_ID,
    CONF_SCAN_INTERVAL,
    CONF_MODE,
    CONF_TOKEN,
    CONF_PASSWORD,
    CONF_DELAY,
    EVENT_HOMEASSISTANT_STARTED,
    Platform
)
from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant, Event, SupportsResponse, CoreState, valid_entity_id
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import entity_registry, device_registry, translation
from homeassistant.helpers.device_registry import DeviceEntry
from homeassistant.helpers.entity import Entity, EntityDescription
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval, async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.loader import async_get_integration
from homeassistant.util.enum import lru_cache

try:
    from homeassistant.helpers.typing import Undefined as HA_UNDEFINED  # type: ignore[attr-defined]
except ImportError:
    from homeassistant.helpers.typing import UNDEFINED as HA_UNDEFINED

from custom_components.goecharger_api2.pygoecharger_ha import (
    GoeChargerApiV2Bridge,
    TRANSLATIONS,
    INTG_TYPE,
    TargetedEvent,
    NonNullDict
)
from custom_components.goecharger_api2.pygoecharger_ha.const import SCHEDULE_WEEKDAY_BITS
from custom_components.goecharger_api2.pygoecharger_ha.keys import Tag
from .const import (
    DOMAIN,
    UUID_PREFIX,
    LAN,
    WAN,
    NAME,
    MANUFACTURER,
    PLATFORMS,
    STARTUP_MESSAGE,
    SERVICE_SET_PV_DATA,
    SERVICE_STOP_CHARGING,
    SERVICE_SET_SCHEDULE,
    SERVICE_DELETE_SCHEDULE,
    CONF_11KWLIMIT,
    CONF_INTEGRATION_TYPE
)
from .entity import CustomFriendlyNameEntity
from .service import GoeChargerApiV2Service, add_config_entry_to_service, remove_config_entry_from_service

_LOGGER: logging.Logger = logging.getLogger(__package__)

SCAN_INTERVAL = timedelta(seconds=10)
CLIENT_COMMUNICATION_ERROR_DELAY_IN_SECONDS: Final = 120 # 2min
WEBSOCKET_WATCHDOG_INTERVAL: Final = timedelta(minutes=5, seconds=1)
COMMUNICATION_MODE_WEBSOCKET: Final = "WEBSOCKET"
COMMUNICATION_MODE_HTTPGET: Final = "HTTPGET"
ACTIVE_CHARGER_COUNTER: Final = "active_charger_counter"


@lru_cache(maxsize=1)
def _load_en_translations_sync() -> dict[str, Any]:
    _en_translations_path = Path(__file__).resolve().parent / "translations" / "en.json"
    with _en_translations_path.open(encoding="utf-8") as file:
        return json.load(file)

async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry):
    if config_entry.version == 1:
        if config_entry.data is not None and len(config_entry.data) > 0:
            _LOGGER.info(f"async_migrate_entry(): Migrating configuration from version {config_entry.version}.{config_entry.minor_version}")
            if config_entry.options is not None and len(config_entry.options):
                new_data = {**config_entry.data, **config_entry.options}
            else:
                new_data = config_entry.data
            hass.config_entries.async_update_entry(config_entry, data=new_data, options={}, version=2, minor_version=0)
            _LOGGER.info(f"async_migrate_entry(): Migration to configuration version {config_entry.version}.{config_entry.minor_version} successful")

    # migrate device registry entries -> actually we DELETE ALL...
    if config_entry.version == 2 and config_entry.minor_version == 0:
        try:
            _LOGGER.info(f"async_migrate_entry(): Migrating configuration from version {config_entry.version}.{config_entry.minor_version}")
            a_device_reg = device_registry.async_get(hass)
            if a_device_reg is not None:
                all_devices = device_registry.async_entries_for_config_entry(a_device_reg, config_entry.entry_id)
                for a_device in all_devices:
                    _LOGGER.debug(f"async_migrate_entry(): PURGING device: {a_device.id}")
                    a_device_reg.async_remove_device(device_id=a_device.id)

        except BaseException as ex:
            _LOGGER.warning(f"async_migrate_entry(): '_migrate_to_2_1' failed: {type(ex).__name__} - {ex}")

        hass.config_entries.async_update_entry(config_entry, version=2, minor_version=1)
        _LOGGER.info(f"async_migrate_entry(): Migration to configuration version {config_entry.version}.{config_entry.minor_version} successful")

    if config_entry.version == 2 and config_entry.minor_version == 1:
        try:
            await _migrate_to_2_2(hass, config_entry)
        except BaseException as ex:
            _LOGGER.warning(f"async_migrate_entry(): '_migrate_to_2_2' failed: {type(ex).__name__} - {ex}")

    return True

async def _migrate_to_2_2(hass, config_entry):
    _LOGGER.info(f"_migrate_to_2_2(): Migrating configuration from version {config_entry.version}.{config_entry.minor_version}")
    en_entity_keys = (await hass.async_add_executor_job(_load_en_translations_sync)).get("entity", {})
    a_registry = entity_registry.async_get(hass)
    serial_part = f"_{config_entry.data.get(CONF_ID)}_"
    is_wan = config_entry.data.get(CONF_MODE) == WAN
    entities = entity_registry.async_entries_for_config_entry(a_registry, config_entry.entry_id)

    valid_entities = {}
    unknown_entities = []
    for a_entity in entities:
        entity_id_parts = a_entity.entity_id.split('.')
        # the 2.1 unique_id:
        # return f"{DOMAIN}.{self.entity_id.split('.')[1]}".lower()

        a_platform = entity_id_parts[0].lower()
        valid_platform_entity_ids = en_entity_keys.get(a_platform, {})
        a_entity_key = entity_id_parts[1].lower()

        # WAN and LAN entity_id should both start with 'goe' (WLAN: goe_wan)
        if not a_entity_key.startswith("goe"):
            continue
        _, sep, a_translation_key = a_entity_key.partition(serial_part)
        if not sep:
            continue

        a_internal_key = f"{a_platform}.{a_translation_key}"
        if a_translation_key in valid_platform_entity_ids:
            a_obj = {"platform": a_platform, "key": a_translation_key, "entity": a_entity}
            if a_internal_key in valid_entities:
                _LOGGER.warning(f"_migrate_to_2_2(): DUPLICATED KEY {a_internal_key} -> existing: {valid_entities[a_internal_key]} | new: {a_obj}")
            valid_entities[a_internal_key] = a_obj
        else:
            # WE CAN NOT MIGRATE to the new unique_ids
            _LOGGER.warning(f"{a_translation_key} NOT FOUND for {a_platform} - you should/must remove entity: `{a_entity.entity_id}`")
            unknown_entities.append(a_internal_key)

    if len(unknown_entities) == 0 and len(valid_entities) == len(entities):
        for a_internal_key, a_obj in valid_entities.items():
            updated_unique_id = f"{UUID_PREFIX}{a_obj['platform']}.{'goe_wlan' if is_wan else 'goe'}{serial_part}{a_obj["key"]}".lower()
            a_entity = a_obj["entity"]
            _LOGGER.debug(f"_migrate_to_2_2(): Entity ID: {a_entity.entity_id}, Unique ID: {a_entity.unique_id} will be updated to NEW Unique ID: {updated_unique_id}")
            a_registry.async_update_entity(a_entity.entity_id, new_unique_id=updated_unique_id)

        hass.config_entries.async_update_entry(config_entry, version=2, minor_version=2)
        _LOGGER.info(f"_migrate_to_2_2(): Migration to configuration version {config_entry.version}.{config_entry.minor_version} successful")
    else:
        _LOGGER.warning(f"_migrate_to_2_2(): NOT ALL entities could be migrated - len(unknown_entities) {len(unknown_entities)} > 0 OR len(valid_entities) {len(valid_entities)} != len(entities) {len(entities)} -> migration NOT COMPLETED!")


async def async_setup(hass: HomeAssistant, config: dict):  # pylint: disable=unused-argument
    """Set up this integration using YAML is not supported."""
    return True


async def verify_usage(hass: HomeAssistant, config_entry: ConfigEntry, lang_map):
    try:
        _LOGGER.debug(f"verify_usage(): init - wait 30 seconds more...")
        await asyncio.sleep(30)
        _LOGGER.debug(f"verify_usage(): starting with verification")
        loaded_entries = hass.config_entries.async_loaded_entries(DOMAIN)
        if loaded_entries:
            if len(loaded_entries) > 8:
                last_notify_ts = int(loaded_entries[0].data.get("verify_usage_notification", 0))
                elapsed = time_module.time() - last_notify_ts
                if elapsed > (60 * 24 * 60 * 60):
                    try:
                        notify_id = f"{DOMAIN}_verify_user_notification"
                        persistent_notification.async_create(hass,
                                                             title=lang_map["verify_usage_title"],
                                                             message=lang_map["verify_usage_msg"],
                                                             notification_id=notify_id)

                        all_entries = hass.config_entries.async_entries(DOMAIN)
                        ts = int(time_module.time())
                        for a_entry in all_entries:
                            new_data = {**a_entry.data}
                            new_data["verify_usage_notification"] = ts
                            hass.config_entries.async_update_entry(a_entry, data=new_data)
                        async def auto_dismiss_in_4_h():
                            try:
                                await asyncio.sleep(4*60*60)
                            except asyncio.CancelledError:
                                _LOGGER.debug(f"auto_dismiss() cancelled")
                            await hass.services.async_call("persistent_notification", "dismiss", {"notification_id": notify_id})

                        # show the message for 4h after the start - then auto cancel it
                        config_entry.async_create_background_task(hass, auto_dismiss_in_4_h(), name="auto_dismiss_notification")

                    except BaseException as e:
                        _LOGGER.debug(f"persistent_notification() caused {type(e).__name__} - {e}", stack_info=True)
                else:
                    _LOGGER.debug(f"persistent_notification() just notified less then 30 days ago")
            else:
                _LOGGER.debug(f"verify_usage() verified: {len(loaded_entries)}")

    except asyncio.CancelledError:
        _LOGGER.debug(f"verify_usage() cancelled")


async def async_setup_entry(hass: HomeAssistant, config_entry: ConfigEntry):
    # ok starting the init sequence...
    run_verify_usage = False
    if DOMAIN not in hass.data:
        the_integration = await async_get_integration(hass, DOMAIN)
        intg_version = the_integration.version if the_integration is not None else "UNKNOWN"
        _LOGGER.info(STARTUP_MESSAGE % intg_version)
        hass.data.setdefault(DOMAIN, {"manifest_version": intg_version})
        run_verify_usage = True

    lang = hass.config.language.lower()
    if lang in TRANSLATIONS:
        lang_map = TRANSLATIONS[lang]
    else:
        lang_map = TRANSLATIONS["en"]

    coordinator = GoeChargerDataUpdateCoordinator(hass, config_entry)
    a_pwd = config_entry.data.get(CONF_PASSWORD, None)
    if a_pwd is not None and len(a_pwd.strip()) > 0:
        use_websocket = True
        try:
            if not await coordinator.start_websocket_and_wait_for_first_data(is_integration_init=True):
                _LOGGER.warning(f"async_setup_entry(): The coordinator.start_websocket_and_wait_for_first_data() as returned FALSE")
                raise ConfigEntryNotReady(lang_map["coord_no_device_data"])

        except BaseException as exc:
            if isinstance(exc, ConfigEntryNotReady):
                raise exc
            _LOGGER.error(f"async_setup_entry(): Error starting websocket connection: {type(exc).__name__} - {exc}", stack_info=True)
            raise ConfigEntryNotReady(lang_map["websocket_start_failed"])
    else:
        use_websocket = False
        await coordinator.async_refresh()
        if not coordinator.last_update_success:
            raise ConfigEntryNotReady
        else:
            if not await coordinator.read_versions():
                raise ConfigEntryNotReady("Could not read versions from charger/controller! - please enable debug logging to see more details!")

    # register our platforms (sensor, switch, number, etc.)
    hass.data[DOMAIN][config_entry.entry_id] = coordinator
    await hass.config_entries.async_forward_entry_setups(config_entry, PLATFORMS)

    # initialize our service...
    if coordinator.intg_type == INTG_TYPE.CHARGER.value:
        if ACTIVE_CHARGER_COUNTER not in hass.data[DOMAIN]:
            hass.data[DOMAIN][ACTIVE_CHARGER_COUNTER] = 0
        hass.data[DOMAIN][ACTIVE_CHARGER_COUNTER] = hass.data[DOMAIN][ACTIVE_CHARGER_COUNTER] + 1

        if not hass.services.has_service(DOMAIN, SERVICE_SET_PV_DATA):
            _LOGGER.info(f"async_setup_entry(): Activate go-eCharger SERVICES")
            service = GoeChargerApiV2Service(hass, config_entry, coordinator)
            hass.services.async_register(DOMAIN, SERVICE_SET_PV_DATA, service.set_pv_data,
                                         supports_response=SupportsResponse.OPTIONAL)
            if coordinator.has_schedule_rules:
                hass.services.async_register(DOMAIN, SERVICE_SET_SCHEDULE, service.set_schedule,
                                             supports_response=SupportsResponse.OPTIONAL)
                hass.services.async_register(DOMAIN, SERVICE_DELETE_SCHEDULE, service.delete_schedule,
                                             supports_response=SupportsResponse.OPTIONAL)
        else:
            # we need to let the service know the config-entry...
            add_config_entry_to_service(config_entry, coordinator)

    # finally, register the websocket-connection watchdog...
    if use_websocket:
        # ws watchdog...
        if hass.state is CoreState.running:
            _LOGGER.debug(f"async_setup_entry(): starting watchdog INSTANTLY")
            await coordinator.start_watchdog()
        else:
            _LOGGER.debug(f"async_setup_entry(): starting watchdog delayed... (when EVENT_HOMEASSISTANT_STARTED is fired)")
            hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, coordinator.start_watchdog)

    if run_verify_usage:
        async def _async_handle_boot_complete(event):
            config_entry.async_create_background_task(hass, verify_usage(hass, config_entry, lang_map), name="verify_usage")
        hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _async_handle_boot_complete)

    # ok we are done...
    _LOGGER.info(f"async_setup_entry(): integration setup complete for {config_entry.entry_id}")
    return True


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(config_entry, PLATFORMS)

    if unload_ok:
        if DOMAIN in hass.data:
            if config_entry.entry_id in hass.data[DOMAIN]:
                coordinator = hass.data[DOMAIN][config_entry.entry_id]
                coordinator.cancel_existing_debouncer()
                coordinator.stop_watchdog()
                hass.data[DOMAIN].pop(config_entry.entry_id)
                if coordinator.intg_type == INTG_TYPE.CHARGER.value:
                    hass.data[DOMAIN][ACTIVE_CHARGER_COUNTER] = hass.data[DOMAIN][ACTIVE_CHARGER_COUNTER] - 1
                    remove_config_entry_from_service(config_entry)

                    # ONLY remove the SERVICES if this is the LAST ACTIVE config_entry that will be unloaded!
                    if hass.data[DOMAIN][ACTIVE_CHARGER_COUNTER] == 0:
                        _LOGGER.info(f"async_unload_entry(): Unloading last active go-eCharger - will remove SERVICES")
                        hass.services.async_remove(DOMAIN, SERVICE_SET_PV_DATA)
                        hass.services.async_remove(DOMAIN, SERVICE_STOP_CHARGING)
                        if coordinator.has_schedule_rules:
                            hass.services.async_remove(DOMAIN, SERVICE_SET_SCHEDULE)
                            hass.services.async_remove(DOMAIN, SERVICE_DELETE_SCHEDULE)

                # finally clearing the data...
                coordinator.clear_data()
    return unload_ok


async def async_remove_config_entry_device(hass: HomeAssistant, config_entry: ConfigEntry, device_entry: DeviceEntry) -> bool:
    coordinator = hass.data[DOMAIN][config_entry.entry_id]
    # Only handle devices belonging to this integration/config entry
    if hasattr(device_entry, "config_entry_id") and config_entry.entry_id != device_entry.config_entry_id:
        return False

    if not any(identifier[0] == DOMAIN for identifier in device_entry.identifiers):
        return False

    # Allow removing dynamic child devices like vehicles/loadpoints.
    return coordinator is not None


class GoeChargerDataUpdateCoordinator(DataUpdateCoordinator):

    _debounced_update_task: asyncio.Task | None = None
    _watchdog = None
    _ws_start_task: asyncio.Task | None = None

    def schedule_rule_summary(self,rules: list, index: int, short: bool = False) -> str | None:
        """Return a localized schedule summary (1-based index)."""
        if not isinstance(rules, list) or not 0 <= index < len(rules):
            return None

        rule = rules[index]
        if not isinstance(rule, dict):
            return None
        weekdays = rule.get("weekdays", 0)
        if type(weekdays) is not int or not 0 <= weekdays <= 127:
            return None

        translations = self.lang_map["sch_rules"]
        days = [translations[day] for day, bit in SCHEDULE_WEEKDAY_BITS.items() if weekdays & bit]
        try:
            begin = rule["begin"]
            end = rule["end"]

            start_time = f"{begin[0]:02d}:{begin[1]:02d}"
            end_time = f"{end[0]:02d}:{end[1]:02d}"

        except (KeyError, IndexError, TypeError, ValueError):
            return None

        control = rule.get("control")
        if type(control) is not int or control not in (1, 2, 3, 4):
            return None

        behavior = "allow" if control in (1, 3) else "block"
        pv_surplus = control in (3, 4)

        prefix = "" if short else f"{self.lang_map.get(behavior, 'allow')} "
        suffix = f" ({self.lang_map['with_pv_plus']})" if pv_surplus and not short else ""

        return f"{prefix}{', '.join(days)}, {start_time} - {end_time}{suffix}"

    def __init__(self, hass: HomeAssistant, config_entry):
        self._watchdog = None
        self._ws_start_task = None
        self._ws_restart_lock = asyncio.Lock()
        self._force_classic_requests = False

        lang = hass.config.language.lower()
        self.name = config_entry.title
        # only if the migraton was successful, we're going to use our new uuids!
        self.use_v2_2_uuids = config_entry.version >= 2 and config_entry.minor_version >= 2

        # are we a charger or a controller ?! (by default we are obvious a go-eCharger)
        self.intg_type = INTG_TYPE.CHARGER.value
        if CONF_INTEGRATION_TYPE in config_entry.data and config_entry.data.get(CONF_INTEGRATION_TYPE) == INTG_TYPE.CONTROLLER.value:
            self.intg_type = INTG_TYPE.CONTROLLER.value

        if CONF_MODE in config_entry.data and config_entry.data.get(CONF_MODE) == WAN:
            self.mode = WAN
            self.bridge = GoeChargerApiV2Bridge(
                web_session=async_get_clientsession(hass),
                intg_type=self.intg_type,
                host=None,
                access_password=config_entry.data.get(CONF_PASSWORD, None),
                serial=config_entry.data.get(CONF_ID),
                token=config_entry.data.get(CONF_TOKEN),
                lang=lang)
        else:
            self.mode = LAN
            self.bridge = GoeChargerApiV2Bridge(
                web_session=async_get_clientsession(hass),
                intg_type=self.intg_type,
                host=config_entry.data.get(CONF_HOST),
                access_password=config_entry.data.get(CONF_PASSWORD, None),
                serial=None,
                token=None,
                lang=lang)

        global SCAN_INTERVAL
        SCAN_INTERVAL = timedelta(seconds=config_entry.data.get(CONF_SCAN_INTERVAL, 5))
        self._serial = config_entry.data.get(CONF_ID)

        self.lang_map = None
        if lang in TRANSLATIONS:
            self.lang_map = TRANSLATIONS[lang]
        else:
            self.lang_map = TRANSLATIONS["en"]

        # config_entry only need for providing the '_device_info_dict'...
        self._config_entry = config_entry
        self._is_core_wallbox = None
        self._device_info_dict = {}
        self._device_info_model_raw = None
        self.is_loadbalancer_group_id_set = False
        self.limit_to16a = False
        self._has_schedule_rules = None
        a_comm_mode = self._config_entry.data.get(CONF_PASSWORD, None)
        if a_comm_mode is not None and len(a_comm_mode.strip()) > 0:
            self._comm_mode = COMMUNICATION_MODE_WEBSOCKET
        else:
            self._comm_mode = COMMUNICATION_MODE_HTTPGET

        self._cards_as_object_present = False
        self._CLIENT_COMMUNICATION_ERROR_TS = 0
        self._CLIENT_COMMUNICATION_ERROR_COUNT = 0
        self._RESTART_TRIGGERED = False
        self._debounced_update_task = None
        if config_entry.data.get(CONF_DELAY, False):
            self._ws_data_update_notify_interval_in_seconds = SCAN_INTERVAL.seconds
        else:
            # minimum update interval - no matter how fast the websocket will push the
            # data, we only update HA only every second...
            self._ws_data_update_notify_interval_in_seconds = 1

        # just to keep track if we allow a forced ws restart...
        self._integration_start = time_module.time()

        # a MAP that contains all entities that are by the integration
        self.entities = {}
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=SCAN_INTERVAL)

    async def call_later_update_device_registry(self, now:Any):
        _LOGGER.debug(f"call_later_update_device_registry(): called with '{now}'")
        if self._comm_mode == COMMUNICATION_MODE_WEBSOCKET:
            if self.hass is not None:
                a_device_reg = device_registry.async_get(self.hass)
                if self._device_info_dict is None or len(self._device_info_dict) == 0 or "identifiers" not in self._device_info_dict:
                    _LOGGER.info(f"call_later_update_device_registry(): device registry update skipped - no identifiers available yet")
                    return

                if a_device_reg is not None:
                    if hasattr(a_device_reg, "async_get_device_by_identifier"):
                        device = a_device_reg.async_get_device_by_identifier(identifier=next(iter(self._device_info_dict["identifiers"])), config_entry_id=self.config_entry.entry_id)
                    else:
                        device = a_device_reg.async_get_device(identifiers=self._device_info_dict["identifiers"])
                    if device:
                        _LOGGER.info(f"call_later_update_device_registry(): device registry update triggered for device {device.name}")
                        if self.bridge.ws_connected and self.bridge.ws_check_last_update():
                            f_model = f"{self._device_info_model_raw} ✅"
                        else:
                            f_model = f"{self._device_info_model_raw} ⛔"

                        a_device_reg.async_update_device(
                            device.id,
                            model=f_model
                        )

    def cards_as_object_present(self):
        return self._cards_as_object_present

    async def force_async_update_now(self):
        """This method should be called when the integration wants that the current data of the coordinator will be updated"""

        # 1. ignoring all force update requests in the first 5 minutes after an integration restart...
        delta_since_start = time_module.time() - self._integration_start
        if delta_since_start < 300:
            _LOGGER.info(f"force_async_update_now(): Ignoring force update request in the first 5 minutes after integration restart - wait for {int(300-delta_since_start)} seconds before retrying.")
            return

        # 2. ignoring all force update requests after a fresh initialized ws_connection!
        delta_since_ws_connect = time_module.time() - self.bridge.ws_connection_start
        if delta_since_ws_connect < 120:
            _LOGGER.info(f"force_async_update_now(): Ignoring force update request in the first 2 minutes after a fresh ws_connection - wait for {int(120-delta_since_ws_connect)} seconds before retrying.")
            return

        # 3. ok integration restart is at least 5min ago - and the last ws_connection is also older than two minutes...
        # now disconnect the ws()...
        async with self._ws_restart_lock:
            _LOGGER.debug(f"force_async_update_now(): RESTARTING websocket connection (step 1/3) - first end the current connection!")
            self._check_for_ws_task_and_cancel_if_running()

            # before we RECONNECT, we sleep for two seconds...
            await asyncio.sleep(2)

            # finally, restart with our new method!
            _LOGGER.debug(f"force_async_update_now(): RESTARTING websocket connection (step 2/3) - now trying to reconnect")
            if not await self.start_websocket_and_wait_for_first_data(is_integration_init=False):
                _LOGGER.info(f"force_async_update_now(): requested restart of websocket connection FAILED! - we need to rely on the watchdog now!")
            else:
                _LOGGER.debug(f"force_async_update_now(): RESTARTING websocket connection (step 3/3) - new connection established - all good!")

    async def start_websocket_and_wait_for_first_data(self, is_integration_init:bool=False):
        self.bridge.ws_set_coordinator(coordinator=self)

        # 1. Create an event to signal when the connection is established/ready
        # we need for sure all SYSTEM and VERSION tags...
        connected_event = TargetedEvent(is_charger=self.bridge.isCharger)

        # 2. Pass the event into your background task
        target = self.bridge.ws_connect(a_event=connected_event)
        self._ws_start_task = self._config_entry.async_create_background_task(self.hass, target, "ws_connection")

        if self._ws_start_task is None:
            raise ConfigEntryNotReady(self.lang_map["ws_start_task_is_none"])

        # 3. Wait ONLY until the first message is processed (or time out)
        try:
            async with asyncio.timeout(60):  # Protect against hanging forever
                await connected_event.wait()

        except TimeoutError:
            _LOGGER.warning("start_websocket_and_wait_for_first_data(): Connection to websocket timed out after one minute!")
            self._ws_start_task.cancel()
            # NOT SURE WHAT TO DO NOW ???!
            raise ConfigEntryNotReady(self.lang_map["ws_fetch_essential_data_timed_out"])

        # we must check, if connected_event has errors...
        if connected_event.has_errors():
            _LOGGER.warning(f"start_websocket_and_wait_for_first_data(): Connection to websocket established, but errors occurred: {connected_event._error}")
            return False

        # only AFTER the required tags are available... continue...
        _LOGGER.debug(f"start_websocket_and_wait_for_first_data(): Connection to websocket established!")

        if is_integration_init:
            try:
                if not await self.read_versions():
                    return False
            except BaseException as exc:
                _LOGGER.warning(f"start_websocket_and_wait_for_first_data(): Could not call 'self.read_versions()' : {type(exc).__name__} - {exc}", stack_info=True)
                return False

        _LOGGER.debug(f"start_websocket_and_wait_for_first_data(): task created {self._ws_start_task.get_coro()}")
        async_call_later(self.hass, 10, self.call_later_update_device_registry)
        if self.data is not None and hasattr(self.data, "keys"):
            l_data = list(self.data.keys())
        else:
            l_data = "[self.data is NONE?! - or no 'keys()']"
        _LOGGER.info(f"Essential device data is available after WebSocket connection has been established - that's just so GREAT! Available keys: {l_data} so let's move on...")
        return True

    async def start_watchdog(self, event=None):
        """Start websocket watchdog."""
        await self._async_watchdog_check()
        self._watchdog = async_track_time_interval(
            self.hass,
            self._async_watchdog_check,
            WEBSOCKET_WATCHDOG_INTERVAL,
        )

    def stop_watchdog(self):
        if hasattr(self, "_watchdog") and self._watchdog is not None:
            self._watchdog()
            async_call_later(self.hass, 5, self.call_later_update_device_registry)

    def _check_for_ws_task_and_cancel_if_running(self):
        if self._ws_start_task is not None and not self._ws_start_task.done():
            _LOGGER.debug(f"Watchdog: websocket connect task is still running - canceling it...")
            try:
                canceled = self._ws_start_task.cancel()
                _LOGGER.debug(f"Watchdog: websocket connect task was CANCELED? {canceled}")
            except BaseException as ex:
                _LOGGER.info(f"Watchdog: websocket connect task cancel failed: {type(ex).__name__} - {ex}")
            self._ws_start_task = None

    async def _async_watchdog_check(self, *_):
        if not self.bridge.ws_connected:
            self._check_for_ws_task_and_cancel_if_running()
            _LOGGER.info(f"Watchdog: websocket connect required")
            self.bridge.ws_set_coordinator(coordinator=self)
            self._ws_start_task = self._config_entry.async_create_background_task(self.hass, self.bridge.ws_connect(), "ws_connection")
            if self._ws_start_task is not None:
                _LOGGER.debug(f"Watchdog: task created {self._ws_start_task.get_coro()}")
                async_call_later(self.hass, 10, self.call_later_update_device_registry)
        else:
            _LOGGER.debug(f"Watchdog: websocket is connected")
            if not self.bridge.ws_check_last_update():
                self._check_for_ws_task_and_cancel_if_running()
                async_call_later(self.hass, 5, self.call_later_update_device_registry)

    # Callable[[Event], Any]
    def __call__(self, evt: Event) -> bool:
        _LOGGER.debug(f"Event arrived: {evt}")
        return True

    def clear_data(self):
        _LOGGER.debug(f"clear_data called...")
        self._check_for_ws_task_and_cancel_if_running()
        self.bridge.clear_data()
        if self.data is not None:
            self.data.clear()
        self._CLIENT_COMMUNICATION_ERROR_TS = 0
        self._CLIENT_COMMUNICATION_ERROR_COUNT = 0
        self._RESTART_TRIGGERED = False
        self.cancel_existing_debouncer()
        self._debounced_update_task = None
        self._has_schedule_rules = None

    async def trigger_restart_delayed(self) -> None:
        # Generate a random sleep time between 1 and 5 minutes (60 and 300 seconds)
        random_seconds = random.uniform(60, 300)
        # random_seconds = random.uniform(60, 120)
        _LOGGER.info(f"trigger_restart_delayed(): Sleeping for {random_seconds:.2f} seconds...")
        await asyncio.sleep(random_seconds)
        _LOGGER.info(f"trigger_restart_delayed(): --- RELOAD INTEGRATION NOW ---")
        await self.hass.config_entries.async_reload(self._config_entry.entry_id)

    def cancel_existing_debouncer(self):
        if self._debounced_update_task is not None and not self._debounced_update_task.done():
            self._debounced_update_task.cancel()

    def request_update_in_sec(self, seconds: float):
        self.cancel_existing_debouncer()
        self._debounced_update_task = asyncio.create_task(self._debounce_coordinator_update(seconds))

    async def _debounce_coordinator_update(self, seconds: float):
        await asyncio.sleep(seconds)
        await self.async_refresh()

    def handle_write_result(self, a_type, value, key, result, entity):
        if self.bridge.ws_connected:
            # when using websocket - the writing result will be handled
            # already in the ws-response processor...
            return
        else:
            _LOGGER.debug(f"handle_write_result() {a_type} result: {result}")

        if key in result:
            self.data[key] = result[key]
        else:
            _LOGGER.error(f"handle_write_result() could not write {a_type} value: '{value}' to: {key} result was: {result}")

        do_refresh = True
        if self.intg_type == INTG_TYPE.CHARGER.value:
            # since we do not force an update when setting PV surplus data, we 'patch' internally our values
            if key == Tag.IDS.key:
                self.data = ChainMap({}, self.bridge._ws_states, self.bridge._config, self.bridge._states, self.bridge._versions)
                self.async_update_listeners()
                do_refresh = False

            elif key == Tag.INTERNAL_FORCE_REFRESH_ALL.key:
                self.request_update_in_sec(2.5)
                do_refresh = False

        if do_refresh:
            if entity is not None:
                entity.async_schedule_update_ha_state(force_refresh=True)
            #self.request_update_in_sec(10)

    def _handle_client_connection_error(self, msg: str, exception: Exception):
        # ok, we have issues communicating with the Wallbox...
        # let's delay the next request at least by 2 minutes
        # to allow the wallbox to become alive again?!
        self._CLIENT_COMMUNICATION_ERROR_TS = time_module.time()
        self._CLIENT_COMMUNICATION_ERROR_COUNT += 1
        if self._CLIENT_COMMUNICATION_ERROR_COUNT > 5:
            _LOGGER.warning(f"{msg}: Too many ClientConnectionError #{self._CLIENT_COMMUNICATION_ERROR_COUNT} while fetching data: {type(exception).__name__} - {exception} - will try to restart integration.", stack_info=True)
            if not self._RESTART_TRIGGERED:
                _LOGGER.info(f"{msg}: TRIGGER RESTART...")
                self._RESTART_TRIGGERED = True
                self.hass.async_create_task(self.trigger_restart_delayed())
        else:
            _LOGGER.info(f"{msg}: ClientConnectionError #{self._CLIENT_COMMUNICATION_ERROR_COUNT} while fetching data: {type(exception).__name__} - {exception}", stack_info=True)

    async def _async_update_data(self) -> dict:
        """Update data via library."""
        _LOGGER.debug(f"_async_update_data(): CALLED")
        if self.bridge.ws_connected and self._force_classic_requests is False:
            _LOGGER.debug(f"_async_update_data called (but websocket is active - no data will be requested!)")
            return self.data
        else:
            if self._CLIENT_COMMUNICATION_ERROR_TS + CLIENT_COMMUNICATION_ERROR_DELAY_IN_SECONDS > time_module.time():
                time_info = CLIENT_COMMUNICATION_ERROR_DELAY_IN_SECONDS - (time_module.time() - self._CLIENT_COMMUNICATION_ERROR_TS)
                _LOGGER.info(f"_async_update_data(): skipping update due to client communication error for the next {time_info} seconds")
                return self.data
            if self._RESTART_TRIGGERED:
                _LOGGER.info(f"_async_update_data(): RESTART is TRIGGERED (waiting for random sleep delay) - skipping update")
                return self.data

            try:
                new_data = await self.bridge.read_all()
                if new_data is not None and len(new_data) > 0:
                    self._CLIENT_COMMUNICATION_ERROR_TS = 0
                    self._CLIENT_COMMUNICATION_ERROR_COUNT = 0
                # THIS is JUST FOR INTERNAL TESTING...
                # if not self._RESTART_TRIGGERED:
                #     _LOGGER.info(f"_async_update_data(): TRIGGER RESTART...")
                #     self._RESTART_TRIGGERED = True
                #     self.hass.async_create_task(self.trigger_restart_delayed())
                return new_data

            except ClientConnectionError as cc_err:
                self._handle_client_connection_error("_async_update_data()", cc_err)
                raise UpdateFailed(f"Error while fetching data: {type(cc_err).__name__} - {cc_err}") from cc_err
            except UpdateFailed as upd_fail:
                raise UpdateFailed() from upd_fail
            except Exception as other:
                _LOGGER.error(f"_async_update_data(): unexpected: {type(other).__name__} - {other}")
                raise UpdateFailed() from other

    async def async_write_key(self, key: str, value, entity: Entity = None, require_ack: bool = False) -> dict:
        if self._CLIENT_COMMUNICATION_ERROR_TS + CLIENT_COMMUNICATION_ERROR_DELAY_IN_SECONDS > time_module.time():
            time_info = CLIENT_COMMUNICATION_ERROR_DELAY_IN_SECONDS - (time_module.time() - self._CLIENT_COMMUNICATION_ERROR_TS)
            _LOGGER.info(f"async_write_key(): skipping due to client communication error for the next {time_info} seconds")
            raise ValueError(f"async_write_key(): skipping due to client communication error for the next {time_info} seconds")
        if self._RESTART_TRIGGERED:
            _LOGGER.info(f"async_write_key(): RESTART is TRIGGERED (waiting for random sleep delay)")
            raise ValueError("async_write_key(): RESTART is TRIGGERED (waiting for random sleep delay)")

        try:
            result = await self.bridge.write_value_to_key(key, value, require_ack=require_ack)
            if result is not None and len(result) > 0:
                self.handle_write_result("single", value, key, result, entity)
                return result

        except ClientConnectionError as cc_err:
            self._handle_client_connection_error("async_write_key()", cc_err)
            raise ValueError(f"ClientConnectionError while writing {key} to wallbox: {type(cc_err).__name__} - {cc_err}") from cc_err
        except Exception as e:
            _LOGGER.warning(f"Error while writing single {key} to wallbox: {type(e).__name__} - {e}")
            raise ValueError(f"Exception while writing {key} to wallbox: {type(e).__name__} - {e}") from e

        # if we reach this point, the 'result' was None or empty - so we raise an exception...
        _LOGGER.warning(f"async_write_key(): could not write single value: '{value}' to: {key} result was: {result}")
        raise ValueError(f"async_write_key(): could not write single value: '{value}' to: {key} result was: {result}")

    async def async_write_multiple_keys(self, attr:dict, key: str, value, entity: Entity = None) -> dict:
        if self._CLIENT_COMMUNICATION_ERROR_TS + CLIENT_COMMUNICATION_ERROR_DELAY_IN_SECONDS > time_module.time():
            time_info = CLIENT_COMMUNICATION_ERROR_DELAY_IN_SECONDS - (time_module.time() - self._CLIENT_COMMUNICATION_ERROR_TS)
            _LOGGER.info(f"async_write_multiple_keys(): skipping due to client communication error for the next {time_info} seconds")
            raise ValueError(f"async_write_multiple_keys(): skipping due to client communication error for the next {time_info} seconds")
        if self._RESTART_TRIGGERED:
            _LOGGER.info(f"async_write_multiple_keys(): RESTART is TRIGGERED (waiting for random sleep delay)")
            raise ValueError("async_write_multiple_keys(): RESTART is TRIGGERED (waiting for random sleep delay)")

        try:
            result = await self.bridge.write_multiple_values_to_keys(attr, key, value)
            if result is not None and len(result) > 0:
                self.handle_write_result("multiple", value, key, result, entity)
                return result

        except ClientConnectionError as cce:
            self._handle_client_connection_error(f"async_write_multiple_keys(): {type(cce).__name__} - {cce}", cce)
            raise ValueError(f"ClientConnectionError while writing multiple {key} to wallbox: {type(cce).__name__} - {cce}") from cce
        except Exception as e:
            _LOGGER.warning(f"Error while writing multiple {key} to wallbox: {type(e).__name__} - {e}")
            raise ValueError(f"Exception while writing multiple {key} to wallbox: {type(e).__name__} - {e}") from e

        # if we reach this point, the 'result' was None or empty - so we raise an exception...
        _LOGGER.warning(f"async_write_multiple_keys(): could not write multiple values: '{value}' to: {key} result was: {result}")
        raise ValueError(f"async_write_multiple_keys(): could not write multiple values: '{value}' to: {key} result was: {result}")

    async def read_versions(self):
        if not await self.bridge.read_versions() or not isinstance(self.bridge._versions, NonNullDict):
            return False

        if self.intg_type == INTG_TYPE.CHARGER.value:
            # when we request the version info for the charger, then this request will/should also contain the
            # key 'cards'. The cards array  has been removed in FW 60.0 - but currently in my 60.3 it's back
            # again - so as long as this array is available, we can/should/will use it?!
            if len(self.bridge._versions.none_null_get(Tag.CARDS.key, [])) > 0:
                self._cards_as_object_present = True
                _LOGGER.info(f"read_versions(): cards object found in versions")
            else:
                _LOGGER.info(f"read_versions(): no cards-as-object found in versions - we will use the old c0i, c1i, ... c9i keys instead")

        # check if LoadbanalncerGroupdID is set...
        # then we must ignore the 16A-limit for LOT!
        if Tag.LOG.key in self.bridge._versions:
            lb_group = self.bridge._versions.none_null_get(Tag.LOG.key, None)
            if lb_group is not None and len(lb_group.strip()) > 0:
                _LOGGER.debug(f"read_versions(): A LoadBalancerGroupID is set - '{lb_group}'")
                self.is_loadbalancer_group_id_set = True

        # model info as it was stored durin the initial setup phase...
        model_info = self._config_entry.data.get(CONF_TYPE, "UNKNOWN")

        # trying to find updated model information from the _versions dict...
        lc_model_type = None
        if Tag.TYP.key in self.bridge._versions:
            lc_model_type = self.bridge._versions.none_null_get(Tag.TYP.key, None)
            if lc_model_type is not None:
                lc_model_type = lc_model_type.lower().replace("_", " ")
        if lc_model_type is None and model_info is not None:
            lc_model_type = model_info.lower().replace("_", " ")

        # finally setting the _is_core_wallbox flag...
        self._is_core_wallbox = any(keyword in lc_model_type for keyword in ("phoenix", "core", " pro"))
        if (self._is_core_wallbox):
            _LOGGER.debug(f"read_versions(): Charger is a Core Wallbox! '{lc_model_type}'")
        else:
            _LOGGER.debug(f"read_versions(): Charger/Controller type: '{lc_model_type}'")

        self.available_cards_idx = []
        # additional charger stuff...
        if self.intg_type == INTG_TYPE.CHARGER.value:
            # fetching the available cards that are enabled
            idx = 1
            if self._cards_as_object_present:
                for a_card in self.bridge._versions[Tag.CARDS.key]:
                    if a_card["cardId"]:
                        self.available_cards_idx.append(str(idx))
                    idx = idx + 1
            else:
                for a_card_number in range(0, 10):
                    a_key_id = f"c{a_card_number}i"
                    if self.bridge._versions.none_null_get(a_key_id, False):
                        self.available_cards_idx.append(str(idx))
                    idx = idx + 1

            if len(self.available_cards_idx) == 0:
                _LOGGER.info(f"NO CARDS Object found!")
            else:
                _LOGGER.info(f"active cards {self.available_cards_idx}")

            # # check for the 16A limiter...
            # # we now always try to read a possible ccl object and use there the 'cableCurrentLimit' - if there
            # # is no ccl or we have an error, we make use of the adi as fallback (if it's not core_wallbox)...
            # wb_has_16a_cable_limit = None
            # use_adi_as_fallback = not self._is_core_wallbox
            # if Tag.CLL.key in self.bridge._versions:
            #     ccl_obj = self.bridge._versions.none_null_get(Tag.CLL.key, {})
            #     if len(ccl_obj) > 0:
            #         ccl_cable_limit_val = ccl_obj.get("cableCurrentLimit", "-1")
            #         try:
            #             ccl_cable_limit_int = int(ccl_cable_limit_val)
            #             if ccl_cable_limit_int > 0:
            #                 _LOGGER.debug(f"read_versions(): read CLL:cableCurrentLimit: '{ccl_cable_limit_val}'")
            #                 wb_has_16a_cable_limit = ccl_cable_limit_int <= 16
            #                 use_adi_as_fallback = False
            #             else:
            #                 _LOGGER.debug(f"read_versions(): no 'cableCurrentLimit' found in CLL object, but there IS content: {ccl_obj} - will not enforce the 16A CABLE limit")
            #                 # 20266/10/28 this is astounding for me - as reported in #176 a 'go-eCharger_V5' running
            #                 # FW '59.4' does NOT contain the key 'cableCurrentLimit' - I even installed the '59.4' FW
            #                 # on my Flex and there the key is still present also in that 'old' FW... so I must assume,
            #                 # that ONLY a FLEX Wallbox will contain this 'cableCurrentLimit' key :-/
            #                 wb_has_16a_cable_limit = False
            #                 use_adi_as_fallback = False
            #
            #         except BaseException as exc:
            #             _LOGGER.debug(f"read_versions(): try to handle CLL:cableCurrentLimit caused: {type(exc).__name__} - {exc}")
            #     else:
            #         _LOGGER.debug(f"read_versions(): CLL object is empty! {ccl_obj} (or was not present) - we probably check ADI key...")
            #
            # # checking the cbl value
            # # if wb_has_16a_cable_limit is None and Tag.CBL in self.bridge._versions:
            # #     cbl_value = int(self.bridge._versions.none_null_get(Tag.CBL.key, 9999999))
            # #     if cbl_value < 9999999:
            # #         _LOGGER.debug(f"read_versions(): CBL fallback -> read value is '{cbl_value}'")
            # #         wb_has_16a_cable_limit = cbl_value <= 16
            #
            # # so the cll AND the cbl check did not work...
            # if wb_has_16a_cable_limit is None:
            #     if use_adi_as_fallback:
            #         wb_has_16a_cable_limit = self.bridge._versions.none_null_get(Tag.ADI.key, False)
            #         _LOGGER.debug(f"read_versions(): USE Fallback to API-ADI key in order to set a possible 16A limit - with the result ADI is: {wb_has_16a_cable_limit} (or not present)")
            #
            # # if we haven't seen any 'wb_has_16a_cable_limit' yet, then we ENFORCE the limit
            # # since I assume it's better to have a limit before doing any harm... (sorry 22Kw Owners)
            # if wb_has_16a_cable_limit is None:
            #     _LOGGER.debug(f"read_versions(): enforcing 'wb_has_16a_cable_limit=True' cause previously the code did not set any value")
            #     wb_has_16a_cable_limit = True

            a = self._config_entry.data.get(CONF_11KWLIMIT, False)
            b = self.bridge._versions.none_null_get(Tag.VAR.key, -1) == 11
            self.limit_to16a = a or b #or wb_has_16a_cable_limit

            if (self.limit_to16a):
                _LOGGER.info(f"read_versions(): Charger LIMIT to 16A is active [CONF_11KWLIMIT: {a}, VAR==11: {b}]")#, DETECTED CABLE-LIMIT: {wb_has_16a_cable_limit}]")
            else:
                _LOGGER.info(f"read_versions(): Charger NO LIMIT detected [CONF_11KWLIMIT: {a}, VAR==11: {b}]")#, DETECTED CABLE-LIMIT: {wb_has_16a_cable_limit}]")
        else:
            # no additional controller stuff... but we need to init some variables
            self.limit_to16a = False

        comm_mode = self._config_entry.data.get(CONF_PASSWORD, None)
        if comm_mode is not None and len(comm_mode.strip()) > 0:
            comm_mode = "WebSocket"
        else:
            comm_mode = "HTTP v2 API"

        if self.limit_to16a:
            self._device_info_model_raw = f"{model_info} [16A limited] {comm_mode}"
        else:
            self._device_info_model_raw = f"{model_info} {comm_mode}"

        # charger and controller have both FWV tag...
        if Tag.FWV.key in self.bridge._versions:
            sw_version = self.bridge._versions.none_null_get(Tag.FWV.key, "0.0")
            if '-' in sw_version:
                _LOGGER.debug(f"read_versions(): firmware version must be patched! {sw_version}")
                sw_version = sw_version[:sw_version.index('-')]
        else:
            sw_version = "UNKNOWN"

        self._device_info_dict = {
            # be careful when adjusting the 'identifiers' -> since this will create probably new DeviceEntries
            # and there exists also code which CLEAN all Devices that does not have 4 (four) identifier values!!
            "identifiers": {(
                DOMAIN,
                self.intg_type,
                self.mode,
                self._serial)},
            "manufacturer": MANUFACTURER,
            "name": self._config_entry.title,
            "model": f"{self._device_info_model_raw}",
            "sw_version": f"{sw_version}"
            # hw_version
        }

        return True

    # async def check_for_16a_limit(self, hass, entry_id):
    #     _LOGGER.debug(f"check relevant entities for 16A limit... in 15sec")
    #     await asyncio.sleep(15)
    #     _LOGGER.debug(f"check relevant entities for 16A limit NOW!")
    #     await check_and_write_to_16a(hass=hass, config_entry_id=entry_id, bridge=self.bridge, is_lbgroup_id_set=self.is_loadbalancer_group_id_set)

    def is_valid_charger_entity(self, description: EntityDescription) -> bool:
        if description.key == Tag.TMA.key and hasattr(description, "idx"):
            # CORE/ CORE PRO wallbox have temperatures at index 2,3,4,5
            if self._is_core_wallbox and description.idx in [0, 1]:
                return False
            # old wallbox types have tma values 0, 1
            elif not self._is_core_wallbox and description.idx > 1:
                return False

        # other sensor values not supported by CORE/ CORE PRO
        elif self._is_core_wallbox and description.key in [Tag.CUS.key, Tag.FFB.key, Tag.LCK.key,   # SENSORS
                                                           Tag.UPO.key,                             # SWITCHES
                                                           Tag.SDP.key, Tag.BAC.key, Tag.CBL.key, Tag.UST.key]: # SELECTS
            return False

        # the core-exclusive entities [currently just the 'ISO15118-2' select entity]
        elif not self._is_core_wallbox and description.key in [Tag.ISO2ENA.key]:
            return False

        # only return Tag.SCH_RULES Sensor, when there is really some data (even an empty list)
        elif description.key == Tag.SCH_RULES.key:
            return self.has_schedule_rules
        return True

    @property
    def has_schedule_rules(self):
        if self._has_schedule_rules is None:
            if self.data is not None and len(self.data) > 0:
                if Tag.SCH_WEEK.key in self.data:
                    self._has_schedule_rules = True
                else:
                    self._has_schedule_rules = False
        _LOGGER.debug(f"has_schedule_rules() called -> will return {self._has_schedule_rules}")
        return self._has_schedule_rules


class GoeChargerBaseEntity(CustomFriendlyNameEntity):
    _attr_has_entity_name = True

    def __init__(self, entity_type:Platform, coordinator: GoeChargerDataUpdateCoordinator, description: EntityDescription) -> None:
        super().__init__(coordinator)

        # make sure that we keep the CASE of the key!
        self.data_key = description.key

        if hasattr(description, "tag"):
            self.tag:Tag = description.tag

        if description.translation_key is not None:
            self._attr_translation_key = description.translation_key.lower()
        else:
            # tuple_idx must have description.translation_key !
            if hasattr(description, "tuple_idx") and description.tuple_idx is not None:
                if len(description.tuple_idx) > 1:
                    subKey1 = description.tuple_idx[0]
                    subKey2 = description.tuple_idx[1]
                    self._attr_translation_key = f"{self.data_key}_{subKey1}_{subKey2}".lower()
                elif len(description.tuple_idx) > 0:
                    subKey1 = description.tuple_idx[0]
                    self._attr_translation_key = f"{self.data_key}_{subKey1}".lower()

            elif hasattr(description, "idx") and description.idx is not None:
                self._attr_translation_key = f"{self.data_key.lower()}_{description.idx}"
            elif hasattr(description, "lookup") and description.lookup is not None:
                self._attr_translation_key = f"{self.data_key.lower()}_value"
            elif hasattr(description, "differential_base_key") and description.differential_base_key is not None:
                self._attr_translation_key = f"{self.data_key.lower()}_delta"
            else:
                self._attr_translation_key = self.data_key.lower()

        self.entity_description = description
        self.coordinator = coordinator

        if self.coordinator.mode == WAN:
            self.entity_id = f"{entity_type.value}.goe_wan_{self.coordinator._serial}_{self._attr_translation_key}".lower()
            self._v2_2uuid = f"{UUID_PREFIX}{entity_type.value}.goe_wan_{self.coordinator._serial}_{self._attr_translation_key}".lower()
        else:
            self.entity_id = f"{entity_type.value}.goe_{self.coordinator._serial}_{self._attr_translation_key}".lower()
            self._v2_2uuid = f"{UUID_PREFIX}{entity_type.value}.goe_{self.coordinator._serial}_{self._attr_translation_key}".lower()

        # adding the entity to the coordinator's entities map
        # currently we only need the AMP entity (to adjust min/max & value) - so there
        # is no need for a general entity map
        # self.coordinator.entities[self.entity_id] = self

    def _name_internal(self, device_class_name: str | None, platform_translations: dict[str, Any], ) -> str | None:
        return super()._name_internal(device_class_name, platform_translations)

    @property
    def device_info(self) -> dict:
        return self.coordinator._device_info_dict

    @property
    def available(self):
        """Return True if entity is available."""
        return self.coordinator.last_update_success

    @property
    def unique_id(self):
        """Return a unique ID to use for this entity."""
        if self.coordinator.use_v2_2_uuids:
            return self._v2_2uuid
        else:
            # migration to 2.2 was not completed yet!
            return f"{DOMAIN}.{self.entity_id.split('.')[1]}".lower()

    def _friendly_name_internal(self) -> str | None:
        """Return the friendly name.

        If has_entity_name is False, this returns self.name
        If has_entity_name is True, this returns device.name + self.name
        """
        name = self.name
        if name is HA_UNDEFINED:
            name = None

        if not self.has_entity_name or not (device_entry := self.device_entry):
            return name

        device_name = device_entry.name_by_user or device_entry.name
        if name is None and self.use_device_name:
            return f"[go-e] {device_name}"

        # check if there is a user specified entity name (overwritten)
        if registry_entry := self.registry_entry:
            if registry_entry.has_entity_name and registry_entry.name is not None:
                name = registry_entry.name

        return f"[go-e] {name}"