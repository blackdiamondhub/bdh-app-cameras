# Changelog

## 2.8.0b24

- Pop-ups keep retrying their subscriptions after any error (for example the hub restarting).
  Before, an error other than unreadable settings ended the retry and pop-ups stayed off until the
  next settings save or app restart. A subscribe that fails part way is undone, so a retry never
  subscribes a topic twice.
- Pop-up subscription errors are logged by type only, never their text.