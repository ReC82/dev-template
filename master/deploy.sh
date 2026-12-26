#!/usr/bin/env bash
# Déploie un commit d'un projet créé par le master (sans root) : deploy.sh SLUG static|node|python SHA
set -euo pipefail
slug=${1:?slug}; type=${2:?type}; sha=${3:?sha}
[[ $slug =~ ^[a-z][a-z0-9-]+$ && $sha =~ ^[0-9a-f]{40}$ ]] || { echo "✗ paramètres invalides"; exit 2; }
repo=/var/lib/dev-$slug/repo; base=/srv/$slug; url=https://$slug.${DEV_ZONE:-dev.lodylands.com}
git -C "$repo" fetch -q origin
git -C "$repo" checkout -q -B main origin/main   # config/smoke.txt à jour pour l'orchestrateur
if [[ $type == static ]]; then
  git -C "$repo" update-ref refs/remotes/origin/deploy-target "$sha"   # deploy-static.sh attend un nom de branche
  DEVSITE_SLUG=$slug DEVSITE_REPO=$repo exec bash /opt/devsites/deploy-static.sh deploy deploy-target
fi
rel=$base/releases/$sha
if [[ ! -d $rel ]]; then
  work=$(mktemp -d "$base/.build-XXXX"); trap 'rm -rf "$work"' EXIT
  git -C "$repo" archive "$sha" | tar -x -C "$work"
  echo "$sha" > "$work/REVISION"; chmod 0755 "$work"
  (cd "$work" && bash scripts/gate.sh) || { echo "✗ porte de la stack en échec"; exit 1; }
  mv -T "$work" "$rel"
fi
prev=$(readlink -f "$base/current" 2>/dev/null || true)
switch() { ln -sfn "$1" "$base/.next"; mv -T "$base/.next" "$base/current"; date +%s%N > "$base/restart.request"; }
check() { for _ in $(seq 1 25); do bash "$rel/scripts/smoke-test.sh" "$url" "$1" >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
switch "$rel"
if check "$sha"; then
  echo "✓ déployé $sha"
  ls -1dt "$base"/releases/*/ | tail -n +6 | while read -r d; do [[ ${d%/} == "$rel" || ${d%/} == "$prev" ]] || rm -rf "$d"; done
else
  echo "✗ $url ne sert pas $sha"
  if [[ -d $prev && $prev != "$rel" ]]; then switch "$prev"; echo "↩ retour à $(basename "$prev")"; fi
  exit 1
fi
