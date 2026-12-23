"""Communication with an Intesisbox device."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
import logging
from typing import Any

_LOGGER = logging.getLogger(__name__)

API_DISCONNECTED = "Disconnected"
API_CONNECTING = "Connecting"
API_AUTHENTICATED = "Connected"

POWER_ON = "ON"
POWER_OFF = "OFF"
POWER_STATES = [POWER_ON, POWER_OFF]

MODE_AUTO = "AUTO"
MODE_DRY = "DRY"
MODE_FAN = "FAN"
MODE_COOL = "COOL"
MODE_HEAT = "HEAT"
MODES = [MODE_AUTO, MODE_DRY, MODE_FAN, MODE_COOL, MODE_HEAT]

FUNCTION_ONOFF = "ONOFF"
FUNCTION_MODE = "MODE"
FUNCTION_SETPOINT = "SETPTEMP"
FUNCTION_FANSP = "FANSP"
FUNCTION_VANEUD = "VANEUD"
FUNCTION_VANELR = "VANELR"
FUNCTION_AMBTEMP = "AMBTEMP"
FUNCTION_ERRSTATUS = "ERRSTATUS"
FUNCTION_ERRCODE = "ERRCODE"

NULL_VALUES = ["-32768", "32768"]

# A line with no terminator longer than this is discarded. The longest reply
# the device sends is a LIMITS list, well under a hundred bytes.
MAX_LINE_LENGTH = 1024

# The query is sent immediately. Bound the reply wait so a silent device
# cannot hold back Home Assistant updates indefinitely.
LIMITS_RESPONSE_TIMEOUT = 0.5

# The WMP spec says the device closes the TCP connection after 1 minute
# without traffic, and recommends a keepalive every 30-60 s.
KEEPALIVE_INTERVAL = 45
# Full status refresh. Changes arrive spontaneously as CHN messages, so this is
# only a backstop against missed pushes.
STATUS_POLL_INTERVAL = 60 * 5
# Ambient temperature is pushed on change, but poll it as well so a missed push
# cannot leave the reported temperature stale indefinitely.
AMBTEMP_POLL_INTERVAL = 60

# The spec requires more than 1 second between opening and closing TCP sockets.
# Backoff starts there and grows to avoid hammering a device that is off.
RECONNECT_MIN_DELAY = 1.5
RECONNECT_MAX_DELAY = 60

# How long a freshly opened socket may go without answering ID before it is
# closed and the reconnect backoff grows.
CONNECT_TIMEOUT = 15

background_tasks = set()


def clean_background_task(task):
    """Handle background task completion, logging any unexpected failure."""
    background_tasks.discard(task)
    if task.cancelled():
        return
    if exc := task.exception():
        _LOGGER.error("Background task failed: %r", exc)


def ensure_background_task(coro, loop):
    """Schedule a coroutine on the given loop and keep a reference to it."""
    task = asyncio.ensure_future(coro, loop=loop)
    background_tasks.add(task)
    task.add_done_callback(clean_background_task)
    return task


class IntesisBox(asyncio.Protocol):
    """Handles communication with an intesisbox device via WMP."""

    def __init__(self, ip: str, port: int = 3310, loop=None):
        """Set up base state."""
        self._ip = ip
        self._port = port
        self._mac = None
        self._device: dict[str, str] = {}
        self._connectionStatus = API_DISCONNECTED
        self._transport: asyncio.BaseTransport | None = None
        self._updateCallbacks: list[Callable[[], None]] = []
        self._errorCallbacks: list[Callable[[str], None]] = []
        self._errorMessage: str | None = None
        self._controllerType: str | None = None
        self._model: str | None = None
        self._firmversion: str | None = None
        self._rssi: str | None = None
        self._eventLoop = loop

        # Receive buffer. TCP is a byte stream, so a single data_received() may
        # carry a partial line, several lines, or both.
        self._buffer = b""

        # Set once the device has answered ID on the current connection.
        self._connected = asyncio.Event()

        # Owned tasks by name, cancelled and replaced on every (re)connect.
        self._tasks: dict[str, asyncio.Task] = {}
        self._stopped = False

        # Reconnect backoff, held on the instance so it survives the reconnect
        # task being cancelled and restarted by connection_lost.
        self._reconnect_delay = RECONNECT_MIN_DELAY

        # Limits
        self._operation_list: list[str] = []
        self._fan_speed_list: list[str] = []
        self._vertical_vane_list: list[str] = []
        self._horizontal_vane_list: list[str] = []
        self._setpoint_minimum: float | None = None
        self._setpoint_maximum: float | None = None
        # HA can poll between a mode report and its limits reply. Keep the
        # last published values together until the new limits are available.
        self._mode_and_setpoint_limits: tuple[
            str | None, float | None, float | None
        ] = (None, None, None)
        self._limits_requested_mode: str | None = None
        self._limits_response_timer: asyncio.TimerHandle | None = None

    # ------------------------------------------------------------------
    # Task ownership
    # ------------------------------------------------------------------

    def _start_task(self, name: str, coro) -> None:
        """Start a named task, cancelling any previous instance first.

        Without this, a reconnect that lands inside a poller's sleep leaves the
        old task alive alongside the new one and the traffic doubles each time.
        """
        self._cancel_task(name)
        self._tasks[name] = ensure_background_task(coro, self._eventLoop)

    def _cancel_task(self, name: str) -> None:
        """Cancel a named task if it is running."""
        task = self._tasks.pop(name, None)
        if task and not task.done():
            task.cancel()

    def _cancel_all_tasks(self) -> None:
        """Cancel every owned task."""
        for name in list(self._tasks):
            self._cancel_task(name)

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------

    def connection_made(self, transport: asyncio.BaseTransport):
        """Asyncio callback for a successful connection."""
        self._cancel_limits_refresh()
        _LOGGER.debug("Connected to IntesisBox %s:%s", self._ip, self._port)
        self._transport = transport  # type: ignore[assignment]
        self._buffer = b""
        self._connectionStatus = API_CONNECTING
        self._connected.clear()
        self._start_task("init", self.query_initial_state())

    def _become_connected(self) -> None:
        """Mark the device connected and start the periodic tasks."""
        self._connectionStatus = API_AUTHENTICATED
        self._reconnect_delay = RECONNECT_MIN_DELAY
        self._connected.set()
        _LOGGER.debug("IntesisBox %s connected", self._ip)
        # Availability just changed; tell the entities rather than leaving
        # them to notice on the next status push.
        self._send_update_callback()
        # Only ever one of each, however many times we reconnect.
        self._start_task("keepalive", self.keep_alive())
        self._start_task("poll_status", self.poll_status())
        self._start_task("poll_ambtemp", self.poll_ambtemp())

    def connection_lost(self, exc):
        """Asyncio callback for a lost TCP connection."""
        self._cancel_limits_refresh()
        if exc:
            _LOGGER.warning("Connection to IntesisBox %s lost: %r", self._ip, exc)
        else:
            _LOGGER.info("IntesisBox %s closed the connection", self._ip)

        # A drop before the handshake completed is a failed attempt: grow the
        # backoff here, because cancelling the reconnect task below would
        # otherwise reset it to the minimum on every accept-then-drop cycle.
        # A deliberate stop is neither a success nor a failure.
        if self._stopped:
            pass
        elif self._connectionStatus == API_AUTHENTICATED:
            self._reconnect_delay = RECONNECT_MIN_DELAY
        else:
            self._reconnect_delay = min(self._reconnect_delay * 2, RECONNECT_MAX_DELAY)

        self._connectionStatus = API_DISCONNECTED
        self._transport = None
        self._connected.clear()
        self._cancel_all_tasks()
        self._send_update_callback()

        if not self._stopped:
            self._schedule_reconnect()

    def _schedule_reconnect(self) -> None:
        """Start the reconnect loop if it is not already running."""
        task = self._tasks.get("reconnect")
        if task and not task.done():
            return
        self._tasks["reconnect"] = ensure_background_task(
            self._reconnect_loop(), self._eventLoop
        )

    async def _reconnect_loop(self) -> None:
        """Reconnect with exponential backoff until the device answers.

        The backoff lives on the instance rather than in a local: closing a
        half-open transport below fires connection_lost, which cancels and
        restarts this task, and a local delay would restart at the minimum.
        """
        while not self._stopped and not self.is_connected:
            await asyncio.sleep(self._reconnect_delay)
            if self._stopped or self.is_connected:
                return
            try:
                await self._open_connection()
            except (OSError, TimeoutError) as exc:
                _LOGGER.debug("Reconnect to %s failed: %r", self._ip, exc)
                self._reconnect_delay = min(
                    self._reconnect_delay * 2, RECONNECT_MAX_DELAY
                )
                continue
            # A socket that opens but never answers ID is not a usable device.
            try:
                async with asyncio.timeout(CONNECT_TIMEOUT):
                    await self._connected.wait()
            except TimeoutError:
                _LOGGER.debug("IntesisBox %s connected but did not answer", self._ip)
                # connection_lost grows the backoff for this failed attempt.
                self._close_transport()
                continue
            _LOGGER.info("Reconnected to IntesisBox %s", self._ip)
            return

    async def _open_connection(self) -> None:
        """Open the TCP connection. Raises OSError or TimeoutError on failure."""
        if not self._ip or not self._port:
            raise OSError("Missing IP address or port")
        self._connectionStatus = API_CONNECTING
        _LOGGER.debug("Opening connection to IntesisBox %s:%s", self._ip, self._port)
        try:
            # A host that drops SYNs rather than refusing can hold a connect
            # for minutes; bound it the same way as the handshake.
            async with asyncio.timeout(CONNECT_TIMEOUT):
                await self._eventLoop.create_connection(
                    lambda: self, self._ip, self._port
                )
        except (OSError, TimeoutError):
            # Reset the status, otherwise every later attempt sees CONNECTING
            # and refuses to try again.
            self._connectionStatus = API_DISCONNECTED
            raise

    def _attempt_in_progress(self) -> bool:
        """Whether a socket is open or another connect or reconnect task is live."""
        if self._transport is not None:
            return True
        current = asyncio.current_task()
        for name in ("connect", "reconnect"):
            task = self._tasks.get(name)
            if task is not None and not task.done() and task is not current:
                return True
        return False

    async def async_connect(self, timeout: float = 30) -> bool:
        """Connect and wait until the device has answered ID.

        Returns True once connected, False if the device could not be reached
        or did not identify itself within the timeout. Either failure leaves
        the reconnect loop running. If an attempt is already under way this
        joins it rather than opening a second socket.
        """
        self._stopped = False
        if self.is_connected:
            return True
        if not self._attempt_in_progress():
            try:
                await self._open_connection()
            except (OSError, TimeoutError) as exc:
                _LOGGER.debug("Connection to %s failed: %r", self._ip, exc)
                self._schedule_reconnect()
                return False
        try:
            async with asyncio.timeout(timeout):
                await self._connected.wait()
        except TimeoutError:
            _LOGGER.debug("IntesisBox %s did not answer ID", self._ip)
            self._close_transport()
            self._schedule_reconnect()
            return False
        return True

    def connect(self):
        """Connect to the device, from any thread. A no-op while connected."""
        if self.is_connected:
            return
        self._eventLoop.call_soon_threadsafe(self._ensure_connecting)

    def _ensure_connecting(self) -> None:
        """Start a connection attempt unless one is already under way.

        Runs on the event loop, so its ordering against stop() is fixed.
        """
        self._stopped = False
        if self.is_connected or self._attempt_in_progress():
            return
        self._start_task("connect", self.async_connect())

    def _close_transport(self) -> None:
        """Close the transport if there is one."""
        if self._transport is not None and not self._transport.is_closing():
            self._transport.close()

    def stop(self):
        """Shut down connectivity with the device and cancel all tasks."""
        self._cancel_limits_refresh()
        self._stopped = True
        self._connectionStatus = API_DISCONNECTED
        self._connected.clear()
        self._cancel_all_tasks()
        self._close_transport()
        self._transport = None

    # ------------------------------------------------------------------
    # Outbound commands
    # ------------------------------------------------------------------

    async def keep_alive(self):
        """Send PING periodically to reset the device's watchdog timer."""
        while True:
            await asyncio.sleep(KEEPALIVE_INTERVAL)
            _LOGGER.debug("Sending keepalive")
            self._write("PING")

    async def poll_status(self):
        """Periodically request a full status refresh."""
        while True:
            self._write("GET,1:*")
            await asyncio.sleep(STATUS_POLL_INTERVAL)

    async def poll_ambtemp(self):
        """Periodically refresh the ambient temperature."""
        while True:
            await asyncio.sleep(AMBTEMP_POLL_INTERVAL)
            self._write(f"GET,1:{FUNCTION_AMBTEMP}")

    async def query_initial_state(self):
        """Fetch configuration from the device upon connection."""
        cmds = [
            "ID",
            "LIMITS:SETPTEMP",
            "LIMITS:FANSP",
            "LIMITS:MODE",
            "LIMITS:VANEUD",
            "LIMITS:VANELR",
        ]
        for cmd in cmds:
            self._write(cmd)
            await asyncio.sleep(1)

    def _write(self, cmd):
        transport = self._transport
        if transport is None or transport.is_closing():
            _LOGGER.debug("Dropping %r, transport is gone", cmd)
            return
        transport.write(f"{cmd}\r".encode("ascii"))
        _LOGGER.debug("Data sent: %r", cmd)

    async def _writeasync(self, cmd):
        """Async write to slow down commands and await response from units."""
        self._write(cmd)
        await asyncio.sleep(1)

    def data_received(self, data: bytes):
        """Asyncio callback when data is received on the socket.

        TCP is a byte stream: a chunk may end mid-line, so the tail is kept
        back until the rest of the line arrives.
        """
        self._buffer += data
        # Per the spec, a line ends with \r, \n or \r\n.
        self._buffer = self._buffer.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        *lines, self._buffer = self._buffer.split(b"\n")
        if len(self._buffer) > MAX_LINE_LENGTH:
            _LOGGER.warning(
                "Discarding %d bytes with no line ending", len(self._buffer)
            )
            self._buffer = b""

        statusChanged = False
        for raw in lines:
            if not raw.strip():
                continue
            try:
                line = raw.decode("ascii").strip()
            except UnicodeDecodeError:
                _LOGGER.warning("Discarding non-ASCII data: %r", raw)
                continue
            try:
                statusChanged |= self._process_line(line)
            except Exception:
                # One bad line must not take the connection down with it:
                # an exception here closes the transport.
                _LOGGER.exception("Failed to process line: %r", line)

        if statusChanged:
            self._send_update_callback()

    def _process_line(self, line: str) -> bool:
        """Handle one complete line. Returns True if the device state changed."""
        _LOGGER.debug("Data received: %r", line)
        cmdList = line.split(":", 1)
        if len(cmdList) < 2:
            return False
        cmd, args = cmdList
        if cmd == "ID":
            if self._parse_id_received(args):
                self._become_connected()
            return False
        if cmd == "CHN,1":
            return self._parse_change_received(args)
        if cmd == "LIMITS":
            return self._parse_limits_received(args)
        return False

    def _parse_id_received(self, args) -> bool:
        """Parse the ID reply. Returns True if it carried an identity.

        Gen 1: Model,MAC,IP,Protocol,Version,RSSI[,Name,Security,Generation]
        V6:    Model,MAC,IP,Version,RSSI,GwName,SecurityLevel,Generation
        The Protocol field is absent on V6, shifting every later field left.
        """
        info = [field.strip() for field in args.split(",")]
        if len(info) < 6:
            _LOGGER.warning("Unexpected ID reply: %r", args)
            return False

        # V6 omits Protocol; gen 1 always reports it as a non-numeric token
        # ("ASCII") in position 3.
        is_v6 = len(info) >= 8 and info[3].upper() != "ASCII"
        offset = 3 if is_v6 else 4

        self._model = info[0]
        self._mac = info[1]
        self._firmversion = info[offset]
        self._rssi = info[offset + 1]
        self._controllerType = "V6" if is_v6 else "V1"

        _LOGGER.debug(
            "Updated info: model=%s mac=%s version=%s rssi=%s type=%s",
            self._model,
            self._mac,
            self._firmversion,
            self._rssi,
            self._controllerType,
        )
        return True

    def _parse_change_received(self, args) -> bool:
        """Parse a CHN status change. Returns True if state was updated."""
        parts = args.split(",", 1)
        if len(parts) != 2:
            _LOGGER.warning("Malformed change message: %r", args)
            return False
        function, value = parts[0].strip(), parts[1].strip()
        if value in NULL_VALUES:
            value = None
        previous_value = self._device.get(function)
        self._device[function] = value

        _LOGGER.debug(f"Updated state: {self._device!r}")

        # Limits can depend on the mode, and devices do not always push them.
        # The first mode report is covered by query_initial_state().
        if (
            function == FUNCTION_MODE
            and previous_value is not None
            and value in MODES
            and value != previous_value
            and self.is_connected
        ):
            _LOGGER.debug(
                "Mode changed from %s to %s, refreshing setpoint limits",
                previous_value,
                value,
            )
            # Serialize requests so a reply to an earlier mode cannot publish
            # a newer mode with that earlier mode's limits.
            if self._limits_response_timer is None:
                self._request_setpoint_limits()
        return True

    def _request_setpoint_limits(self):
        """Request limits now and hold publication until the reply or timeout."""
        self._limits_requested_mode = self.mode
        self._limits_response_timer = asyncio.get_running_loop().call_later(
            LIMITS_RESPONSE_TIMEOUT, self._limits_response_timed_out
        )
        self._write(f"LIMITS:{FUNCTION_SETPOINT}")

    def _cancel_limits_refresh(self):
        """Cancel a pending reply timeout, including on disconnect or shutdown."""
        if self._limits_response_timer is not None:
            self._limits_response_timer.cancel()
            self._limits_response_timer = None
        self._limits_requested_mode = None

    def _limits_response_timed_out(self):
        """Publish the mode with cached limits if the device fails to reply."""
        self._cancel_limits_refresh()
        _LOGGER.warning(
            "No setpoint limits reply; publishing mode %s with cached limits",
            self.mode,
        )
        self._send_update_callback()

    def _parse_limits_received(self, args) -> bool:
        """Parse a LIMITS reply. Returns True if a known limit was updated."""
        split_args = args.split(",", 1)
        if len(split_args) != 2:
            _LOGGER.warning("Malformed limits message: %r", args)
            return False

        function = split_args[0].strip()
        values = [v.strip() for v in split_args[1].strip().strip("[]").split(",")]

        if function == FUNCTION_SETPOINT and len(values) == 2:
            try:
                minimum, maximum = (int(value) / 10 for value in values)
            except ValueError:
                _LOGGER.warning("Non-numeric setpoint limits: %r", values)
                return False
            if minimum > maximum:
                _LOGGER.warning("Reversed setpoint limits: %r", values)
                return False
            if self._limits_response_timer is not None:
                requested_mode = self._limits_requested_mode
                self._cancel_limits_refresh()
                if requested_mode != self.mode and self.mode in MODES:
                    # The mode changed again while this query was in flight.
                    # Discard its reply and fetch limits for the current mode.
                    self._request_setpoint_limits()
                    return False
            self._setpoint_minimum = minimum
            self._setpoint_maximum = maximum
        elif function == FUNCTION_FANSP:
            self._fan_speed_list = values
        elif function == FUNCTION_MODE:
            self._operation_list = values
        elif function == FUNCTION_VANEUD:
            self._vertical_vane_list = values
        elif function == FUNCTION_VANELR:
            self._horizontal_vane_list = values
        else:
            return False

        _LOGGER.debug(
            "Updated limits: setpoint=%s-%s fan=%s mode=%s vaneud=%s vanelr=%s",
            self._setpoint_minimum,
            self._setpoint_maximum,
            self._fan_speed_list,
            self._operation_list,
            self._vertical_vane_list,
            self._horizontal_vane_list,
        )
        return True

    def set_temperature(self, setpoint):
        """Public method for setting the temperature."""
        set_temp = round(setpoint * 10)
        self._set_value(FUNCTION_SETPOINT, set_temp)

    def set_fan_speed(self, fan_speed):
        """Public method to set the fan speed."""
        self._set_value(FUNCTION_FANSP, fan_speed)

    def set_vertical_vane(self, vane: str):
        """Public method to set the vertical vane."""
        self._set_value(FUNCTION_VANEUD, vane)

    def set_horizontal_vane(self, vane: str):
        """Public method to set the horizontal vane."""
        self._set_value(FUNCTION_VANELR, vane)

    def _set_value(self, uid: str, value: str | int) -> None:
        """Change a setting on the thermostat."""
        try:
            asyncio.run(self._writeasync(f"SET,1:{uid},{value}"))
        except Exception as e:
            _LOGGER.error("%s Exception. %s / %s", type(e), e.args, e)

    def set_mode(self, mode):
        """Send mode and confirm change before turning on."""
        """Some units return responses out of order"""
        _LOGGER.debug(f"Setting MODE to {mode}.")
        if mode in MODES:
            self._set_value(FUNCTION_MODE, mode)
        if not self.is_on:
            """Check to ensure in correct mode before turning on"""
            retry = 30
            while self.mode != mode and retry > 0:
                _LOGGER.debug(
                    f"Waiting for MODE to return {mode}, currently {str(self.mode)}"
                )
                _LOGGER.debug(f"Retry attempt = {retry}")
                asyncio.run(self._writeasync("GET,1:MODE"))
                retry -= 1
            else:
                if retry != 0:
                    _LOGGER.debug(
                        f"MODE confirmed now {str(self.mode)}, proceed to Power On"
                    )
                    self.set_power_on()
                else:
                    _LOGGER.error("Cannot set Intesisbox mode giving up...")

    def set_mode_dry(self):
        """Public method to set device to dry asynchronously."""
        self._set_value(FUNCTION_MODE, MODE_DRY)

    def set_power_off(self):
        """Public method to turn off the device asynchronously."""
        self._set_value(FUNCTION_ONOFF, POWER_OFF)

    def set_power_on(self):
        """Public method to turn on the device asynchronously."""
        self._set_value(FUNCTION_ONOFF, POWER_ON)

    @property
    def operation_list(self) -> list[str]:
        """Supported modes."""
        return self._operation_list

    @property
    def vane_horizontal_list(self) -> list[str]:
        """Supported Horizontal Vane settings."""
        return self._horizontal_vane_list

    @property
    def vane_vertical_list(self) -> list[str]:
        """Supported Vertical Vane settings."""
        return self._vertical_vane_list

    @property
    def mode(self) -> str | None:
        """Current mode."""
        return self._device.get(FUNCTION_MODE)

    @property
    def fan_speed(self) -> str | None:
        """Current fan speed."""
        return self._device.get(FUNCTION_FANSP)

    @property
    def fan_speed_list(self) -> list[str]:
        """Supported fan speeds."""
        return self._fan_speed_list

    @property
    def device_mac_address(self) -> str | None:
        """MAC address of the IntesisBox."""
        return self._mac

    @property
    def device_model(self) -> str | None:
        """Model of the IntesisBox."""
        return self._model

    @property
    def firmware_version(self) -> str | None:
        """Firmware versioon of the IntesisBox."""
        return self._firmversion

    @property
    def is_on(self) -> bool:
        """Return true if the controlled device is turned on."""
        return self._device.get(FUNCTION_ONOFF) == POWER_ON

    @property
    def has_swing_control(self) -> bool:
        """Return true if the device supports swing modes."""
        return len(self._horizontal_vane_list) > 1 or len(self._vertical_vane_list) > 1

    @property
    def setpoint(self) -> float | None:
        """Public method returns the target temperature."""
        setpoint = self._device.get(FUNCTION_SETPOINT)
        return (int(setpoint) / 10) if setpoint else None

    @property
    def ambient_temperature(self) -> float | None:
        """Public method returns the current temperature."""
        temperature = self._device.get(FUNCTION_AMBTEMP)
        return (int(temperature) / 10) if temperature else None

    @property
    def max_setpoint(self) -> float | None:
        """Maximum allowed target temperature."""
        return self._setpoint_maximum

    @property
    def mode_and_setpoint_limits(
        self,
    ) -> tuple[str | None, float | None, float | None]:
        """Published mode and limits, held together while a refresh is pending."""
        return self._mode_and_setpoint_limits

    @property
    def min_setpoint(self) -> float | None:
        """Minimum allowed target temperature."""
        return self._setpoint_minimum

    @property
    def rssi(self) -> str | None:
        """Wireless signal strength of the IntesisBox, as the device reports it."""
        return self._rssi

    @property
    def vertical_swing(self) -> str | None:
        """Current vertical vane setting."""
        return self._device.get(FUNCTION_VANEUD)

    @property
    def horizontal_swing(self) -> str | None:
        """Current horizontal vane setting."""
        return self._device.get(FUNCTION_VANELR)

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------

    def diagnostics(self) -> dict[str, Any]:
        """Return a snapshot for a bug report: identity, capabilities, state.

        Everything here has had to be extracted by hand from debug logs while
        diagnosing earlier issues. Identifying fields are redacted by the
        diagnostics platform before download.
        """
        return {
            "model": self._model,
            "firmware": self._firmversion,
            "mac": self._mac,
            "controller_type": self._controllerType,
            "rssi": self._rssi,
            "connection": self._connectionStatus,
            "limits": {
                "setpoint": [self._setpoint_minimum, self._setpoint_maximum],
                "fan_speeds": list(self._fan_speed_list),
                "modes": list(self._operation_list),
                "vane_vertical": list(self._vertical_vane_list),
                "vane_horizontal": list(self._horizontal_vane_list),
            },
            "state": dict(self._device),
        }

    def _send_update_callback(self):
        """Notify all listeners that state of the thermostat has changed."""
        if self._limits_response_timer is not None:
            # Coalesce interleaved status reports with the limits reply.
            return
        self._mode_and_setpoint_limits = (
            self.mode,
            self._setpoint_minimum,
            self._setpoint_maximum,
        )
        if not self._updateCallbacks:
            _LOGGER.debug("Update callback has not been set by client.")

        for callback in self._updateCallbacks:
            callback()

    def _send_error_callback(self, message: str):
        """Notify all listeners that an error has occurred."""
        self._errorMessage = message

        if self._errorCallbacks == []:
            _LOGGER.debug("Error callback has not been set by client.")

        for callback in self._errorCallbacks:
            callback(message)

    @property
    def is_connected(self) -> bool:
        """Returns true if the TCP connection is established."""
        return self._connectionStatus == API_AUTHENTICATED

    @property
    def error_message(self) -> str | None:
        """Returns the last error message, or None if there were no errors."""
        return self._errorMessage

    @property
    def is_disconnected(self) -> bool:
        """Returns true when the TCP connection is disconnected and idle."""
        return self._connectionStatus == API_DISCONNECTED

    def add_update_callback(self, method):
        """Public method to add a callback subscriber."""
        self._updateCallbacks.append(method)

    def add_error_callback(self, method):
        """Public method to add a callback subscriber."""
        self._errorCallbacks.append(method)
