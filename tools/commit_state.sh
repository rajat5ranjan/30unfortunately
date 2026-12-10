#!/usr/bin/env bash
# Commit and push the pipeline's state, surviving a race with another push.
#
#     tools/commit_state.sh "<commit message>" <path> [<path> ...]
#
# Every scheduled job persists its work by committing it: the runners are
# ephemeral, so an unpushed commit is a lost one. For the publish job that is
# not a cosmetic failure — if the row that records "this went out on Instagram"
# never reaches main, the next run reads a stale posts.db and ships the same
# carousel a second time. So a rejected push is retried rather than reported.
set -euo pipefail

MSG="$1"; shift

git config user.name  "30unfortunately-bot"
git config user.email "rajat5ranjan@users.noreply.github.com"

git add "$@"
if git diff --staged --quiet; then
  echo "nothing to commit"
  exit 0
fi
git commit -q -m "$MSG"

for attempt in 1 2 3; do
  if git push -q; then
    echo "pushed: $MSG"
    exit 0
  fi
  echo "push rejected — main moved under us; rebasing (attempt $attempt)"

  # --autostash: a job may leave unrelated files dirty (a log, a re-rendered
  # asset) and rebase refuses to start with a dirty tree.
  if git pull --rebase --autostash -q origin main; then
    continue
  fi

  # posts.db is binary, so git cannot merge it. During a rebase "theirs" is
  # the commit being replayed — ours. Keep it: it holds the publish record, and
  # losing that double-posts. Anything the other side queued is then restored
  # from content/approved, which is text, merges cleanly, and re-queues
  # idempotently.
  #
  # docs/ is generated (the Pages site), and every job rebuilds it, so two
  # jobs touching it is the normal case rather than a real conflict. Take
  # main's copy; the next metrics run rebuilds it. Until 2026-12-10 this
  # aborted instead, AFTER a post had gone out — the publish record was
  # lost and the same reel was posted again by the next run.
  CONFLICTED="$(git diff --name-only --diff-filter=U)"
  if [ -z "$CONFLICTED" ]; then
    echo "::error::pull --rebase failed without a conflict — see the log above"
    git rebase --abort 2>/dev/null || true
    exit 1
  fi
  OTHER="$(echo "$CONFLICTED" | grep -v -e '^posts\.db$' -e '^docs/' || true)"
  if [ -n "$OTHER" ]; then
    echo "::error::conflict outside posts.db and docs/ — resolve by hand:"
    echo "$OTHER"
    git rebase --abort || true
    exit 1
  fi
  for f in $CONFLICTED; do
    case "$f" in
      docs/*)   git checkout --ours -- "$f" && git add "$f"
                echo "$f conflicted — took main's copy (generated; rebuilt next run)" ;;
    esac
  done
  if echo "$CONFLICTED" | grep -qx 'posts.db'; then
    echo "posts.db conflicted — keeping this run's copy and re-queueing from content/approved"
    git checkout --theirs -- posts.db
    for f in content/approved/*.json; do
      [ -e "$f" ] || continue
      SKIP_DB_GUARD=1 python3 publish.py queue --src "$f" >/dev/null || true
    done
    git add posts.db
  fi
  GIT_EDITOR=true git rebase --continue
done

echo "::error::could not push state after 3 attempts — posts.db on main is stale"
exit 1
