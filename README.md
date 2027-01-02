# Roadrunner: a high resolution filament motion sensor

![Preview](images/assembly.png)

## Contents

- [Features](#features)
- [TODO](#todo)
- [Build guide](#build-guide)
- [Klipper installation](#klipper-installation)
- [Configuration](#configuration)
- [Usage](#usage)

## Features

- [x] High-resolution, sub-millimetre motion detection
- [x] Direction detection for extrusion and retraction
- [x] Filament-presence detection and NeoPixel status indication
- [x] UART, I2C, and USB-serial sensor transports
- [x] Klipper runout, under-extrusion, and calibration support
- [x] A USB-serial sensor that stops answering, or is unplugged and plugged back
  in, reconnects by itself without holding up the print
- [x] Persistent provisioned device identities with safe USB diagnostics
- [x] Direct USB maintenance and ROM BOOTSEL recovery
- [x] A board without a valid identity refuses to serve sensor data
- [x] Board identity, firmware version and variant in the Klipper printer
  object, for host tools to map a sensor to its USB device - on every
  transport, UART included
- [x] A digest of the firmware image the board is actually running, so a host
  tool can tell a bad or mismatched flash write from a good one
- [x] Klipper provisions an unprovisioned board on connect, over the sensor bus
  it is already wired to (I2C or UART) or over USB serial — no USB cable or
  workstation needed

Provisioned USB serials use the `RR-<26 base32 UUID>` namespace. An ordinary
UF2 update preserves the identity record; the direct-USB `CLEAR_IDENTITY`
maintenance command is the only way to clear it.

**A Roadrunner serves no sensor data on any transport — I2C, UART, or USB —
until it has a valid identity. This is by design**, not a bug: it is the
invariant that keeps every provisioning path safe to use without its own
hand-written guard (see `docs/roadrunner-identity-gate-design.md`). A board
that is flashed and never provisioned, or whose identity record cannot be
trusted (a conflicting or unreadable record, not only an absent one), is
inert; on I2C and UART it announces this with a short amber LED burst every
30 seconds, and the absence of that burst on the next boot after
provisioning is the confirmation it worked. If your Roadrunner "does not
work" after flashing, provision it first.

A board can be provisioned two ways. Over USB, the direct admin
`PROVISION_UUID` opcode works on all six firmware images (see
[`docs/roadrunner-usb-admin-protocol.md`](docs/roadrunner-usb-admin-protocol.md)).
Over I2C or UART, the board accepts a UUID written to staging registers
`0x50`–`0x53` and a CRC-checked commit at `0x54`, and only while it is
unprovisioned; a provisioned board ignores every write on the sensor bus (see
[`docs/roadrunner-sensor-bus-provisioning-design.md`](docs/roadrunner-sensor-bus-provisioning-design.md)).
The ways to reach them:

- mcu-updater, opt-in automatic provisioning
- mcu-updater, manual provisioning
- a standalone USB provisioning script (planned; see
  `docs/roadrunner-identity-gate-design.md`)
- the Klippy extra, on connect (on by default, `auto_provision: False` to opt
  out) — over the transport it is configured with

With the Klippy extra, an I2C or UART board provisions itself on the first
Klipper start: the extra generates a UUID, writes it, the board reboots, and
the log shows `provisioned as RR-…`. Nothing in `printer.cfg` changes, because
a pin or an address does not name the board. A `serial:` board provisions the
same way, but its `/dev/serial/by-id` path contains the serial, so Klipper
stops with a config error naming the new path to put in `printer.cfg`.

## TODO

- [ ] Add GitHub Actions firmware build and release artifacts, plus repeatable
  protocol validation on a bench board.
- [ ] Confirm the image digest on a bench board: that `__flash_binary_end`
  gives the same length the UF2 covers, that `scripts/uf2_image_digest.py`
  reproduces what the board reports for a real build, and that the ~16 ms
  first-read cost does not disturb the sensor poll. Nothing in this feature
  has run on hardware yet.

- [ ] Clear `_unhealthy` when the sensor is re-enabled. A disconnect mid-print
  pauses once and latches `_unhealthy` True. `_handle_printing` clears `_runout`
  and `_underextruding` but not `_unhealthy`, and the flag is only cleared in the
  healthy branch of `_check_print_issues`, which is skipped while the sensor is
  disabled. So the documented recovery — `SET_FILAMENT_SENSOR ENABLE=0`, `RESUME`,
  re-enable — silently restores no protection if the board has not come back
  yet: the handler is guarded by `if not self._unhealthy`, which is already True.
  Re-enabling after the board returns works correctly.

Most 3D printer motion sensors are bulky, slow to trigger, prone to false positives, and have a high detection distance meaning a large amount material is extruded before actually detecting a runout, leading to poor layer adhesion and failed prints after a runout.

The Roadrunner motion sensor is based on a magnetic rotary encoder which can detect sub-millimeter movement in the filament for accurate extrusion length measurement, in addition to an IR sensor which can instantly detect filament runout. With the combination of both sensors and a dedicated RP2040-Zero board for collecting data, the Roadrunner can detect which type of issue is affecting a print, between simply reaching the end of a spool, the filament no longer moving, or the filament moving but at a lower than expected rate of extrusion.

By leveraging the higher precision of the sensor, it's possible to determine the length, speed and volumetric flow that are expected and compare them to the actual measured values in real time which gives us a reasonable approximation of _how much_ the filament is being under-extruded by. A simple to use `CALIBRATE_MAX_FLOW` command is provided to perform free-air extrusion tests and automatically benchmark the maximum volumetric flow of any temperature/nozzle/material combination.

## Build guide

This is an open-source project, so you can build your own!

See the [bill of material](manual/BOM.md) and the [assembly manual](manual/ASSEMBLY.md).

## Klipper installation

Clone the repository and create a symlink to the sensor code:

```
cd ~
git clone --depth 1 --single-branch https://github.com/Vylyne/roadrunner.git roadrunner-filament-sensor
~/roadrunner-filament-sensor/install.sh
```

Restart klipper for the new sensor type to be recognized:
```
sudo service klipper restart
```

To get automatic updates within moonraker, add the following block at the end of `moonraker.conf`:
```ini
[update_manager roadrunner-filament-sensor]
type: git_repo
path: ~/roadrunner-filament-sensor
origin: https://github.com/Vylyne/roadrunner.git
install_script: install.sh
primary_branch: main
managed_services: klipper
```

### USB serial recovery

When a `serial:` sensor stops answering, the extra resets that one USB device and
opens its port again. This happens in the background, so it does not hold up
Klipper. There is no runout detection until the sensor answers again, which
normally takes under a second. If that fails, it tries again after 5 seconds and
then less and less often, up to once a minute.

The reset needs write access to the USB device. On Debian the `picotool` package
installs a udev rule that gives it to the `plugdev` group. Without it, add your
own rule in `/etc/udev/rules.d/60-roadrunner.rules` and reconnect the sensor:

```
SUBSYSTEM=="usb", ATTR{idVendor}=="2e8a", ATTR{idProduct}=="000a", ATTR{product}=="Roadrunner", MODE="0660", GROUP="plugdev"
```

The user running Klipper has to be in that group. Without this access Klipper logs
`Could not reset the USB connection`, and the sensor only comes back once it is
unplugged and plugged in again.

## Configuration

Add the following configuration to your `printer.cfg`:

```
[high_resolution_filament_sensor roadrunner]
extruder: extruder
#  The extruder to which this sensor is attached
uart_rx_pin: P0.0
uart_tx_pin: P0.1
#  TX and RX pins for UART communication, leave out if i2c or USB serial is used (see below).
#i2c_address: 64
#  The address of the sensor on the I2C bus, the default is 64 (0x40). Only
#  change this if you attach more than one sensor on the same I2C bus.
#i2c_mcu: mcu
#  The mcu on which the sensor is connected.
#i2c_bus: i2c1
#  The I2C bus to which the sensor is connected on the mcu.
#serial: /dev/serial/by-id/usb-Raspberry_Pi_Pico_E66130100F655734-if00
#  The serial port over which the sensor is connected. Find with `ls -alh /dev/serial/by-id`.
pause_on_runout: False
#  Whether or not to pause the print automatically when a runout
#  condition is triggered.
runout_gcode: RESPOND TYPE=command MSG='Filament runout detected'
#  The gcode to execute when a runout condition is detected.
invert_direction: False
# If the measured distance/speed values are negative, change this to True.
rotation_distance: 23.4
# The length of filament which corresponds to a full 360 degree rotation
# of the magnet over the rotary encoder. A good starting point is the
# circumference of the BMG gears in the sensor.
underextrusion_max_rate: 0.5
# What rate of underextrusion can be tolerated, as a value between 0.0 and 1.0.
# The rate is calculated by comparing the extruder position to the measured
# filament length over a certain period. A rate of 0.0 means the measured
# filament motion matches the expected extrusion distance over the period.
# A rate of 1.0 means no filament motion was detected at all when some motion
# was expected for the extruder.
underextrusion_period: 5
# How long should the underextrusion rate stay above the max rate before
# a runout is triggered.
hysteresis_bits: 3
# How many bits to ignore from the magnetic rotary encoder's angle data.
# This setting determines the minimum detectable change in position
# for the sensor. Configuring this too low can result in flapping between
# two adjacent positions even when the filament is not moving.
#auto_provision: True
# Give an unprovisioned board a new identity the first time Klipper reads it
# after starting. The board refuses to serve sensor data until it has one.
# Set to False to provision boards some other way, such as mcu-updater.
```

Two virtual pins are created for each sensor, which can be used to configure a [`filament_motion_sensor`](https://www.klipper3d.org/Config_Reference.html#filament_motion_sensor) or a [`filament_switch_sensor`](https://www.klipper3d.org/Config_Reference.html#filament_switch_sensor). This is mainly for convenience of use with user interfaces like mainsail/fluid. The virtual motion sensor will be triggered as soon as the sensor moves by the minimum detectable distance. The switch sensor will trigger when the IR sensor detects the filament is present. Both objects will work independently of the runout detection algorithm implemented in `high_resolution_filament_sensor` which considers additional factors such as underextrusion.

An example configuration would look like:

```
[filament_motion_sensor roadrunner_motion]
detection_length: 2
extruder: extruder
switch_pin: virtual_motion_sensor:roadrunner
pause_on_runout: False
runout_gcode: RESPOND TYPE=command MSG='Filament motion sensor detected a runout'
event_delay: 0.1

[filament_switch_sensor roadrunner_switch]
switch_pin: virtual_switch_sensor:roadrunner
pause_on_runout: False
runout_gcode: RESPOND TYPE=command MSG='Filament switch sensor detected filament is no longer present'
event_delay: 0.1
```

##### Board identity in the printer object

The extra reads the board's identity register window once, when the board
first answers, and reports it in the printer object. It is static between
reboots, so it is not re-read on every poll; the extra asks again when a
sensor that had gone away comes back, since the board that returned is not
necessarily the board that left.

```
"identity": {
    "provisioned": true,
    "state": "ok",             # none / ok / conflict / io error / unknown
    "serial": "RR-...",
    "firmware_version": "...",
    "transport": "usb",        # i2c / uart / usb, as built into the firmware
    "led_order": "grb"         # rgb / grb
},
"firmware_image": {
    "algorithm": "crc32-iso-hdlc",
    "digest": "0xbbe38aa9",
    "start": 268435456,        # 0x10000000, the XIP base
    "length": 205124           # bytes the digest covers
},
"connection": {
    "port": "/dev/serial/by-id/...",   # as configured, usbserial only
    "device_path": "/dev/ttyACM0",     # what that resolves to
    "reads_ok": 1234,
    "reads_failed": 0,
    "consecutive_failures": 0,
    "resets": 0                        # board restarts seen, never read failures
}
```

`connection.resets` counts board restarts. The firmware serves milliseconds
since boot at register `0x25`, saturating at `0xfffffffe` rather than wrapping,
so the value only goes down when the board resets. When it does, the extra
holds the reported position until the encoder is reading again, rebases, and
records no distance across the reset, so a brownout no longer shows up as one
huge extrusion. Moves in flight at the reset are dropped rather than measured
short. Firmware without `0x25` is asked a few times and then left alone.

A host tool matches `identity.serial` against the USB serial descriptor of an
attached board, and `connection.device_path` against the port it enumerated
at. The keys are always present: before the first successful read the values
are `null` and the state is `"unknown"`, so a subscriber never sees a key
appear late.

`state` is the authoritative explanation for a board that answers but reports
no sensor data. An unprovisioned board fills every sensor register with `0xFF`
rather than going quiet, so without this field a refusing board and a dead one
look the same; the extra logs and reports the reason instead, and points at
`scripts/roadrunner_admin.py`.

**On a UART-wired board the identity fills in over the first few polls.**
Klipper's MCU-side `tmcuart` buffer holds ten bytes, and asking for more is an
MCU shutdown rather than a failed read, which caps this transport at four-byte
registers. The firmware serves the serial, firmware version and image range a
second time as four-byte chunks, and the extra reads a few chunks per sensor
poll rather than stalling one poll for all of them. Until the read completes
the fields stay `null`. I2C and usbserial read each field in one transaction.

`firmware_image` answers a different question from `identity.firmware_version`.
The version is a string the build stamps in - it says which source the board
claims to be. The digest is computed over the bytes the board is executing, so
it catches a truncated BOOTSEL copy that boots and behaves, or a board
carrying a build nobody expected. A host compares it against the same byte
range extracted from the `.uf2` it believes it flashed;
`scripts/uf2_image_digest.py` is the reference implementation of that
extraction, and `docs/roadrunner-usb-admin-protocol.md` carries the golden
vector both sides test against.

The digest is never reported bare. `algorithm` is always alongside it, because
"CRC32" names several mutually incompatible functions and two sides comparing
numbers from different ones agree on the field and disagree on the value
forever.

**It is not attestation.** The firmware computing the digest is the firmware
in question, so anything able to replace the image can replace the hasher and
report whatever it likes. It is evidence against accident, never against
substitution; which bytes were actually written stays a host-side record.

If the range fails to read, the digest is still reported with `start` and
`length` as `null`. That is enough to tell two boards apart or to compare a
board against a number recorded earlier, not enough to check one against a
file.

The flash UID (register `0x34`) is deliberately not reported: the protocol
document says hosts must not persist it, and anything in the printer object is
persisted. `scripts/roadrunner_admin.py` reads it for diagnostics instead.


## Usage

##### Calibration cheat sheet

Here's an example of a complete calibration workflow:

```
# Disable a few things for these tests
SET_PRESSURE_ADVANCE EXTRUDER=extruder ADVANCE=0
SET_Z_THERMAL_ADJUST TEMP_COEFF=0 ENABLE=0

# Optionally home the printer and move to a safe Z
G32
G0 Z100

# Check your sensor info
QUERY_FILAMENT_SENSOR SENSOR=roadrunner

# Find rotation_distance value, don't forget to save it in the sensor config & restart.
CALIBRATE_FILAMENT_SENSOR_ROTATION_DISTANCE SENSOR=roadrunner TEMP=250 LENGTH=30 SPEED=30 COUNT=10

# Find max flow for this extruder, save the graph of collected data for future reference (THIS WILL TAKE A WHILE)
CALIBRATE_MAX_FLOW SENSOR=roadrunner TEMP=250 START=1 STOP=40 SAVE_GRAPH=1

# Measure a G1 command at a high speed (e.g. 11.5mm/s = 690mm/m).
# Use a value that will produce a flow in the non-linear part of the curve in the previous graph.
FILAMENT_SENSOR_MEASURE SENSOR=roadrunner TEMP=250 SPEED=690 LENGTH=100 SAVE_GRAPH=1

# Enable nonlinear extrusion with coefficients suggested by `CALIBRATE_MAX_FLOW`
ENABLE_NONLINEAR_EXTRUSION SENSOR=roadrunner ENABLE=1 COEFFICIENTS=-0.1106867,1.1197162,-0.0347608,0.0028625

# Take same measurement again, the measured length and speed should show little deviation.
FILAMENT_SENSOR_MEASURE SENSOR=roadrunner TEMP=250 SPEED=690 LENGTH=100 SAVE_GRAPH=1

# Now check the result of the extrusion compensation by generating a new graph (THIS WILL TAKE A WHILE)
CALIBRATE_MAX_FLOW SENSOR=roadrunner TEMP=250 START=1 STOP=40 STEP=2 COUNT=2 SAVE_GRAPH=1
```

##### Calibrate the sensor's rotation distance:

The first thing to do is to calibrate the `rotation_distance` for the sensor itself. This is done
with `CALIBRATE_FILAMENT_SENSOR_ROTATION_DISTANCE`:

```
CALIBRATE_FILAMENT_SENSOR_ROTATION_DISTANCE SENSOR=roadrunner TEMP=250 LENGTH=30 SPEED=60 COUNT=10
```

* `TEMP`: The temperature to heat up the extruder heater at. Default is 200.
* `LENGTH`: The length of filament to retract. Default is 25.
* `SPEED`: The extrusion speed, in rotation per minute (e.g. 300 means 5mm/s). Default is 30 (0.50mm/s).
* `COUNT`: How many times to perform the test. Default is 10.

This macro will heat up the extruder heater to the specified temperature, retract the filament multiple times,
and calculate some stats. The measurement is done while retracting the filament to avoid introducing an error
due to the back-pressure in the nozzle. Make sure a length of filament at least `LENGTH` mm long can
be retracted while still being gripped by the extruder gears. For best results, perform this test at low
speed over a distance long enough for the sensor's gears can do one full rotation.

After the distance measurements are taken, they are sorted by frequency and the measurement with the highest frequency is used to calculate a new `rotation_distance`. For example, if 8/10 measurements read 25.62mm when 25mm was expected, the `rotation_distance`
was too high and a new value is automatically suggested. After saving the new `rotation_distance` in your sensor configuration, repeating the test with the same macro parameters should measure the correct distance. The deviation between measurements is reported relative to the minimum detectable change in position, a small deviation indicates repeatable measurements. While the sensor is
high precision, its accuracy and repeatability over multiple readings can be affected by real world factors such as
springiness in the PTFE tube, the attachement of the sensor to the body of the extruder, etc.

![Preview](images/example_rotation_distance.png)

##### Measure a G1 command

Extrude some filament using a G1 command, and print the result as measured by the sensor.

```
FILAMENT_SENSOR_MEASURE SENSOR=roadrunner TEMP=250 LENGTH=10 SPEED=120 COUNT=1
```

* `TEMP`: The temperature to heat up the extruder heater at. Default is 200.
* `LENGTH`: The length of filament to retract. Default is 10.
* `SPEED`: The extrusion speed, in rotation per minute (e.g. 300 means 5mm/s). Default is 120 (2mm/s).
* `COUNT`: How many times to perform the test. Default is 1.
* With the `SAVE_GRAPH=1` parameter, a graph of all measurements is saved to klipper's current working directory (usually `~/klipper/`).

The macro will run one or more G1 command until the desired length of filament is extruded. The macro will print stats for each move, as measured by the sensor.

Optionally if a graph is saved, the output will look like this:

![Preview](images/FILAMENT_SENSOR_MEASURE_timeline_0_20240118_100732.png)

##### Max flow calibration

The goal of this macro is to help determine the maximum volumetric flow for a given combination of filament, nozzle and temperature. Before starting, make sure your extruder's `filament_diameter` is correct, as well as the filament sensor's `rotation_distance`. For best results, the `STOP` value should be above or near the top of your extruder's expected maximum volumetric flow rate.

```
CALIBRATE_MAX_FLOW SENSOR=roadrunner TEMP=250 START=1 STOP=50 SAVE_GRAPH=1
```

* `TEMP`: The temperature to heat up the extruder heater at. Default is 200.
* `DURATION`: How long to extrude for during each test, used to determine the extrusion length (length = speed * duration). Default is 10 seconds.
* `START`: The minimum volumetric flow to test. Default is 5.
* `STOP`: The maximum volumetric flow to test. Default is 25.
* `STEP`: The amount by which to increment the volumetric flow between each test. Default is 1.
* `COUNT`: How many times to perform the test for each volumetric flow value. Default is 5.
* `MAX_SPEED_DEVIATION`: The percentage of deviation between the expected and the measured speed that will be considered acceptable. Used for recommending a maximum volumetric flow. Default is 0.05 (5%).
* With the `SAVE_GRAPH=1` parameter, a graph of all measurements is saved to klipper's current working directory (usually `~/klipper/`).

![Preview](images/example_max_flow.png)

This macro will warn when a given volumetric flow was so high that not all measurements could be taken at this rate. This often corresponds to the physical limit of the extruder, where the back-pressure is so high that the extruder cannot keep up and eats into the filament.

After the measurements are taken, this macro will look for a range of speeds where the deviation between the expected and measured speeds is below `MAX_SPEED_DEVIATION` percent. At higher speeds, the back-pressure in the nozzle will cause under-extrusion, this can be identified visually in the data graph (use `SAVE_GRAPH=1`) as a part of the curve where the exected and measured speeds start deviating sharply. A polynomial curve is fitted to the relationship between the expected vs measured speeds, which can be used to compensate for the under-extrusion at higher speeds.

Optionally if a graph is saved, the output will look like this:

![Preview](images/CALIBRATE_MAX_FLOW_measured_vs_expected_speed_20240117_195539.png)

##### Enable non-linear extrusion compensation (EXPERIMENTAL)

A `[non_linear_extrusion]` config section must be added for this command to work with a given extruder:
```
[non_linear_extrusion t0]
extruder: extruder
# Name of the extruder for which nonlinear extrusion compensation can optionally
# be enabled.
```

When non-linear extrusion compensation is enabled, the increase in pressure in the extruder will be compensated by increasing the requested speed of G1 commands. This applies to both extrude-only moves as well as regular printing moves. The compensation is only applied when using relative coordinates and only when a positive E distance is specified since retraction moves are not affected by pressure in the nozzle.

```
ENABLE_NONLINEAR_EXTRUSION EXTRUDER=extruder ENABLE=1 COEFFICIENTS=-0.1106867,1.1197162,-0.0347608,0.0028625
```

* `ENABLE`: 1 to enable, 0 to disable
* `COEFFICIENTS`: A list of comma-separated polynomial coefficients.
