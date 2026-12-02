# camwall for Home Assistant

This custom integration makes each camwall wall screen a Home Assistant
**media player**. You can play sounds and URLs on it, send text-to-speech
announcements to it, and set or mute its volume.

Requires Home Assistant 2025.4 or newer. It was tested with 2026.10.

## Install

1. Copy the folder `custom_components/camwall` into your Home Assistant
   configuration folder, so you end up with
   `config/custom_components/camwall/manifest.json`.
2. Restart Home Assistant.
3. Go to *Settings > Devices & services > Add integration*, search for
   **camwall**, and enter the camwall server's host and port (8080). Enter the
   access key only if "Require a key for HTTP triggers" is on in camwall's
   admin panel. (camwall only checks the key once an admin password is set.)

To change the host, port or key later, open the camwall entry and choose
*Reconfigure*. If the key changes on the camwall side, Home Assistant asks you
for the new key. Home Assistant recognises the server by its own id, so
adding the same camwall again under another address just updates the address.

## What you get

- A **camwall server** device.
- One device per wall screen, each with a media player such as
  `media_player.kitchen`. camwall profiles also appear as players; playing on
  a profile plays on all of its screens.
- Screens and profiles added in camwall appear on their own; deleted ones
  disappear right away.
- States: `playing`, `paused`, `idle`. An offline screen is `unavailable`.
- Attribute `audio_blocked: true` means the screen's browser is not allowed to
  play sound yet (see below).
- Playing on a screen fails with an error (visible in the UI and in automation
  traces) if no screen received it, or if the browser blocked the sound.

Changes arrive instantly from camwall's event stream. If the stream drops,
the integration checks camwall every 30 seconds until the stream is back.

## Examples

Doorbell chime using a camwall sound (pick one under *Media > Camwall sounds*
on the player, or use its id):

```yaml
automation:
  - alias: Doorbell chime on the wall
    triggers:
      - trigger: state
        entity_id: binary_sensor.front_door_ding
        to: "on"
    actions:
      - action: media_player.play_media
        target:
          entity_id: media_player.kitchen
        data:
          media_content_id: camwall://sound/doorbell
          media_content_type: sound
          extra:
            volume: 0.9   # this play only, times the screen's volume (optional)
```

Text-to-speech announcement (camwall pauses whatever is playing, speaks, then
resumes it):

```yaml
action: tts.speak
target:
  entity_id: tts.home_assistant_cloud   # your TTS engine
data:
  media_player_entity_id: media_player.kitchen
  message: Someone is at the front door
```

Volume:

```yaml
action: media_player.volume_set
target:
  entity_id: media_player.kitchen
data:
  volume_level: 0.4
```

Any `http(s)` URL to an audio file works, and so does media from *Media* in
Home Assistant.

## The screen must be able to reach Home Assistant

TTS and Home Assistant media are played by the **screen's browser**, which
downloads the audio from Home Assistant. So:

- Set *Settings > System > Network > Home Assistant URL > Local network* to an
  address the screens can reach, such as `http://192.168.1.10:8123`. Not
  `localhost`, and not a name the tablets cannot resolve.
- If Home Assistant is HTTPS-only with a self-signed certificate, the browser
  refuses the audio. Use a local `http://` address or a trusted certificate.

## Browser autoplay

Browsers do not play sound on a page nobody has touched. Until then, the
player shows `audio_blocked: true`. The first time this happens, Home
Assistant logs a warning and shows a repair notice. Fix it in one of these
ways:

- **Fully Kiosk Browser:** turn on *Web Content Settings > Autoplay Audio*
  (and *Autoplay Videos*).
- **Chrome in kiosk mode:** add the launch flag
  `--autoplay-policy=no-user-gesture-required`, for example
  `open -na "Google Chrome" --args --kiosk --autoplay-policy=no-user-gesture-required http://<server>:8080/`
- **Anything else:** tap the screen once after the page loads. Sound then
  works until the page is reloaded.

## Without this integration

If camwall is connected to MQTT, it also publishes a sound select, a stop
button and a volume number to Home Assistant. Those work without this
integration. Use this integration when you want real media players, TTS and
the media browser.

## Development

The client in `custom_components/camwall/api.py` uses only aiohttp. Run the
tests from this folder after `pip install pytest-homeassistant-custom-component`:
`pytest`.

`tests/test_live.py` runs against a real camwall (a simulated wall screen
answers the audio commands). Start camwall on a spare port with its own data
folder, then set `CAMWALL_LIVE_URL=http://127.0.0.1:<port>`. For the key tests,
also start one with an admin password and set `CAMWALL_LIVE_KEYED_URL` and
`CAMWALL_LIVE_KEYED_PASSWORD`. Without these, the live tests are skipped.
