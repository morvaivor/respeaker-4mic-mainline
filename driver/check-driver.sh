#!/usr/bin/env bash
#
# Non-invasive health check for the ReSpeaker 4-Mic HAT mainline setup
# (userspace AC108 + simple-audio-card).

set -u

card_id="seeed4mici2s"
overall=0

echo "=== ReSpeaker 4-Mic HAT (mainline / zero-compile) health check ==="
echo "Kernel: $(uname -r)"
echo

# 1. I2C bus & AC108 detection
if [ -e /dev/i2c-1 ]; then
  i2cdetect_bin="/usr/sbin/i2cdetect"
  [ -x "${i2cdetect_bin}" ] || i2cdetect_bin="$(command -v i2cdetect 2>/dev/null || true)"
  if [ -n "${i2cdetect_bin}" ]; then
    probe="$("${i2cdetect_bin}" -y -r 1 0x3b 0x3b 2>/dev/null || true)"
    if echo "${probe}" | grep -qE "(^|[[:space:]])3b"; then
      echo "[OK]   I2C: AC108 detected at 0x3b (free for userspace driver)"
    elif echo "${probe}" | grep -qE "(^|[[:space:]])UU"; then
      echo "[WARN] I2C: 0x3b is claimed by a kernel driver (legacy snd-soc-ac108?)"
      overall=1
    else
      echo "[FAIL] I2C: AC108 not detected at 0x3b on /dev/i2c-1"
      overall=1
    fi
  fi
else
  echo "[FAIL] I2C: /dev/i2c-1 missing"
  overall=1
fi

# 2. ac108-init service & PLL lock
if systemctl is-active --quiet ac108-init.service 2>/dev/null; then
  echo "[OK]   systemd: ac108-init.service is active"
else
  echo "[FAIL] systemd: ac108-init.service is NOT active"
  overall=1
fi

if [ -x /usr/local/bin/ac108-ctl ]; then
  status_out="$(/usr/local/bin/ac108-ctl status 2>&1 || true)"
  if echo "${status_out}" | grep -q "locked=True"; then
    echo "[OK]   AC108: PLL locked"
  else
    echo "[FAIL] AC108: PLL NOT locked (or I2C permission denied — try with sudo)"
    overall=1
  fi
  echo "${status_out}" | sed 's/^/       /'
else
  echo "[FAIL] /usr/local/bin/ac108-ctl not installed"
  overall=1
fi

# 3. ALSA capture card
if arecord -l 2>/dev/null | grep -q "${card_id}"; then
  echo "[OK]   ALSA: capture card '${card_id}' registered"
  arecord -l 2>/dev/null | grep -A1 "${card_id}" | sed 's/^/       /'
else
  echo "[FAIL] ALSA: capture card '${card_id}' not found in 'arecord -l'"
  overall=1
fi

# 4. SPI for APA102 LED ring
if [ -e /dev/spidev0.1 ] || [ -e /dev/spidev0.0 ]; then
  echo "[OK]   SPI: $(ls /dev/spidev0.* 2>/dev/null | tr '\n' ' ')"
else
  echo "[INFO] SPI: /dev/spidev0.* not present (needed only if using APA102 LED ring)"
fi

# 5. PipeWire / PulseAudio source (only when running in a user session with pactl)
if command -v pactl >/dev/null 2>&1; then
  sources="$(pactl list sources short 2>/dev/null || true)"
  if echo "${sources}" | grep -qiE "seeed|platform-soc_sound|seeed-4mic"; then
    echo "[OK]   PipeWire/PulseAudio source detected:"
    echo "${sources}" | grep -iE "seeed|platform-soc_sound|seeed-4mic" | sed 's/^/       /'
  else
    echo "[INFO] PipeWire/PulseAudio: run 'pactl list sources short' as your normal user (not sudo) to get AUDIO_INPUT_DEVICE"
  fi
fi

exit "${overall}"
