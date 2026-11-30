"""PowerPulse wallbox telemetry on the PowerOcean's 209 command family (#245).

Both payloads below are real frames from a reporter's charging session on
2026-08-12, taken straight out of his diagnostics download. The serial was
already masked in the export, so nothing here identifies his hardware.

The session is what makes these two frames worth keeping: the first still
describes the *previous* charge, the second sits in the middle of the live one.
A parser that quietly reported lifetime totals would pass a synthetic test and
fail on exactly this pair.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from ecoflow_energy.ecoflow.const import DEVICE_TYPE_POWEROCEAN
from ecoflow_energy.ecoflow.parsers.powerocean_proto import (
    EV_TASK_LIST_KEY,
    ev_task_write_refusal,
    remap_ev_charging_keys,
    remap_ev_timer_task_keys,
)
from ecoflow_energy.ecoflow.proto.runtime import (
    decode_proto_runtime_headers,
)

# 17:37:58 UTC - no session running, the frame still carries the charge that
# ended on 11.08. The vehicle id reads "-1", the placeholder for "no car".
FRAME_IDLE = bytes.fromhex(
    "0a1058585858585858585858585858585858150000000018ff012001280030023a0800000000"
    "0000000045000000004d00b29846500258a8940160036a022d3172022d317d59e27a6a850181"
    "2c7b6a880100900102f00100f801a001800200880200900203980202"
)

# 17:50:24 UTC - charging three-phase, twelve minutes into the session. This
# one is the complete MQTT frame including its envelope, so it exercises the
# header decode and the command routing as well as the field mapping.
FRAME_CHARGING = bytes.fromhex(
    "0a8d010a600a10585858585858585858585858585858582001280130033a0800000000000000"
    "0045009075454d0080e043500258d00560026a0358585872035858587d82af7c6a850152b27c"
    "6a880101900105f00100f8013c800200880200900203980202106018202001 40d10148085060"
    "580178d101800103880101c20110585858585858585858585858585858580a00".replace(" ", "")
)


def _from_frame(frame: bytes) -> dict:
    """Run a complete MQTT frame through the real decode path."""
    results = decode_proto_runtime_headers(frame, device_type=DEVICE_TYPE_POWEROCEAN)
    mapped = [r.mapped for r in results if r.mapped.get("_is_ev_charging_param")]
    assert mapped, "the 209/8 header was not routed"
    raw = {k: v for k, v in mapped[0].items() if not k.startswith("_")}
    return remap_ev_charging_keys(raw)


def _from_payload(payload: bytes) -> dict:
    """Same mapping for a bare 209/8 payload lifted out of a bundle."""
    from ecoflow_energy.ecoflow.proto import ecocharge_pb2 as pb2
    from google.protobuf.json_format import MessageToDict

    msg = pb2.EVChargingParamReport()
    msg.ParseFromString(payload)
    return remap_ev_charging_keys(MessageToDict(msg, preserving_proto_field_name=True))


class TestChargingFrame:
    def test_power_energy_and_duration(self) -> None:
        result = _from_frame(FRAME_CHARGING)

        assert result["ev_charge_power_w"] == pytest.approx(3929.0, abs=1.0)
        assert result["ev_session_energy_wh"] == pytest.approx(449.0, abs=1.0)
        assert result["ev_session_duration_s"] == 720.0

    def test_energy_over_duration_matches_the_reported_power(self) -> None:
        """The check that decided the unit of every one of these three.

        Between the two frames the previous session's numbers are useless, so
        this uses the live one against itself: 449 Wh in 720 s is an average
        power in the same band as the 3929 W being reported, and would be off
        by a factor of 1000 if the energy were kWh or the duration minutes.
        """
        result = _from_frame(FRAME_CHARGING)

        average_w = (
            result["ev_session_energy_wh"] * 3600 / result["ev_session_duration_s"]
        )

        # The average sits below the instantaneous reading because the session
        # started single-phase at about 1200 W and stepped up later.
        assert 1200 < average_w < result["ev_charge_power_w"]

    def test_status_and_vehicle(self) -> None:
        result = _from_frame(FRAME_CHARGING)

        assert result["ev_charge_status"] == "charging"
        assert result["ev_vehicle_id"] == "XXX"


class TestIdleFrame:
    def test_previous_session_is_reported_not_a_lifetime_total(self) -> None:
        """19545 Wh over 18984 s is the 11.08. charge, not a meter reading.

        If a later change ever points these keys at a total_increasing sensor,
        this is the frame that shows why that is wrong: the very next session
        resets all of it to zero.
        """
        result = _from_payload(FRAME_IDLE)

        assert result["ev_session_energy_wh"] == pytest.approx(19545.0, abs=1.0)
        assert result["ev_session_duration_s"] == 18984.0
        assert result["ev_charge_power_w"] == 0.0

    def test_no_vehicle_is_reported_as_absent(self) -> None:
        """The charger sends "-1" rather than omitting the field. Passing that
        through would put a literal -1 in front of the user."""
        result = _from_payload(FRAME_IDLE)

        assert result["ev_vehicle_id"] is None

    def test_status_is_preparing(self) -> None:
        result = _from_payload(FRAME_IDLE)

        assert result["ev_charge_status"] == "preparing"


class TestRegistry:
    def test_the_command_tuple_is_routed(self) -> None:
        """Without the registry entry the frame decodes to nothing at all,
        which is what the integration did with it before PLAN-079."""
        from ecoflow_energy.ecoflow.proto.runtime import (
            _build_cmd_registry,
        )

        registry = _build_cmd_registry()

        assert (209, 8) in registry[DEVICE_TYPE_POWEROCEAN]
        assert registry[DEVICE_TYPE_POWEROCEAN][(209, 8)].flags == {
            "_is_ev_charging_param": True
        }

    def test_unknown_status_value_is_dropped_not_passed_through(self) -> None:
        """An enum sensor raises on any value outside its options list, so a
        firmware adding a state must cost the reading, not the entity."""
        result = remap_ev_charging_keys({"charging_status": "EV_CHG_STS_FUTURE"})

        assert "ev_charge_status" not in result


def test_a_bundled_frame_still_reaches_the_mapping() -> None:
    """The idle payload arrived inside a get-reply bundle rather than on its
    own, which is the path the coupled and uncoupled captures both use."""
    assert _from_payload(FRAME_IDLE)


# --- Charging schedule on 209/2 (#731) --------------------------------------
#
# Real frames from the reporter diagnostics on #731 (PowerOcean Plus with a
# PowerPulse 1), recorded while the one schedule task was edited in the app.
# The serial was already masked in the download.

_SCHEDULE_FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "powerpulse"
    / "r372_timer_task_731_20261112.json"
)


def _schedule_frame(label: str) -> bytes:
    frames = json.loads(_SCHEDULE_FIXTURE.read_text())["frames"]
    return bytes.fromhex(next(f["hex"] for f in frames if f["label"] == label))


def _schedule_from_frame(frame: bytes) -> dict:
    results = decode_proto_runtime_headers(frame, device_type=DEVICE_TYPE_POWEROCEAN)
    mapped = [r.mapped for r in results if r.mapped.get("_is_ev_timer_task")]
    assert mapped, "the 209/2 header was not routed"
    raw = {k: v for k, v in mapped[0].items() if not k.startswith("_")}
    return _public(remap_ev_timer_task_keys(raw))


def _public(remapped: dict) -> dict:
    """The keys the list sensor publishes; the private 209/2 keys (#789) aside."""
    return {k: v for k, v in remapped.items() if not k.startswith("_")}


def _task(current_a: int, window: str, repeat: str, weekdays: list[str]) -> dict:
    return {
        "task": 1,
        "enabled": True,
        "current_a": current_a,
        "window": window,
        "repeat": repeat,
        "weekdays": weekdays,
    }


class TestChargingSchedule:
    @pytest.mark.parametrize(
        ("label", "expected"),
        [
            # 21:23:12 UTC: 16 A, 23:30 to midnight, every day.
            ("daily_16a_2330_2400", _task(16, "23:30-24:00", "daily", [])),
            # 21:25:50 UTC: current and start changed; a 96/8 rides along.
            ("daily_10a_2300_2400_with_96_8", _task(10, "23:00-24:00", "daily", [])),
            # 21:27:56 UTC: weekly, Monday and Thursday (time_param 9).
            ("weekly_mon_thu", _task(10, "23:00-24:00", "weekly", ["mon", "thu"])),
            # 21:30:09 UTC: back to daily, the weekday mask drops to 0.
            ("daily_again", _task(10, "23:00-24:00", "daily", [])),
            # 21:04:19 UTC: the get-all reply, before any edit (6 A).
            ("get_all_reply_with_209_2", _task(6, "23:30-24:00", "daily", [])),
        ],
    )
    def test_each_recorded_push_maps_to_the_app_setting(
        self, label: str, expected: dict
    ) -> None:
        result = _schedule_from_frame(_schedule_frame(label))

        assert result == {EV_TASK_LIST_KEY: [expected]}

    def test_the_command_tuple_is_routed_for_the_powerocean_only(self) -> None:
        from ecoflow_energy.ecoflow.proto.runtime import _build_cmd_registry

        registry = _build_cmd_registry()

        assert registry[DEVICE_TYPE_POWEROCEAN][(209, 2)].flags == {
            "_is_ev_timer_task": True
        }
        others = [
            device_type
            for device_type, table in registry.items()
            if device_type != DEVICE_TYPE_POWEROCEAN and (209, 2) in table
        ]
        assert others == []

    def test_a_report_with_the_wallbox_and_no_task_is_an_empty_schedule(
        self,
    ) -> None:
        assert _public(remap_ev_timer_task_keys({"ev_sn": "X" * 16})) == {
            EV_TASK_LIST_KEY: []
        }

    def test_a_report_with_nothing_in_it_yields_nothing(self) -> None:
        assert remap_ev_timer_task_keys({}) == {}

    @pytest.mark.parametrize(
        ("task", "repeat", "weekdays"),
        [
            # A kind nobody has recorded (the low nibble 4 may be "once") is
            # published as None, never guessed.
            ({"time_mode": 4, "time_param": 9}, None, []),
            # Only the low nibble names the kind: a time zone in the high nibble
            # leaves a daily task daily, and a weekday mask on a daily task is
            # ignored.
            ({"time_mode": 0x31, "time_param": 9}, "daily", []),
            # Wrong types do not raise and give no repeat and no weekdays.
            ({"time_mode": "66", "time_param": "9"}, None, []),
            ({"time_mode": 66, "time_param": None}, "weekly", []),
        ],
    )
    def test_repeat_and_weekdays_follow_the_kind_only(
        self, task: dict, repeat: str | None, weekdays: list[str]
    ) -> None:
        result = remap_ev_timer_task_keys(
            {"ev_time_task_cfg": [{"task_index": 1, **task}]}
        )

        entry = result[EV_TASK_LIST_KEY][0]
        assert entry["repeat"] == repeat
        assert entry["weekdays"] == weekdays

    def test_absent_current_and_window_stay_none_not_zero(self) -> None:
        result = remap_ev_timer_task_keys(
            {"ev_time_task_cfg": [{"task_index": 2, "time_mode": 66, "time_param": 0}]}
        )

        assert _public(result) == {
            EV_TASK_LIST_KEY: [
                {
                    "task": 2,
                    "enabled": False,
                    "current_a": None,
                    "window": None,
                    "repeat": "weekly",
                    "weekdays": [],
                }
            ]
        }


def _task_list(*tasks: dict) -> dict:
    """The store keys a 209/2 report with `tasks` leaves behind (#789)."""
    return remap_ev_timer_task_keys(
        {"ev_sn": "X" * 16, "ev_time_task_cfg": list(tasks)}
    )


OWNER = "X" * 16


def test_a_list_of_another_wallbox_is_missing() -> None:
    """Mutation probe: dropping the owner comparison sends the write."""
    data = _task_list({"task_index": 2, "type": 1})
    assert ev_task_write_refusal(data, 2, True, OWNER) is None
    assert ev_task_write_refusal(data, 2, True, "AC31" + "1" * 12) == "missing"


class TestTaskWriteRefusal:
    """`ev_task_write_refusal`: which schedule switch writes are never sent
    (#789), decided on the keys the parser itself stores."""

    def test_no_list_yet_is_missing(self) -> None:
        assert ev_task_write_refusal({}, 2, True, OWNER) == "missing"

    def test_task_not_in_the_last_list_is_missing(self) -> None:
        data = _task_list({"task_index": 1, "type": 1})

        assert ev_task_write_refusal(data, 2, True, OWNER) == "missing"

    @pytest.mark.parametrize("task_type", [2, 0, None])
    def test_a_task_that_is_not_type_1_is_refused(self, task_type: int | None) -> None:
        """Only type 1 is on record; type 2, a zero and an absent type are
        refused in both directions."""
        task = {"task_index": 2, "is_enable": True}
        if task_type is not None:
            task["type"] = task_type
        data = _task_list(task)

        assert ev_task_write_refusal(data, 2, False, OWNER) == "missing"
        assert ev_task_write_refusal(data, 2, True, OWNER) == "missing"

    @pytest.mark.parametrize("enabled", [True, False])
    def test_the_reported_state_sends_nothing(self, enabled: bool) -> None:
        data = _task_list({"task_index": 2, "type": 1, "is_enable": enabled})

        assert ev_task_write_refusal(data, 2, enabled, OWNER) == "unchanged"

    @pytest.mark.parametrize("enabled", [True, False])
    def test_the_other_state_is_sent(self, enabled: bool) -> None:
        data = _task_list(
            {"task_index": 1, "type": 2, "is_enable": not enabled},
            {"task_index": 2, "type": 1, "is_enable": enabled},
        )

        assert ev_task_write_refusal(data, 2, not enabled, OWNER) is None
