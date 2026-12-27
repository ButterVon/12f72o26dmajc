#!/usr/bin/env bash
# Persist only state.json on a dedicated branch, without modifying source code.
set -euo pipefail
ref=refs/heads/feed-state
case "${1:-}" in
  load)
    remote="$(git ls-remote --heads origin "$ref")"
    if [[ -n "$remote" ]]; then
      git fetch --no-tags origin "$ref"
      parent="$(git rev-parse FETCH_HEAD)"
      git show "$parent:state.json" > state.json
      printf '%s\n' "$parent" > .git/feed-state-parent
    else
      rm -f state.json
      : > .git/feed-state-parent
    fi
    ;;
  save)
    test -s state.json
    test -f .git/feed-state-parent
    parent="$(cat .git/feed-state-parent)"
    if [[ -n "$parent" ]] && git show "$parent:state.json" | cmp -s - state.json; then
      echo "Article history unchanged"
      exit 0
    fi
    blob="$(git hash-object -w state.json)"
    tree="$(printf '100644 blob %s\tstate.json\n' "$blob" | git mktree)"
    git config user.name 'github-actions[bot]'
    git config user.email '41898282+github-actions[bot]@users.noreply.github.com'
    if [[ -n "$parent" ]]; then
      commit="$(git commit-tree "$tree" -p "$parent" -m 'Update RSS article history')"
    else
      commit="$(git commit-tree "$tree" -m 'Initialize RSS article history')"
    fi
    # Non-forced update: concurrent changes fail rather than silently losing history.
    git push origin "$commit:$ref"
    ;;
  *)
    echo "Usage: $0 load|save" >&2
    exit 2
    ;;
esac
