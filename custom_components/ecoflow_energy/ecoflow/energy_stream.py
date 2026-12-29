"""EcoFlow Protobuf encoder for EnergyStreamSwitch activation.

Builds the binary payload that activates / deactivates the energy_stream_report
on EcoFlow devices.  Must be sent after every MQTT connect and periodically
every 15-25 s to keep the stream alive.

Based on the public EcoFlow Portal JavaScript bundle.
"""

import time
from collections.abc import Sequence
from typing import Literal, NamedTuple

from .const import (
    POWERPULSE2_DISPLAY_BLOCK_LENGTHS,
    POWERPULSE2_DISPLAY_KEYS,
    powerpulse2_display_value_valid,
)
from .parsers.powerocean_proto import _MINUTES_PER_DAY, SCHEDULE_MAX_INDEX
from .parsers.stream_proto import _iter_fields, _varint_value
from .proto_encoding import (
    encode_field_bytes,
    encode_field_fixed32,
    encode_field_varint,
    encode_varint,
)


def build_energy_stream_activate_payload(seq: int = 0) -> bytes:
    """Build the portal-exact Send_Header_Msg protobuf payload.

    Activates energy_stream_report on the EcoFlow device.
    Must be repeated every 10-25 s.

    Args:
        seq: Sequence number for the protobuf header.  Default 0 generates
             a value from the current timestamp.

    Returns:
        33-byte protobuf payload.
    """
    if seq == 0:
        seq = int(time.time() * 1000) & 0x7FFFFFFF

    # EnergyStreamSwitch: field 1 = true (emsOpenEnergyStream)
    switch_bytes = encode_field_varint(1, 1)

    # Header - portal-exact field order:
    header = bytearray()
    header.extend(encode_field_bytes(1, switch_bytes))  # pdata as field 1 (nested)
    header.extend(encode_field_varint(2, 32))  # src = 32 (Client/App)
    header.extend(encode_field_varint(3, 96))  # dest = 96 (EMS)
    header.extend(encode_field_varint(4, 1))  # dSrc = 1
    header.extend(encode_field_varint(5, 1))  # dDest = 1
    header.extend(encode_field_varint(8, 96))  # cmdFunc = 96 (EMS)
    header.extend(encode_field_varint(9, 97))  # cmdId = 97 (EnergyStreamSwitch)
    header.extend(encode_field_varint(10, len(switch_bytes)))  # dataLen
    header.extend(encode_field_varint(11, 1))  # needAck = 1
    header.extend(encode_field_varint(14, seq))  # seq (timestamp)
    header.extend(encode_field_varint(16, 3))  # version = 3
    header.extend(encode_field_varint(17, 1))  # payloadVer = 1

    # Send_Header_Msg: field 1 = Header (length-delimited)
    return encode_field_bytes(1, bytes(header))


def build_powerocean_soc_set_payload(
    backup_reserve_pct: int,
    solar_surplus_pct: int,
    seq: int = 0,
    device_sn: str = "",
    surplus_field: str = "both",
) -> bytes:
    """Build SysBatChgDsgSet (cmd_id=112) replicating the EcoFlow app frame.

    Field mapping (verified against live cloud quota + device echo):

        field 1 = max_charge_soc       (sys_bat_chg_up_limit, always 100)
        field 2 = backup_reserve_pct   (sys_bat_dsg_down_limit, "Backup-Reserve" slider)
        field 3 = solar_surplus_pct    (sys_bat_backup_ratio, EMS internal state)
        field 4 = solar_surplus_pct    (dev_soc / socDev, App-UI state)

    Field 3 and field 4 are two separate views of the same logical slider.
    The device's EMS controller reads field 3 (sys_bat_backup_ratio) and
    publishes it via JTS1EmsChangeReport. The EcoFlow app reads field 4
    (dev_soc / socDev) from the cloud quota cache. Writing only one of
    them desynchronizes app and device:

        only field 3 -> EMS controls correctly, but the app shows the
            previous value because socDev is never updated.
        only field 4 -> the cloud cache reflects the new value, but the
            EMS keeps running with the old threshold.

    Setting both keeps app, cloud quota, and EMS aligned.

    The PowerOcean Plus (`R371` to `R374`) is the exception: it does not
    report the counterpart of field 3 (`ems_backup_ratio_pct`), and the app
    writes on the one unit recorded, an R372, carry fields 1, 2 and 4 only
    (12 of 12 in the #631 downloads; the siblings are not recorded). The
    coordinator therefore writes that family with `surplus_field="field4"`
    (`powerocean_soc_surplus_field`).

    Args:
        surplus_field: "both" (default) writes field 3 + field 4, which is what
            every PowerOcean outside the Plus family gets. "field4" writes
            fields 1, 2 and 4, the app's own frame on a PowerOcean Plus.
            "field3" exists only as a diagnostic shortcut for probe scripts.
    """
    if not 0 <= backup_reserve_pct <= 100:
        raise ValueError(f"backup_reserve_pct must be 0..100, got {backup_reserve_pct}")
    if not 0 <= solar_surplus_pct <= 100:
        raise ValueError(f"solar_surplus_pct must be 0..100, got {solar_surplus_pct}")
    if backup_reserve_pct > solar_surplus_pct:
        raise ValueError(
            f"backup_reserve_pct ({backup_reserve_pct}) must be <= "
            f"solar_surplus_pct ({solar_surplus_pct})"
        )
    if surplus_field not in ("field3", "field4", "both"):
        raise ValueError(
            f"surplus_field must be field3|field4|both, got {surplus_field!r}"
        )

    pdata = encode_field_varint(1, 100) + encode_field_varint(2, backup_reserve_pct)
    if surplus_field in ("field3", "both"):
        pdata += encode_field_varint(3, solar_surplus_pct)
    if surplus_field in ("field4", "both"):
        pdata += encode_field_varint(4, solar_surplus_pct)
    return _build_powerocean_set_envelope(
        pdata, cmd_id=112, seq=seq, device_sn=device_sn
    )


def build_soc_limit_set_payload(
    max_charge_soc: int,
    min_discharge_soc: int,
    seq: int = 0,
) -> bytes:
    """Build SysBatChgDsgSet protobuf payload for PowerOcean SoC limits.

    Sets battery charge upper limit and discharge lower limit via the WSS
    Protobuf protocol (Enhanced Mode only).  Same header pattern as
    EnergyStreamSwitch but with cmd_id=112.

    Only fields 1+2 are sent.  The proto definition (SysBatChgDsgSet) defines
    4 fields but live testing shows the device rejects charge limit changes
    when fields 3+4 are included.  Sending only 2 fields matches the
    original working implementation (v1.6.0).

    Note: Only min_discharge_soc (field 2) is confirmed working via live
    testing.  max_charge_soc (field 1) is sent as pass-through for protocol
    completeness, but the device does not reliably accept charge limit
    changes through this command.

    Args:
        max_charge_soc: Max charge SoC (50-100).  Sent as pass-through;
            not reliably accepted by the device.
        min_discharge_soc: Min discharge SoC (0-30).  Confirmed working
            via live testing.
        seq: Sequence number.  Default 0 generates from timestamp.

    Returns:
        Binary protobuf payload (Send_Header_Msg).
    """
    if seq == 0:
        seq = int(time.time() * 1000) & 0x7FFFFFFF

    # SysBatChgDsgSet: field 1 = sys_bat_chg_up_limit, field 2 = sys_bat_dsg_down_limit
    # Only 2 fields - firmware does not reliably accept the payload with 4 fields.
    payload_bytes = encode_field_varint(1, max_charge_soc) + encode_field_varint(
        2, min_discharge_soc
    )

    # Header - portal-exact field order (same as EnergyStreamSwitch, cmd_id=112):
    header = bytearray()
    header.extend(encode_field_bytes(1, payload_bytes))  # pdata
    header.extend(encode_field_varint(2, 32))  # src = 32 (Client/App)
    header.extend(encode_field_varint(3, 96))  # dest = 96 (EMS)
    header.extend(encode_field_varint(4, 1))  # dSrc = 1
    header.extend(encode_field_varint(5, 1))  # dDest = 1
    header.extend(encode_field_varint(8, 96))  # cmdFunc = 96 (EMS)
    header.extend(encode_field_varint(9, 112))  # cmdId = 112 (SysBatChgDsgSet)
    header.extend(encode_field_varint(10, len(payload_bytes)))  # dataLen
    header.extend(encode_field_varint(11, 1))  # needAck = 1
    header.extend(encode_field_varint(14, seq))  # seq (timestamp)
    header.extend(encode_field_varint(16, 3))  # version = 3
    header.extend(encode_field_varint(17, 1))  # payloadVer = 1

    # Send_Header_Msg: field 1 = Header (length-delimited)
    return encode_field_bytes(1, bytes(header))


def build_powerocean_led_brightness_payload(
    brightness_pct: int, seq: int = 0, device_sn: str = ""
) -> bytes:
    """Build the PowerOcean LED brightness write (cmd_func 96, cmd_id 119).

    Replays the app frame quoted in Discussion #638: payload field 1 = 1 (the
    only value the app sent) and field 2 = the level in percent, so 40 is
    `08 01 10 28`. The header is the captured one, not the 96/112 default:
    no check_type, product_id 1, version 19, from "android". The app offers
    10 to 100; nothing outside that range was written.
    """
    if (
        isinstance(brightness_pct, bool)
        or not isinstance(brightness_pct, int)
        or not 10 <= brightness_pct <= 100
    ):
        raise ValueError(
            f"brightness_pct must be an int 10..100, got {brightness_pct!r}"
        )
    pdata = encode_field_varint(1, 1) + encode_field_varint(2, brightness_pct)
    return _build_powerocean_set_envelope(
        pdata,
        cmd_id=119,
        seq=seq,
        device_sn=device_sn,
        check_type=None,
        product_id=1,
        version=19,
        source="android",
    )


def _build_powerocean_set_envelope(
    pdata: bytes,
    cmd_id: int,
    seq: int = 0,
    device_sn: str = "",
    *,
    check_type: int | None = 3,
    product_id: int | None = None,
    version: int = 3,
    source: str = "ios",
    cmd_func: int = 96,
    dest: int = 96,
) -> bytes:
    """Build the PowerOcean SET envelope around a pre-encoded inner pdata.

    Common header for all `cmd_func=96` SET commands. Replicates the byte
    layout the official EcoFlow Android/iOS app uses on
    `/app/{userId}/{sn}/thing/property/set`.

    Sniffed app-frame fields (verified 2026-05-06 against live app traffic):
      1  pdata (length-delimited)
      2  src = 32
      3  dest = 96
      4  d_src = 1
      5  d_dest = 1
      7  check_type = 3                  (NEW: app sends this)
      8  cmd_func = 96
      9  cmd_id
      10 data_len
      11 need_ack = 1
      14 seq
      16 version = 3
      17 payload_ver = 1
      23 from = "ios"                    (NEW: client identifier)
      25 device_sn = SN                  (NEW: target device)

    The earlier short envelope (without 7/23/25) worked for some commands
    but not for SoC-limit changes. The full envelope replicates the app
    payload byte-for-byte and is accepted reliably.

    Args:
        pdata: Pre-encoded inner protobuf payload bytes.
        cmd_id: Command ID (98, 99, 112, 115, ...).
        seq: Sequence number. Default 0 generates from timestamp.
        device_sn: Device serial number. If empty, the SN field is omitted
            (same as the older short envelope).
        check_type: Field 7. None omits it. The app does not send it on every
            command: the scheduled-task frames carry no field 7 at all.
        product_id: Field 15. None omits it, which is what the SoC and feed
            commands were captured doing. The scheduled-task frames carry 1.
        version: Field 16. 3 on the frames this envelope was first written
            for, 19 on the scheduled-task frames.
        source: Field 23, the client identifier. The frames this envelope was
            first written for came from an iOS client, the scheduled-task
            capture from an Android one. Nothing shows the device reading it,
            but matching the capture removes a variable.
        cmd_func: Field 8. 96 for every PowerOcean SET command this envelope
            was written for. The PowerPulse 2 start/stop command addresses
            the wallbox accessory through the same PowerOcean set topic and
            carries 241 here instead (four app frames, PLAN-115 section 1) -
            the default keeps every existing PowerOcean write byte-identical.
        dest: Field 3, the module the command is addressed to. 96 on every
            PowerOcean write and on the relayed wallbox command, both of
            which the PowerOcean's EMS receives. A write on the PowerPulse
            2's own set topic carries 2 here (five app frames of one
            recording, PLAN-140); the default keeps every existing frame
            byte-identical.
    """
    if seq == 0:
        seq = int(time.time() * 1000) & 0x7FFFFFFF

    header = bytearray()
    header.extend(encode_field_bytes(1, pdata))  # pdata
    header.extend(encode_field_varint(2, 32))  # src
    header.extend(encode_field_varint(3, dest))  # dest
    header.extend(encode_field_varint(4, 1))  # d_src
    header.extend(encode_field_varint(5, 1))  # d_dest
    if check_type is not None:
        header.extend(encode_field_varint(7, check_type))  # check_type
    header.extend(encode_field_varint(8, cmd_func))  # cmd_func
    header.extend(encode_field_varint(9, cmd_id))  # cmd_id
    header.extend(encode_field_varint(10, len(pdata)))  # data_len
    header.extend(encode_field_varint(11, 1))  # need_ack
    header.extend(encode_field_varint(14, seq))  # seq
    if product_id is not None:
        header.extend(encode_field_varint(15, product_id))  # product_id
    header.extend(encode_field_varint(16, version))  # version
    header.extend(encode_field_varint(17, 1))  # payload_ver
    header.extend(encode_field_bytes(23, source.encode("ascii")))  # from
    if device_sn:
        header.extend(encode_field_bytes(25, device_sn.encode("ascii")))

    return encode_field_bytes(1, bytes(header))


def build_powerpulse_charge_action_payload(
    action: Literal["start", "stop"],
    dev_addr: int,
    dev_sn: str,
    seq: int = 0,
) -> bytes:
    """Build EDevOnOffSet (241/100): the PowerPulse 2 start/stop command.

    Sent on the PowerOcean's own set topic, addressed to the wallbox
    accessory by its bus address and serial (`dev_info`, fields 1 and 2
    only - the settings report's `dev_info` carries a third field that no
    captured write has). `on_off_set` (field 2 of `pdata`) is 1 for stop,
    2 for start. Byte-for-byte from the four app frames of one recording
    of a real charging session being stopped and started twice (PLAN-136,
    ADR-009 decision 1). The frames carry no device serial
    (field 25) and no product id (field 15) at the envelope level, so
    neither is passed to `_build_powerocean_set_envelope` here.

    Args:
        action: "start" or "stop".
        dev_addr: The wallbox's bus address as reported by the wallbox's
            own settings message (`EDevRunDataSync`, 241/44) - 215 on every
            capture on file, never a constant assumed by this function.
        dev_sn: The wallbox's 16-character serial, from the same report.
        seq: Sequence number. Default 0 generates from timestamp.
    """
    if action not in ("start", "stop"):
        raise ValueError(f"action must be 'start' or 'stop', got {action!r}")
    if len(dev_sn) != 16 or not dev_sn.isascii() or not dev_sn.isalnum():
        raise ValueError(
            f"dev_sn must be 16 alphanumeric ASCII characters, got {dev_sn!r}"
        )

    dev_info = encode_field_varint(1, dev_addr) + encode_field_bytes(
        2, dev_sn.encode("ascii")
    )
    pdata = encode_field_bytes(1, dev_info) + encode_field_varint(
        2, 1 if action == "stop" else 2
    )
    return _build_powerocean_set_envelope(pdata, cmd_id=100, seq=seq, cmd_func=241)


def _validate_powerpulse_serial(name: str, sn: str) -> None:
    """Validate a PowerPulse 2/PowerOcean serial: 16 alphanumeric ASCII chars.

    Shared by every `EDevParamSet` builder that addresses the wallbox
    accessory (PLAN-146, PLAN-147) and by the PowerGlow heating rod write,
    whose rod serial has the same shape.
    """
    if len(sn) != 16 or not sn.isascii() or not sn.isalnum():
        raise ValueError(f"{name} must be 16 alphanumeric ASCII characters, got {sn!r}")


def _build_powerpulse_dev_info(dev_addr: int, dev_sn: str) -> bytes:
    """Build the `dev_info` sub-message (`pdata` field 1) every PowerPulse 2
    `EDevParamSet` write addresses the wallbox accessory with: the bus
    address and 16-character serial, the same two fields and nothing else
    (PLAN-146, PLAN-147). Does no validation of its own; callers run
    `_validate_powerpulse_serial` first.
    """
    return encode_field_varint(1, dev_addr) + encode_field_bytes(
        2, dev_sn.encode("ascii")
    )


def build_powerpulse_param_set_current_payload(
    max_current_a: int, dev_addr: int, dev_sn: str, powerocean_sn: str, seq: int = 0
) -> bytes:
    """Build EDevParamSet (241/102): set the PowerPulse 2 maximum charge current.

    Sent on the PowerOcean's own set topic, addressed to the wallbox
    accessory the same way the start/stop command is: `dev_info` (`pdata`
    field 1) carries the wallbox's bus address and 16-character serial, the
    same two fields and nothing else - the generic `dev_info=1/data=2`
    variant the message definitions on file also allow never appears on the
    wire. The current itself sits one level deeper, in `pdata` field 4
    (`EDevPileParamSet`), whose own field 3 (`current_ouput_max`) is the
    value in deci-amps. `user_current_set` (field 6 of the same nested
    message) is not the control: it stayed at 60 through the owner's whole
    6-16 A sweep while field 3 moved with every write.

    The envelope from the seven app writes of one recording, the current
    payload from the one that set it (13:45:38) (PLAN-146,
    `tests/fixtures/powerpulse/c376_param_set_writes_20260824.json`). The
    wallbox echoes the new value on its own `2/34` ParamReport field 9
    within about a second, and on the next `2/33` HeartBeat field 18 -
    both already mapped in `powerpulse_proto.py` onto the same
    `_max_current_da_raw` key. The envelope differs from the start/stop
    command only by carrying the PowerOcean's serial in field 25, exactly
    like every other PowerOcean write (`96/22` and friends);
    `_build_powerocean_set_envelope`'s remaining defaults (check_type 3,
    need_ack 1, version 3, payload_ver 1, `from` "ios", dest 96) already
    match the captured frames.

    Args:
        max_current_a: The new maximum current in whole amps, from 6 to
            the ceiling of the wallbox's row in `POWERPULSE_CONTROLS` (16 on
            `C376`/`C374`, the range the owner's sweep covered end to end on
            #7; 32 on `C371`, #725). An unregistered prefix raises.
        dev_addr: The wallbox's bus address as reported by its own settings
            message (`EDevRunDataSync`, 241/44) - 215 on every capture on
            file, never a constant assumed by this function.
        dev_sn: The wallbox's 16-character serial, from the same report.
        powerocean_sn: The PowerOcean's own serial (the topic owner),
            carried in the envelope's field 25.
        seq: Sequence number. Default 0 generates from timestamp.
    """
    _validate_powerpulse_serial("dev_sn", dev_sn)
    _validate_powerpulse_serial("powerocean_sn", powerocean_sn)
    low, high = POWERPULSE_MIN_CURRENT_A, _powerpulse_max_current_a(dev_sn)
    if type(max_current_a) is not int or not (low <= max_current_a <= high):
        raise ValueError(
            f"max_current_a must be an int in {low}..{high}, got {max_current_a!r}"
        )

    dev_info = _build_powerpulse_dev_info(dev_addr, dev_sn)
    pile_param_set = encode_field_varint(3, max_current_a * 10)
    pdata = encode_field_bytes(1, dev_info) + encode_field_bytes(4, pile_param_set)
    return _build_powerocean_set_envelope(
        pdata, cmd_id=102, seq=seq, cmd_func=241, device_sn=powerocean_sn
    )


def build_powerpulse_param_set_mode_payload(
    work_mode: int, dev_addr: int, dev_sn: str, powerocean_sn: str, seq: int = 0
) -> bytes:
    """Build EDevParamSet (241/102): set the PowerPulse 2 charging mode.

    Same message and same addressing as
    `build_powerpulse_param_set_current_payload` - `dev_info` (`pdata`
    field 1) carries the wallbox's bus address and serial, `EDevPileParamSet`
    (`pdata` field 4) carries the setting - but here field 4 holds only its
    own field 2 (`work_mode`), nothing else. The app repeats per-mode
    settings beside it (Custom: the configured current, field 6; Solar: the
    flag bits and the solar minimum, fields 1 and 4; Smart: its targets,
    fields 1 and 7) and sends Fast bare. Each of those fields is
    presence-tracked, so a write that leaves one out should leave that
    setting untouched - a reading of the message, not an observation, to be
    confirmed on the owner's first run of the select (PLAN-147 decision 2).
    Until then the bare write is the shape the app itself uses for Fast.

    Byte-for-byte from @Xygen's capture of 2026-09-13 (issue #7): the Fast
    write (22:48:03.443 UTC) is reproduced exactly in the tests, and the
    Solar/Custom writes confirm field 4's bare content is `10 02`/`10 03`
    (the same two bytes, tag then value) once the app's extra fields are
    stripped away. The wallbox echoes the new mode on its own `2/33`
    HeartBeat field 63 sub-field 4 within 0.7-56 s, already mapped in
    `powerpulse_proto.py` onto `ev_charge_mode`; the settings report carries
    the same mode within about two seconds.

    Args:
        work_mode: The wire value to set - 1 fast, 2 solar, 3 custom, 4
            smart (`POWERPULSE2_CHARGE_MODE_WIRE` in const.py names the
            option strings). Smart is refused before this builder is
            reached (PLAN-147 decision 3); the range check here is a second
            line of defence, not the primary guard.
        dev_addr: The wallbox's bus address as reported by its own settings
            message (`EDevRunDataSync`, 241/44) - 215 on every capture on
            file, never a constant assumed by this function.
        dev_sn: The wallbox's 16-character serial, from the same report.
        powerocean_sn: The PowerOcean's own serial (the topic owner),
            carried in the envelope's field 25.
        seq: Sequence number. Default 0 generates from timestamp.
    """
    if type(work_mode) is not int or work_mode not in (1, 2, 3, 4):
        raise ValueError(f"work_mode must be an int in 1..4, got {work_mode!r}")
    _validate_powerpulse_serial("dev_sn", dev_sn)
    _validate_powerpulse_serial("powerocean_sn", powerocean_sn)

    dev_info = _build_powerpulse_dev_info(dev_addr, dev_sn)
    pile_param_set = encode_field_varint(2, work_mode)
    pdata = encode_field_bytes(1, dev_info) + encode_field_bytes(4, pile_param_set)
    return _build_powerocean_set_envelope(
        pdata, cmd_id=102, seq=seq, cmd_func=241, device_sn=powerocean_sn
    )


# Write-side field numbers of `EDevPileParamSet` and the bounds the builder
# accepts for each (inclusive). The field numbers are the write numbers, not
# the read numbers of the settings report: 1 switch bits, 2 work mode, 4 Solar
# minimum current (deci-amps), 5 phase specified (0 Auto, 1 one phase, 2 three
# phases) and 6 Custom current (deci-amps). Field 3 (the maximum current) has
# its own builder and is not accepted here. The two current fields take 6 A up
# to the wallbox's own ceiling (`POWERPULSE_CONTROLS`), in deci-amps.
_PILE_PARAM_SET_BOUNDS: dict[int, tuple[int, int]] = {
    1: (0, 255),
    2: (1, 4),
    5: (0, 2),
}
_PILE_PARAM_SET_CURRENT_FIELDS: tuple[int, ...] = (4, 6)


def _pile_param_set_bounds(dev_sn: str) -> dict[int, tuple[int, int]]:
    """Return every writable settings field with its bounds for this wallbox."""
    current = (POWERPULSE_MIN_CURRENT_A * 10, _powerpulse_max_current_a(dev_sn) * 10)
    bounds = dict(_PILE_PARAM_SET_BOUNDS)
    bounds.update(dict.fromkeys(_PILE_PARAM_SET_CURRENT_FIELDS, current))
    return bounds


def build_powerpulse_param_set_settings_payload(
    fields: dict[int, int],
    dev_addr: int,
    dev_sn: str,
    powerocean_sn: str,
    seq: int = 0,
) -> bytes:
    """Build EDevParamSet (241/102) that writes only the given settings.

    Same message and addressing as
    `build_powerpulse_param_set_current_payload` and
    `build_powerpulse_param_set_mode_payload`: `dev_info` (`pdata` field 1)
    names the wallbox, `EDevPileParamSet` (`pdata` field 4) carries the
    setting. Here field 4 holds exactly the integer fields in `fields` and
    nothing else, ascending by field number. Every field of the message is
    presence-tracked, so a value of 0 is written to the wire, not dropped: a
    phase setting of 0 (Auto) is a real app write (13:59:08 of the
    2026-08-24 recording in `c376_param_set_writes_20260824.json`), and a
    bare `{5: 0}` is the byte string `28 00` inside field 4.

    Args:
        fields: Write field number -> value. Accepted keys and inclusive
            ranges: 1 switch bits (0-255), 2 work mode (1-4), 4 Solar minimum
            current in deci-amps, 5 phase specified (0-2) and 6 Custom
            current in deci-amps; both currents run from 60 to ten times the
            wallbox's ceiling in `POWERPULSE_CONTROLS` (160 on `C376`/`C374`,
            320 on `C371`). Must not be empty; values must be `int` (not
            `bool`, not `float`). An unregistered prefix raises.
        dev_addr: The wallbox's bus address as reported by its own settings
            message (`EDevRunDataSync`, 241/44).
        dev_sn: The wallbox's 16-character serial, from the same report.
        powerocean_sn: The PowerOcean's own serial (the topic owner),
            carried in the envelope's field 25.
        seq: Sequence number. Default 0 generates from timestamp.
    """
    if not isinstance(fields, dict) or not fields:
        raise ValueError("fields must be a non-empty dict of field number -> value")
    _validate_powerpulse_serial("dev_sn", dev_sn)
    _validate_powerpulse_serial("powerocean_sn", powerocean_sn)
    bounds = _pile_param_set_bounds(dev_sn)
    for field_num, value in fields.items():
        if type(field_num) is not int or field_num not in bounds:
            raise ValueError(
                f"field {field_num!r} is not writable here, "
                f"expected one of {sorted(bounds)}"
            )
        low, high = bounds[field_num]
        if type(value) is not int or not (low <= value <= high):
            raise ValueError(
                f"field {field_num} must be an int in {low}..{high}, got {value!r}"
            )

    dev_info = _build_powerpulse_dev_info(dev_addr, dev_sn)
    pile_param_set = b"".join(
        encode_field_varint(field_num, fields[field_num])
        for field_num in sorted(fields)
    )
    pdata = encode_field_bytes(1, dev_info) + encode_field_bytes(4, pile_param_set)
    return _build_powerocean_set_envelope(
        pdata, cmd_id=102, seq=seq, cmd_func=241, device_sn=powerocean_sn
    )


def build_powerpulse_param_set_display_payload(
    led_on: int,
    screen_on: int,
    led_brightness_pct: int,
    screen_brightness_pct: int,
    dev_addr: int,
    dev_sn: str,
    powerocean_sn: str,
    seq: int = 0,
    *,
    block_len: int = 6,
) -> bytes:
    """Build EDevParamSet (241/102) that writes only the display block.

    Same message and addressing as `build_powerpulse_param_set_settings_payload`,
    but the one field in `EDevPileParamSet` (`pdata` field 4) is field 21 (PLAN-188,
    issue #495): a length-delimited value in one of two forms (#553). Six bytes,
    `[LED on, Screen on, LED brightness %, Screen brightness %, 0, 0]`, or
    32 bytes, `[LED on, Screen on, LED brightness %, Screen brightness %,
    0x02]` followed by 27 zero bytes, which is what the app writes. It is built
    by hand, as the other settings writes are, and is not a protobuf-generated
    message: the block is not in `ecocharge.proto`. Every byte after the first
    four is a constant this integration writes (0, or 0x02 at byte 4 of the
    32-byte form); none is ever copied from a settings report.

    Args:
        led_on: 0 or 1.
        screen_on: 0 or 1.
        led_brightness_pct: One of `POWERPULSE2_DISPLAY_BRIGHTNESS_STEPS`.
        screen_brightness_pct: One of `POWERPULSE2_DISPLAY_BRIGHTNESS_STEPS`.
        dev_addr: The wallbox's bus address as reported by its own settings
            message (`EDevRunDataSync`, 241/44).
        dev_sn: The wallbox's 16-character serial, from the same report.
        powerocean_sn: The PowerOcean's own serial (the topic owner),
            carried in the envelope's field 25.
        seq: Sequence number. Default 0 generates from timestamp.
        block_len: 6 (default) or 32, the form the wallbox's last settings
            report used (`_display_block_len` of the parser). Anything else
            raises `ValueError`.
    """
    if type(block_len) is not int or block_len not in POWERPULSE2_DISPLAY_BLOCK_LENGTHS:
        raise ValueError(f"block_len must be 6 or 32, got {block_len!r}")
    for key, value in zip(
        POWERPULSE2_DISPLAY_KEYS,
        (led_on, screen_on, led_brightness_pct, screen_brightness_pct),
        strict=True,
    ):
        # A plain int only: the coordinator converts a reported bool first.
        if type(value) is not int or not powerpulse2_display_value_valid(key, value):
            raise ValueError(f"{key} is not a value the wallbox takes: {value!r}")
    _validate_powerpulse_serial("dev_sn", dev_sn)
    _validate_powerpulse_serial("powerocean_sn", powerocean_sn)

    dev_info = _build_powerpulse_dev_info(dev_addr, dev_sn)
    head = [led_on, screen_on, led_brightness_pct, screen_brightness_pct]
    if block_len == 32:
        display_block = bytes(head + [0x02]) + bytes(27)
    else:
        display_block = bytes(head + [0, 0])
    pile_param_set = encode_field_bytes(21, display_block)
    pdata = encode_field_bytes(1, dev_info) + encode_field_bytes(4, pile_param_set)
    return _build_powerocean_set_envelope(
        pdata, cmd_id=102, seq=seq, cmd_func=241, device_sn=powerocean_sn
    )


def build_powerpulse_standalone_charge_ctrl_payload(
    action: Literal["start", "stop"],
    device_sn: str,
    seq: int = 0,
) -> bytes:
    """Build ChargerCtrl (2/81): start or stop a PowerPulse 2 on its own topic.

    The route for a wallbox on an account without a PowerOcean (PLAN-140,
    ADR-009 addendum). Sent on the wallbox's own set topic, addressed to
    module 2 with the wallbox's own serial in the envelope. `charge_ctrl`
    (field 4 of `pdata`) is 2 for stop and 1 for start - the mirror image of
    the relayed command's `on_off_set`, and not a typo: five app frames of
    one recording of a real charging session stopped, started, stopped,
    started and stopped, laid against the wallbox's own heartbeat, show
    `finishing` 1-2 s after every 2 and `charging` 17 s after the 1. The
    device answers each with an empty `set_reply` carrying the same seq.

    The envelope differs from the relayed command in two fields only:
    `dest` is 2 instead of 96, and field 25 carries the wallbox's serial.
    Everything else (src 32, d_src/d_dest 1, check_type 3, need_ack 1,
    version 3, payload_ver 1, from "ios") is identical.

    Args:
        action: "start" or "stop".
        device_sn: The wallbox's own 16-character serial (the coordinator's
            `device_sn`), not the accessory descriptor.
        seq: Sequence number. Default 0 generates from timestamp.
    """
    if action not in ("start", "stop"):
        raise ValueError(f"action must be 'start' or 'stop', got {action!r}")
    if len(device_sn) != 16 or not device_sn.isascii() or not device_sn.isalnum():
        raise ValueError(
            f"device_sn must be 16 alphanumeric ASCII characters, got {device_sn!r}"
        )

    pdata = encode_field_varint(4, 2 if action == "stop" else 1)
    return _build_powerocean_set_envelope(
        pdata, cmd_id=81, seq=seq, device_sn=device_sn, cmd_func=2, dest=2
    )


def build_powerpulse_standalone_current_ctrl_payload(
    current_a: int,
    device_sn: str,
    seq: int = 0,
) -> bytes:
    """Build ChargerCtrl (2/81): set the charge current on a standalone
    PowerPulse 2 (a wallbox on an account without a PowerOcean, PLAN-140).

    The deci-amp scaling of `current_ctrl` (field 5 of `pdata`) is
    `VERIFIED` at four independent points, one of them a clean write-to-echo
    round trip (`f5=60` at 16:48:17.006Z, echoed as `ev_charge_current_a ==
    6.0` 358 ms later with no other write in between). Whether field 5 is
    itself the write path for the charging current is only `LIKELY`, not
    verified to the same degree: that one round trip is the sole
    unambiguous case, and the recording's other current write, sent while
    the wallbox was idle, was never confirmed within the recording, so it
    cannot be attributed to field 5 with the same confidence. Every observed
    current write on this route also carries field 7 (`work_mode=2`) as a
    fixed companion - not the PLAN-147 charging-mode enum, since the
    wallbox's own mode read-back stayed at 3 ("custom") across both writes
    in the recording. No write in the recording omits it, so it is sent
    byte-identical to the app rather than treated as optional (issue #7,
    2026-09-14 recording).

    `current_ctrl` (this field) is not `current_ouput_max`
    (`EDevPileParamSet.current_ouput_max`, sent by
    `build_powerpulse_param_set_current_payload` on the sibling route,
    PLAN-146): that field sets the wallbox's configured ceiling and stayed
    constant through this whole recording, while this one is the
    session-adjustable current the app lets the owner change while charging.

    The envelope is otherwise identical to
    `build_powerpulse_standalone_charge_ctrl_payload`: `dest` 2, the
    wallbox's own serial in field 25, `cmd_func` 2.

    Args:
        current_a: The new charge current in whole amps, from 6 to the
            wallbox's ceiling in `POWERPULSE_CONTROLS` - the same bound
            source as the sibling route's maximum current; the floor is not
            otherwise evidenced in the recording (60 is both the lowest value
            seen and the device's resting value). An unregistered prefix
            raises.
        device_sn: The wallbox's own 16-character serial (the coordinator's
            `device_sn`), not the accessory descriptor.
        seq: Sequence number. Default 0 generates from timestamp.
    """
    if len(device_sn) != 16 or not device_sn.isascii() or not device_sn.isalnum():
        raise ValueError(
            f"device_sn must be 16 alphanumeric ASCII characters, got {device_sn!r}"
        )
    low, high = POWERPULSE_MIN_CURRENT_A, _powerpulse_max_current_a(device_sn)
    if type(current_a) is not int or not (low <= current_a <= high):
        raise ValueError(
            f"current_a must be an int in {low}..{high}, got {current_a!r}"
        )

    pdata = encode_field_varint(5, current_a * 10) + encode_field_varint(7, 2)
    return _build_powerocean_set_envelope(
        pdata, cmd_id=81, seq=seq, device_sn=device_sn, cmd_func=2, dest=2
    )


# Standalone ChargerCtrl (2/81) field 7 (`work_mode`) wire values for writable
# charging modes. Smart mode (5) is intentionally absent: display-only.
POWERPULSE_STANDALONE_WORK_MODES: dict[str, int] = {
    "fast": 1,
    "custom": 2,
    "solar": 3,
}


def build_powerpulse_standalone_mode_ctrl_payload(
    mode: Literal["fast", "custom", "solar"],
    device_sn: str,
    *,
    current_a: int | None = None,
    keep_charging_en: int | None = None,
    solar_current_da: int | None = None,
    seq: int = 0,
) -> bytes:
    """Build ChargerCtrl (2/81): set the charging mode on a standalone PowerPulse 2.

    Sent on the wallbox's own set topic (`cmd_func=2`, `cmd_id=81`, `dest=2`).
    Carries field 7 (`work_mode`: 1 fast, 2 custom, 3 solar) plus the mode's
    required companion fields:

    - ``fast``: field 7 = 1 only (no companion fields).
    - ``custom``: field 5 = ``current_a * 10`` (deci-amps) and field 7 = 2.
    - ``solar``: field 7 = 3 and field 32 (`SolarModeParameter`: sub-field 1
      ``keep_charging_en`` in 0..1 written explicitly even when 0, sub-field 2
      ``solar_current_da`` in deci-amps).

    Raises:
        ValueError: if the serial is invalid or its variant does not allow
            standalone charging-mode writes, the mode is unsupported, required
            companions are missing or out of range, or extraneous companions
            are passed.
    """
    _validate_powerpulse_serial("device_sn", device_sn)
    row = powerpulse_controls(device_sn)
    if row is None or not (row.own_route and row.own_charge_mode):
        raise ValueError(
            f"PowerPulse prefix {device_sn[:4]!r} does not support standalone "
            "charging mode writes"
        )
    if mode not in POWERPULSE_STANDALONE_WORK_MODES:
        raise ValueError(
            f"mode must be one of {sorted(POWERPULSE_STANDALONE_WORK_MODES)}, "
            f"got {mode!r}"
        )

    if mode == "fast":
        if (
            current_a is not None
            or keep_charging_en is not None
            or solar_current_da is not None
        ):
            raise ValueError("fast mode does not accept companion arguments")
        pdata = encode_field_varint(7, POWERPULSE_STANDALONE_WORK_MODES["fast"])
    elif mode == "custom":
        if keep_charging_en is not None or solar_current_da is not None:
            raise ValueError("custom mode does not accept solar companion arguments")
        low, high = POWERPULSE_MIN_CURRENT_A, row.max_current_a
        if type(current_a) is not int or not (low <= current_a <= high):
            raise ValueError(
                f"current_a must be an int in {low}..{high}, got {current_a!r}"
            )
        pdata = encode_field_varint(5, current_a * 10) + encode_field_varint(
            7, POWERPULSE_STANDALONE_WORK_MODES["custom"]
        )
    else:
        if current_a is not None:
            raise ValueError("solar mode does not accept current_a")
        if type(keep_charging_en) is not int or keep_charging_en not in (0, 1):
            raise ValueError(
                f"keep_charging_en must be 0 or 1, got {keep_charging_en!r}"
            )
        low_da = POWERPULSE_MIN_CURRENT_A * 10
        high_da = row.solar_min_current_a * 10
        if type(solar_current_da) is not int or not (
            low_da <= solar_current_da <= high_da
        ):
            raise ValueError(
                f"solar_current_da must be an int in {low_da}..{high_da}, "
                f"got {solar_current_da!r}"
            )
        solar_param = encode_field_varint(1, keep_charging_en) + encode_field_varint(
            2, solar_current_da
        )
        pdata = encode_field_varint(
            7, POWERPULSE_STANDALONE_WORK_MODES["solar"]
        ) + encode_field_bytes(32, solar_param)

    return _build_powerocean_set_envelope(
        pdata, cmd_id=81, seq=seq, device_sn=device_sn, cmd_func=2, dest=2
    )


# PowerGlow (HF33 and relatives) heating rod limits, as the vendor app enforces
# them before it sends a write (PLAN-190). The target power ceiling follows the
# rod's serial prefix: HF33 9000 W, HF32 6000 W, every other prefix 3500 W.
# This table is the only copy; callers that need the ceiling ask
# `powerglow_max_power_w`.
_POWERGLOW_MAX_POWER_W_BY_PREFIX: dict[str, int] = {"HF33": 9000, "HF32": 6000}
_POWERGLOW_MAX_POWER_W_DEFAULT = 3500
POWERGLOW_TARGET_TEMP_C_MIN = 10
POWERGLOW_TARGET_TEMP_C_MAX = 80


def powerglow_max_power_w(hr_sn: str) -> int:
    """Return the highest `target_power` (W) the app accepts for this rod.

    Decided by the first four characters of the heating rod's own serial:
    `HF33` 9000, `HF32` 6000, anything else 3500.
    """
    return _POWERGLOW_MAX_POWER_W_BY_PREFIX.get(
        hr_sn[:4], _POWERGLOW_MAX_POWER_W_DEFAULT
    )


class PowerPulseControls(NamedTuple):
    """What may be written to one PowerPulse 2 variant (#725).

    ``max_current_a`` is the highest current in whole amps the Maximum and
    the Custom Charging Current may carry (the Custom one is further held at
    or below the reported Maximum). ``own_route`` admits the controls on the
    wallbox's own topic (2/81, no PowerOcean in the entry).
    ``settings_controls`` admits the settings switches, the phase setting and
    the display controls. ``solar_min_current_a`` is the highest Solar
    Minimum Current in whole amps. ``own_charge_mode`` admits charging-mode
    writes on the wallbox's own channel (2/81).
    """

    max_current_a: int
    own_route: bool
    settings_controls: bool
    solar_min_current_a: int
    own_charge_mode: bool = False


# The PowerPulse 2 variants that may be written to, keyed by serial prefix. A
# prefix not listed here stays read-only. `C376`/`C374`: the 6-16 A sweep on
# #7 and every control on both routes. `C371`: maximum and custom current
# written and read back up to 32 A, start/stop through a PowerOcean (#725),
# and standalone start/stop and charging current up to 32 A on its own topic
# (#899); no standalone charging mode write and no confirmed settings or
# display write. The Solar Minimum Current ends at 16 A on every variant: the
# app stops it there on a C371 with the Maximum Current at 32 A (#725 app
# screenshots). This table is the only copy; callers ask `powerpulse_controls`.
POWERPULSE_MIN_CURRENT_A = 6
POWERPULSE_CONTROLS: dict[str, PowerPulseControls] = {
    "C376": PowerPulseControls(16, True, True, 16, own_charge_mode=True),
    "C374": PowerPulseControls(16, True, True, 16, own_charge_mode=False),
    "C371": PowerPulseControls(32, True, False, 16, own_charge_mode=False),
}


def powerpulse_controls(device_sn: str) -> PowerPulseControls | None:
    """Return the control row for this wallbox serial, or None (read-only)."""
    return POWERPULSE_CONTROLS.get(device_sn[:4].upper())


def _powerpulse_max_current_a(device_sn: str) -> int:
    """Return the current ceiling for this wallbox; unregistered raises."""
    row = powerpulse_controls(device_sn)
    if row is None:
        raise ValueError(
            f"PowerPulse prefix {device_sn[:4]!r} has no registered controls"
        )
    return row.max_current_a


def _powerglow_int(name: str, value: object, minimum: int, maximum: int) -> int:
    """Check one PowerGlow varint argument: a real int (not a bool) in range."""
    if type(value) is not int or not minimum <= value <= maximum:
        raise ValueError(
            f"{name} must be an int in {minimum}..{maximum}, got {value!r}"
        )
    return value


def build_powerglow_param_set_payload(
    hr_sn: str,
    device_sn: str,
    *,
    run_on: bool | None = None,
    mode: int | None = None,
    target_temp_c: int | None = None,
    target_power_w: int | None = None,
    seq: int = 0,
) -> bytes:
    """Build HeatingRodParamSet (212/99): write one PowerGlow heating rod setting.

    Sent on the PowerOcean's own set topic. `pdata` is `HeatingRodParamSet`:
    field 1 `hr_sn` (the heating rod's 16-character serial, always present),
    then exactly one of field 2 `run_sta_ctrl` (1 on, 0 off), field 3 `mode`
    (0 Solar, 1 Manual), field 4 `target_temp` (degrees Celsius) or field 5
    `target_power` (watts). A zero is sent explicitly (`28 00` for a target
    power of 0): the app writes one setting per frame and a zero is a value,
    not an absence. Byte-for-byte from the 17 app writes of one recording
    (issue #7, PLAN-190), which the envelope reproduces with every parameter
    of `_build_powerocean_set_envelope` at its default except the command
    (212/99) and the PowerOcean serial in field 25.

    The device answers on `set_reply` with `HeatingRodParamSetAck` and
    reports the new value on its next `212/8` report, which the PowerOcean
    parser already reads (`remap_heating_rod_keys`).

    Args:
        hr_sn: The heating rod's own 16-character serial (not the
            PowerOcean's), as reported in its `212/8` message.
        device_sn: The PowerOcean's 16-character serial (the topic owner),
            carried in the envelope's field 25.
        run_on: True switches the rod on, False off. Must be a bool.
        mode: 0 Solar or 1 Manual. Must be an int, not a bool.
        target_temp_c: Target water temperature, 10-80 degrees Celsius.
        target_power_w: Target power in whole watts, 0 up to
            `powerglow_max_power_w(hr_sn)`.
        seq: Sequence number. Default 0 generates from timestamp.

    Raises:
        ValueError: if not exactly one of the four settings is given, a value
            is out of range or of the wrong type, or either serial is not 16
            alphanumeric ASCII characters.
    """
    given = [
        name
        for name, value in (
            ("run_on", run_on),
            ("mode", mode),
            ("target_temp_c", target_temp_c),
            ("target_power_w", target_power_w),
        )
        if value is not None
    ]
    if len(given) != 1:
        raise ValueError(
            "exactly one of run_on, mode, target_temp_c and target_power_w "
            f"must be given, got {len(given)}"
        )
    _validate_powerpulse_serial("hr_sn", hr_sn)
    _validate_powerpulse_serial("device_sn", device_sn)

    pdata = encode_field_bytes(1, hr_sn.encode("ascii"))
    if run_on is not None:
        if type(run_on) is not bool:
            raise ValueError(f"run_on must be a bool, got {run_on!r}")
        pdata += encode_field_varint(2, 1 if run_on else 0)
    elif mode is not None:
        pdata += encode_field_varint(3, _powerglow_int("mode", mode, 0, 1))
    elif target_temp_c is not None:
        pdata += encode_field_varint(
            4,
            _powerglow_int(
                "target_temp_c",
                target_temp_c,
                POWERGLOW_TARGET_TEMP_C_MIN,
                POWERGLOW_TARGET_TEMP_C_MAX,
            ),
        )
    else:
        pdata += encode_field_varint(
            5,
            _powerglow_int(
                "target_power_w", target_power_w, 0, powerglow_max_power_w(hr_sn)
            ),
        )
    return _build_powerocean_set_envelope(
        pdata, cmd_id=99, seq=seq, cmd_func=212, device_sn=device_sn
    )


# The PowerPulse 1 settings a PowerOcean carries for its wallbox (#731):
# builder keyword -> field of the write. Each is read back on the next 209/8
# report (`remap_ev_charging_keys`).
_WALLBOX_SETTING_FIELDS: dict[str, int] = {
    "plug_and_play": 4,
    "work_mode": 5,
    "battery_discharge_block": 6,
    "continuous_charging": 7,
}
WALLBOX_WORK_MODES: dict[str, int] = {"fast": 1, "solar": 2}


def build_wallbox_param_set_payload(
    ev_sn: str,
    device_sn: str,
    *,
    seq: int = 0,
    **setting: bool | int,
) -> bytes:
    """Build EVChargingParamSet (209/99): write one PowerPulse 1 setting.

    Sent on the PowerOcean's own set topic, the same way the app writes it
    (#731, ten app writes of one recording). `pdata` is field 1 the wallbox's
    16-character serial, field 2 a float 0.0 (the app sends it in every
    write), then exactly one setting: `plug_and_play` (bool), `work_mode`
    (1 fast, 2 solar), `battery_discharge_block` (bool, on means the home
    battery does not feed the car) or `continuous_charging` (bool, written as
    the whole switch value). A zero is sent explicitly: a write that leaves
    it out carries no setting at all.

    The envelope is not the PowerOcean default: the recorded writes carry no
    check type, product id 1, version 19 and an Android client, the same
    header as the scheduled-task writes.

    Raises:
        ValueError: if not exactly one setting is given, a value has the
            wrong type or range, or a serial is not 16 alphanumeric ASCII
            characters.
    """
    if len(setting) != 1 or not setting.keys() <= _WALLBOX_SETTING_FIELDS.keys():
        raise ValueError(
            f"exactly one of {sorted(_WALLBOX_SETTING_FIELDS)} must be given, "
            f"got {sorted(setting)}"
        )
    _validate_powerpulse_serial("ev_sn", ev_sn)
    _validate_powerpulse_serial("device_sn", device_sn)
    ((name, value),) = setting.items()
    if name == "work_mode":
        if type(value) is not int or value not in WALLBOX_WORK_MODES.values():
            raise ValueError(f"work_mode must be 1 or 2, got {value!r}")
        wire = value
    else:
        if type(value) is not bool:
            raise ValueError(f"{name} must be a bool, got {value!r}")
        wire = 1 if value else 0

    pdata = (
        encode_field_bytes(1, ev_sn.encode("ascii"))
        + encode_field_fixed32(2, 0.0)
        + encode_field_varint(_WALLBOX_SETTING_FIELDS[name], wire)
    )
    return _build_powerocean_set_envelope(
        pdata,
        cmd_id=99,
        seq=seq,
        device_sn=device_sn,
        check_type=None,
        product_id=1,
        version=19,
        source="android",
        cmd_func=209,
    )


def build_wallbox_charge_action_payload(
    ev_sn: str,
    device_sn: str,
    *,
    action: Literal["start", "stop"],
    seq: int = 0,
) -> bytes:
    """Build EVChargingAppCtrl (209/100): start or stop a PowerPulse 1 session.

    Sent on the PowerOcean's own set topic, the same way the app writes it
    (#731, four app writes of one recording). `pdata` is field 1 the wallbox's
    16-character serial and field 2 the control: 2 starts charging, 1 stops
    it. The envelope is the one of the setting writes (`cmd_id` aside). The
    parameter write the app sends after it is not part of this command.

    Raises:
        ValueError: if `action` is not "start" or "stop", or a serial is not
            16 alphanumeric ASCII characters.
    """
    if action not in ("start", "stop"):
        raise ValueError(f"action must be 'start' or 'stop', got {action!r}")
    _validate_powerpulse_serial("ev_sn", ev_sn)
    _validate_powerpulse_serial("device_sn", device_sn)
    pdata = encode_field_bytes(1, ev_sn.encode("ascii")) + encode_field_varint(
        2, 2 if action == "start" else 1
    )
    return _build_powerocean_set_envelope(
        pdata,
        cmd_id=100,
        seq=seq,
        device_sn=device_sn,
        check_type=None,
        product_id=1,
        version=19,
        source="android",
        cmd_func=209,
    )


def build_work_mode_set_payload(work_mode: int, seq: int = 0) -> bytes:
    """Build SysWorkModeSet (cmd_id=98) for PowerOcean work mode selection.

    Sends only field 1 (`ems_word_mode` enum varint). The proto defines
    additional oneof fields for TouParam / BackupParam but those are
    out of scope - the EcoFlow app sends field 1 alone for plain mode
    switches.

    WorkMode enum (verified against `_WORK_MODE_MAP` in parsers/powerocean_http.py):
        0 = SELFUSE, 1 = TOU, 2 = BACKUP, 3 = DBG, 4 = AC_MAKEUP,
        5 = DRM, 6 = REMOTE_SCHED, 7 = STANDBY, 8 = SOC_CALIB,
        9 = TIMER, 10 = FCR, 11 = THIRD_PARTY, 12 = AI_SCHEDULE, 13 = KRAKEN

    User-exposed subset (HA select): SELFUSE, AI_SCHEDULE. TOU and BACKUP
    are excluded because the device rejects them (`result=1`) without the
    TouParam / BackupParam sub-data this function does not send.

    Args:
        work_mode: WorkMode enum value (0-13).
        seq: Sequence number. Default 0 generates from timestamp.
    """
    if not 0 <= work_mode <= 13:
        raise ValueError(f"work_mode must be 0-13, got {work_mode}")

    pdata = encode_field_varint(1, work_mode)
    return _build_powerocean_set_envelope(pdata, cmd_id=98, seq=seq)


def build_feed_mode_set_payload(feed_mode: int, seq: int = 0) -> bytes:
    """Build SysFeedPowerSet (cmd_id=115) with field 2 only - mode selector.

    Field 2 (`ems_feed_mode` uint32) is the discrete mode enum. Field 1
    (`ems_max_feed_pwr` float) is in the same oneof and skipped here -
    field 2 is the canonical path the official app uses.

    Feed mode enum (verified against `_FEED_MODE_MAP` in parsers/powerocean_http.py):
        0 = off (feed disabled)
        1 = no_limit (feed everything available)
        2 = zero (zero-feed, RegEnergie 0% compliance)
        3 = limit (limited by `ems_feed_pwr` set separately)

    Args:
        feed_mode: Feed mode enum (0-3).
        seq: Sequence number. Default 0 generates from timestamp.
    """
    if not 0 <= feed_mode <= 3:
        raise ValueError(f"feed_mode must be 0-3, got {feed_mode}")

    pdata = encode_field_varint(2, feed_mode)
    return _build_powerocean_set_envelope(pdata, cmd_id=115, seq=seq)


def build_feed_power_set_payload(feed_power_w: int, seq: int = 0) -> bytes:
    """Build SysFeedPowerSet (cmd_id=115) with field 4 only - power cap.

    Field 4 (`ems_feed_pwr` uint32, watts) sets the absolute feed-in cap.
    Only effective when feed_mode is 3 (limit). Sending this alone does
    not change the mode - that requires `build_feed_mode_set_payload`.

    Args:
        feed_power_w: Feed power cap in watts (0-10000 typical).
        seq: Sequence number. Default 0 generates from timestamp.
    """
    if not 0 <= feed_power_w <= 100000:
        raise ValueError(f"feed_power_w must be 0-100000, got {feed_power_w}")

    pdata = encode_field_varint(4, feed_power_w)
    return _build_powerocean_set_envelope(pdata, cmd_id=115, seq=seq)


def build_feed_mode_and_power_set_payload(
    feed_mode: int,
    feed_power_w: int,
    seq: int = 0,
) -> bytes:
    """Build SysFeedPowerSet (cmd_id=115) with mode (field 2) AND power (field 4).

    Combined SET for Mode=Limit (3) which requires a power cap to be set
    in the same message. Field 1 (float) is skipped via the oneof rule -
    only field 2 (uint32 mode) is set, plus field 4 (uint32 power-cap watts).

    Args:
        feed_mode: Feed mode enum (0-3).
        feed_power_w: Feed power cap in watts (0-100000).
        seq: Sequence number. Default 0 generates from timestamp.
    """
    if not 0 <= feed_mode <= 3:
        raise ValueError(f"feed_mode must be 0-3, got {feed_mode}")
    if not 0 <= feed_power_w <= 100000:
        raise ValueError(f"feed_power_w must be 0-100000, got {feed_power_w}")

    pdata = bytearray()
    pdata.extend(encode_field_varint(2, feed_mode))  # field 2 = mode
    pdata.extend(encode_field_varint(4, feed_power_w))  # field 4 = power cap
    return _build_powerocean_set_envelope(bytes(pdata), cmd_id=115, seq=seq)


def build_backup_event_set_payload(
    enable: bool,
    start_ts: int,
    end_ts: int,
    seq: int = 0,
) -> bytes:
    """Build SysBackupEventSet (cmd_id=99) - storm-watch / backup window.

    Triggers a pre-charge to 100% before the event window, then maintains
    backup state through the window. Used by the EcoFlow app for the
    "Storm Watch" / scheduled backup feature.

    Fields:
        2: ems_backup_enable_disenabl (bool) - enable=true, disable=false
        3: ems_backup_start_time (uint32 unix ts)
        4: ems_backup_end_time (uint32 unix ts)

    Args:
        enable: True to start/enable, False to cancel.
        start_ts: Backup window start (unix epoch seconds).
        end_ts: Backup window end (unix epoch seconds).
        seq: Sequence number. Default 0 generates from timestamp.
    """
    if start_ts < 0 or end_ts < 0:
        raise ValueError("timestamps must be non-negative")
    if enable and start_ts >= end_ts:
        raise ValueError(f"start_ts ({start_ts}) must be < end_ts ({end_ts})")

    pdata = bytearray()
    pdata.extend(encode_field_varint(2, 1 if enable else 0))  # bool as varint
    pdata.extend(encode_field_varint(3, start_ts))
    pdata.extend(encode_field_varint(4, end_ts))

    return _build_powerocean_set_envelope(bytes(pdata), cmd_id=99, seq=seq)


# Scheduled charge tasks (cmd_func 96, cmd_id 125). The device holds a list of
# timer tasks; each one arms a charge window with a power setting. Only slot 1
# has ever been seen on the wire.
TIMER_TASK_CMD_ID = 125

# `is_cfg`, field 2. The write path here only ever modifies an existing task.
# 1 (create) and 3 (delete) exist on the wire and are deliberately unreachable
# from this builder, see `build_timer_task_set_payload`.
_TIMER_TASK_MODIFY = 2

# Watts, and the bound is ours rather than the device's. Shared by the timer
# family below and the feed-to-grid family (`build_tou_task_set_payload`).
# Every write in either capture succeeded, so no rejection was ever seen and
# the ceiling the firmware enforces is unknown. The values on file: 1000 and
# 1500 W on the timer family, 1300 and 2600 W on the feed-to-grid family. The
# 2600 W here is a PowerOcean task power and has nothing to do with the STREAM
# AC 5000 `max_grid_input_power_w` control on a different device family. So
# this refuses what cannot be a watt setting on this hardware at all and
# leaves the real limit to the device, which is the side that knows it. It
# moves the day a capture shows a higher figure accepted or a lower one
# refused.
POWEROCEAN_TASK_POWER_MIN_W = 0
POWEROCEAN_TASK_POWER_MAX_W = 30000

_TIMER_TASK_OPERATIONS = ("arm", "disarm", "power")

# The fields a power change has to hand back to the device untouched. Their
# encoding is only partly resolved, so they are echoed from the last read and
# never composed here.
_TIMER_TASK_ECHOED = ("task_type", "time_mode", "time_param", "time_table")


def _timer_task_int(name: str, value: object, minimum: int, maximum: int) -> int:
    """Check one varint argument, refusing bools and out-of-range values."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int, got {type(value).__name__}")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be {minimum}..{maximum}, got {value}")
    return value


def build_timer_task_set_payload(
    operation: str,
    task_index: int,
    *,
    device_sn: str,
    power_w: int | None = None,
    task_type: int | None = None,
    time_mode: int | None = None,
    time_param: int | None = None,
    time_table: int | None = None,
    armed: bool | None = None,
    seq: int = 0,
) -> bytes:
    """Build an EmsTimerTaskCfg write for one existing PowerOcean schedule.

    Three operations, all of them `is_cfg=2` (modify) against a slot the owner
    already created in the app:

    ``arm``
        Six-byte frame, fields 2, 3 and 4. Arms the schedule.
    ``disarm``
        Four-byte frame, fields 2 and 3. Disarms it. Field 4 is **omitted**,
        never sent as zero: a false bool is not serialised in proto3, both
        sides of the wire express "off" as the missing field, and an explicit
        `4=0` is a no-op that leaves the schedule armed.
    ``power``
        Full body, fields 2, 3, 6, 7, 8, 9, 10 and optionally 4. Changes the
        charge power while handing the schedule back unchanged.

    Create and delete are refused rather than left reachable. A create has to
    send `time_mode` and `time_param`, and each has exactly one sample with no
    reading that survives falsification, so building one means copying a
    recurrence off a stranger's device and hoping it means "every day". Delete
    is four trivial bytes and a one-way door: with create impossible, an owner
    who deletes from here can only get the schedule back in the app.

    `armed` and the two-frame sequence
        A full-body write clears the enable flag as a side effect. The app
        handles that by sending the power change without field 4 and re-arming
        1.5 s later with a separate six-byte frame. This builder can produce
        either shape: `armed=True` folds the enable flag into the one frame and
        closes the window where a lost re-arm silently disarms the schedule,
        while `armed=False` reproduces the app's frame exactly, so the two-frame
        sequence is a second call to this same function rather than a rewrite.
        The single frame is composition, not observation - every one of its
        fields is observed on `is_cfg=2` and the whole union is observed on
        `is_cfg=1`, but that exact union on a modify is not - so it is the shape
        the hardware round trip has to confirm.

    The echoed fields
        `task_type`, `time_mode`, `time_param` and `time_table` belong to the
        device, not to the caller. They go out exactly as the last read reported
        them. `time_table` is the decoded varint the read path publishes, and it
        is re-encoded here into the length-delimited block the wire carries.

    Args:
        operation: One of ``arm``, ``disarm``, ``power``.
        task_index: Device slot, 1-based.
        device_sn: Target serial for envelope field 25. Every captured frame
            carries it and no frame without it was tried.
        power_w: Charge power in watts. ``power`` only.
        task_type: Field 6, echoed. ``power`` only.
        time_mode: Field 8, echoed. ``power`` only.
        time_param: Field 9, echoed. ``power`` only.
        time_table: Field 10 as the decoded varint, echoed. ``power`` only.
        armed: Whether the schedule is armed and should stay armed.
            ``power`` only, and required there.
        seq: Sequence number. Default 0 generates from timestamp.

    Returns:
        Binary protobuf payload ready to publish on the SET topic.

    Raises:
        ValueError: unknown or refused operation, or a value out of range.
        TypeError: an argument of the wrong type, or one that does not belong
            to the requested operation.
    """
    if operation in ("create", "delete"):
        raise ValueError(
            f"timer task operation {operation!r} is not built: create needs two "
            "recurrence fields whose meaning is unresolved, and delete cannot "
            "be undone without a create"
        )
    if operation not in _TIMER_TASK_OPERATIONS:
        raise ValueError(
            f"timer task operation must be one of "
            f"{', '.join(_TIMER_TASK_OPERATIONS)}, got {operation!r}"
        )
    if not device_sn:
        raise ValueError("device_sn is required for a timer task write")

    _timer_task_int("task_index", task_index, 1, SCHEDULE_MAX_INDEX)

    supplied = {
        "power_w": power_w,
        "task_type": task_type,
        "time_mode": time_mode,
        "time_param": time_param,
        "time_table": time_table,
    }

    if operation in ("arm", "disarm"):
        # A short frame carries none of these. Accepting and dropping them
        # would let a caller believe a power change went out.
        extra = sorted(name for name, value in supplied.items() if value is not None)
        if extra:
            raise TypeError(
                f"{operation} carries no {', '.join(extra)}; "
                "the short frame holds only the slot"
            )
        if armed is not None:
            raise TypeError(
                f"{operation} sets the enable flag itself; armed does not apply"
            )

        pdata = encode_field_varint(2, _TIMER_TASK_MODIFY)
        pdata += encode_field_varint(3, task_index)
        if operation == "arm":
            pdata += encode_field_varint(4, 1)
        # disarm omits field 4 entirely. Not `encode_field_varint(4, 0)`.
    else:
        missing = sorted(name for name, value in supplied.items() if value is None)
        if missing:
            raise TypeError(
                f"power needs {', '.join(missing)}; the echoed fields come from "
                "the last read and are never composed here"
            )
        if not isinstance(armed, bool):
            raise TypeError(
                "power needs armed=True or armed=False: a full body clears the "
                "enable flag, so the caller has to say whether to carry it"
            )

        watts = _timer_task_int(
            "power_w", power_w, POWEROCEAN_TASK_POWER_MIN_W, POWEROCEAN_TASK_POWER_MAX_W
        )
        # All four are declared uint32 in the message definition, and every
        # value the read path has produced fits. A wider one would mean the
        # field is not what the read assumes, which is worth a refusal rather
        # than a silently reshaped write.
        echoed = {
            name: _timer_task_int(name, supplied[name], 0, 2**32 - 1)
            for name in _TIMER_TASK_ECHOED
        }

        pdata = encode_field_varint(2, _TIMER_TASK_MODIFY)
        pdata += encode_field_varint(3, task_index)
        if armed:
            pdata += encode_field_varint(4, 1)
        pdata += encode_field_varint(6, echoed["task_type"])
        pdata += encode_field_varint(7, watts)
        pdata += encode_field_varint(8, echoed["time_mode"])
        pdata += encode_field_varint(9, echoed["time_param"])
        pdata += encode_field_bytes(10, encode_varint(echoed["time_table"]))

    # The scheduled-task frames carry a different envelope from the SoC and
    # feed commands: no check_type, product_id 1, version 19, and an Android
    # client identifier. Reproduced as captured rather than normalised.
    return _build_powerocean_set_envelope(
        pdata,
        cmd_id=TIMER_TASK_CMD_ID,
        seq=seq,
        device_sn=device_sn,
        check_type=None,
        product_id=1,
        version=19,
        source="android",
    )


# Feed-to-grid schedule tasks (cmd_func 96, cmd_id 143). Same slot-based shape
# as the timer family above, and a separate numbering space: the read path
# (`remap_tou_task_keys`) keeps its own known-slot bookkeeping rather than
# sharing the timer family's.
TOU_TASK_CMD_ID = 143

# `is_cfg`, field 2. Same convention as the timer family - 1 create, 2 modify,
# 3 delete - and here the modify is observed rather than inferred: every
# change to an existing task in the #381 capture, the power change at
# 12:04:22 included, carries `is_cfg=2` (the create carries 1, the delete 3).
# On the timer family no power change was ever captured, so 2 was reasoned
# there from the create frame; here it is on the wire.
_TOU_TASK_MODIFY = 2

_TOU_TASK_OPERATIONS = ("arm", "disarm", "power")


def _tou_task_window(value: object) -> int:
    """Check one packed `start | end << 16` window, in minutes since midnight.

    Refuses anything that cannot be a time of day, with the same bounds as the
    read path in `_format_window`: a start is 0 to 1439, an end 0 to 1440. An
    end of 1440 (`24:00`) is echoed because the unit itself reports it for a
    window created in the app (#844, `0 | 1440 << 16`). It is the device's own
    value sent back, not one a capture of an accepted write has shown. A start
    of 1440 or any edge above 1440 is refused.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"time_table window must be an int, got {type(value).__name__}")
    start = value & 0xFFFF
    end = (value >> 16) & 0xFFFF
    if not (0 <= start < _MINUTES_PER_DAY) or not (0 <= end <= _MINUTES_PER_DAY):
        raise ValueError(
            f"time_table window out of range: start={start} end={end}, "
            f"start must be 0..{_MINUTES_PER_DAY - 1}, "
            f"end 0..{_MINUTES_PER_DAY} minutes"
        )
    return value


def build_tou_task_set_payload(
    operation: str,
    task_index: int,
    *,
    device_sn: str,
    power_w: int | None = None,
    task_type: int | None = None,
    time_mode: int | None = None,
    time_param: int | None = None,
    time_table: Sequence[int] | None = None,
    armed: bool | None = None,
    seq: int = 0,
) -> bytes:
    """Build an EmsTouTaskCfg write for one existing feed-to-grid schedule.

    Three operations, all `is_cfg=2` (modify) against a slot the owner already
    created in the app - the same shape as `build_timer_task_set_payload`,
    with one difference the wire itself draws: every full-body write in this
    family's capture (#381) carries field 4 (`is_enable`), including the plain
    power change that on the timer family omits it. The field-4-omitted shape
    is still reachable here (`armed=False`, mirroring the timer builder's
    two-frame fallback), but that exact shape is unobserved on this family.

    ``arm``
        Six-byte frame, fields 2, 3 and 4. Observed at 12:04:14.
    ``disarm``
        Four-byte frame, fields 2 and 3. Field 4 omitted, never sent as zero -
        the same proto3 convention as the timer family. Observed at 12:04:12.
    ``power``
        Full body, fields 2, 3, [4], 5, 6, 8. Changes the feed power and/or
        the repeat schedule while handing back whatever the caller does not
        change. Observed at 12:04:22 (power only), 12:04:30 (window end),
        12:04:37 (repeat -> one-off), 12:04:44 and 12:04:49 (repeat ->
        weekly), all with field 4 present.

    Create and delete are refused for the same reason as the timer family:
    create needs `time_mode`/`time_param` values with one sample each and no
    reading that survives falsification, and delete is a one-way door with
    create unreachable.

    The echoed fields
        `task_type`, `time_mode` and `time_table` belong to the device and go
        out exactly as the last read reported them - refused if missing, the
        same rule as the timer family. `time_param` is the one exception: the
        daily task (`time_mode=65`) never carries it in any of the nine
        captured writes, so `time_param=None` means "omit field 2 from the
        wire", not "caller forgot it". `time_table` is the list the read path
        publishes (`feed_schedule_N_time_table`, one packed int per window,
        `start | end << 16`), capped at two entries because no capture and no
        app screen has ever shown a third, and re-packed here into the one
        length-delimited field 3 the wire carries - every capture holds both
        windows concatenated in a single field-3 block, never one tag per
        window.

    Args:
        operation: One of ``arm``, ``disarm``, ``power``.
        task_index: Device slot, 1-based. Shares the timer family's bound;
            nothing on the wire suggests a different one, even though the two
            families keep independent slot numbering.
        device_sn: Target serial for envelope field 25. Every captured frame
            carries it.
        power_w: Feed power in watts, field 6. ``power`` only.
        task_type: Field 5, echoed. ``power`` only.
        time_mode: Field 8.1, echoed. ``power`` only.
        time_param: Field 8.2, echoed, may be ``None`` to omit it from the
            wire. ``power`` only.
        time_table: Field 8.3, one or two packed windows, echoed. ``power``
            only.
        armed: Whether the schedule is armed and should stay armed. ``power``
            only, and required there.
        seq: Sequence number. Default 0 generates from timestamp.

    Returns:
        Binary protobuf payload ready to publish on the SET topic.

    Raises:
        ValueError: unknown or refused operation, or a value out of range.
        TypeError: an argument of the wrong type, or one that does not belong
            to the requested operation.
    """
    if operation in ("create", "delete"):
        raise ValueError(
            f"tou task operation {operation!r} is not built: create needs two "
            "recurrence fields whose meaning is unresolved, and delete cannot "
            "be undone without a create"
        )
    if operation not in _TOU_TASK_OPERATIONS:
        raise ValueError(
            f"tou task operation must be one of "
            f"{', '.join(_TOU_TASK_OPERATIONS)}, got {operation!r}"
        )
    if not device_sn:
        raise ValueError("device_sn is required for a tou task write")

    _timer_task_int("task_index", task_index, 1, SCHEDULE_MAX_INDEX)

    supplied = {
        "power_w": power_w,
        "task_type": task_type,
        "time_mode": time_mode,
        "time_table": time_table,
    }

    if operation in ("arm", "disarm"):
        extra = sorted(name for name, value in supplied.items() if value is not None)
        if time_param is not None:
            extra = sorted([*extra, "time_param"])
        if extra:
            raise TypeError(
                f"{operation} carries no {', '.join(extra)}; "
                "the short frame holds only the slot"
            )
        if armed is not None:
            raise TypeError(
                f"{operation} sets the enable flag itself; armed does not apply"
            )

        pdata = encode_field_varint(2, _TOU_TASK_MODIFY)
        pdata += encode_field_varint(3, task_index)
        if operation == "arm":
            pdata += encode_field_varint(4, 1)
        # disarm omits field 4 entirely. Not `encode_field_varint(4, 0)`.
    else:
        missing = sorted(name for name, value in supplied.items() if value is None)
        if missing:
            raise TypeError(
                f"power needs {', '.join(missing)}; the echoed fields come from "
                "the last read and are never composed here"
            )
        if not isinstance(armed, bool):
            raise TypeError(
                "power needs armed=True or armed=False: a full body clears the "
                "enable flag, so the caller has to say whether to carry it"
            )

        watts = _timer_task_int(
            "power_w", power_w, POWEROCEAN_TASK_POWER_MIN_W, POWEROCEAN_TASK_POWER_MAX_W
        )
        # `task_type` and `time_mode` are declared uint32, same as the timer
        # family's echoed fields.
        echoed_type = _timer_task_int("task_type", task_type, 0, 2**32 - 1)
        echoed_mode = _timer_task_int("time_mode", time_mode, 0, 2**32 - 1)

        if not isinstance(time_table, (list, tuple)):
            raise TypeError(
                "time_table must be a sequence of 1 or 2 windows, got "
                f"{type(time_table).__name__}"
            )
        if not 1 <= len(time_table) <= 2:
            raise ValueError(
                f"time_table must hold 1 or 2 windows, got {len(time_table)}"
            )
        windows = [_tou_task_window(window) for window in time_table]

        sub_info = encode_field_varint(1, echoed_mode)
        if time_param is not None:
            echoed_param = _timer_task_int("time_param", time_param, 0, 2**32 - 1)
            sub_info += encode_field_varint(2, echoed_param)
        packed_windows = b"".join(encode_varint(window) for window in windows)
        sub_info += encode_field_bytes(3, packed_windows)

        pdata = encode_field_varint(2, _TOU_TASK_MODIFY)
        pdata += encode_field_varint(3, task_index)
        if armed:
            pdata += encode_field_varint(4, 1)
        pdata += encode_field_varint(5, echoed_type)
        pdata += encode_field_varint(6, watts)
        pdata += encode_field_bytes(8, sub_info)

    # Same envelope shape as the timer family: no check_type, product_id 1,
    # version 19, Android client. Reproduced as captured.
    return _build_powerocean_set_envelope(
        pdata,
        cmd_id=TOU_TASK_CMD_ID,
        seq=seq,
        device_sn=device_sn,
        check_type=None,
        product_id=1,
        version=19,
        source="android",
    )


def build_device_get_all_payload(seq: int = 0) -> bytes:
    """Build a protobuf get-all request for non-Enhanced devices (SmartPlug, Delta).

    Requests a full state dump from the device. The response arrives as a
    protobuf heartbeat on the /thing/property/get_reply topic.

    Based on observed EcoFlow Portal network traffic.

    Args:
        seq: Sequence number. Default 0 generates from timestamp.

    Returns:
        Binary protobuf payload (Send_Header_Msg).
    """
    if seq == 0:
        seq = int(time.time() * 1000) & 0x7FFFFFFF

    # Header: no pdata, no cmdId, no cmdFunc
    header = bytearray()
    header.extend(encode_field_varint(2, 32))  # src = 32 (App)
    header.extend(encode_field_varint(3, 32))  # dest = 32
    header.extend(encode_field_varint(14, seq))  # seq
    header.extend(encode_field_bytes(23, b"app"))  # from = "app"

    return encode_field_bytes(1, bytes(header))


# The backup reserve floor is not the fixed 3 % the entity declares. The device
# holds the reserve at least three points above the discharge limit and carries
# it upwards whenever that limit rises, so the floor travels with the limit.
#
# Measured on a BK31 (#264, and on the same hardware in #98 against
# v1.17.0-beta.16 and v1.17.0-beta.20): raising the discharge limit raised the
# reserve with it and kept the distance, and a reserve below the floor was
# corrected by the device with live telemetry restoring the real value within
# about 30 seconds.
STREAM_BACKUP_RESERVE_MARGIN = 3


def stream_backup_reserve_floor(
    min_discharge_soc: int | None, declared_floor: int, declared_ceiling: int
) -> int:
    """Return the lowest backup reserve the device accepts, in percent.

    While the discharge limit has not been reported the declared floor stands.
    A slider pinned shut before the first telemetry frame is worse than one
    that is briefly too permissive, and a value the device will not take is
    corrected by the device anyway.

    The result never passes the declared ceiling. A discharge limit at the top
    of its own range would otherwise put the floor above the ceiling, and an
    inverted range makes the entity unusable in Home Assistant - a worse
    failure than the over-permissive point it trades for.

    This derives what is *shown*, never what is sent: the value the user picks
    travels to the device untouched, so the device stays the authority on what
    it accepts.
    """
    if not isinstance(min_discharge_soc, int):
        return declared_floor
    return min(declared_ceiling, min_discharge_soc + STREAM_BACKUP_RESERVE_MARGIN)


# Top of any Max Charge SoC a Stream unit can report (const.py,
# STREAM_MAIN_SOC_BOUNDS). A reading above it is not a charge limit.
STREAM_BACKUP_RESERVE_MAX = 100


def stream_backup_reserve_ceiling(
    max_charge_soc: int | None, floor: int, declared_ceiling: int
) -> int:
    """Return the highest backup reserve the device keeps, in percent.

    The device keeps the reserve at or below the charge limit. Observed in
    the EcoFlow app on one linked system led by an Ultra X (D871,
    2026-12-21): the reserve slider ended at Max Charge SoC, 80 at 80 and 96
    at 96, and a reserve of 96 was lowered to 80 by the device when the
    charge limit went to 80.

    While the charge limit has not been reported, or the reading is not
    usable (below the floor, above 100, not a whole number), the declared
    ceiling stands, never below the floor. A slider pinned shut by a stray
    reading is worse than one briefly too permissive, and a value the device
    will not keep is lowered by the device anyway.

    This derives what is *shown*, never what is sent: the value the user picks
    travels to the device untouched, so the device stays the authority on what
    it keeps.
    """
    fallback = max(floor, declared_ceiling)
    if isinstance(max_charge_soc, bool) or not isinstance(max_charge_soc, int):
        return fallback
    if not floor <= max_charge_soc <= STREAM_BACKUP_RESERVE_MAX:
        return fallback
    return max_charge_soc


def build_stream_backup_reserve_payload(
    backup_soc: int,
    device_sn: str,
    seq: int = 0,
) -> bytes:
    """Build the Stream AC Pro (BkSeries) Backup-Reserve SET frame.

    ConfigWrite { cfg_backup_reverse_soc = 102 } on the /app/ WSS topic. The
    Stream family uses the same ConfigWrite path as the Delta 3: the SET is
    cmd_func=254 / cmd_id=17, while cmd_id=18 is the device's reply/ack (its
    field 102 read-back is mapped in stream_proto.py). Observed app MQTT
    traffic confirms the write goes out on cmd_id=17; the earlier cmd_id=18
    frame was the reply id and the device silently ignored it.

    The frame is byte-for-byte the Delta 3 ConfigWrite frame with the single
    changed setting (field 102) as the pdata, so this delegates to the
    hardware-verified builder to keep the two in lockstep:
      1  pdata            8  cmd_func = 254   14 seq
      2  src = 32         9  cmd_id = 17      16 version = 3
      3  dest = 2        10  data_len         17 payload_ver = 1
      4  d_src = 1       11  need_ack = 1     25 device_sn (string)
      5  d_dest = 1
      7  check_type = 3

    Args:
        backup_soc: Backup reserve SoC percentage (0-100).
        device_sn: Device serial number (required for /app/ routing).
        seq: Sequence number (0 = auto-generate from timestamp).

    Returns:
        Binary protobuf payload ready to publish on the SET topic.
    """
    if not 0 <= backup_soc <= 100:
        raise ValueError(f"backup_soc must be 0..100, got {backup_soc}")

    return build_delta3_config_write_payload(
        config_field=102,  # cfg_backup_reverse_soc
        value=backup_soc,
        device_sn=device_sn,
        seq=seq,
        nested=False,
    )


def build_stream_soc_limits_payload(
    max_charge_soc: int,
    min_discharge_soc: int,
    backup_soc: int,
    device_sn: str,
    seq: int = 0,
    timestamp: int | None = None,
) -> bytes:
    """Build the grouped Stream AC Pro charge/discharge-limit SET frame.

    A live app capture showed these values travelling as one ConfigWrite
    pdata: field 6 is the Unix timestamp, 33 is the upper charge limit, 34 is
    the lower discharge limit and 102 is backup reserve. The same capture
    carried an `ios` source header, which is reproduced here.

    Only what the wire format itself requires is rejected: percentages outside
    0..100, a discharge limit above the charge limit, and a timestamp that is
    not a uint32. Any further relation between the three values would be a
    claim about device behaviour that no capture supports.
    """
    for name, value in (
        ("max_charge_soc", max_charge_soc),
        ("min_discharge_soc", min_discharge_soc),
        ("backup_soc", backup_soc),
    ):
        if not 0 <= value <= 100:
            raise ValueError(f"{name} must be 0..100, got {value}")
    if min_discharge_soc > max_charge_soc:
        raise ValueError(
            f"min_discharge_soc ({min_discharge_soc}) must be <= "
            f"max_charge_soc ({max_charge_soc})"
        )
    if timestamp is None:
        timestamp = int(time.time())
    if not 0 <= timestamp <= 0xFFFFFFFF:
        raise ValueError(f"timestamp must be a uint32, got {timestamp}")

    return build_delta3_config_write_payload(
        config_field=33,
        value=max_charge_soc,
        device_sn=device_sn,
        seq=seq,
        companions=(
            (6, timestamp),
            (34, min_discharge_soc),
            (102, backup_soc),
        ),
        source="ios",
    )


def build_stream_system_soc_limits_payload(
    max_charge_soc: int,
    min_discharge_soc: int,
    device_sn: str,
    seq: int = 0,
    timestamp: int | None = None,
) -> bytes:
    """Build the two-limit charge/discharge SET frame of a Stream Ultra/Ultra X.

    The app's charge-limit page sends both limits together and never the
    backup reserve: field 6 is the Unix timestamp, 33 the upper charge limit,
    34 the lower discharge limit. Recordings of a Stream Ultra (BK11) and an
    Ultra X (BK61) hold exactly these three fields (#753). The frame goes to
    the unit that reports itself as main, addressed to its own serial; the
    other units of the system follow by their own reports.

    The recorded app writes carry `Android` in the header. `ios` is what the
    LED write from Home Assistant uses and was acknowledged with it on both
    models, so this frame uses the same. Same range checks as
    `build_stream_soc_limits_payload`.
    """
    for name, value in (
        ("max_charge_soc", max_charge_soc),
        ("min_discharge_soc", min_discharge_soc),
    ):
        if not 0 <= value <= 100:
            raise ValueError(f"{name} must be 0..100, got {value}")
    if min_discharge_soc > max_charge_soc:
        raise ValueError(
            f"min_discharge_soc ({min_discharge_soc}) must be <= "
            f"max_charge_soc ({max_charge_soc})"
        )
    if timestamp is None:
        timestamp = int(time.time())
    if not 0 <= timestamp <= 0xFFFFFFFF:
        raise ValueError(f"timestamp must be a uint32, got {timestamp}")

    return build_delta3_config_write_payload(
        config_field=33,
        value=max_charge_soc,
        device_sn=device_sn,
        seq=seq,
        companions=((6, timestamp), (34, min_discharge_soc)),
        source="ios",
    )


# Work mode option -> subfield of field 106 (write) and 393 (report), #738.
STREAM_WORK_MODE_SUBFIELDS: dict[str, int] = {
    "self_powered": 1,
    "custom": 2,
    "ai_mode": 4,
}
_STREAM_WORK_MODE_FIELD = 106


def build_stream_work_mode_payload(
    mode: str,
    device_sn: str,
    seq: int = 0,
    timestamp: int | None = None,
) -> bytes:
    """Build the Stream Ultra work mode SET frame (254/17, #738).

    The app's frame carries field 6, the Unix timestamp of the write, and
    field 106 holding the one subfield of the mode set to 1, the same subfield
    the unit reports in field 393: 1 self-powered, 2 custom, 4 AI Mode.
    Nothing else. Six app writes on a BK11, covering all three modes, come out
    byte for byte identical.
    """
    subfield = STREAM_WORK_MODE_SUBFIELDS.get(mode)
    if subfield is None:
        raise ValueError(f"unknown work mode {mode!r}")
    if timestamp is None:
        timestamp = int(time.time())
    if not 0 <= timestamp <= 0xFFFFFFFF:
        raise ValueError(f"timestamp must be a uint32, got {timestamp}")
    return build_delta3_config_write_payload(
        config_field=_STREAM_WORK_MODE_FIELD,
        value=0,
        device_sn=device_sn,
        seq=seq,
        companions=((6, timestamp),),
        submessage=encode_field_varint(subfield, 1),
        source="ios",
    )


# Fields of a reported Stream task (field 584 entry) that a switch write sends
# back as reported: 5 running, 8 repeat, 9 weekdays or date, 10 window and
# 11 the charge container with one entry per unit (#738).
_TASK_ECHO_FIELDS = (5, 8, 9, 10, 11)
# Every field a reported task was seen with; anything else refuses the write.
_TASK_KNOWN_FIELDS = frozenset({2, 3, 4, 5, 8, 9, 10, 11, 12})
_TASK_ECHO_WIRE = {5: 0, 8: 0, 9: 0, 10: 2, 11: 2}
# Field 8 codes a switch write may send: daily, weekly, once.
STREAM_TASK_SWITCH_REPEATS = frozenset({1, 2, 4})
_STREAM_TASK_WRITE_FIELD = 595
_STREAM_TASK_UPDATE = 2


def _raw_task_fields(entry: bytes) -> list[tuple[int, int, int, bytes]]:
    """Split one task entry into (field, wire type, value, raw bytes).

    Reads the entry with the parser's own `_iter_fields`. The raw bytes are
    the field rebuilt in minimal encoding: tag plus the varint's own bytes, or
    `encode_field_bytes` of the length-delimited value. For every recorded
    entry that equals the bytes the unit sent. The value is the
    varint, or the length for a length-delimited field. A truncated entry or
    another wire type raises ValueError.
    """
    try:
        fields = _iter_fields(entry, strict=True)
    except IndexError as err:
        raise ValueError("truncated task entry") from err
    out: list[tuple[int, int, int, bytes]] = []
    for number, wire, raw in fields:
        if wire == 0:
            out.append(
                (number, wire, _varint_value(raw), encode_varint(number << 3) + raw)
            )
        elif wire == 2:
            out.append((number, wire, len(raw), encode_field_bytes(number, raw)))
        else:
            raise ValueError(f"task field {number} has wire type {wire}")
    return out


# Power of a discharge task (Discussion #864): 100 W steps from 100 W, and the
# ceiling the unit reports, which need not be a multiple of 100 (790 W on the
# recorded BK11).
STREAM_TASK_POWER_MIN_W = 100
STREAM_TASK_POWER_STEP_W = 100
# The ceiling until the unit has reported one, and the highest plausible one.
_STREAM_TASK_POWER_DEFAULT_UPPER_W = 800
_STREAM_TASK_POWER_PLAUSIBLE_W = 3600


def stream_task_power_upper_w(feed_max_w: int | None, safety_max_w: int | None) -> int:
    """Return the highest discharge task power the unit allows, in watts.

    The higher of its two reported ceilings (fields 727 and 1543). A value
    outside 1 to 3600 W is no ceiling: 800 W stands in for the first, and the
    second then does not count.
    """
    feed = _STREAM_TASK_POWER_DEFAULT_UPPER_W
    if feed_max_w is not None and 0 < feed_max_w <= _STREAM_TASK_POWER_PLAUSIBLE_W:
        feed = feed_max_w
    safety = 0
    if safety_max_w is not None and 0 < safety_max_w <= _STREAM_TASK_POWER_PLAUSIBLE_W:
        safety = safety_max_w
    return max(feed, safety)


def build_stream_task_entry(
    base_entry: bytes,
    slot: int,
    kind: str,
    *,
    enabled: bool | None = None,
    power_w: int | None = None,
) -> bytes:
    """Build the update entry of one Stream Ultra task from `base_entry`.

    The entry is 2 = 2 (update, the only operation this builder emits), 3 the
    slot, 4 = 1 when on and absent when off, then fields 5, 8, 9, 10 and 11 as
    raw bytes exactly as in `base_entry`, and 12 the power of a discharge task
    or 0 for a charge task (the report leaves 12 out there, the app writes 0).
    `enabled` and `power_w` replace their field, None keeps what the base has.

    `base_entry` is the task's field 584 entry from the last report, or an
    entry this function built from it. Refused with ValueError: a slot or kind
    the entry does not show, a repeat other than daily, weekly or once (a
    run-out task reports 0), a field the recorded tasks never carried, and a
    power for a charge task.
    """
    if kind not in ("charge", "discharge"):
        raise ValueError(f"unknown task kind {kind!r}")
    if power_w is not None and kind != "discharge":
        raise ValueError(f"a {kind} task has no power to set")
    fields = _raw_task_fields(base_entry)
    numbers = [number for number, _w, _v, _r in fields]
    if len(numbers) != len(set(numbers)):
        raise ValueError("task entry repeats a field")
    unknown = set(numbers) - _TASK_KNOWN_FIELDS
    if unknown:
        raise ValueError(f"task entry carries unknown fields {sorted(unknown)}")
    by_number = {number: (wire, value, raw) for number, wire, value, raw in fields}
    for number, wire in (
        (2, 0),
        (3, 0),
        (4, 0),
        (12, 0),
        *_TASK_ECHO_WIRE.items(),
    ):
        if number in by_number and by_number[number][0] != wire:
            raise ValueError(f"task field {number} has an unexpected wire type")
    if 3 not in by_number or by_number[3][1] != slot:
        raise ValueError(f"reported entry is not task {slot}")
    if 10 not in by_number:
        raise ValueError("reported task has no window")
    repeat = by_number[8][1] if 8 in by_number else 0
    if repeat not in STREAM_TASK_SWITCH_REPEATS:
        raise ValueError(f"repeat {repeat} not supported")
    is_charge = 11 in by_number
    if is_charge != (kind == "charge"):
        raise ValueError(f"reported task {slot} is not a {kind} task")
    if kind == "discharge" and 12 not in by_number:
        raise ValueError("reported discharge task has no power")
    if enabled is None:
        enabled = 4 in by_number and by_number[4][1] == 1

    entry = bytearray()
    entry += encode_field_varint(2, _STREAM_TASK_UPDATE)
    entry += encode_field_varint(3, slot)
    if enabled:
        entry += encode_field_varint(4, 1)
    for number in _TASK_ECHO_FIELDS:
        if number in by_number:
            entry += by_number[number][2]
    if is_charge:
        entry += encode_field_varint(12, 0)
    elif power_w is not None:
        entry += encode_field_varint(12, power_w)
    else:
        entry += by_number[12][2]
    return bytes(entry)


def wrap_stream_task_entry(
    entry: bytes,
    device_sn: str,
    seq: int = 0,
    timestamp: int | None = None,
) -> bytes:
    """Wrap one task entry in the app's 254/17 frame.

    Field 6 is the Unix timestamp, field 595 holds the entry. A timestamp that
    is not a uint32 is refused with ValueError.
    """
    if timestamp is None:
        timestamp = int(time.time())
    if not 0 <= timestamp <= 0xFFFFFFFF:
        raise ValueError(f"timestamp must be a uint32, got {timestamp}")
    return build_delta3_config_write_payload(
        config_field=_STREAM_TASK_WRITE_FIELD,
        value=0,
        device_sn=device_sn,
        seq=seq,
        companions=((6, timestamp),),
        submessage=encode_field_bytes(1, entry),
        source="ios",
    )


def build_stream_task_enabled_payload(
    reported_entry: bytes,
    slot: int,
    kind: str,
    enabled: bool,
    device_sn: str,
    seq: int = 0,
    timestamp: int | None = None,
) -> bytes:
    """Build the Stream Ultra task on/off SET frame from the reported task.

    Only the on/off flag changes; see `build_stream_task_entry` for the entry
    and what is refused. Recorded app toggles of daily, weekly and once tasks
    on a BK11 come out byte for byte identical (#738).
    """
    entry = build_stream_task_entry(reported_entry, slot, kind, enabled=enabled)
    return wrap_stream_task_entry(entry, device_sn, seq, timestamp)


def build_stream_task_power_payload(
    reported_entry: bytes,
    slot: int,
    kind: str,
    power_w: int,
    upper_w: int,
    device_sn: str,
    seq: int = 0,
    timestamp: int | None = None,
) -> bytes:
    """Build the Stream Ultra discharge task power SET frame.

    Only field 12 changes; see `build_stream_task_entry` for the entry and
    what is refused. The recorded app edit of a weekly task from 300 to 400 W
    on a BK11 comes out byte for byte identical (#738).

    Refused with ValueError on top: a power that is not an int, and one that
    is neither a 100 W step from 100 W up to `upper_w` nor `upper_w` itself.
    """
    if type(power_w) is not int:
        raise ValueError(f"power must be a whole number, got {power_w!r}")
    if not STREAM_TASK_POWER_MIN_W <= power_w <= upper_w or (
        power_w % STREAM_TASK_POWER_STEP_W and power_w != upper_w
    ):
        raise ValueError(
            f"{power_w} W is neither a {STREAM_TASK_POWER_STEP_W} W step from "
            f"{STREAM_TASK_POWER_MIN_W} W nor the maximum of {upper_w} W"
        )
    entry = build_stream_task_entry(reported_entry, slot, kind, power_w=power_w)
    return wrap_stream_task_entry(entry, device_sn, seq, timestamp)


def build_stream_led_brightness_payload(
    brightness_pct: int,
    device_sn: str,
    seq: int = 0,
) -> bytes:
    """Build the hardware-confirmed Stream AC Pro LED ConfigWrite frame."""
    if not 0 <= brightness_pct <= 100:
        raise ValueError(f"brightness_pct must be 0..100, got {brightness_pct}")
    return build_delta3_config_write_payload(
        config_field=384,
        value=brightness_pct,
        device_sn=device_sn,
        seq=seq,
        source="ios",
    )


def build_delta3_config_write_payload(
    config_field: int,
    value: int | float,
    device_sn: str,
    seq: int = 0,
    nested: bool = False,
    companions: tuple[tuple[int, int | float], ...] = (),
    submessage: bytes | None = None,
    source: str | None = None,
    dest: int = 2,
    float32: bool = False,
) -> bytes:
    """Build a Delta 3 ConfigWrite SET frame for the app WebSocket channel.

    A frame normally carries exactly one changed setting: the pdata holds only
    the field being written, the device keeps everything else untouched. Some
    settings are the exception and are only processed as a group; `companions`
    carries the remaining members of such a group. A group frame missing a
    member is dropped by the device **without any answer at all**, so silence
    rather than a rejection is the symptom to look for.

    The header replicates the app frame so the device routes it on the /app/
    topic - verified against hardware (ack plus readback of the new value).

      1  pdata            8  cmd_func = 254   14 seq
      2  src = 32         9  cmd_id = 17      16 version = 3
      3  dest = 2        10  data_len         17 payload_ver = 1
      4  d_src = 1       11  need_ack = 1     25 device_sn (string)
      5  d_dest = 1
      7  check_type = 3

    Args:
        config_field: ConfigWrite field number of the setting.
        value: Varint value to write (booleans as 0/1).
        device_sn: Device serial number (required for /app/ routing).
        seq: Sequence number (0 = auto-generate from timestamp).
        nested: True for settings wrapped in a submessage (inner field 1).
        companions: further (field, value) pairs that belong in the same frame.
            Not combinable with `nested`. Beside a `submessage` they are
            varints, written in ascending field order around it, which is how
            the Stream task write carries its timestamp (field 6).
        submessage: pre-encoded body for settings whose value is a message
            rather than a scalar, written as the length-delimited value of
            `config_field`. `value` is ignored when this is given. Not
            combinable with `nested`.
        source: optional app identifier for header field 23, for example
            ``ios``. The Stream AC Pro frames carry it because the captures
            they were reproduced from did; the Delta 3 frames omit it.
        dest: header field 3, the device-family routing id. Delta 3 keeps the
            default of 2; WAVE 3 (AC71) needs 66, measured against hardware
            replies (PLAN-047).
        float32: True writes `value` as a little-endian float32 (wire type 5)
            instead of a varint - the WAVE 3 setpoint fields need this.
            `companions` is allowed together with `float32` (the WAVE 3
            constant-temperature band writes two float32 fields in one
            frame); `nested` and `submessage` are not.

    Returns:
        Binary protobuf payload ready to publish on the SET topic.
    """
    if float32 and (submessage is not None or nested):
        raise ValueError("float32 writes carry no submessage or nesting")

    if seq == 0:
        seq = int(time.time() * 1000) & 0x7FFFFFFF

    if float32:
        # Ascending field order, same reasoning as the varint branch below.
        fields = sorted([(config_field, value), *companions])
        pdata = b"".join(encode_field_fixed32(f, v) for f, v in fields)
    elif submessage is not None:
        parts: list[tuple[int, bytes]] = [
            (config_field, encode_field_bytes(config_field, submessage))
        ]
        for f, v in companions:
            if not isinstance(v, int):
                raise TypeError("companions beside a submessage take int values")
            parts.append((f, encode_field_varint(f, v)))
        pdata = b"".join(chunk for _f, chunk in sorted(parts, key=lambda p: p[0]))
    elif nested:
        if not isinstance(value, int):
            # Every current caller with nested=True passes an already-int
            # value (float32=True is what routes a float through
            # encode_field_fixed32 instead) - this guards a future caller
            # that violates that contract, raising here rather than letting
            # encode_varint fail deeper on a bitwise op over a float.
            raise TypeError(
                "nested ConfigWrite fields take an int value; float32=True "
                "routes floats through fixed32 instead"
            )
        pdata = encode_field_bytes(config_field, encode_field_varint(1, value))
    else:
        # Ascending field order, which is what the app's protobuf runtime
        # emits. Whether the device cares is unproven; matching the app costs
        # nothing and removes one variable.
        fields = sorted([(config_field, value), *companions])
        int_fields: list[tuple[int, int]] = []
        for f, v in fields:
            if not isinstance(v, int):
                # Same guard as the nested branch above: a genuine float only
                # ever reaches this function with float32=True, which never
                # falls into this branch.
                raise TypeError(
                    "varint ConfigWrite fields take int values; float32=True "
                    "routes floats through fixed32 instead"
                )
            int_fields.append((f, v))
        pdata = b"".join(encode_field_varint(f, v) for f, v in int_fields)

    header = bytearray()
    header.extend(encode_field_bytes(1, pdata))  # pdata
    header.extend(encode_field_varint(2, 32))  # src = 32 (App)
    header.extend(encode_field_varint(3, dest))  # dest
    header.extend(encode_field_varint(4, 1))  # d_src
    header.extend(encode_field_varint(5, 1))  # d_dest
    header.extend(encode_field_varint(7, 3))  # check_type
    header.extend(encode_field_varint(8, 254))  # cmd_func
    header.extend(encode_field_varint(9, 17))  # cmd_id = ConfigWrite
    header.extend(encode_field_varint(10, len(pdata)))  # data_len
    header.extend(encode_field_varint(11, 1))  # need_ack
    header.extend(encode_field_varint(14, seq))  # seq
    header.extend(encode_field_varint(16, 3))  # version
    header.extend(encode_field_varint(17, 1))  # payload_ver
    if source is not None:
        header.extend(encode_field_bytes(23, source.encode("ascii")))  # from
    header.extend(encode_field_bytes(25, device_sn.encode("ascii")))  # deviceSn

    return encode_field_bytes(1, bytes(header))


def build_stream_ac_outlet_payload(
    outlet: int,
    enabled: bool,
    device_sn: str,
    seq: int = 0,
) -> bytes:
    """Build a Stream AC Pro AC outlet ConfigWrite frame."""
    if outlet not in (1, 2):
        raise ValueError(f"outlet must be 1 or 2, got {outlet}")
    return build_delta3_config_write_payload(
        config_field=380 if outlet == 1 else 381,
        value=int(enabled),
        device_sn=device_sn,
        seq=seq,
        source="ios",
    )


def build_energy_stream_deactivate_payload(seq: int = 0) -> bytes:
    """Build the payload to deactivate energy_stream_report."""
    if seq == 0:
        seq = int(time.time() * 1000) & 0x7FFFFFFF

    switch_bytes = encode_field_varint(1, 0)  # emsOpenEnergyStream = false

    header = bytearray()
    header.extend(encode_field_bytes(1, switch_bytes))
    header.extend(encode_field_varint(2, 32))
    header.extend(encode_field_varint(3, 96))
    header.extend(encode_field_varint(4, 1))
    header.extend(encode_field_varint(5, 1))
    header.extend(encode_field_varint(8, 96))
    header.extend(encode_field_varint(9, 97))
    header.extend(encode_field_varint(10, len(switch_bytes)))
    header.extend(encode_field_varint(11, 1))
    header.extend(encode_field_varint(14, seq))
    header.extend(encode_field_varint(16, 3))
    header.extend(encode_field_varint(17, 1))

    return encode_field_bytes(1, bytes(header))
