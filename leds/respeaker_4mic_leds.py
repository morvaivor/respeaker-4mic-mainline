#!/usr/bin/env python3
"""
ReSpeaker 4-Mic Array HAT — 12-LED APA102 ring controller for
OHF-Voice/linux-voice-assistant (Peripheral WebSocket API v1).

Features:
- Zero C-extension / hardware-library dependencies:
    * Pure-Python Linux /dev/spidev0.* APA102 driver (no apa102-pi needed)
    * Automatic BCM GPIO 5 LED power rail enable via Raspberry Pi OS `pinctrl`
    * Reuses `websockets` already installed in ~/linux-voice-assistant/.venv
- Full Home Assistant Voice PE animations + Home Assistant Light entity
  (color, brightness, idle on/off) with proper v1 `peripheral_status` handshake.
- Built-in `--test` mode to verify the 12 LEDs immediately without LVA.

Usage:
  ~/linux-voice-assistant/.venv/bin/python respeaker_4mic_leds.py --test
  ~/linux-voice-assistant/.venv/bin/python respeaker_4mic_leds.py --host 127.0.0.1 --port 6055
"""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import logging
import math
import os
import random
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from enum import Enum
from typing import List, Optional, Tuple

_LOGGER = logging.getLogger("respeaker4mic.leds")

# ---------------------------------------------------------------------------
# Hardware constants (ReSpeaker 4-Mic Array Pi HAT)
# ---------------------------------------------------------------------------
LED_COUNT = 12
DEFAULT_POWER_GPIO = 5         # BCM GPIO 5 switches VCC to the 12 APA102 LEDs
DEFAULT_SPI_SPEED_HZ = 4000000 # 4 MHz (clean signal on 40-pin header)
DEFAULT_GLOBAL_BRIGHTNESS = 12 # APA102 5-bit global brightness (0..31)

# Linux <linux/spi/spidev.h> ioctl numbers (arm32 & arm64)
SPI_IOC_WR_MODE = 0x40016B01
SPI_IOC_WR_BITS_PER_WORD = 0x40016B03
SPI_IOC_WR_MAX_SPEED_HZ = 0x40046B04

# Home Assistant Light entity registered on LVA
LIGHT_OBJECT_ID = "led_ring"
LIGHT_NAME = "LED Ring"
EFFECT_VOICE_ASSISTANT = "Voice Assistant"

VOLUME_DISPLAY_SECONDS = 2.5
VOLUME_MUTED_LED_INDEX = 6
MIC_CORNER_INDICES = (1, 4, 7, 10)
RECONNECT_DELAY_S = 3.0

RGB = Tuple[int, int, int]
BLACK: RGB = (0, 0, 0)
RED: RGB = (255, 0, 0)


def _scale(color: RGB, factor: float) -> RGB:
    f = max(0.0, min(1.0, factor))
    return (int(color[0] * f), int(color[1] * f), int(color[2] * f))


# ---------------------------------------------------------------------------
# Pure-Python APA102 SPI + GPIO 5 power control
# ---------------------------------------------------------------------------
class APA102Ring:
    """Minimal pure-Python APA102 driver over Linux /dev/spidev0.*."""

    def __init__(
        self,
        num_leds: int = LED_COUNT,
        spi_dev: Optional[str] = None,
        speed_hz: int = DEFAULT_SPI_SPEED_HZ,
        global_brightness: int = DEFAULT_GLOBAL_BRIGHTNESS,
        power_gpio: Optional[int] = DEFAULT_POWER_GPIO,
    ) -> None:
        self.num_leds = num_leds
        self.global_brightness = max(0, min(31, global_brightness))
        self.power_gpio = power_gpio
        self._fd: Optional[int] = None
        self._power_enabled = False

        if spi_dev is None:
            for candidate in ("/dev/spidev0.1", "/dev/spidev0.0"):
                if os.path.exists(candidate):
                    spi_dev = candidate
                    break
        self.spi_dev = spi_dev

        self._set_power(True)

        if self.spi_dev and os.path.exists(self.spi_dev):
            fd = os.open(self.spi_dev, os.O_RDWR)
            try:
                fcntl.ioctl(fd, SPI_IOC_WR_MODE, struct.pack("B", 0))
                fcntl.ioctl(fd, SPI_IOC_WR_BITS_PER_WORD, struct.pack("B", 8))
                fcntl.ioctl(fd, SPI_IOC_WR_MAX_SPEED_HZ, struct.pack("I", speed_hz))
            except OSError:
                os.close(fd)
                raise
            self._fd = fd
            _LOGGER.info(
                "APA102 LED ring ready (%d LEDs, %s @ %d Hz, brightness=%d/31, power_gpio=%s)",
                self.num_leds,
                self.spi_dev,
                speed_hz,
                self.global_brightness,
                self.power_gpio,
            )
        else:
            _LOGGER.warning("No /dev/spidev0.* found (enable dtparam=spi=on). LED output disabled.")

    def _set_power(self, on: bool) -> None:
        if self.power_gpio is None:
            return
        pinctrl = shutil.which("pinctrl")
        if pinctrl:
            level = "dh" if on else "dl"
            res = subprocess.run(
                [pinctrl, "set", str(self.power_gpio), "op", level],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode == 0:
                self._power_enabled = on
                if on:
                    time.sleep(0.02)
                return
            _LOGGER.warning(
                "pinctrl failed for GPIO %d (%s): %s",
                self.power_gpio,
                level,
                res.stderr.strip() or res.stdout.strip(),
            )
        else:
            _LOGGER.warning(
                "pinctrl not found; cannot toggle BCM GPIO %d for LED power rail.",
                self.power_gpio,
            )

    def show(self, pixels: List[RGB]) -> None:
        if self._fd is None:
            return
        buf = bytearray(4 + self.num_leds * 4 + 4)
        # Start frame: 4 x 0x00 (already zeroed)
        hdr = 0xE0 | self.global_brightness
        offset = 4
        for i in range(self.num_leds):
            r, g, b = pixels[i] if i < len(pixels) else BLACK
            buf[offset] = hdr
            buf[offset + 1] = max(0, min(255, b))
            buf[offset + 2] = max(0, min(255, g))
            buf[offset + 3] = max(0, min(255, r))
            offset += 4
        # End frame: 4 x 0xFF
        buf[offset : offset + 4] = b"\xff\xff\xff\xff"
        os.write(self._fd, buf)

    def clear(self) -> None:
        self.show([BLACK] * self.num_leds)

    def close(self) -> None:
        try:
            self.clear()
        except OSError:
            pass
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        if self._power_enabled:
            self._set_power(False)


# ---------------------------------------------------------------------------
# Shared LVA state & Voice PE animations
# ---------------------------------------------------------------------------
class AssistState(str, Enum):
    NOT_READY = "not_ready"
    IDLE = "idle"
    WAKE_WORD = "wake_word_detected"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "tts_speaking"
    ERROR = "error"
    MUTED = "muted"
    TIMER_TICKING = "timer_ticking"
    TIMER_RINGING = "timer_ringing"
    VOLUME_MUTED = "volume_muted"


class SharedState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.assist_state: AssistState = AssistState.NOT_READY
        self.ha_connected: bool = False
        self.muted: bool = False
        self.volume: float = 1.0
        self.volume_display_until: float = 0.0
        self.volume_muted: bool = False
        self.timer_total_seconds: int = 0
        self.timer_seconds_left: int = 0
        # Default HA Voice PE cyan-blue, idle glow off until turned on in HA
        self.light_is_on: bool = False
        self.light_brightness: float = 0.66
        self.light_red: float = 0.094
        self.light_green: float = 0.733
        self.light_blue: float = 0.949

    def update(self, **kwargs) -> None:
        with self._lock:
            for k, v in kwargs.items():
                setattr(self, k, v)

    @property
    def snapshot(self) -> dict:
        with self._lock:
            return {
                "assist_state": self.assist_state,
                "ha_connected": self.ha_connected,
                "muted": self.muted,
                "volume": self.volume,
                "volume_display_until": self.volume_display_until,
                "volume_muted": self.volume_muted,
                "timer_total_seconds": self.timer_total_seconds,
                "timer_seconds_left": self.timer_seconds_left,
                "light_is_on": self.light_is_on,
                "light_brightness": self.light_brightness,
                "light_red": self.light_red,
                "light_green": self.light_green,
                "light_blue": self.light_blue,
            }


def state_to_animation(state: AssistState, ha_connected: bool, muted: bool) -> str:
    if not ha_connected:
        return "twinkle"
    if state == AssistState.ERROR:
        return "error"
    if state == AssistState.TIMER_RINGING:
        return "timer_ring"
    if state == AssistState.WAKE_WORD:
        return "waiting"
    if state == AssistState.LISTENING:
        return "listening"
    if state == AssistState.THINKING:
        return "thinking"
    if state == AssistState.SPEAKING:
        return "replying"
    if state == AssistState.TIMER_TICKING:
        return "timer_tick"
    if muted or state == AssistState.MUTED:
        return "muted"
    if state == AssistState.VOLUME_MUTED:
        return "volume_muted"
    return "idle"


class LEDAnimator:
    def __init__(self, ring: APA102Ring, state: SharedState) -> None:
        self._ring = ring
        self._state = state
        self._anim = "twinkle"
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._step = 0
        self._error_frames = 0
        self._thread = threading.Thread(target=self._run, daemon=True, name="apa102-anim")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        self._ring.close()

    def set_animation(self, name: str) -> None:
        with self._lock:
            if self._anim != name:
                _LOGGER.debug("LED animation -> %s", name)
                self._anim = name
                self._step = 0
                self._error_frames = 0

    def _run(self) -> None:
        while not self._stop.is_set():
            snap = self._state.snapshot
            with self._lock:
                anim = self._anim
                step = self._step
                self._step += 1

            brightness = max(0.05, min(1.0, snap["light_brightness"]))
            user_color: RGB = (
                int(max(0.0, min(1.0, snap["light_red"])) * 255),
                int(max(0.0, min(1.0, snap["light_green"])) * 255),
                int(max(0.0, min(1.0, snap["light_blue"])) * 255),
            )
            pixels: List[RGB] = [BLACK] * LED_COUNT
            delay = 0.06

            # Temporary volume overlay arc (2.5 s)
            if time.monotonic() < snap["volume_display_until"]:
                lit = int(round(max(0.0, min(1.0, snap["volume"])) * LED_COUNT))
                for i in range(lit):
                    idx = (VOLUME_MUTED_LED_INDEX + i) % LED_COUNT
                    pixels[idx] = _scale(user_color, brightness)
                delay = 0.05
            elif anim == "twinkle":
                for i in range(LED_COUNT):
                    if random.random() < 0.25:
                        pixels[i] = _scale(RED, brightness * random.uniform(0.3, 1.0))
                delay = 0.12
            elif anim in ("waiting", "listening"):
                # Dual opposing cyan/user-tinted arcs spinning clockwise
                head1 = step % LED_COUNT
                head2 = (head1 + LED_COUNT // 2) % LED_COUNT
                for trail, mult in ((0, 1.0), (1, 0.45), (2, 0.15)):
                    pixels[(head1 - trail) % LED_COUNT] = _scale(user_color, brightness * mult)
                    pixels[(head2 - trail) % LED_COUNT] = _scale(user_color, brightness * mult)
                delay = 0.08 if anim == "waiting" else 0.045
            elif anim == "thinking":
                pulse = 0.2 + 0.8 * (0.5 + 0.5 * math.sin(step * 0.35))
                p1 = (step // 6) % LED_COUNT
                p2 = (p1 + LED_COUNT // 2) % LED_COUNT
                pixels[p1] = _scale((0, 200, 255), brightness * pulse)
                pixels[p2] = _scale((0, 200, 255), brightness * pulse)
                delay = 0.05
            elif anim == "replying":
                # Dual opposing arcs spinning counter-clockwise
                head1 = (-step) % LED_COUNT
                head2 = (head1 + LED_COUNT // 2) % LED_COUNT
                for trail, mult in ((0, 1.0), (1, 0.45), (2, 0.15)):
                    pixels[(head1 + trail) % LED_COUNT] = _scale((0, 210, 255), brightness * mult)
                    pixels[(head2 + trail) % LED_COUNT] = _scale((0, 210, 255), brightness * mult)
                delay = 0.06
            elif anim == "muted":
                base = _scale(user_color, brightness * 0.25) if snap["light_is_on"] else BLACK
                pixels = [base] * LED_COUNT
                for idx in MIC_CORNER_INDICES:
                    pixels[idx] = _scale(RED, brightness)
                delay = 0.15
            elif anim == "volume_muted":
                base = _scale(user_color, brightness * 0.25) if snap["light_is_on"] else BLACK
                pixels = [base] * LED_COUNT
                pixels[VOLUME_MUTED_LED_INDEX] = _scale(RED, brightness)
                delay = 0.15
            elif anim == "timer_tick":
                total = max(1, snap["timer_total_seconds"])
                left = max(0, snap["timer_seconds_left"])
                lit = max(1, int(round((left / total) * LED_COUNT)))
                for i in range(lit):
                    pixels[i] = _scale((0, 220, 140), brightness * 0.7)
                delay = 0.2
            elif anim == "timer_ring":
                pulse = 0.15 + 0.85 * (0.5 + 0.5 * math.sin(step * 0.5))
                pixels = [_scale((0, 230, 150), brightness * pulse)] * LED_COUNT
                if snap["muted"]:
                    for idx in MIC_CORNER_INDICES:
                        pixels[idx] = _scale(RED, brightness)
                delay = 0.05
            elif anim == "error":
                # 3 red pulses then return to idle/muted
                on = (step % 6) < 3
                pixels = [_scale(RED, brightness) if on else BLACK] * LED_COUNT
                self._error_frames += 1
                if self._error_frames >= 18:
                    self._state.update(assist_state=AssistState.IDLE)
                    self.set_animation(
                        state_to_animation(AssistState.IDLE, snap["ha_connected"], snap["muted"])
                    )
                delay = 0.10
            else:  # idle
                if snap["light_is_on"]:
                    pixels = [_scale(user_color, brightness)] * LED_COUNT
                else:
                    pixels = [BLACK] * LED_COUNT
                delay = 0.12

            try:
                self._ring.show(pixels)
            except OSError as exc:
                _LOGGER.error("SPI write error: %s", exc)
                time.sleep(0.5)
                continue

            self._stop.wait(delay)


# ---------------------------------------------------------------------------
# LVA Peripheral WebSocket API v1 Client
# ---------------------------------------------------------------------------
async def run_ws_client(host: str, port: int, state: SharedState, animator: LEDAnimator) -> None:
    try:
        import websockets  # type: ignore[import]
    except ImportError:
        sys.exit(
            "Missing 'websockets'. Run with LVA's venv:\n"
            "  ~/linux-voice-assistant/.venv/bin/python respeaker_4mic_leds.py"
        )

    uri = f"ws://{host}:{port}/v1"

    while True:
        try:
            _LOGGER.info("Connecting to LVA peripheral API at %s ...", uri)
            async with websockets.connect(uri) as ws:
                _LOGGER.info("Connected to LVA peripheral API")

                # Official v1 status handshake + HA Light entity registration
                await ws.send(json.dumps({"command": "peripheral_status", "data": {"status": "started"}}))
                await ws.send(
                    json.dumps(
                        {
                            "command": "register_light",
                            "data": {
                                "name": LIGHT_NAME,
                                "object_id": LIGHT_OBJECT_ID,
                                "effects": [EFFECT_VOICE_ASSISTANT],
                                "supports_rgb": True,
                                "supports_brightness": True,
                            },
                        }
                    )
                )
                await ws.send(json.dumps({"command": "peripheral_status", "data": {"status": "connected"}}))

                async for raw in ws:
                    try:
                        msg = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    handle_event(msg, state, animator)

        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pylint: disable=broad-except
            _LOGGER.warning("LVA WebSocket disconnected (%s); retrying in %.0fs...", exc, RECONNECT_DELAY_S)
            state.update(ha_connected=False, assist_state=AssistState.NOT_READY)
            animator.set_animation("twinkle")
            await asyncio.sleep(RECONNECT_DELAY_S)


def handle_event(msg: dict, state: SharedState, animator: LEDAnimator) -> None:
    event = msg.get("event", "")
    data = msg.get("data") or {}
    _LOGGER.debug("Event: %s data=%s", event, data)

    if event == "snapshot":
        ha_ok = bool(data.get("ha_connected", False))
        is_muted = bool(data.get("muted", False))
        state.update(
            muted=is_muted,
            volume=float(data.get("volume", 1.0)),
            ha_connected=ha_ok,
            assist_state=AssistState.MUTED if is_muted else (AssistState.IDLE if ha_ok else AssistState.NOT_READY),
        )
    elif event == "wake_word_detected":
        state.update(assist_state=AssistState.WAKE_WORD)
    elif event == "listening":
        state.update(assist_state=AssistState.LISTENING)
    elif event == "thinking":
        state.update(assist_state=AssistState.THINKING)
    elif event == "tts_speaking":
        state.update(assist_state=AssistState.SPEAKING)
    elif event in ("tts_finished", "idle", "timer_auto_stopped"):
        state.update(assist_state=AssistState.IDLE)
    elif event == "muted":
        is_muted = bool(data.get("muted", True))
        state.update(muted=is_muted, assist_state=AssistState.MUTED if is_muted else AssistState.IDLE)
    elif event == "pipeline_error":
        _LOGGER.warning("LVA pipeline error: %s", data.get("reason", ""))
        state.update(assist_state=AssistState.ERROR)
    elif event == "disconnected":
        state.update(ha_connected=False, assist_state=AssistState.NOT_READY)
    elif event == "zeroconf":
        if data.get("status") == "connected":
            state.update(ha_connected=True, assist_state=AssistState.IDLE)
    elif event == "lva_status":
        status = data.get("status")
        if status == "connected":
            state.update(ha_connected=True, assist_state=AssistState.IDLE)
        elif status == "disconnected":
            state.update(ha_connected=False, assist_state=AssistState.NOT_READY)
    elif event == "timer_ticking":
        state.update(
            assist_state=AssistState.TIMER_TICKING,
            timer_total_seconds=int(data.get("total_seconds", 0)),
            timer_seconds_left=int(data.get("seconds_left", 0)),
        )
    elif event == "timer_updated":
        left = int(data.get("seconds_left", 0))
        state.update(
            timer_total_seconds=int(data.get("total_seconds", 0)),
            timer_seconds_left=left,
            assist_state=AssistState.IDLE if left == 0 else AssistState.TIMER_TICKING,
        )
    elif event == "timer_ringing":
        state.update(
            assist_state=AssistState.TIMER_RINGING,
            timer_total_seconds=int(data.get("total_seconds", 0)),
            timer_seconds_left=int(data.get("seconds_left", 0)),
        )
    elif event == "volume_changed":
        state.update(
            volume=float(data.get("volume", 1.0)),
            volume_display_until=time.monotonic() + VOLUME_DISPLAY_SECONDS,
        )
    elif event == "volume_muted":
        vm = bool(data.get("muted", True))
        state.update(volume_muted=vm)
        if vm:
            state.update(assist_state=AssistState.VOLUME_MUTED)
        elif state.snapshot["assist_state"] == AssistState.VOLUME_MUTED:
            state.update(assist_state=AssistState.IDLE)
    elif event == "light_command":
        if data.get("object_id") != LIGHT_OBJECT_ID:
            return
        state.update(
            light_is_on=bool(data.get("state", False)),
            light_brightness=float(data.get("brightness", 0.66)),
            light_red=float(data.get("red", 0.094)),
            light_green=float(data.get("green", 0.733)),
            light_blue=float(data.get("blue", 0.949)),
        )

    snap = state.snapshot
    animator.set_animation(state_to_animation(snap["assist_state"], snap["ha_connected"], snap["muted"]))


def run_led_test(ring: APA102Ring) -> None:
    """Quick standalone hardware test of the 12 APA102 LEDs (no LVA required)."""
    print("Testing APA102 LED ring: Red -> Green -> Blue -> Cyan chase -> Off...")
    try:
        for color in ((255, 0, 0), (0, 255, 0), (0, 0, 255)):
            ring.show([color] * LED_COUNT)
            time.sleep(0.5)
        for step in range(LED_COUNT * 2):
            pix = [BLACK] * LED_COUNT
            pix[step % LED_COUNT] = (24, 187, 242)
            pix[(step - 1) % LED_COUNT] = (8, 60, 80)
            ring.show(pix)
            time.sleep(0.06)
    finally:
        ring.close()
    print("LED test complete.")


def main() -> int:
    parser = argparse.ArgumentParser(description="ReSpeaker 4-Mic HAT APA102 LED controller for LVA")
    parser.add_argument("--host", default="127.0.0.1", help="LVA peripheral API host (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=6055, help="LVA peripheral API port (default: 6055)")
    parser.add_argument("--spi-dev", default=None, help="SPI device path (default: auto /dev/spidev0.1 or 0.0)")
    parser.add_argument("--brightness", type=int, default=DEFAULT_GLOBAL_BRIGHTNESS, help="APA102 global brightness 0..31 (default: 12)")
    parser.add_argument("--power-gpio", type=int, default=DEFAULT_POWER_GPIO, help="BCM GPIO enabling LED power rail (default: 5)")
    parser.add_argument("--no-power-gpio", action="store_true", help="Do not toggle a GPIO for LED power")
    parser.add_argument("--test", action="store_true", help="Run a 3-second standalone LED hardware test and exit")
    parser.add_argument("--debug", action="store_true", help="Enable debug logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.debug else logging.INFO,
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )

    ring = APA102Ring(
        spi_dev=args.spi_dev,
        global_brightness=args.brightness,
        power_gpio=None if args.no_power_gpio else args.power_gpio,
    )

    if args.test:
        run_led_test(ring)
        return 0

    state = SharedState()
    animator = LEDAnimator(ring, state)
    animator.start()

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    task = loop.create_task(run_ws_client(args.host, args.port, state, animator))

    def _stop_handler(signum, _frame) -> None:
        _LOGGER.info("Signal %d received, shutting down LED ring...", signum)
        loop.call_soon_threadsafe(task.cancel)

    signal.signal(signal.SIGINT, _stop_handler)
    signal.signal(signal.SIGTERM, _stop_handler)

    try:
        loop.run_until_complete(task)
    except asyncio.CancelledError:
        pass
    finally:
        animator.stop()
        loop.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
