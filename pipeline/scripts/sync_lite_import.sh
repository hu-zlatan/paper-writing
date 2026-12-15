#!/usr/bin/env bash
# Refresh the single-commit orphan branch `lite-import` (Plan A1) without touching `main` or its history.
# Usage:
#   bash pipeline/scripts/sync_lite_import.sh          # build locally into branch `lite-import` (dry-run push)
#   bash pipeline/scripts/sync_lite_import.sh --push   # build and force-update `origin/lite-import` ONLY
set -euo pipefail

PUSH=false
if [[ "${1:-}" == "--push" ]]; then
  PUSH=true
elif [[ -n "${1:-}" ]]; then
  echo "Usage: $0 [--push]" >&2
  exit 1
fi

REPO_ROOT="$(git rev-parse --show-toplevel)"
SRC_SHA="$(git -C "$REPO_ROOT" rev-parse --short HEAD)"
SRC_BRANCH="$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD)"
REMOTE_URL="$(git -C "$REPO_ROOT" remote get-url origin)"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

STAGE="$TMP_DIR/stage"
mkdir -p "$STAGE"

copy_rel() {
  local rel="$1"
  if [[ -e "$REPO_ROOT/$rel" ]]; then
    mkdir -p "$STAGE/$(dirname "$rel")"
    cp -a "$REPO_ROOT/$rel" "$STAGE/$rel"
  fi
}

# 1. Root governance files & shared pipeline/workflows
for f in .gitignore README.md AUTOPILOT.md RESTRICTS.yaml OWNER_TODO.md AI_USAGE.md; do
  copy_rel "$f"
done
copy_rel ".github"
copy_rel "pipeline"

# 2. Active papers/p2/ core files (code, docs excl. prompts, plans, data, colab if present, top-level docs)
for f in MEGA_PROMPT.md RESTRICTS.yaml PROGRESS.md OWNER_TODO.md AI_USAGE.md README.md; do
  copy_rel "papers/p2/$f"
done
for d in code plans data colab; do
  copy_rel "papers/p2/$d"
done
if [[ -d "$REPO_ROOT/papers/p2/docs" ]]; then
  mkdir -p "$STAGE/papers/p2/docs"
  (cd "$REPO_ROOT/papers/p2/docs" && find . -path ./prompts -prune -o -type f -print) | while IFS= read -r rel; do
    rel="${rel#./}"
    copy_rel "papers/p2/docs/$rel"
  done
fi

# 3. Active papers/p2/paper/ (current manuscript, figures, sections, v4+ reviews/gates; exclude prompts & v1..v4 snapshots & old draft_v1..3)
if [[ -d "$REPO_ROOT/papers/p2/paper" ]]; then
  (cd "$REPO_ROOT/papers/p2/paper" && find . \
    \( -path './mypaper/prompts' -o -path './mypaper/v1' -o -path './mypaper/v2' -o -path './mypaper/v3' -o -path './mypaper/v4' \) -prune \
    -o -type f \
    ! -name 'draft_v1.md' ! -name 'draft_v2.md' ! -name 'draft_v3.md' \
    ! -name '18_peer_review.md' ! -name '18_peer_review_pass2.md' \
    ! -name '18_peer_review_v2*.md' ! -name '18_peer_review_v3*.md' \
    ! -name '18_review_run*.md' ! -name '18_review_pass2*.md' \
    ! -name '18_review_v2*.md' ! -name '18_review_v3*.md' \
    ! -name '20_quality_gate.json' ! -name '20_quality_gate_v2.json' ! -name '20_quality_gate_v3.json' \
    -print) | while IFS= read -r rel; do
    rel="${rel#./}"
    copy_rel "papers/p2/paper/$rel"
  done
fi

# 4. papers/p2/results/ top-level summary JSON & MD only (maxdepth 2; no raw jsonl/logs/shards)
if [[ -d "$REPO_ROOT/papers/p2/results" ]]; then
  (cd "$REPO_ROOT/papers/p2/results" && find . -maxdepth 2 -type f \( -name '*.json' -o -name '*.md' \) -print) | while IFS= read -r rel; do
    rel="${rel#./}"
    copy_rel "papers/p2/results/$rel"
  done
fi

# 5. Build clean single-commit orphan repo in STAGE and push/fetch ONLY `lite-import`
git -C "$STAGE" init -q -b lite-import
git -C "$STAGE" config user.name "$(git -C "$REPO_ROOT" config user.name || echo 'Antigravity')"
git -C "$STAGE" config user.email "$(git -C "$REPO_ROOT" config user.email || echo 'noreply@users.noreply.github.com')"
git -C "$STAGE" add -A
FILE_COUNT="$(git -C "$STAGE" ls-files | wc -l | tr -d ' ')"
WS_SIZE="$(du -sh --exclude=.git "$STAGE" | cut -f1)"
git -C "$STAGE" commit -q -m "lite-import: snapshot from ${SRC_BRANCH}@${SRC_SHA} (${FILE_COUNT} files, ${WS_SIZE})"

echo "Built lite-import snapshot from ${SRC_BRANCH}@${SRC_SHA}: ${WS_SIZE}, ${FILE_COUNT} files"

# Update local branch ref in REPO_ROOT without touching current checkout or main
git -C "$REPO_ROOT" fetch -q "$STAGE" +refs/heads/lite-import:refs/heads/lite-import

if [[ "$PUSH" == "true" ]]; then
  git -C "$STAGE" remote add origin "$REMOTE_URL"
  git -C "$STAGE" push --force origin lite-import:lite-import
  echo "Pushed lite-import to origin/lite-import."
else
  echo "Local branch 'lite-import' updated (pass --push to publish to origin/lite-import)."
fi
