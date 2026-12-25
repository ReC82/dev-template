# Profil micro-projets publics : `https://<slug>.dev.lodylands.com`

Pour les petits projets **publics, statiques ou sans données sensibles** (outils gratuits, jeux, pages
évènementielles). Aucune intervention DNS ni achat par projet : le DNS **wildcard** `*.dev.lodylands.com`
(type A → `3.226.216.90`, chez One.com, créé une fois par le propriétaire) pointe déjà sur le serveur AWS.

Premier cas réel : Bingo2027 (`ReC82/bingo2027`, dev-template#12) → https://bingo2027.dev.lodylands.com.

## Ce que fait `ops/devsites/devsite`

| Commande (root) | Effet |
|---|---|
| `devsite init --apply` | **une fois par serveur** : catch-all `*.dev.lodylands.com` — sous-domaine non provisionné refusé (HTTP 444, handshake TLS refusé via `ssl_reject_handshake`) ; seul `/.well-known/acme-challenge/` répond ; en-têtes de sécurité communs dans `snippets/devsites-headers.conf` |
| `devsite add <slug> --static --apply` | vérifie que `<slug>.dev.lodylands.com` résout vers l'IP attendue, crée `/srv/<slug>/` (propriété ubuntu), obtient un **certificat individuel HTTP-01** (certbot webroot, jamais de wildcard DNS-01), installe le vhost dédié, `nginx -t` **avant** reload (sinon état précédent restauré), inscrit le site dans `/etc/devsites/registry.tsv` |
| `devsite add <slug> --port <N> --apply` | idem pour une application locale `127.0.0.1:<N>` (proxy) |
| `devsite remove <slug> --apply` | retire le vhost (effectif après le reload gracieux, quelques secondes ; certificat et `/srv/<slug>` conservés) |
| `devsite list` | sites provisionnés |

Sans `--apply`, chaque commande affiche le plan sans rien modifier. Slug : `a-z0-9-`, 2 à 40 caractères.
Les noms exacts priment toujours sur le wildcard : les autres sites du serveur ne sont jamais touchés.

Vhost statique : CSP stricte `default-src 'self'`, HSTS, nosniff, COOP, Permissions-Policy ; `/assets/`
en cache immuable ; `/healthz` sans cache ; **aucun journal contenant l'IP des visiteurs** (accès et 404).
Pages vues comptées par un journal **agrégé** `devsites_anon` (`/var/log/nginx/devsites-<slug>.log` : heure, code,
chemin sans paramètres, nom du site d'origine — ni IP, ni user-agent ; rotation 14 jours). À mentionner dans la page Confidentialité du projet.

## Déploiement sans root : `ops/devsites/deploy-static.sh`

```bash
DEVSITE_SLUG=<slug> ops/devsites/deploy-static.sh deploy main   # build du commit → /srv/<slug>/releases/<sha>, bascule atomique, healthz + smoke publics, retour auto
DEVSITE_SLUG=<slug> ops/devsites/deploy-static.sh rollback
```

Contrat : `scripts/gate.sh` produit `dist/` avec `dist/healthz` = `{"ok": true, "commit": "<BUILD_SHA>"}` ;
`config/smoke.txt` liste les contrôles publics. nginx sert directement les fichiers : **aucun processus** ajouté.

## Installation sur le serveur (une fois, root)

```bash
sudo install -d -m 0755 /opt/devsites
sudo install -m 0755 ops/devsites/devsite ops/devsites/deploy-static.sh /opt/devsites/
sudo install -m 0644 ops/devsites/*.tmpl ops/devsites/headers.conf ops/devsites/anon-log.conf /opt/devsites/
sudo ln -sfn /opt/devsites/devsite /usr/local/sbin/devsite
sudo devsite init --apply
```

Moindre privilège (facultatif, si le compte orchestrateur n'a pas `sudo` complet) :
`/etc/sudoers.d/devsites` → `ubuntu ALL=(root) NOPASSWD: /usr/local/sbin/devsite add *, /usr/local/sbin/devsite list`.

## Nouveau micro-projet : séquence complète, sans DNS

1. Dépôt depuis le modèle, `scripts/init_project.py --stack static --domain <slug>.dev.lodylands.com …`.
2. `sudo devsite add <slug> --static --apply` → `https://<slug>.dev.lodylands.com` en HTTPS en ~30 s.
3. `DEVSITE_SLUG=<slug> ops/devsites/deploy-static.sh deploy main` après chaque fusion.
4. Passage ultérieur sur un domaine dédié : nouveau vhost/certificat sur ce domaine, même `/srv/<slug>/current`,
   aucun changement de code (URLs relatives, canonical paramétré au build).

## Limites et règles

- Origine **par sous-domaine** : stockage local et service workers isolés par projet. Ne pas y héberger
  d'application authentifiée ou de données sensibles sans revue (`docs/SECURITY.md`).
- Let's Encrypt : 50 certificats par semaine et par domaine enregistré — largement suffisant.
- Le wildcard ne crée aucune exposition : un sous-domaine non provisionné est refusé par le catch-all.
