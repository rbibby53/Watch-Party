# Changelog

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
