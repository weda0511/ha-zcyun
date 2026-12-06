"""智城云（新云合）集成入口"""
import logging
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
    UpdateFailed,
)

from .api import ZcyunClient, ZcyunAuthError
from .const import DOMAIN
from .push import ZcyunPushClient

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    client = ZcyunClient(
        entry.data["account"],
        entry.data["password"],
        entry.data.get("platformId", 2),
    )

    try:
        await hass.async_add_executor_job(client.auth, True)
    except ZcyunAuthError as e:
        _LOGGER.error("zcyun 鉴权失败: %s", e)
        return False

    async def async_update():
        try:
            return await hass.async_add_executor_job(client.get_status, entry.data["did"])
        except ZcyunAuthError as e:
            raise UpdateFailed(f"鉴权失败: {e}") from e
        except Exception as e:
            raise UpdateFailed(f"状态更新失败: {e}") from e

    coordinator = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=f"{DOMAIN}_{entry.data['did']}",
        update_method=async_update,
        update_interval=None,  # 仅启动时读取一次，后续全部使用实时推送
    )
    await coordinator.async_config_entry_first_refresh()

    def merge_status(attrs):
        """合并增量推送，避免覆盖未随推送上线的属性。"""
        current = dict(coordinator.data or {})
        current_as = dict(current.get("as") or {})
        current_as.update(attrs)
        current["as"] = current_as
        coordinator.async_set_updated_data(current)

    # 推送连接状态：启动时刚拉过全量，先按可用处理；断线后降级，补拉成功后恢复
    coordinator.push_connected = True

    async def _refresh_after_reconnect():
        """重连后补拉全量，成功后才把实体恢复为可用。"""
        try:
            await coordinator.async_refresh()
            # 补拉期间可能又断线，只有在连接仍在线时才恢复
            if push_client.connected:
                coordinator.push_connected = True
                coordinator.async_update_listeners()
        except Exception as err:
            _LOGGER.warning("zcyun 重连后补拉全量失败，实体保持不可用: %s", err)

    def connection_changed(connected):
        if connected:
            # 重连后拉一次全量状态，补齐断线期间错过的推送
            hass.async_create_task(_refresh_after_reconnect())
        else:
            coordinator.push_connected = False
            coordinator.async_update_listeners()
            _LOGGER.warning("zcyun 实时推送连接断开，实体标记为不可用，等待自动重连")

    push_client = ZcyunPushClient(
        entry.data["account"],
        entry.data["password"],
        entry.data.get("platformId", 2),
        entry.data["did"],
        merge_status,
        connection_changed,
    )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = {
        "client": client,
        "coordinator": coordinator,
        "push_client": push_client,
        "did": entry.data["did"],
        "name": entry.data.get("name") or entry.title,
    }
    await push_client.async_start()

    await hass.config_entries.async_forward_entry_setups(
        entry, ["climate", "water_heater", "sensor", "binary_sensor"]
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, ["climate", "water_heater", "sensor", "binary_sensor"]
    )
    if unload_ok:
        await hass.data[DOMAIN][entry.entry_id]["push_client"].async_stop()
        hass.data[DOMAIN].pop(entry.entry_id, None)
    return unload_ok


class ZcyunEntity(CoordinatorEntity):
    """公共基类：设备信息"""

    def __init__(self, coordinator, entry_data):
        super().__init__(coordinator)
        self._did = entry_data["did"]
        self._name = entry_data["name"]

    @property
    def device_info(self):
        return {
            "identifiers": {("zcyun", self._did)},
            "name": self._name,
            "manufacturer": "博威/智城云",
            "model": "云盒壁挂炉 (vkrniw)",
        }

    @property
    def available(self):
        return (
            getattr(self.coordinator, "push_connected", True)
            and self.coordinator.last_update_success
            and self.coordinator.data is not None
        )

    def _as(self, aid, default=None):
        data = self.coordinator.data or {}
        return (data.get("as") or {}).get(str(aid), default)
