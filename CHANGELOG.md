# Changelog

## 2.8.0b24

- Pop-ups keep trying to subscribe after any error (for example the hub restarting while the
  pop-up settings are read), whether it happens at app start, on a settings save or in the
  background retry. Before, an error other than unreadable settings ended the retry, and an error
  at start or on a save wasn't retried at all, so pop-ups stayed off until the next settings save
  or app restart.
- A trigger whose handler can't be registered is skipped and logged rather than retried, so no
  trigger ever gets a second handler.
- Pop-up subscription errors are logged by type only, never their text.