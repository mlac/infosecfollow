#!/bin/sh
# One briefing cycle: sync the repo, regenerate the site, publish to GitHub Pages.
# Invoked once on container start and at each slot by /app/scheduler.sh, or by
# hand with `docker exec infosecfollow /app/run-briefing.sh`.
#
# Two checkouts live in the Docker volume, so the NAS host needs no git:
#   /data/infosecfollow  the code, from `main`, fetched anonymously. Read only
#                        as far as GitHub is concerned: this container holds no
#                        credential that can change it.
#   /data/site           the published pages, from the `site` branch, pushed with
#                        the deploy key. GitHub Pages serves site:/docs.
# The split is the point. This script executes whatever is on `main`, so the
# credential kept here must not be able to write there (a ruleset on `main`
# enforces that; see README section 1c).
#
# CLAUDE_CODE_OAUTH_TOKEN (from .env) authenticates the Claude CLI; HEARTBEAT_URL
# (optional) is pinged after every successful cycle so a dead-man monitor can
# alert you when slots stop.
set -eu

REPO_DIR=/data/infosecfollow
SITE_REPO=/data/site
SITE_BRANCH=site
REMOTE="${GIT_REMOTE_URL:-https://github.com/mlac/infosecfollow.git}"
PUSH_REMOTE="${GIT_PUSH_URL:-git@github.com:mlac/infosecfollow.git}"
KEY_SOURCE=/run/secrets/deploy_key
KEY_FILE=/tmp/infosecfollow.deploy_key
LOCK_FILE=/tmp/infosecfollow.lock
STAMP_FILE=/tmp/infosecfollow.last-success   # read by the Docker HEALTHCHECK
GIT_TIMEOUT=120        # seconds for one clone/fetch/push
# Hard stop for generate.py. The engine sizes its own model calls and retries
# to finish inside RUN_BUDGET (engine/generate.py, 1380 s by default), so this
# is a backstop, not the normal bound. Keep it above RUN_BUDGET, and keep
# docker-compose.yml's stop_grace_period above GENERATE_TIMEOUT + 5*GIT_TIMEOUT.
GENERATE_TIMEOUT=1500

echo "===== run $(date '+%Y-%m-%d %H:%M:%S %Z') ====="

# Mutual exclusion: the scheduler, the start-up run, and a manual
# `docker exec ... run-briefing.sh` must never touch the checkout at once.
exec 9>"$LOCK_FILE"
if ! flock -n 9; then
    echo "another briefing run is in progress; skipping"
    exit 75
fi

# git reads GIT_AUTHOR_NAME/GIT_AUTHOR_EMAIL itself, so a blank value in .env
# would make every commit fail with "empty ident name": drop blanks and fall back.
[ -n "${GIT_AUTHOR_NAME:-}" ] || unset GIT_AUTHOR_NAME
[ -n "${GIT_AUTHOR_EMAIL:-}" ] || unset GIT_AUTHOR_EMAIL
AUTHOR_NAME="${GIT_AUTHOR_NAME:-infosecfollow-bot}"
AUTHOR_EMAIL="${GIT_AUTHOR_EMAIL:-infosecfollow@users.noreply.github.com}"

success() {  # record a completed cycle; ping the monitor if one is configured
    touch "$STAMP_FILE"
    [ -n "${HEARTBEAT_URL:-}" ] || return 0
    curl -fsS -m 10 -o /dev/null "$HEARTBEAT_URL" || echo "heartbeat ping failed (ignored)"
}
failure() {  # tell the monitor explicitly (healthchecks.io /fail convention)
    [ -n "${HEARTBEAT_URL:-}" ] || return 0
    curl -fsS -m 10 -o /dev/null "${HEARTBEAT_URL}/fail" || true
}
# Any failing step (set -e: clone, fetch, reset, commit, generate, push)
# reports to the monitor on the way out; 0 is success and 75 is the benign
# "another run holds the lock" exit.
trap 'st=$?; [ "$st" -eq 0 ] || [ "$st" -eq 75 ] || failure' EXIT

# Left over from the version that pushed to `main`; nothing uses it now.
if [ -n "${GITHUB_TOKEN:-}" ]; then
    echo "note: GITHUB_TOKEN is set but unused; remove it from .env and revoke it on GitHub"
    unset GITHUB_TOKEN
fi

# ssh refuses a private key with loose permissions, and a NAS share may not
# preserve them, so work from a private copy.
if [ ! -r "$KEY_SOURCE" ] || [ ! -f "$KEY_SOURCE" ]; then
    echo "deploy key missing or unreadable by uid $(id -u): $KEY_SOURCE (deploy/README.md section 1b)"
    exit 1
fi
rm -f "$KEY_FILE"
(umask 077 && cat "$KEY_SOURCE" > "$KEY_FILE")
git config --global core.sshCommand \
    "ssh -i $KEY_FILE -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes"

# checkout DIR BRANCH: make DIR a clean, current checkout of BRANCH, cloning it
# the first time. A half-initialised directory (no .git, e.g. after an
# interrupted clone) is cleared first. Shallow, because no step needs history.
# Every git network call is bounded so a hung connection cannot wedge the
# scheduler.
checkout() {
    if [ ! -d "$1/.git" ]; then
        if [ -d "$1" ] && [ -n "$(ls -A "$1" 2>/dev/null)" ]; then
            echo "clearing half-initialised $1"
            find "$1" -mindepth 1 -maxdepth 1 -exec rm -rf {} +
        fi
        echo "cloning $REMOTE ($2)"
        timeout "$GIT_TIMEOUT" git clone --quiet --depth 1 --single-branch --branch "$2" "$REMOTE" "$1"
    fi
    git -C "$1" remote set-url origin "$REMOTE"
    git -C "$1" remote set-url --push origin "$PUSH_REMOTE"
    # A leftover index.lock can only be stale here: this script holds the run
    # lock, so no other git process is using this checkout.
    rm -f "$1/.git/index.lock"
    timeout "$GIT_TIMEOUT" git -C "$1" fetch --quiet --depth 1 origin \
        "+refs/heads/$2:refs/remotes/origin/$2"
    git -C "$1" reset --hard "origin/$2"
}

checkout "$REPO_DIR" main   # picks up engine changes you push from elsewhere

# First run ever: start the site branch from the pages on `main`, so the archive
# and the engine's memory carry over. ls-remote exits 2 only when the branch does
# not exist; any other failure is a network problem and must not be mistaken for it.
rc=0
timeout "$GIT_TIMEOUT" git ls-remote --exit-code --heads "$REMOTE" "refs/heads/$SITE_BRANCH" >/dev/null || rc=$?
if [ "$rc" -eq 2 ]; then
    echo "creating the $SITE_BRANCH branch from main:docs"
    docs_tree="$(git -C "$REPO_DIR" rev-parse origin/main:docs)"
    root_tree="$(printf '040000 tree %s\tdocs\n' "$docs_tree" | git -C "$REPO_DIR" mktree)"
    first="$(git -C "$REPO_DIR" -c user.name="$AUTHOR_NAME" -c user.email="$AUTHOR_EMAIL" \
        commit-tree "$root_tree" -m "site: start from main:docs")"
    timeout "$GIT_TIMEOUT" git -C "$REPO_DIR" push origin "$first:refs/heads/$SITE_BRANCH"
elif [ "$rc" -ne 0 ]; then
    echo "cannot list branches on $REMOTE (status $rc)"
    exit 1
fi

checkout "$SITE_REPO" "$SITE_BRANCH"
git -C "$SITE_REPO" clean -fdq docs   # a killed run must not leave an orphan archive page for us to commit

# Generate the site (stdlib-only Python; calls the Claude CLI for summaries).
# Bounded so one stuck feed or model call can never block the next slot.
cd "$REPO_DIR"
if ! INFOSECFOLLOW_SITE_DIR="$SITE_REPO/docs" timeout "$GENERATE_TIMEOUT" python3 engine/generate.py; then
    echo "generate.py failed"
    exit 1
fi

# Publish only if something changed. Note: only docs/ is ever staged, so a
# stray file in the volume can never be committed.
cd "$SITE_REPO"
git add docs
if git diff --cached --quiet; then
    echo "no site changes to publish"
    success
    exit 0
fi
git -c user.name="$AUTHOR_NAME" -c user.email="$AUTHOR_EMAIL" \
    commit -m "briefing $(date '+%Y-%m-%d %H:%M %Z')"
# Something else pushing to the site branch at the same moment makes this
# non-fast-forward; that is harmless because the next run resets to
# origin/site and regenerates. Any other push failure (removed key, network)
# is real: it fails the run so the scheduler logs it and the monitor is told.
if push_out="$(timeout "$GIT_TIMEOUT" git push origin "HEAD:$SITE_BRANCH" 2>&1)"; then
    echo "published"
    success
elif printf '%s' "$push_out" | grep -qiE 'non-fast-forward|fetch first'; then
    echo "push rejected (concurrent update); next run will regenerate from origin"
    echo "$push_out"
    success
else
    echo "push FAILED:"
    echo "$push_out"
    exit 1
fi
