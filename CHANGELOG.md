# Changelog

## 2.8.0b26

- Pinch to zoom on the enlarged camera view and the doorbell pop-up, up to 4x. Two fingers zoom
  around the point between them and pan as they move; once zoomed, one finger drags the picture.
  Only the picture moves (a CSS transform, no new stream), and it can't be dragged past its edges.
  Letting go below 1.15x goes back to 1x. A "Reset zoom" pill (with the level on wide screens)
  replaces the clock while zoomed. While zoomed a tap does nothing; at 1x it closes as before.
  Closing, previous/next, a preset move, replay and the screensaver go back to 1x. Desktop: the
  wheel or a trackpad pinch zooms, and the mouse drags.
- Admins: with the time scrubber hidden, a pinch or drag now reaches the video (only a plain
  tap is swallowed to bring the scrubber back).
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
  (at most every 4 minutes, on the 5-minute camera-list refresh or when a page looks at the
  presets), so a re-saved preset shows its new picture within one refresh.
- Phones show the chips under the tile, wrapping, instead of on the video.
- On the video (hero tile, fullscreen, phone landscape fullscreen) the presets start hidden behind
  a "Views" button; a chevron hides them again. The choice is kept per camera in the browser and
  shared by the tile and fullscreen. On the wall display it goes back to hidden when the
  screensaver starts (needs the hub to tell apps about the screensaver). Phones in portrait show
  the presets in flow, with no toggle.
- Presets are read in the background (two at a time, at most every 20 s per camera, cancelled
  after 30 s), so a slow or failing Protect preset endpoint never holds up the camera list,
  streams or detections. Pictures are fetched together, each bounded. Pictures and lists of slots
  or cameras that are gone from Protect are deleted.
- An open page picks up re-saved pictures and renamed presets when the presets are shown again or
  fullscreen is entered.
- Taps on presets go one at a time: a second tap waits for the first move, and a failed move puts
  the highlight back on the last preset the camera accepted. The spinner shows over the button
  without changing its size. Long names wrap to two lines before "…". The crosshair glyph shows
  only on standalone preset buttons. Touch screens never show the hover chips on small tiles.
- Only Protect's exact default name "Preset" becomes "Preset N"; a name like "Preset 7" is kept.
- Preset pictures are always rechecked by the browser before use (no-cache with an ETag), so a
  permission change on a shared browser (an admin signing out of the wall) applies at once.
- Reopening the presets while the app is still reading Protect shows the result when the read
  ends, without a reload (the page asks again every 2 s while the row is in view). The row is
  rebuilt to Protect's slots: new presets appear, deleted ones go, and none means no row.
- While a move is on its way an amber ring runs round the button; the name stays readable.
- Hover chips on small tiles appear only after a mouse has moved over the page, never from a
  touch or a pen.

## 2.8.0b24

- Pop-ups keep trying to subscribe after any error (for example the hub restarting while the
  pop-up settings are read), whether it happens at app start, on a settings save or in the
  background retry. Before, an error other than unreadable settings ended the retry, and an error
  at start or on a save wasn't retried at all, so pop-ups stayed off until the next settings save
  or app restart.
- A trigger whose handler can't be registered is skipped and logged rather than retried, so no
  trigger ever gets a second handler.
- Pop-up subscription errors are logged by type only, never their text.