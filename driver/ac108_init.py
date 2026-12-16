#!/usr/bin/env python3
"""
Userspace I2C driver & controller for the X-Powers AC108 codec on the
ReSpeaker 4-Mic Array Pi HAT (no out-of-tree Linux kernel module required).

Works alongside the mainline simple-audio-card + spdif-dir/dmic-codec Device
Tree overlay (seeed-4mic-i2s). The AC108 operates as I2S Master using its
onboard 24 MHz crystal (PLL -> 24.576 MHz), streaming 2-channel 32-bit
standard Philips I2S at a fixed sample rate (48000 Hz or 16000 Hz).

All 4 MEMS microphones can be used simultaneously via the AC108's internal
hardware digital mixer (ADC1_DMIX_SRC / ADC2_DMIX_SRC).

Register definitions and bitfields are derived directly from
HinTak/seeed-voicecard (ac108.c / ac108.h).
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import os
import sys
import time
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# AC108 I2C & Register Map (seeed-voicecard ac108.h)
# ---------------------------------------------------------------------------
DEFAULT_I2C_BUS = 1
DEFAULT_I2C_ADDR = 0x3B

REG_CHIP_RST = 0x00
CHIP_RST_VAL = 0x12

# Power Control
REG_PWR_CTRL6 = 0x06
REG_PWR_CTRL7 = 0x07
REG_PWR_CTRL9 = 0x09

# PLL Control
REG_PLL_CTRL1 = 0x10
REG_PLL_CTRL2 = 0x11
REG_PLL_CTRL3 = 0x12
REG_PLL_CTRL4 = 0x13
REG_PLL_CTRL5 = 0x14
REG_PLL_LOCK_CTRL = 0x18

# System Clock Control
REG_SYSCLK_CTRL = 0x20
REG_MOD_CLK_EN = 0x21
REG_MOD_RST_CTRL = 0x22

# I2S Common & TX1 Control
REG_I2S_CTRL = 0x30
REG_I2S_BCLK_CTRL = 0x31
REG_I2S_LRCK_CTRL1 = 0x32
REG_I2S_LRCK_CTRL2 = 0x33
REG_I2S_FMT_CTRL1 = 0x34
REG_I2S_FMT_CTRL2 = 0x35
REG_I2S_FMT_CTRL3 = 0x36
REG_I2S_TX1_CTRL1 = 0x38
REG_I2S_TX1_CTRL2 = 0x39
REG_I2S_TX1_CTRL3 = 0x3A
REG_I2S_TX1_CHMP_CTRL1 = 0x3C
REG_I2S_TX1_CHMP_CTRL2 = 0x3D
REG_I2S_TX1_CHMP_CTRL3 = 0x3E
REG_I2S_TX1_CHMP_CTRL4 = 0x3F

# ADC Digital Control
REG_ADC_SPRC = 0x60
REG_ADC_DIG_EN = 0x61
REG_DMIC_EN = 0x62
REG_HPF_EN = 0x66

# ADC Digital Channel Volume (0x00=-119.25dB .. 0xA0=+0.75dB .. 0xFF=+72dB, 0.75dB/step)
REG_ADC1_DVOL_CTRL = 0x70
REG_ADC2_DVOL_CTRL = 0x71
REG_ADC3_DVOL_CTRL = 0x72
REG_ADC4_DVOL_CTRL = 0x73

# ADC Digital Mixer Source & -6 dB Gain Control
# Bits [3:0]: source enable (bit0=ADC1 .. bit3=ADC4)
# Bits [7:4]: -6 dB gain attenuation (bit4=ADC1 .. bit7=ADC4)
REG_ADC1_DMIX_SRC = 0x76
REG_ADC2_DMIX_SRC = 0x77
REG_ADC3_DMIX_SRC = 0x78
REG_ADC4_DMIX_SRC = 0x79

# Analog PGA Control (bits [5:1] = 0..31 dB, 1 dB/step)
REG_ANA_PGA1_CTRL = 0x90
REG_ANA_PGA2_CTRL = 0x91
REG_ANA_PGA3_CTRL = 0x92
REG_ANA_PGA4_CTRL = 0x93

# Analog ADC Control
REG_ANA_ADC1_CTRL1 = 0xA0
REG_ANA_ADC2_CTRL1 = 0xA7
REG_ANA_ADC3_CTRL1 = 0xAE
REG_ANA_ADC4_CTRL1 = 0xB5
REG_ANA_ADC4_CTRL6 = 0xBA
REG_ANA_ADC4_CTRL7 = 0xBB

# Supported fixed rates derived cleanly from 24.576 MHz PLL (2 ch x 32-bit = 64 BCLK/frame)
# Rate -> (ADC_FS_I2S1 reg value, BCLKDIV index in ac108_bclkdivs)
# ac108_bclkdivs = [0, 1, 2, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128, 176, 192]
RATE_CONFIG: Dict[int, Tuple[int, int]] = {
    48000: (8, 5),   # BCLK = 3.072 MHz -> 24.576 MHz / 8  (index 5)
    32000: (6, 6),   # BCLK = 2.048 MHz -> 24.576 MHz / 12 (index 6)
    24000: (5, 7),   # BCLK = 1.536 MHz -> 24.576 MHz / 16 (index 7)
    16000: (3, 8),   # BCLK = 1.024 MHz -> 24.576 MHz / 24 (index 8)
    8000:  (0, 10),  # BCLK = 0.512 MHz -> 24.576 MHz / 48 (index 10)
}

BCLKDIV_TABLE = [0, 1, 2, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128, 176, 192]
RATE_BY_REG = {v[0]: k for k, v in RATE_CONFIG.items()}


# ---------------------------------------------------------------------------
# Minimal zero-dependency Linux I2C backend (I2C_RDWR ioctl)
# ---------------------------------------------------------------------------
I2C_RDWR = 0x0707
I2C_M_RD = 0x0001


class _I2cMsg(ctypes.Structure):
    _fields_ = [
        ("addr", ctypes.c_uint16),
        ("flags", ctypes.c_uint16),
        ("len", ctypes.c_uint16),
        ("buf", ctypes.POINTER(ctypes.c_uint8)),
    ]


class _I2cRdwrIoctlData(ctypes.Structure):
    _fields_ = [
        ("msgs", ctypes.POINTER(_I2cMsg)),
        ("nmsgs", ctypes.c_uint32),
    ]


class I2CDevice:
    """Direct /dev/i2c-N register access via Linux I2C_RDWR ioctl."""

    def __init__(self, bus: int, addr: int) -> None:
        self.bus = bus
        self.addr = addr
        self.dev_path = f"/dev/i2c-{bus}"
        self._fd: Optional[int] = None

    def __enter__(self) -> "I2CDevice":
        if not os.path.exists(self.dev_path):
            raise FileNotFoundError(
                f"{self.dev_path} not found. Enable I2C (dtparam=i2c_arm=on & modprobe i2c-dev)."
            )
        self._fd = os.open(self.dev_path, os.O_RDWR)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        if self._fd is not None:
            os.close(self._fd)
            self._fd = None

    def read_reg(self, reg: int, retries: int = 3) -> int:
        assert self._fd is not None
        last_err: Optional[OSError] = None
        for attempt in range(retries):
            try:
                tx_buf = (ctypes.c_uint8 * 1)(reg & 0xFF)
                rx_buf = (ctypes.c_uint8 * 1)(0)
                msgs = (_I2cMsg * 2)(
                    _I2cMsg(addr=self.addr, flags=0, len=1, buf=tx_buf),
                    _I2cMsg(addr=self.addr, flags=I2C_M_RD, len=1, buf=rx_buf),
                )
                data = _I2cRdwrIoctlData(msgs=msgs, nmsgs=2)
                fcntl.ioctl(self._fd, I2C_RDWR, data)
                return int(rx_buf[0])
            except OSError as exc:
                last_err = exc
                if attempt + 1 < retries:
                    time.sleep(0.005)
        raise OSError(
            last_err.errno if last_err else errno.EIO,
            f"read reg 0x{reg:02x} failed: {last_err}",
        )

    def write_reg(self, reg: int, val: int, retries: int = 3, ignore_nack: bool = False) -> None:
        assert self._fd is not None
        last_err: Optional[OSError] = None
        for attempt in range(retries):
            try:
                tx_buf = (ctypes.c_uint8 * 2)(reg & 0xFF, val & 0xFF)
                msgs = (_I2cMsg * 1)(
                    _I2cMsg(addr=self.addr, flags=0, len=2, buf=tx_buf),
                )
                data = _I2cRdwrIoctlData(msgs=msgs, nmsgs=1)
                fcntl.ioctl(self._fd, I2C_RDWR, data)
                return
            except OSError as exc:
                if ignore_nack and exc.errno == errno.EREMOTEIO:
                    return
                last_err = exc
                if attempt + 1 < retries:
                    time.sleep(0.005)
        raise OSError(
            last_err.errno if last_err else errno.EIO,
            f"write reg 0x{reg:02x}=0x{val:02x} failed: {last_err}",
        )

    def update_bits(self, reg: int, mask: int, val: int) -> int:
        cur = self.read_reg(reg)
        nxt = (cur & (~mask & 0xFF)) | (val & mask)
        if nxt != cur:
            self.write_reg(reg, nxt)
        return nxt


# ---------------------------------------------------------------------------
# AC108 Hardware Configuration
# ---------------------------------------------------------------------------
def configure_mixer(dev: I2CDevice, mix_mode: str) -> None:
    """
    Configure the AC108 internal digital mixer and TX1 slot mapping for 2-ch I2S.

    - pairs: Left  = (MIC1 + MIC2) at -6 dB each
             Right = (MIC3 + MIC4) at -6 dB each
             -> Uses all 4 mics; PipeWire/LVA mono downmix averages all 4 mics.
    - all:   Left  = (MIC1 + MIC2 + MIC3 + MIC4) at -6 dB each
             Right = (MIC1 + MIC2 + MIC3 + MIC4) at -6 dB each
    - raw:   Left  = MIC1 (0 dB), Right = MIC3 (0 dB, opposite corner on HAT)
    """
    if mix_mode == "pairs":
        # ADC1_DMIX_SRC: ADC1+ADC2 enabled (0x03) with -6 dB gain on both (0x30)
        dev.write_reg(REG_ADC1_DMIX_SRC, 0x33)
        # ADC2_DMIX_SRC: ADC3+ADC4 enabled (0x0C) with -6 dB gain on both (0xC0)
        dev.write_reg(REG_ADC2_DMIX_SRC, 0xCC)
        dev.write_reg(REG_ADC3_DMIX_SRC, 0x04)
        dev.write_reg(REG_ADC4_DMIX_SRC, 0x08)
        # Slot 0 -> ADC1 (MIC1+2), Slot 1 -> ADC2 (MIC3+4)
        dev.write_reg(REG_I2S_TX1_CHMP_CTRL1, (0 << 0) | (1 << 2) | (2 << 4) | (3 << 6))
    elif mix_mode == "all":
        # All 4 ADCs mixed with -6 dB attenuation into ADC1 and ADC2
        dev.write_reg(REG_ADC1_DMIX_SRC, 0xFF)
        dev.write_reg(REG_ADC2_DMIX_SRC, 0xFF)
        dev.write_reg(REG_ADC3_DMIX_SRC, 0x04)
        dev.write_reg(REG_ADC4_DMIX_SRC, 0x08)
        dev.write_reg(REG_I2S_TX1_CHMP_CTRL1, (0 << 0) | (1 << 2) | (2 << 4) | (3 << 6))
    elif mix_mode == "raw":
        # Default 1:1 ADC mapping; map opposite corners (MIC1 & MIC3) to L/R slots
        dev.write_reg(REG_ADC1_DMIX_SRC, 0x01)
        dev.write_reg(REG_ADC2_DMIX_SRC, 0x02)
        dev.write_reg(REG_ADC3_DMIX_SRC, 0x04)
        dev.write_reg(REG_ADC4_DMIX_SRC, 0x08)
        dev.write_reg(REG_I2S_TX1_CHMP_CTRL1, (0 << 0) | (2 << 2) | (1 << 4) | (3 << 6))
    else:
        raise ValueError(f"Unsupported mix mode: {mix_mode}")


def configure_gain(dev: I2CDevice, pga_db: Optional[int], dvol: Optional[int]) -> None:
    """Set analog PGA gain (0..31 dB) and/or digital channel volume (0..255)."""
    if pga_db is not None:
        if not 0 <= pga_db <= 31:
            raise ValueError("pga-db must be in range 0..31")
        reg_val = (pga_db & 0x1F) << 1
        for reg in (REG_ANA_PGA1_CTRL, REG_ANA_PGA2_CTRL, REG_ANA_PGA3_CTRL, REG_ANA_PGA4_CTRL):
            dev.update_bits(reg, 0x3E, reg_val)

    if dvol is not None:
        if not 0 <= dvol <= 255:
            raise ValueError("dvol must be in range 0..255")
        for reg in (REG_ADC1_DVOL_CTRL, REG_ADC2_DVOL_CTRL, REG_ADC3_DVOL_CTRL, REG_ADC4_DVOL_CTRL):
            dev.write_reg(reg, dvol)


def init_ac108(
    dev: I2CDevice,
    rate: int = 48000,
    pga_db: int = 20,
    dvol: int = 160,
    mix_mode: str = "pairs",
    enable_hpf: bool = True,
    invert_bclk: bool = False,
    invert_lrck: bool = False,
) -> bool:
    """
    Full AC108 cold initialization for standard 2-ch 32-bit Philips I2S Master.

    Returns True if the internal PLL reports locked status after bring-up.
    """
    if rate not in RATE_CONFIG:
        raise ValueError(f"Unsupported rate {rate}. Supported: {sorted(RATE_CONFIG)}")

    adc_fs_reg, bclkdiv_idx = RATE_CONFIG[rate]

    # 1. Soft reset chip to known defaults.
    # The AC108 resets its I2C state machine immediately upon receiving 0x12
    # on REG_CHIP_RST (0x00) and commonly NACKs (EREMOTEIO) that write;
    # ignore the expected NACK and wait for the chip to come back online.
    dev.write_reg(REG_CHIP_RST, CHIP_RST_VAL, retries=1, ignore_nack=True)
    time.sleep(0.025)
    chip_id = dev.read_reg(REG_CHIP_RST)
    if chip_id != 0x4A:
        print(f"WARNING: unexpected AC108 chip ID 0x{chip_id:02x} (expected 0x4a)", file=sys.stderr)

    # 2. Power management (ac108_configure_power)
    # 0x06: Enable Analog LDO
    dev.update_bits(REG_PWR_CTRL6, 0x01, 0x01)
    # 0x07: VREF_SEL=0x13, VREF_FASTSTART=0, VREF_ENABLE=1
    dev.update_bits(REG_PWR_CTRL7, 0xFB, (0x13 << 3) | 0x01)
    # 0x09: VREFP_FASTSTART=0, VREFP_RESCTRL=0, IGEN_TRIM=4 (+25%), VREFP_ENABLE=1
    dev.update_bits(REG_PWR_CTRL9, 0xEF, (0x04 << 1) | 0x01)

    # 3. PLL configuration: 24.000 MHz crystal -> 24.576 MHz SYSCLK
    # FOUT = (24e6 * N) / [(M1+1)*(M2+1)*(K1+1)*(K2+1)]
    # M1=4, M2=0, N=128, K1=24, K2=0 => 24e6 * 128 / (5 * 1 * 25 * 1) = 24.576 MHz
    dev.update_bits(REG_PLL_CTRL2, 0x3F, 4)        # M1=4, M2=0
    dev.update_bits(REG_PLL_CTRL3, 0x03, 0)        # N MSB = 0
    dev.write_reg(REG_PLL_CTRL4, 128)              # N LSB = 128 (0x80)
    dev.update_bits(REG_PLL_CTRL5, 0x3F, 24)       # K1=24, K2=0
    dev.update_bits(REG_PLL_LOCK_CTRL, 0x01, 0x01) # PLL_LOCK_EN=1
    dev.update_bits(REG_PLL_CTRL1, 0x03, 0x03)     # PLL_COM_EN=1, PLL_EN=1
    # 0x20: PLLCLK_EN=1, PLLCLK_SRC=0 (MCLK), SYSCLK_SRC=1 (PLL), SYSCLK_EN=1
    dev.update_bits(REG_SYSCLK_CTRL, 0xB9, 0x89)
    time.sleep(0.010)

    # 4. I2S Format: Standard Philips I2S, 2 channels, 32-bit slots (S32_LE)
    # 0x31: BCLK polarity + BCLKDIV
    bclk_pol = 1 if invert_bclk else 0
    dev.update_bits(REG_I2S_BCLK_CTRL, 0x1F, (bclk_pol << 4) | (bclkdiv_idx & 0x0F))

    # 0x32 & 0x33: LRCK polarity + LRCK period = 32 BCLKs per channel (N+1 -> 31 = 0x1F)
    lrck_pol = 1 if invert_lrck else 0
    dev.update_bits(REG_I2S_LRCK_CTRL1, 0x13, (lrck_pol << 4) | 0x00)
    dev.write_reg(REG_I2S_LRCK_CTRL2, 31)

    # 0x34: ENCD_SEL=0, MODE_SEL=1 (Left-Justified), TX2_OFFSET=1, TX1_OFFSET=1 -> Philips I2S
    #       TX_SLOT_HIZ=0, TX_STATE=1
    dev.update_bits(REG_I2S_FMT_CTRL1, 0x7F, (0 << 6) | (1 << 4) | (1 << 3) | (1 << 2) | (0 << 1) | 1)

    # 0x35: SLOT_WIDTH_SEL=7 (32-bit), SAMPLE_RESOLUTION=7 (32-bit)
    dev.update_bits(REG_I2S_FMT_CTRL2, 0x77, (7 << 4) | 7)

    # 0x36: MSB first (0), SEXT=3 (zero pad), unmuted, LRCK_WIDTH=0, Linear PCM (0)
    dev.update_bits(REG_I2S_FMT_CTRL3, 0xFF, (0 << 7) | (3 << 5) | (0 << 4) | (0 << 3) | (0 << 2) | 0)

    # 0x38..0x3A: 2 TX1 slots enabled (channels 1 & 2)
    dev.write_reg(REG_I2S_TX1_CTRL1, 1)    # slots - 1 = 2 - 1 = 1
    dev.write_reg(REG_I2S_TX1_CTRL2, 0x03) # enable slots 0 & 1
    dev.write_reg(REG_I2S_TX1_CTRL3, 0x00)
    dev.write_reg(REG_I2S_TX1_CHMP_CTRL2, 0x00)
    dev.write_reg(REG_I2S_TX1_CHMP_CTRL3, 0x00)
    dev.write_reg(REG_I2S_TX1_CHMP_CTRL4, 0x00)

    # 5. ADC sample rate, HPF, digital volume, PGA gain, and hardware digital mixer
    dev.update_bits(REG_ADC_SPRC, 0x0F, adc_fs_reg & 0x0F)
    dev.write_reg(REG_DMIC_EN, 0x00)  # Analog MEMS mics on ReSpeaker 4-Mic HAT
    dev.write_reg(REG_HPF_EN, 0x0F if enable_hpf else 0x00)
    configure_gain(dev, pga_db=pga_db, dvol=dvol)
    configure_mixer(dev, mix_mode=mix_mode)

    # 6. Enable analog front-ends (DSM, PGA, MICBIAS), clocks, and digital ADCs
    dev.update_bits(REG_ANA_ADC4_CTRL6, 0x20, 0x20) # DSM_DEMOFF=1 (matches ac108.c DAPM)
    dev.update_bits(REG_ANA_ADC4_CTRL7, 0x0F, 0x0F) # Enable ADC1..4 clock gating
    for reg in (REG_ANA_ADC1_CTRL1, REG_ANA_ADC2_CTRL1, REG_ANA_ADC3_CTRL1, REG_ANA_ADC4_CTRL1):
        # Unmute PGA (bit 3 = 0), enable DSM (bit 2), PGA (bit 1), MICBIAS (bit 0)
        dev.update_bits(reg, 0x0F, 0x07)
    # 0x61: DG_EN (bit 4) + ENAD1..4 (bits 3:0)
    dev.write_reg(REG_ADC_DIG_EN, 0x1F)

    # 7. Enable module clocks and release module resets
    # I2S (bit 7) | ADC_DIGITAL (bit 4) | MIC_OFFSET_CAL (bit 1) | ADC_ANALOG (bit 0)
    mod_mask = (1 << 7) | (1 << 4) | (1 << 1) | (1 << 0)
    dev.write_reg(REG_MOD_CLK_EN, mod_mask)
    dev.write_reg(REG_MOD_RST_CTRL, mod_mask)

    # 8. Enable I2S Master clock outputs (BCLK + LRCK) and TX1/TX2 data output
    # BCLK_IOEN(7)=1, LRCK_IOEN(6)=1, SDO2_EN(5)=1, SDO1_EN(4)=1, TXEN(2)=1, GEN(0)=1
    dev.write_reg(REG_I2S_CTRL, 0xF5)
    time.sleep(0.015)

    pll_ctrl1 = dev.read_reg(REG_PLL_CTRL1)
    return bool(pll_ctrl1 & (1 << 2))


def print_status(dev: I2CDevice) -> None:
    pll1 = dev.read_reg(REG_PLL_CTRL1)
    sysclk = dev.read_reg(REG_SYSCLK_CTRL)
    mod_clk = dev.read_reg(REG_MOD_CLK_EN)
    i2s_ctrl = dev.read_reg(REG_I2S_CTRL)
    bclk_ctrl = dev.read_reg(REG_I2S_BCLK_CTRL)
    lrck1 = dev.read_reg(REG_I2S_LRCK_CTRL1)
    lrck2 = dev.read_reg(REG_I2S_LRCK_CTRL2)
    fmt1 = dev.read_reg(REG_I2S_FMT_CTRL1)
    fmt2 = dev.read_reg(REG_I2S_FMT_CTRL2)
    sprc = dev.read_reg(REG_ADC_SPRC) & 0x0F
    dig_en = dev.read_reg(REG_ADC_DIG_EN)
    hpf = dev.read_reg(REG_HPF_EN)
    dmix1 = dev.read_reg(REG_ADC1_DMIX_SRC)
    dmix2 = dev.read_reg(REG_ADC2_DMIX_SRC)
    pgas = [(dev.read_reg(r) >> 1) & 0x1F for r in (REG_ANA_PGA1_CTRL, REG_ANA_PGA2_CTRL, REG_ANA_PGA3_CTRL, REG_ANA_PGA4_CTRL)]
    dvols = [dev.read_reg(r) for r in (REG_ADC1_DVOL_CTRL, REG_ADC2_DVOL_CTRL, REG_ADC3_DVOL_CTRL, REG_ADC4_DVOL_CTRL)]

    bclk_idx = bclk_ctrl & 0x0F
    bclk_div = BCLKDIV_TABLE[bclk_idx] if bclk_idx < len(BCLKDIV_TABLE) else -1
    lrck_period = (((lrck1 & 0x03) << 8) | lrck2) + 1
    rate_hz = RATE_BY_REG.get(sprc, -1)

    print(f"AC108 @ i2c-{dev.bus} 0x{dev.addr:02x}")
    print(f"  PLL        : enabled={bool(pll1 & 0x01)} locked={bool(pll1 & 0x04)} (PLL_CTRL1=0x{pll1:02x}, SYSCLK=0x{sysclk:02x})")
    print(f"  Modules    : MOD_CLK_EN=0x{mod_clk:02x} ADC_DIG_EN=0x{dig_en:02x} HPF=0x{hpf:02x}")
    print(f"  I2S Master : BCLK_OUT={bool(i2s_ctrl & 0x80)} LRCK_OUT={bool(i2s_ctrl & 0x40)} TX={bool(i2s_ctrl & 0x04)} GEN={bool(i2s_ctrl & 0x01)}")
    print(f"  Audio Rate : {rate_hz} Hz (ADC_SPRC=0x{sprc:02x}, BCLKDIV={bclk_div}, LRCK_PERIOD={lrck_period})")
    print(f"  I2S Format : FMT1=0x{fmt1:02x} FMT2=0x{fmt2:02x} BCLK_INV={bool(bclk_ctrl & 0x10)} LRCK_INV={bool(lrck1 & 0x10)}")
    print(f"  Mixer      : ADC1_DMIX=0x{dmix1:02x} ADC2_DMIX=0x{dmix2:02x}")
    print(f"  PGA (dB)   : CH1={pgas[0]} CH2={pgas[1]} CH3={pgas[2]} CH4={pgas[3]}")
    dvol_dbs = [f"{(-119.25 + v * 0.75):+.2f}dB" for v in dvols]
    print(f"  DVOL       : {dvols} ({', '.join(dvol_dbs)})")


def dump_registers(dev: I2CDevice) -> None:
    ranges: List[Tuple[str, List[int]]] = [
        ("Power   ", [0x00, 0x06, 0x07, 0x09]),
        ("PLL/Clk ", [0x10, 0x11, 0x12, 0x13, 0x14, 0x18, 0x20, 0x21, 0x22]),
        ("I2S     ", [0x30, 0x31, 0x32, 0x33, 0x34, 0x35, 0x36, 0x38, 0x39, 0x3A, 0x3C]),
        ("ADC Dig ", [0x60, 0x61, 0x62, 0x66, 0x70, 0x71, 0x72, 0x73, 0x76, 0x77, 0x78, 0x79]),
        ("Analog  ", [0x90, 0x91, 0x92, 0x93, 0xA0, 0xA7, 0xAE, 0xB5, 0xBA, 0xBB]),
    ]
    print(f"AC108 register dump (i2c-{dev.bus} 0x{dev.addr:02x}):")
    for label, regs in ranges:
        pairs = [f"0x{r:02x}=0x{dev.read_reg(r):02x}" for r in regs]
        print(f"  {label}: {' '.join(pairs)}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Userspace I2C driver & controller for ReSpeaker 4-Mic HAT (AC108)."
    )
    p.add_argument("--bus", type=int, default=DEFAULT_I2C_BUS, help="I2C bus number (default: 1)")
    p.add_argument("--addr", type=lambda x: int(x, 0), default=DEFAULT_I2C_ADDR, help="I2C address (default: 0x3b)")

    sub = p.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Cold-initialize AC108 in 2-ch 32-bit I2S Master mode")
    p_init.add_argument("--rate", type=int, choices=sorted(RATE_CONFIG), default=48000, help="Fixed sample rate in Hz (default: 48000)")
    p_init.add_argument("--pga-db", type=int, default=20, help="Analog PGA gain in dB, 0..31 (default: 20)")
    p_init.add_argument("--dvol", type=int, default=160, help="Digital volume register, 0..255 (160 ~= +0.75 dB, default: 160)")
    p_init.add_argument("--mix", choices=["pairs", "all", "raw"], default="pairs", help="Hardware 4-mic mixer mode (default: pairs)")
    p_init.add_argument("--no-hpf", action="store_true", help="Disable hardware high-pass filter")
    p_init.add_argument("--invert-bclk", action="store_true", help="Invert BCLK polarity")
    p_init.add_argument("--invert-lrck", action="store_true", help="Invert LRCK polarity")

    p_gain = sub.add_parser("gain", help="Update PGA gain and/or digital volume live")
    p_gain.add_argument("--pga-db", type=int, default=None, help="Analog PGA gain in dB (0..31)")
    p_gain.add_argument("--dvol", type=int, default=None, help="Digital volume register (0..255)")

    p_mix = sub.add_parser("mix", help="Switch hardware microphone mixer mode live")
    p_mix.add_argument("mode", choices=["pairs", "all", "raw"], help="Mixer mode")

    sub.add_parser("status", help="Show decoded AC108 runtime state")
    sub.add_parser("dump", help="Dump AC108 registers in hex")
    sub.add_parser("reset", help="Soft-reset AC108")
    return p


def main() -> int:
    args = build_parser().parse_args()
    try:
        with I2CDevice(args.bus, args.addr) as dev:
            if args.cmd == "init":
                locked = init_ac108(
                    dev,
                    rate=args.rate,
                    pga_db=args.pga_db,
                    dvol=args.dvol,
                    mix_mode=args.mix,
                    enable_hpf=not args.no_hpf,
                    invert_bclk=args.invert_bclk,
                    invert_lrck=args.invert_lrck,
                )
                print(
                    f"AC108 initialized: rate={args.rate}Hz 2ch S32_LE I2S-Master, "
                    f"pga={args.pga_db}dB, dvol={args.dvol}, mix={args.mix}, "
                    f"pll_locked={locked}"
                )
                if not locked:
                    print(
                        "WARNING: PLL_LOCKED_STATUS bit is 0 (may still be locking or chip-specific). "
                        "Check audio capture and 'ac108-ctl status'.",
                        file=sys.stderr,
                    )
            elif args.cmd == "gain":
                if args.pga_db is None and args.dvol is None:
                    print("Specify --pga-db and/or --dvol.", file=sys.stderr)
                    return 1
                configure_gain(dev, pga_db=args.pga_db, dvol=args.dvol)
                print(f"Updated gain: pga_db={args.pga_db}, dvol={args.dvol}")
            elif args.cmd == "mix":
                configure_mixer(dev, args.mode)
                print(f"Updated mixer mode: {args.mode}")
            elif args.cmd == "status":
                print_status(dev)
            elif args.cmd == "dump":
                dump_registers(dev)
            elif args.cmd == "reset":
                dev.write_reg(REG_CHIP_RST, CHIP_RST_VAL, retries=1, ignore_nack=True)
                time.sleep(0.025)
                print(f"AC108 soft-reset sent (chip ID=0x{dev.read_reg(REG_CHIP_RST):02x}).")
    except PermissionError:
        print("Permission denied opening I2C bus. Run with sudo or add user to the 'i2c' group.", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"I2C error communicating with AC108 at 0x{args.addr:02x} on bus {args.bus}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
