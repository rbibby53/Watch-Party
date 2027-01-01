# Watch Party

A small self-hosted app for a group of friends to **collect**, **rank** and **pick** shows and movies to watch together.

1. **Suggest.** While a round is collecting, everyone searches (via Seerr, so posters and "already in Plex" come for free) and adds titles. Anything not found can be added by name.
2. **Rank.** When the admin clicks **Done**, everyone rates every title 1–10 on how much they want to watch it: one card at a time on a phone (keys 1–9, 0 = 10 on a keyboard). Ratings can be changed any time.
3. **Pick.** The dashboard asks **who's watching** and ranks the list for exactly those people:
   - *Best for this group*: average rating of the people present (a missing rating is estimated, shown as `~7`).
   - *Nobody hates it*: highest lowest-rating first.
   - *Most excited*: most 8–10 ratings first.
   Filter by movies/TV or "in Plex now". The choice of people is remembered per device.
4. **Currently watching.** Start a title with the people watching it, note where you're up to (S1E4), and mark it finished. Finished titles move to *Watched*.

The admin can open a new round at any time to collect more; earlier titles and ratings stay. An admin setting lets people rank suggestions while a round is still open.

Also: **groups** (set up by admins) to pick the people watching in one tap, **"wait for me" / "go ahead without me"** per title, Gravatar pictures, and a link-preview card for shared links. Missing ratings on the dashboard are estimated (shown as `~7`) from how others rated the title and how generous that person usually is.

## Sign-in

OpenID Connect (built for Authentik). `OIDC_ALLOWED_GROUP` limits who may sign in (also bind the application to that group in Authentik), and members of `OIDC_ADMIN_GROUP` are admins. The provider must send a `groups` claim (Authentik's default *profile* scope does).

On the Authentik OAuth2/OpenID provider:

- **Redirect URI:** `BASE_URL/auth/callback`.
- **Logout URI:** `BASE_URL/auth/backchannel-logout`, with **Logout method** *Back-channel* (Authentik 2025.8 or newer; optional). Authentik then tells the app when someone signs out of it, is deactivated, or has their session ended, and that person's sessions here end at once.

Groups are read at each sign-in, and sign-in is re-checked every `REAUTH_HOURS` (silent while the provider still knows the person), so someone taken out of the group loses access within a day even without the logout URI. The re-check waits for a page load, so a rating or a note being saved is never lost to it.

**Nicknames (optional).** When the provider sends a `nickname`, that is the name shown; admins also see the full name under Admin → People. Authentik's default *profile* mapping sends the username as `nickname`, which is ignored. To send a real one, set `nickname: Bobby` in the user's **Attributes**; under **Customization → Property Mappings** create a scope mapping with scope name `profile` and the default *profile* mapping's expression, changing its `nickname` line to `"nickname": request.user.attributes.get("nickname") or request.user.username,`; then select it on the provider in place of the default *profile* mapping.

**Sign out** ends the session here and at the provider (its end-session endpoint), then stays on a signed-out page until the person chooses to sign in again.

## Configuration

| Variable | Meaning |
|---|---|
| `BASE_URL` | Public URL, e.g. `https://watch.example.com` (no path). Callback is `BASE_URL/auth/callback`. |
| `SECRET_KEY` | 32+ random characters (`openssl rand -hex 32`). |
| `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | OIDC provider. |
| `OIDC_ALLOWED_GROUP`, `OIDC_ADMIN_GROUP` | Who may sign in / who is admin. |
| `OIDC_GROUPS_CLAIM` | Claim holding the group names (default `groups`). Authentik's default lists direct groups only; to count inherited groups, add a scope mapping returning `{"all_groups": [g.name for g in request.user.all_groups()]}`, request its scope in `OIDC_SCOPES`, and set this to `all_groups`. |
| `SEERR_URL`, `SEERR_API_KEY` | Seerr (Overseerr/Jellyseerr API) for search, posters and library status. |
| `SEERR_PUBLIC_URL` | Optional: shows admins a "Request in Seerr" link for titles not in the library. |
| `TIMEZONE` | IANA zone for dates and the backup hour. |
| `BACKUP_HOUR`, `BACKUP_KEEP` | Daily SQLite backup to `/data/backups` (default 03:00, keep 14). |
| `HOST`, `PORT` | Listen address (default `0.0.0.0:8000`); useful with host networking. |
| `REAUTH_HOURS` | Re-check sign-in (and group membership) at least this often, on the next page load; silent while the identity provider's session lives. Default 24, `0` = never. |
| `ANTHROPIC_API_KEY` | Optional. Turns on "Help us pick" on the dashboard, answered by Claude (see below). Empty = off, nothing is sent. |
| `ANTHROPIC_BASE_URL` | Optional: a gateway that holds the real key and a budget; `ANTHROPIC_API_KEY` is then that gateway's token for this app. |
| `CLAUDE_MODEL`, `CLAUDE_TIMEOUT`, `CLAUDE_DAILY_LIMIT` | Model (default `claude-haiku-5-5`), seconds to wait (45), and requests per day for the whole app (100, `0` = no limit). |
| `DEV_MODE` | `true` skips sign-in with a name picker. Local testing only. |

Data lives in `/data` (`watch-party.db` + `backups/`). The schema migrates itself on start.

## Development

```sh
pip install -r requirements-dev.txt
pytest -q
DEV_MODE=true SECRET_KEY=$(openssl rand -hex 32) DATA_DIR=./data uvicorn app.main:app --reload
```

### Releasing

Bump `VERSION`, add a section for it at the top of `CHANGELOG.md`, and merge to main. The image
workflow tags the image with the version (`X.Y.Z` and `X.Y`) as well as `latest`, then publishes
the GitHub release with that changelog section. A merge that leaves `VERSION` alone only updates
`latest`.

## Help us pick (optional, uses Claude)

With `ANTHROPIC_API_KEY` set, the dashboard gets a box: "Can't decide? Say what you feel like." Someone types
"short and funny, under two hours" (or nothing) and Claude picks up to three titles from the list for the people
chosen under "Who's watching?", each with a one-line reason. It respects the Movies/TV and "In Plex now" filters and
leaves out titles someone who isn't watching asked the group to wait for.

- The ranked list is unchanged and needs no AI. Without a key the box isn't on the page.
- **What is sent to Anthropic:** the titles on the list (name, year, genres, runtime, overview), the scores of the
  people watching as bare numbers, and what was typed. No names, e-mail addresses or account details.
- Claude can only choose titles the app sent; anything else in its answer is dropped.
- If Claude can't answer (no network, a spent budget, a refused key), people get one plain sentence and the helper
  is skipped for 5 to 30 minutes. `CLAUDE_DAILY_LIMIT` caps requests per day.
- A pick costs well under a cent on the default model.
