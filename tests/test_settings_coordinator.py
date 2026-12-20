"""Offline settings coordination, schedule validation and HA temperature tests."""

# ruff: noqa: ANN001, ANN201, ANN202

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from nl_ltpdu import LtpduTimeoutError


@pytest.fixture
def settings(ha_modules):
    cls = ha_modules.coordinator.NanoleafLtpduCoordinator
    coordinator = cls.__new__(cls)
    coordinator._session_lock = asyncio.Lock()
    coordinator.name = "nanoleaf_lights test"
    coordinator.read_retries = 0
    coordinator.read_recoveries = 0
    coordinator._consecutive_auth_failures = 0
    coordinator._AUTH_FAILURE_THRESHOLD = 3
    coordinator.hass = SimpleNamespace(
        config=SimpleNamespace(
            latitude=59.437,
            longitude=24.753,
            time_zone="Europe/Tallinn",
        )
    )
    coordinator.config_entry = SimpleNamespace(data={"model": "NL67"})
    coordinator.connected = True
    coordinator._settings_updated_at = 0.0
    coordinator._thread_updated_at = 0.0
    coordinator._settings_lock = asyncio.Lock()
    coordinator._light_written = {}
    coordinator._scene_lookup = object()
    coordinator.data = {
        "device": {"model_number": "NL67", "firmware_version": "5.1.45"},
        "capabilities": {
            "circadian": True,
            "time": True,
            "location": True,
            "power_loss_recovery": True,
            "motions": True,
        },
    }
    coordinator.async_set_updated_data = lambda data: setattr(coordinator, "data", data)
    coordinator.async_request_refresh = AsyncMock()
    device = SimpleNamespace(
        query_device_info=AsyncMock(
            return_value={
                "model_number": "NL67",
                "firmware_version": "5.1.45",
            }
        ),
        query_thread_capabilities=AsyncMock(return_value={"full": True}),
        query_thread_role=AsyncMock(return_value={"child": True}),
        query_thread_network_info=AsyncMock(return_value={"status": 0, "channel": 15}),
        list_scenes=AsyncMock(return_value=[]),
        set_device_time=AsyncMock(),
        set_device_location=AsyncMock(),
        set_circadian_enabled=AsyncMock(),
        set_circadian_config=AsyncMock(),
        set_power_loss_recovery=AsyncMock(),
        query_circadian_settings=AsyncMock(return_value={"enabled": False, "config": None}),
        query_device_time=AsyncMock(
            return_value={"epoch_seconds": 1, "timezone_offset_seconds": 0}
        ),
        query_device_location=AsyncMock(return_value={"latitude": 59.437, "longitude": 24.753}),
        query_power_loss_recovery=AsyncMock(return_value=False),
        query_motion_capabilities=AsyncMock(return_value={"motions": [{"name": "fade"}]}),
        query_light_state=AsyncMock(return_value={"power": True}),
        get_current_scene=AsyncMock(return_value=b""),
        close=AsyncMock(),
    )
    coordinator._session = device
    return coordinator, device


@pytest.mark.parametrize("failed", ["capabilities", "role", "network"])
async def test_thread_groups_fail_independently_and_keep_other_readbacks(settings, failed):
    coordinator, device = settings
    methods = {
        "capabilities": device.query_thread_capabilities,
        "role": device.query_thread_role,
        "network": device.query_thread_network_info,
    }
    methods[failed].side_effect = RuntimeError("endpoint returned status 4")
    await coordinator._refresh_static_data()
    assert coordinator.data["thread_readbacks"][failed] is None
    for group, method in methods.items():
        method.assert_awaited_once()
        if group != failed:
            assert coordinator.data["thread_readbacks"][group] is not None
    device.list_scenes.assert_awaited_once()


async def test_missing_thread_group_retries_after_interval_without_reconnect(
    settings, ha_modules, monkeypatch
):
    coordinator, device = settings
    clock = [100.0]
    monkeypatch.setattr(ha_modules.coordinator, "monotonic", lambda: clock[0])
    device.query_thread_capabilities.side_effect = [RuntimeError("rejected"), {"full": True}]
    await coordinator._refresh_static_data()
    coordinator.data = await coordinator._async_update_data()
    clock[0] = 159.0
    coordinator.data = await coordinator._async_update_data()
    assert device.query_thread_capabilities.await_count == 1
    clock[0] = 160.0
    coordinator.data = await coordinator._async_update_data()
    assert coordinator.data["thread"]["full"] is True
    assert coordinator.data["thread"]["channel"] == 15
    assert device.query_thread_capabilities.await_count == 2
    device.query_thread_role.assert_awaited_once()
    device.query_thread_network_info.assert_awaited_once()
    clock[0] = 220.0
    coordinator.data = await coordinator._async_update_data()
    assert device.query_thread_capabilities.await_count == 2
    device.close.assert_not_awaited()


async def test_thread_retry_timeout_preserves_light_and_partial_readbacks(settings):
    coordinator, device = settings
    coordinator.data["thread_readbacks"] = {"network": {"status": 0, "channel": 15}}
    device.query_thread_capabilities.side_effect = TimeoutError("gone")
    result = await coordinator._async_update_data()
    assert result["light"] == {"power": True}
    assert result["thread"]["channel"] == 15
    assert result["thread_readbacks"]["capabilities"] is None
    device.query_thread_role.assert_not_awaited()
    device.query_circadian_settings.assert_not_awaited()
    device.close.assert_awaited_once()
    assert coordinator._session is None


async def test_thread_reconnect_clears_stale_groups_and_stops_on_broken_cipher(
    settings, ha_modules
):
    coordinator, device = settings
    coordinator.data["thread_readbacks"] = {"network": {"status": 0, "channel": 15}}
    coordinator._session = None
    coordinator._open_session = AsyncMock(return_value=device)
    device._cipher_corrupted = True
    device.query_thread_capabilities.side_effect = RuntimeError("wrapped timeout")
    with pytest.raises(ha_modules.coordinator.UpdateFailed, match="device diagnostics"):
        await coordinator._async_update_data()
    assert coordinator.data["thread"] is None
    assert all(value is None for value in coordinator.data["thread_readbacks"].values())
    device.query_thread_role.assert_not_awaited()
    device.list_scenes.assert_not_awaited()
    device.query_light_state.assert_not_awaited()
    device.close.assert_awaited_once()


async def test_thread_dataset_rejected_status_is_missing_and_retried(settings):
    coordinator, device = settings
    device.query_thread_network_info.return_value = {"status": 4, "network_name": None}
    await coordinator._refresh_thread_data()
    assert coordinator.data["thread_readbacks"]["network"] is None
    assert coordinator.data["thread"]["child"] is True


async def test_settings_read_false_is_valid_and_unknown_is_none(settings):
    coordinator, device = settings
    device.query_device_location.side_effect = RuntimeError("unsupported")
    await coordinator._refresh_settings()
    assert coordinator.data["power_loss_recovery"] is False
    assert coordinator.data["circadian"] == {"enabled": False, "config": None}
    assert coordinator.data["location"] is None
    assert coordinator.connected
    assert coordinator.data["motion_capabilities"]["motions"][0]["name"] == "fade"


async def test_settings_gate_does_not_probe_unsupported_features(settings):
    coordinator, device = settings
    coordinator.data["capabilities"] = {}
    await coordinator._refresh_settings()
    device.query_circadian_settings.assert_not_awaited()
    device.query_motion_capabilities.assert_not_awaited()
    assert coordinator.data["circadian"] is None


@pytest.mark.parametrize("initial_info", [RuntimeError("temporary di error"), {}])
async def test_failed_metadata_is_retried_without_reconnecting(
    settings, ha_modules, monkeypatch, initial_info
):
    coordinator, device = settings
    clock = [100.0]
    monkeypatch.setattr(ha_modules.coordinator, "monotonic", lambda: clock[0])
    device.query_device_info.side_effect = [
        initial_info,
        {"model_number": "NL67", "firmware_version": "5.1.45"},
    ]
    await coordinator._refresh_static_data()
    coordinator.data = await coordinator._async_update_data()
    assert not coordinator.data["capabilities"]["circadian"]
    assert device.query_device_info.await_count == 1
    device.query_circadian_settings.assert_not_awaited()

    clock[0] = 159.0
    coordinator.data = await coordinator._async_update_data()
    assert device.query_device_info.await_count == 1

    clock[0] = 160.0
    coordinator.data = await coordinator._async_update_data()
    assert device.query_device_info.await_count == 2
    assert coordinator.data["capabilities"]["circadian"]
    assert coordinator.data["circadian"]["enabled"] is False
    assert coordinator.data["motion_capabilities"]["motions"] == [{"name": "fade"}]
    assert coordinator._session is device
    device.close.assert_not_awaited()


async def test_settings_read_preserves_unrelated_updates_while_awaiting(settings):
    coordinator, device = settings
    started, resume = asyncio.Event(), asyncio.Event()

    async def clock(**kwargs: Any):
        started.set()
        await resume.wait()
        return {"epoch_seconds": 42, "timezone_offset_seconds": 0}

    device.query_device_time.side_effect = clock
    poll = asyncio.create_task(coordinator._refresh_settings({"clock"}))
    await started.wait()
    coordinator.async_set_updated_data(
        {
            **coordinator.data,
            "scene_names": {b"\x01": "New name"},
        }
    )
    resume.set()
    await poll
    assert coordinator.data["scene_names"] == {b"\x01": "New name"}
    assert coordinator.data["clock"]["epoch_seconds"] == 42


async def test_motion_action_does_not_get_overwritten_by_inflight_settings_poll(settings):
    coordinator, device = settings
    started, resume = asyncio.Event(), asyncio.Event()
    coordinator.data["motion_capabilities"] = {"motions": [{"name": "old"}]}
    device.query_motion_capabilities.return_value = {"motions": [{"name": "new"}]}

    async def clock(**kwargs: Any):
        started.set()
        await resume.wait()
        return {"epoch_seconds": 42, "timezone_offset_seconds": 0}

    device.query_device_time.side_effect = clock
    poll = asyncio.create_task(coordinator._refresh_settings({"clock"}))
    await started.wait()
    action = asyncio.create_task(coordinator.async_get_motion_capabilities())
    await asyncio.sleep(0)
    device.query_motion_capabilities.assert_not_awaited()
    resume.set()
    _, result = await asyncio.gather(poll, action)
    assert coordinator.data["motion_capabilities"] == result == {"motions": [{"name": "new"}]}


async def test_settings_write_and_readback_are_serialized_with_polling(settings):
    coordinator, device = settings
    started, resume = asyncio.Event(), asyncio.Event()

    async def clock(**kwargs: Any):
        started.set()
        await resume.wait()
        return {"epoch_seconds": 42, "timezone_offset_seconds": 0}

    device.query_device_time.side_effect = clock
    device.query_power_loss_recovery.return_value = True
    poll = asyncio.create_task(coordinator._refresh_settings({"clock"}))
    await started.wait()
    action = asyncio.create_task(coordinator.async_set_power_loss_recovery(True))
    await asyncio.sleep(0)
    device.set_power_loss_recovery.assert_not_awaited()
    resume.set()
    await asyncio.gather(poll, action)
    device.set_power_loss_recovery.assert_awaited_once_with(True)
    assert coordinator.data["power_loss_recovery"] is True


async def test_poll_keeps_basic_controls_when_optional_settings_rejected(settings):
    coordinator, device = settings
    device.query_circadian_settings.side_effect = RuntimeError("unknown endpoint")
    result = await coordinator._async_update_data()
    assert result["light"] == {"power": True}
    assert result["circadian"] is None
    coordinator.data = result
    await coordinator._async_update_data()
    assert device.query_circadian_settings.await_count == 1
    assert device.query_light_state.await_count == 2


async def test_settings_transport_failure_closes_and_reconnects(settings):
    coordinator, device = settings
    device.query_circadian_settings.side_effect = TimeoutError("gone")
    result = await coordinator._async_update_data()
    assert result["light"] == {"power": True}
    assert result["circadian"] is None
    device.close.assert_awaited_once()
    device.query_device_time.assert_not_awaited()
    assert not coordinator.connected
    assert coordinator._session is None
    assert coordinator._settings_updated_at > 0


async def test_legacy_wrapped_timeout_does_not_continue_on_corrupted_cipher(settings):
    coordinator, device = settings
    device._cipher_corrupted = True
    device.query_circadian_settings.side_effect = RuntimeError("get_ltpdu timed out")
    result = await coordinator._async_update_data()
    assert result["light"] == {"power": True}
    device.query_device_time.assert_not_awaited()
    device.close.assert_awaited_once()


async def test_auto_cct_syncs_before_enabling_and_reads_back(settings):
    coordinator, device = settings
    calls = []
    for method in ("set_device_time", "set_device_location", "set_circadian_enabled"):
        getattr(device, method).side_effect = lambda *args, name=method: calls.append(name)
    device.query_circadian_settings.return_value = {"enabled": True, "config": None}
    await coordinator.async_set_circadian_enabled(True)
    assert calls == ["set_device_time", "set_device_location", "set_circadian_enabled"]
    device.set_device_location.assert_awaited_once_with(59.437, 24.753)
    assert coordinator.data["circadian"]["enabled"] is True
    coordinator.async_request_refresh.assert_awaited_once()


async def test_disabling_circadian_does_not_change_clock_or_location(settings):
    coordinator, device = settings
    await coordinator.async_set_circadian_enabled(False)
    device.set_device_time.assert_not_awaited()
    device.set_device_location.assert_not_awaited()
    device.set_circadian_enabled.assert_awaited_once_with(False)


async def test_sync_clock_and_location_works_when_circadian_is_supported_but_off(settings):
    coordinator, device = settings
    coordinator.data["circadian"] = {"enabled": False, "config": None}
    await coordinator.async_sync_clock_and_location()
    device.set_device_time.assert_awaited_once()
    device.set_device_location.assert_awaited_once_with(59.437, 24.753)
    device.set_circadian_enabled.assert_not_awaited()


@pytest.mark.parametrize("supported,enabled", [(False, False), (True, None)])
async def test_sync_clock_and_location_rejects_unavailable_circadian_before_writes(
    settings, supported, enabled
):
    coordinator, device = settings
    coordinator.data["capabilities"]["circadian"] = supported
    coordinator.data["circadian"] = {"enabled": enabled}
    with pytest.raises(RuntimeError, match=r"circadian|Circadian"):
        await coordinator.async_sync_clock_and_location()
    device.set_device_time.assert_not_awaited()
    device.set_device_location.assert_not_awaited()


@pytest.mark.parametrize(("month", "offset"), [(1, 7200), (7, 10800)])
async def test_clock_timezone_offset_follows_target_date_dst(settings, month, offset):
    coordinator, device = settings
    epoch = int(datetime(2026, month, 15, tzinfo=UTC).timestamp())
    await coordinator.async_set_device_time(epoch_seconds=epoch)
    device.set_device_time.assert_awaited_once_with(epoch, offset)


async def test_config_complete_translation_and_readback(settings):
    coordinator, device = settings
    config = {
        "mode": "sunrise_sunset",
        "daylight_target_kelvin": 6500,
        "evening_target_kelvin": 2100,
        "morning_target_kelvin": 4000,
        "rise_ramp_minutes": 30,
        "fall_ramp_minutes": 60,
        "morning_ramp_minutes": 15,
        "sunrise_offset_minutes": -15,
        "sunset_offset_minutes": 30,
    }
    wire = {
        "mode": "sunriseSunset",
        "daylightTargetK": 6500,
        "eveningTargetK": 2100,
        "morningTargetK": 4000,
        "riseRampMinutes": 30,
        "fallRampMinutes": 60,
        "morningRampMinutes": 15,
        "sunriseOffsetMinutes": -15,
        "sunsetOffsetMinutes": 30,
    }
    device.query_circadian_settings.return_value = {
        "enabled": False,
        "config": {"version": 0, **wire},
    }
    await coordinator.async_set_circadian_config(config)
    device.set_circadian_config.assert_awaited_once_with(wire)
    device.set_device_time.assert_awaited_once()
    device.set_device_location.assert_awaited_once_with(59.437, 24.753)
    assert coordinator.data["circadian"]["config"] == config
    with pytest.raises(RuntimeError, match="all white points"):
        await coordinator.async_set_circadian_config({"mode": "explicit"})
    assert device.set_circadian_config.await_count == 1


async def test_recovery_readback_is_authoritative(settings):
    coordinator, device = settings
    await coordinator.async_set_power_loss_recovery(True)
    device.set_power_loss_recovery.assert_awaited_once_with(True)
    assert coordinator.data["power_loss_recovery"] is False


async def test_motion_action_queries_device_and_updates_sensor_data(settings):
    coordinator, device = settings
    result = await coordinator.async_get_motion_capabilities()
    device.query_motion_capabilities.assert_awaited_once()
    assert coordinator.data["motion_capabilities"] == result


# -- Device-rejected endpoints keep the session ------------------------------------------


def _rejection(ha_modules, endpoint: str = "lb/0/ct", status: int = 4):
    from nl_ltpdu import EndpointStatusError

    return EndpointStatusError(endpoint, status)


async def test_poll_endpoint_rejection_keeps_session_and_next_poll_reuses_it(settings, ha_modules):
    coordinator, device = settings
    device.query_light_state.side_effect = [_rejection(ha_modules), {"power": True}]
    with pytest.raises(ha_modules.coordinator.UpdateFailed, match=r"rejected lb/0/ct.*0x04"):
        await coordinator._async_update_data()
    device.close.assert_not_awaited()
    assert coordinator._session is device
    assert (await coordinator._async_update_data())["light"] == {"power": True}
    assert coordinator._session is device


@pytest.mark.parametrize("method", ["query_light_state", "get_current_scene"])
@pytest.mark.parametrize("failure", ["v3_timeout", "legacy_timeout", "invalid_session"])
async def test_poll_transport_failure_retries_reads_on_a_fresh_session(
    settings, ha_modules, method, failure
):
    coordinator, device = settings
    fresh = SimpleNamespace(
        query_light_state=AsyncMock(return_value={"power": False}),
        get_current_scene=AsyncMock(return_value=b"new"),
    )
    error_type = {
        "v3_timeout": TimeoutError,
        "legacy_timeout": LtpduTimeoutError,
        "invalid_session": ha_modules.coordinator.NativeSessionError,
    }[failure]
    getattr(device, method).side_effect = error_type("failed read")
    coordinator._open_session = AsyncMock(return_value=fresh)
    coordinator._refresh_static_data = AsyncMock()
    coordinator._thread_updated_at = coordinator._settings_updated_at = ha_modules.coordinator.monotonic()
    result = await coordinator._async_update_data()
    device.close.assert_awaited_once()
    coordinator._open_session.assert_awaited_once()
    coordinator._refresh_static_data.assert_not_awaited()
    fresh.query_light_state.assert_awaited_once()
    fresh.get_current_scene.assert_awaited_once()
    assert result["light"] == {"power": False}
    assert result["current_scene"] == b"new"
    assert result["device"] == coordinator.data["device"]
    assert (coordinator.read_retries, coordinator.read_recoveries) == (1, 1)


async def test_poll_legacy_failure_that_is_not_a_timeout_does_not_retry(settings, ha_modules):
    coordinator, device = settings
    device.query_light_state.side_effect = RuntimeError("get_ltpdu GET returned 5.03")
    coordinator._open_session = AsyncMock()
    with pytest.raises(ha_modules.coordinator.UpdateFailed, match=r"^Connection lost: get_ltpdu"):
        await coordinator._async_update_data()
    device.close.assert_awaited_once()
    coordinator._open_session.assert_not_awaited()
    assert coordinator.read_retries == 0


@pytest.mark.parametrize(("earlier_rejections", "expected"), [(0, "UpdateFailed"), (2, "auth")])
async def test_poll_retry_token_rejection_counts_towards_reauth(
    settings, ha_modules, earlier_rejections, expected
):
    coordinator, device = settings
    coordinator._consecutive_auth_failures = earlier_rejections
    device.query_light_state.side_effect = TimeoutError("no reply")
    coordinator._open_session = AsyncMock(
        side_effect=ha_modules.coordinator.AuthRejectedError("token rejected")
    )
    error = {
        "UpdateFailed": ha_modules.coordinator.UpdateFailed,
        "auth": ha_modules.coordinator.ConfigEntryAuthFailed,
    }[expected]
    with pytest.raises(error, match="Token rejected"):
        await coordinator._async_update_data()
    device.close.assert_awaited_once()
    assert coordinator._consecutive_auth_failures == earlier_rejections + 1
    assert coordinator._session is None
    assert (coordinator.read_retries, coordinator.read_recoveries) == (1, 0)


async def test_poll_transport_failure_closes_both_sessions_on_sustained_outage(settings, ha_modules):
    coordinator, device = settings
    device.query_light_state.side_effect = OSError("network down")
    fresh = SimpleNamespace(
        query_light_state=AsyncMock(side_effect=TimeoutError("still down")), close=AsyncMock()
    )
    coordinator._open_session = AsyncMock(return_value=fresh)
    with pytest.raises(ha_modules.coordinator.UpdateFailed, match="Connection lost after read retry"):
        await coordinator._async_update_data()
    coordinator._open_session.assert_awaited_once()
    device.close.assert_awaited_once()
    fresh.close.assert_awaited_once()
    assert coordinator._session is None
    assert (coordinator.read_retries, coordinator.read_recoveries) == (1, 0)


async def test_poll_reconnect_and_light_command_share_one_fresh_session(settings, ha_modules):
    coordinator, device = settings
    connect_started = asyncio.Event()
    finish_connect = asyncio.Event()
    command_waiting = asyncio.Event()
    fresh = SimpleNamespace(
        query_light_state=AsyncMock(return_value={"power": False}),
        get_current_scene=AsyncMock(return_value=b""),
    )

    async def open_fresh_session():
        connect_started.set()
        await finish_connect.wait()
        return fresh

    command = AsyncMock()

    async def call_light_command():
        command_waiting.set()
        await coordinator.async_service_call(command)

    device.query_light_state.side_effect = TimeoutError("no reply")
    coordinator._open_session = AsyncMock(side_effect=open_fresh_session)
    coordinator._thread_updated_at = coordinator._settings_updated_at = (
        ha_modules.coordinator.monotonic()
    )

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        poll = group.create_task(coordinator._async_update_data())
        await connect_started.wait()
        group.create_task(call_light_command())
        await command_waiting.wait()
        coordinator._open_session.assert_awaited_once()
        command.assert_not_awaited()
        finish_connect.set()

    device.close.assert_awaited_once()
    coordinator._open_session.assert_awaited_once()
    command.assert_awaited_once_with(fresh)
    assert coordinator._session is fresh
    assert poll.result()["light"] == {"power": False}


async def test_command_timeout_does_not_replay_the_command(settings, ha_modules):
    coordinator, device = settings
    command = AsyncMock(side_effect=TimeoutError("no acknowledgement"))
    coordinator._open_session = AsyncMock()
    with pytest.raises(ha_modules.coordinator.HomeAssistantError, match="Command failed"):
        await coordinator.async_service_call(command)
    command.assert_awaited_once_with(device)
    coordinator._open_session.assert_not_awaited()


async def test_poll_endpoint_rejection_after_reauth_keeps_session(settings, ha_modules):
    coordinator, device = settings
    expired = ha_modules.coordinator.SessionExpiredError("expired")
    device.query_light_state.side_effect = [expired, _rejection(ha_modules, "lb/0/oo")]
    device.reauth = AsyncMock()
    with pytest.raises(ha_modules.coordinator.UpdateFailed, match="rejected lb/0/oo"):
        await coordinator._async_update_data()
    device.reauth.assert_awaited_once()
    device.close.assert_not_awaited()
    assert coordinator._session is device


async def test_service_call_endpoint_rejection_keeps_session(settings, ha_modules):
    coordinator, device = settings
    action = AsyncMock(side_effect=_rejection(ha_modules))
    with pytest.raises(ha_modules.coordinator.HomeAssistantError, match="Command rejected"):
        await coordinator.async_service_call(action)
    device.close.assert_not_awaited()
    assert coordinator._session is device


async def test_service_call_transport_failure_still_closes_session(settings, ha_modules):
    coordinator, device = settings
    action = AsyncMock(side_effect=OSError("network down"))
    with pytest.raises(ha_modules.coordinator.HomeAssistantError, match="Command failed"):
        await coordinator.async_service_call(action)
    device.close.assert_awaited_once()
    assert coordinator._session is None


async def test_service_call_endpoint_rejection_after_reauth_keeps_session(settings, ha_modules):
    coordinator, device = settings
    expired = ha_modules.coordinator.SessionExpiredError("expired")
    action = AsyncMock(side_effect=[expired, _rejection(ha_modules)])
    device.reauth = AsyncMock()
    with pytest.raises(ha_modules.coordinator.HomeAssistantError, match="Command rejected"):
        await coordinator.async_service_call(action)
    device.close.assert_not_awaited()
    assert coordinator._session is device


# -- Secretlab (NL62) preset scene names -------------------------------------------------


class _Lookup:
    """Stand-in for SceneLookup: matches every palette to a community scene."""

    def resolve(self, palette):
        return ("Community scene", "uuid", "prefix")


def _use_model(coordinator, device, model):
    coordinator.config_entry.data["model"] = model
    device.query_device_info.return_value = {"model_number": model, "firmware_version": "1.6.49"}
    coordinator.data["device"] = {"model_number": model, "firmware_version": "1.6.49"}
    coordinator._scene_lookup = _Lookup()


async def test_nl62_presets_use_fixed_names_without_reading_the_scene(settings):
    coordinator, device = settings
    _use_model(coordinator, device, "NL62")
    device.list_scenes.return_value = [bytes([1]), bytes([0xF4]), bytes([0xF5])]
    device.get_scene = AsyncMock(return_value={"palette": "ff0000", "metadata": b""})
    await coordinator._refresh_static_data()
    assert coordinator.data["scene_names"] == {
        b"\x01": "Community scene",  # user scenes still resolve by palette
        b"\xf4": "Cyberpunk 2077",
        b"\xf5": "VALORANT",
    }
    # Only the user scene is read; presets are named by ID alone.
    device.get_scene.assert_awaited_once_with(b"\x01", timeout=10.0)


async def test_other_models_keep_palette_names_for_the_same_ids(settings):
    coordinator, device = settings
    _use_model(coordinator, device, "NL45")
    device.list_scenes.return_value = [bytes([0xF4])]
    device.get_scene = AsyncMock(return_value={"palette": "ff0000", "metadata": b""})
    await coordinator._refresh_static_data()
    assert coordinator.data["scene_names"] == {b"\xf4": "Community scene"}


async def test_reloading_scenes_keeps_nl62_preset_names(settings, ha_modules, monkeypatch):
    coordinator, device = settings
    _use_model(coordinator, device, "NL62")
    coordinator.data["scene_handles"] = [b"\xf4", b"\xfa"]
    device.get_scene = AsyncMock(return_value={"palette": "ff0000", "metadata": b""})
    coordinator.async_select_scenes_path = AsyncMock(return_value="scenes.json")
    coordinator._scene_lookup = None
    monkeypatch.setattr(
        ha_modules.coordinator,
        "SceneLookup",
        SimpleNamespace(from_path_async=AsyncMock(return_value=_Lookup())),
    )
    await coordinator.async_reload_scenes()
    assert coordinator.data["scene_names"] == {
        b"\xf4": "Cyberpunk 2077",
        b"\xfa": "Northern Lights",
    }
    device.get_scene.assert_not_awaited()


def test_fallback_name_prefers_preset_then_handle(settings):
    coordinator, device = settings
    _use_model(coordinator, device, "NL62")
    assert coordinator._fallback_scene_name(b"\xfc") == "Cloud9"
    assert coordinator._fallback_scene_name(b"\x07") == "Scene 0x07"
    coordinator.data["device"] = {"model_number": "NL45"}
    assert coordinator._fallback_scene_name(b"\xfc") == "Scene 0xfc"


# -- Setup connects before entities exist (test-before-setup) ---------------------------


@pytest.fixture
def setup_coordinator(settings):
    coordinator, device = settings
    coordinator._session = None
    coordinator._consecutive_auth_failures = 0
    coordinator._AUTH_FAILURE_THRESHOLD = 3
    coordinator._open_session = AsyncMock(return_value=device)
    return coordinator, device


async def test_setup_connects_and_reads_static_data(setup_coordinator):
    coordinator, device = setup_coordinator
    await coordinator._async_setup()
    assert coordinator._session is device
    coordinator._open_session.assert_awaited_once()
    device.query_device_info.assert_awaited_once()
    device.list_scenes.assert_awaited_once()


async def test_setup_loads_the_scene_catalogue_before_connecting(setup_coordinator):
    coordinator, device = setup_coordinator
    coordinator._scene_lookup = None
    order = []

    async def reload():
        order.append("scenes")
        coordinator._scene_lookup = object()

    async def open_session():
        order.append("connect")
        return device

    coordinator.async_reload_scenes = reload
    coordinator._open_session = AsyncMock(side_effect=open_session)
    await coordinator._async_setup()
    assert order == ["scenes", "connect"]


async def test_unreachable_device_fails_setup_without_retrying_in_place(
    setup_coordinator, ha_modules
):
    coordinator, _ = setup_coordinator
    coordinator._open_session.side_effect = OSError("no route to host")
    with pytest.raises(ha_modules.coordinator.UpdateFailed, match="Cannot open session"):
        await coordinator._async_setup()
    coordinator._open_session.assert_awaited_once()


async def test_setup_retries_token_rejection_in_place_and_recovers(setup_coordinator, ha_modules):
    coordinator, device = setup_coordinator
    rejected = ha_modules.coordinator.AuthRejectedError("rejected")
    coordinator._open_session.side_effect = [rejected, rejected, device]
    await coordinator._async_setup()
    assert coordinator._open_session.await_count == 3
    assert coordinator._consecutive_auth_failures == 0
    assert coordinator._session is device


async def test_persistent_token_rejection_starts_reauth_during_setup(
    setup_coordinator, ha_modules
):
    # Setup retries recreate the coordinator, which resets the counter.
    coordinator, _ = setup_coordinator
    coordinator._open_session.side_effect = ha_modules.coordinator.AuthRejectedError("rejected")
    with pytest.raises(ha_modules.coordinator.ConfigEntryAuthFailed, match="after 3 attempts"):
        await coordinator._async_setup()
    assert coordinator._open_session.await_count == 3


async def test_static_data_failure_during_setup_fails_setup(setup_coordinator, ha_modules):
    coordinator, device = setup_coordinator
    device.query_device_info.side_effect = TimeoutError("gone")
    coordinator._refresh_device_info = AsyncMock(side_effect=TimeoutError("gone"))
    with pytest.raises(ha_modules.coordinator.UpdateFailed, match="device diagnostics"):
        await coordinator._async_setup()
    device.close.assert_awaited_once()
    assert coordinator._session is None
    coordinator._open_session.assert_awaited_once()


# -- Light commands publish the accepted state without waiting for a poll ---------------


async def test_light_command_publishes_the_accepted_state_at_once(settings):
    coordinator, device = settings
    device.set_light_state = AsyncMock()
    coordinator.data["light"] = {"power": False, "brightness": 10, "hue": 0, "color_mode": "hs"}
    await coordinator.async_set_light_state(on=True, brightness=80, hue=120, saturation=50)
    device.set_light_state.assert_awaited_once_with(
        on=True, brightness=80, hue=120, saturation=50
    )
    assert coordinator.data["light"] == {
        "power": True, "brightness": 80, "hue": 120, "saturation": 50, "color_mode": "hs",
    }
    device.query_light_state.assert_not_awaited()


async def test_light_command_maps_color_temperature_and_power_off(settings):
    coordinator, device = settings
    device.set_light_state = AsyncMock()
    coordinator.data["light"] = {"power": True, "color_temp": 2700}
    await coordinator.async_set_light_state(color_temp=4000)
    assert coordinator.data["light"] == {"power": True, "color_temp": 4000}
    await coordinator.async_set_light_state(on=False)
    assert coordinator.data["light"] == {"power": False, "color_temp": 4000}


async def test_light_command_before_the_first_poll_starts_from_empty_state(settings):
    coordinator, device = settings
    device.set_light_state = AsyncMock()
    coordinator.data.pop("light", None)
    await coordinator.async_set_light_state(on=True)
    assert coordinator.data["light"] == {"power": True}


async def test_rejected_light_command_publishes_nothing(settings, ha_modules):
    coordinator, device = settings
    device.set_light_state = AsyncMock(side_effect=OSError("network down"))
    coordinator.data["light"] = {"power": False}
    with pytest.raises(ha_modules.coordinator.HomeAssistantError, match="Command failed"):
        await coordinator.async_set_light_state(on=True)
    assert coordinator.data.get("light") == {"power": False}


async def test_write_during_a_poll_wins_over_the_polls_older_read(settings):
    coordinator, device = settings
    device.set_light_state = AsyncMock()
    coordinator.data["light"] = {"power": False, "brightness": 40}

    async def read_then_tap(**_: object) -> dict:
        stale = {"power": False, "brightness": 40}
        await coordinator.async_set_light_state(on=True, brightness=90)
        return stale

    device.query_light_state.side_effect = read_then_tap
    result = await coordinator._async_update_data()
    assert result["light"] == {"power": True, "brightness": 90}


async def test_write_before_a_poll_does_not_mask_later_changes(settings):
    # E.g. switched off from another controller after the write.
    coordinator, device = settings
    device.set_light_state = AsyncMock()
    await coordinator.async_set_light_state(on=True)
    device.query_light_state.return_value = {"power": False}
    result = await coordinator._async_update_data()
    assert result["light"] == {"power": False}
