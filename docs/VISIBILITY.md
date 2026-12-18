# Contrat de visibilité opérationnelle (obligatoire, dev-template#10)

Le propriétaire doit savoir **à tout moment, depuis GitHub seul**, si un worker travaille, sur quoi,
ce qui est prêt, ce qui bloque (et qui doit agir) et ce qui est testable. Implémentation de
référence : LodyForge (`orchestrator/dashboard.py`, `ops/forgeorch/`), à reprendre par chaque profil.

## 1. Tableau de bord GitHub permanent

Issue « État du projet (tableau de bord) », **réécrite** (pas de commentaires empilés) :

- à chaque transition (prise en charge, lancement de session, fin de session, fin de cycle, livraison)
  et par un **timer indépendant toutes les 5 min** ; horodatage UTC ;
- **état du worker** : `IDLE · RUNNING · BLOCKED · PAUSED · STOPPED · ARRÊTÉ · INCONNU` ;
- **vivant = processus du service présent ET heartbeat frais émis par ce même PID**. Heartbeat plus
  vieux que `2 × POLL + 120 s` → **INCONNU**, jamais « actif » par défaut ; un drapeau (PAUSE/STOP,
  label) n'est jamais une preuve d'activité. Pendant une session, heartbeat ≤ 30 s ;
- ticket courant (session, début, tentative), sessions du jour / plafond, fusion automatique oui/non,
  **version servie** (`/healthz` public) et URL de recette ;
- **file ordonnée** et, pour chaque ticket ouvert : `à faire · prêt · en cours · en attente
  (dépendance : quoi, qui, quand) · bloqué (question exacte) · PR à relire (PR, CI) · livré à tester
  (URL, étapes) · action humaine` + **responsable** ; validé = fermé par le propriétaire ;
- la **session de bootstrap manuel** (procédure standardisée, dev-template#5) est affichée à part du worker.

## 2. Aucune attente silencieuse

Un ticket `agent:auto` qui ne peut pas démarrer reçoit **un** commentaire par situation (raison,
responsable, condition de démarrage). Un ticket bloqué porte ses questions numérotées.

## 3. E-mails

`START` à **chaque prise en charge effective** (remis avant le lancement de Claude), puis `PR_READY`
(prêt à tester : liens, résumé, étapes), `DEPLOYED`, `BLOCKED`, `FAILED`, `RESUMED`, avec les actions
attendues du propriétaire. Succès/échec SMTP journalisés, nouvel essai borné, aucun secret. Rapport
nocturne avec les mêmes informations ; jamais de fausse activité.

## 4. Fin de bootstrap

Un rapport unique : dépôt, tickets créés, état **réel** du service (preuves), URL, commandes exactes
restantes, décisions attendues, prochaines tâches.

## 5. Recette de bout en bout (à prouver une fois par projet)

Ticket réel : e-mail START reçu, heartbeat visible pendant la session, fin (PR_READY ou BLOCKED),
tableau de bord à jour à chaque étape, URL de recette.

## Migration des projets existants

Hors de ce dépôt : une issue par projet (« Appliquer docs/VISIBILITY.md »), sans perturber leurs
orchestrateurs en production.
