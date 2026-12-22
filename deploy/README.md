# Running infosecfollow on a Synology NAS

This runs the briefing engine in a Docker container on your NAS (`workbench-nas`)
on a fixed ET schedule — **07:02, 10:02, 13:32 and 19:32 on weekdays, 08:02 and
19:32 on weekends, plus one run whenever the container starts** — so your Mac no
longer has to be on. The container regenerates the site and pushes it to the
`site` branch, which GitHub Pages publishes from `docs/`.

**How it works:** the container holds Python + a pinned Claude Code CLI + git + a
tiny shell scheduler. You fetch a few build files with `curl`, build the image
locally, and on first run the container **clones the app into a Docker volume
itself** (using the git bundled inside the image) — so the NAS host needs no git
at all. Authentication uses your **Claude subscription** via a long-lived token
(no API-key billing) and an SSH **deploy key** that can
push the `site` branch and nothing else. The container runs as an unprivileged
user with no kernel capabilities.

Prereqs on the NAS: Container Manager (Docker) — confirmed present — and your user
in the `docker` group (so no `sudo`).

---

## 1. Credentials

**a) Claude subscription token** — in a local Mac terminal:

```sh
claude setup-token
```

It opens a browser, then prints a token (valid ~1 year). Copy it. This lets the
container use your Pro/Max subscription headlessly — no per-call API charges.

**b) Deploy key** — on the NAS, in the compose folder (create it as in section 2
first):

```sh
cd /volume1/docker/infosecfollow
ssh-keygen -t ed25519 -N "" -C infosecfollow-nas -f deploy_key
cat deploy_key.pub
sudo chown 10001 deploy_key && sudo chmod 400 deploy_key
```

GitHub → the repository → Settings → Deploy keys → Add deploy key: paste the
`.pub` line and tick **Allow write access**.

**c) Ruleset on `main`** — the container executes whatever is on `main`, so the
key it holds must not be able to write there. GitHub → Settings → Rules →
Rulesets → New branch ruleset:
- Enforcement status: **Active**
- Bypass list: **Repository admin** only (do not add deploy keys)
- Target branches: include by pattern `main`
- Rules: **Restrict updates**, **Restrict deletions**, **Block force pushes**

You can still push to `main` and merge pull requests, as the repository admin.

---

## 2. Create the working dir + secrets file (on the NAS)

SSH in (`ssh workbench-nas`) and make a folder with the `.env`:

```sh
mkdir -p /volume1/docker/infosecfollow
cd /volume1/docker/infosecfollow

cat > .env <<'EOF'
CLAUDE_CODE_OAUTH_TOKEN=
GIT_AUTHOR_NAME=infosecfollow-bot
GIT_AUTHOR_EMAIL=infosecfollow@users.noreply.github.com
# Optional: dead-man monitor (healthchecks.io / Uptime Kuma push URL).
#HEARTBEAT_URL=
EOF

vi .env   # paste the Claude token after the = sign
```

`.env` stays on the NAS and is never committed. The full field reference,
including the optional engine knobs (`INFOSECFOLLOW_MODEL`,
`INFOSECFOLLOW_FALLBACK_MODEL`, `INFOSECFOLLOW_ARCHIVE_RETENTION_DAYS`,
`INFOSECFOLLOW_SCHEDULE_NOTE`), is `deploy/.env.example` in the repo. If you set
`HEARTBEAT_URL`, every successful cycle GETs it and every failed cycle GETs
`<url>/fail`; give the monitor a grace period of about 15 hours (the longest
scheduled gap).

Then fetch the four build files into this folder with `curl` (the NAS has no git,
so we don't clone — the container does its own clone at runtime):

```sh
base=https://raw.githubusercontent.com/mlac/infosecfollow/main/deploy
for f in Dockerfile run-briefing.sh scheduler.sh docker-compose.yml; do
  curl -fsSLo "$f" "$base/$f"
done
```

---

## 3. Build and start

```sh
cd /volume1/docker/infosecfollow
docker compose up -d --build
```

This builds the image from the local folder and starts the container, which
clones the app into a Docker volume and runs one briefing immediately, then
follows the schedule. Watch it:

```sh
docker logs -f infosecfollow
```

You should see `cloning …`, the engine's `[1/4]…[4/4]` lines, and `published`.
Within a minute or two the live site updates. Once a cycle has completed,
`docker ps` shows the container as `(healthy)`; it turns `(unhealthy)` if no
cycle completes for 15 hours (the health check only reports — it never restarts
anything).

---

## 4. Turn off the Mac LaunchAgent

So the two don't double-publish, disable the old schedule on your Mac:

```sh
launchctl bootout gui/$(id -u)/com.infosecfollow.refresh 2>/dev/null || \
  launchctl unload ~/Library/LaunchAgents/com.infosecfollow.refresh.plist
```

The Mac can stay off from here on.

---

## Development workflow (editing the code afterwards)

GitHub `main` is the single source of truth. **Always edit on the Mac and push;
never edit on the NAS** — the container runs `git reset --hard origin/main` every
cycle, so any local change in its volume is wiped on the next run.

**Engine / content / feeds** (`engine/*.py`, `feeds.json`) update **automatically**
— the container resets to `origin/main` before each run, so the next scheduled run
uses your new code. CI (`.github/workflows/ci.yml`) runs the unit tests on every
push that touches `engine/` or `deploy/`; it cannot block a push, so check for a
red run before the next slot. From the Mac:

```sh
git pull --rebase        # see the gotcha below
# ...edit...
git commit -am "..."
git push
```

To apply a change immediately instead of waiting for the next slot, run one cycle
on the NAS:

```sh
docker exec infosecfollow /app/run-briefing.sh
```

**Container plumbing** (`deploy/Dockerfile`, `deploy/run-briefing.sh`,
`deploy/scheduler.sh`, `deploy/docker-compose.yml`) is baked into the image — the
container runs `/app/...`, not the repo copies — so changing any of the four needs
a rebuild on the NAS after you push:

```sh
cd /volume1/docker/infosecfollow
base=https://raw.githubusercontent.com/mlac/infosecfollow/main/deploy
for f in Dockerfile run-briefing.sh scheduler.sh docker-compose.yml; do curl -fsSLo "$f" "$base/$f"; done
docker compose up -d --build
```

The 2026-12 change set needs more than a rebuild, once: see "Migrating from the
main-branch publisher" at the end.

**`.env`-only changes** (tokens, `HEARTBEAT_URL`, the `INFOSECFOLLOW_*` knobs)
need no rebuild: compose reads `.env` through `env_file`, so edit it and run
`docker compose up -d`.

The container never writes to `main`, so your local copy goes stale only when you
change it from somewhere else.

---

## Run on demand / troubleshooting

```sh
# Trigger a briefing right now:
docker exec infosecfollow /app/run-briefing.sh
#   Runs take a lock, so this can never overlap a scheduled or start-up run.
#   If one is already under way it prints "another briefing run is in
#   progress; skipping" and exits 75 — watch `docker logs -f infosecfollow`
#   and retry when it finishes.

# Health at a glance: (healthy) = a cycle completed within the last 15 h.
docker ps --filter name=infosecfollow

# Confirm the CLI authenticated (`claude --version` prints a version even when
# logged out, so ask for the auth status instead):
docker exec infosecfollow claude auth status

# Update after you push engine changes — usually unnecessary (the container
# git-resets to origin/main each run). Only rebuild for Dockerfile/runner changes:
docker compose up -d --build
```

Stopping (`docker stop`, `docker compose down`) is safe mid-run: the scheduler
finishes the in-flight briefing (compose allows up to 36 minutes, the longest
possible run) and then exits; no new run starts. A NAS reboot's own service
timeout may be shorter; the next container start regenerates anyway.

**Common issues**
- *"Not logged in" / auth errors:* `CLAUDE_CODE_OAUTH_TOKEN` is wrong or expired —
  regenerate with `claude setup-token`, update `.env`, then `docker compose up -d`.
- *Model error at the summarize step (model not found / retired / overloaded):*
  the engine already falls back from `opus` to `sonnet`; if both fail, set
  `INFOSECFOLLOW_MODEL` and `INFOSECFOLLOW_FALLBACK_MODEL` in `.env` to explicit
  model ids and `docker compose up -d`.
- *`push FAILED:` in the log:* `Permission denied (publickey)` means the deploy key
  was removed from GitHub or lacks write access (section 1b). The run exits
  non-zero (the scheduler logs `... failed with status 1 (continuing)`) and the
  heartbeat monitor, if any, is told; the next slot retries. `push rejected
  (concurrent update)` is different and harmless: the next run resolves it.
- *Wrong times:* confirm `TZ: America/New_York` in `docker-compose.yml`.
- *Start over clean:* `docker compose down -v` removes the container **and the
  cloned volume**; the next `up` re-clones. A half-initialised volume (a
  directory without `.git`) is cleared automatically before cloning.

## Maintenance
- **Claude token** expires ~1 year out — rotate with `claude setup-token`.
- **Image** — rebuild quarterly for security patches: `docker compose build --pull
  --no-cache && docker compose up -d`.
- **Claude CLI version** is pinned in the Dockerfile (`ARG CLAUDE_CLI_VERSION`).
  To move to a newer CLI: change the value, re-fetch/rebuild as above, and check
  one manual run.
- After changing `.env`, apply with `docker compose up -d` (no rebuild needed).

---

## Migrating from the main-branch publisher (once)

Until December 2026 the container ran as root and pushed to `main` with a
personal access token. Merging the change does not disturb that container; it
keeps publishing until you do this. Allow about 20 minutes, between slots.

1. Create the deploy key and add it to GitHub (section 1b).
2. Fetch the four build files (section 2's `curl` loop), then
   `docker compose up -d --build`. The new container uses a new volume, clones
   both branches, and creates `site` from the current `main:docs` on its first run.
3. Watch `docker logs -f infosecfollow` until it says `published`.
4. GitHub → Settings → Pages → Source: *Deploy from a branch*, **`site`**, `/docs`.
   Check that the custom domain is still infosecfollow.com and Enforce HTTPS is on,
   then that the live page shows the new run's time.
5. Add the ruleset (section 1c).
6. Remove `GITHUB_TOKEN` and `GIT_REMOTE_URL` from `.env`, run
   `docker compose up -d`, and **revoke the old token** at
   https://github.com/settings/personal-access-tokens. Until it is revoked, a
   stolen copy can still write to `main`.
7. After a few good days, `docker volume ls`, then `docker volume rm` the old
   `..._infosecfollow-data` volume, and delete the now frozen `docs/` from `main`.

To go back before step 5: set Pages to `main` `/docs`, check out the four build
files from the commit before the change, and `docker compose up -d --build`. The
old volume and token still work.
