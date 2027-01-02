# High Resolution Filament Sensor
#
# Copyright (C) 2023 Francois Chagnon <fc@francoischagnon.net>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import os
import struct
import logging
import threading
import time
import typing
import uuid
import serialhdl
import serial
from . import bus, filament_switch_sensor, tmc_uart, high_resolution_filament_sensor_calibration as calibration

DEFAULT_I2C_TARGET_ADDR = 0x40
DEFAULT_I2C_SPEED = 100000

CHECK_RUNOUT_TIMEOUT = .100 # read sensor value at this interval

# How long a `serial:` read waits for a board that is not answering. One that
# is answers in a millisecond or two, and the read returns then.
SERIAL_REPLY_TIMEOUT = .050
# After this many polls in a row without a reply, a `serial:` board is no longer
# polled: each attempt holds up Klipper's reactor for the whole reply timeout,
# and at ten polls a second that is half of its time. Its port is recovered off
# the reactor instead. Retries start at SERIAL_RETRY_MIN seconds apart and
# double up to SERIAL_RETRY_MAX, for a board that is never coming back.
SERIAL_SILENT_POLLS = 3
SERIAL_RETRY_MIN = 5.
SERIAL_RETRY_MAX = 60.
# How long one recovery waits for the port to reappear after a USB reset.
SERIAL_REAPPEAR_TIMEOUT = 3.

# ioctl that makes the host reset a single USB device. From linux/usbdevice_fs.h:
# _IO('U', 20).
USBDEVFS_RESET = 0x5514
# The USB product string of a Roadrunner. Its vendor and product IDs are the
# Pico SDK defaults, so on their own they match any board using the SDK.
USB_PRODUCT = "Roadrunner"

# Seconds between attempts to read the identity window while the read is
# failing. Identity is static between reboots, so the successful read happens
# once; this only paces the retries.
IDENTITY_RETRY_TIMEOUT = 10.

# Consecutive failed reads of the boot marker (register 0x25) before the extra
# stops relying on it. Firmware that predates the register never answers it.
BOOT_MARKER_GIVE_UP = 10
# A board fresh out of reset reports a zeroed state until its encoder loop is
# running, and the first angle it reads can move the turn count. Position is
# rebased only once this many consecutive polls have seen the magnet detected.
REBASE_DETECTED_POLLS = 2

# Auto-provisioning over I2C and UART. After the commit the board reboots, and
# the only acknowledgement is reading its new serial back: the identity is
# re-read at this interval until it confirms, and a board that has not
# confirmed by the timeout is a failure.
PROVISION_REREAD_INTERVAL = 2.
PROVISION_TIMEOUT = 20.
# How long `serial:` waits for the USB admin reply to PROVISION_UUID.
PROVISION_ADMIN_REPLY_TIMEOUT = 2.

VIRTUAL_MOTION_PREFIX = 'virtual_motion_sensor'
VIRTUAL_SWITCH_PREFIX = 'virtual_switch_sensor'

class MagnetState:
    """" State of the rotary magnet encoder inside the sensor. """
    NOT_DETECTED = 1
    TOO_WEAK = 2
    TOO_STRONG = 3
    DETECTED = 4

    VALUES : dict[int, str] = {
        NOT_DETECTED: "not detected",
        TOO_WEAK: "too weak",
        TOO_STRONG: "too strong",
        DETECTED: "detected",
    }

    def __init__(self, value : int):
        self.value = value

    def __str__(self):
        return MagnetState.VALUES.get(self.value, "unknown")

    def __repr__(self):
        return "%s(value=%s)" % (self.__class__.__name__, repr(self.value))

class IdentityState:
    """ Result of the board's identity load, register 0x30.

    Any value other than OK means the board refuses to serve sensor data - see
    docs/roadrunner-identity-gate-design.md. ALREADY_PROVISIONED is part of the
    enum but is only ever returned by a provisioning attempt, so it is decoded
    here and not acted on. """
    NONE = 0
    OK = 1
    CONFLICT = 2
    ALREADY_PROVISIONED = 3
    IO_ERROR = 4

    VALUES : dict[int, str] = {
        NONE: "none",
        OK: "ok",
        CONFLICT: "conflict",
        ALREADY_PROVISIONED: "already provisioned",
        IO_ERROR: "io error",
    }

    def __init__(self, value : typing.Optional[int]):
        self.value = value

    def __str__(self):
        return IdentityState.VALUES.get(self.value, "unknown")

    def __repr__(self):
        return "%s(value=%s)" % (self.__class__.__name__, repr(self.value))

class IdentityRegister:
    """ Enum of registers carrying the board's identity.

    These are readable whether or not the board is provisioned: they are both
    the unprovisioned allow-list and the steady-state identity source, and one
    definition serves both.

    0x34 READ_FLASH_UID is deliberately absent. The protocol document says
    hosts must not persist it, and anything reported by get_status() is
    persisted - Moonraker caches printer objects and writes them to its logs.
    The admin script reads it for diagnostics instead. """
    STATE = 0x30
    SERIAL = 0x31
    FIRMWARE_VERSION = 0x32
    VARIANT = 0x33
    IMAGE_DIGEST = 0x35
    IMAGE_RANGE = 0x36

    # The firmware does not carry a length in its reply, so these are the
    # caller's half of an agreement with it. Source of truth is the register
    # table in docs/roadrunner-usb-admin-protocol.md.
    SIZES : dict[int, int] = {
        STATE: 1,
        SERIAL: 32,
        FIRMWARE_VERSION: 32,
        VARIANT: 2,
        IMAGE_DIGEST: 4,
        IMAGE_RANGE: 8,
    }

# Returned by read_identity() / read_firmware_image() when a chunked read used
# up this attempt's budget part-way. Distinct from None, which means the board
# did not answer: nothing failed, so the caller carries on at the next poll
# rather than waiting out the retry timer.
READ_PENDING = object()

class _ChunkBudgetSpent(Exception):
    """ Unwinds a chunked read out of read_identity() without a result. """

TRANSPORT_NAMES : dict[int, str] = {1: "i2c", 2: "uart", 3: "usb"}
LED_ORDER_NAMES : dict[int, str] = {1: "rgb", 2: "grb"}

# Register 0x35 is fixed to one algorithm by its definition rather than
# carrying an algorithm byte - that is what lets its four bytes fit the UART
# ceiling. A future algorithm would take a different register number, so this
# is a constant rather than something read off the board.
IMAGE_DIGEST_ALGORITHM = "crc32-iso-hdlc"

class FirmwareImage:
    """ A digest of the bytes the board is actually executing.

    This detects a bad or mismatched flash write - a truncated BOOTSEL copy
    that boots and behaves, or a board carrying a build nobody expected. It is
    not attestation: the firmware computing the digest is the firmware in
    question, so anything able to replace the image can replace the hasher.
    Treat it as evidence against accident, never against substitution.

    `start` and `length` are what a host needs to reconstruct the same byte
    range out of a .uf2 and compare. They come from a separate register, so a
    board can report a digest whose range failed to read; the digest alone is
    still enough to tell two boards apart, not enough to check one against a
    file. """

    def __init__(self, digest : typing.Optional[int],
                 start : typing.Optional[int] = None,
                 length : typing.Optional[int] = None):
        self.digest = digest
        self.start = start
        self.length = length

    def __repr__(self):
        return "%s(digest=%s, start=%s, length=%s)" % (
            self.__class__.__name__,
            "None" if self.digest is None else "%#010x" % (self.digest,),
            self.start, self.length)

    def get_status(self):
        """ The digest is labeled with its algorithm, never reported bare.

        A bare number is the failure this shape exists to prevent: two sides
        comparing digests computed by different functions agree on the field
        and disagree on the value forever. """
        return {
            "algorithm": None if self.digest is None else IMAGE_DIGEST_ALGORITHM,
            # A hex string rather than an int: it is an identifier to compare,
            # not a quantity to do arithmetic on, and it travels through
            # Moonraker's JSON unambiguously at any width.
            "digest": None if self.digest is None else "%#010x" % (self.digest,),
            "start": self.start,
            "length": self.length,
        }

    @staticmethod
    def unknown_status():
        """ The same shape with nothing filled in - see
        SensorIdentity.unknown_status for why this is built, not written. """
        return FirmwareImage(None).get_status()

class ProvisionRegister:
    """ The write-only staging registers of a locked board, I2C and UART only.

    Chunks 0-3 of the UUID go to 0x50-0x53, four bytes each, then COMMIT takes
    {0, 0, 0, crc8_atm(uuid)}. Bytes are sent in UUID order on both transports.
    See docs/roadrunner-sensor-bus-provisioning-design.md. """
    CHUNK_FIRST = 0x50
    COMMIT = 0x54
    CHUNK_SIZE = 4

# The USB admin protocol, as far as `serial:` provisioning needs it. The
# authority is docs/roadrunner-usb-admin-protocol.md.
ADMIN_SYNC = bytes([0x52, 0x52, 0x01])
ADMIN_OPCODE_PROVISION_UUID = 0x03
ADMIN_RESPONSE_BIT = 0x80
ADMIN_STATUS_OK = 0x00
ADMIN_STATUS_NAMES = {
    0x00: "OK", 0x01: "BAD_CRC", 0x02: "BAD_LENGTH", 0x03: "UNPROVISIONED",
    0x04: "ALREADY_PROVISIONED", 0x05: "IDENTITY_CONFLICT", 0x06: "IO_ERROR",
    0x07: "CONFIRMATION_REQUIRED",
}

CROCKFORD_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"

def crc8_atm(data) -> int:
    """ CRC-8/ATM: poly 0x07, init 0, MSB-first. The USB admin frame CRC, and
    the COMMIT check byte. Not Trinamic's bit-reversed CRC in tmc_uart. """
    crc = 0
    for byte in bytes(data):
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ 0x07) & 0xff if crc & 0x80 else (crc << 1) & 0xff
    return crc

def identity_serial(uuid_bytes : bytes) -> str:
    """ The serial a board provisioned with this UUID reports: "RR-" and the
    128 bits in 26 Crockford base32 characters, most-significant first, with
    two zero bits in front - rr_identity_serial() in rp2040/identity_record.c. """
    value = int.from_bytes(bytes(uuid_bytes), 'big')
    return "RR-" + "".join(CROCKFORD_ALPHABET[(value >> (125 - 5 * i)) & 0x1f]
                           for i in range(26))

def build_admin_frame(opcode : int, payload : bytes) -> bytes:
    body = ADMIN_SYNC + bytes([opcode, len(payload)]) + bytes(payload)
    return body + bytes([crc8_atm(body)])

def parse_admin_reply(data : bytes, opcode : int) -> typing.Optional[typing.Tuple[int, bytes]]:
    """ Find a complete, CRC-valid reply to `opcode` in `data`, and return its
    status and the rest of its payload; None while there is none yet. """
    header = ADMIN_SYNC + bytes([opcode | ADMIN_RESPONSE_BIT])
    start = 0
    while (start := bytes(data).find(header, start)) >= 0:
        if len(data) < start + 5:
            return None
        length = data[start + 4]
        end = start + 5 + length
        if len(data) < end + 1:
            return None
        if length >= 1 and crc8_atm(data[start:end]) == data[end]:
            return data[start + 5], bytes(data[start + 6:end])
        start += 1
    return None

def _generate_uuid() -> bytes:
    return uuid.uuid4().bytes

def decode_identity_string(data : typing.Optional[bytearray]) -> typing.Optional[str]:
    """ Decode a NUL-padded ASCII identity register.

    Replaces undecodable bytes rather than raising: this ends up in
    get_status(), and a garbled read must not take the status query down with
    it. """
    if not data:
        return None
    return bytes(data).split(b"\x00", 1)[0].decode("ascii", errors="replace")

class SensorIdentity:
    """ Which board this is, read from the identity register window.

    Static between reboots, so it is read once and cached. `state` is the
    anchor: it is the authoritative explanation for a board that answers but
    refuses to report sensor data. The remaining fields are best-effort: one
    that fails to read is left None rather than costing the state. """

    def __init__(self, state : typing.Optional[int], serial : typing.Optional[str] = None,
                 firmware_version : typing.Optional[str] = None,
                 transport : typing.Optional[int] = None,
                 led_order : typing.Optional[int] = None):
        self.state = IdentityState(state)
        self.serial = serial
        self.firmware_version = firmware_version
        self.transport = transport
        self.led_order = led_order

    @property
    def provisioned(self) -> bool:
        return self.state.value == IdentityState.OK

    def __repr__(self):
        return "%s(state=%s, serial=%s, firmware_version=%s)" % (
            self.__class__.__name__, str(self.state), repr(self.serial),
            repr(self.firmware_version))

    def get_status(self):
        """ JSON-safe, and the same keys whether or not a field was readable. """
        return {
            "provisioned": self.provisioned,
            "state": str(self.state),
            "serial": self.serial,
            "firmware_version": self.firmware_version,
            "transport": TRANSPORT_NAMES.get(self.transport),
            "led_order": LED_ORDER_NAMES.get(self.led_order),
        }

    @staticmethod
    def unknown_status():
        """ The same shape with nothing filled in, for before the first read.

        Built from an instance rather than written out again, so the two can
        not drift apart: a Moonraker subscriber keys off the shape of the
        object and a key that appears late is a key it never sees. """
        return SensorIdentity(None).get_status()

class SensorRegister:
    """ Enum of registers that can be read from the sensor. """
    ALL = 0x10
    MAGNET_STATE = 0x21
    FILAMENT_PRESENCE = 0x22
    FULL_TURNS = 0x23
    ANGLE = 0x24
    # Milliseconds since boot, saturating at 0xfffffffe; only a reset lowers
    # it. 0xffffffff is the locked-board fill, never a value.
    BOOT_MARKER = 0x25
    BOOT_MARKER_LOCKED = 0xffffffff

    def __init__(self, magnet_state, filament_presence, full_turns, angle):
        self.magnet_state = magnet_state
        self.filament_presence = filament_presence
        self.full_turns = full_turns
        self.angle = angle
        self.connected = not (magnet_state is None or
                                filament_presence is None or
                                full_turns is None or
                                angle is None)

class SensorEvent:
    """ A point-in-time reading from the sensor, which holds calculated
    values as well as additional printer state. """

    def __init__(self, eventtime : float, position : float, distance : float, epos : float):
        # eventtime at which this sensor reading was taken
        self.eventtime = eventtime

        # sensor position
        self.position = position

        # distance since previous reading from the sensor
        self.distance = distance

        # estimated extruder position at this eventtime
        self.epos = epos

    def __repr__(self):
        return "%s(eventtime=%s, position=%s, distance=%s, epos=%s)" % (
            self.__class__.__name__, self.eventtime, self.position, self.distance, self.epos)

class SensorUART(tmc_uart.MCU_TMC_uart_bitbang):
    """ Class for reading from the sensor via Klipper's native TMC uart driver. """

    def _remove_serial_bits(self, data : str) -> bytearray:
        """ Remove serial start and stop bits to a message in a bytearray. """
        mval = pos = 0
        for d in bytearray(data):
            mval |= d << pos
            pos += 8

        pos = 0
        res = bytearray()
        for i in range((len(data) * 8) // 10):
           shift = (i * 10) + 1
           res.append((mval >> shift) & 0xff)
        return res

    def _decode_read(self, reg : int, data : str) -> typing.Optional[bytearray]:
        """ Extract a uart read response message and returns the decoded message.
        Returns None when message cannot be verified. """
        decoded = self._remove_serial_bits(data)
        if len(decoded) < 5:
            return None
        if decoded[-1] != self._calc_crc8(decoded[:-1]):
            return None
        if decoded[0] != 0x05 and decoded[1] != 0xff:
            logging.warning("Received wrong message prefix: %s" % (decoded.hex(), ))
            return None
        if decoded[2] != reg:
            logging.warning("Received response for reg %02x (expected %02x)" % (decoded[2], reg))
            return None
        return decoded[3:-1]

    def reg_read(self, _instance_id, addr : int, reg : int, reg_length : int = 4) -> typing.Optional[bytearray]:
        """ Read a single register and returns a bytearray. """
        msg = self._encode_read(0xf5, addr, reg)
        read_length = (((4 + reg_length) * 10) + 7) // 8
        params = self.tmcuart_send_cmd.send([self.oid, msg, read_length])
        return self._decode_read(reg, params['read'])

class RegisterReaderGeneric:
    # The identity registers this transport can carry. Every transport can
    # read the whole window unless it says otherwise, and one cannot.
    image_registers = (IdentityRegister.IMAGE_DIGEST,
                       IdentityRegister.IMAGE_RANGE)

    identity_registers = (IdentityRegister.STATE, IdentityRegister.SERIAL,
                          IdentityRegister.FIRMWARE_VERSION, IdentityRegister.VARIANT)

    # Whether this transport carries the provisioning staging registers.
    # `serial:` does not: it provisions through the USB admin protocol.
    bus_provisioning = False

    def __init__(self): pass
    def read(self) -> SensorRegister: raise NotImplementedError('must be implemented in subclass')
    def read_reg(self, reg : int, length : int) -> typing.Optional[bytearray]:
        raise NotImplementedError('must be implemented in subclass')
    def write_reg(self, reg : int, data : bytes) -> bool:
        """ Write one register. True means the write was sent, not that the
        board accepted it: no transport reports a refusal. """
        raise NotImplementedError('must be implemented in subclass')

    def provision(self, uuid_bytes : bytes) -> bool:
        """ Stage a UUID in chunks and commit it. The board reboots if it
        accepts; the caller confirms by reading the serial back. """
        size = ProvisionRegister.CHUNK_SIZE
        for chunk in range(len(uuid_bytes) // size):
            if not self.write_reg(ProvisionRegister.CHUNK_FIRST + chunk,
                                  uuid_bytes[chunk * size:(chunk + 1) * size]):
                return False
        return self.write_reg(ProvisionRegister.COMMIT,
                              bytes([0, 0, 0, crc8_atm(uuid_bytes)]))

    def expect_reboot(self, rebooting : bool):
        """ Told True once a commit has been sent and False when provisioning
        settles either way. Only a transport on which a vanished board is
        fatal needs to act on it. """
        pass

    def discard_partial_reads(self):
        """ Forget any half-assembled identity field. Called when the board
        reconnects, since the board that came back may not be the one that
        went away. Only a transport that assembles fields across attempts has
        anything to forget. """

    def decode_all(self, data : typing.Optional[bytearray]) -> typing.Optional[SensorRegister]:
        """ Decode a READ_ALL payload, shared by the transports that read it
        in one go. """
        if not data or len(data) != 10:
            if data:
                error = "expected 10 bytes but got %d: '%s'" % (len(data), data.hex(), )
            else:
                error = "communication error"
            logging.warning(f"Reading from sensor failed: {error}")
            return

        magnet_state, filament_presence, full_turns, angle = struct.unpack('<BBll', data)
        if magnet_state == 0xff:
            # A board with no valid identity answers every sensor register
            # with 0xff rather than going quiet. Nothing here is real, so
            # report nothing; the sensor consults the identity window for the
            # reason and says so.
            return

        return SensorRegister(magnet_state, filament_presence, full_turns, angle)

    def read_identity(self) -> typing.Optional[SensorIdentity]:
        """ Read the identity window, or None when the board did not answer.

        STATE is the anchor: without it there is nothing to report and the
        caller should try again later. The rest is best-effort - a transport
        that cannot carry a field leaves it None rather than throwing away the
        state it did manage to read. """
        state = self.read_reg(IdentityRegister.STATE,
                              IdentityRegister.SIZES[IdentityRegister.STATE])
        if not state:
            return None

        fields = {}
        for reg in self.identity_registers:
            if reg != IdentityRegister.STATE:
                fields[reg] = self.read_reg(reg, IdentityRegister.SIZES[reg])

        variant = fields.get(IdentityRegister.VARIANT)
        if variant is not None and len(variant) != IdentityRegister.SIZES[IdentityRegister.VARIANT]:
            variant = None

        return SensorIdentity(
            state[0],
            serial=decode_identity_string(fields.get(IdentityRegister.SERIAL)),
            firmware_version=decode_identity_string(fields.get(IdentityRegister.FIRMWARE_VERSION)),
            transport=variant[0] if variant else None,
            led_order=variant[1] if variant else None,
        )

    def read_firmware_image(self) -> typing.Optional[FirmwareImage]:
        """ Read the image digest and the range it covers.

        The digest is the anchor here: without it there is nothing worth
        reporting, and the caller retries. The range is best-effort for the
        same reason the identity strings are - it does not fit every
        transport. """
        registers = self.image_registers
        digest = None
        if IdentityRegister.IMAGE_DIGEST in registers:
            digest = self.read_reg(
                IdentityRegister.IMAGE_DIGEST,
                IdentityRegister.SIZES[IdentityRegister.IMAGE_DIGEST])
        if not digest or len(digest) != IdentityRegister.SIZES[IdentityRegister.IMAGE_DIGEST]:
            return None

        start = length = None
        if IdentityRegister.IMAGE_RANGE in registers:
            image_range = self.read_reg(
                IdentityRegister.IMAGE_RANGE,
                IdentityRegister.SIZES[IdentityRegister.IMAGE_RANGE])
            if image_range is not None and \
                    len(image_range) == IdentityRegister.SIZES[IdentityRegister.IMAGE_RANGE]:
                start, length = struct.unpack("<LL", bytes(image_range))

        return FirmwareImage(struct.unpack("<L", bytes(digest))[0],
                             start=start, length=length)

class RegisterReaderUART(RegisterReaderGeneric):
    # Klipper's MCU-side tmcuart buffer is ten bytes (`uint8_t data[10]` in
    # klipper/src/tmcuart.c), and asking for more is not a failed read - it is
    # `shutdown("tmcuart data too large")`, which takes the printer down.
    # reg_read() below asks the MCU for (((4 + reg_length) * 10) + 7) // 8
    # bytes, which reaches exactly 10 at a 4-byte register, so four bytes is a
    # hard ceiling on this transport.
    #
    # So the firmware serves SERIAL, FIRMWARE_VERSION and IMAGE_RANGE a second
    # time as runs of stateless four-byte chunks - chunk n is base + n - and
    # read_reg() reassembles them. A long register with no chunk run is still
    # refused rather than attempted.
    MAX_REGISTER_LENGTH = 4
    CHUNK_BASES : dict[int, int] = {
        IdentityRegister.SERIAL: 0x37,
        IdentityRegister.FIRMWARE_VERSION: 0x40,
        IdentityRegister.IMAGE_RANGE: 0x48,
    }
    # NUL-padded strings: the chunk holding the terminator is the last one
    # worth asking for. IMAGE_RANGE is binary and 0x00000000 is a legal start
    # address, so a zero byte there is a value and it is always read in full.
    TEXT_REGISTERS = (IdentityRegister.SERIAL, IdentityRegister.FIRMWARE_VERSION)
    # A full identity is up to 18 chunk transactions, on top of the five the
    # sensor poll makes itself. Spread them over polls instead of stalling one.
    CHUNKS_PER_ATTEMPT = 6
    bus_provisioning = True

    def __init__(self, uart):
        self.uart = uart
        # Chunks read so far, per field, kept between attempts so a field can
        # complete across several polls. That is safe only because an identity
        # cannot change without a reboot, and a reboot comes back through
        # discard_partial_reads() - see "Tearing" in
        # docs/roadrunner-uart-chunked-identity-design.md.
        #
        # A field that failed holds None instead, so the attempts that follow
        # report it missing rather than spend their budget failing it again.
        # Everything here is dropped once a whole read completes.
        self._chunks : dict[int, typing.Optional[bytearray]] = {}
        self._chunk_budget : typing.Optional[int] = None

    def read_identity(self):
        return self._within_chunk_budget(super().read_identity)

    def read_firmware_image(self):
        return self._within_chunk_budget(super().read_firmware_image)

    def discard_partial_reads(self):
        self._chunks.clear()

    def _within_chunk_budget(self, read):
        # Identity and image reads never interleave - the image is only read
        # once the identity has completed - so a completed read can drop
        # every field, not just its own.
        self._chunk_budget = self.CHUNKS_PER_ATTEMPT
        try:
            result = read()
        except _ChunkBudgetSpent:
            return READ_PENDING
        finally:
            self._chunk_budget = None
        self._chunks.clear()
        return result

    def _read_chunked(self, reg, length):
        """ Reassemble a wide register from its chunks.

        Retries are per chunk, inside uart_read_reg(), so one flaky slice
        does not restart the others. A chunk that still fails loses the whole
        field: the caller gets None, never a truncated string. """
        size = self.MAX_REGISTER_LENGTH
        budgeted = self._chunk_budget is not None
        if budgeted:
            if reg in self._chunks and self._chunks[reg] is None:
                return None
            field = self._chunks.setdefault(reg, bytearray())
        else:
            field = bytearray()
        while len(field) < length:
            if reg in self.TEXT_REGISTERS and 0 in field:
                break
            if budgeted:
                if self._chunk_budget <= 0:
                    raise _ChunkBudgetSpent()
                self._chunk_budget -= 1
            chunk = self.uart_read_reg(
                self.CHUNK_BASES[reg] + len(field) // size, size)
            if chunk is None or len(chunk) != size:
                logging.warning("Chunk %d of register %02x failed; reporting "
                                "the field as unreadable"
                                % (len(field) // size, reg))
                if budgeted:
                    self._chunks[reg] = None
                return None
            field += chunk
        return bytearray(field[:length]).ljust(length, b"\x00")

    def read_reg(self, reg, length):
        if length > self.MAX_REGISTER_LENGTH:
            if reg in self.CHUNK_BASES:
                return self._read_chunked(reg, length)
            logging.warning(
                "Not reading register %02x over uart: it is %d bytes and "
                "Klipper's tmcuart buffer holds %d, which would shut down the "
                "MCU rather than fail the read."
                % (reg, length, self.MAX_REGISTER_LENGTH))
            return
        data = self.uart_read_reg(reg, length)
        if data is not None and len(data) != length:
            logging.warning("Register %02x returned %d bytes, expected %d"
                            % (reg, len(data), length))
            return
        return data

    def write_reg(self, reg, data):
        # Fire-and-forget: the datagram has no reply. tmc_uart packs the value
        # most-significant byte first, so big-endian keeps the bytes on the
        # wire in the order given - the same order I2C sends them.
        self.uart.reg_write(None, 0, reg, int.from_bytes(bytes(data), 'big'))
        return True

    def read(self):
        magnet_state = self.uart_read_reg1(SensorRegister.MAGNET_STATE)
        if magnet_state == 0xff:
            # The locked-board fill, as in decode_all(): nothing that follows
            # is real, and a -1 turn count must not reach the position.
            return None
        filament_presence = self.uart_read_reg1(SensorRegister.FILAMENT_PRESENCE)
        full_turns = self.uart_read_reg4(SensorRegister.FULL_TURNS)
        angle = self.uart_read_reg4(SensorRegister.ANGLE)

        return SensorRegister(magnet_state, filament_presence, full_turns, angle)

    def uart_read_reg(self, reg, length, retries=5):
        for _ in range(retries):
            response = self.uart.reg_read(None, 0, reg, length)
            if response:
                break
        if response is None:
            logging.warning("Error reading from uart, no response received or CRC was invalid.")
        else:
            return response

    def uart_read_reg4(self, reg):
        if data := self.uart_read_reg(reg, 4):
            val, = struct.unpack('<l', data)
            return val

    def uart_read_reg1(self, reg):
        if data := self.uart_read_reg(reg, 1):
            val, = struct.unpack('<B', data)
            return val

class RegisterReaderI2C(RegisterReaderGeneric):
    bus_provisioning = True

    I2C_READ = "i2c_read oid=%c reg=%*s read_len=%u"
    I2C_TRANSFER = "i2c_transfer oid=%c write=%*s read_len=%u"
    I2C_RESPONSE = "i2c_response oid=%c i2c_bus_status=%c response=%*s"

    def __init__(self, i2c, sensor_name):
        self.i2c = i2c
        self.printer = i2c.get_mcu().get_printer()
        self.sensor_name = sensor_name
        self._rebooting = False
        self._transfer_cmd = None
        i2c.get_mcu().register_config_callback(self._build_config)

    def _build_config(self):
        # bus.py shuts the printer down on any bus error, which is right for a
        # board that vanishes mid-print and wrong for one that is rebooting
        # because it was just told to. A second query on the same command lets
        # reads during that reboot see the bus status for themselves. MCU code
        # old enough to have i2c_read fails such a read on the MCU instead,
        # and nothing on the host can get around that.
        mcu = self.i2c.get_mcu()
        if mcu.try_lookup_command(self.I2C_READ) is not None \
                or mcu.try_lookup_command(self.I2C_TRANSFER) is None:
            return
        self._transfer_cmd = mcu.lookup_query_command(
            self.I2C_TRANSFER, self.I2C_RESPONSE, oid=self.i2c.get_oid(),
            cq=self.i2c.get_command_queue())

    def expect_reboot(self, rebooting):
        self._rebooting = rebooting

    def read(self):
        return self.decode_all(self.i2c_read_reg(SensorRegister.ALL, 10))

    def read_reg(self, reg, length):
        data = self.i2c_read_reg(reg, length)
        if data is not None and len(data) != length:
            logging.warning("Register %02x returned %d bytes, expected %d"
                            % (reg, len(data), length))
            return
        return data

    def write_reg(self, reg, data):
        try:
            self.i2c.i2c_write([reg] + list(bytes(data)))
            return True
        except (serialhdl.error, self.printer.command_error) as e:
            logging.warning(f"{self.sensor_name}: Unable to write register "
                            f"{reg:02x} via I2C: {e}")
            return False

    def i2c_read_reg(self, reg, length):
        if self._rebooting and self._transfer_cmd is not None:
            return self._read_while_rebooting(reg, length)
        try:
            params = self.i2c.i2c_read([reg], length)
            if params is None:
                # bus.py has already shut the printer down over a bus error.
                return
            return bytearray(params['response'])
        except (serialhdl.error, self.printer.command_error) as e:
            mcu_name = self.i2c.get_mcu().get_name()
            bus_name = self.i2c.bus or "default"
            logging.warning(
                f"{self.sensor_name}: Unable to read via I2C "
                f"(MCU '{mcu_name}', bus '{bus_name}'): {e}"
            )
            return

    def _read_while_rebooting(self, reg, length):
        """ A read that reports a bus error as no answer instead of a
        shutdown. Used only between sending a commit and provisioning
        settling, when the board is expected to drop off the bus. """
        try:
            params = self._transfer_cmd.send([self.i2c.get_oid(), [reg], length])
        except (serialhdl.error, self.printer.command_error) as e:
            logging.warning(f"{self.sensor_name}: Unable to read via I2C "
                            f"while the board reboots: {e}")
            return
        status = params["i2c_bus_status"]
        if status != "SUCCESS":
            logging.info(f"{self.sensor_name}: I2C read of register "
                         f"{reg:02x} got {status}; the board is rebooting")
            return
        return bytearray(params["response"])

def usb_device_node(port, sysfs="/sys/class/tty"):
    """ The /dev/bus/usb node of the Roadrunner behind a tty, or None when the
    port is gone, is not USB, or belongs to something else. """
    tty = os.path.basename(os.path.realpath(port))
    # .../<usb device>/<usb interface>/tty/ttyACM0, and `device` points at the
    # interface.
    device = os.path.dirname(os.path.realpath(os.path.join(sysfs, tty, "device")))

    def attribute(name):
        with open(os.path.join(device, name)) as f:
            return f.read().strip()

    try:
        if attribute("product") != USB_PRODUCT:
            return None
        return "/dev/bus/usb/%03d/%03d" % (
            int(attribute("busnum")), int(attribute("devnum")))
    except (OSError, ValueError):
        return None

def reset_usb_device(port):
    """ Have the host reset the one USB device behind `port`.

    Clears a USB connection that is stuck while the board is otherwise fine.
    The board does not restart, so its turn count carries on. """
    node = usb_device_node(port)
    if node is None:
        return
    try:
        import fcntl
        fd = os.open(node, os.O_WRONLY)
        try:
            fcntl.ioctl(fd, USBDEVFS_RESET, 0)
        finally:
            os.close(fd)
        logging.info(f"Reset the USB connection of {port}")
    except (ImportError, OSError) as e:
        logging.warning(f"Could not reset the USB connection of {port}: {e}")

class SerialRecovery:
    """ Gets a silent `serial:` port working again, without holding up Klipper.

    Resetting a device, closing a port with unsent data and waiting for the
    device to come back can all take seconds, so this runs on its own thread.
    The old port belongs to that thread from start() on. """
    def __init__(self, port, open_port):
        self._port = port
        self._open_port = open_port
        self._thread : typing.Optional[threading.Thread] = None
        self._result : typing.Optional[serial.Serial] = None
        self._cancelled = False

    def start(self, old):
        self._result = None
        self._thread = threading.Thread(target=self._run, args=(old,), daemon=True)
        self._thread.start()

    def poll(self):
        """ True while still working. After that, take() has the outcome. """
        return self._thread is not None and self._thread.is_alive()

    def take(self):
        """ The reopened port, or None when that did not work. """
        result, self._result, self._thread = self._result, None, None
        return result

    def cancel(self):
        """ Klipper is going away. A port opened after this would stay claimed
        and keep the next start from connecting. """
        self._cancelled = True

    def _run(self, old):
        try:
            reset_usb_device(self._port)
            if old is not None:
                old.close()
            deadline = time.monotonic() + SERIAL_REAPPEAR_TIMEOUT
            while not self._cancelled:
                try:
                    port = self._open_port()
                    if self._cancelled:
                        port.close()
                    else:
                        self._result = port
                    return
                except (serial.SerialException, OSError):
                    # Not there yet, or udev has not set its permissions yet.
                    if time.monotonic() >= deadline:
                        return
                time.sleep(.1)
        except Exception:
            logging.exception(f"Recovering {self._port} failed")

class RegisterReaderSerial(RegisterReaderGeneric):
    def __init__(self, serial : serial.Serial,
                 recovery : typing.Optional[SerialRecovery] = None):
        self.serial = serial
        self._recovery = recovery
        self._recovering = False
        self._unanswered = 0
        self._retry_time = 0.
        self._retry_delay = SERIAL_RETRY_MIN

    def read(self):
        if self._recovering:
            if self._recovery.poll():
                return
            self._recovering = False
            self.serial = self._recovery.take()
        elif self._silent:
            if time.monotonic() < self._retry_time:
                return
            self._retry_time = time.monotonic() + self._retry_delay
            self._retry_delay = min(self._retry_delay * 2., SERIAL_RETRY_MAX)
            if self._recovery is not None:
                # Taken away from read_reg() too: two threads must not share it.
                old, self.serial = self.serial, None
                self._recovering = True
                self._recovery.start(old)
                return

        data = self.read_reg(SensorRegister.ALL, 10)
        # Judged on the raw reply: a locked board answers, and decodes to None.
        if data is None:
            self._unanswered += 1
            if self._unanswered == SERIAL_SILENT_POLLS:
                logging.warning("The sensor stopped answering")
                if self._recovery is None:
                    self._retry_time = time.monotonic() + SERIAL_RETRY_MIN
            return
        if self._silent:
            logging.info("The sensor is answering again")
        self._unanswered = 0
        self._retry_time = 0.
        self._retry_delay = SERIAL_RETRY_MIN
        return self.decode_all(data)

    @property
    def _silent(self):
        return self._unanswered >= SERIAL_SILENT_POLLS

    def _log_failure(self, message):
        """ Say why a read failed, unless the board is already known to be
        silent: that was logged once, and repeating it fills the log. """
        logging.log(logging.DEBUG if self._silent else logging.WARNING, message)

    def read_reg(self, reg, length):
        """ Request one register and return its payload.

        The framing does not carry a length: the reply is 0x05 0xff <reg>
        followed by however many bytes the firmware decided the register is,
        so caller and firmware have to agree in advance. That agreement is
        IdentityRegister.SIZES and the register table it points at.

        It is also what says when the reply is complete. This runs on
        Klipper's reactor ten times a second, so it must return as soon as the
        last byte is in: reading until the port goes quiet would hold up
        everything else for the port's whole timeout on every poll. """
        if self.serial is None:
            # Being recovered, or unplugged.
            return
        try:
            self._discard_pending()
            if self.serial.write(bytearray([0xf5, reg])) != 2:
                self._log_failure("Writing to serial failed")
                return

            header = bytes([0x05, 0xff, reg])
            buffer = self._read_reply(header, len(header) + length)
            start = buffer.find(header)
            if start < 0:
                self._log_failure(
                    f"Failed to find reply to register {reg:#04x} "
                    f"in {buffer.hex() or 'an empty buffer'}")
                return

            data = buffer[start + len(header):]
            if len(data) < length:
                self._log_failure("Not enough bytes read for response")
                return
            return bytearray(data[:length])
        except (serial.SerialException, OSError) as e:
            # in_waiting reports an unplugged board as a bare OSError, where
            # read() and write() wrap it.
            self._log_failure(f"Unable to communicate with sensor: {e}")
            # pyserial before 3.5 raises one shared exception for every write
            # timeout, and Python adds to its traceback each time it is raised.
            # Left alone that grows for as long as the board stays silent,
            # until collecting garbage takes long enough to shut Klipper down.
            e.__traceback__ = None
            return

    def _discard_pending(self):
        """ Drop anything that arrived since the last read, so that a reply
        which missed its deadline is not taken for the answer to this one. """
        while pending := self.serial.in_waiting:
            if not self.serial.read(pending):
                break

    def _read_reply(self, header, size):
        """ Read until a `size` byte reply starting with `header` is complete,
        or the port's timeout passes with nothing more arriving. Anything in
        front of the header is not part of the reply and does not count. """
        buffer = b""
        deadline = time.monotonic() + SERIAL_REPLY_TIMEOUT
        while True:
            start = buffer.find(header)
            missing = size - (len(buffer) - start if start >= 0 else 0)
            if missing <= 0 or time.monotonic() >= deadline:
                return buffer
            data = self.serial.read(missing)
            if not data:
                return buffer
            buffer += data

    def provision_admin(self, uuid_bytes : bytes, timeout : typing.Optional[float] = None
                        ) -> typing.Optional[typing.Tuple[int, typing.Optional[str]]]:
        """ Provision over the USB admin protocol, which shares this port.

        No staging registers here: the admin frame carries its own length and
        CRC. Returns the reply's status and the serial it names, or None when
        no reply arrived - the board reboots straight after replying, so a
        missing reply is not proof of a refusal. """
        if self.serial is None:
            return None
        try:
            self.serial.write(build_admin_frame(ADMIN_OPCODE_PROVISION_UUID,
                                                uuid_bytes))
            received = bytearray()
            deadline = time.monotonic() + (
                PROVISION_ADMIN_REPLY_TIMEOUT if timeout is None else timeout)
            while time.monotonic() < deadline:
                received += self.serial.read(64)
                reply = parse_admin_reply(received, ADMIN_OPCODE_PROVISION_UUID)
                if reply is not None:
                    status, rest = reply
                    serial_number = None
                    if rest and len(rest) >= 1 + rest[0]:
                        serial_number = rest[1:1 + rest[0]].decode("ascii", "replace")
                    return status, serial_number
        except serial.SerialException:
            logging.exception("Unable to provision the sensor over serial")
        return None

class SensorRotationHelper:
    """ Helper class used to convert raw point-in-time readings from the sensor
    into an angular change since the previous reading. """

    def __init__(self, resolution : int, ignore_bits : int):
        self.resolution = resolution
        self.ignore_bits = ignore_bits

        # Maximum and minimum values that can be obtained from the sensor
        self.angle_max_value = (1 << resolution) - 1
        self.angle_min_value = (1 << ignore_bits)

        # Value used to mask lower bits of the raw angle value read from the printer.
        self.mask = (1 << ignore_bits) - 1

        # The cumulative angle value including all full turns,
        # kept in the sensor's original resolution.
        self._absolute_angular_position = 0

    @property
    def angular_resolution(self):
        """ Returns the resolution given the number of bits the sensor returns. """
        return (self.angle_min_value / float(self.angle_max_value) * 360.)

    def absolute_angular_position(self):
        """ Returns the cumulative number of degrees turned since the sensor was booted up. """
        return ((self._absolute_angular_position & ~self.mask) / float(self.angle_max_value) * 360.)

    def update_raw(self, turns, angle):
        """ Calculate the absolute position from the number of full turns and the relative angle. """
        self._absolute_angular_position = (turns * self.angle_max_value) + angle

class MotionDirection:
    """" Wrapper for the motion direction. """
    def __init__(self, distance : float):
        self.distance = distance

    def __str__(self):
        if not self.distance:
            return "idle"
        elif self.distance > 0:
            return "extruding"
        else:
            return "reversing"

    def __repr__(self):
        return f"{self.__class__.__name__}(distance={self.distance})"

class CommandedMove:
    """ Represents a movement that was commanded to the printer around a given eventtime.
    Also holds the sensor position and the estimated extruder position around this eventtime.

    When the printer is ordered to move its extruder motor by a certain amount, we know
    the commanded (final) position ahead of time before the motor actually starts moving.
    As we read data from the sensor, the measured distance between each sensor reading is
    accumulated until the move is completed.
    """

    def __init__(self, eventtime, pos, last_epos, epos):
        # eventtime when this move was started
        self.eventtime : float = eventtime

        # Sensor position when the move was started
        self.pos : float = pos

        # Last known toolhead position before the move was started.
        # This can be a reading up to `CHECK_RUNOUT_TIME` seconds in the past.
        self.last_epos : float = last_epos

        # The commanded position, i.e. the final position once this
        # move is done, possibly in the future.
        self.epos : float = epos

        # Expected distance travelled once this move is done.
        self.distance : float = epos - last_epos

        # False while the move is happening, True once the printer is stopped or another move starts.
        self.ended : bool = False

        # All `SensorEvent` objects that happened during this move
        self.sensor_events : list[SensorEvent] = []
        self.first_event : typing.Optional[SensorEvent] = None
        self.last_event : typing.Optional[SensorEvent] = None
        self.first_motion_event : typing.Optional[SensorEvent] = None
        self.last_motion_event : typing.Optional[SensorEvent] = None

    def __repr__(self):
        return f"CommandedMove(t={self.eventtime}, pos={self.pos}, last_epos={self.last_epos}, " + \
            f"epos={self.epos}, distance={self.distance}, expected_distance={self.expected_distance}, " + \
            f"measured_distance={self.measured_distance}, ended={self.ended}, " + \
            f"first={self.first_event.epos if self.first_event else None}, last={self.last_event.epos if self.last_event else None}" + \
            ")"

    def add_sensor_event(self, event, capture=False):
        if capture:
            self.sensor_events.insert(0, event)
        if self.first_event is None:
            self.first_event = event
        if event.distance != 0.:
            if self.first_motion_event is None:
                self.first_motion_event = event
            self.last_motion_event = event
        self.last_event = event

    @property
    def last_motion_eventtime(self) -> typing.Optional[float]:
        """ The most recent `eventtime` at which the sensor had a non-zero `distance` reading. """
        if self.last_motion_event:
            return self.last_motion_event.eventtime

    @property
    def first_motion_eventtime(self) -> typing.Optional[float]:
        """ The most recent `eventtime` at which the sensor had a non-zero `distance` reading. """
        if self.first_motion_event:
            return self.first_motion_event.eventtime

    def has_stopped_moving(self, duration=0.1) -> bool:
        if not (e := self.last_motion_eventtime):
            return False
        if self.last_event.distance != 0.:
            return False
        diff = self.last_event.eventtime - e
        return diff >= duration

    @property
    def duration(self) -> typing.Optional[float]:
        """ The actual duration of the move. """
        if e := self.last_motion_eventtime:
            return e - self.first_motion_eventtime

    @property
    def expected_distance(self) -> typing.Optional[float]:
        """ Returns distance that the extruder is expected to have travelled
        between the start of the move and the most recent sensor reading. """
        if self.last_event:
            return self.last_event.epos - self.last_epos

    @property
    def measured_distance(self) -> float:
        """ Returns the difference in sensor position between the first and last event. """
        if self.last_event:
            return self.last_event.position - self.first_event.position
        else:
            return 0.

    @property
    def speed(self) -> typing.Optional[float]:
        """ Returns the average speed during the move (measured distance divided by duration). """
        if d := self.duration:
            return self.measured_distance / d

    @property
    def extrusion_rate(self) -> float:
        """ Returns the extrusion rate, (measured distance over the expected distance). """
        if d := self.expected_distance:
            return self.measured_distance / d
        return 0.0

    @property
    def detected(self) -> bool:
        return self.measured_distance != 0.

    @property
    def direction(self) -> str:
        """ Returns which way the extruder is moving given a positive or negative distance value. """
        return MotionDirection(self.measured_distance)

class ExtruderMove:
    """ A copy of a move in the extruder queue. """

    def __init__(self, eventtime, start_pos, end_pos, accel_t, cruise_t, decel_t, start_v, cruise_v, accel, can_pressure_advance):
        self.eventtime = eventtime
        self.start_pos = start_pos
        self.end_pos = end_pos
        self.distance = abs(end_pos - start_pos)
        self.retract = end_pos - start_pos < 0.
        self.accel_t = accel_t
        self.cruise_t = cruise_t
        self.decel_t = decel_t
        self.move_t = accel_t + cruise_t + decel_t
        self.start_v = start_v
        self.cruise_v = cruise_v
        self.accel = accel
        self.can_pressure_advance = can_pressure_advance

    def __repr__(self):
        return f"ExtruderMove(eventtime={self.eventtime}, start_pos={self.start_pos}, end_pos={self.end_pos}, distance={self.distance}, " \
                f"accel_t={self.accel_t}, cruise_t={self.cruise_t}, decel_t={self.decel_t}, move_t={self.move_t}, " \
                f"start_v={self.start_v}, cruise_v={self.cruise_v}, accel={self.accel}, can_pressure_advance={self.can_pressure_advance!r})"

class ExtruderMoveQueue:
    """ Holds future extruder moves. """

    def __init__(self):
        self.queue : list[ExtruderMove] = []

    def add(self, eventtime, move):
        start_pos = move.start_pos[3]
        end_pos = move.end_pos[3]
        axis_r = move.axes_r[3]
        accel = move.accel * axis_r
        start_v = move.start_v * axis_r
        cruise_v = move.cruise_v * axis_r
        can_pressure_advance = bool(axis_r > 0. and (move.axes_d[0] or move.axes_d[1]))

        move = ExtruderMove(eventtime, start_pos, end_pos, move.accel_t, move.cruise_t, move.decel_t, start_v, cruise_v, accel, can_pressure_advance)
        self.queue.append(move)

    def advance_time(self, now):
        while len(self.queue) > 0:
            if self.queue[0].eventtime > now:
                break
            # event is in the past, remove it
            self.queue.pop(0)

    def find_move_at_time(self, eventtime):
        for move in self.queue:
            if eventtime > move.eventtime:
                return move

class TriggerOnChange:
    """ Calls a function when the value is changed from False to True, only once. """

    def __init__(self, value : typing.Optional[bool], fn):
        self._value : bool = value
        self._changed_time = None
        self._fn = fn

    def set(self, value : bool, eventtime: float):
        if value is not self._value:
            self._fn(self._value, value, eventtime)
            self._changed_time = eventtime
        self._value = value

    def __bool__(self):
        return bool(self._value)
    __nonzero__=__bool__

class VirtualButtonWrapper:
    def __init__(self, printer):
        self.printer = printer
        self.sensors = {}

        # wrapper requirements
        self.pin_list = []

    def register_sensor(self, sensor):
        self.sensors[sensor.name] = sensor

    def register_callback(self, sensor, cb):
        raise NotImplementedError('must be implemented in subclass')

    def setup_buttons(self, pin_params_list, callback):
        for pin_params in pin_params_list:
            sensor_name = pin_params['pin']
            if sensor_name not in self.sensors:
                raise self.printer.config_error(
                        "%s not a high_resolution_filament_sensor object")

            self.pin_list.append(pin_params)

            sensor = self.sensors[sensor_name]
            self.register_callback(sensor, callback)

class VirtualMotionWrapper(VirtualButtonWrapper):
    def register_callback(self, sensor, cb):
        sensor.register_motion_callback(cb)

class VirtualSwitchWrapper(VirtualButtonWrapper):
    def register_callback(self, sensor, cb):
        sensor.register_switch_callback(cb)

class RunoutHelper(filament_switch_sensor.RunoutHelper):
    def __init__(self, config, sensor):
        super().__init__(config)
        self._sensor = sensor

    def cmd_QUERY_FILAMENT_SENSOR(self, gcmd):
        return self._sensor.cmd_QUERY_FILAMENT_SENSOR(gcmd)

class HighResolutionFilamentSensor:
    """ A filament sensor from which we can get extremely accurate position readings. """

    def __init__(self, config):
        self.name = config.get_name().split()[-1]
        self.printer = config.get_printer()
        self.gcode = self.printer.lookup_object('gcode')
        self.buttons = self.printer.load_object(config, 'buttons')
        self.reactor = self.printer.get_reactor()
        self.runout_helper = RunoutHelper(config, self)
        self.main_mcu = None

        # Configuration
        self.serial_port = config.get("serial", None)
        self.regs : typing.Optional[RegisterReaderGeneric] = None
        if self.serial_port:
            self.baud = config.getint("baud", default=115200)
        elif uart := self._lookup_uart_bitbang(config):
            self.regs = RegisterReaderUART(uart)
        else:
            i2c = bus.MCU_I2C_from_config(config, DEFAULT_I2C_TARGET_ADDR, DEFAULT_I2C_SPEED)
            self.regs = RegisterReaderI2C(i2c, self.name)

        self.extruder_name = config.get('extruder')
        self.invert_direction = config.getboolean('invert_direction', False)
        self.rotation_distance = config.getfloat('rotation_distance', minval=0)
        self.underextrusion_max_rate = config.getfloat('underextrusion_max_rate', minval=0.0, maxval=1.0)
        self.underextrusion_period = config.getfloat('underextrusion_period', minval=0.0)
        self.move_evaluation_distance = config.getfloat('move_evaluation_distance', 3, minval=0.0)
        self.hysteresis_bits = config.getint('hysteresis_bits', 3, minval=0, maxval=12) # ignore lower 3 bits by default
        # Give an unprovisioned board a fresh identity instead of only
        # reporting that it has none.
        self.auto_provision = config.getboolean('auto_provision', True)

        # Printer state
        self._commanded_moves : list[CommandedMove] = []
        self._extruder_move_queue = ExtruderMoveQueue()
        self._current_extruder_move = None
        self._capture_history : bool = False
        self.position = 0.0
        self._is_printing = False
        self._is_homing = False
        self._unhealthy = TriggerOnChange(False, self._unhealthy_changed)
        self._runout = TriggerOnChange(False, self._runout_changed)
        self._underextrusion_start_time = None
        self._underextruding = TriggerOnChange(False, self._underextruding_changed)
        self._status_evaluation_move = None

        # virtual pins for native klipper module compatibility
        self._motion_callbacks = []
        self._motion_callback_state = True
        self._switch_callbacks = []
        self.setup_buttons(VIRTUAL_MOTION_PREFIX, VirtualMotionWrapper)
        self.setup_buttons(VIRTUAL_SWITCH_PREFIX, VirtualSwitchWrapper)

        # Board identity, read from the sensor once it answers
        self._identity : typing.Optional[SensorIdentity] = None
        self._firmware_image : typing.Optional[FirmwareImage] = None
        self._identity_next_attempt = 0.
        self._device_path : typing.Optional[str] = None
        self._reads_ok = 0
        self._reads_failed = 0
        self._consecutive_failures = 0
        # A locked board is held disconnected until a provisioned identity is
        # read back, and its identity is re-read at `_identity_recheck_at`
        # because nothing else would notice it being provisioned.
        self._identity_locked = False
        self._identity_recheck_at = 0.
        # Provisioning happens on the first identity read after klippy:ready
        # and never again: a board rebooted mid-session would move position.
        self._provision_armed = False
        self._provision_expected : typing.Optional[str] = None
        self._provision_deadline = 0.

        # Reset detection. The marker is kept across disconnects: a power cycle
        # is a disconnect followed by a reset, and forgetting the old value on
        # reconnect would hide exactly the reset it exists to catch.
        self._resets = 0
        self._last_boot_ms : typing.Optional[int] = None
        self._boot_marker_supported : typing.Optional[bool] = None
        self._boot_marker_failures = 0
        self._rebase_pending = False
        self._rebase_detected_polls = 0
        self._position_offset = 0.

        # Internal sensor state
        self._magnet_state = MagnetState(0xff)
        self._sensor_connected = TriggerOnChange(None, self._sensor_connected_changed)
        self._filament_present = TriggerOnChange(None, self._filament_present_changed)
        self._rotation_helper = SensorRotationHelper(12, self.hysteresis_bits) # 12 bits of precision, with configured hysteresis

        self._sensor_update_timer = self.reactor.register_timer(self._sensor_update_event)
        self.printer.register_event_handler('klippy:connect', self._handle_connect)
        self.printer.register_event_handler('klippy:ready', self._handle_ready)
        self.printer.register_event_handler('idle_timeout:printing', self._handle_printing)
        self.printer.register_event_handler('idle_timeout:ready', self._handle_not_printing)
        self.printer.register_event_handler('idle_timeout:idle', self._handle_not_printing)
        self.printer.register_event_handler('homing:homing_move_begin', self._handle_homing_begin)
        self.printer.register_event_handler('homing:homing_move_end', self._handle_homing_end)

        calibration.HighResolutionFilamentSensorCalibration(self)

    def cmd_QUERY_FILAMENT_SENSOR(self, gcmd):
        sensor_connected = "connected" if self._sensor_connected else "not connected"
        filament_present = "detected" if self._filament_present else "not detected"
        runout_detected = "detected" if self._runout else "not detected"
        underextruding_detected = "detected" if self._underextruding else "not detected"
        msg = f"Filament Sensor {self.name}:\n"
        msg += f"- sensor {sensor_connected}\n"
        if self._identity is None:
            msg += "- identity not read yet\n"
        else:
            msg += f"- identity {self._identity.state}"
            if self._identity.serial:
                msg += f", serial {self._identity.serial}"
            if self._identity.firmware_version:
                msg += f", firmware {self._identity.firmware_version}"
            msg += "\n"
        if self._firmware_image is not None \
                and self._firmware_image.digest is not None:
            status = self._firmware_image.get_status()
            msg += f"- image {status['algorithm']} {status['digest']}\n"
        msg += f"- filament {filament_present}\n"
        msg += f"- runout {runout_detected}\n"
        msg += f"- underextrusion {underextruding_detected}\n"
        msg += f"- resolution: {self._rotation_helper.resolution} bits (lower {self._rotation_helper.ignore_bits} bits are ignored)\n"
        msg += f"- smallest detectable angular change: {self.detectable_angle_change()} degree\n"
        msg += f"- smallest detectable movement: {self.detectable_distance_change()} mm\n"
        gcmd.respond_info(msg)

    def _open_serial(self):
        """ Open the configured port, claiming it exclusively where the
        platform supports it.

        Nothing else may share this port. A second process reading the same
        CDC device - a firmware updater asking the board for its INFO, say -
        does not get its own stream: writes interleave and whichever side
        reads first consumes the other's reply, so both see intermittent
        garbage rather than an error. TIOCEXCL turns that into a plain EBUSY
        for the second opener instead. It is a guard against accident, not a
        guarantee: root bypasses it.

        `exclusive` is a posix-only pyserial argument added in 3.3, and
        passing it elsewhere raises rather than being ignored - so fall back
        to a plain open instead of refusing to start on a platform or a
        pyserial that cannot do it.
        """
        kwargs = {"timeout": SERIAL_REPLY_TIMEOUT,
                  "write_timeout": SERIAL_REPLY_TIMEOUT}
        try:
            return serial.Serial(self.serial_port, self.baud,
                                 exclusive=True, **kwargs)
        except TypeError:
            logging.info("%s: pyserial does not support exclusive access on "
                         "this platform, opening %s unlocked",
                         self.name, self.serial_port)
            return serial.Serial(self.serial_port, self.baud, **kwargs)

    def _handle_connect(self):
        """ Connect the serial port, if necessary. """
        try:
            if self.serial_port:
                ser = self._open_serial()
                recovery = SerialRecovery(self.serial_port, self._open_serial)
                self.printer.register_event_handler('klippy:disconnect',
                                                    recovery.cancel)
                self.regs = RegisterReaderSerial(ser, recovery)
                # Resolved once, here, because the configured path is usually a
                # /dev/serial/by-id symlink and what a host tool matches against
                # is the device it points at.
                self._device_path = os.path.realpath(self.serial_port)
        except serial.SerialException as e:
            # EBUSY here most often means something else already has the port:
            # another Klipper instance, or a host tool that did not let go.
            raise self.printer.config_error(
                f"{self.name}: Could not connect to {self.serial_port}: {e}")
        if self.serial_port and self.auto_provision:
            self._provision_over_serial()

    def _provision_over_serial(self):
        """ Provision a locked `serial:` board, then stop Klipper.

        This transport cannot carry on afterwards: the board reboots under a
        new USB serial number, so the /dev/serial/by-id path in the config
        stops existing. The config error is the whole flow - it names the new
        serial and the line to change. """
        try:
            identity = self.regs.read_identity()
        except Exception:
            logging.exception(f"{self.name}: reading the identity registers failed")
            return
        if identity is None or identity is READ_PENDING or identity.provisioned:
            return

        new_uuid = _generate_uuid()
        expected = identity_serial(new_uuid)
        old_serial = identity.serial or "RR-UNPROVISIONED"
        if old_serial in self.serial_port:
            new_port = self.serial_port.replace(old_serial, expected)
        else:
            new_port = f"/dev/serial/by-id/usb-Vylyne_Roadrunner_{expected}-if00"
        logging.info(f"{self.name}: board at {self.serial_port} is not "
                     f"provisioned; provisioning it as {expected}")

        reply = self.regs.provision_admin(new_uuid)
        if reply is None:
            raise self.printer.config_error(
                f"{self.name}: the board at {self.serial_port} is not "
                f"provisioned. It was sent the identity {expected} but did not "
                f"acknowledge it. If it comes back as {expected}, change "
                f"'serial: {self.serial_port}' to 'serial: {new_port}'; "
                f"otherwise provision it with scripts/roadrunner_admin.py.")
        status, serial_number = reply
        if status != ADMIN_STATUS_OK:
            raise self.printer.config_error(
                f"{self.name}: the board at {self.serial_port} is not "
                f"provisioned and refused the identity {expected} "
                f"({ADMIN_STATUS_NAMES.get(status, f'status {status:#04x}')}). "
                f"Provision it with scripts/roadrunner_admin.py.")
        if serial_number != expected:
            raise self.printer.config_error(
                f"{self.name}: the board at {self.serial_port} was sent the "
                f"identity {expected} but reports {serial_number}. Check it "
                f"with scripts/roadrunner_admin.py.")
        raise self.printer.config_error(
            f"{self.name}: the board at {self.serial_port} was not provisioned "
            f"and is now {expected}. It has rebooted under that name, so "
            f"change 'serial: {self.serial_port}' to 'serial: {new_port}' and "
            f"restart.")

    def setup_buttons(self, prefix, klass):
        """ Register virtual buttons for use with filament_motion_sensor and filament_switch_sensor. """
        wrapper = self.buttons.mcu_buttons.get(prefix)
        if wrapper is None:
            self.buttons.mcu_buttons[prefix] = wrapper = klass(self.printer)

            ppins = self.printer.lookup_object('pins')
            ppins.register_chip(prefix, self)
        wrapper.register_sensor(self)

    def register_motion_callback(self, cb):
        self._motion_callbacks.append(cb)

    def register_switch_callback(self, cb):
        self._switch_callbacks.append(cb)

    def detectable_angle_change(self):
        return self._rotation_helper.angular_resolution

    def detectable_distance_change(self):
        return self._rotation_helper.angular_resolution / 360. * self.rotation_distance

    def _lookup_uart_bitbang(self, config) -> typing.Optional[SensorUART]:
        if not (rx_pin := config.get('uart_rx_pin', None)):
            return
        ppins = config.get_printer().lookup_object("pins")
        rx_pin_params = ppins.lookup_pin(rx_pin, can_pullup=True)
        tx_pin_params = ppins.lookup_pin(config.get('uart_tx_pin'), can_pullup=True)

        if rx_pin_params['chip'] is not tx_pin_params['chip']:
            raise ppins.error("%s uart rx and tx pins must be on the same mcu")

        return SensorUART(rx_pin_params, tx_pin_params, None)

    def _measured_underextrusion_rate(self, move):
        """ Return a measure of how much we are actually extruding
        compared to how much was expected based on the move queue.
        The rate is returned as a value from 0.0 to 1.0, with 0.0 meaning
        the measured rate matches the expected rate and 1.0 meaning
        no extrusion was detected at all but some was expected. """
        return min(1., max(-1., 1. - move.extrusion_rate)) if move else 0.0

    def _combine_moves(self, newer : CommandedMove, older : CommandedMove) -> CommandedMove:
        move = CommandedMove(older.eventtime, older.pos, older.last_epos, newer.epos)
        move.ended = newer.ended
        move.first_event = older.first_event or newer.first_event
        move.first_motion_event = older.first_motion_event or newer.first_motion_event
        move.last_motion_event = newer.last_motion_event or older.last_motion_event
        move.last_event = newer.last_event or older.last_event
        move.sensor_events = newer.sensor_events + older.sensor_events
        return move

    def _combine_all_commanded_moves(self, fn=None):
        move = None

        for _move in self._commanded_moves:
            if not move:
                move = _move
            else:
                move = self._combine_moves(move, _move)
            if fn and fn(move):
                break

        return move

    def _combine_moves_for_distance(self, distance):
        _stop_fn = lambda move: move.expected_distance is not None and move.expected_distance >= distance
        return self._combine_all_commanded_moves(_stop_fn)

    def get_combined_moves(self):
        return self._combine_all_commanded_moves()

    def get_status(self, eventtime):
        move = self._status_evaluation_move
        speed = move.speed if move and not move.ended else None

        identity = self._identity.get_status() if self._identity \
            else SensorIdentity.unknown_status()
        firmware_image = self._firmware_image.get_status() \
            if self._firmware_image else FirmwareImage.unknown_status()

        return {
            "enabled": bool(self.runout_helper.sensor_enabled),
            "sensor_connected": bool(self._sensor_connected),
            # Which board this is, and where it is attached. A host tool
            # matches `identity.serial` against a USB device's serial
            # descriptor, and `connection.device_path` against the port it
            # enumerated at.
            "identity": identity,
            # Which build this board is running, as a digest of the bytes it
            # is executing. A host tool compares it against the same byte
            # range extracted from the .uf2 it believes it flashed - see
            # scripts/uf2_image_digest.py.
            "firmware_image": firmware_image,
            "connection": {
                "port": self.serial_port,
                "device_path": self._device_path,
                "reads_ok": self._reads_ok,
                "reads_failed": self._reads_failed,
                "consecutive_failures": self._consecutive_failures,
                "resets": self._resets,
            },
            "magnet_state": str(self._magnet_state),
            "filament_detected": bool(self._filament_present),
            # "debug": {
            #     "move": repr(move),
            # },
            "motion": {
                "detected": move.detected if move else False,
                "direction": str(move.direction) if move else "idle",
                "commanded_distance": move.distance if move and not move.ended else 0.0,
                "expected_distance": move.expected_distance if move else 0.0,
                "measured_distance": move.measured_distance if move else 0.0,
                "measured_speed": speed or 0.0,
                "measured_volumetric_flow": self.extruder.filament_area * speed if speed else 0.0,
            },
            "underextrusion_rate": self._measured_underextrusion_rate(move) if move and self._is_printing else 0.0,
            "underextrusion_detected": bool(self._underextruding),
            "runout": bool(self._runout),
            "position": self.position,
        }

    def _get_extruder_pos(self, eventtime):
        """ Find the estimated extruder position at the given eventtime. """
        if self.main_mcu:
            print_time = self.main_mcu.estimated_print_time(eventtime)
            return self.extruder.find_past_position(print_time)

    def _capture_extruder_move(self, move_time, move, ea_index):
        clock_time = self.main_mcu.print_time_to_clock(move_time)
        eventtime = self.main_mcu._clocksync.estimate_clock_systime(clock_time)
        self._extruder_move_queue.add(eventtime, move)
        return self.orig_extruder_process_move(move_time, move, ea_index)

    def _inspect_commanded_move(self, eventtime):
        """ Check if the commanded position of the extruder has changed and
        keep track of commanded moves. """

        if self.toolhead.get_extruder() is not self.extruder:
            return

        extruder_move = self._extruder_move_queue.find_move_at_time(eventtime)
        if extruder_move and self._current_extruder_move != extruder_move:
            move = CommandedMove(eventtime, self.position, extruder_move.start_pos, extruder_move.end_pos)
            self._commanded_moves.insert(0, move)
            self._current_extruder_move = extruder_move

        self._extruder_move_queue.advance_time(eventtime)

        while len(self._commanded_moves) > 100:
            self._commanded_moves.pop()

    def _sensor_connected_changed(self, old_value, new_value, eventtime):
        logging.info(f"{self.name}: 'sensor_connected' changed from {old_value} to {new_value}")

        if old_value is None:
            return
        if new_value:
            # The board that came back is not necessarily the board that went
            # away - it may have been swapped, reflashed or provisioned while
            # it was gone. Drop the cached identity and ask again.
            self._identity = None
            self._firmware_image = None
            self._identity_next_attempt = 0.
            self.regs.discard_partial_reads()
            if self.serial_port:
                # It may have come back as another tty.
                self._device_path = os.path.realpath(self.serial_port)
                if not self._boot_marker_supported:
                    # Without the marker there is no telling a board that was
                    # replugged, and counts from zero, from one that kept its
                    # count. Rebase, so that neither reads as a move.
                    self._rebase()
            if self._boot_marker_supported is False:
                # It may have come back running newer firmware.
                self._boot_marker_supported = None
        if new_value:
            self._respond_info("Reconnected")
        else:
            self._respond_error("No longer connected or data cannot be read")

    def _filament_present_changed(self, old_value, new_value, eventtime):
        logging.info(f"{self.name}: 'filament_present' changed from {old_value} to {new_value}")

        for cb in self._switch_callbacks:
            cb(eventtime, new_value)

        if old_value is None:
            return
        if new_value:
            self._respond_info("Filament present")
        else:
            self._respond_error("Filament not present")

    def _update_identity(self, eventtime):
        """ Read the board's identity, once, and cache it.

        Identity does not change between reboots, so this has no business in
        the 100ms sensor poll: over I2C the serial register alone is 32
        RD_REQ events with the bus clock-stretching, and over UART it is
        bit-banged. Read it when the board first answers, keep it, and retry
        on a slow timer for as long as the read fails.

        Failure here is never fatal. A board that will not say who it is still
        reports filament, and taking Klippy down over a blank status field
        would be a far worse outcome than the blank field.

        The exceptions are provisioning. A locked board is re-read on the slow
        timer, since sensor_connected is held false for it and the reconnect
        that normally drops this cache never comes. And a failed auto-provision
        stops the printer, because a board that silently kept no identity is
        worse than a startup error. """
        if self._identity is not None and not self._identity.provisioned \
                and eventtime >= self._identity_recheck_at:
            self._identity = None

        if (self._identity is not None and self._firmware_image is not None) \
                or eventtime < self._identity_next_attempt:
            return

        pending = self._provision_expected is not None
        self._identity_next_attempt = eventtime + (
            PROVISION_REREAD_INTERVAL if pending else IDENTITY_RETRY_TIMEOUT)
        try:
            identity = self.regs.read_identity() if self._identity is None \
                else self._identity
        except Exception:
            logging.exception(f"{self.name}: reading the identity registers failed")
            identity = None

        if identity is None:
            # The board is not answering the window at all. Reading the image
            # registers now would only add failures to the same retry.
            if pending and eventtime >= self._provision_deadline:
                self._provision_failed(
                    f"did not answer within {PROVISION_TIMEOUT:.0f}s of being "
                    f"sent the identity {self._provision_expected}")
            return

        if identity is READ_PENDING:
            # A chunked read spent this attempt's budget. Nothing failed, so
            # carry on at the next poll rather than the retry timer.
            self._identity_next_attempt = eventtime
            return

        if self._identity is None:
            if pending and not self._provision_settled(identity, eventtime):
                return
            was_locked = self._identity_locked
            self._identity = identity
            self._identity_locked = not identity.provisioned
            logging.info(f"{self.name}: identity {identity!r}")
            armed, self._provision_armed = self._provision_armed, False
            if not identity.provisioned:
                self._identity_recheck_at = eventtime + IDENTITY_RETRY_TIMEOUT
                if armed and self.auto_provision and self.regs.bus_provisioning:
                    self._provision(eventtime)
                    return
                if not was_locked:
                    # The one thing this whole window exists to make sayable:
                    # the board is answering, and it is refusing on purpose.
                    # Said once, not again on every recheck or every attempt at
                    # the image registers.
                    self._respond_error(
                        f"board is not provisioned (identity {identity.state}), "
                        f"so it refuses to report sensor data. Provision it with "
                        f"scripts/roadrunner_admin.py over USB.")

        if self._firmware_image is None:
            try:
                image = self.regs.read_firmware_image()
            except Exception:
                logging.exception(
                    f"{self.name}: reading the image digest registers failed")
                image = None
            if image is READ_PENDING:
                self._identity_next_attempt = eventtime
            elif image is not None:
                self._firmware_image = image
                logging.info(f"{self.name}: firmware image {image!r}")

    def _provision(self, eventtime):
        """ Stage and commit a fresh UUID over I2C or UART, and return.

        Nothing waits here. The board reboots, and _update_identity re-reads
        the identity every PROVISION_REREAD_INTERVAL until it reads the serial
        this sent - that read-back is the acknowledgement. """
        new_uuid = _generate_uuid()
        expected = identity_serial(new_uuid)
        try:
            sent = self.regs.provision(new_uuid)
        except Exception:
            logging.exception(f"{self.name}: writing the provisioning registers failed")
            sent = False
        if not sent:
            self._provision_failed(
                f"could not be sent the identity {expected}: writing its "
                f"provisioning registers failed")
            return

        self._provision_expected = expected
        self._provision_deadline = eventtime + PROVISION_TIMEOUT
        self.regs.expect_reboot(True)
        self._identity = None
        self._identity_next_attempt = eventtime + PROVISION_REREAD_INTERVAL
        self.regs.discard_partial_reads()
        self._respond_info(
            f"board is not provisioned; provisioning it as {expected} "
            f"(auto_provision). It reboots, and reports sensor data once the "
            f"new identity reads back.", log=True)

    def _provision_settled(self, identity, eventtime) -> bool:
        """ Judge an identity read while provisioning is in flight. True when
        it settles the attempt either way; False to keep re-reading. """
        expected = self._provision_expected
        if identity.provisioned and identity.serial == expected:
            self._provision_expected = None
            self.regs.expect_reboot(False)
            self._respond_info(f"provisioned as {expected}", log=True)
            return True
        if identity.provisioned and identity.serial is not None:
            self._provision_failed(
                f"was sent the identity {expected} but came back as "
                f"{identity.serial}")
            return True
        if eventtime < self._provision_deadline:
            # Not rebooted yet, or its serial did not read this time.
            return False
        if identity.provisioned:
            self._provision_failed(
                f"came back provisioned, but its serial could not be read to "
                f"confirm it is {expected}")
        else:
            self._provision_failed(
                f"was sent the identity {expected} but is still unprovisioned "
                f"after {PROVISION_TIMEOUT:.0f}s; it refused the commit")
        return True

    def _provision_failed(self, reason):
        self._provision_expected = None
        self.regs.expect_reboot(False)
        msg = (f"{self.name}: auto_provision failed: the board {reason}. "
               f"Provision it with scripts/roadrunner_admin.py over USB, or set "
               f"auto_provision: False.")
        logging.error(msg)
        self.printer.invoke_shutdown(msg)

    def _read_boot_marker(self) -> typing.Optional[int]:
        """ Milliseconds since the board booted, or None when there is no
        usable value this poll.

        Only asked of a board that has answered the identity window at least
        once or has answered this register before: firmware older than the
        identity window has no 0x25 either, and an unknown register is not a
        failure worth a warning on every poll. """
        if self._boot_marker_supported is False:
            return None
        if self._boot_marker_supported is None and self._identity is None:
            return None

        data = self.regs.read_reg(SensorRegister.BOOT_MARKER, 4)
        marker = struct.unpack('<L', data)[0] if data and len(data) == 4 else None
        if marker == SensorRegister.BOOT_MARKER_LOCKED:
            marker = None

        if marker is not None:
            self._boot_marker_supported = True
            self._boot_marker_failures = 0
            return marker

        self._boot_marker_failures += 1
        if self._boot_marker_failures >= BOOT_MARKER_GIVE_UP:
            logging.info(
                f"{self.name}: the board is not answering the boot marker "
                f"register (0x{SensorRegister.BOOT_MARKER:02x}), so a board "
                f"reset cannot be told apart from a bus dropout until it "
                f"reconnects")
            self._boot_marker_supported = False
            self._boot_marker_failures = 0
        return None

    def _board_reset(self, boot_ms):
        """ The boot marker went down: the board restarted since the last poll.

        Its turn count restarted with it, so the next reading is unrelated to
        the last one. Position is held until the encoder is reporting again,
        then rebased. The commanded moves are dropped because a measurement
        that spans the reset is missing whatever moved while the board was
        down, and would read as underextrusion. """
        self._resets += 1
        self._rebase()
        self._respond_info(
            f"Board reset detected ({boot_ms} ms since boot); position will be "
            f"rebased with no distance recorded across the reset", log=True)

    def _rebase(self):
        self._rebase_pending = True
        self._rebase_detected_polls = 0
        self.clear_move_queue()

    def _update_state_from_sensor(self):
        """ Read data from sensor and sets the internal state to match. """

        eventtime = self.reactor.monotonic()
        self._inspect_commanded_move(eventtime)

        self._update_identity(eventtime)

        regs = self.regs.read()
        if regs and regs.connected:
            self._reads_ok += 1
            self._consecutive_failures = 0
        else:
            self._reads_failed += 1
            self._consecutive_failures += 1
        # A locked board's fill is already refused by the readers. This also
        # covers the provisioning window, from the commit until a provisioned
        # identity reads back, whatever the registers say meanwhile.
        self._sensor_connected.set(
            bool(regs and regs.connected) and not self._identity_locked,
            eventtime)
        if not self._sensor_connected:
            return

        self._magnet_state = MagnetState(regs.magnet_state)
        self._filament_present.set(regs.filament_presence == 1, eventtime)

        # Read after the sensor registers, not before: a reset landing between
        # the two reads then shows up as a lower marker on this poll, instead
        # of a post-reset reading slipping through under a pre-reset marker.
        boot_ms = self._read_boot_marker()
        if boot_ms is not None:
            if self._last_boot_ms is not None and boot_ms < self._last_boot_ms:
                self._board_reset(boot_ms)
            self._last_boot_ms = boot_ms
        elif self._boot_marker_supported:
            # This reading cannot be told apart from one taken after a reset,
            # so it moves nothing. The next poll catches up.
            return

        self._rotation_helper.update_raw(regs.full_turns, regs.angle)

        inv = (-1 if self.invert_direction else 1)
        sensor_position = self.rotation_distance * (self._rotation_helper.absolute_angular_position() * inv) / 360.

        if self._rebase_pending:
            if self._magnet_state.value != MagnetState.DETECTED:
                self._rebase_detected_polls = 0
                return
            self._rebase_detected_polls += 1
            if self._rebase_detected_polls < REBASE_DETECTED_POLLS:
                return
            # Carry on from where the old count left off. Whatever moved while
            # the board was down is lost, and no distance is invented for it.
            self._position_offset = self.position - sensor_position
            self._rebase_pending = False
            logging.info(f"{self.name}: position rebased at {self.position} after a board reset")
            return

        new_position = sensor_position + self._position_offset
        distance = new_position - self.position
        self.position = new_position

        if distance > 0.:
            # If we moved by any nonzero amount since previous measurement, toggle state and trigger callbacks
            self._motion_callback_state = not self._motion_callback_state
            for cb in self._motion_callbacks:
                cb(eventtime, self._motion_callback_state)

        if len(self._commanded_moves) > 0:
            move = self._commanded_moves[0]
            if not move.ended:
                event = SensorEvent(eventtime, self.position, distance, self._get_extruder_pos(eventtime))
                move.add_sensor_event(event, self._capture_history)

    def _handle_ready(self):
        """ Callback when printer becomes ready. """

        logging.info("[%s] ready" % (self.__class__.__name__, ))

        self.toolhead = self.printer.lookup_object('toolhead')
        self.extruder = self.printer.lookup_object(self.extruder_name)
        self.main_mcu = self.printer.lookup_object('mcu')

        self.orig_extruder_process_move = self.extruder.process_move
        self.extruder.process_move = self._capture_extruder_move

        # Position is still zero, so a provisioning reboot on the first
        # identity read cannot fake a move.
        self._provision_armed = True
        self.reactor.update_timer(self._sensor_update_timer, self.reactor.NOW)

    def _handle_homing_begin(self, hmove):
        self._is_homing = True
        logging.info("[%s] homing begin (no sensor update)" % (self.__class__.__name__, ))

    def _handle_homing_end(self, hmove):
        self._is_homing = False
        logging.info("[%s] homing end (sensor update resumed)" % (self.__class__.__name__, ))

    def _handle_printing(self, print_time):
        """ Callback when printing starts. """

        logging.info("[%s] printing" % (self.__class__.__name__, ))
        eventtime = self.main_mcu.print_time_to_clock(print_time)
        self._runout.set(False, eventtime)
        self._underextrusion_start_time = None
        self._underextruding.set(False, eventtime)
        self._is_printing = True
        self.clear_move_queue()
        self._status_evaluation_move = None

    def _handle_not_printing(self, print_time):
        """ Callback when printing is finished. """

        logging.info("[%s] not printing" % (self.__class__.__name__, ))
        self._is_printing = False
        self.all_moves_ended()

    def _respond_error(self, msg):
        """ Print and error to the gcode console. """
        msg = f"{self.name}: {msg}"
        logging.warning(msg)
        lines = msg.strip().split('\n')
        if len(lines) > 1:
            self.gcode.respond_info("\n".join(lines), log=False)
        self.gcode.respond_raw('!! %s' % (lines[0].strip(),))

    def _respond_info(self, msg, log=False):
        self.gcode.respond_info(f"{self.name}: {msg}", log)

    def _exec_gcode(self, prefix, template):
        """ Execute the given gcode with error handling. """
        try:
            self.gcode.run_script(prefix + template.render() + "\nM400")
        except Exception:
            logging.exception("Script running error")
        self.runout_helper.min_event_systime = self.reactor.monotonic() + self.runout_helper.event_delay

    def _runout_event_handler(self, eventtime):
        """ Call the runout code and optionally pause the print. """
        pause_prefix = ""
        if self.runout_helper.runout_pause:
            # Pausing from inside an event requires that the pause portion
            # of pause_resume execute immediately.
            pause_resume = self.printer.lookup_object('pause_resume')
            pause_resume.send_pause_command()
            pause_prefix = "PAUSE\n"
            self.printer.get_reactor().pause(eventtime + self.runout_helper.pause_delay)
        self._exec_gcode(pause_prefix, self.runout_helper.runout_gcode)

    def _is_sensor_healthy(self):
        """ The sensor is 'unhealthy' when it stops responding, or when the magnet
        is too far from the magnetic rotary encoder."""
        return self._sensor_connected and \
            self._magnet_state.value == MagnetState.DETECTED

    def _sensor_unhealthy_reason(self) -> str:
        """ Returns a reason for the sensor being unhealthy for displaying in error messages. """
        if not self._sensor_connected:
            return "no data from sensor"
        if self._magnet_state.value != MagnetState.DETECTED:
            return "magnet %s" % (str(self._magnet_state), )
        return "unknown reason"

    def _is_runout_condition(self, eventtime):
        """ Checks whether there is a runout condition, either immediately when
        the filament is not detected, or after the configured period of time when
        underextruding. """

        if not self._filament_present:
            return True

        rate = self._measured_underextrusion_rate(self._status_evaluation_move)
        if rate > self.underextrusion_max_rate:
            if self._underextrusion_start_time is None:
                self._underextrusion_start_time = self.reactor.monotonic()
                # self._respond_error("Detected %.2f%% underextrusion starting at %.2f" %
                #                     (rate * 100, self._underextrusion_start_time))
                return False
            elif self._underextrusion_start_time + self.underextrusion_period < self.reactor.monotonic():
                self._underextruding.set(True, eventtime)
                return True
        elif self._underextrusion_start_time is not None:
            self._underextruding.set(False, eventtime)
            self._underextrusion_start_time = None

        return False

    def _unhealthy_changed(self, old_value, new_value, eventtime):
        logging.info(f"{self.name}: 'unhealthy' changed from {old_value} to {new_value}")
        if new_value is False:
            return

        if new_value is True:
            self._respond_error("Unhealthy (%s)" %
                                (self._sensor_unhealthy_reason(), ))
        else:
            self._respond_info("Became healthy again")

    def _runout_changed(self, old_value, new_value, eventtime):
        logging.info(f"{self.name}: 'runout' changed from {old_value} to {new_value}")

    def _underextruding_changed(self, old_value, new_value, eventtime):
        logging.info(f"{self.name}: 'underextruding' changed from {old_value} to {new_value}")

        if new_value:
            self._respond_error("Detected underextrusion for over %.2fs" %
                                (self.underextrusion_period, ))
        elif self._underextrusion_start_time:
            self._respond_info("Underextrusion cleared after %.2fs" %
                                    (self.reactor.monotonic() - self._underextrusion_start_time))

    def _check_print_issues(self, eventtime):
        """ Call runout code when print issues are detected. """

        if not self._is_printing:
           return

        if not self._is_sensor_healthy():
            if not self._unhealthy:
                self._unhealthy.set(True, eventtime)
                self._runout_event_handler(eventtime)
            return
        else:
            self._unhealthy.set(False, eventtime)

        if self._is_runout_condition(eventtime):
            if not self._runout:
                self._runout.set(True, eventtime)
                self._runout_event_handler(eventtime)
            return
        else:
            # runout restored
            self._runout.set(False, eventtime)

    def _sensor_update_event(self, eventtime):
        """ Periodic timer to fetch sensor data and update internal state. """

        if not self._is_homing:
            self._update_state_from_sensor()
            self._status_evaluation_move = self._combine_moves_for_distance(self.move_evaluation_distance)

            if eventtime >= self.runout_helper.min_event_systime and self.runout_helper.sensor_enabled:
                self._check_print_issues(eventtime)

        return eventtime + CHECK_RUNOUT_TIMEOUT

    def all_moves_ended(self):
        for move in self._commanded_moves:
            move.ended = True

    def clear_move_queue(self):
        self._commanded_moves = []

    def has_stopped_moving(self):
        if len(self._commanded_moves) > 0:
            return self._commanded_moves[0].has_stopped_moving()

    def capture_history(self, capture):
        self._capture_history = capture

def load_config_prefix(config):
    return HighResolutionFilamentSensor(config)
