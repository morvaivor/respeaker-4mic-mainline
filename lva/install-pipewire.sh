#!/usr/bin/env bash
#
# Installs and configures PipeWire + WirePlumber for a headless Raspberry Pi
# Zero 2 W running OHF-Voice/linux-voice-assistant.
#
# Usage: sudo bash install-pipewire.sh [username]
#   Defaults to SUDO_USER if omitted.

set -eo pipefail

if [ "$(id -u)" -ne 0 ]; then
  echo "Please run with sudo." >&2
  exit 1
fi

target_user="${1:-${SUDO_USER:-}}"
if [ -z "${target_user}" ] || [ "${target_user}" = "root" ]; then
  echo "Usage: sudo bash ${0##*/} <username>" >&2
  exit 1
fi

if ! id "${target_user}" >/dev/null 2>&1; then
  echo "ERROR: user '${target_user}' does not exist." >&2
  exit 1
fi

echo "Installing PipeWire, WirePlumber and PulseAudio compatibility layer..."
apt-get update -qq
apt-get install --yes \
  pipewire \
  wireplumber \
  pipewire-audio \
  pipewire-audio-client-libraries \
  pipewire-pulse \
  pulseaudio-utils \
  alsa-utils

echo "Configuring ALSA -> PipeWire routing..."
mkdir -p /etc/alsa/conf.d
if [ -f /usr/share/alsa/alsa.conf.d/50-pipewire.conf ]; then
  ln -sf /usr/share/alsa/alsa.conf.d/50-pipewire.conf /etc/alsa/conf.d/
fi

echo "Enabling systemd lingering for '${target_user}' (required for headless PipeWire)..."
loginctl enable-linger "${target_user}" 2>/dev/null || {
  mkdir -p /var/lib/systemd/linger
  touch "/var/lib/systemd/linger/${target_user}"
}

echo "Adding '${target_user}' to audio, pipewire, i2c, spi, gpio groups (where present)..."
for grp in audio pipewire i2c spi gpio; do
  if getent group "${grp}" >/dev/null 2>&1; then
    usermod -aG "${grp}" "${target_user}"
  fi
done

echo "Configuring WirePlumber default output volume and idle behavior..."
mkdir -p /etc/wireplumber/wireplumber.conf.d
cat > /etc/wireplumber/wireplumber.conf.d/50-alsa-output.conf <<'EOF'
monitor.alsa.rules = [
    {
        matches = [
            {
                node.name = "~alsa_output.*"
            }
        ]
        actions = {
            update-props = {
                audio.volume = 1.0
                session.suspend-timeout-seconds = 0
                node.pause-on-idle = false
            }
        }
    }
]
EOF

cat > /etc/wireplumber/wireplumber.conf.d/51-default-volume.conf <<'EOF'
wireplumber.settings = {
    device.routes.default-sink-volume = 1.0
}
EOF

echo "Configuring PipeWire realtime scheduling priority (recommended for Pi Zero 2 W)..."
mkdir -p /etc/pipewire/pipewire.conf.d
cat > /etc/pipewire/pipewire.conf.d/linux-voice-assistant.conf <<'EOF'
context.modules = [
    {   name = libpipewire-module-rt
        args = {
            nice.level = -11
            rt.prio    = 88
        }
        flags = [ ifexists nofail ]
    }
]
EOF

echo
echo "PipeWire configured for user '${target_user}' (UID=$(id -u "${target_user}"))."
echo "Reboot to apply group memberships and start the headless PipeWire session:"
echo "  sudo reboot"
