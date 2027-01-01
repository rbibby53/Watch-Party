# Changelog

## 1.3.0 — 2027-01-01

- **Help us pick (optional).** With `ANTHROPIC_API_KEY` set, the dashboard has a box where someone says what
  the group feels like ("short and funny, under two hours") and Claude picks up to three titles from the
  list for the people watching, each with a one-line reason. It follows the Movies/TV and "In Plex now"
  filters and skips titles an absent person asked the group to wait for. The ranked list is unchanged.
- Sent to Anthropic: the listed titles, the scores of the people watching as bare numbers, and what was
  typed. No names or account details. Without a key nothing is sent and the box isn't shown.
- `ANTHROPIC_BASE_URL` can point at a gateway that holds the real key and a budget. `CLAUDE_MODEL`
  (default `claude-haiku-5-5`), `CLAUDE_TIMEOUT`, `CLAUDE_DAILY_LIMIT`.
- New dependency: the `anthropic` SDK. It brings `httpx2`, which the sign-in library then uses; the sign-in
  tests now mock one layer lower so they cover either.

## 1.2.0 — 2026-12-27

- **Admin → People shows the full name beside a nickname**, so an admin can tell who is who. The full name
  comes from the sign-in provider and is filled in at each person's next sign-in, or within a day by the
  sign-in re-check. Everyone else only sees the nickname.
- README: how to send a nickname from Authentik.

## 1.1.0 — 2026-12-27

Sign-in

- **The sign-in provider can sign people out here** (OpenID Connect back-channel logout). Set the
  provider's Logout URI to `BASE_URL/auth/backchannel-logout`, method Back-channel (Authentik 2025.8
  or later). Signing out of the provider, or being deactivated there, then ends that person's
  sessions here at once. See the README.
- **Signing out stays signed out.** The signed-out page waits for "Sign in again" instead of
  forwarding straight back through the provider.
- **The daily re-check is gentler.** It happens when a page is opened, never under a button press or
  a background refresh, so nothing typed is lost. A sign-in not re-checked after twice `REAUTH_HOURS`
  ends.
- Sign-in problems say what happened in plain words (cancelled, took too long, provider not
  answering) and offer "Try again".
- A provider that sends groups as one name rather than a list is understood.

Pages

- An unknown address, a mistyped title link or a form with a field missing shows the app's error
  page in plain words instead of raw JSON. A refused form offers "Go back and fix it" with what was
  typed still there.
- Phones: buttons and controls are at least 44px tall, dashboard banners are one compact row,
  Admin → People fits the screen, posters open the title, and nothing scrolls sideways down to 320px.
- Text boxes have a visible border in both themes, red text-buttons are red again, rating rows line
  up, and a profile picture that fails to load shows initials.
- Keyboard and screen readers: focus rings the whole person pill or toggle, score pills say whose
  score they are, and Rank no longer opens with a focus ring on "1".
- Suggest: without Seerr, "Add a title by name" is the form; a title just added shows "Remove"
  straight away, and the admin's "Done, start ranking" count keeps up.

## 1.0.0 — 2026-12-27

First versioned release of Watch Party. Until now the only image tag was `latest`; this release adds
pinned tags:

```
ghcr.io/rbibby53/watch-party:1.0.0
ghcr.io/rbibby53/watch-party:1.0
```

- Sign-in: a person's preferred name (the OIDC `nickname` claim) is shown instead of their full name
  when the sign-in provider sends one. A `nickname` that is only the username (Authentik's default)
  is ignored.

See the README for features and setup.
