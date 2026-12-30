"""Exercise TCP dispatch and device adapters against Home Assistant's service bus."""

import asyncio
import json
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from homeassistant import loader
from homeassistant.components import climate
from homeassistant.components.cover import CoverEntityFeature
from homeassistant.components.fan import FanEntityFeature
from homeassistant.components.media_player import MediaPlayerEntityFeature
from homeassistant.config_entries import ConfigEntries
from homeassistant.const import EVENT_STATE_CHANGED, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.bemfa_cloud import tcp
from custom_components.bemfa_cloud.sync import SYNC_TYPES


class DeviceProtocolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.hass = HomeAssistant(directory.name)
        self.client = tcp.BemfaCloudTcp(self.hass, "offline")
        self.client._stopped.clear()
        self.addAsyncCleanup(self.client.async_stop)
        self.calls = []

        async def record(call):
            self.calls.append((call.domain, call.service, dict(call.data)))

        for domain, names in {
            "climate": "turn_on turn_off set_temperature set_fan_mode set_hvac_mode set_swing_mode",
            "switch": "turn_on turn_off",
            "cover": "open_cover close_cover stop_cover set_cover_position",
            "light": "turn_on turn_off",
            "fan": "turn_on turn_off set_percentage set_preset_mode oscillate",
            "water_heater": "turn_on turn_off set_temperature set_operation_mode",
            "media_player": (
                "turn_on turn_off media_next_track media_previous_track volume_up "
                "volume_set volume_mute media_play media_pause media_stop select_source play_media"
            ),
            "scene": "turn_on",
        }.items():
            for name in names.split():
                self.hass.services.async_register(domain, name, record)

    def bind(self, kind, state="off", **attributes):
        domain = {
            "outlet": "switch",
            "thermostat": "climate",
            "air_purifier": "fan",
            "tv": "media_player",
        }.get(kind, kind)
        entity_id = f"{domain}.{kind}"
        self.hass.states.async_set(entity_id, state, attributes)
        device = SYNC_TYPES[kind](self.hass, entity_id, kind)
        device._topic = f"test{device._get_topic_suffix()}"
        self.client._topic_to_sync[device.topic] = device
        return device

    async def send(self, device, msg, channel="property", flow="down", **fields):
        self.calls.clear()
        self.assertIs(self.client._topic_to_sync[device.topic], device)
        payload = {
            "cmd": 2,
            "uid": "offline",
            "topics": [device.topic],
            "msg": msg,
            **fields,
        }
        if channel is not None:
            payload.update(flow=flow, channel=channel)
        self.client._handle_payload(payload)
        await self.hass.async_block_till_done()
        return self.calls

    async def test_issue_40_power_only_and_explicit_temperature(self):
        ac = self.bind(
            "climate", temperature=23, fan_mode="low", fan_modes=["low", "high"]
        )
        for channel in (None, "property"):
            calls = await self.send(ac, {"on": True}, channel)
            self.assertEqual(
                calls, [("climate", "turn_on", {"entity_id": ac.entity_id})]
            )
            calls = await self.send(ac, {"on": True, "t": 26}, channel)
            self.assertEqual([c[1] for c in calls], ["turn_on", "set_temperature"])
            self.assertEqual(calls[1][2]["temperature"], 26)
        self.hass.states.async_set(ac.entity_id, "off", {"temperature": 26})
        await self.send(ac, {"on": True})
        self.assertEqual([c[1] for c in self.calls], ["turn_on"])
        self.assertEqual(ac.generate_msg(), {"on": False, "t": 26})
        self.hass.states.async_set(ac.entity_id, "off")
        self.assertEqual(ac.generate_msg(), {"on": False})

    async def test_climate_independent_changes_and_combined_control(self):
        ac = self.bind(
            "climate",
            "cool",
            temperature=23,
            hvac_modes=["cool", "heat"],
            min_temp=16,
            max_temp=32,
            fan_modes=["auto", "high"],
            fan_mode="auto",
            swing_mode="vertical",
            swing_modes=["vertical", "both"],
        )
        for msg, expected in (
            ({"t": 24}, ["set_temperature"]),
            ({"fan": 9}, ["set_fan_mode"]),
            ({"mode": 3}, ["set_hvac_mode"]),
            ({"l2r": 360}, ["set_swing_mode"]),
            (
                {"mode": 3, "t": 24, "fan": 9},
                ["set_hvac_mode", "set_temperature", "set_fan_mode"],
            ),
            ({"mode": 2, "t": 23, "fan": 0}, []),
        ):
            calls = await self.send(ac, msg)
            self.assertEqual([c[1] for c in calls], expected, msg)
        self.assertEqual(
            ac.generate_msg(),
            {"on": True, "mode": 2, "t": 23, "fan": 0, "l2r": 0, "u2d": 360},
        )
        self.hass.states.async_set(
            ac.entity_id, "heat", {"fan_mode": "other", "swing_mode": "other"}
        )
        self.assertEqual(ac.generate_msg(), {"on": True, "mode": 3})
        heater = self.bind("thermostat", "heat", temperature=20.5)
        self.assertEqual(heater.generate_msg(), {"on": True, "t": 20.5, "mode": 3})
        self.assertEqual((await self.send(heater, {"t": 21}))[0][1], "set_temperature")

    async def test_invalid_controls_do_not_execute_or_schedule_feedback(self):
        for device, invalid in (
            (
                self.bind("climate", min_temp=16, max_temp=32, hvac_modes=["cool"]),
                [
                    {"t": 10},
                    {"t": True},
                    {"on": True, "t": "nan"},
                    {"on": True, "mode": 3},
                    {"on": True, "t": 23, "fan": 6},
                    {"mode": 7},
                    {"l2r": -1},
                    {"t": float("inf")},
                ],
            ),
            (
                self.bind("switch"),
                [{"v": 2}, {"on": 1}, {"on": True, "action": "unknown"}],
            ),
            (self.bind("outlet"), [{"pause": True}]),
            (
                self.bind("light"),
                [{"bri": -1}, {"tv": 0}, {"r": 0}, {"r": 0, "g": 0, "b": 256}],
            ),
            (
                self.bind("fan", percentage_step=25),
                [{"v": 0}, {"on": True, "v": 5}, {"v": 2.2}],
            ),
            (
                self.bind("cover"),
                [{"pause": True}, {"on": True, "pause": True}, {"v": 101}],
            ),
            (
                self.bind("tv"),
                ["bad", {"action": "bad"}, {"action": "unknown", "on": True}],
            ),
            (self.bind("air_purifier", preset_modes=["auto"]), [{"mode": "unknown"}]),
            (
                self.bind("water_heater", operation_list=["eco"]),
                [{"t": False}, {"mode": "bad"}],
            ),
        ):
            for msg in [
                *invalid,
                {},
                None,
                [],
                "bad",
                {"on": "false"},
                {"other": 1},
                {"success": False},
            ]:
                for channel in (None, "property"):
                    self.assertFalse(
                        await self.send(device, msg, channel), (device.name, msg)
                    )
            self.assertFalse(await self.send(device, {"on": True}, "action"))
            self.assertFalse(
                await self.send(device, {"on": True}, flow="up", kind="state")
            )
            self.assertFalse(
                await self.send(
                    device, {"success": False}, flow="up", kind="result", opid="a"
                )
            )
        self.assertFalse(self.client._publish_tasks)

    async def test_cover_stop_position_and_legacy_open(self):
        cover = self.bind(
            "cover",
            "open",
            current_position=38,
            supported_features=CoverEntityFeature.STOP
            | CoverEntityFeature.SET_POSITION,
        )
        self.assertFalse(await self.send(cover, {"v": 38}))
        self.assertFalse(await self.send(cover, {"pause": True}, "property"))
        for msg, channel, service in (
            ({"pause": True}, "action", "stop_cover"),
            ({"pause": True}, None, "stop_cover"),
            ({"on": True, "v": 38}, None, "open_cover"),
            ({"on": False, "v": 38}, None, "close_cover"),
            ({"v": 50}, "property", "set_cover_position"),
        ):
            calls = await self.send(cover, msg, channel)
            self.assertEqual([c[1] for c in calls], [service])

    async def test_legacy_actions_and_new_actions_are_not_coalesced(self):
        tv = self.bind("tv")
        for msg, channel in (
            ("next", None),
            ({"action": "chup"}, "action"),
            ("next", "action"),
        ):
            self.assertEqual(
                (await self.send(tv, msg, channel))[0][1], "media_next_track"
            )
        self.assertFalse(await self.send(tv, {"action": "next"}, "property"))
        self.assertEqual((await self.send(tv, "volup", None))[0][1], "volume_up")
        scene = self.bind("scene")
        self.assertEqual(
            (await self.send(scene, {"on": True}, "action"))[0][1], "turn_on"
        )

    async def test_independent_properties_and_legacy_rgb(self):
        light = self.bind("light")
        for device, msg, service, params in (
            (self.bind("switch"), '{"on":false}', "turn_off", {}),
            (self.bind("outlet"), {"on": True}, "turn_on", {}),
            (light, {"bri": 50}, "turn_on", {"brightness_pct": 50}),
            (light, {"tv": 3500}, "turn_on", {"color_temp_kelvin": 3500}),
            (
                light,
                {"r": 1, "g": 2, "b": 3, "tv": 0},
                "turn_on",
                {"rgb_color": [1, 2, 3]},
            ),
            (
                self.bind("fan", percentage_step=25),
                {"v": 3},
                "set_percentage",
                {"percentage": 75},
            ),
            (
                self.bind("air_purifier", preset_modes=["eco"]),
                {"mode": "eco"},
                "set_preset_mode",
                {"preset_mode": "eco"},
            ),
            (
                self.bind("water_heater"),
                {"t": 50},
                "set_temperature",
                {"temperature": 50},
            ),
        ):
            calls = await self.send(device, msg, None)
            self.assertEqual(
                calls,
                [
                    (
                        device.entity_id.split(".")[0],
                        service,
                        {"entity_id": device.entity_id, **params},
                    )
                ],
            )

    async def test_sensors_are_read_only_and_unknown_is_not_off(self):
        for kind in ("sensor", "binary_sensor"):
            device = self.bind(kind, "unavailable", device_class="temperature")
            self.assertFalse(device.generate_msg())
            self.assertFalse(await self.send(device, {"on": True}))
            self.hass.states.async_set(device.entity_id, "unknown")
            self.assertFalse(device.generate_msg())
        self.assertFalse(self.client._publish_tasks)

    async def test_unsupported_adjustments_cannot_fall_back_to_power(self):
        for kind, attrs, msg in (
            ("light", {"supported_color_modes": ["onoff"]}, {"bri": 40}),
            ("light", {"supported_color_modes": ["brightness"]}, {"tv": 3000}),
            (
                "light",
                {"supported_color_modes": ["color_temp"]},
                {"r": 1, "g": 2, "b": 3},
            ),
            ("fan", {"percentage_step": 25}, {"v": 2}),
            ("fan", {}, {"l2r": 360}),
            ("climate", {}, {"t": 24}),
            ("climate", {"fan_modes": ["auto", "low"]}, {"fan": 1}),
            ("climate", {"preset_modes": ["eco"]}, {"mode": 7}),
            (
                "climate",
                {"swing_modes": ["off", "vertical"], "swing_mode": "off"},
                {"u2d": 360},
            ),
            ("water_heater", {}, {"t": 55}),
        ):
            device = self.bind(kind, supported_features=0, **attrs)
            self.assertFalse(await self.send(device, {"on": True, **msg}))
        self.assertFalse(
            await self.send(self.bind("tv", supported_features=0), "next", "action")
        )
        self.assertFalse(self.client._publish_tasks)

    async def test_fan_legacy_oscillation_and_actual_speed(self):
        device = self.bind(
            "fan",
            "on",
            percentage=75,
            percentage_step=25,
            oscillating=False,
            supported_features=FanEntityFeature.OSCILLATE | FanEntityFeature.SET_SPEED,
        )
        self.assertEqual(device.generate_msg(), {"on": True, "v": 3, "l2r": 0})
        calls = await self.send(device, {"l2r": 360}, None)
        self.assertEqual(
            calls,
            [
                (
                    "fan",
                    "oscillate",
                    {"entity_id": device.entity_id, "oscillating": True},
                )
            ],
        )
        self.hass.states.async_set(
            device.entity_id, "off", {"percentage": 0, "percentage_step": 25}
        )
        self.assertEqual(device.generate_msg(), {"on": False})

    async def test_local_ha_state_event_publishes_actual_v2_snapshot(self):
        ac = self.bind("climate", temperature=25)
        writer = Mock(
            is_closing=Mock(return_value=False),
            drain=AsyncMock(),
            wait_closed=AsyncMock(),
        )
        self.client._writer = writer
        self.client._remove_listener = self.hass.bus.async_listen(
            EVENT_STATE_CHANGED, self.client._state_listener
        )
        with patch.object(tcp, "STATE_PUBLISH_DELAY", 0.01):
            self.hass.states.async_set(
                ac.entity_id, "cool", {"temperature": 23, "fan_mode": "auto"}
            )
            await self.hass.async_block_till_done()
            await asyncio.gather(*self.client._publish_tasks.values())
        writer.write.assert_called_once()
        frame = json.loads(writer.write.call_args.args[0])
        self.assertEqual(frame["msg"], {"on": True, "mode": 2, "t": 23, "fan": 0})
        self.assertEqual(
            [frame[k] for k in ("flow", "channel", "kind", "mode")],
            ["up", "property", "state", 3],
        )
        self.assertFalse(self.calls)

    async def test_all_eleven_topic_suffixes_share_one_state_format(self):
        devices = [
            (self.bind("outlet", "on"), {"on": True}),
            (self.bind("light", "on", brightness=255), {"on": True, "bri": 100}),
            (
                self.bind("fan", "on", percentage=60, percentage_step=20),
                {"on": True, "v": 3},
            ),
            (self.bind("sensor", "20.5", device_class="temperature"), {"t": 20.5}),
            (self.bind("climate", "off", temperature="unknown"), {"on": False}),
            (self.bind("switch", "off"), {"on": False}),
            (self.bind("cover", "open", current_position=38), {"on": True, "v": 38}),
            (
                self.bind("thermostat", "heat", temperature=21),
                {"on": True, "mode": 3, "t": 21},
            ),
            (
                self.bind("water_heater", "off", current_temperature=40),
                {"on": False, "ct": 40},
            ),
            (
                self.bind("tv", "playing"),
                {"on": True, "play": "playing", "activity": "active"},
            ),
            (
                self.bind("air_purifier", "on", preset_mode="auto"),
                {"on": True},
            ),
        ]
        writer = Mock(
            is_closing=Mock(return_value=False),
            drain=AsyncMock(),
            wait_closed=AsyncMock(),
        )
        self.client._writer = writer
        await self.client._publish_all()
        writer.write.assert_called_once()
        frame = json.loads(writer.write.call_args.args[0])
        self.assertEqual(frame["kind"], "state")
        self.assertEqual(
            frame["items"], [{"topic": d.topic, "msg": msg} for d, msg in devices]
        )

    async def test_manual_fan_levels_exclude_auto_and_round_trip(self):
        modes = ["auto", "low", "medium", "high"]
        ac = self.bind("climate", "cool", fan_modes=modes, fan_mode="low")
        self.assertEqual(ac.generate_msg()["fan"], 1)
        for level, name in (
            (0, "auto"),
            (2, "medium"),
            (3, "high"),
            (4, "high"),
            (9, "high"),
        ):
            calls = await self.send(ac, {"fan": level})
            self.assertEqual([c[2]["fan_mode"] for c in calls], [name])
        ac.config = {"fan_speed_1_value": "high", "fan_speed_3_value": "low"}
        self.assertEqual(ac.generate_msg()["fan"], 3)
        self.assertEqual((await self.send(ac, {"fan": 1}))[0][2]["fan_mode"], "high")

    async def test_custom_auto_is_not_a_manual_speed_or_default_for_unknown_modes(self):
        ac = self.bind(
            "climate",
            "cool",
            fan_mode="quiet",
            fan_modes=["smart", "quiet", "boost"],
            swing_modes=["off", "vertical"],
        )
        ac.config = {"fan_speed_0_value": "smart"}
        self.assertEqual(ac.generate_msg()["fan"], 1)
        self.assertEqual((await self.send(ac, {"fan": 2}))[0][2]["fan_mode"], "boost")
        suggestions = {
            str(key): (key.description or {}).get("suggested_value")
            for key in ac.generate_details_schema()
        }
        self.assertEqual(suggestions["fan_speed_0_value"], "smart")
        self.assertEqual(suggestions["fan_speed_1_value"], "quiet")
        self.assertIsNone(suggestions["fan_speed_5_value"])
        self.assertIsNone(suggestions["swing_horizontal_value"])

    async def test_explicit_settings_survive_power_or_mode_transition(self):
        ac = self.bind(
            "climate", temperature=23, fan_mode="low", fan_modes=["low", "high"]
        )
        self.assertEqual([c[1] for c in await self.send(ac, {"on": True})], ["turn_on"])
        calls = await self.send(ac, {"on": True, "t": 23, "fan": 1})
        self.assertEqual(
            [c[1] for c in calls], ["turn_on", "set_temperature", "set_fan_mode"]
        )
        self.hass.states.async_set(ac.entity_id, "heat", {"temperature": 23})
        calls = await self.send(ac, {"mode": 2, "t": 23})
        self.assertEqual([c[1] for c in calls], ["set_hvac_mode", "set_temperature"])

    async def test_celsius_wire_when_ha_displays_fahrenheit(self):
        self.hass.config.units = US_CUSTOMARY_SYSTEM
        for kind in ("climate", "thermostat", "water_heater"):
            device = self.bind(kind, temperature=77, min_temp=60, max_temp=90)
            self.assertEqual(device.generate_msg()["t"], 25)
            calls = await self.send(device, {"t": 24})
            self.assertEqual([c[1] for c in calls], ["set_temperature"])
            self.assertAlmostEqual(calls[0][2]["temperature"], 75.2)
            self.assertFalse(await self.send(device, {"t": 77}))
            self.assertFalse(await self.send(device, {"t": 25}))

    async def test_fan_with_continuous_percentage_uses_five_levels(self):
        device = self.bind(
            "fan",
            "on",
            percentage=60,
            percentage_step=1,
            supported_features=FanEntityFeature.SET_SPEED,
        )
        self.assertEqual(device.generate_msg(), {"on": True, "v": 3})
        calls = await self.send(device, {"v": 4})
        self.assertEqual([c[2]["percentage"] for c in calls], [80])

    async def test_purifier_voice_speed_and_state(self):
        device = self.bind(
            "air_purifier",
            "on",
            percentage=45,
            supported_features=FanEntityFeature.SET_SPEED,
        )
        self.assertEqual(device.generate_msg(), {"on": True, "v": 3, "p": 45})
        for msg, target in (
            ({"v": 3, "p": 60}, 60),
            ({"v": 1}, 20),
            ({"p": 0, "v": 0}, 0),
            ({"p": 45.5}, 46),
        ):
            calls = await self.send(device, msg)
            self.assertEqual(
                calls,
                [
                    (
                        "fan",
                        "set_percentage",
                        {"entity_id": device.entity_id, "percentage": target},
                    )
                ],
            )
        for bad in (
            {"on": True, "p": 50, "v": 1},
            {"v": 6},
            {"p": 101},
            {"p": True},
            {"p": 20.15},
            {"p": 50, "mode": "eco"},
        ):
            self.assertFalse(await self.send(device, bad))
        device = self.bind("air_purifier", percentage=0, supported_features=0)
        self.assertEqual(device.generate_msg(), {"on": False, "v": 0, "p": 0})
        self.assertFalse(await self.send(device, {"on": True, "v": 3, "p": 60}))

    async def test_tv_native_action_sequence_is_validated_before_execution(self):
        tv = self.bind(
            "tv",
            "paused",
            supported_features=MediaPlayerEntityFeature.NEXT_TRACK
            | MediaPlayerEntityFeature.PREVIOUS_TRACK,
        )
        for msg, services in (
            ({"on": True, "actions": [{"next": True}]}, ["media_next_track"]),
            ({"next": True}, ["media_next_track"]),
            ({"prev": True}, ["media_previous_track"]),
            (
                {"actions": [{"prev": True}, {"next": True}, {"next": True}]},
                ["media_previous_track", "media_next_track", "media_next_track"],
            ),
        ):
            self.assertEqual(
                [c[1] for c in await self.send(tv, msg, "action")], services
            )
            self.assertFalse(await self.send(tv, msg, "property"))
        for bad in (
            {"on": True, "actions": [{"next": True}, {"install": "x"}]},
            {"next": False},
            {"prev": 1},
            {"next": True, "prev": True},
            {"actions": []},
            {"actions": [{"next": True}], "next": True},
        ):
            self.assertFalse(await self.send(tv, bad, "action"))
        self.assertFalse(await self.send(tv, {"next": True}, "action", flow="up"))

    async def test_tv_native_properties_and_report(self):
        feature = MediaPlayerEntityFeature
        tv = self.bind(
            "tv",
            "paused",
            volume_level=0,
            is_volume_muted=False,
            source="HDMI 1",
            source_list=["HDMI 1", "HDMI 2", "YouTube"],
            media_channel="2",
            supported_features=feature.VOLUME_SET
            | feature.VOLUME_MUTE
            | feature.PLAY
            | feature.SELECT_SOURCE
            | feature.PLAY_MEDIA,
        )
        state = tv.generate_msg()
        for k, v in {
            "on": True,
            "vol": 0,
            "mute": False,
            "play": "paused",
            "activity": "active",
            "ch": "2",
            "input": "hdmi_1",
        }.items():
            self.assertEqual(state[k], v)
        for msg, service, data in (
            ({"vol": 25}, "volume_set", {"volume_level": 0.25}),
            ({"mute": True}, "volume_mute", {"is_volume_muted": True}),
            ({"on": True, "play": "playing"}, "media_play", {}),
            ({"play": "PLAYING"}, "media_play", {}),
            ({"input": "hdmi_2"}, "select_source", {"source": "HDMI 2"}),
            ({"app": "youtube"}, "select_source", {"source": "YouTube"}),
            (
                {"ch": "4-3"},
                "play_media",
                {"media_content_type": "channel", "media_content_id": "4-3"},
            ),
        ):
            calls = await self.send(tv, msg)
            self.assertEqual(
                calls, [("media_player", service, {"entity_id": tv.entity_id, **data})]
            )
        for bad in (
            {"vol": 101},
            {"mute": 0},
            {"on": False, "play": "paused"},
            {"activity": "active"},
            {"play": "Playing"},
            {"input": "unknown"},
            {"app": "netflix"},
            {"ch": "bad"},
            {"vol": True},
        ):
            self.assertFalse(await self.send(tv, bad))
        self.hass.states.async_set(tv.entity_id, "idle", {"volume_level": 0.347})
        self.assertTrue(tv.generate_msg()["on"])
        self.assertEqual(tv.generate_msg()["vol"], 35)

    async def test_water_heater_target_measured_and_heating_are_independent(self):
        device = self.bind(
            "water_heater",
            "eco",
            temperature=55,
            current_temperature=48.5,
            heating=False,
            operation_mode="eco",
        )
        self.assertEqual(
            device.generate_msg(), {"on": True, "t": 55, "ct": 48.5, "heating": False}
        )
        calls = await self.send(device, {"on": False, "t": 50})
        self.assertEqual([c[1] for c in calls], ["set_temperature", "turn_off"])
        for prop in (
            {"t": 50.25},
            {"t": 101},
            {"t": "55"},
            {"ct": 50},
            {"heating": True},
            {"mode": "eco"},
        ):
            self.assertFalse(await self.send(device, {"on": True, **prop}))
        self.hass.states.async_set(
            device.entity_id,
            "off",
            {"temperature": 0, "current_temperature": None, "heating": "false"},
        )
        self.assertEqual(device.generate_msg(), {"on": False, "t": 0})

    async def test_combination_does_not_adjust_water_when_power_is_unsupported(self):
        from homeassistant.components.water_heater import WaterHeaterEntityFeature

        device = self.bind(
            "water_heater",
            "eco",
            temperature=55,
            supported_features=WaterHeaterEntityFeature.TARGET_TEMPERATURE,
        )
        self.assertFalse(await self.send(device, {"on": False, "t": 50}))
        self.assertFalse(self.client._publish_tasks)

    async def test_failed_water_target_does_not_cancel_off(self):
        device = self.bind("water_heater", "eco", temperature=55)

        async def fail(call):
            raise ValueError("invalid temperature")

        self.hass.services.async_register("water_heater", "set_temperature", fail)
        with self.assertLogs("custom_components.bemfa_cloud.sync", level="WARNING"):
            calls = await self.send(device, {"on": False, "t": 45})
        self.assertEqual([c[1] for c in calls], ["turn_off"])

    async def test_purifier_reports_known_measurements_including_zero(self):
        device = self.bind(
            "air_purifier",
            "off",
            percentage=60,
            aq="fair",
            filter="dirty",
            life=0,
            life_state="invalid",
        )
        self.assertEqual(
            device.generate_msg(),
            {"on": False, "v": 3, "p": 60, "aq": "fair", "filter": "dirty", "life": 0},
        )
        for field in (
            {"mode": "auto"},
            {"life": 90},
            {"aq": "good"},
            {"filter": "clean"},
            {"life_state": "new"},
        ):
            self.assertFalse(await self.send(device, {"on": True, **field}))

    async def test_tv_power_targets_action_order_and_failure(self):
        tv = self.bind("tv", "standby")
        self.assertEqual(tv.generate_msg(), {"on": False, "activity": "standby"})
        calls = await self.send(
            tv,
            {"on": True, "vol": 15, "actions": [{"prev": True}, {"next": True}]},
            "action",
        )
        self.assertEqual(
            [c[1] for c in calls],
            ["turn_on", "volume_set", "media_previous_track", "media_next_track"],
        )
        self.assertFalse(
            await self.send(tv, {"on": False, "actions": [{"next": True}]}, "action")
        )
        self.hass.states.async_set(
            tv.entity_id, "playing", {"source": "YouTube", "volume_level": 0.5}
        )
        self.assertFalse(
            await self.send(
                tv, {"on": True, "vol": 50, "play": "playing", "app": "youtube"}
            )
        )
        self.assertFalse(
            await self.send(
                tv,
                {"on": True, "vol": 12, "actions": [{"search": "youtube"}]},
                "action",
            )
        )

        async def fail(call):
            raise ValueError("no next track")

        self.hass.services.async_register("media_player", "media_next_track", fail)
        with self.assertLogs("custom_components.bemfa_cloud.sync", level="WARNING"):
            calls = await self.send(
                tv,
                {"on": True, "vol": 15, "actions": [{"next": True}, {"prev": True}]},
                "action",
            )
        self.assertEqual([c[1] for c in calls], ["volume_set"])
        self.assertNotIn("actions", tv.generate_msg())

    async def test_tv_unsupported_later_action_prevents_any_calls(self):
        tv = self.bind(
            "tv",
            "playing",
            supported_features=MediaPlayerEntityFeature.VOLUME_SET
            | MediaPlayerEntityFeature.NEXT_TRACK,
        )
        self.assertFalse(
            await self.send(
                tv,
                {"on": True, "vol": 60, "actions": [{"next": True}, {"prev": True}]},
                "action",
            )
        )
        self.assertFalse(self.client._publish_tasks)

    async def test_color_snapshot_follows_active_mode_and_kelvin_range(self):
        light = self.bind(
            "light",
            "on",
            color_mode="rgb",
            brightness=0,
            color_temp_kelvin=3000,
            rgb_color=(0, 255, 100),
        )
        self.assertEqual(
            light.generate_msg(),
            {"on": True, "bri": 0, "tv": 0, "r": 0, "g": 255, "b": 100},
        )
        self.hass.states.async_set(
            light.entity_id,
            "on",
            {
                "color_mode": "color_temp",
                "color_temp_kelvin": 3500,
                "rgb_color": (0, 255, 100),
            },
        )
        self.assertEqual(light.generate_msg(), {"on": True, "tv": 3500})
        for invalid in (1999, 9001):
            self.assertFalse(await self.send(light, {"on": True, "tv": invalid}))
        self.hass.states.async_set(
            light.entity_id,
            "on",
            {
                "color_mode": "color_temp",
                "color_temp_kelvin": 1500,
                "rgb_color": (0, 255, 100),
            },
        )
        self.assertEqual(light.generate_msg(), {"on": True})

    async def test_closed_cover_ignores_stale_position(self):
        cover = self.bind("cover", "closed", current_position=99)
        self.assertEqual(cover.generate_msg(), {"on": False, "v": 0})
        self.hass.states.async_set(cover.entity_id, "closed")
        self.assertEqual(cover.generate_msg(), {"on": False})
        self.hass.states.async_set(cover.entity_id, "open", {"current_position": 35})
        self.assertFalse(await self.send(cover, {"on": True, "v": 35}))
        self.assertEqual(
            [c[1] for c in await self.send(cover, {"on": True, "v": 35}, None)],
            ["open_cover"],
        )

    async def test_sensor_values_are_valid_measurements(self):
        for kind, value, unit, expected in (
            ("temperature", "32", "°F", {"t": 0}),
            ("temperature", "-1.5", "°C", {"t": -1.5}),
            ("temperature", "80", "invalid", {}),
            ("temperature", "NaN", "°C", {}),
            ("humidity", "invalid", "%", {}),
            ("humidity", "101", "%", {}),
            ("humidity", "0", "%", {"h": 0}),
        ):
            sensor = self.bind(
                "sensor", value, device_class=kind, unit_of_measurement=unit
            )
            self.assertEqual(sensor.generate_msg(), expected)


class ClimateServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_issue_40_reports_actual_restored_temperature_over_tcp(self):
        """Use HA's climate component, including its own service validation."""
        operations = []

        class TestAirConditioner(climate.ClimateEntity):
            _attr_name = "Test AC"
            _attr_temperature_unit = UnitOfTemperature.CELSIUS
            _attr_hvac_mode = climate.HVACMode.OFF
            _attr_hvac_modes = (climate.HVACMode.OFF, climate.HVACMode.COOL)
            # Keep tenths when HA exposes the Celsius device in °F.
            _attr_precision = 0.1
            _attr_target_temperature = 26
            _attr_supported_features = (
                climate.ClimateEntityFeature.TURN_ON
                | climate.ClimateEntityFeature.TARGET_TEMPERATURE
            )
            _attr_should_poll = False

            async def async_turn_on(self):
                operations.append("turn_on")
                self._attr_hvac_mode = climate.HVACMode.COOL
                self._attr_target_temperature = 23
                self.async_write_ha_state()

            async def async_set_temperature(self, **kwargs):
                operations.append("set_temperature")
                self._attr_target_temperature = kwargs["temperature"]
                self.async_write_ha_state()

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        hass = HomeAssistant(directory.name)
        hass.config_entries = ConfigEntries(hass, {})
        loader.async_setup(hass)
        await device_registry.async_get(hass).async_load()
        await entity_registry.async_get(hass).async_load()
        hass.config.units = US_CUSTOMARY_SYSTEM
        await climate.async_setup(hass, {})
        entity = TestAirConditioner()
        await hass.data[climate.DATA_COMPONENT].async_add_entities([entity])
        self.addAsyncCleanup(entity.async_remove)
        device = SYNC_TYPES["climate"](hass, entity.entity_id, "Test")
        client = tcp.BemfaCloudTcp(hass, "offline")
        client._stopped.clear()
        self.addAsyncCleanup(client.async_stop)
        writer = Mock(
            is_closing=Mock(return_value=False),
            drain=AsyncMock(),
            wait_closed=AsyncMock(),
        )
        client._writer = writer
        await client.async_add_sync(device)
        client._remove_listener = hass.bus.async_listen(
            EVENT_STATE_CHANGED, client._state_listener
        )

        def verify_report(expected):
            frame = json.loads(writer.write.call_args.args[0])
            self.assertEqual(frame["topics"], [device.topic])
            self.assertEqual(
                [frame[key] for key in ("flow", "channel", "kind", "mode")],
                ["up", "property", "state", 3],
            )
            self.assertEqual(frame["msg"], expected)
            client._handle_payload({"cmd": 2, "opid": frame["opid"], "res": 1})
            writer.reset_mock()

        verify_report({"on": False, "t": 26})
        with (
            patch.object(tcp, "STATE_PUBLISH_DELAY", 0.01),
            patch.object(tcp, "CONTROL_FEEDBACK_DELAY", 0.01),
        ):
            for msg, expected, calls in (
                ({"on": True}, 23, ["turn_on"]),
                ({"t": 24}, 24, ["turn_on", "set_temperature"]),
            ):
                client._handle_payload(
                    {
                        "cmd": 2,
                        "uid": "offline",
                        "topics": [device.topic],
                        "flow": "down",
                        "channel": "property",
                        "msg": msg,
                    }
                )
                await hass.async_block_till_done()
                await asyncio.gather(*client._publish_tasks.values())
                self.assertEqual(operations, calls)
                writer.write.assert_called_once()
                verify_report({"on": True, "mode": 2, "t": expected})
