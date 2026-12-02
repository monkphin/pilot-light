# pilot-light

A Pi Zero 2 W inside the case that drives a 7" 1024×600 stats screen, logs history, warns
you if the loop misbehaves, and lets your phone power the PC on and off.

```
 PC (Bazzite / SteamOS)                         Pi Zero 2 W (Raspberry Pi OS Lite)
 ┌──────────────────────────┐   WiFi / LAN     ┌────────────────────────────────────────┐
 │ pilot-light-agent (~/.local) │ ◄─ /stats,/history│ pilot-light-core   (must never break)      │
 │  hwmon + nvidia-smi      │                  │   poller · logger · alerts · web UI    │
 │ sshd: forced-command key │ ◄── ssh ──────── │   GPIO: power/reset optos, +5V sense   │
 └──────────────────────────┘   (poweroff)     │ pilot-light-display (allowed to crash)     │
        ▲ front-panel header + 24-pin           │   pygame on KMS → 7" HDMI screen       │
        └────────────── optocouplers ───────────┤                                        │
                                                └──────────────▲─────────────────────────┘
                                                     phone: http://<pi>/  (LAN only)
```

```
pc/      pilot_light_agent.py, systemd user unit, install.sh, setup-remote-shutdown.sh
pi/      core/ (panel_core.py + web/index.html), display/ (renderer + widgets/), config/ defaults,
         systemd/ units, setup-pi.sh
tools/   mock_agent.py: a fake PC, to build and test everything without the real one
```

---

## 1. Hardware (matches the build tracker)

### Pi power: must survive S5 (PC off, PSU on)
Two routes are in play. Pick **one**, never both at once (two 5V sources back-feeding each other):

1. **USB 2.0 header → micro-USB (M9P-682)** into the Pi's **PWR IN**. Only works if that header
   stays powered in S5: on ASUS boards that usually needs **ErP disabled** in the BIOS. ErP resets
   to default on a BIOS update or CMOS clear, and then remote power-on silently dies. Test:
   shut down, check the Pi stays up (inline USB meter), wait 10 minutes, try power-on from the phone.
2. **CableMod 24-pin with a micro-USB lead from the purple +5VSB (pin 9)**. It doesn't depend on any
   BIOS setting, so it's the more robust option. Make sure the ticket says *5VSB / purple / pin 9*:
   red +5V is dead in S5.

The Pi draws about 0.3–0.6 A (boot and WiFi peaks). Measure it with the inline meter.

### Power button + PC-on sense: BliKVM ATXA (A+B)
The ATXA does the optocoupler work: the B board sits between the case's front-panel cable
and the motherboard header (power, reset and the LEDs pass through), and the A board drives
them from the Pi. **PC-on sense comes from the power-LED header through the ATXA**, so no 24-pin
tap is needed for it.

* Get the **BCM GPIO numbers** for power, reset and power-LED from BliKVM's ATX docs for your
  kit revision, and enter them in `sudo pilot-light configure`. The defaults (17/27, no reset) are for
  DIY wiring and **will not match** the ATXA.
* If "PC is ON/OFF" shows the wrong way round, flip `sense_active_low` in configure.
* The A↔B link is a short straight-through RJ45 *signal* cable. Never plug it into a network
  switch or PoE port.

DIY alternative (no ATXA): a PC817 with 330 Ω on a GPIO across PWR_SW; for sense, a PC817 with
1 kΩ from the 24-pin red +5V (not grey PWR_OK, which is too weak to drive an LED), output to a GPIO
with the internal pull-up.

### Coolant sensing: Aqua Computer High Flow NEXT (USB)
Flow (real L/h, no calibration), coolant temp, an external temp input and estimated heat load,
all through the Linux `aquacomputer_d5next` driver (needs a recent kernel; Bazzite's is fine).
The agent picks it up as `hwmon/highflownext/...`. The default metrics assume its labels are
`Coolant temp`, `Flow [dL/h]` and `Dissipated power`. **Check them in Setup → Sensors** on the real
hardware.
**Flow is the best pump-failure alarm:** a pump can spin with an airlock or a kinked line, but flow
can't lie. "Flow low" is on by default. Still map `pump_rpm` (the D5's tach on W_PUMP+/AIO_PUMP).

**Fan control stays independent of the Pi and the OS.** The High Flow NEXT is USB-only, so the BIOS
can't use it. For coolant-based fan curves, put a 10 kΩ inline thermistor on the board's
**T_SENSOR / W_IN** header and set Q-Fan curves from that source in the BIOS. It works in the BIOS,
on any OS, and if the Pi is dead. It's also exposed as the `tsensor` metric.

### USB 2.0 header budget
Count the internal USB 2.0 devices: High Flow NEXT, the Lian Li controller, the AX1600i's USB link,
fan LCDs, and the Pi's power cable if you take route 1. Check how many USB 2.0 headers the board
has against that list. A SATA-powered internal hub is fine for the High Flow NEXT and the Lian Li
gear, but **not for the Pi**: it loses power in S5.

### Screen
Waveshare 7HP-CAPQLED (1024×600), HDMI from the Pi's **mini**-HDMI. Power from SATA → USB-A →
the panel's micro-B (touch unused). SATA is off in S5, so the panel is dark when the PC is off.
`setup-pi.sh` forces HDMI on so the picture appears when the panel powers up after the Pi.

**Prototype panel (Innolux 800×600):** `sudo PANEL_MODE=800x600@60 ./setup-pi.sh`. The display scales
the 1024×600 layout to fit with letterboxing, so you develop the real layout on the prototype.
Re-run without `PANEL_MODE` when the final panel goes in.

## 2. PC side (Bazzite now, SteamOS later; same steps)

```bash
cd pc
./install.sh                 # agent into ~/.local, user service, linger, prints the token location
cat ~/.config/pilot-light/env    # PILOTLIGHT_AGENT_TOKEN=... (the Pi needs this)
curl -s -H "X-Token: <token>" localhost:9876/stats | python3 -m json.tool
```
Check what sensors you have: `ls /sys/class/hwmon/*/name; cat /sys/class/hwmon/*/name`.
You want `k10temp`, `asusec`, `nct6798`. Give the PC a **fixed IP** (DHCP reservation on the router).

---

## 3. Pi side

1. Flash **Raspberry Pi OS Lite (64-bit)** with Raspberry Pi Imager. In its settings, set the
   hostname (e.g. `pilot-light`), your WiFi, a user, and **enable SSH**.
2. Copy this folder over and install:
   ```bash
   scp -r pilot-light <user>@pilot-light.local:
   ssh <user>@pilot-light.local
   cd pilot-light/pi && sudo ./setup-pi.sh      # asks for PC IP, token, pins, password
   sudo reboot
   ```
3. On the PC, enable clean shutdown with the key `setup-pi.sh` printed:
   ```bash
   ./setup-remote-shutdown.sh "ssh-ed25519 AAAA... pilot-light@pilot-light" 192.168.1.60   # 2nd arg = Pi IP
   ```
4. Phone: `http://pilot-light.local/` → add to home screen.

`sudo pilot-light configure` / `sudo pilot-light set-password` / `sudo pilot-light show-config`, then
`sudo systemctl restart pilot-light-core`.

---

## 4. Using it

* **Setup → Sensors**: everything the PC reports. Tap **Map** to turn a sensor into a named
  metric. **Map your pump** (`pump_rpm`): it ships unmapped, and the *Pump stopped* alert
  does nothing until you do.
* **Alerts**: `action: notify` sends to your phone via [ntfy](https://ntfy.sh). Install the
  ntfy app, subscribe to a long random topic, and put its URL in `sudo pilot-light configure`.
  `action: shutdown` shuts the PC down cleanly over SSH. It's off by default; turn it on for the
  "coolant critical" rule once you trust your sensor readings.
* **Screen → scenes.** A scene is a complete layout. Keep as many as you like (stats, a pure GIF,
  a minimal one), switch with **Show this now**, tick 2+ to **rotate** every N seconds, and pick an
  **alert scene** that takes over while any alert is active (and goes back when it clears).
  Switching scenes never writes to the SD card; only saving a scene does.
* **Screen → media.** Upload GIF/WebP/PNG/JPG (25 MB max) from the phone. **Full screen** on a file
  makes a one-widget scene out of it in one tap. Or add an **Image / GIF** widget anywhere: put it
  first in the list and it becomes an animated background behind your gauges.
* **Power-on intro.** When the power LED comes on (or the PC wakes from sleep) the panel plays
  the intro scene once, then hands over to your normal scene. The shipped `intro` scene uses the
  built-in **Power-on surge** animation (no files needed); swap in your own GIF any time. Length
  is automatic (one play of the GIF/surge) unless you set it. There's a short blank lead-in
  (1.5 s by default) because the panel powers up from SATA at the same instant and needs a moment
  to show a picture. Tune it with **Preview on screen**. The intro scene is decoded in advance
  while the PC is off, so it starts on time.
* **Sleep is detected.** ASUS boards blink the power LED in S3; two or more changes in 4 s =
  *asleep*. The intro doesn't replay on every blink, and the phone shows ASLEEP with a **Wake** button.
* **Screen care.** A saver scene for N seconds every M minutes, and/or **pixel shift** (the
  picture moves up to 3 px every 2 minutes). The panel is an LCD, so this is insurance against
  image retention, not burn-in, which is an OLED problem.
* **Show when** (every widget): always / PC on / no data / alert / no alert. For example, a
  warning GIF that only appears during an alert.
* **Zero 2 W limits, honestly:** GIFs are decoded once and held in RAM (a full-screen frame is
  2.4 MB). Each GIF widget has a RAM budget (48 MB default); longer animations get frames
  skipped evenly so timing stays right. Two big full-screen GIFs in one scene is about the limit.
  Video (MP4) isn't supported: the Zero can't decode it through pygame. Convert it to a GIF.
* Live preview, per-widget editor, raw JSON for theme/fps/size.
* **History lives on the PC, not the Pi.** The agent logs every sensor (1-minute avg/min/max
  for 30 days, hourly for 5 years) to `~/.local/share/pilot-light/history.db` on the PC's NVMe, one
  write a minute, only while the PC is on, and it flushes the last partial minute on shutdown.
  It logs *all* sensors, so a metric you map later already has history.
  The Pi keeps a **RAM-only** copy of its named metrics (48 h by default), so while the PC is
  off you can still see what happened before it went down. It's lost if the Pi loses power.
  The Pi's SD card only gets config saves and a few event rows a day (power on/off, alerts).
  The History tab says which copy you're looking at. CSV export works from either.

### Themes

![themes](docs/themes.png)

**Screen → Theme**: one tap re-skins every scene. The presets live in `pi/config/themes/`:

| Theme | Look | Inspired by |
|---|---|---|
| `pilot` | the default: clean, rounded, cyan/violet | |
| `tactical` | amber HUD, chamfered panels, corner brackets, scan grid, scanlines, segmented gauges | the Arkham games' detective mode |
| `knight` | cold steel-blue, hairline frames, condensed type, searchlight intro | The Dark Knight trilogy |
| `noir` | red/amber, typewriter labels, grime, CRT scanlines, heavy vignette | The Batman (2022) |
| `deco` | black and brass, double-ruled frames, sunburst, deco display type | Batman (1989) |

* **Tweaks** (JSON, on top of the preset): any key from a theme file, such as colours,
  `panel_style` (round / chamfer / outline / deco), `brackets`, `bg_style` (flat / grid / hex /
  sunburst / grime), `vignette`, `scanlines`, `gauge_style` / `bar_style` (arc|solid / segments),
  fonts, `label_prefix`, `label_spacing`, `intro` (bolt / searchlight).
* **Your own theme:** copy a preset into `/var/lib/pilot-light/themes/<name>.json`. It appears in
  the picker. A file with the same name as a shipped preset replaces it.
* **Fonts:** bundled in `pi/display/fonts/` (OFL / Apache licences alongside). Upload your own
  `.ttf` / `.otf` on the Media page and name it in `font`, `font_bold` or `font_label`.
* **Searchlight emblem:** the intro's `emblem` option projects any uploaded PNG (with
  transparency) as a silhouette in the light. **No DC artwork ships in this repo**: the bat-symbol
  is a trademark, so bring your own image for your own panel.
* **Cost on a Zero 2 W:** backgrounds are drawn once and cached. Scanlines plus vignette are one
  extra full-screen blend per frame, a few milliseconds, well inside the 50 ms budget at 20 fps.

### Write your own widget
Drop a `.py` file into `/var/lib/pilot-light/widgets/` and run `sudo systemctl restart pilot-light-display`.
See the docstring in `pi/display/pilot_widget.py`. A broken plugin shows a red box; it can't take
down the core.

---

## 5. Develop on the Mac (no Pi, no PC needed)

```bash
pip3 install pygame
python3 tools/mock_agent.py &                                   # fake PC on :9876
mkdir -p /tmp/pcp && echo '{"pc":{"host":"127.0.0.1"}}' > /tmp/pcp/settings.json
echo 'devpassword' | PILOTLIGHT_DATA=/tmp/pcp python3 pi/core/panel_core.py set-password --stdin
PILOTLIGHT_DATA=/tmp/pcp PILOTLIGHT_RUN=/tmp/pcp/run PILOTLIGHT_FAKE_GPIO=on PILOTLIGHT_PORT=8080 \
  python3 pi/core/panel_core.py serve &
PILOTLIGHT_CORE=http://127.0.0.1:8080 PILOTLIGHT_RUN=/tmp/pcp/run PILOTLIGHT_DATA=/tmp/pcp \
  python3 pi/display/panel_display.py --windowed
# phone UI: http://localhost:8080  (password: devpassword)
```

---

## 6. Troubleshooting

| Symptom | Check |
|---|---|
| Screen black / garbled | `cat /boot/firmware/cmdline.txt` has `video=HDMI-A-1:1024x600@60D`; `journalctl -u pilot-light-display` |
| "NO DATA" while PC is on | agent running? `systemctl --user status pilot-light-agent` on the PC; firewall; wrong token shows "HTTP 401" |
| Power on does nothing | opto polarity on PWR_SW; GPIO number is BCM, not the physical pin |
| PC state stuck ON/OFF | sense opto wiring (LED side polarity, 1 kΩ from red +5V); the Power tab shows what the Pi sees |
| Clean shutdown fails | the Events list shows SSH's error; re-run `setup-remote-shutdown.sh` (SteamOS updates can reset /etc) |

### Security
LAN only, by design. The web UI can switch your PC on and off: use a real password and
**never port-forward it**. Away from home, come in through your own VPN to the LAN.
The only thing that ever leaves the LAN is the optional ntfy alert (off by default); point
`ntfy_url` at a self-hosted ntfy on your LAN if you want even that to stay inside.
