"""Sensor platform for STIB/MIVB."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import StibMivbCoordinator
from .api import _normalize_point_id
from .const import (
    ATTR_DESTINATION,
    ATTR_IS_BOARDING,
    ATTR_LAST_DEPARTURE,
    ATTR_LAST_SCHEDULED_DEPARTURE,
    ATTR_LATITUDE,
    ATTR_LINE_ID,
    ATTR_LONGITUDE,
    ATTR_MESSAGE,
    ATTR_NEXT_PASSAGE,
    ATTR_NEXT_SCHEDULED_DEPARTURE,
    ATTR_NEXT_SCHEDULED_MINUTES,
    ATTR_POINT_IDS,
    ATTR_SCHEDULED_DEPARTURES,
    ATTR_STOP_NAME_FR,
    ATTR_STOP_NAME_NL,
    CONF_LANGUAGE,
    CONF_STOP_GROUPS,
    DOMAIN,
    LANGUAGE_FRENCH,
    STIB_LINE_INFO,
    STIB_TYPE_LABEL,
    TIMETABLE_DEPARTURES,
)
from .timetable import day_departures, match_departure, upcoming_departures

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up STIB/MIVB sensors from a config entry."""
    coordinator: StibMivbCoordinator = hass.data[DOMAIN][entry.entry_id]
    language = entry.data.get(CONF_LANGUAGE, LANGUAGE_FRENCH)
    groups = entry.options.get(CONF_STOP_GROUPS) or entry.data.get(CONF_STOP_GROUPS, [])

    entities: list[StibMivbSensor] = []
    valid_unique_ids: set[str] = set()

    for group in groups:
        skeletons = coordinator.static_lines.get(group["name_fr"], [])
        if not skeletons:
            skeletons = (coordinator.data or {}).get(group["name_fr"], [])
        for skeleton in skeletons:
            sensor = StibMivbSensor(coordinator, group, skeleton, language)
            entities.append(sensor)
            valid_unique_ids.add(sensor.unique_id)

    # Remove entities and orphaned devices for stops no longer configured.
    ent_reg = er.async_get(hass)
    for entity_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if entity_entry.unique_id not in valid_unique_ids:
            ent_reg.async_remove(entity_entry.entity_id)

    # Remove devices that have no remaining entities after the cleanup above.
    dev_reg = dr.async_get(hass)
    for device_entry in dr.async_entries_for_config_entry(dev_reg, entry.entry_id):
        remaining = er.async_entries_for_device(ent_reg, device_entry.id, include_disabled_entities=True)
        if not remaining:
            dev_reg.async_remove_device(device_entry.id)

    async_add_entities(entities, update_before_add=False)


def _slug(text: str) -> str:
    return (
        text.lower()
        .replace(" ", "_")
        .replace("(", "")
        .replace(")", "")
        .replace("-", "_")
        .replace("/", "_")
        .replace("'", "")
    )


class StibMivbSensor(CoordinatorEntity[StibMivbCoordinator], SensorEntity):
    """
    Sensor representing the waiting time for one line at a named stop group.

    Device  = stop name  (e.g. "FOREST NATIONAL")
    Sensor  = line + destination  (e.g. "Line 54 → FOREST (BERVOETS)")
    """

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = "min"
    _attr_icon = "mdi:bus-clock"
    # The scheduled times move every minute: keep them out of the recorder.
    _unrecorded_attributes = frozenset({ATTR_SCHEDULED_DEPARTURES, ATTR_NEXT_SCHEDULED_MINUTES})

    def __init__(
        self,
        coordinator: StibMivbCoordinator,
        group: dict,
        passage: dict,
        language: str,
    ) -> None:
        super().__init__(coordinator)
        self._language = language
        self._name_fr: str = group["name_fr"]
        self._name_nl: str = group["name_nl"]
        self._point_ids: list[str] = group.get("point_ids", [])
        self._latitude = group.get("latitude")
        self._longitude = group.get("longitude")

        self._line_id: str = passage["line_id"]
        self._dest_fr: str = passage.get("dest_fr") or passage.get("rt_dest_fr", "")
        self._dest_nl: str = passage.get("dest_nl") or passage.get("rt_dest_nl", "")
        self._schedule_point_ids = self._points_serving(
            coordinator, self._point_ids, self._line_id, passage.get("direction", "")
        )

        stop_display = self._name_fr if language == LANGUAGE_FRENCH else self._name_nl
        dest_display = self._dest_fr if language == LANGUAGE_FRENCH else self._dest_nl

        stop_slug = _slug(self._name_fr)
        dest_slug = _slug(self._dest_fr)
        first_pid = self._point_ids[0] if self._point_ids else "unknown"

        self._attr_unique_id = f"{DOMAIN}_{first_pid}_{self._line_id}_{stop_slug}_{dest_slug}"
        self._attr_name = f"Line {self._line_id} – {stop_display} → {dest_display}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"stop_group_{self._name_fr}")},
            name=stop_display,
            manufacturer="STIB/MIVB",
            model=f"Stop group – {', '.join(self._point_ids)}",
        )

    @staticmethod
    def _points_serving(
        coordinator: StibMivbCoordinator, point_ids: list[str], line_id: str, direction: str
    ) -> list[str]:
        """
        Stop points of the group served by this line in this direction.

        A stop group usually has one platform per direction, so this keeps the
        timetable from mixing both directions.  Empty when the line index is
        unknown: better no scheduled time than one for the wrong direction.
        """
        pid_index: dict = getattr(coordinator.client, "_point_to_lines", {})
        result = []
        for pid in point_ids:
            entries = pid_index.get(pid, []) + pid_index.get(_normalize_point_id(pid), [])
            if any(
                e.get("line_id") == line_id and (not direction or e.get("direction") == direction)
                for e in entries
            ):
                result.append(pid)
        return result

    def _timetable_info(self, live_minutes: int | None) -> dict[str, Any]:
        """Scheduled departures and last-departure-of-the-day attributes."""
        index = self.coordinator.timetable
        stops, line = self._schedule_point_ids, self._line_id
        now = dt_util.utcnow()
        tz = dt_util.get_default_time_zone()
        upcoming = upcoming_departures(index, stops, line, now, tz, count=TIMETABLE_DEPARTURES)

        # The departure the sensor is about: the live vehicle when there is one
        # (matched to its scheduled trip, it may run late), else the next scheduled.
        shown = None
        if live_minutes is not None:
            shown = match_departure(index, stops, line, now + timedelta(minutes=live_minutes), tz)
        elif upcoming:
            shown = upcoming[0]
        service_day = shown[1] if shown else (upcoming[0][1] if upcoming else None)
        day_deps = day_departures(index, stops, line, service_day, tz) if service_day else []

        return {
            ATTR_NEXT_SCHEDULED_DEPARTURE: upcoming[0][0].isoformat() if upcoming else None,
            ATTR_NEXT_SCHEDULED_MINUTES: (
                int((upcoming[0][0] - now).total_seconds() // 60) if upcoming else None
            ),
            ATTR_SCHEDULED_DEPARTURES: [when.isoformat() for when, _day in upcoming],
            ATTR_LAST_DEPARTURE: bool(shown and day_deps and shown[0] == day_deps[-1]),
            ATTR_LAST_SCHEDULED_DEPARTURE: day_deps[-1].isoformat() if day_deps else None,
        }

    @property
    def _current_passage(self) -> dict:
        passages = (self.coordinator.data or {}).get(self._name_fr, [])
        for p in passages:
            if p["line_id"] == self._line_id and (
                p.get("dest_fr") == self._dest_fr
                or p.get("rt_dest_fr") == self._dest_fr
            ):
                return p
        return {}

    @property
    def native_value(self) -> int | None:
        return self._current_passage.get("minutes")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        p = self._current_passage
        dest = self._dest_fr if self._language == LANGUAGE_FRENCH else self._dest_nl
        next_passage_ts = p.get("next_passage")
        next_passage_minutes = self.coordinator.client._minutes_until(next_passage_ts)
        line_info = self.coordinator.line_info.get(self._line_id, STIB_LINE_INFO.get(self._line_id, {}))
        line_type = line_info.get("type", "bus")

        return {
            "current_passage": p.get("current_passage"),
            ATTR_NEXT_PASSAGE: next_passage_ts,
            "next_passage_minutes": next_passage_minutes,
            ATTR_LATITUDE: self._latitude,
            ATTR_LONGITUDE: self._longitude,
            ATTR_STOP_NAME_FR: self._name_fr,
            ATTR_STOP_NAME_NL: self._name_nl,
            ATTR_DESTINATION: dest,
            ATTR_LINE_ID: self._line_id,
            ATTR_POINT_IDS: self._point_ids,
            ATTR_MESSAGE: p.get("message", ""),
            ATTR_IS_BOARDING: p.get("is_boarding", True),
            "line_type": line_type,
            "line_type_label": STIB_TYPE_LABEL.get(line_type, "B"),
            "line_color": line_info.get("color", "#888888"),
            "line_text_color": line_info.get("text_color", "#FFFFFF"),
            # Offline timetable (GTFS): what is scheduled, also when real-time
            # data is missing (night, outage), e.g. tomorrow's first vehicle,
            # and whether the vehicle shown is the last one of the day.
            **self._timetable_info(p.get("minutes")),
        }

    @property
    def available(self) -> bool:
        return self.coordinator.last_update_success
