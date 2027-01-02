"""DataUpdateCoordinator for HYXI Cloud."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from typing import Any, TypedDict

from aiohttp import ClientConnectionError, ClientError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

# Home Assistant logs this at info level rather than error. Versions without
# it get the plain failure.
try:
    from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable
except ImportError:  # pragma: no cover
    UpdateFailedUnreachable = UpdateFailed  # type: ignore[misc,assignment]

from hyxi_cloud_api import (
    DiscoveryResult,
    HyxiApiClient,
    HyxiAuthError,
    Subscription,
)

from .const import (
    CONF_BACK_DISCOVERY,
    DEFAULT_CLOUD_INTERVAL,
    DEFAULT_MODBUS_INTERVAL,
    DOMAIN,
    WRONG_KEY_KINDS,
    get_raw_device_code,
    get_software_version,
    is_modbus_entry,
    mask_sensitive_key_value,
    mask_sn,
    normalize_device_type,
)

_LOGGER = logging.getLogger(__name__)


def _cloud_failure(message: str, err: BaseException | None) -> UpdateFailed:
    """The failure for a cloud request that raised err: unreachable when
    nothing answered, rather than the cloud answering with an error."""
    unreachable = (ClientConnectionError, TimeoutError)
    # A token request wraps what stopped it.
    if isinstance(err, unreachable) or isinstance(
        getattr(err, "__cause__", None), unreachable
    ):
        return UpdateFailedUnreachable(message)
    return UpdateFailed(message)


class HyxiMetadata(TypedDict):
    """Type definition for HYXI Metadata."""

    last_attempts: int
    last_success: datetime | None
    last_error: str | None
    api_status: str
    cache_active: bool


CACHE_MAX_AGE = timedelta(days=7)

# Seconds to wait before re-checking API keys that HYXI rejected, so a single
# transient rejection does not start a reauth flow (which stops polling until
# the user re-enters the keys).
AUTH_RECHECK_DELAY = 5

# A poll is attempted this many times before the cycle counts as failed, the
# n-th retry waiting n * POLL_RETRY_DELAY seconds.
POLL_ATTEMPTS = 3
POLL_RETRY_DELAY = 2

# Devices are rediscovered this often; an incomplete or failed discovery is
# retried after DISCOVERY_RETRY, doubling up to DISCOVERY_INTERVAL.
DISCOVERY_INTERVAL = timedelta(hours=1)
DISCOVERY_RETRY = timedelta(minutes=5)


async def _with_auth_recheck[T](
    client: HyxiApiClient, fetch: Callable[[], Awaitable[T]]
) -> T:
    """Run fetch with a token for the API keys, raising ConfigEntryAuthFailed
    if HYXI reports them as a kind it can't read devices with, or rejects
    them on two attempts in a row."""
    try:
        return await _fetch_with_readable_keys(client, fetch)
    except HyxiAuthError:
        _LOGGER.warning(
            "HYXI Cloud rejected the API keys; retrying in %ss", AUTH_RECHECK_DELAY
        )
    await asyncio.sleep(AUTH_RECHECK_DELAY)
    try:
        return await _fetch_with_readable_keys(client, fetch)
    except HyxiAuthError as err:
        raise ConfigEntryAuthFailed(
            "HYXI Cloud rejected the access/secret key"
        ) from err


async def _fetch_with_readable_keys[T](
    client: HyxiApiClient, fetch: Callable[[], Awaitable[T]]
) -> T:
    """Get a token, refuse API keys of a kind the integration can't read
    devices with before using them, and run fetch."""
    await client.ensure_token()
    if wrong := WRONG_KEY_KINDS.get(client.authorization_type):
        raise ConfigEntryAuthFailed(
            f"HYXI reports these as {wrong[0]} Authorization API keys; "
            "the integration needs User or Plant Authorization keys"
        )
    return await fetch()


def device_store_key(entry_id: str) -> str:
    """The storage key of an entry's cached devices."""
    return f"hyxi_cloud_devices_{entry_id}"


def _extract_cached_devices(raw: dict | None) -> dict | None:
    """Extract the device dict from cache storage, handling old and new formats."""
    if not raw:
        return None
    if "devices" in raw:
        return raw["devices"]  # New format: {"cached_at": ..., "devices": {...}}
    return raw  # Old format: bare device dict (expired by _is_cache_expired)


def _is_cache_expired(raw: dict | None) -> bool:
    """Return True if cache data is missing, old-format, or older than CACHE_MAX_AGE."""
    if not raw or "cached_at" not in raw:
        return True  # Old format or missing — treat as expired
    try:
        cached_at = datetime.fromisoformat(raw["cached_at"])
        return dt_util.utcnow() - cached_at > CACHE_MAX_AGE
    except ValueError, TypeError:
        return True


def _drop_former_modbus_metrics(devices: dict) -> dict:
    """Strip metrics a Modbus client no longer reads from cached devices, so
    they don't bring back the sensors made for them."""
    for dev_data in devices.values():
        if metrics := dev_data.get("metrics"):
            metrics.pop("batCapacityAh", None)
    return devices


def _drop_stale_settings_markers(devices: dict) -> dict:
    """Strip Modbus freshness markers that predate this process.

    "_settings_read_at" and "_dispatch_read_at" (modbus/client.py) are
    time.monotonic() values, meaningful only against other timestamps from
    the same process. A cache loaded from disk at startup comes from a
    previous process's clock, so pre-seeding coordinator.data with them
    verbatim would let entity.py's SettingsSyncMixin treat a days-old cached
    snapshot as though this process had just confirmed it, on the very first
    poll after a restart -- including reverting a device change made while
    HA was down. Cloud devices never carry these keys, so this is a no-op
    there.
    """
    for dev_data in devices.values():
        if metrics := dev_data.get("metrics"):
            metrics.pop("_settings_read_at", None)
            metrics.pop("_dispatch_read_at", None)
    return devices


class HyxiDataUpdateCoordinator(DataUpdateCoordinator):
    """Class to manage fetching data from HYXI API."""

    def __init__(self, hass: HomeAssistant, client: HyxiApiClient, entry: ConfigEntry):
        """Initialize the coordinator with dynamic interval."""
        interval = entry.options.get("update_interval", DEFAULT_CLOUD_INTERVAL)

        # The same "update_interval" option means minutes for the rate-limited
        # cloud API but seconds for local Modbus polling (HyxiModbusCoordinator
        # overrides self.update_interval accordingly right after this runs) --
        # log the value and default that will actually apply, not always the
        # cloud ones.
        if is_modbus_entry(entry):
            logged_interval = entry.options.get(
                "update_interval", DEFAULT_MODBUS_INTERVAL
            )
            logged_unit = "seconds"
        else:
            logged_interval = interval
            logged_unit = "minutes"
        _LOGGER.debug(
            "Initializing HYXI Coordinator for '%s' with polling interval: %s %s",
            entry.title,
            logged_interval,
            logged_unit,
        )

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=interval),
            config_entry=entry,
        )
        self.client = client
        self.entry = entry
        # The cloud entry's device discovery; polling has nothing to poll
        # until it has succeeded once.
        self.discovery: HyxiDiscoveryCoordinator | None = None
        self.protection_controllers: dict[str, Any] = {}
        self.engine: Any = None

        # 🚀 Store metadata on the object, not in the data dictionary!
        self.hyxi_metadata: HyxiMetadata = {
            "last_attempts": 0,
            "last_success": None,
            "last_error": None,
            "api_status": "Starting",
            "cache_active": False,
        }
        # How the outage warned about is being handled, None while the cloud
        # answers: each is warned about once, not on every poll.
        self._outage: str | None = None

        # Real-time Webhook Push state tracking
        self.push_enabled: bool = False
        self.subscribe_code: str | None = None
        self.webhook_id: str | None = None
        self.push_url: str | None = None
        self.last_push_received: datetime | None = None
        self.push_status: str = "inactive"
        self.push_error: str | None = None

        # Alarm Webhook Push state tracking
        self.alarm_subscribe_code: str | None = None
        self.alarm_webhook_id: str | None = None
        self.alarm_push_status: str = "inactive"
        self.alarm_push_url: str | None = None
        self.alarm_push_error: str | None = None
        self.alarm_last_push_received: datetime | None = None

        self.device_store: Store[dict[str, Any]] = Store(
            hass, 1, device_store_key(entry.entry_id)
        )
        # What HYXI holds for the credentials; None until it has been listed.
        self.subscriptions: list[Subscription] | None = None

    async def async_preload_cache(self) -> None:
        """Pre-seed coordinator.data from persistent cache before the first API call.

        Called from async_setup_entry before async_config_entry_first_refresh().
        This ensures the coordinator has data immediately if the API is slow or
        unreachable at startup, so the fallback in _async_update_data requires
        no additional disk read and setup completes without ConfigEntryNotReady.
        """
        try:
            raw = await self.device_store.async_load()
            devices = _extract_cached_devices(raw)
            if devices and not _is_cache_expired(raw):
                _LOGGER.debug(
                    "Pre-seeding coordinator from cache (%d devices) before first API call",
                    len(devices),
                )
                # self.data crosses a process boundary here -- see
                # _drop_stale_settings_markers.
                self.data = _drop_former_modbus_metrics(  # pylint: disable=attribute-defined-outside-init
                    _drop_stale_settings_markers(devices)
                )
                self.hyxi_metadata["api_status"] = "Starting (cached)"
                self.hyxi_metadata["cache_active"] = True
            else:
                self.hyxi_metadata["cache_active"] = False
                if devices:
                    _LOGGER.debug(
                        "Cache found but expired (>%d days old), skipping pre-seed",
                        CACHE_MAX_AGE.days,
                    )
        except Exception:  # pylint: disable=broad-except
            self.hyxi_metadata["cache_active"] = False
            _LOGGER.debug("Cache pre-seed failed, will rely on API for first load")

    async def _async_update_data(self):
        """Fetch data and manage metadata attributes."""
        try:
            if self.discovery is not None and self.discovery.data is None:
                raise UpdateFailed("HYXI devices have not been discovered yet")
            devices, attempts = await self._fetch_all_device_data()

            if not devices:
                _LOGGER.warning(
                    "HYXI Cloud returned success, but no plants or devices were found. "
                    "If your developer email differs from your app email, you must share your Plant "
                    "from the app to the developer email first."
                )
                # The API succeeded — this is an account/plant configuration issue,
                # not a connectivity failure. Loading stale cache here would mask the
                # real cause and incorrectly mark the integration as Offline.
                self.hyxi_metadata["api_status"] = "Degraded"
                self.hyxi_metadata["last_error"] = "API returned 0 devices"
                self.hyxi_metadata["cache_active"] = bool(self.data)
                return self.data or {}
            try:
                await self.device_store.async_save(
                    {"cached_at": dt_util.utcnow().isoformat(), "devices": devices}
                )
            except Exception as save_err:  # pylint: disable=broad-except
                # Intentional broad catch to ensure cache save failures never break the update loop
                _LOGGER.warning("Failed to persist devices to storage: %s", save_err)

            # Warn (but don't fail) when telemetry is empty.
            # Raising UpdateFailed here triggers HA exponential backoff,
            # which compounds polling delays and causes stale-data perception.
            non_collectors = [
                dev_data
                for dev_data in devices.values()
                if normalize_device_type(get_raw_device_code(dev_data)) != "collector"
            ]
            if non_collectors and all(
                not (set(dev_data.get("metrics") or {}) - {"last_seen"})
                for dev_data in non_collectors
            ):
                _LOGGER.warning(
                    "HYXI Cloud returned success but telemetry metrics are empty. "
                    "Sensors may show stale values until next successful poll."
                )
            elif self._outage:
                _LOGGER.info("HYXI Cloud is answering again; live data is back")
                self._outage = None

            self.hyxi_metadata["last_attempts"] = attempts
            self.hyxi_metadata["last_success"] = dt_util.utcnow()
            self.hyxi_metadata["api_status"] = "Online"
            self.hyxi_metadata["cache_active"] = False
            self.hyxi_metadata["last_error"] = None

            self._merge_metrics(devices)
            self._log_polled_telemetry(devices)

            # Return pure device dictionary
            await self._async_sync_device_metadata(devices)
            return devices

        except UpdateFailed as err:
            cached_devices = await self._try_stale_cache_fallback(err)
            if cached_devices is not None:
                return cached_devices

            self.hyxi_metadata["cache_active"] = False
            self._handle_update_error(err)
            raise
        except Exception as err:
            self.hyxi_metadata["cache_active"] = False
            self._handle_update_error(err)
            raise

    async def _fetch_all_device_data(self) -> tuple[dict, int]:
        """Poll the discovered devices, retrying a transient failure, and
        return them with the number of attempts it took. Raises UpdateFailed
        once every attempt has failed."""
        last_error: Exception | None = None
        for attempt in range(1, POLL_ATTEMPTS + 1):
            if attempt > 1:
                await asyncio.sleep((attempt - 1) * POLL_RETRY_DELAY)
            try:
                devices = await _with_auth_recheck(
                    self.client, self.client.poll_devices
                )
            except (ClientError, TimeoutError) as err:
                last_error = err
                _LOGGER.debug(
                    "HYXI poll attempt %d/%d failed: %s", attempt, POLL_ATTEMPTS, err
                )
            else:
                return devices, attempt
        self.hyxi_metadata["last_attempts"] = POLL_ATTEMPTS
        raise _cloud_failure(
            "HYXI Cloud unreachable. Check internet or API status.", last_error
        )

    async def _try_stale_cache_fallback(self, err: Exception) -> dict | None:
        """On a fetch failure, try to fall back to cached devices from storage.

        Returns the cached devices dict (already merged and synced) if a
        usable, non-expired cache exists, otherwise None -- the caller
        should then treat `err` as a hard failure.
        """
        try:
            raw = await self.device_store.async_load()
            cached_devices = _extract_cached_devices(raw)
            if cached_devices and not _is_cache_expired(raw):
                self.hyxi_metadata["last_error"] = str(err)
                self.hyxi_metadata["api_status"] = "Offline"
                self.hyxi_metadata["cache_active"] = True
                self._log_outage(
                    "cached",
                    "HYXI Cloud API fetch failed. Falling back to %d cached devices from storage.",
                    len(cached_devices),
                )
                self._merge_metrics(cached_devices)
                await self._async_sync_device_metadata(cached_devices)
                return cached_devices
            if cached_devices and _is_cache_expired(raw):
                self._log_outage(
                    "expired",
                    "HYXI Cloud API fetch failed and cache is expired (>%d days old). "
                    "Not loading stale cache.",
                    CACHE_MAX_AGE.days,
                )
        except Exception:  # pylint: disable=broad-except
            _LOGGER.warning("Cache fallback recovery failed")
        return None

    def _log_outage(self, kind: str, message: str, *args: Any) -> None:
        """Warn when an outage starts or changes how it is handled, and log
        at debug level while it goes on."""
        log = _LOGGER.debug if self._outage == kind else _LOGGER.warning
        log(message, *args)
        self._outage = kind

    def _merge_metrics(self, devices: dict) -> None:
        """Merge pulled metrics with existing cached metrics to preserve push-only keys."""
        if not self.data:
            return

        for sn, dev_data in devices.items():
            if sn in self.data:
                existing_metrics = dict(self.data[sn].get("metrics") or {})
                new_metrics = dev_data.get("metrics") or {}

                # Update existing metrics with new values
                existing_metrics.update(
                    {k: v for k, v in new_metrics.items() if v is not None}
                )

                # Recalculate derived metrics on the merged dataset
                derived = self.client.compute_derived_metrics(
                    existing_metrics, dev_data.get("device_type_code", "")
                )
                existing_metrics.update(derived)

                dev_data["metrics"] = existing_metrics

    def _log_polled_telemetry(self, devices: dict) -> None:
        """Log the polled metrics for visibility."""
        for sn, dev_data in devices.items():
            if "metrics" in dev_data:
                logged_metrics = {
                    k: mask_sensitive_key_value(k, v)
                    for k, v in dev_data["metrics"].items()
                }
                _LOGGER.debug(
                    "HYXI Polled Telemetry for Device %s: %s",
                    mask_sn(sn),
                    logged_metrics,
                )

    def _handle_update_error(self, err: Exception) -> None:
        """Handle exceptions during update and map to HA exceptions."""
        self.hyxi_metadata["last_error"] = str(err)
        self.hyxi_metadata["api_status"] = "Error"
        if not isinstance(err, (ConfigEntryAuthFailed, UpdateFailed)):
            _LOGGER.error("Unhandled exception in HYXI update: %s", err)
            self.hyxi_metadata["last_attempts"] += 1
            raise UpdateFailed(f"Unhandled exception: {err}") from err

    async def _async_sync_device_metadata(self, devices):
        """Sync software/hardware versions to the Device Registry."""
        dev_reg = dr.async_get(self.hass)
        for sn, dev_data in devices.items():
            # We reuse the logic from sensor.py to generate the exact strings
            # and cache it for the individual sensors to avoid re-calculation
            sw_version = get_software_version(dev_data)
            dev_data["_sw_version_cached"] = sw_version

            device = dev_reg.async_get_device_by_identifier(
                (DOMAIN, sn), self.entry.entry_id
            )
            if not device:
                continue

            model = dev_data.get("model")
            hw_version = dev_data.get("hw_version")

            # Only update if changed
            if (
                device.model != model
                or device.sw_version != sw_version
                or device.hw_version != hw_version
            ):
                _LOGGER.debug(
                    "Updating device registry for %s: %s", mask_sn(sn), sw_version
                )
                dev_reg.async_update_device(
                    device.id,
                    model=model,
                    sw_version=sw_version,
                    hw_version=hw_version,
                )


class HyxiDiscoveryCoordinator(DataUpdateCoordinator[DiscoveryResult]):
    """Discovers a cloud entry's devices at startup and then hourly, so the
    telemetry coordinator only polls them."""

    def __init__(
        self, hass: HomeAssistant, client: HyxiApiClient, entry: ConfigEntry
    ) -> None:
        """Initialize with the hourly discovery interval."""
        super().__init__(
            hass,
            _LOGGER,
            name=f"{DOMAIN} discovery",
            update_interval=DISCOVERY_INTERVAL,
            config_entry=entry,
        )
        self.client = client
        self.entry = entry
        self._retry_in = DISCOVERY_RETRY

    async def _async_update_data(self) -> DiscoveryResult:
        """Discover the devices, retrying sooner unless discovery completes."""
        complete = False
        try:
            result = await self._discover()
            complete = result.complete
            return result
        finally:
            self._schedule_next_discovery(complete)

    async def _discover(self) -> DiscoveryResult:
        """Discover the devices; a discovery that could not list any device
        fails rather than reporting none."""
        allow_back_discovery = self.entry.options.get(CONF_BACK_DISCOVERY, False)
        try:
            result = await _with_auth_recheck(
                self.client,
                lambda: self.client.discover_devices(
                    allow_back_discovery=allow_back_discovery
                ),
            )
        except (ClientError, TimeoutError) as err:
            raise _cloud_failure(f"HYXI device discovery failed: {err}", err) from err
        if not result.complete and not result.devices:
            raise UpdateFailed("HYXI device discovery could not list any devices")
        return result

    def _schedule_next_discovery(self, complete: bool) -> None:
        """Rediscover hourly after a complete discovery, otherwise after the
        retry delay, which doubles until a discovery completes."""
        if complete:
            self.update_interval = DISCOVERY_INTERVAL  # pylint: disable=attribute-defined-outside-init
            self._retry_in = DISCOVERY_RETRY
            return
        self.update_interval = self._retry_in  # pylint: disable=attribute-defined-outside-init
        self._retry_in = min(self._retry_in * 2, DISCOVERY_INTERVAL)


# A HYXI config entry, whose runtime_data is its coordinator.
type HyxiConfigEntry = ConfigEntry[HyxiDataUpdateCoordinator]
