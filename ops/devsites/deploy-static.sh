#!/usr/bin/env bash
# devsites — déploiement atomique d'un micro-site statique (utilisateur ubuntu, sans root ni reload nginx).
#   deploy.sh deploy <sha|main>   construit le commit, publie releases/<sha>, bascule current, vérifie /healthz public
#   deploy.sh rollback            revient à la version précédente (lien previous) et vérifie
#   deploy.sh status              version servie
# nginx sert /srv/$SLUG/current (vhost devsites). La bascule est un rename(2) de lien : atomique.
set -euo pipefail
SLUG=${DEVSITE_SLUG:?DEVSITE_SLUG requis (ex. monprojet)}
BASE=/srv/$SLUG
REPO=${DEVSITE_REPO:-$HOME/projects/$SLUG}
# Le dépôt fournit scripts/gate.sh (dist/ + dist/healthz = {"ok": true, "commit": BUILD_SHA}) et config/smoke.txt.
PUBLIC=${DEVSITE_PUBLIC_URL:-https://$SLUG.${DEV_ZONE:-dev.lodylands.com}}
KEEP=8
log() { echo "[$(date -u +%FT%TZ)] $*"; }
switch_to() {  # $1 = répertoire de release
  ln -sfn "$1" "$BASE/.current.tmp" && mv -T "$BASE/.current.tmp" "$BASE/current"
}
verify() {  # $1 = sha attendu
  local got
  for _ in 1 2 3 4 5; do
    got=$(curl -fsS -m 10 "$PUBLIC/healthz" 2>/dev/null | python3 -c 'import json,sys; print(json.load(sys.stdin)["commit"])' 2>/dev/null || true)
    [[ $got == "$1" ]] && { log "✓ $PUBLIC/healthz = $got"; return 0; }
    sleep 2
  done
  log "✗ healthz public = « ${got:-injoignable} », attendu $1"; return 1
}
smoke() {  # $1 = répertoire de release (contient la liste de smoke du commit déployé)
  bash "$REPO/scripts/smoke-test.sh" "$PUBLIC" "" "$1/.smoke.txt" && log "✓ smoke public"
}
case ${1:-} in
  deploy)
    ref=${2:-main}
    git -C "$REPO" fetch -q origin
    sha=$(git -C "$REPO" rev-parse "origin/$ref" 2>/dev/null || git -C "$REPO" rev-parse "$ref")
    rel=$BASE/releases/$sha
    if [[ ! -f $rel/healthz ]]; then
      work=$(mktemp -d "$BASE/.build-XXXX"); trap 'rm -rf "$work"' EXIT
      git -C "$REPO" archive "$sha" | tar -x -C "$work"
      echo "$sha" > "$work/REVISION"
      (cd "$work" && BUILD_SHA=$sha bash scripts/gate.sh >"$work.log" 2>&1) || { tail -40 "$work.log"; log "✗ porte de build en échec"; exit 1; }
      grep -q "\"$sha\"" "$work/dist/healthz" || { log "✗ dist/healthz ne contient pas $sha"; exit 1; }
      cp "$work/config/smoke.txt" "$work/dist/.smoke.txt"
      rm -rf "$rel.tmp"; cp -a "$work/dist" "$rel.tmp"; mv -T "$rel.tmp" "$rel"
    fi
    prev=""; [[ -L $BASE/current && -d $(readlink -f "$BASE/current") ]] && prev=$(readlink -f "$BASE/current")
    switch_to "$rel"
    [[ -n $prev && $prev != "$rel" ]] && ln -sfn "$prev" "$BASE/previous"
    if verify "$sha" && smoke "$rel"; then
      log "✓ déployé $sha"
      ls -1dt "$BASE"/releases/*/ | tail -n +$((KEEP+1)) | while read -r d; do [[ $(readlink -f "$BASE/current")/ == "$d" || $(readlink -f "$BASE/previous" 2>/dev/null)/ == "$d" ]] || rm -rf "$d"; done
    else
      if [[ -n $prev && -d $prev ]]; then switch_to "$prev"; log "↩ retour à $(basename "$prev")"; else log "⚠ aucune version précédente : $sha reste en place"; fi
      exit 1
    fi ;;
  rollback)
    prev=$(readlink -f "$BASE/previous") || { log "✗ aucune version précédente"; exit 1; }
    cur=$(readlink -f "$BASE/current")
    switch_to "$prev"; ln -sfn "$cur" "$BASE/previous"
    verify "$(basename "$prev")" ;;
  status) readlink -f "$BASE/current"; curl -fsS -m 10 "$PUBLIC/healthz"; echo ;;
  *) sed -n '2,6p' "$0"; exit 2 ;;
esac
