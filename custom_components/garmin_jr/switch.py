"""Switch platform for Garmin Jr."""
from __future__ import annotations

import inspect
import logging
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_CHILD_ID,
    ATTR_CHILD_NAME,
    ATTR_DEVICE_ID,
    ATTR_MODEL,
    DOMAIN,
)
from .coordinator import (
    GarminJrDataUpdateCoordinator,
    format_time_str,
    get_child_operating_mode,
    get_child_school_mode_end_time,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Garmin Jr switches from config entry."""
    coordinator: GarminJrDataUpdateCoordinator = hass.data[DOMAIN][entry.entry_id]

    tracked_switches: set[str] = set()

    @callback
    def _check_entities() -> None:
        if not coordinator.data:
            return

        new_entities: list[GarminJrSchoolModeSwitch] = []
        for child_id, _ in coordinator.data.items():
            key = f"{child_id}_school_mode"
            if key not in tracked_switches:
                tracked_switches.add(key)
                new_entities.append(
                    GarminJrSchoolModeSwitch(coordinator, child_id)
                )

        if new_entities:
            async_add_entities(new_entities)

    _check_entities()
    entry.async_on_unload(coordinator.async_add_listener(_check_entities))


class GarminJrSchoolModeSwitch(
    CoordinatorEntity[GarminJrDataUpdateCoordinator], RestoreEntity, SwitchEntity
):
    """Representation of a Garmin Jr School Mode switch."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:school"

    def __init__(
        self,
        coordinator: GarminJrDataUpdateCoordinator,
        child_id: str,
    ) -> None:
        """Initialize the switch."""
        super().__init__(coordinator)
        self.child_id = child_id
        self._attr_unique_id = f"garmin_jr_{child_id}_school_mode_switch"
        self._attr_name = "School Mode"
        self._manual_override: bool | None = None

    async def async_added_to_hass(self) -> None:
        """Restore prior School Mode manual override across Home Assistant restarts."""
        if hasattr(super(), "async_added_to_hass"):
            await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state is None:
            return
        if last_state.state == "off":
            restore_raw = last_state.attributes.get("restore_at")
            restore_dt = dt_util.parse_datetime(str(restore_raw)) if restore_raw and hasattr(dt_util, "parse_datetime") else None
            if restore_dt is not None:
                now_dt = dt_util.now()
                cmp_now = now_dt
                cmp_restore = restore_dt
                if cmp_now.tzinfo is not None and cmp_restore.tzinfo is None:
                    cmp_restore = cmp_restore.replace(tzinfo=cmp_now.tzinfo)
                elif cmp_now.tzinfo is None and cmp_restore.tzinfo is not None:
                    cmp_now = cmp_now.replace(tzinfo=cmp_restore.tzinfo)
                if cmp_restore <= cmp_now:
                    return
            self._manual_override = False
            self.coordinator.set_child_school_mode_override(self.child_id, False)
            restore_map = getattr(self.coordinator, "_school_mode_day_off_restore_at", None)
            if restore_dt is not None and isinstance(restore_map, dict):
                restore_map[self.child_id] = restore_dt
                child_data = self._child_data
                if isinstance(child_data, dict) and child_data:
                    child_data["school_mode_restore_at"] = restore_dt.isoformat()
        elif last_state.state == "on" and last_state.attributes.get("manual_override") is True:
            self._manual_override = True
            self.coordinator.set_child_school_mode_override(self.child_id, True)

    @property
    def _child_data(self) -> dict[str, Any]:
        """Return the current child data from the coordinator."""
        if self.coordinator.data and self.child_id in self.coordinator.data:
            return self.coordinator.data[self.child_id]
        return {}

    @property
    def is_on(self) -> bool:
        """Return true if School Mode is enabled for this child."""
        child_data = self._child_data
        if "school_mode_override" in child_data and child_data["school_mode_override"] is not None:
            return bool(child_data["school_mode_override"])
        coord_overrides = getattr(self.coordinator, "_school_mode_overrides", None)
        if isinstance(coord_overrides, dict):
            if self.child_id in coord_overrides:
                return bool(coord_overrides[self.child_id])
            self._manual_override = None
        elif self._manual_override is not None:
            return self._manual_override

        settings = child_data.get("settings") or {}
        school_mode = child_data.get("school_mode") or settings.get("schoolMode") or settings.get("school_mode") or {}

        mode_val = school_mode.get("mode") or school_mode.get("enabled")
        if isinstance(mode_val, str):
            return mode_val.upper() in ("RESTRICTED", "SILENT", "ALL", "ON", "TRUE")
        if isinstance(mode_val, bool):
            return mode_val
        return True  # Default on if schedule is configured

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on School Mode."""
        self._manual_override = True
        child_data = self._child_data
        if "school_mode" in child_data and isinstance(child_data["school_mode"], dict):
            child_data["school_mode"]["mode"] = "Restricted"
            child_data["school_mode"]["enabled"] = True
        self.coordinator.set_child_school_mode_override(self.child_id, True)
        sync_fn = getattr(self.coordinator, "async_sync_child_school_mode", None)
        if callable(sync_fn):
            res = sync_fn(self.child_id, True)
            if inspect.isawaitable(res):
                await res
        self.async_write_ha_state()
        _LOGGER.info("Garmin Jr: School Mode enabled for child %s", self.child_id)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off School Mode (e.g. for holiday / vacation / weekend / ped day)."""
        self._manual_override = False
        child_data = self._child_data
        prev_mode = str((child_data.get("school_mode") or {}).get("mode") or "")
        saved_modes = getattr(self.coordinator, "_school_mode_saved_modes", None)
        if isinstance(saved_modes, dict) and prev_mode.upper() in ("ALL", "RESTRICTED"):
            saved_modes[self.child_id] = prev_mode
        if "school_mode" in child_data and isinstance(child_data["school_mode"], dict):
            child_data["school_mode"]["mode"] = "Off"
            child_data["school_mode"]["enabled"] = False
        self.coordinator.set_child_school_mode_override(self.child_id, False)
        # Immediately lift any coordinator pause
        self.coordinator.reset_school_mode_pause()
        sync_fn = getattr(self.coordinator, "async_sync_child_school_mode", None)
        if callable(sync_fn):
            res = sync_fn(self.child_id, False, auto_restore=False)
            if inspect.isawaitable(res):
                await res
        self.async_write_ha_state()
        _LOGGER.info(
            "Garmin Jr: School Mode disabled for child %s (holiday/override). Full tracking active.",
            self.child_id,
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return extra state attributes for School Mode schedule."""
        child_data = self._child_data
        settings = child_data.get("settings") or {}
        school_mode = child_data.get("school_mode") or settings.get("schoolMode") or settings.get("school_mode") or {}

        start_time = format_time_str(school_mode.get("startTime") or school_mode.get("start_time") or "08:00")
        end_time = format_time_str(school_mode.get("endTime") or school_mode.get("end_time") or "15:00")
        days = school_mode.get("days") or ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
        mode = "Off" if not self.is_on else (school_mode.get("mode") or "Restricted")

        in_school = False
        if self.is_on:
            entry = getattr(self.coordinator, "entry", None)
            entry_opts = entry.options if entry is not None and isinstance(getattr(entry, "options", None), dict) else None
            in_school = get_child_school_mode_end_time(child_data, options=entry_opts) is not None
        operating_mode = get_child_operating_mode(child_data) if self.is_on else "active"

        coord_overrides = getattr(self.coordinator, "_school_mode_overrides", None)
        effective_override: bool | None = self._manual_override
        if "school_mode_override" in child_data and child_data["school_mode_override"] is not None:
            effective_override = bool(child_data["school_mode_override"])
        elif isinstance(coord_overrides, dict):
            effective_override = bool(coord_overrides[self.child_id]) if self.child_id in coord_overrides else None

        return {
            "start_time": start_time,
            "end_time": end_time,
            "start_time_seconds": school_mode.get("startTime"),
            "end_time_seconds": school_mode.get("endTime"),
            "days": days,
            "mode": mode,
            "in_school_mode": in_school,
            "operating_mode": operating_mode,
            "holiday_override": effective_override is False,
            "manual_override": effective_override is not None,
            "restore_at": child_data.get("school_mode_restore_at"),
        }

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info for this child's watch."""
        child_data = self._child_data
        child_name = child_data.get(ATTR_CHILD_NAME) or f"Child {self.child_id}"
        model = child_data.get(ATTR_MODEL) or "Garmin Bounce"

        return DeviceInfo(
            identifiers={(DOMAIN, self.child_id)},
            name=child_name,
            manufacturer="Garmin",
            model=model,
            serial_number=str(child_data.get(ATTR_DEVICE_ID, "")),
        )
