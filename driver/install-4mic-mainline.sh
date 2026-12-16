#!/usr/bin/env bash
#
# Kernel-independent installer for the ReSpeaker 4-Mic Array Pi HAT (AC108)
# on Raspberry Pi Zero 2 W / Pi 3 / Pi 4 (BCM2835 I2S).
#
# Zero out-of-tree kernel modules, zero DKMS, zero compilation on kernel updates:
#   - Uses ONLY mainline Raspberry Pi kernel modules:
#       snd-soc-simple-card + snd-soc-spdif-rx (or fallback snd-soc-dmic)
#   - Initializes the AC108 over I2C (0x3b) from userspace via ac108-init.service
#   - Configures WirePlumber so PipeWire opens the card at the exact AC108 I2S rate
#
# Must be run with sudo.

set -eo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run with sudo." >&2
  exit 1
fi

script_dir="$(cd "$(dirname "$0")" && pwd)"
overlay_name="seeed-4mic-i2s"
card_id="seeed4mici2s"
i2c_addr="0x3b"

rate="48000"
pga_db="30"
dvol="180"
mix_mode="pairs"
enable_spi=1
mode="install"

usage() {
  cat <<EOF
Usage: sudo ${0##*/} [options]

  (no args)          Detect the ReSpeaker 4-Mic HAT (AC108 @ 0x3b) and install
                     the kernel-independent mainline overlay + userspace I2C service.
  --rate HZ          Fixed AC108 sample rate: 48000 (default) or 16000.
  --pga-db N         Analog PGA gain in dB, 0..31 (default: 20).
  --dvol N           Digital volume register, 0..255 (default: 160).
  --mix MODE         4-mic hardware mixer: pairs (default), all, or raw.
  --no-spi           Do not enable dtparam=spi=on (APA102 LED ring needs SPI).
  --uninstall        Remove overlay, ac108-init service, CLI and config changes.
  -h, --help         Show this help.
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --uninstall) mode="uninstall"; shift ;;
    --rate)
      [ $# -ge 2 ] || { echo "error: --rate requires a value" >&2; exit 1; }
      rate="$2"; shift 2 ;;
    --pga-db)
      [ $# -ge 2 ] || { echo "error: --pga-db requires a value" >&2; exit 1; }
      pga_db="$2"; shift 2 ;;
    --dvol)
      [ $# -ge 2 ] || { echo "error: --dvol requires a value" >&2; exit 1; }
      dvol="$2"; shift 2 ;;
    --mix)
      [ $# -ge 2 ] || { echo "error: --mix requires a value" >&2; exit 1; }
      mix_mode="$2"; shift 2 ;;
    --no-spi) enable_spi=0; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 1 ;;
  esac
done

case "${rate}" in
  48000|32000|24000|16000|8000) ;;
  *) echo "ERROR: unsupported --rate '${rate}' (use 48000 or 16000)." >&2; exit 1 ;;
esac

case "${mix_mode}" in
  pairs|all|raw) ;;
  *) echo "ERROR: unsupported --mix '${mix_mode}' (use pairs, all, or raw)." >&2; exit 1 ;;
esac

# Locate boot partition (Bookworm/Trixie use /boot/firmware)
if [ -d /boot/firmware/overlays ]; then
  boot_dir=/boot/firmware
else
  boot_dir=/boot
fi
config="${boot_dir}/config.txt"
overlays_dir="${boot_dir}/overlays"

has_kernel_module() {
  local mod="$1"
  modinfo -n "${mod}" >/dev/null 2>&1 || grep -q "${mod}" "/lib/modules/$(uname -r)/modules.builtin" 2>/dev/null
}

do_uninstall() {
  echo "Removing ReSpeaker 4-Mic mainline setup..."

  if [ -f /etc/systemd/system/ac108-init.service ]; then
    systemctl disable --now ac108-init.service 2>/dev/null || true
    rm -f /etc/systemd/system/ac108-init.service
    systemctl daemon-reload 2>/dev/null || true
  fi

  rm -f /usr/local/bin/ac108-ctl
  rm -f /etc/default/ac108-init
  rm -f /etc/wireplumber/wireplumber.conf.d/55-seeed-4mic-i2s.conf

  if [ -f "${overlays_dir}/${overlay_name}.dtbo" ]; then
    rm -f "${overlays_dir}/${overlay_name}.dtbo"
  fi
  if command -v dtoverlay >/dev/null 2>&1; then
    dtoverlay -r "${overlay_name}" 2>/dev/null || true
  fi

  if [ -f "${config}" ]; then
    sed -i -e "/^dtoverlay=${overlay_name}\$/d" "${config}"
  fi

  echo "Done. Reboot to complete removal."
}

if [ "${mode}" = "uninstall" ]; then
  do_uninstall
  exit 0
fi

# --- 1. Check required files & mainline kernel modules -----------------------

if ! has_kernel_module "snd-soc-simple-card"; then
  echo "ERROR: kernel $(uname -r) is missing mainline module snd-soc-simple-card." >&2
  exit 1
fi

if has_kernel_module "snd-soc-spdif-rx"; then
  overlay_dts="${script_dir}/seeed-4mic-i2s-overlay.dts"
  stub_mod="snd-soc-spdif-rx"
elif has_kernel_module "snd-soc-dmic"; then
  overlay_dts="${script_dir}/seeed-4mic-dmic-overlay.dts"
  stub_mod="snd-soc-dmic"
else
  echo "ERROR: kernel $(uname -r) provides neither snd-soc-spdif-rx nor snd-soc-dmic." >&2
  exit 1
fi

echo "Mainline kernel modules verified: snd-soc-simple-card + ${stub_mod} (kernel $(uname -r))"

for req in "${overlay_dts}" "${script_dir}/ac108_init.py" "${script_dir}/ac108-init.service" "${script_dir}/55-seeed-4mic-i2s.conf.tmpl"; do
  if [ ! -f "${req}" ]; then
    echo "ERROR: missing required file: ${req}" >&2
    exit 1
  fi
done

# --- 2. Install minimal host tools (NO kernel headers, NO DKMS) --------------

echo "Installing minimal tools (i2c-tools, device-tree-compiler, alsa-utils)..."
apt-get update -qq
apt-get install --no-install-recommends --yes i2c-tools device-tree-compiler alsa-utils python3

# --- 3. Enable I2C/I2S (+ optional SPI) and probe AC108 ----------------------

touch "${config}"
grep -q "^dtparam=i2c_arm=on" "${config}" || echo "dtparam=i2c_arm=on" >> "${config}"
grep -q "^dtparam=i2s=on" "${config}"     || echo "dtparam=i2s=on" >> "${config}"
grep -q "^dtoverlay=i2s-mmap" "${config}" || echo "dtoverlay=i2s-mmap" >> "${config}"
if [ "${enable_spi}" -eq 1 ]; then
  grep -q "^dtparam=spi=on" "${config}"   || echo "dtparam=spi=on" >> "${config}"
fi
grep -qx "i2c-dev" /etc/modules 2>/dev/null || echo "i2c-dev" >> /etc/modules
modprobe i2c-dev 2>/dev/null || true

if command -v dtparam >/dev/null 2>&1; then
  [ -e /dev/i2c-1 ] || dtparam i2c_arm=on 2>/dev/null || true
  dtparam i2s=on 2>/dev/null || true
fi

if [ ! -e /dev/i2c-1 ]; then
  echo "ERROR: /dev/i2c-1 is not yet active."
  echo "       dtparam=i2c_arm=on was added to ${config}. Reboot and re-run this script."
  exit 1
fi

i2c_probe="$(i2cdetect -y -r 1 "${i2c_addr}" "${i2c_addr}" 2>/dev/null || true)"
if echo "${i2c_probe}" | grep -qE "(^|[[:space:]])UU"; then
  echo "ERROR: I2C address ${i2c_addr} is already claimed by a kernel driver (likely legacy snd-soc-ac108)." >&2
  echo "       Remove legacy seeed-voicecard first, reboot, then re-run this installer." >&2
  exit 1
fi
if ! echo "${i2c_probe}" | grep -qE "(^|[[:space:]])3b"; then
  echo "ERROR: AC108 codec not detected at ${i2c_addr} on /dev/i2c-1." >&2
  echo "       Check that the ReSpeaker 4-Mic HAT is firmly seated on the 40-pin header." >&2
  exit 1
fi
echo "HAT detected: ReSpeaker 4-Mic Array (AC108 at ${i2c_addr})."

# --- 4. Compile & install mainline Device Tree overlay -----------------------

echo "Compiling kernel-independent Device Tree overlay (${overlay_name}.dtbo)..."
tmp_dir="$(mktemp -d)"
trap 'rm -rf "${tmp_dir}"' EXIT

dtc -@ -I dts -O dtb -o "${tmp_dir}/${overlay_name}.dtbo" "${overlay_dts}"
mkdir -p "${overlays_dir}"
cp "${tmp_dir}/${overlay_name}.dtbo" "${overlays_dir}/${overlay_name}.dtbo"

# Remove any legacy out-of-tree overlay line if present
sed -i -e '/^dtoverlay=seeed-4mic-voicecard/d' "${config}"
grep -q "^dtoverlay=${overlay_name}\$" "${config}" || echo "dtoverlay=${overlay_name}" >> "${config}"

# --- 5. Install ac108-ctl & systemd init service -----------------------------

echo "Installing /usr/local/bin/ac108-ctl and ac108-init.service..."
install -m 0755 "${script_dir}/ac108_init.py" /usr/local/bin/ac108-ctl

cat > /etc/default/ac108-init <<EOF
# Managed by install-4mic-mainline.sh
AC108_RATE=${rate}
AC108_PGA_DB=${pga_db}
AC108_DVOL=${dvol}
AC108_MIX=${mix_mode}
AC108_EXTRA_ARGS=
EOF

install -m 0644 "${script_dir}/ac108-init.service" /etc/systemd/system/ac108-init.service
systemctl daemon-reload
systemctl enable ac108-init.service
systemctl restart ac108-init.service

# --- 6. Install WirePlumber rate/format lock for PipeWire --------------------

echo "Installing WirePlumber rule (/etc/wireplumber/wireplumber.conf.d/55-seeed-4mic-i2s.conf)..."
mkdir -p /etc/wireplumber/wireplumber.conf.d
sed "s/__AC108_RATE__/${rate}/g" "${script_dir}/55-seeed-4mic-i2s.conf.tmpl" \
  > /etc/wireplumber/wireplumber.conf.d/55-seeed-4mic-i2s.conf

# --- 7. Try live activation & report status ----------------------------------

modprobe "${stub_mod}" 2>/dev/null || true
modprobe snd-soc-simple-card 2>/dev/null || true
if command -v dtoverlay >/dev/null 2>&1; then
  dtoverlay -d "${overlays_dir}" "${overlay_name}" 2>/dev/null || true
  sleep 2
fi

echo
/usr/local/bin/ac108-ctl status || true
echo

if arecord -l 2>/dev/null | grep -q "${card_id}"; then
  echo "OK: Capture card '${card_id}' is active!"
  echo "Quick recording test (${rate} Hz, 2ch, S32_LE):"
  echo "  arecord -D hw:CARD=${card_id} -f S32_LE -r ${rate} -c 2 -d 5 /tmp/test4mic.wav"
  echo
  echo "Note: reboot once anyway so SPI (if enabled), WirePlumber and PipeWire pick up all changes cleanly."
else
  echo "Installation complete. Please REBOOT to activate the '${overlay_name}' overlay:"
  echo "  sudo reboot"
  echo
  echo "After reboot, run:"
  echo "  bash ${script_dir}/check-driver.sh"
fi
