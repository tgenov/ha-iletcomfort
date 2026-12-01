# KJRH-120L control protocol

Captured on 2026-11-12, 2026-11-14 and 2026-12-01 by intercepting the official iLetComfort iOS app (TLS
interception, no certificate pinning) while performing each action once. All control goes through the
Dollin cloud:

```
POST /midea/open/business/v1/appliance/control/hexadecimal
{"applianceCode": "<code>", "command": "<hex>"}
```

The confirmed group `00` writes below (`0x00`, `0x02`, `0x03`, `0x04`, `0x07`) are used by the
integration (v0.19.0, #149). So are the frames confirmed on 2026-12-01 (#69): weather curve on/off,
Auto, Fast DHW, TBH, Silent enable and Silent level. The curve type (`0x2d`), the Silent timer times
and the unvalidated frames in the last table are documented only and are not sent by the integration.

## Evidence levels

- Confirmed means the app sent the frame, the cloud acked it with code 0, and the new value showed up in
  the status frame and in the vendor `fullQuery` afterwards.
- Captured, not validated means the frame was recorded from the app and acked, but no read-back
  showed the effect. Do not build on these without a controlled test.

## Frame format

- Query: `ffff<ss><ss><ss>ff` reads status subtype `<ss>`. The response `data` is the `aa ...` status
  frame. The app reads subtypes 01, 02, 04, 05, 06, 07, 08, 09, 10, 30, 83 and 84 when it opens the
  device.
- Write: one or more `<grp><field><len><value...>ff` frames concatenated into a single `command`
  string. `<grp>` selects the data group the field belongs to, `<field>` is the field id, `<len>` the
  value length in bytes, then the value bytes. All values seen were 1 byte.

Groups seen: `00` is basic state (status subtype 0x01), `01` is the weekly timer, `02` is holiday,
silent and away date ranges.

For group `00`, field N lands at status `body[8+N]`, with `body = raw[10:-1]` and `body[0]` the subtype
byte (see `KJRH120L_SYSTEM_DECODE.md`). This holds for fields `0x00` to `0x07`, `0x0a`, `0x0b` and
`0x2d`. It does not hold for `0x36` (weather curve), whose state reads at `body[16]` and `body[80]`.
Other field ids were not checked.

For the Silent block of group `02`, field N lands at `body[N-0x32]` of status subtype 0x05. This was
checked for `0x3a`, `0x3b`, `0x3c` and `0x41`: `0x3a` and `0x3b` alone in the app, `0x3c` and `0x41`
alone in a script replay.

## Confirmed by read-back

| Action | Frame | Status byte | Notes |
|---|---|---|---|
| Zone 1 power | `00 00 01 <0/1> ff` | `body[8]` | Captured 2026-11-14. `zone1_power_state` and `zone2_power_state` follow, DHW is untouched. |
| DHW power | `00 02 01 <0/1> ff` | `body[10]` | The app's DHW on/off button. |
| Run mode | `00 03 01 <m> ff` | `body[11]` | `m`: heat is 3, cool is 2, auto is 5. Auto captured 2026-12-01: `body[11]` went 3, 5, 3. Auto was held for 10 seconds, so what the unit does under it (`runmode_under_auto`) was not observed. |
| Zone 1 setpoint | `00 04 01 <C> ff` | `body[12]` | Degrees C. Set 51, 63 and 50, each read back. Upstream tried field `0x08` here and it always forced 23 C. |
| DHW setpoint | `00 07 01 <C> ff` | `body[15]` | Set 39, read back. |
| TBH (tank backup heater) | `00 0a 01 <0/1> ff` | `body[18]` | Captured 2026-12-01, read back on and off. See the note on Fast DHW and TBH. |
| Fast DHW | `00 0b 01 <0/1> ff` | `body[19]` | Captured 2026-12-01, read back on and off, and the app showed the button on. |
| Zone 1 weather curve type | `00 2d 01 <n> ff` | `body[53]` | Set 1 and 6, each read back in the status frame and in `zone1_curve_type`. The valid range was not captured. |
| Zone 1 weather curve on/off | `00 36 01 <0/1> ff` | `body[16]` and `body[80]` | Both bytes follow the switch. The off direction (1 to 0) is in the app capture. The on direction (0 to 1) is in the script replay only, because the app made no status query after its curve-on writes. Which byte is `zone1_curve_state` and which is `zone1_heat_curve_state` is unknown: they moved together with the unit in heat mode. |

The app always sends the mode together with the Zone 1 setpoint. Both frames go in one command string:

```
00030103ff00040132ff   mode heat, Zone 1 setpoint 50
00030102ff00040132ff   mode cool, Zone 1 setpoint 50
00030105ff00040123ff   mode auto, Zone 1 setpoint 35
```

Field `0x01` is acked but changes nothing: `00010100ff`. It is the Zone 2 power byte (`body[9]`), but
the write has no effect on this unit. `zone2_power_state` follows Zone 1 power instead.

### Weather curve and the Zone 1 setpoint

With the curve on, the unit ignores the fixed Zone 1 setpoint and reports the curve's target in
`body[12]` and `zone1_temp_set`. On the captured unit, curve 6 at -5 C outdoor gave 52 on a setpoint of
35. Turning the curve off restored 35 in the next status read. In the script replay, at a different
outdoor temperature, curve on moved `body[12]` from 35 to 46 and curve off moved it back.

In the replay `body[33]` also went 0 to 1 with curve on and back with curve off. The app capture's
curve-off read does not show that byte changing, so its meaning is open.

What a `0x04` write does while the curve is on was not tested.

### Fast DHW and TBH

In the capture, the unit applied either request only when the tank was below the DHW setpoint. This
rests on two rejected cases and one accepted case. With the tank at 34 against a setpoint of 35, and at
48 against 45, the frame was acked with code 0 and no status byte changed, from the app and from a
script alike. With the tank at 48 and the setpoint raised to 55, both applied in the next status read.
In that accepted case a DHW setpoint write (`0x07` = 55) came just before, so the capture does not
separate the two causes. The earlier note that `0x0b` "did not apply" was this case. The
2026-11-12 capture also recorded both buttons as `0x0b`. They are separate fields.

A dropped request gives no error, so only the read-back state shows whether it took.

In the app, TBH is a momentary toggle that springs back by itself. The unit holds `body[18]` at 1
until it receives `00 0a 01 00 ff`.

### Silent

The app always sends the whole Silent block of group `02`, twelve fields in one command:

```
023a0101ff023b0100ff023c0100ff023d010cff023e0100ff023f010fff02400100ff02410100ff02420116ff02430100ff02440107ff02450100ff
```

| Field | Meaning | Status subtype 0x05 |
|---|---|---|
| `0x3a` | Silent enable | `body[8]` |
| `0x3b` | Level: 0 is Silent, 1 is Super silent | `body[9]` |
| `0x3c` | Timer 1 enable | `body[10]` |
| `0x3d` to `0x40` | Timer 1 start and end (12, 0, 15, 0 in the capture) | not diffed |
| `0x41` | Timer 2 enable | `body[15]` |
| `0x42` to `0x45` | Timer 2 start and end (22, 0, 7, 0 in the capture) | not diffed |

`0x3a` and `0x3b` were each toggled alone in the app, and the matching subtype 0x05 byte changed in the
app's next query. The app capture changed `0x3c` and `0x41` together only. A script replay on the same
day changed each one alone: `0x3c` moved `body[10]` and `0x41` moved `body[15]`. The time bytes are
read as hour then minute from their values.
No time was changed in the app, so that layout is not validated.

Status subtype 0x01 carries the resulting state: `body[21]` is `silence_set_state` and `body[31]` is
`silence_on_state`. With Silent on and no timer, both are 1. With a timer enabled and the clock outside
its window, `silence_set_state` is on and `silence_on_state` is off.

The unit holds `0x3a` at 1 while a timer enable is 1 (script replay, 2026-12-01, in the capture file):

- A frame with `0x3a` = 0 and `0x3c` = 1 read back with `body[8]` = 1 and `body[10]` = 1, and
  `silence_set_state` went on.
- With `0x3c` back to 0 and `0x41` = 1, `0x3a` = 0 in the same frame, `body[8]` stayed 1.
- With Silent on and timer 1 enabled, a frame with `0x3a` = 0 and `0x3c` = 1 changed nothing.
- `body[8]` and `silence_set_state` went to 0 only when a frame carried `0x3a` = 0 with both timer
  enables at 0.

Through all of these `silence_on_state` stayed 0. The pump clock was 08:28, outside both timer
windows.

The app clears the timer enable itself on Silent off (app capture, 2026-12-01, third session in the
capture file). With Silent on and timer 1 enabled, the main Silent switch sent `0x3a` = 0 and `0x3c` = 0
in one frame, with the times unchanged. The next reads showed `silence_set_state` 1 to 0 and `body[8]`
and `body[10]` at 0. Only timer 1 was armed in that capture. The app also sent Silent on and the timer 1
enable as one frame.

## Captured, not validated by read-back

| Action | Frame | Notes |
|---|---|---|
| Weekly timer master on/off | `00 a8 01 <0/1> ff` | The vendor `time_set_state` followed it in the 2026-11-12 session. |
| Weekly timer data | group `01`: `0x36` day bitmask (`0x7f` is all 7 days), `0x37` timer 1 enable, `0x38` to `0x4a` per-slot time and temperature | All slot values were 0 in the empty test. Slot layout is unknown. |
| Holiday | group `02`: `0x26` enable (1/0), `0x27` to `0x29` flags, `0x2a` to `0x2c` start Y/M/D, `0x2d` to `0x2f` end Y/M/D, `0x30` and `0x31` setpoints | The captured range ran from 2026-11-13 to 2026-11-20. Fields `0x27` to `0x29` are unknown (the app sent 1 for all three). Both setpoints were 25, and what they set is unknown. |
| Silent quiet-hours times | group `02`: `0x3d` to `0x40` and `0x42` to `0x45` | The enables and the level are confirmed above. The time bytes were never changed in the app. |
| Away date range | group `02`: `0x4e` enable, `0x4f` to `0x54` start and end Y/M/D, `0x58` flag | |

Single-field toggles also seen, never labelled during the capture: `00/0x46`, `00/0x4b` and `00/0x82`.
Each was sent as `00 <field> 01 <0/1> ff`.

## Raw capture

`KJRH120L_CONTROL_CAPTURE.txt` holds the hex commands and timings of the 2026-11-12 session, plus the
Zone 1 power and DHW power frames from 2026-11-14. It contains no account, token, appliance code or
serial number.

`KJRH120L_CONTROL_CAPTURE_2026-12-01.txt` holds the 2026-12-01 sessions: the app's writes for the
weather curve, Auto, Fast DHW, TBH and Silent, each followed by the bytes that changed in the app's own
status queries. Offsets in that file count from the start of the raw `aa ...` frame, so subtract 10 for
the `body[]` index. Subtype 0x10 is left out because it embeds the serial number. The app re-reads the
status only when the device screen opens, so some writes have no read line after them. The two script
replay sections at the end of the file fill those gaps: the curve type, the curve-on read-back, each
Silent timer enable alone, and the Silent off cases.

## Control reliability

The vendor cloud allows one active session per account. While the iLetComfort phone app is open and
logged in, it re-logs in repeatedly and invalidates other sessions. Commands sent from Home Assistant
or a script in that window return code 0 but may not reach the appliance. For reliable control, make
Home Assistant the only session: close the phone app, or give Home Assistant a separate iLetComfort
account. The upstream integration documents the same constraint for status reads.
