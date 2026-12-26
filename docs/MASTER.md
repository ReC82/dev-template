# dev-template-master : créer, suspendre et reprendre un projet depuis GitHub

Service permanent du serveur. Toutes les 60 secondes, il lit les tickets ouverts du dépôt modèle et exécute les
demandes approuvées. Quand il n'y a rien à faire, il n'appelle aucune IA. Il ne crée ni ne priorise aucun ticket
fonctionnel : c'est le rôle de ChatGPT.

## Demandes

Une demande est approuvée si son **auteur** est dans `MASTER_APPROVERS`, si le titre porte `[GO]`, et si personne
d'autre n'a modifié le ticket. Toute autre demande est ignorée, sans réponse. Le contenu accepté est figé.

| Titre | Effet |
|---|---|
| `[NEW PROJECT][GO] Nom` | crée le projet décrit dans le corps |
| `[PAUSE PROJECT][GO] slug, slug` | pause différée |
| `[RESUME PROJECT][GO] slug` | reprend, ou annule une pause en attente |
| `[FOCUS PROJECT][GO] slug, slug` | pause différée de tous les **autres** projets ; jamais du master |

Le texte après ` — ` dans un titre PAUSE, RESUME ou FOCUS est libre.

### Corps d'un NEW PROJECT

Un seul bloc `projet`, puis le brief en texte libre (copié dans `plan/brief.md`) :

````markdown
```projet
slug: mon-projet
nom: Mon Projet
type: static
fusion_auto: non
api_ia: aucune
langues: fr
```

Brief : ce que fait le produit, pour qui, limites.
````

| Clé | Valeurs | Défaut |
|---|---|---|
| `slug` | 3 à 26 caractères `a-z 0-9 -` ; donne `https://<slug>.<zone>` | obligatoire |
| `nom` | 60 caractères au plus | obligatoire |
| `type` | `static`, `node`, `python` | obligatoire |
| `fusion_auto` | `oui` = fusion et déploiement automatiques après la porte locale ; `non` = le propriétaire fusionne, puis le déploiement est automatique | `non` |
| `api_ia` | `openai`, `anthropic` : l'application reçoit la clé existante du serveur (`OPENAI_API_KEY_FILE`, `ANTHROPIC_API_KEY_FILE`) | `aucune` |
| `langues` | `fr`, `fr,en`… | `fr` |

**Le dépôt modèle est public** : ne mettre ni secret ni information confidentielle dans une demande.

## Ce qui est créé

Dépôt privé `<slug>`, site HTTPS, labels et tableau de bord, `dev-<slug>.service`, session tmux `<slug>-dev`
(observation seulement), `web-<slug>.service` pour `node` et `python`. États : `REQUESTED` → `VALIDATING` →
`PROVISIONING` → `BOOTSTRAPPING` → `VERIFYING` → `DONE`. Le projet est `RUNNING` après contrôle du site public au bon
commit, de la CI, du battement de cœur de l'orchestrateur et d'une réponse de Claude Code (seul appel IA du master).

`BLOCKED` = décision nécessaire ; `FAILED` = quatre essais ratés. Rien n'est supprimé. Pour relancer : corriger le
ticket ou commenter `REPRENDRE`. Fermer le ticket annule la demande.

## Pause différée

`PAUSE_REQUESTED` → `DRAINING` → `PAUSED`. Aucun nouveau ticket n'est pris ; le ticket engagé va jusqu'au bout (tests,
fusion et déploiement autorisés, rapport) ; ensuite le service est arrêté et désactivé, et la session tmux fermée si
rien n'y travaille (son affichage est gardé dans `consoles/`). Un ticket coincé est signalé, jamais interrompu.
Site, données et services web ne sont pas touchés. L'état survit à un redémarrage.

Trois familles d'orchestrateurs sont gérées (`master/engines.py`) : `dev` (drain natif), `flag` et `lq` (anciens).
Limite de `flag` : un ticket entre deux sessions ne peut pas avancer pendant une pause ; il est signalé.

## Mise à jour des orchestrateurs

Après une mise à jour du master, chaque orchestrateur `dev-<slug>` reçoit la même version, une fois son ticket en
cours terminé. Un déploiement raté ajoute `agent:blocked` au ticket ; retirer ce label relance la livraison seule.

## Exploitation

```bash
dev-template-master                     # état des projets et des demandes
tmux attach -t dev-template-master      # console, recréée en une minute si elle disparaît
journalctl -u dev-template-master -f
master/install.sh [REF]                 # installer ou mettre à jour (tests d'abord ; l'ancienne version reste en .old)
```

Configuration : `/etc/dev-template-master/master.env` (modèle : `master/master.env.example`, aucun secret).
État et journal : `/var/lib/dev-template-master/`. Un verrou empêche deux masters. Inscrire un projet existant, service
arrêté : `dev-template-master register fichier.json`, puis au besoin `adopt slug`.

| Symptôme | À regarder |
|---|---|
| demande sans réponse | `journal.log` : la raison y est écrite (auteur, `[GO]` absent, numéro trop ancien) |
| « capacité insuffisante » | suspendre un projet, puis `REPRENDRE` |
| service « arrêté alors qu'il doit tourner » | `journalctl -u dev-<slug>` ; `[RESUME PROJECT][GO] slug` |
| « Claude Code ne répond pas » | connexion Claude Code du serveur ou quota |

Sécurité : le texte d'un ticket n'est jamais passé à un shell ; aucun port n'est ouvert ; seuls le fournisseur, le
modèle et le coût des sessions sont journalisés. Le master utilise `sudo` pour systemd, `devsite` et `/etc` : le
compte qui l'exécute est donc aussi puissant que root.
