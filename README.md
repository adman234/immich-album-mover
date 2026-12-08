# Immich album mover

Keeps each photo in only the album it was put into most recently.

The Immich phone app can sync phone folders to Immich albums, but it only ever *adds* photos to albums. If you take a photo (it lands in **Camera**), then move it on the phone to **Dogs** and later to **Docs**, Immich shows it in all three albums. This add-on notices that and takes it out of **Camera** and **Dogs**, so Immich matches your phone: the photo is only in **Docs**.

Photos are never deleted, only removed from albums.

## How it works

- Every 15 seconds it asks Immich's database which of your photos are in more than one of your albums, and when each was added to each album. That date is stored by Immich but not available through its API, so the add-on reads it from the database, **read-only**.
- For each such photo it keeps the album it was added to last and removes it from the others, through the normal Immich API (like the web app).
- Each check is one small query, it does not scan photos.

What it leaves alone:

- **Albums you list in `IGNORE_ALBUMS`** (for example a "Best of" album you add sorted photos to). They are never changed and don't count when picking the newest album.
- **Shared albums**: albums others own, and by default also albums you shared with someone (`SKIP_SHARED_ALBUMS`).
- **Photos that keep bouncing**: if a *copy* stays in a folder on the phone, the Immich app keeps adding it back to that album. When the add-on would have to remove a photo from the same album a second time within 48 hours, it leaves that photo in both albums and logs it.
- **Photos added to two albums at the same moment.**
- **Big changes**: if one run would remove more than 200 photos from albums, it changes nothing and logs what it would have done. Useful on the first run if you already have many photos in several albums on purpose.

Albums you edit by hand in the Immich web app count too: adding an already sorted photo to a new album there moves it. Use `IGNORE_ALBUMS`, or `ONLY_ALBUMS` to manage only the albums that match your phone folders.

## Setup

1. In Immich, **Account settings > API keys > New API key**, with only these permissions: `user.read` and `albumAsset.delete`. The add-on works on the albums of the user who owns the key.
2. Run the container on the same Docker network as Immich, with the same database settings Immich uses (`DB_HOSTNAME`, `DB_USERNAME`, `DB_PASSWORD`, `DB_DATABASE_NAME`).
3. Start with `DRY_RUN=true` (the default). The log then says what it *would* remove. When it looks right, set `DRY_RUN=false`.

**Unraid:** Docker tab, Add Container, and paste this into Template: `https://raw.githubusercontent.com/adman234/immich-album-mover/main/unraid/immich-album-mover.xml`. Set Network Type to the network your Immich containers are on.

The image is `ghcr.io/adman234/immich-album-mover:latest` (amd64 and arm64).

Example (`docker-compose.example.yml` has the same as a compose file):

```sh
docker run -d --name immich-album-mover --restart unless-stopped \
  --network <immich network> \
  -e IMMICH_URL=http://<immich server container>:2283 \
  -e IMMICH_API_KEY=<key> \
  -e DB_HOSTNAME=<immich database container> \
  -e DB_USERNAME=postgres \
  -e DB_PASSWORD=<immich database password> \
  -e DB_DATABASE_NAME=immich \
  -e IGNORE_ALBUMS="Best of" \
  -e DRY_RUN=true \
  -v /path/to/appdata/immich-album-mover:/data \
  ghcr.io/adman234/immich-album-mover:latest
```

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `IMMICH_URL` | (required) | Immich server, e.g. `http://immich-server:2283` |
| `IMMICH_API_KEY` | (required) | API key with `user.read` and `albumAsset.delete` |
| `DB_HOSTNAME` | (required) | Immich's database host |
| `DB_PASSWORD` | (required) | Immich's database password |
| `DB_PORT` | `5432` | |
| `DB_USERNAME` | `postgres` | |
| `DB_DATABASE_NAME` | `immich` | |
| `DRY_RUN` | `true` | Only log what would be removed |
| `INTERVAL_SECONDS` | `15` | Time between checks |
| `IGNORE_ALBUMS` | (none) | Comma-separated album names to never touch |
| `ONLY_ALBUMS` | (all) | Comma-separated album names; if set, only these are managed |
| `SKIP_SHARED_ALBUMS` | `true` | Leave albums you shared with others alone |
| `BOUNCE_WINDOW_HOURS` | `48` | How long removals are remembered to detect bouncing photos |
| `MAX_REMOVALS_PER_RUN` | `200` | Safety limit per check |
| `STATE_FILE` | `/data/state.json` | Where removals are remembered (keep `/data` on a volume) |
| `LOG_LEVEL` | `INFO` | |

## Tested

`test/` starts a throwaway Immich (v3.4.2) with Docker Compose and checks: Camera â†’ Dogs â†’ Docs ends in Docs, moving back, ignored and shared albums, dry run, the safety limit, a copy on the phone that keeps bouncing, restarts, `ONLY_ALBUMS`, and that the database connection can't write.

```sh
docker build -t claude-test/albummover .
docker compose -f test/compose.test.yml up -d
docker cp test/run_test.py claude-test-albummover-tester:/tmp/run_test.py
docker exec claude-test-albummover-tester python -I /tmp/run_test.py
docker compose -f test/compose.test.yml down
```
