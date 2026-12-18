#!/usr/bin/env bash
# bootstrap-session.sh — session de BOOTSTRAP manuel Claude Code dans tmux (dev-template#5).
# Idempotent, sans sudo, sans secret. Distinct de l'orchestrateur permanent (service systemd, socket
# tmux propre) : la session de bootstrap vit sur le serveur tmux interactif par défaut de l'utilisateur.
#
# Usage :
#   bash scripts/bootstrap-session.sh --session NOM --dir DOSSIER --ticket URL [--check|--dry-run] [--no-attach]
#   bash scripts/bootstrap-session.sh --session forgeorch --dir ~/projects/lodyforge \
#        --ticket https://github.com/ReC82/dev-template/issues/8
#
# Comportement :
#   - refuse root ; vérifie le dossier (existe, appartient à l'utilisateur), tmux, claude, gh connecté ;
#   - refuse un nom de session réservé à un orchestrateur permanent (socket du service présent) ;
#   - session absente  → crée la session NOM, fenêtre « claude », lance
#                         claude --dangerously-skip-permissions "<prompt initial avec l'URL du ticket>"
#   - session présente → ne crée RIEN (aucun doublon), affiche son état et s'y rattache ;
#   - --check : vérifications seules ; --dry-run : affiche ce qui serait fait.
# Détacher : Ctrl+B puis D. Reprendre : tmux attach -t NOM (ou relancer ce script).
set -euo pipefail

session='' dir='' ticket='' mode=run attach=1
while [[ $# -gt 0 ]]; do
  case $1 in
    --session) session=${2:-}; shift 2 ;;
    --dir) dir=${2:-}; shift 2 ;;
    --ticket) ticket=${2:-}; shift 2 ;;
    --check) mode=check; shift ;;
    --dry-run) mode=dry; shift ;;
    --no-attach) attach=0; shift ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    *) echo "✗ argument inconnu : $1" >&2; exit 2 ;;
  esac
done

fail() { echo "✗ $*" >&2; exit 1; }
ok() { echo "✓ $*"; }

[[ $(id -u) -ne 0 ]] || fail "à lancer en utilisateur non-root (ex. ubuntu), jamais avec sudo"
[[ $session =~ ^[a-z][a-z0-9-]{1,30}$ ]] || fail "--session requis : minuscules, chiffres, tirets (ex. forgeorch)"
[[ -n $dir ]] || fail "--dir requis"
[[ $ticket =~ ^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/issues/[0-9]+$ ]] \
  || fail "--ticket requis : URL https://github.com/OWNER/REPO/issues/N"
dir=$(cd "$dir" 2>/dev/null && pwd) || fail "dossier de travail introuvable"
[[ -O $dir ]] || fail "le dossier $dir n'appartient pas à $(id -un)"
case $dir in /|/root*|/etc*|/srv*|/opt*|/var*) fail "dossier de travail refusé : $dir" ;; esac
ok "utilisateur $(id -un) (non-root), dossier $dir"

command -v tmux >/dev/null || fail "tmux absent (installation : action humaine)"
claude_bin=$(command -v claude || true)
[[ -n $claude_bin ]] || fail "claude absent du PATH"
ok "tmux $(tmux -V | cut -d' ' -f2), claude $claude_bin"
if command -v gh >/dev/null && gh auth status >/dev/null 2>&1; then ok "gh connecté"; else echo "! gh non connecté : la session ne pourra pas lire le ticket"; fi

# Collision avec un orchestrateur permanent : son serveur tmux a son propre socket (convention
# ~/.local/state/<orch>/tmux.sock). On ne réutilise jamais ce socket pour un bootstrap.
if [[ -S $HOME/.local/state/$session/tmux.sock ]]; then
  echo "! un orchestrateur permanent « $session » existe (socket ~/.local/state/$session/tmux.sock) ;"
  echo "  il n'est pas concerné : cette session de bootstrap utilise le serveur tmux par défaut."
fi

prompt="Lis intégralement le ticket $ticket (corps et commentaires) et exécute-le en respectant AGENTS.md, CLAUDE.md, les autorisations et limites du ticket. Rapporte dans le ticket avec preuves (URL, SHA, état réel)."

if tmux has-session -t "=$session" 2>/dev/null; then
  ok "session « $session » déjà présente : aucune création (pas de doublon)"
  tmux list-windows -t "=$session" -F '  fenêtre #{window_index} #{window_name} : #{pane_current_command} (#{?window_active,active,inactive})'
  [[ $mode == run ]] || exit 0
  if [[ $attach -eq 1 ]]; then
    [[ -z ${TMUX:-} ]] || fail "déjà dans tmux : utiliser Ctrl+B puis S pour changer de session"
    exec tmux attach -t "=$session"
  fi
  exit 0
fi

case $mode in
  check) ok "session « $session » absente : prête à être créée"; exit 0 ;;
  dry) echo "→ tmux new-session -d -s $session -n claude -c $dir"
       echo "→ claude --dangerously-skip-permissions \"$prompt\""; exit 0 ;;
esac

tmux new-session -d -s "$session" -n claude -c "$dir" "$claude_bin" --dangerously-skip-permissions "$prompt"
sleep 1
tmux has-session -t "=$session" 2>/dev/null || fail "la session n'a pas démarré"
ok "session « $session » créée ; Claude lancé avec le ticket $ticket"
echo "  détacher : Ctrl+B puis D  •  reprendre : tmux attach -t $session  •  état : bash $0 --session $session --dir $dir --ticket $ticket --check"
if [[ $attach -eq 1 && -z ${TMUX:-} ]]; then exec tmux attach -t "=$session"; fi
