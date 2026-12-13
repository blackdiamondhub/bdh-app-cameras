# Changelog

## 2.8.0b25

- PTZ preset buttons show the presets saved in Protect: their names on the tiles (chips with an
  ellipsis for long names) and their saved pictures in fullscreen under "Point the camera at".
  Protect's default name "Preset" reads "Preset N". A preset without a picture shows its number.
  A camera with no presets shows no row. Needs the NVR's local account (Settings -> NVRs);
  without one the chips read "Preset 1..4" as before.
- The preset where the camera is gets an amber highlight once the camera accepts the move. 30 s
  after the last tap it goes back to the preset at the camera's home position, or clears. A move
  that fails says "Couldn't move the camera. Try again." and keeps the old highlight.
- Pictures are fetched by the app through the events worker's existing Protect session (no extra
  logins), kept under /data, and served from the app's own endpoint with the same checks as
  moving the camera. They're refreshed when Protect's hash changes and revalidated with their ETag
  every refresh, so a re-saved preset shows its new picture within one refresh.
- Phones show the chips under the tile, wrapping, instead of on the video.
## 2.8.0b24

- Pop-ups keep trying to subscribe after any error (for example the hub restarting while the
  pop-up settings are read), whether it happens at app start, on a settings save or in the
  background retry. Before, an error other than unreadable settings ended the retry, and an error
  at start or on a save wasn't retried at all, so pop-ups stayed off until the next settings save
  or app restart.
- A trigger whose handler can't be registered is skipped and logged rather than retried, so no
  trigger ever gets a second handler.
- Pop-up subscription errors are logged by type only, never their text.