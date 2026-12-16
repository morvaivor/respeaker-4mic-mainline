# ReSpeaker 4-Mic HAT — Mainline Driver (Zero Kernel Compilation)

> **No out-of-tree `.ko` modules · No DKMS · Survives Raspberry Pi OS kernel upgrades (`6.6`, `6.12`, `6.18+`)**
>
> Tested and verified on **Raspberry Pi Zero 2 W** running **Raspberry Pi OS Lite 64-bit (Debian 13 Trixie, kernel `6.18.65+rpt-rpi-v8`)** with **[OHF-Voice/linux-voice-assistant](https://github.com/OHF-Voice/linux-voice-assistant)**.
>
> *(Version française résumée en bas de page.)*

---

## Why this exists

The **Seeed Studio ReSpeaker 4-Mic Array Pi HAT** uses the **X-Powers AC108** 4-channel ADC, whose driver (`seeed-voicecard`) was never merged into mainline Linux and regularly breaks on newer Raspberry Pi OS kernels.

For voice satellites such as **Linux Voice Assistant (LVA)** or **Wyoming Satellite** (which consume a single mono stream rather than 4 raw TDM channels for beamforming/DoA), you do **not** need any out-of-tree kernel module at all:

1. **Kernel audio (100% mainline):** A tiny Device Tree overlay (`driver/seeed-4mic-i2s-overlay.dts`) binds the Pi's stock `bcm2835-i2s` controller to `snd-soc-simple-card` + `snd-soc-spdif-rx` (or `snd-soc-dmic` fallback) in **I2S slave** mode.
2. **AC108 setup (pure-Python userspace I2C):** `driver/ac108_init.py` (`/usr/local/bin/ac108-ctl`), started at boot by `ac108-init.service`, initializes the AC108 over `/dev/i2c-1` (`0x3b`):
   - Locks the internal PLL on the HAT's onboard **24 MHz crystal** (`→ 24.576 MHz`) and drives I2S Master clocks (`48000 Hz` or `16000 Hz`, 2 ch, `S32_LE`).
   - Enables all **4 MEMS microphones**, analog PGAs (`0–31 dB`), hardware high-pass filters (HPF), and the **AC108 internal hardware digital mixer** (`ADC1/2_DMIX_SRC`) so all 4 capsules are mixed cleanly into the 2 standard I2S channels (`L = (MIC1+MIC2)/2`, `R = (MIC3+MIC4)/2`).
3. **12× APA102 LED ring (zero C dependencies):** `leds/respeaker_4mic_leds.py` enables the HAT's **BCM GPIO 5** 5V LED power rail via `pinctrl` and drives `/dev/spidev0.1` directly in pure Python, integrating with LVA's **Peripheral WebSocket API v1** (`ws://127.0.0.1:6055/v1`).

### Supported hardware

| Board | Audio driver (`driver/`) & LEDs (`leds/`) | `OHF-Voice/linux-voice-assistant` |
|---|---|---|
| **Raspberry Pi Zero 2 W** | Tested & verified (`6.18.65`) | Supported (`arm64`) |
| **Raspberry Pi 3 / 4** | Compatible (`bcm2835-i2s`) | Supported (`arm64` / `arm/v7`) |
| **Raspberry Pi Zero 1 / Zero W** | Compatible (`bcm2835-i2s`) | Not supported (`armv6l`; use Wyoming Satellite instead) |
| **Raspberry Pi 5** | Not tested (RP1 uses `&i2s_clk_consumer`) | Supported |

### Trade-offs vs `seeed-voicecard`

- **2 standard I2S channels** (with hardware 4→2 mic mixing inside the AC108) instead of 4 separate raw TDM channels (so not suitable for external DoA / software beamforming like ODAS, but ideal for LVA).
- **Fixed hardware sample rate** (`48000 Hz` default, or `16000 Hz`), locked via WirePlumber (`55-seeed-4mic-i2s.conf`) so PipeWire resamples seamlessly to 16 kHz mono for LVA.
- **Hardware analog PGA gain** is controlled with `sudo ac108-ctl gain --pga-db <0..31>` (instead of `alsamixer`), while PipeWire/LVA/Home Assistant mic volume, WebRTC AGC and noise suppression work as usual.
- **Capture-only HAT:** Use a separate USB, Bluetooth, or HDMI speaker for audio output.

---

## Quick Start (Raspberry Pi OS Lite 64-bit)

### 1. Clone & install the mainline 4-Mic audio driver

```bash
git clone https://github.com/morvaivor/respeaker-4mic-mainline.git ~/respeaker-4mic-mainline
cd ~/respeaker-4mic-mainline
sudo bash driver/install-4mic-mainline.sh
```

> On a brand-new OS image where I2C is disabled, the script enables `dtparam=i2c_arm=on` and asks for one reboot — reboot and re-run `sudo bash driver/install-4mic-mainline.sh`.

Optional flags: `--rate 48000|16000`, `--pga-db 30`, `--dvol 180`, `--mix pairs|all|raw`, `--no-spi`, `--uninstall`.

### 2. Install PipeWire (headless audio server) & reboot

```bash
sudo bash lva/install-pipewire.sh
sudo reboot
```

### 3. Verify audio capture & LED ring

```bash
# Health check (I2C, AC108 PLL lock, ALSA card 'seeed4mici2s', SPI)
sudo bash ~/respeaker-4mic-mainline/driver/check-driver.sh

# List PipeWire sources & sinks (run as normal user, NOT sudo)
pactl list sources short
# Expected mic source: alsa_input.platform-seeed-4mic-sound.stereo-fallback
pactl list sinks short

# Standalone 3-second APA102 LED hardware test
python3 ~/respeaker-4mic-mainline/leds/respeaker_4mic_leds.py --test
```

### 4. Run `OHF-Voice/linux-voice-assistant` + LED controller

#### Bare-metal (`systemd --user`, recommended on 512 MB Pi Zero 2 W)

```bash
sudo apt update
sudo apt-get install -y \
  avahi-utils build-essential libmpv-dev libasound2-dev libasound2-plugins \
  ca-certificates iproute2 procps git jq curl wget python3-venv python3-dev

git clone https://github.com/OHF-Voice/linux-voice-assistant.git ~/linux-voice-assistant
cd ~/linux-voice-assistant
CXXFLAGS="-O1 -g0" MAKEFLAGS="-j1" ./script/setup --cxxflags="-O1 -g0" --makeflags="-j1"

mkdir -p ~/.config/systemd/user
cp ~/respeaker-4mic-mainline/lva/linux-voice-assistant.user.service ~/.config/systemd/user/linux-voice-assistant.service
cp ~/respeaker-4mic-mainline/leds/respeaker-4mic-leds.user.service ~/.config/systemd/user/respeaker-4mic-leds.service

# Optional: customize --name and --audio-output-device
nano ~/.config/systemd/user/linux-voice-assistant.service

systemctl --user daemon-reload
systemctl --user enable --now linux-voice-assistant.service respeaker-4mic-leds.service
```

#### Docker Compose

See `lva/docker-compose.yml` and `lva/.env.example` (set `AUDIO_INPUT_DEVICE="alsa_input.platform-seeed-4mic-sound.stereo-fallback"`).

---

## Live tuning & troubleshooting (`ac108-ctl`)

```bash
sudo ac108-ctl status                       # PLL lock, rate, PGA, mixer state
sudo ac108-ctl gain --pga-db 28 --dvol 175  # Adjust analog PGA & digital volume live
sudo ac108-ctl mix pairs                    # Switch 4-mic hardware mixer: pairs | all | raw
sudo ac108-ctl dump                         # Hex dump of AC108 registers
```

Persist custom settings in `/etc/default/ac108-init` and apply with `sudo systemctl restart ac108-init.service`.

To uninstall cleanly:
```bash
sudo bash ~/respeaker-4mic-mainline/driver/install-4mic-mainline.sh --uninstall
sudo reboot
```

---

## Résumé en français

Ce dépôt permet de faire fonctionner un **ReSpeaker 4-Mic Array HAT (AC108 + 12 LEDs APA102)** sur **Raspberry Pi Zero 2 W / Pi 3 / Pi 4** avec **[OHF-Voice/linux-voice-assistant](https://github.com/OHF-Voice/linux-voice-assistant)** **sans aucune compilation de module noyau** (`0 .ko`, `0 DKMS`, survit aux mises à jour de noyau `6.6 / 6.12 / 6.18+`).

1. **Installer le pilote audio mainline + PipeWire :**
   ```bash
   git clone https://github.com/morvaivor/respeaker-4mic-mainline.git ~/respeaker-4mic-mainline
   cd ~/respeaker-4mic-mainline
   sudo bash driver/install-4mic-mainline.sh
   sudo bash lva/install-pipewire.sh
   sudo reboot
   ```
2. **Vérifier micro et LEDs après redémarrage :**
   ```bash
   sudo bash ~/respeaker-4mic-mainline/driver/check-driver.sh
   pactl list sources short
   python3 ~/respeaker-4mic-mainline/leds/respeaker_4mic_leds.py --test
   ```
3. **Activer LVA + LEDs en services `systemd --user`** (voir la section *Bare-metal* ci-dessus, **sans `sudo`**).

## License

GPL-2.0 — see [LICENSE](LICENSE).
