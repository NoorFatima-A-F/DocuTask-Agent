#!/usr/bin/env bash
# Deploy a git ref to the Hugging Face Space as a single deploy-only commit.
#
#   tooling/deploy_hf.sh [ref] [remote]        (defaults: main, space)
#
# HF rejects binary files pushed without LFS/Xet, and this repo keeps eval PNGs in plain git.
# Instead of adding LFS to the main repo, this script exports the tree at <ref> with `git archive`,
# drops paths the Space does not need (EXCLUDES), and pushes the result as one commit on top of the
# Space's history, so the Space keeps an append-only log of deploys. The main repo is not modified
# and nothing here is ever hand-edited.
#
# Needs: git credentials for huggingface.co (`hf auth login --add-to-git-credential`).
set -euo pipefail

REF="${1:-main}"
REMOTE="${2:-space}"
EXCLUDES=(evals/dataset docs/assets)  # binaries (PNG documents/images); not used at runtime

repo_root="$(git rev-parse --show-toplevel)"
cd "$repo_root"
sha="$(git rev-parse --verify "$REF^{commit}")"
short="$(git rev-parse --short "$sha")"
remote_url="$(git remote get-url "$REMOTE")"

work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# Start from the Space's current history (if any) so the push is a fast-forward, never a force push.
git init -q -b main "$work"
if git ls-remote --exit-code --heads "$remote_url" main >/dev/null 2>&1; then
  git -C "$work" fetch -q --depth 1 "$remote_url" main
  git -C "$work" reset -q --soft FETCH_HEAD
fi

# Replace the tree with the exported ref.
git -C "$work" rm -rq --cached . 2>/dev/null || true
find "$work" -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +
git archive --format=tar "$sha" | tar -x -C "$work"
for path in "${EXCLUDES[@]}"; do
  rm -rf "${work:?}/$path"
done

# Refuse to push anything binary that slipped through (HF would reject it anyway).
binaries="$(cd "$work" && git add -A && git diff --cached --numstat | awk '$1 == "-" {print $3}')"
if [ -n "$binaries" ]; then
  echo "deploy_hf: binary files would be pushed; add them to EXCLUDES:" >&2
  echo "$binaries" >&2
  exit 1
fi

if git -C "$work" diff --cached --quiet && git -C "$work" rev-parse -q --verify HEAD >/dev/null; then
  echo "deploy_hf: Space already matches $REF ($short); nothing to push."
  exit 0
fi

git -C "$work" \
  -c user.name="$(git config user.name)" \
  -c user.email="${DEPLOY_EMAIL:-$(git config user.email)}" \
  commit -q -m "deploy: DocuTask $REF ($short)" -m "Exported from GitHub commit $sha with: ${EXCLUDES[*]} removed."
git -C "$work" push -q "$remote_url" HEAD:main
echo "deploy_hf: pushed $REF ($short) to $REMOTE"
