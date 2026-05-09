# LagKing V3 BLE worker, bleak-based.
#
# Why bleak instead of Qt's QLowEnergyController: Qt6's BLE-on-Windows path
# silently times out on connectToDevice() against the LagKing peripheral,
# even when the radio (Intel adapter, current driver) is otherwise healthy.
# Bleak talks to the WinRT BLE API directly and connects + subscribes
# end-to-end on the same gate, same machine, same firmware. The MLM2PRO and
# R10 launch monitor inputs in this connector still use Qt — only the
# LagKing input is bleak.
#
# Threading: bleak is async / asyncio. We spin a dedicated asyncio event
# loop in a python.threading thread (NOT a QThread, since we don't need
# Qt's signal machinery on the bleak side). The bleak loop pushes results
# back to the Qt UI thread by emit()ing the worker's signals — Qt's
# auto-connection automatically queues them across threads.
#
# Sleep policy: gate has a soft-sleep idle timer (~1 min battery / 5 min
# USB). We keep it awake by writing to the WAKE characteristic on a 30 s
# heartbeat, but ONLY when the player is on the green (current_club ==
# 'PT'). Off the green, we let the gate soft-sleep to save battery.

import asyncio
import logging
import struct
import threading
from typing import Optional

from bleak import BleakClient, BleakScanner
from bleak.exc import BleakError
from PySide6.QtCore import Signal

from src.ball_data import BallData, PuttType
from src.worker_base import WorkerBase

# Firmware UUIDs — must mirror product/v3/firmware/ble_service.cpp.
SERVICE_UUID = '4e5f6a7b-8c9d-0e1f-2a3b-4c5d6e7f8091'
PUTT_CHAR_UUID = '4e5f6a7b-8c9d-0e1f-2a3b-4c5d6e7f8092'
WAKE_CHAR_UUID = '4e5f6a7b-8c9d-0e1f-2a3b-4c5d6e7f8104'
LAST_ERROR_CHAR_UUID = '4e5f6a7b-8c9d-0e1f-2a3b-4c5d6e7f8107'
CLIENT_KIND_CHAR_UUID = '4e5f6a7b-8c9d-0e1f-2a3b-4c5d6e7f8112'
SOFT_SLEEP_NOW_CHAR_UUID = '4e5f6a7b-8c9d-0e1f-2a3b-4c5d6e7f8113'
CCCD_UUID = '00002902-0000-1000-8000-00805f9b34fb'

# Firmware client-kind values. Default for any peer is APP (the firmware
# treats unidentified peers as the companion app and bypasses soft-sleep).
# We write CONNECTOR on connect so the firmware lets the gate soft-sleep
# during off-green portions of a GSPro round.
CLIENT_KIND_APP = 0
CLIENT_KIND_CONNECTOR = 1

# m/s → mph for BallData / GSPro Open Connect.
METERS_PER_S_TO_MPH = 2.2369362921

# 29-byte unsigned-payload size on the wire (firmware also has a 47-byte
# signed variant; we ignore the trailing anti-cheat fields).
PUTT_PAYLOAD_MIN = 29

# Putt-flag bits (mirror PuttResult flags in firmware).
FLAG_HAS_ANGLE = 0x01

ERROR_NAMES = {
    1: 'Beam timeout',
    2: 'Physics solve invalid',
    3: 'Calibration failed',
    4: 'BLE init failed',
    5: 'Storage failure',
}

MISSING_BEAM_BITS = (
    (0x01, 'F1'),
    (0x02, 'F2'),
    (0x04, 'B1'),
    (0x08, 'B2'),
)

# Pre-gate roll compensation. The user putts from a fixed setup distance
# behind the gate (firmware: SETUP_DISTANCE_FT = 2.0 ft). The gate measures
# the ball's speed AS IT CROSSES the gate, by which point the ball has
# already lost some energy to friction over those 2 ft on the user's
# putting surface. To send GSPro a faithful "ball-leaves-putter" speed,
# we add that 2 ft of deceleration back:
#
#   v_launch² = v_gate² + 2 × a(stimp) × setup_ft
#
# where a(stimp) is the friction deceleration of the user's surface,
# derived from the stimpmeter relation. A stimpmeter ramp imparts a
# fixed launch speed (~1.83 m/s = 4.1 mph), and the ball rolls `stimp_ft`
# feet on that surface. v² = 2·a·d ⇒ a = v_stimp² / (2·stimp_m).
#
# Once the launch speed reaches GSPro, GSPro applies its own deceleration
# on its own virtual green at whatever stimp GSPro is set to. We don't
# touch that — it's GSPro's job. This mirrors the firmware's split
# between "putting surface stimp" (user's 2 ft of approach) and "target
# stimp" (the simulated rollout green).
SETUP_DISTANCE_FT = 2.0
FEET_TO_M = 0.3048
STIMP_REF_SPEED_MPS = 1.83  # ball-leaves-stimpmeter-ramp speed in m/s
MPS_TO_MPH = 2.2369362921


def _stimp_decel_mps2(stimp_ft: float) -> float:
    """Friction deceleration on a surface with the given stimpmeter
    reading (in feet of roll). Higher stimp = lower deceleration."""
    if stimp_ft <= 0.01:
        return 0.0
    stimp_m = stimp_ft * FEET_TO_M
    return (STIMP_REF_SPEED_MPS * STIMP_REF_SPEED_MPS) / (2.0 * stimp_m)


def _back_compensate_speed_mph(v_gate_mps: float, surface_stimp_ft: float) -> float:
    """Add SETUP_DISTANCE_FT of deceleration back to a gate-measured
    speed to recover the ball-leaves-putter launch speed. Returns mph."""
    decel = _stimp_decel_mps2(surface_stimp_ft)
    setup_m = SETUP_DISTANCE_FT * FEET_TO_M
    v_launch_sq = v_gate_mps * v_gate_mps + 2.0 * decel * setup_m
    if v_launch_sq <= 0.0:
        return 0.0
    return (v_launch_sq ** 0.5) * MPS_TO_MPH


# Wake heartbeat: every 30 s while club == 'PT'. Firmware soft-sleep on
# battery is 1 min idle (5x on USB); 30 s is comfortable margin.
WAKE_HEARTBEAT_SECONDS = 30.0

# How long to wait per scan attempt. Bleak filters during the active scan,
# so this caps how long the user waits for "no gate found" feedback.
SCAN_TIMEOUT_SECONDS = 60.0

# How long to wait for an individual connect attempt before declaring it
# failed. The Intel adapter typically connects in 1–2 s; 15 s leaves room
# for a slow first connect.
CONNECT_TIMEOUT_SECONDS = 15.0

# Gap between connect retries while the gate is supposedly available.
RECONNECT_DELAY_SECONDS = 2.0

# WinRT can report the BLE link as connected before the GATT table and CCCD
# write path are fully settled. This small pause keeps the subscribe path from
# immediately poking a still-warming link.
POST_CONNECT_SETTLE_SECONDS = 1.0

# The standalone bleak diagnostic once succeeded after retrying start_notify,
# so keep the connector aligned with that test instead of giving up early.
SUBSCRIBE_RETRY_ATTEMPTS = 5


class WorkerDeviceLagKing(WorkerBase):
    shot = Signal(object)
    status = Signal(str, str)
    connected = Signal(str)
    disconnected = Signal(str)

    def __init__(self, putting_settings=None):
        super().__init__()
        self.name = 'WorkerDeviceLagKing'
        self._putting_settings = putting_settings
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_thread: Optional[threading.Thread] = None
        self._stop_event: Optional[asyncio.Event] = None
        self._client: Optional[BleakClient] = None
        # Updated on the bleak thread; read on the Qt thread. Set/get of a
        # python str is atomic so a lock isn't necessary.
        self._current_club: str = ''

    def run(self) -> None:
        # Called by WorkerBase / QThread. Spin our own asyncio loop in a
        # background thread; this method returns immediately so the worker
        # thread isn't blocked.
        self.started.emit()
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(
            target=self._loop_runner, name='lagking-bleak', daemon=True
        )
        self._loop_thread.start()

    def _loop_runner(self) -> None:
        assert self._loop is not None
        asyncio.set_event_loop(self._loop)
        self._stop_event = asyncio.Event()
        try:
            self._loop.run_until_complete(self._main())
        finally:
            self._loop.close()

    async def _main(self) -> None:
        logging.debug('LagKing bleak worker starting')
        # Outer loop: scan-connect-subscribe-run until we're told to stop
        # (shutdown drops _stop_event). Each iteration is one full lifecycle.
        while self._stop_event is not None and not self._stop_event.is_set():
            try:
                await self._one_session()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logging.debug(f'LagKing session error: {e!r}')
                self.status.emit('Session error', repr(e))
            # Brief pause before re-scanning to avoid hot-spinning on a
            # peripheral that's offline.
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=RECONNECT_DELAY_SECONDS
                )
            except asyncio.TimeoutError:
                pass
        logging.debug('LagKing bleak worker stopped')

    async def _one_session(self) -> None:
        self.status.emit('Scanning', 'looking for LagKing gate')
        device = await self._find_gate()
        if device is None:
            msg = (
                'No LagKing gate found. Check: gate powered on (RGB red/green), '
                'phone app disconnected, plenty of battery.'
            )
            logging.debug(msg)
            self.status.emit('Not found', msg)
            return
        name = device.name or 'LagKing'
        self.status.emit('Found', f'{name} @ {device.address}')

        # On Windows, broad GATT discovery and the pairing path are both
        # intermittent against this peripheral. The most stable path is: no
        # Windows pairing dance, ask WinRT for only the LagKing service, then
        # subscribe.
        try:
            async with BleakClient(
                device,
                timeout=CONNECT_TIMEOUT_SECONDS,
                pair=False,
                services=[SERVICE_UUID],
                disconnected_callback=self._on_disconnect_cb,
            ) as client:
                self._client = client
                self.status.emit('Connecting', name)
                if not client.is_connected:
                    self.status.emit('Connect failed', 'is_connected=False')
                    return
                self.status.emit(
                    'Settling',
                    f'waiting {POST_CONNECT_SETTLE_SECONDS:.1f}s before GATT ops',
                )
                await asyncio.sleep(POST_CONNECT_SETTLE_SECONDS)
                # Subscribe with retry — bleak has been seen to fail the
                # first start_notify on Windows with 'Unreachable', then
                # succeed on the second.
                if not await self._subscribe_with_retry(client):
                    return
                await self._subscribe_error_reporting(client)
                self.status.emit('Subscribed', name)
                self.connected.emit('Connected')
                # Identify ourselves to the firmware as the GSPro connector.
                # Firmware default is "app" — connected app peers bypass the
                # soft-sleep idle timer. We don't want that: the connector
                # should let the gate soft-sleep when GSPro is off-green.
                # The connector keeps the gate awake by pinging WAKE while
                # the putter is selected (see _run_until_disconnect).
                try:
                    await client.write_gatt_char(
                        CLIENT_KIND_CHAR_UUID,
                        bytes([CLIENT_KIND_CONNECTOR]),
                        response=False,
                    )
                except Exception as e:
                    # Older firmware (< 8112 char) won't expose this. Not
                    # fatal — we just don't get the soft-sleep policy
                    # bypass. Log and proceed.
                    logging.debug(f'LagKing client-kind write failed: {e}')
                # Run heartbeat and wait for disconnect or shutdown.
                await self._run_until_disconnect(client)
        except BleakError as e:
            logging.debug(f'LagKing BleakError: {e!r}')
            self.status.emit('BLE error', str(e))
        except asyncio.TimeoutError:
            self.status.emit('Connect timeout', name)
        finally:
            self._client = None
            # Mirror an actual disconnect signal so any UI listeners reset
            # their state and the connector knows to stop showing 'Running'
            # as 'Connected'.
            self.disconnected.emit('Disconnected')

    @staticmethod
    def _is_gate(device, adv) -> bool:
        # Match by service UUID (always present in primary advertising
        # packet), fall back to local name (lives in scan response, which
        # Windows occasionally drops from the device cache).
        uuids = [u.lower() for u in (adv.service_uuids or [])]
        if SERVICE_UUID.lower() in uuids:
            return True
        return bool(device.name and device.name.startswith('LagKing'))

    async def _find_gate(self):
        # BleakScanner.find_device_by_filter has been flaky on this WinRT
        # stack: a normal detection callback sees LagKing advertisements while
        # the helper still times out. Keep the scan broad and pick the gate
        # ourselves from the rolling callback cache.
        seen = {}

        def on_detect(device, adv):
            seen[device.address] = (device, adv)

        async with BleakScanner(detection_callback=on_detect) as _:
            deadline = asyncio.get_running_loop().time() + SCAN_TIMEOUT_SECONDS
            while asyncio.get_running_loop().time() < deadline:
                for device, adv in list(seen.values()):
                    if self._is_gate(device, adv):
                        return device
                await asyncio.sleep(0.1)
        return None

    async def _subscribe_with_retry(self, client: BleakClient) -> bool:
        # Force a fresh services / characteristics discovery before
        # subscribing. Bleak's WinRT backend caches the GATT table
        # across runs, and a stale cache can return "characteristic not
        # found" even though the gate exposes it (the cache is keyed by
        # the peripheral's MAC and survives restarts of the connector).
        try:
            await self._ensure_services(client)
        except Exception as e:
            logging.debug(f'LagKing service discovery failed: {e}')

        self._log_gatt_table(client)

        # Look up the characteristic explicitly so we can fall back to
        # service-then-characteristic discovery if the top-level UUID
        # lookup misses.
        char = None
        try:
            services = client.services
            svc = services.get_service(SERVICE_UUID)
            if svc is not None:
                char = svc.get_characteristic(PUTT_CHAR_UUID)
        except Exception as e:
            logging.debug(f'LagKing service lookup failed: {e}')

        if char is None:
            self.status.emit(
                'Subscribe failed',
                'putt characteristic not exposed (service discovery miss)',
            )
            return False

        last_err: Optional[Exception] = None
        for attempt in range(1, SUBSCRIBE_RETRY_ATTEMPTS + 1):
            try:
                # Pass the characteristic object (not UUID string) so bleak
                # uses the discovered handle directly.
                await client.start_notify(char, self._on_notify)
                last_err = None
                return True
            except Exception as e:
                last_err = e
                self.status.emit(
                    'Subscribe retry',
                    f'attempt {attempt} failed: {e!r}',
                )
                # If the link is gone there's nothing to retry.
                if not client.is_connected:
                    break
                await asyncio.sleep(0.5)
        if last_err is not None:
            self.status.emit('Subscribe failed', repr(last_err))
            if client.is_connected and await self._manual_cccd_notify(client, char):
                return True
        return False

    async def _subscribe_error_reporting(self, client: BleakClient) -> None:
        char = self._lookup_lagking_char(client, LAST_ERROR_CHAR_UUID)
        if char is None:
            logging.debug('LagKing last-error characteristic not exposed')
            self.status.emit('Firmware error', 'LAST_ERROR characteristic not exposed')
            return

        try:
            data = await client.read_gatt_char(char)
            self._log_firmware_error(data, source='read')
        except Exception as e:
            logging.debug(f'LagKing last-error read failed: {e!r}')
            self.status.emit('Firmware error read failed', repr(e))

        try:
            await client.start_notify(char, self._on_error_notify)
            logging.debug(
                f'LagKing subscribed to firmware errors on handle 0x{char.handle:04X}'
            )
        except Exception as e:
            logging.debug(f'LagKing last-error notify subscribe failed: {e!r}')
            self.status.emit('Firmware error subscribe failed', repr(e))

    def _lookup_lagking_char(self, client: BleakClient, char_uuid: str):
        try:
            services = client.services
            svc = services.get_service(SERVICE_UUID)
            if svc is not None:
                return svc.get_characteristic(char_uuid)
        except Exception as e:
            logging.debug(f'LagKing characteristic lookup failed for {char_uuid}: {e}')
        return None

    async def _ensure_services(self, client: BleakClient) -> None:
        get_services = getattr(client, 'get_services', None)
        if get_services is not None:
            await get_services()
            return

        try:
            client.services
            return
        except Exception:
            pass

        backend = getattr(client, '_backend', None)
        backend_get_services = getattr(backend, '_get_services', None)
        if backend is None or backend_get_services is None:
            raise BleakError('Service discovery unavailable')
        backend.services = await backend_get_services()

    def _log_gatt_table(self, client: BleakClient) -> None:
        try:
            services = client.services
        except Exception as e:
            logging.debug(f'LagKing GATT table unavailable: {e}')
            self.status.emit('GATT', f'table unavailable: {e!r}')
            return

        lines = []
        lagking_service_found = False
        for service in services:
            if service.uuid.lower() == SERVICE_UUID.lower():
                lagking_service_found = True
            lines.append(f'service {service.uuid} handle=0x{service.handle:04X}')
            for char in service.characteristics:
                props = ','.join(char.properties)
                lines.append(
                    f'  char {char.uuid} handle=0x{char.handle:04X} props={props}'
                )
                for desc in char.descriptors:
                    lines.append(
                        f'    desc {desc.uuid} handle=0x{desc.handle:04X}'
                    )

        logging.debug('LagKing GATT table:\n' + '\n'.join(lines))
        self.status.emit(
            'GATT',
            f'{len(lines)} entries; LagKing service found={lagking_service_found}',
        )

    async def _read_probe(self, client: BleakClient, char) -> bool:
        try:
            data = await client.read_gatt_char(char)
            self.status.emit(
                'Read probe',
                f'ok: {len(data)} bytes from handle 0x{char.handle:04X}',
            )
            return True
        except Exception as e:
            self.status.emit(
                'Read probe failed',
                f'{e!r} (connected={client.is_connected})',
            )
            logging.debug(f'LagKing read probe failed: {e!r}')
            return client.is_connected

    async def _manual_cccd_notify(self, client: BleakClient, char) -> bool:
        # Diagnostic / fallback path for bleak-on-Windows. Bleak 3 blocks
        # public CCCD writes, so use the WinRT backend directly after adding
        # the same value_changed handler start_notify would normally install.
        cccd = char.get_descriptor(CCCD_UUID)
        if cccd is None:
            self.status.emit('Manual CCCD', '0x2902 descriptor not discovered')
            return False

        backend = getattr(client, '_backend', None)
        callbacks = getattr(backend, '_notification_callbacks', None)
        if backend is None or callbacks is None or not hasattr(char.obj, 'add_value_changed'):
            self.status.emit('Manual CCCD', 'WinRT backend hook unavailable')
            return False

        loop = asyncio.get_running_loop()

        def handle_value_changed(_sender, args) -> None:
            value = bytearray(args.characteristic_value)
            loop.call_soon_threadsafe(self._on_notify, char, value)

        event_handler_token = char.obj.add_value_changed(handle_value_changed)
        callbacks[char.handle] = event_handler_token
        try:
            await backend.write_gatt_descriptor(cccd, b'\x01\x00')
            self.status.emit(
                'Manual CCCD',
                f'enabled notifications via descriptor 0x{cccd.handle:04X}',
            )
            return True
        except Exception as e:
            callbacks.pop(char.handle, None)
            try:
                char.obj.remove_value_changed(event_handler_token)
            except Exception:
                pass
            self.status.emit(
                'Manual CCCD failed',
                f'{e!r} (connected={client.is_connected})',
            )
            logging.debug(f'LagKing manual CCCD write failed: {e!r}')
            return False

    async def _run_until_disconnect(self, client: BleakClient) -> None:
        # Tick the wake heartbeat while connected, until we lose the link
        # or are asked to stop.
        while client.is_connected and (
            self._stop_event is None or not self._stop_event.is_set()
        ):
            if self._current_club == 'PT':
                try:
                    # response=False = write-without-response; matches the
                    # firmware WAKE characteristic which is plain WRITE.
                    await client.write_gatt_char(
                        WAKE_CHAR_UUID, b'\x01', response=False
                    )
                except Exception as e:
                    logging.debug(f'LagKing wake write failed: {e}')
            try:
                await asyncio.wait_for(
                    self._stop_event.wait()
                    if self._stop_event
                    else asyncio.sleep(WAKE_HEARTBEAT_SECONDS),
                    timeout=WAKE_HEARTBEAT_SECONDS,
                )
            except asyncio.TimeoutError:
                pass

    def _on_notify(self, _char, data: bytearray) -> None:
        # Runs on the bleak / WinRT callback thread. Parse, then emit a
        # Qt signal — Qt queues it for the UI thread automatically.
        if len(data) < PUTT_PAYLOAD_MIN:
            logging.debug(f'LagKing short notification: {len(data)} bytes')
            return
        try:
            (
                speed_mps,
                distance_ft,
                angle_deg,
                proximity_ft,
                surface_stimp,
                target_stimp,
                target_distance_ft,
            ) = struct.unpack_from('<7f', bytes(data), 0)
            flags = data[28]
        except struct.error as e:
            logging.debug(f'LagKing parse error: {e}')
            return

        ball = BallData()
        ball.putt_type = PuttType.LAGKING
        ball.good_shot = True
        ball.club = 'PT'
        # Gate speed is measured 2 ft after address. Add that small friction
        # loss back so GSPro receives estimated ball-leaves-putter speed, then
        # let GSPro's native stimp/roll model do the rest.
        measured_speed_mph = round(speed_mps * METERS_PER_S_TO_MPH, 2)
        launch_speed_mph = _back_compensate_speed_mph(speed_mps, surface_stimp)
        ball.speed = round(launch_speed_mph, 2)
        if flags & FLAG_HAS_ANGLE:
            ball.hla = round(angle_deg, 2)
        else:
            ball.hla = 0.0
        ball.total_spin = 0.0
        ball.spin_axis = 0.0
        ball.back_spin = 0.0
        ball.side_spin = 0.0
        detail = (
            f'gate={measured_speed_mph:.2f} mph '
            f'launch={launch_speed_mph:.2f} mph '
            f'sent={ball.speed:.2f} mph '
            f'hla={ball.hla:.2f} surface_stimp={surface_stimp:.1f} '
            f'firmware_distance={distance_ft:.2f} ft '
            f'target={target_distance_ft:.1f} ft prox={proximity_ft:.2f} ft '
            f'flags=0x{flags:02x}'
        )
        logging.info(f'LagKing putt notification parsed: {detail}')
        self.status.emit('Putt', detail)
        # GSPro Open Connect v1 has no shot-type / putt flag. The receiving
        # side decides "this is a putt" purely from the GSPro user's
        # currently selected club (Player.Club == "PT"). If we forward a
        # BallData while a non-putter is selected, GSPro feeds it through
        # the full-flight physics solver and renders nonsense — e.g.
        # CARRY = 1300+ ft on a 17-ft putt because Speed ≈ 6 mph + VLA = 0
        # is far outside the solver's input domain.
        #
        # Only drop the putt when GSPro has explicitly told us a non-putter
        # is selected (Code 201 message with Player.Club != "PT"). When we
        # haven't received any club info yet (empty string at connect) we
        # let the putt through — GSPro doesn't push 201 messages until the
        # club changes, so the very first putt of a session would otherwise
        # always be dropped.
        if self._current_club and self._current_club != 'PT':
            self.status.emit(
                'Putt dropped',
                f'GSPro club={self._current_club} (need PT) — '
                f'select the putter in GSPro to forward this shot',
            )
            return
        self.shot.emit(ball)

    def _on_disconnect_cb(self, _client) -> None:
        # bleak callback when the link drops. We don't need to do much
        # here — the `async with BleakClient(...)` context manager raises,
        # _one_session falls through, and the outer loop reconnects.
        self.status.emit('Disconnected', 'link lost')

    def _on_error_notify(self, _char, data: bytearray) -> None:
        self._log_firmware_error(data, source='notify')

    def _log_firmware_error(self, data: bytearray, source: str) -> None:
        if len(data) < 4:
            logging.debug(
                f'LagKing firmware error {source}: short payload '
                f'({len(data)} bytes)'
            )
            return
        try:
            seq, code, context = struct.unpack_from('<HBB', bytes(data), 0)
        except struct.error as e:
            logging.debug(f'LagKing firmware error {source}: parse failed: {e}')
            return

        if seq == 0 and code == 0:
            logging.debug('LagKing firmware last error: none since boot')
            return

        name = ERROR_NAMES.get(code, f'Unknown error {code}')
        context_text = self._describe_firmware_error_context(code, context)
        detail = (
            f'E{code} {name}; seq={seq} context=0x{context:02x}'
            f'{context_text}'
        )
        logging.warning(f'LagKing firmware error {source}: {detail}')
        self.status.emit('Firmware error', detail)

    @staticmethod
    def _describe_firmware_error_context(code: int, context: int) -> str:
        if code == 1:
            missing = [name for bit, name in MISSING_BEAM_BITS if context & bit]
            if missing:
                return f' missing_beams={",".join(missing)}'
            return ' missing_beams=none_or_unknown'
        if context:
            return f' raw_context=0x{context:02x}'
        return ''

    # GSPro pushes club-selected events here via DevicePuttingBase.
    # Update the local cache, then signal sleep policy on club transitions:
    #   non-PT → PT: immediate WAKE so the gate is alert by the time the
    #     player addresses the ball (rather than waiting up to 30 s for
    #     the next heartbeat tick).
    #   PT → non-PT: immediate SOFT_SLEEP_NOW so the gate drops to
    #     low-power idle the moment GSPro leaves the green, instead of
    #     waiting for the firmware idle timer.
    def club_selected(self, club: str) -> None:
        super().club_selected(club)
        prev = self._current_club
        self._current_club = club
        if self._client is None:
            return
        if club == 'PT' and prev != 'PT':
            self._submit_one_byte_write(WAKE_CHAR_UUID, 'wake')
        elif prev == 'PT' and club != 'PT':
            self._submit_one_byte_write(SOFT_SLEEP_NOW_CHAR_UUID, 'soft-sleep-now')

    def _submit_one_byte_write(self, char_uuid: str, label: str) -> None:
        # Schedule a 1-byte write on the bleak asyncio thread from the Qt
        # thread. Used by club_selected to push wake / soft-sleep-now
        # signals without blocking the GSPro click handler.
        if self._loop is None or self._client is None:
            return

        async def _write():
            if self._client is not None and self._client.is_connected:
                try:
                    await self._client.write_gatt_char(
                        char_uuid, b'\x01', response=False
                    )
                except Exception as e:
                    logging.debug(f'LagKing {label} write failed: {e}')

        try:
            asyncio.run_coroutine_threadsafe(_write(), self._loop)
        except Exception as e:
            logging.debug(f'LagKing {label} submit failed: {e}')

    def shutdown(self) -> None:
        if self._loop is not None and self._stop_event is not None:
            try:
                self._loop.call_soon_threadsafe(self._stop_event.set)
            except Exception as e:
                logging.debug(f'LagKing shutdown signal failed: {e}')
        if self._loop_thread is not None:
            self._loop_thread.join(timeout=10)
            self._loop_thread = None
        self._loop = None
        self._stop_event = None
        super().shutdown()

    def send_error(self, error) -> None:
        self.error.emit((error,))
