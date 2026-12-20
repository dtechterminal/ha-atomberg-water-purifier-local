"""Display sleep and the daily sleep schedule."""
from homeassistant.components.switch import SwitchEntity

from .entity import PurifierEntity


async def async_setup_entry(hass, entry, async_add_entities):
    coordinator = entry.runtime_data
    entities = [PurifierSwitch(coordinator, "idle_sleep", "Display sleep")]
    # Some firmware doesn't report a sleep schedule
    if coordinator.data.has_sleep_schedule:
        entities.append(PurifierSwitch(coordinator, "sleep_mode", "Sleep schedule"))
    async_add_entities(entities)


class PurifierSwitch(PurifierEntity, SwitchEntity):
    _attr_icon = "mdi:sleep"

    @property
    def is_on(self):
        return self.coordinator.data.settings[self.key] == 1

    async def _set(self, enabled):
        command = {self.key: int(enabled)}
        if self.key == "sleep_mode" and enabled:
            state = self.coordinator.data.settings
            command.update(start_utc=state["start_utc"], stop_utc=state["stop_utc"])
        await self.coordinator.command(command)

    async def async_turn_on(self, **kwargs):
        await self._set(True)

    async def async_turn_off(self, **kwargs):
        await self._set(False)
