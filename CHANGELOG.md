# Changelog

## 0.4.1

- Staircase relay button, based on #11 by @fran33git. One button is added for
  each app-visible `light` / `Staircase` module (the star key). The name follows
  the Door Entry custom name and falls back to `Staircase` when none is set.
  The relay is pulsed with `light.setStatus` over the existing SIP session and
  is never retried automatically, because a second pulse can stop or reverse a
  moving gate. Other Door Entry homepage commands are not exposed.
