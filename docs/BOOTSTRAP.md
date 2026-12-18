# Bootstrap manuel d'un projet (obligatoire tant que MasterOrch n'est pas opérationnel)

Exigence du 18/12/2026 (dev-template#5) : la première session Claude Code d'un projet se lance par
une procédure **complète, prête à copier-coller depuis SSH, sans étape implicite**. Script idempotent :
`scripts/bootstrap-session.sh` (sans sudo, sans secret). Cible à terme : MasterOrch (dev-template#6),
sans aucune intervention manuelle. Exemple réel : LodyForge (dev-template#8), session `forgeorch`.

## Deux sessions à ne jamais confondre

| | Session de **bootstrap** | **Orchestrateur permanent** |
|---|---|---|
| Rôle | session interactive lancée une fois par le propriétaire pour exécuter le ticket de création | traite ensuite les tickets `agent:auto` |
| tmux | session `<orch>` sur le serveur tmux **par défaut** de l'utilisateur | session `<orch>-svc` sur le **socket propre** `~/.local/state/<orch>/tmux.sock`, démarrée par `<orch>.service` |
| Observer | `tmux attach -t <orch>` | `<orch> attach` |

Le service ne réutilise jamais le nom ni le serveur tmux de la session de bootstrap : aucune collision,
même quand l'orchestrateur est installé **depuis** la session de bootstrap.

## Procédure (remplacer `<orch>`, `<owner>/<repo>`, `<slug>`, `<N>` ; ChatGPT les remplit pour le projet)

```bash
# 1. Utilisateur non-root
ssh ubuntu@<ip-du-serveur>
whoami                                   # attendu : ubuntu (jamais root ; pas de sudo ici)

# 2. Session existante ? (ne jamais en créer une seconde)
tmux has-session -t <orch> 2>/dev/null && echo "existe : tmux attach -t <orch>" || echo "absente"

# 3a. Dépôt pas encore créé (premier bootstrap) : dossier de travail = ~
tmux new-session -s <orch> -n claude -c ~ \
  "claude --dangerously-skip-permissions 'Lis intégralement le ticket https://github.com/<owner>/dev-template/issues/<N> et exécute-le.'"

# 3b. Dépôt existant : dossier de travail validé + script idempotent
cd ~/projects/<slug> && git remote get-url origin          # attendu : https://github.com/<owner>/<repo>.git
bash scripts/bootstrap-session.sh --session <orch> --dir ~/projects/<slug> \
     --ticket https://github.com/<owner>/<repo>/issues/<N> --check     # vérifications seules
bash scripts/bootstrap-session.sh --session <orch> --dir ~/projects/<slug> \
     --ticket https://github.com/<owner>/<repo>/issues/<N>             # crée OU se rattache

# 4. Détacher sans arrêter Claude : Ctrl+B puis D
# 5. Reprendre : tmux attach -t <orch>   (ou relancer la commande 3b)
# 6. Vérifier : tmux ls ; bash scripts/bootstrap-session.sh … --check
```

Session existante : le script ne crée rien, liste ses fenêtres et s'y rattache. La fermer
volontairement (`tmux kill-session -t <orch>`) seulement après avoir vérifié qu'aucun travail n'y est
en cours ; ne jamais tuer `<orch>-svc` (utiliser `<orch> stop`).
