# camwall

A self-hosted camera wall for your own network. Wall screens (*devices*:
a tablet, a monitor on a Mac) each show a *profile*: a saved layout of camera
tiles you arrange in the admin panel. Each device is bound to one profile;
several devices can share a profile. Home Assistant can switch each profile
between the cameras, a single camera, and an idle page such as an Immich photo
slideshow, and can show small popups (for example a flashing "garage open"
icon) on top. Screens can also play sounds: a popup can ring one, and Home
Assistant can play sounds, URLs and text-to-speech on any screen (see
"Sounds and audio").

How the video works, in one paragraph: each camera's full-resolution stream is
pulled once and decoded once on the Intel GPU. Every tile on every screen then
gets its own hardware encoder, sized to that tile and steered by that screen's
connection: a small tile is sent at roughly its own size, and a screen on weak
Wi-Fi gets a gradually smaller picture instead of stuttering. No camera
sub-streams, no fixed quality ladder.

> **Not yet tested on real hardware.** The streaming part was written without
> access to the target machine or cameras; your first `docker compose up` is
> its first real run. Before adding cameras, run the self-test (one command,
> see "First run checklist"): it checks every GStreamer part camwall uses,
> encodes and decodes on the GPU, and plays a test stream through WebRTC.
> Please report what you had to change.

## Install on Unraid

1. In the Unraid terminal (the `>_` icon at the top right), download the
   template:

       curl -fsSL -o /boot/config/plugins/dockerMan/templates-user/my-camwall.xml https://raw.githubusercontent.com/daivikpatel9/camwall/main/unraid/camwall.xml

2. *Docker* tab > **Add Container** > *Template*: choose **camwall** (under
   *User templates*) > fill in **Admin password** > **Apply**. Unraid pulls
   `ghcr.io/daivikpatel9/camwall:latest` and starts it.
3. Run the self-test once in the terminal and fix anything marked `FAIL`
   (see "First run checklist"):

       docker exec camwall python3 /app/streamer/streamer.py --selftest

4. Open the admin panel from the camwall icon (*WebUI*), or
   `http://<server>:8080/admin`, and continue with step 5 of "Install" below.

Things to know on Unraid:

- **Intel GPU.** Unraid 6.10 and later load the Intel graphics driver (`i915`)
  by themselves when the hardware is there. Check in the terminal:
  `ls -la /dev/dri` must list `card0` and `renderD128`. If it does not (some
  newer CPUs), install the **Intel GPU TOP** plugin (by ich777, from the
  *Apps* tab): it loads the driver and adds `intel_gpu_top` to watch the
  GPU. The template passes `/dev/dri` to the container; camwall finds the
  device's group by itself.
- **Ports.** The container uses host networking, so ports **8080** (web) and
  **8443** (signalling) must be free on the server (8445 too, internally).
  Unraid's own web UI is on 80/443 by default, but other containers often
  use 8080 or 8443 (a UniFi controller uses both). If one does, change
  camwall's ports under *Show more settings* in the template (and the
  wall-screen addresses with them).
- **Data** is in `/mnt/user/appdata/camwall/data` (cameras with their
  passwords, MQTT, Ring sign-in, layouts). Back up that folder, e.g. with the
  *Appdata Backup* plugin. Keep it private: it holds secrets.
- **Updates.** *Docker* tab > *Check for Updates* compares the `latest` image
  with the published one; *apply update* pulls it and recreates the container
  with the same settings and data. Run the self-test again afterwards.
- **Admin password**: change it with *Edit* on the container (this signs
  everyone out). Files in the data folder belong to `nobody:users` (the
  template's `PUID` 99 / `PGID` 100).

## Requirements

- A Linux machine with Docker and Docker Compose, ideally with an Intel CPU
  that has integrated graphics (written for an i7-12700 / UHD 770). Without
  Intel graphics it runs in *Software* encoder mode, which costs about one CPU
  core per tile.
- Cameras with RTSP (Reolink works), and/or Ring cameras (see "Ring cameras").
- Wall devices with a modern browser (Fully Kiosk Browser on Android, Chrome,
  Safari, Firefox).
- Optional: an MQTT broker that Home Assistant uses (e.g. the Mosquitto add-on).

The image is based on Alpine Linux 3.23 (GStreamer 1.26, gst-plugins-rs 0.14).
Alpine 3.24 does not work yet: its GStreamer package lacks `webrtcbin`, which
the video needs (see the note at the top of the `Dockerfile`).

## Install

1. Copy this folder to the server, e.g. `/opt/camwall`.
2. Set the admin **username and password**, either in `config/config.toml`
   (`[admin]`; that is all the file holds; `chmod 600 config/config.toml`) or
   as environment variables in `docker-compose.yml` (`CAMWALL_ADMIN_USER`,
   `CAMWALL_ADMIN_PASSWORD`; the file is then optional). A variable that is
   set wins over the file. While the password is empty or still `change-me`,
   the admin pages are open to anyone on your network and show a warning.
3. Build and start: `docker compose up -d --build`. The build checks that every
   GStreamer part camwall needs is in the image and stops with a clear message
   if not. Or skip the build and use the prebuilt image
   `ghcr.io/daivikpatel9/camwall:latest` (see the comment in
   `docker-compose.yml`; update with `docker compose pull && docker compose up -d`).
   Watch the log once: `docker compose logs -f camwall`. With no
   cameras yet it says so and waits.

   Plain `docker run` works too:

       docker run -d --name camwall --network host --device /dev/dri \
         --restart unless-stopped -v /opt/camwall/data:/data \
         -e CAMWALL_ADMIN_PASSWORD='your-password' ghcr.io/daivikpatel9/camwall:latest
4. Run the self-test (see "First run checklist") and fix anything it marks
   `FAIL` before going on.
5. Open the admin panel `http://<server>:8080/admin` and sign in. The top bar
   has *Devices & profiles*, *Cameras*, *Popups*, *Sounds* and *Settings*.
   - **Cameras** page: add each camera (host and path, or the full RTSP
     address, with its username and password). **Test** connects to the camera
     and shows its codec and picture size before you save. Saved cameras start
     straight away; the log shows `receiving video` for each. The **Ring**
     section on the same page switches on Ring cameras (see "Ring cameras").
   - **Settings** page: **Home Assistant** (the MQTT link, optional, see
     below), **HTTP triggers** (an optional key for trigger URLs) and **Video
     quality** (a picture-quality slider; *Advanced* holds the encoder
     options, whose defaults suit an Intel GPU).
6. On the wall screen, open `http://<server>:8080/device` (the login page also
   has a **Use this screen as a display** button). It shows a short code and
   waits.
7. In the admin panel (*Devices & profiles*) the new screen appears with its
   size. Pick a profile for it: an existing one, or **New profile…** (created
   at that screen's size), and arrange the cameras with the live preview. The
   wall screen switches over immediately. You can assign another profile later
   without touching the screen.

   To give two screens the same starting layout that can then differ,
   **Duplicate** a profile: the copy is independent, and can be scaled to
   another screen's size.
8. With the MQTT link set up, a **Camwall** device appears in Home Assistant
   under *Settings > Devices & services > MQTT* within a minute. For real media
   players (sounds, text-to-speech) also install the custom integration (see
   "Sounds and audio").

### Where settings live, backups, starting over

- `config/config.toml` (optional): the admin login (`[admin]`), and
  optionally the ports in `[server]`. Nothing else. Restart camwall after
  editing it. The same can be set with environment variables, which win when
  set and not empty: `CAMWALL_ADMIN_USER` (default `admin`),
  `CAMWALL_ADMIN_PASSWORD`, `CAMWALL_WEB_PORT` (8080),
  `CAMWALL_SIGNALLING_PORT` (8443), `CAMWALL_HINT_PORT` (8445),
  `CAMWALL_SIGNALLING_URL`. Without the file camwall runs on the variables
  and defaults; a file that is not valid TOML stops camwall instead. `PUID` /
  `PGID` (optional) choose the user and group the services run as and that
  own `./data` (default: the image's user `camwall`, 1000).
- `./data`: everything you set in the admin panel. `data/settings.json` holds
  the cameras (including their RTSP passwords), the MQTT link (with its
  password) and the Ring options; it is readable only by its owner (mode
  0600). Profiles, device assignments, popups, sounds and the Ring sign-in are
  in the same folder. **Back up the `data` folder** to keep everything; it
  survives `docker compose down`, rebuilds and image updates.
- To start over with the settings, stop camwall and delete
  `data/settings.json`.
- Upgrading from a version that kept cameras, `[mqtt]`, `[ring]` and
  `[encoder]` in `config.toml`: on its first start camwall copies those tables
  into `data/settings.json`. After that only the admin panel counts; you can
  then remove those tables from `config.toml`.

Changes made in the admin panel apply within a few seconds without a restart:
an added camera starts, a removed one stops, an edited one restarts (and only
that one), and the MQTT and Ring links reconnect. Only *Video quality* needs a
restart (the Settings page says so and offers a **Restart** button). If a
settings change is invalid, camwall keeps running on the previous settings and
the Settings page lists what is wrong. Values camwall can fix up itself (for
example a Ring video host typed as a full address) are applied and listed as
warnings.

## First run checklist

Run this once after the first start (and after every image update):

    docker compose exec camwall python3 /app/streamer/streamer.py --selftest

It prints one `PASS` / `WARN` / `FAIL` line per check: the GStreamer elements,
properties and signals camwall uses, the GPU and its driver, a hardware
encode + decode with the settings camwall uses, and a test picture sent through
the whole WebRTC path to a test viewer inside the container. It takes about a
minute and does not disturb running walls.

Then check these, most likely problem first:

1. **The self-test or the log names a missing or failing encoder**
   (`STARTUP CHECK FAILED: configured encoder ...`, `error from vah264lpenc`,
   `rate-control 'cbr' not supported`). In *Settings > Video quality >
   Advanced* set *Encoder element override* to `vah264enc`, Save, Restart. If
   that fails too, choose *Encoder: Software*. See also "Checking Quick Sync"
   (HuC firmware).
2. **No GPU in the container** (`no /dev/dri/renderD*`, or `vah264dec is
   missing`). Check `devices:` in `docker-compose.yml` and that `/dev/dri`
   exists on the host; `docker compose exec camwall vainfo` must list an
   `Intel iHD driver`. On older Intel CPUs (before Broadwell) set
   `LIBVA_DRIVER_NAME: i965` in the compose file's `environment:` (that driver
   is not in the image, so use Software mode instead).
3. **Tiles stay black although the log says `viewer ... connected`.** The video
   travels over UDP between the server and the screen: a host firewall
   (`ufw`, `firewalld`) must allow UDP from your LAN, and the screen must be on
   the same network (not a guest VLAN). Port 8443/TCP must also be reachable
   from the screens.
4. **A camera never shows `receiving video`** (`no video within 30 s`). Use
   **Test** on the *Cameras* page: it tells wrong address, password, path or
   codec apart. Only H.264 and H.265 work.
5. **Video starts, then freezes or errors right after a viewer connects**
   (`error from vapostproc`, `not-negotiated`, `cannot link vah264dec`). Turn
   off *GPU memory hand-over* in *Settings > Video quality > Advanced*,
   Restart.
6. **Video fails with errors mentioning `configure-mitigation-caps`, or the
   picture size jumps oddly.** Turn off *Smooth resolution curve* there
   (webrtcsink then uses its own 360p/720p steps), Restart.
7. **H.265 cameras fail in hardware mode** (`vah265dec is missing`): set the
   camera to H.264, or use Software mode.
8. **Ring cameras**: see "Ring troubleshooting". The built-in Ring sign-in's
   live view is the least tested part; ring-mqtt is the safer way.

For more detail set `CAMWALL_DEBUG: "1"` (and, for GStreamer itself,
`GST_DEBUG: "2"`, or `"webrtcsink:5"` for the WebRTC part) in the compose
file's `environment:` and `docker compose up -d`.

## Checking Quick Sync

- The self-test does all of this for you.
- Inside the container: `docker compose exec camwall gst-inspect-1.0 va`
  lists the GPU elements. You need `vah264dec` (and `vah265dec` for H.265
  cameras), `vapostproc`, and the encoder (`vah264lpenc` by default, or the
  *Encoder element override*). `docker compose exec camwall vainfo` shows what
  the driver offers.
- On the host: `sudo intel_gpu_top` (package `intel-gpu-tools`). With tiles
  open, the *Video* engine should be busy and the CPU mostly idle.
- The camwall log names the encoder it actually uses:
  `[cam:driveway] webrtcsink selected encoder: vah264lpenc`.

If the encoder is missing or fails, set *Encoder element override* in
*Settings > Video quality > Advanced*: `vah264lpenc` (low-power, the default)
or `vah264enc`, then restart camwall from that page. (If the startup check
fails, camwall keeps the admin panel running without video, so you can fix
this there.) On some Intel systems the low-power encoder only does
constant-bitrate encoding when the GPU's HuC firmware is loaded;
`sudo dmesg | grep -i huc` should say it is authenticated. If not, add the
kernel option `i915.enable_guc=2` or use `vah264enc`.

## Wall devices

Start URL for a kiosk app: `http://<server>:8080/device`. A device that is
already registered is sent straight to its profile. (The plain server address
works too once the screen is registered, but if the browser's storage is ever
wiped it lands on the admin login page instead of being recognised.)

A fixed address for each wall device (a DHCP reservation in your router) is
optional, but tidy: camwall recognises devices by their network (MAC) address
as well, see "Surviving restarts".

**Fully Kiosk Browser (Android tablet):**
- *Web Content > Start URL*: `http://<server>:8080/device`
- *Web Content Settings > Autoplay Audio* (and *Autoplay Videos*): on, so the
  screen may play sounds
- *Device Management > Launch on Boot*: on
- *Device Management > Keep Screen On*: on
- *Web Auto Reload > Auto Reload after Page Error*: e.g. 30 seconds
- *Web Auto Reload > Auto Reload on Network Reconnect*: on

**Chrome in kiosk mode (Mac + monitor):**

    open -na "Google Chrome" --args --kiosk --autoplay-policy=no-user-gesture-required http://<server>:8080/device

(`--autoplay-policy=...` lets the screen play sounds without a tap.) Chrome
has no built-in "retry after error" setting without extensions. So that a Mac
that boots before the server does not sit on an error page, start Chrome from
a small script that waits for camwall, and add it to *System Settings >
General > Login Items* (e.g. saved as an Automator application):

    #!/bin/sh
    until curl -fs -o /dev/null http://<server>:8080/device; do sleep 5; done
    open -na "Google Chrome" --args --kiosk --autoplay-policy=no-user-gesture-required http://<server>:8080/device

Also turn off display sleep (*System Settings > Lock Screen*).

**Home Assistant dashboard:** a *Webpage* (iframe) card with the profile's
permanent link `http://<server>:8080/d/<name>` (browsers may block storage
inside iframes, so device registration is not used there). This only works
if you open Home Assistant over plain `http://`; see Known limits.

## Idle page: Immich Kiosk

Uncomment the `immich-kiosk` service in `docker-compose.yml`, fill in your
Immich address and an API key (Immich: *Account settings > API keys*), and run
`docker compose up -d`. Then in camwall's admin panel set the profile's idle
page to `http://<server>:3000`. Immich Kiosk's own options (duration, clock,
albums) are `KIOSK_...` environment variables; see its documentation.

## Ring cameras

Ring cameras show up in camwall by themselves, named as in the Ring app, with
no RTSP links to copy. There are two ways in, and you can switch on either or
both in the **Ring** section of the admin panel's *Cameras* page (**Save Ring
settings**; they apply at once):

| | **A. Through ring-mqtt** | **B. camwall's own Ring sign-in** |
|---|---|---|
| Switch | *Discover Ring cameras from ring-mqtt* | *Built-in Ring sign-in* |
| You need | ring-mqtt (e.g. the Home Assistant add-on) on the same MQTT broker as camwall's Home Assistant link | Your Ring e-mail, password and a 2FA code, once |
| Video path | Ring cloud → ring-mqtt → camwall (RTSP) | Ring cloud → camwall (WebRTC) |
| Status | The well-trodden path | **Experimental**: the live view is untested against real Ring cameras |
| Snapshots | Whatever ring-mqtt publishes (wired cameras every 30 s by default) | camwall asks Ring: wired cameras every 60 s, battery cameras rarely |

**Which one?** If you already run ring-mqtt, use **A**. Use **B** if you don't
run ring-mqtt and don't want to. With both on, a camera that both know is
listed once, through ring-mqtt; B then only fills in cameras ring-mqtt doesn't
know about.

Under *ring-mqtt video address* the section also has a *Video host override*
and *Port*, needed only when camwall cannot work out where ring-mqtt's video
is (see A below). The remaining Ring options exist only in the `ring` section
of `data/settings.json` (edit it with camwall stopped): `idle_stop_seconds`
(20: how long after the last viewer a Ring stream stops), `snapshot_seconds`
(60, B only; 0 = off, otherwise at least 30), `battery_snapshot_seconds`
(0 = one still when there is none, otherwise at least 600; each one wakes the
camera), `exclude` (camera names or ids to hide, e.g. a Chime), `prefer`
(`mqtt` or `direct`, for cameras both ways know), `mqtt_topic` (ring-mqtt's
`ring_topic`, default `ring`), and `rtsp_user` / `rtsp_password` (only if
ring-mqtt has `livestream_user` / `livestream_pass` and camwall did not pick
them up).

Each Ring camera gets the id `ring_<its Ring device id>` (e.g.
`ring_5c475e0a1b2c`), which stays the same across restarts and renames, so
layouts and `camera:ring_...` switching in Home Assistant keep working.

### What Ring itself imposes

- **Everything goes through Ring's cloud**, even on your own network: you
  need internet access, and video is a little behind real time.
- **Ring cameras only stream while someone watches.** camwall starts a Ring
  stream when a wall page shows that camera and stops it about 20 s
  (*idle stop*) after the last page stopped showing it. The first
  picture takes **roughly 3-10 seconds**; until then the tile shows the latest
  snapshot (where available).
- **Ring ends every live view after about 10 minutes** (sometimes sooner).
  camwall notices and reconnects straight away while the camera is still on
  screen, so expect a short freeze every ~10 minutes, not a black tile.
- **Battery cameras** drain quickly when streamed. Don't leave one on a wall
  screen all day. Battery cameras also cannot take a snapshot while they are
  streaming, and every snapshot wakes them, so camwall (B) takes at most one
  still of a battery camera unless you set a battery snapshot interval
  (600 s or more).
- Streaming continuously can also keep wired cameras warm. Ring says nothing
  official about it, but ring-mqtt's author warns against 24/7 streaming.

### A: Setup with the ring-mqtt Home Assistant add-on

1. In Home Assistant: *Settings > Add-ons > Ring-MQTT with Video Streaming >
   Configuration*. Under **Network**, give the RTSP port `8554/tcp` a host
   port (type `8554`) and save; restart the add-on. By default the add-on
   does not publish this port, and camwall cannot reach the video without it.
   (If you set `livestream_user`/`livestream_pass` there, camwall picks them
   up automatically.)
2. In camwall's admin panel, *Settings > Home Assistant*: the MQTT link must
   be on and point at the same broker (with the Mosquitto add-on: the Home
   Assistant machine's IP). Then on the *Cameras* page, Ring section: switch on
   **Discover Ring cameras from ring-mqtt** and **Save Ring settings**. (With
   the MQTT link off, Ring via ring-mqtt stays inactive and the Ring section
   says so.)
3. **Restart the ring-mqtt add-on once**.
   ring-mqtt does not keep its announcements on the broker; it re-sends them
   when it starts and after Home Assistant restarts. camwall remembers what it
   learnt (`data/ring_mqtt_cache.json`), so this is a one-time step.
4. The log lists each camera with the RTSP address camwall will use:
   `ring-mqtt: camera ring_5c475e0a1b2c 'Front Door': rtsp://192.168.1.10:8554/5c475e0a1b2c_live (MQTT broker host ...)`.

Why the address is worked out like this: the add-on announces the video
address with its internal container name (like `03cabcc9-ring-mqtt`), which
only works inside Home Assistant. camwall uses the announced address if it
can resolve it, otherwise the MQTT broker's address (the Home Assistant
machine). If ring-mqtt runs somewhere else (or as a plain Docker container on
another machine: it then announces its container's internal IP), set *Video
host override* (and *Port*, if you mapped another one).

Running ring-mqtt yourself instead of as an add-on: see the commented
`ring-mqtt` service in `docker-compose.yml`.

### B: Setup with camwall's own Ring sign-in

1. Admin panel, *Cameras* page, Ring section: switch on **Built-in Ring
   sign-in** and **Save Ring settings**.
2. In the same section, enter your Ring e-mail and password (**Sign in to
   Ring**), then the verification code Ring sends you. The password is only
   passed on to Ring for this sign-in (kept in memory until you enter the
   code, at most 10 minutes) and is never saved or logged.
3. The cameras appear within a few seconds. camwall keeps a **refresh token**
   in `data/ring_token.json` (readable only by its owner) and renews it by
   itself.

**That token grants full access to your Ring account** (live video, history,
settings) to whoever has the file. Keep `./data` private and out of backups
you share. To revoke it: Ring app > menu (☰) > **Control Center** >
**Authorized Client Devices**, remove the entry for camwall (or *Remove all*;
changing your Ring password also signs out every device). **Sign out** in
camwall's admin panel deletes the token file but does not remove the entry in
Ring's list; do both if you stop using it.

B needs outgoing UDP to the internet (WebRTC, like the Ring app itself). The
live view is received by GStreamer's `webrtcbin` with the same kind of offer
Home Assistant's Ring integration sends (receive-only audio + H.264 video).

### Ring troubleshooting

`docker compose logs -f camwall`; Ring lines start with `ring-mqtt:`,
`ring:` or `[cam:ring_...]`.

| Log message | What to do |
|---|---|
| `ring-mqtt: cannot reach broker ...; retrying` / `connection to the broker refused` | Check the broker host, username and password in *Settings > Home Assistant*. RTSP cameras keep working meanwhile. |
| `ring-mqtt: inactive: Home Assistant MQTT is turned off` | Switch on the MQTT link in *Settings > Home Assistant*, or switch off ring-mqtt in the Ring section of the *Cameras* page. |
| `ring-mqtt: no Ring cameras known yet ...` | Restart the ring-mqtt add-on once (step 3 above). Check the topic matches ring-mqtt's `ring_topic` (default `ring`). |
| `[cam:ring_...] no video within 45 s (ring-mqtt's RTSP server unreachable ...)` | The RTSP port is not published (step 1), or the address in the `ring-mqtt: camera ...` line is wrong: set *Video host override* / *Port*. Try the address from that line with *Add camera > Full URL > Test* (don't save it), or in VLC. |
| `[cam:ring_...] ... after N s (session limit); reconnecting` | Normal: Ring's ~10 minute limit. |
| `[cam:ring_...] stopping: no viewer for 20 s` | Normal: nobody shows the camera any more. |
| `ring: Ring asks for a verification code` | Enter the code in the Ring section of the *Cameras* page. |
| `ring: Ring did not accept the e-mail address or password` | Re-enter them; the Ring app must be able to sign in with the same. |
| `ring: Ring no longer accepts camwall's saved sign-in ...` | The token was revoked or expired: sign in again in the admin panel. |
| `ring: cannot reach Ring: ...; retrying in N s` | Internet or Ring outage; retries by itself (up to every 10 minutes). |
| `ring: the ring_doorbell Python package is missing` | The image was built without it: `docker compose build --no-cache`. |
| `[cam:ring_...] Ring live view not possible: not signed in to Ring` | Sign in (B), or turn B off. |
| `[cam:ring_...] WebRTC connection to Ring failed (ICE)` | Outgoing UDP is blocked by a firewall; allow it, or use A. |
| `[cam:ring_...] Ring closed the live view (...)` soon after starting | Ring refused the live view (camera offline, or too many viewers in the Ring app at once). Retries by itself. |
| `camera id ring_... is already used by a camera on the Cameras page` | One of your own cameras uses that id (probably an old hand-made entry for the same Ring camera): delete it and add it again with another id. |

The Ring section of the *Cameras* page shows the state of both Ring links:
broker connected, signed in, waiting for a code, last error.

### Ring options, waking and stills

- **Global** (Ring section of the *Cameras* page): preferred source (ring-mqtt
  or built-in), automatic fallback to the other source after N failures, idle
  stop, snapshot intervals (mains / battery), cameras to include or exclude,
  STUN server (empty = Ring's own Kinesis STUN server), battery wake limits
  (minimum gap between wakes, maximum live seconds per hour).
- **Per camera** (⋯ > *Options*): name, source, on demand vs always on
  (always on drains batteries), live-view test with timed stages, new
  snapshot, wake / retry / stop, live statistics, device info (battery, Wi-Fi),
  light, siren (asks first) and motion detection.
- Battery cameras are only woken when a visible screen shows them ("waking…"
  on the tile; slow wakes are tolerated) and released when the page is hidden,
  idle or closed. They are never woken just for a still: camwall uses the
  picture Ring already stores (motion events, the Ring app's *Snapshot
  Capture*) unless you opt in to a battery snapshot interval (minimum 10 min).
- Built-in live view now offers separate (non-bundled) audio/video lines,
  like ring-client-api; the previous bundled offer could make Ring reject the
  video line for every camera.

### Still pictures (all cameras)

Every camera keeps its latest still under `<data>/snapshots/` (survives
restarts). The wall shows it at once and fades the live video in over it, and
falls back to it with a small badge (waking / reconnecting / offline, age when
old) whenever video stops. Sources: frames sampled from live video (default
every 10 s), Ring's stored pictures, or an HTTP snapshot address per RTSP
camera (`reolink` builds Reolink's `cmd=Snap` address from the RTSP URL;
credentials stay on the server). Settings: *Settings > Still pictures* and
*Still picture* in each camera's form (source, interval, off, *Test snapshot*).

## Diagnostics and Health

- Camera cards and wall tiles show *why* a camera fails (wrong password,
  camera offline, Ring refused, …), the failure count and "retrying in N s",
  with *Retry now*; saved RTSP cameras have *Test* using the stored password.
  RTSP passwords with `@ : / # ? % &` or spaces are encoded once automatically.
- *Settings > Diagnostics*: recent log lines of both services (passwords,
  tokens and Ring credentials are removed), camera filter, copy, and *Run
  self-test* (builds its own test pipelines; running cameras are untouched).
- *Health* page: per-camera ingest (fps, bitrate, gaps, stalls, keyframes),
  server CPU / RAM / GPU, what each wall screen reports (decoded and dropped
  frames, jitter), plain-language verdicts on which side misbehaves, and *Copy
  debug report*. GPU busy % needs `intel_gpu_top` and the `PERFMON`
  capability (see `docker-compose.yml`); without it the GPU column is blank.
- Home Assistant (MQTT) also gets per-camera state, battery, Wi-Fi and last
  error sensors, *Wake* / *Retry* buttons, and server CPU / GPU sensors.

## Home Assistant (MQTT)

Set up the link in *Settings > Home Assistant*: switch it on, the broker's
address (with the Mosquitto add-on: the Home Assistant machine's IP; use
`127.0.0.1` if camwall runs on that same machine), port (1883), and a Home
Assistant user or Mosquitto login. The discovery prefix (`homeassistant`) and
base topic (`camwall`) rarely need changing. camwall then creates these
entities on the **Camwall** device (exact names: check the device page):

- `select.camwall_<profile>_view`: what the profile shows. Options:
  `default`, `cameras`, `idle`, and `camera:<id>` for each camera.
- `binary_sensor.camwall_<profile>_online`: on while at least one wall
  device is showing that profile.
- `switch.camwall_<popup>`: one per popup.
- Per wall screen: `select.camwall_<screen>_play_sound`,
  `button.camwall_<screen>_stop_sound`, `number.camwall_<screen>_volume`,
  `text.camwall_<screen>_play_url` and `sensor.camwall_<screen>_audio`.

Plain switching uses the select:

```yaml
action: select.select_option
target:
  entity_id: select.camwall_kitchen_view
data:
  option: cameras
```

Timed switching (go back to the default view after N seconds) uses
`mqtt.publish` to the profile's command topic. `all` targets every profile:

```yaml
action: mqtt.publish
data:
  topic: camwall/display/kitchen/show/set     # or camwall/display/all/show/set
  payload: '{"show": "cameras", "seconds": 90}'
```

Popups are switches: `switch.turn_on` / `switch.turn_off`. For a popup that
turns itself off, publish `{"state": "ON", "seconds": 30}` to
`camwall/popup/<popup id>/set`.

Example, garage door popup:

```yaml
automation:
  - alias: Garage popup
    triggers:
      - trigger: state
        entity_id: cover.garage_door
    actions:
      - action: "switch.turn_{{ 'on' if trigger.to_state.state == 'open' else 'off' }}"
        target:
          entity_id: switch.camwall_garage_open
```

### Replacing browser_mod

Before:

```yaml
action: browser_mod.navigate
data:
  browser_id: kitchen_tablet
  path: /dashboard-cameras/0
```

After, a plain switch:

```yaml
action: select.select_option
target:
  entity_id: select.camwall_kitchen_view
data:
  option: cameras
```

Common patterns:

```yaml
# Motion: show the cameras for 90 s, then fall back by itself. No "motion
# cleared" automation needed; a new trigger simply restarts the 90 s.
- alias: Motion shows cameras
  triggers:
    - trigger: state
      entity_id: binary_sensor.driveway_motion
      to: "on"
  actions:
    - action: mqtt.publish
      data:
        topic: camwall/display/kitchen/show/set
        payload: '{"show": "cameras", "seconds": 90}'

# Doorbell: one camera full screen on every profile for 2 minutes.
- alias: Doorbell shows front door
  triggers:
    - trigger: state
      entity_id: binary_sensor.front_door_ding
      to: "on"
  actions:
    - action: mqtt.publish
      data:
        topic: camwall/display/all/show/set
        payload: '{"show": "camera:frontdoor", "seconds": 120}'

# Manual return to the normal view:
#   action: select.select_option, option: default
```

## Without MQTT (HTTP API)

The same control over plain HTTP. `<name>` is a profile name, or `all`
(the API paths still say `displays` and permanent links are still
`/d/<name>`; both mean profiles). If *Require a key for HTTP triggers* is on
(*Settings > HTTP triggers*), add `?key=...` or an `X-Camwall-Key` header.

- `POST /api/displays/<name>/show` with JSON
  `{"show": "cameras" | "idle" | "camera:<id>" | "default", "seconds": 60}`
  (`seconds` optional). Or as a plain URL:
  `GET /api/displays/<name>/show?show=cameras&seconds=60`.
- `GET /api/displays/<name>/state` returns
  `{"show", "effective", "seconds_left", "viewers"}` (`viewers` = wall
  devices currently showing it). `GET /api/status` returns this for every
  profile, plus the popups.
- `POST` or `GET /api/popups/<id>/on`, `/off`, `/toggle`, optionally with
  `?seconds=30` and `?display=kitchen`.
- `POST /api/audio/players/<player|all>/play` with `{"sound": "<sound id>"}`;
  also `/stop`, `/pause`, `/resume`, `/volume` (`GET /api/audio/players`
  lists the players).

```yaml
rest_command:
  camwall_show:
    url: "http://192.168.1.20:8080/api/displays/{{ display }}/show"
    method: POST
    content_type: "application/json"
    payload: >-
      {"show": "{{ show }}"{% if seconds is defined %}, "seconds": {{ seconds }}{% endif %}}
  camwall_popup:
    url: "http://192.168.1.20:8080/api/popups/{{ popup }}/{{ state }}"
    method: POST

rest:
  - resource: http://192.168.1.20:8080/api/status
    scan_interval: 15
    sensor:
      - name: Kitchen wall
        value_template: "{{ value_json.displays.kitchen.effective }}"
    binary_sensor:
      - name: Kitchen wall online
        device_class: connectivity
        value_template: "{{ value_json.displays.kitchen.viewers > 0 }}"
      - name: Garage popup on
        value_template: >-
          {{ (value_json.popups | selectattr('id', 'eq', 'garage') | first).on }}

template:
  - switch:
      - name: Garage popup
        state: "{{ is_state('binary_sensor.garage_popup_on', 'on') }}"
        turn_on:
          - action: rest_command.camwall_popup
            data: { popup: garage, state: "on" }
        turn_off:
          - action: rest_command.camwall_popup
            data: { popup: garage, state: "off" }
```

Used in an automation:
`action: rest_command.camwall_show` with
`data: {display: kitchen, show: cameras, seconds: 90}`.

## Popups

Popups are small overlays (icon, text, colour, optional flashing, a corner
and size) shown over both the camera wall and the idle page. Define them on
the *Popups* page: which profiles show them, an optional default auto-off
time, and optionally a sound that rings when the popup turns on (once, or
repeated every N seconds). Turn them on and off from Home Assistant as above.
Their on/off state is saved and survives a restart.

## Sounds and audio

Camera audio is not streamed (the video is silent), but every wall screen is
an audio player:

- The *Sounds* page holds your sound library (MP3, WAV, OGG or M4A/AAC up to
  10 MB) and lists the screens' audio players.
- Popups can ring a sound (see above).
- Home Assistant over MQTT: the per-screen *play sound*, *stop sound*,
  *volume* and *play URL* entities listed above. Over HTTP: see "Without
  MQTT".
- **Home Assistant custom integration** (folder `homeassistant/`): makes each
  screen (and each profile) a real `media_player`, with text-to-speech, the
  media browser and volume. Install and examples:
  [homeassistant/README.md](homeassistant/README.md).

Browsers only play sound once allowed: turn on autoplay in the kiosk browser
(see "Wall devices"), or tap the screen once after it loads.

## Surviving restarts

- The container restarts by itself (`restart: unless-stopped`), also after a
  server reboot. A camera that is offline is retried forever (at most a minute
  apart) without holding up the others or the web pages.
- Open wall pages reconnect by themselves after a camwall restart.
- After a restart every profile shows its default view; timed switches are
  not remembered (by design). Popups keep their on/off state.

How a device is remembered: its profile assignment is saved on the server,
so device reboots and server restarts change nothing. To recognise the device
itself, camwall tries in this order:

1. The identity saved in that browser (a cookie and local storage).
2. If that was wiped: the device's network (MAC) address, which camwall reads
   from the server's network table. This works even if the device's IP
   address changed.
3. If no MAC address can be read: the same IP address, browser and screen
   size, when exactly one offline device matches.
4. Otherwise it shows up as a new device and needs one click in the admin
   panel to reassign.

The MAC lookup only works when the device is on the same network as the
server: not across a router or a separate VLAN, and not through a reverse
proxy. Phones and tablets use a randomised "private" Wi-Fi MAC by default;
on Android and iOS it normally stays the same for a given Wi-Fi network, so
this still works. If a device is set to change it regularly, turn that off
for your Wi-Fi network: on Android, the network's settings > *Privacy* >
*Use device MAC* (wording varies a little by maker); on an iPhone or iPad,
the network's (i) page > *Private Wi-Fi Address* set to *Off* or *Fixed*.
Amazon Fire tablets may not offer the setting at all.

For a screen that must never be affected, even by a storage wipe, and for Home
Assistant iframes, use the profile's permanent link
`http://<server>:8080/d/<name>` as the start URL: it identifies the profile
by the URL alone. Profiles cannot be renamed, so that link stays valid; to
rename, create a new profile and update the link.

The one case a page cannot fix is a wall device that boots before the server
answers: the browser then shows its own error page. The Fully Kiosk
auto-reload settings and the Mac start-up script above cover that.

## Testing helpers

- `docker compose exec camwall python3 /app/streamer/streamer.py --selftest`:
  see "First run checklist" (`--no-e2e` skips the WebRTC test).
- `http://<server>:8080/d/<name>?stats=1` (any profile URL): overlay with each
  tile's live resolution and bitrate.
- `http://<server>:8080/d/<name>?demo=1`: fake video, for arranging layouts
  without loading the cameras.

## Prebuilt image (maintainers)

`.github/workflows/docker.yml` runs the unit tests
(`python -m unittest discover -s streamer`, `python web/tests/test_envconfig.py`)
and then builds the image. A push to `main` publishes
`ghcr.io/daivikpatel9/camwall:latest` and `:<short commit sha>`; a tag such as
`v1.2.3` publishes `:1.2.3` and `:1.2`. Pull requests only build.

GitHub's documentation is not consistent about whether a new container
package published from a public repository starts public or private. After
the first run, check with `docker logout ghcr.io` and
`docker pull ghcr.io/daivikpatel9/camwall:latest`. If that is denied, make it
public once: your profile > **Packages** > **camwall** > **Package
settings** > *Danger Zone* > **Change visibility** > Public (this cannot be
undone). Unraid and anonymous `docker pull` need it public.

## Known limits

- No camera audio (screens can play sounds, see "Sounds and audio").
- Plain HTTP on your own network. If Home Assistant is opened over HTTPS, the
  browser blocks an `http://` iframe: put camwall behind an HTTPS reverse
  proxy for both the page and the signalling WebSocket (port 8443), and set
  `signalling_url` in `[server]` (or `CAMWALL_SIGNALLING_URL`) to the proxied
  `wss://` address.
- **Limited authentication.** The admin login (`[admin]` in `config.toml`, or
  `CAMWALL_ADMIN_PASSWORD`)
  protects the admin pages and the settings. The wall-screen pages and the
  Home Assistant trigger URLs (`/api/displays/...`, `/api/popups/...`,
  `/api/audio/...`) stay open to anyone on your network unless you turn on
  *Require a key for HTTP triggers* in *Settings > HTTP triggers*. Never
  expose camwall to the internet.
- Ring cameras work only as well as Ring's cloud (and ring-mqtt) allow:
  on-demand only, a few seconds to start, a reconnect every ~10 minutes, and
  battery models drain if watched continuously. See "Ring cameras".
- Ports: 8080/TCP (web), 8443/TCP (signalling; the wall screens connect to it
  directly), 8445/TCP (internal, localhost only), and random UDP ports for the
  video itself. A host firewall must allow UDP from your LAN.

## Troubleshooting

Logs: `docker compose logs -f camwall`. For more detail set `CAMWALL_DEBUG: "1"`
in `docker-compose.yml` and `docker compose up -d`. Start with the self-test
and the "First run checklist".

| Log message | What to do |
|---|---|
| `STARTUP CHECK FAILED: configured encoder 'vah264lpenc' is not available` | In *Settings > Video quality > Advanced* set *Encoder element override* to one the message lists, usually `vah264enc`, then Restart from that page. Until then camwall runs without video (`NO VIDEO (startup check failed)`), but the admin panel works. |
| `STARTUP CHECK FAILED: ... no /dev/dri/renderD*` | GPU not passed through: check `devices:` in the compose file and that `/dev/dri` exists on the host. Or choose *Encoder: Software* in *Settings > Video quality > Advanced*. |
| `STARTUP CHECK FAILED: GStreamer element 'vah264dec' is missing` | The GPU driver did not load. Run `docker compose exec camwall vainfo`. |
| `STARTUP CHECK FAILED: GStreamer element 'webrtcbin' is missing` | The image was built on a base without `webrtcbin` (e.g. Alpine 3.24): keep the Dockerfile's `FROM alpine:3.23`. |
| `no cameras yet: add them on the admin panel's Cameras page` | A new install: add cameras on the *Cameras* page. |
| `settings: settings.json has N problem(s); keeping the previous settings: ...` | A change was rejected; the Settings page lists the fields. Everything keeps running as before. |
| `settings: video quality / encoder settings changed; they take effect after a restart` | Use the Restart button on the Settings page (or `docker compose restart`). |
| `[cam:x] no video within 30 s` | Wrong URL or password, camera offline, or RTSP disabled on the camera. **Test** on the *Cameras* page tells which. It keeps retrying. |
| `[cam:x] stalled: no frames for 10 s` | The camera stopped sending (reboot, Wi-Fi). Restarts by itself. |
| `[cam:x] camera sends ... only H.264 and H.265 are supported` | Switch the camera's encoding to H.264 or H.265. |
| `[cam:x] cannot link vah264dec to capsfilter` | Turn off *GPU memory hand-over*, Restart. |
| `cannot reach the signalling server` | Normally only right after start; it retries. If it repeats, check nothing else uses port 8443. |
| `webrtcsink is using X, not the configured Y` | Report it; the encoder choice was not applied. |
| `error from vah264lpenc...` or `error from vapostproc...` | In *Settings > Video quality > Advanced* try the `vah264enc` encoder, then turn off *GPU memory hand-over*; Restart after each. |
| `viewer ... connected: cap ...` but the tile stays black | Usually a firewall blocking UDP, or the wall device on another network/VLAN. |
| A wall screen shows a code instead of its profile | Its browser data was wiped and it could not be matched; assign it again in the admin panel. |
| `mqtt: connection to ... refused: ... not authorised` | Wrong MQTT username or password in *Settings > Home Assistant*. |
| `mqtt: cannot reach broker ...; retrying` | Wrong host or port in *Settings > Home Assistant*, or the broker is down. |

The admin panel shows whether the MQTT link is connected. Camera addresses
in the log are shortened to host and path; passwords never appear there.
