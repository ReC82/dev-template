#!/usr/bin/env python3
"""dev-template-master : exécute les demandes approuvées NEW / PAUSE / RESUME / FOCUS PROJECT du dépôt modèle.

Service permanent, bibliothèque standard seulement. AUCUN appel IA dans la boucle : GitHub est interrogé
toutes les 60 s ; sans demande, rien d'autre ne se passe. Format des demandes : docs/MASTER.md.

  master.py --env FICHIER loop                 service systemd (verrou exclusif)
  master.py --env FICHIER status               état lisible (lecture seule, sans verrou)
  master.py --env FICHIER register FICHIER.json   inscrit des projets existants (service arrêté)
  master.py --env FICHIER adopt SLUG           installe l'orchestrateur d'un dépôt existant déjà inscrit (service arrêté)
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / 'orchestrator')]
from engines import Engines  # noqa: E402
from provision import STEPS, Provisioner  # noqa: E402
from system import Blocked, System, load_env  # noqa: E402

KINDS = {'NEW': 'NEW', 'PAUSE': 'PAUSE', 'RESUME': 'RESUME', 'FOCUS': 'FOCUS'}
TITLE = re.compile(r'^\s*\[(NEW|PAUSE|RESUME|FOCUS) PROJECTS?\](.*)$', re.I)
END = {'DONE', 'CANCELLED'}
WAIT = {'BLOCKED', 'FAILED'}
QUIET_SECONDS = 30       # calme exigé avant d'arrêter un orchestrateur sans drain natif
DRAIN_ALERT = 4 * 3600   # un drain plus long est signalé (jamais interrompu)
RESUME_TIMEOUT = 420


def iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def norm(name: str) -> str:
    return re.sub(r'[^a-z0-9]', '', name.lower())


def parse_title(title: str) -> dict | None:
    """[PAUSE PROJECT][GO] a, b → {'kind', 'go', 'rest'} ; None si ce n'est pas une demande."""
    m = TITLE.match(title or '')
    if not m:
        return None
    rest, tags = m.group(2), []
    while (t := re.match(r'^\s*\[([^\]]*)\](.*)$', rest)):
        tags.append(t.group(1).strip().upper())
        rest = t.group(2)
    return {'kind': m.group(1).upper(), 'go': 'GO' in tags, 'rest': rest.strip()}


class Master:
    def __init__(self, env: dict, system: System | None = None):
        self.env = env
        self.sys = system or System(env)
        self.repo = env['MASTER_REPO']
        self.approvers = {x.strip() for x in env['MASTER_APPROVERS'].split(',') if x.strip()}
        self.min_issue = int(env.get('MASTER_MIN_ISSUE', '0'))
        self.poll_seconds = int(env.get('POLL_SECONDS', '60'))
        self.dir = Path(env['MASTER_STATE_DIR'])
        self.dir.mkdir(parents=True, exist_ok=True)
        self.file = self.dir / 'state.json'
        self.state = {'projects': {}, 'requests': {}, 'seen': {}, 'polls': 0}
        if self.file.exists():
            self.state.update(json.loads(self.file.read_text(encoding='utf-8')))
        self.engines = Engines(self.sys)
        self.prov = Provisioner(self)
        self.next_poll = 0.0

    # -- état durable ---------------------------------------------------------------------------
    def save(self) -> None:
        tmp = self.file.with_suffix('.tmp')
        with tmp.open('w', encoding='utf-8') as f:
            json.dump(self.state, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.file)

    def log(self, msg: str) -> None:
        line = f'{iso()} {self.sys.redact(msg)}'
        with (self.dir / 'journal.log').open('a', encoding='utf-8') as f:
            f.write(line + '\n')
        print(line, flush=True)

    @property
    def projects(self) -> dict:
        return self.state['projects']

    # -- GitHub ---------------------------------------------------------------------------------
    def poll(self) -> None:
        issues = self.sys.gh_json('api', f'repos/{self.repo}/issues?state=open&per_page=100&sort=created&direction=desc')
        opened = set()
        for it in sorted(issues or [], key=lambda x: x['number']):
            n = str(it['number'])
            opened.add(n)
            if 'pull_request' in it or it['number'] <= self.min_issue:
                continue
            p = parse_title(it['title'])
            if not p:
                continue
            req = self.state['requests'].get(n)
            if req:
                self.maybe_retry(n, req, it)
                continue
            why = self.refusal(it, p)
            if why:
                if self.state['seen'].get(n) != why:  # jamais de réponse publique à une demande non autorisée
                    self.state['seen'][n] = why
                    self.log(f'#{n} ignorée : {why}')
                continue
            body = it.get('body') or ''
            self.state['requests'][n] = {
                'kind': p['kind'], 'title': it['title'], 'rest': p['rest'], 'body': body, 'url': it['html_url'],
                'sha256': hashlib.sha256((it['title'] + '\n' + body).encode()).hexdigest(), 'author': it['user']['login'],
                'state': 'REQUESTED', 'created': iso(), 'history': [[iso(), 'REQUESTED']], 'comments': []}
            self.state['seen'].pop(n, None)
            self.log(f'#{n} acceptée : {p["kind"]} « {p["rest"]} »')
        for n, r in self.state['requests'].items():
            if r['state'] in WAIT and n not in opened:
                self.to(r, 'CANCELLED', f'#{n} fermée')
        self.state['polls'] += 1
        self.state['last_poll'] = iso()
        self.save()

    def refusal(self, it: dict, p: dict) -> str:
        """Pourquoi cette demande n'est pas approuvée ('' si elle l'est)."""
        if it['user']['login'] not in self.approvers:
            return f'auteur non autorisé ({it["user"]["login"]})'
        if not p['go']:
            return 'pas de [GO] dans le titre'
        # Le corps et le titre doivent aussi avoir été modifiés en dernier par une identité autorisée.
        owner, name = self.repo.split('/')
        q = ('query($o:String!,$n:String!,$i:Int!){repository(owner:$o,name:$n){issue(number:$i){editor{login} '
             'timelineItems(itemTypes:RENAMED_TITLE_EVENT,last:1){nodes{... on RenamedTitleEvent{actor{login}}}}}}}')
        d = self.sys.gh_json('api', 'graphql', '-f', f'query={q}', '-f', f'o={owner}', '-f', f'n={name}', '-F', f'i={it["number"]}')
        iss = d['data']['repository']['issue']
        who = [iss.get('editor')] + [x.get('actor') for x in iss['timelineItems']['nodes']]
        bad = [w['login'] for w in who if w and w['login'] not in self.approvers]
        return f'modifiée par une identité non autorisée ({bad[0]})' if bad else ''

    def maybe_retry(self, n: str, r: dict, it: dict) -> None:
        """BLOCKED / FAILED : relance si le ticket a été corrigé, ou sur un commentaire autorisé « REPRENDRE »."""
        if r['state'] not in WAIT:
            return
        body = it.get('body') or ''
        sha = hashlib.sha256((it['title'] + '\n' + body).encode()).hexdigest()
        again = sha != r['sha256']
        if not again and it.get('updated_at', '') > r.get('stopped_at', ''):
            cs = self.sys.gh_json('api', f'repos/{self.repo}/issues/{n}/comments?per_page=100&since={r["stopped_at"]}') or []
            again = any(c['user']['login'] in self.approvers and c['created_at'] > r['stopped_at']
                        and c['body'].strip().upper().startswith('REPRENDRE') for c in cs)
        if not again:
            return
        p = parse_title(it['title'])
        why = self.refusal(it, p)
        if why:
            self.log(f'#{n} : relance refusée, {why}')
            return
        r.update(title=it['title'], rest=p['rest'], body=body, sha256=sha, attempts=0, not_before=0)
        if r['kind'] != 'NEW' or not r.get('spec'):
            r.pop('targets', None)
        r['round'] = r.get('round', 0) + 1
        self.to(r, r.get('resume_state', 'REQUESTED'), 'relance autorisée')

    def comment(self, n: str, key: str, text: str) -> None:
        """Commentaire publié une seule fois par clé, même si le master s'arrête pendant l'envoi."""
        r = self.state['requests'][n]
        if key in r['comments']:
            return
        mark = f'<!-- dev-template-master {n}:{key} -->'
        if r.get('posting') == key:
            cs = self.sys.gh_json('api', f'repos/{self.repo}/issues/{n}/comments?per_page=100') or []
            if any(mark in c['body'] and c['user']['login'] in self.approvers for c in cs):
                r['comments'].append(key)
                r.pop('posting')
                self.save()
                return
        r['posting'] = key
        self.save()
        self.sys.gh('issue', 'comment', n, '--repo', self.repo, '--body', f'{mark}\n{self.sys.redact(text)}')
        r['comments'].append(key)
        r.pop('posting', None)
        self.save()

    def mail(self, event: str, n: str, key: str, **fields: str) -> None:
        r = self.state['requests'][n]
        res = self.sys.notify(event, n, r['title'], r['url'], fields, key)
        self.log(f'#{n} mail {event} : {res}')

    # -- machine à états --------------------------------------------------------------------------
    def to(self, r: dict, state: str, note: str = '') -> None:
        r['state'] = state
        r['history'].append([iso(), state] + ([note] if note else []))
        self.log(f'{r["url"].rsplit("/", 1)[-1]} → {state}' + (f' ({note})' if note else ''))
        self.save()

    def stop_request(self, n: str, r: dict, state: str, reason: str, action: str) -> None:
        r['resume_state'] = r['state']
        r['error'] = reason
        r['stopped_at'] = iso()
        key = f'{state}-{r.get("round", 0)}'
        self.to(r, state, reason)
        self.comment(n, key, f'## {state} — {r["title"]}\n\n**Cause** : {reason}\n\n**À faire** : {action}\n\n'
                             'Rien n\'a été supprimé. Pour relancer : corriger le ticket, ou commenter `REPRENDRE`.')
        self.mail(state, n, key, reason=reason, action=action, attempts=str(r.get('attempts', 0)))

    def active(self) -> list[str]:
        return [n for n, r in sorted(self.state['requests'].items(), key=lambda x: int(x[0])) if r['state'] not in END | WAIT]

    def advance(self) -> None:
        for n in self.active():
            r = self.state['requests'][n]
            if r.get('not_before', 0) > time.time():
                continue
            try:
                if r['kind'] == 'NEW':
                    self.advance_new(n, r)
                else:
                    self.advance_control(n, r)
                self.save()
            except Blocked as err:
                self.stop_request(n, r, 'BLOCKED', str(err), err.action)
            except Exception as err:  # réessai borné ; l'erreur est journalisée expurgée
                r['attempts'] = r.get('attempts', 0) + 1
                self.log(f'#{n} : {r["state"]} tentative {r["attempts"]} : {type(err).__name__}: {err}')
                if r['attempts'] >= 4:
                    self.stop_request(n, r, 'FAILED', f'{r["state"]} : {self.sys.redact(str(err))[-600:]}',
                                      'voir la cause ; les ressources créées sont conservées et réutilisées à la relance')
                else:
                    r['not_before'] = time.time() + 20 * r['attempts'] ** 2
                    self.save()

    # -- NEW PROJECT --------------------------------------------------------------------------------
    def advance_new(self, n: str, r: dict) -> None:
        if r['state'] == 'REQUESTED':
            return self.to(r, 'VALIDATING')
        if r['state'] == 'VALIDATING':
            r['spec'] = self.prov.validate(n, r)
            s = r['spec']
            self.projects[s['slug']] = {
                'name': s['name'], 'engine': 'dev', 'repo': s['repo'], 'url': s['url'], 'service': f'dev-{s["slug"]}.service',
                'tmux': [f'{s["slug"]}-dev'], 'state_dir': f'/var/lib/dev-{s["slug"]}', 'desired': 'RUNNING',
                'observed': 'PROVISIONING', 'request': n, 'port': s['port'], 'type': s['type']}
            self.save()
            self.comment(n, 'START', f'## START — {s["name"]}\n\nDemande validée et figée (sha256 `{r["sha256"][:16]}`).\n\n'
                         f'| | |\n|---|---|\n| Dépôt privé | `{s["repo"]}` |\n| URL | {s["url"]} |\n| Type | {s["type"]} |\n'
                         f'| Service / session tmux | `dev-{s["slug"]}.service` / `{s["slug"]}-dev` |\n'
                         f'| Fusion et déploiement automatiques | {"oui" if s["auto_merge"] else "non (fusion par le propriétaire)"} |')
            self.mail('START', n, 'START', plan=f'dépôt privé {s["repo"]}, {s["url"]}, orchestrateur dev-{s["slug"]}, vérification réelle')
            r['step'] = 0
            return self.to(r, 'PROVISIONING')
        step = r.get('step', 0)
        name, phase, fn = STEPS[step]
        if r['state'] != phase:
            self.to(r, phase)
        done = fn(self.prov, n, r, r['spec'])
        if done is False:  # attente (CI…) : on repasse sans consommer de tentative
            r['not_before'] = time.time() + 10
            return
        self.log(f'#{n} étape « {name} » faite')
        r.update(step=step + 1, attempts=0)
        self.save()
        if r['step'] == len(STEPS):
            self.finish_new(n, r)

    def finish_new(self, n: str, r: dict) -> None:
        s, p = r['spec'], self.projects[r['spec']['slug']]
        p['observed'] = 'RUNNING'
        proof = r['proof']
        self.comment(n, 'RUNNING', f'## FIN — {s["name"]} est en service\n\n' + '\n'.join(f'- {k} : {v}' for k, v in proof.items())
                     + f'\n\nChatGPT peut créer les tickets dans https://github.com/{s["repo"]}/issues avec le label `agent:auto` : '
                       'l\'orchestrateur les prend seul. Suspension : `[PAUSE PROJECT][GO] ' + s['slug'] + '`.')
        self.mail('DEPLOYED', n, 'RUNNING', pr=f'https://github.com/{s["repo"]}', sha=proof['Commit'].strip('`'), public_url=s['url'],
                  healthz=f'commit = {proof["Commit"]}', tests=proof['Vérifications'])
        self.close(n, r)

    def close(self, n: str, r: dict) -> None:
        self.to(r, 'DONE')
        self.sys.gh('issue', 'close', n, '--repo', self.repo, check=False)

    # -- PAUSE / RESUME / FOCUS --------------------------------------------------------------------
    def resolve(self, text: str) -> list[str]:
        """Noms ou alias séparés par des virgules → slugs du registre ; nom inconnu = BLOCKED."""
        index = {}
        for slug, p in self.projects.items():
            for a in [slug, p['name'], *p.get('aliases', [])]:
                index[norm(a)] = slug
        out, unknown = [], []
        for part in re.split(r',|;|\bet\b', text.split('—')[0]):
            if part.strip():
                slug = index.get(norm(part))
                (out if slug else unknown).append(slug or part.strip())
        if unknown or not out:
            raise Blocked(f'projet inconnu : {", ".join(unknown)[:200] or "aucun nom dans le titre"}',
                          'noms acceptés : ' + ', '.join(sorted(self.projects)))
        return list(dict.fromkeys(out))

    def advance_control(self, n: str, r: dict) -> None:
        if r['state'] == 'REQUESTED':
            names = self.resolve(r['rest'])
            if r['kind'] == 'FOCUS':
                r['keep'] = names
                names = [s for s, p in self.projects.items() if s not in names and p['engine'] != 'none'
                         and (p['desired'] == 'RUNNING' or p.get('pause_request') == n)]
            for s in names:
                if self.projects[s]['engine'] == 'none':
                    raise Blocked(f'{s} n\'a pas d\'orchestrateur automatique : rien à suspendre ni à reprendre',
                                  'retirer ce projet du titre')
                if self.projects[s]['observed'] == 'PROVISIONING':
                    raise Blocked(f'{s} est en cours de création (#{self.projects[s].get("request")})', 'attendre la fin, puis commenter REPRENDRE')
            r['targets'] = {s: 'PENDING' for s in names}
            if r['kind'] == 'RESUME':
                for s in names:
                    self.begin_resume(n, s)
                self.to(r, 'RESUMING')
            else:
                for s in names:
                    self.begin_pause(n, s)
                self.to(r, 'DRAINING')
            verb = 'Reprise' if r['kind'] == 'RESUME' else 'Pause différée'
            rule = '' if r['kind'] == 'RESUME' else ('\n\nAucun nouveau ticket n\'est pris. Un ticket déjà engagé va jusqu\'au bout, '
                                                     'puis l\'orchestrateur s\'arrête. Sites et données ne sont pas touchés.')
            self.comment(n, f'START-{r.get("round", 0)}', f'## START — {verb}\n\nProjets : ' + (', '.join(f'`{s}`' for s in names) or 'aucun') + rule)
            self.mail('START', n, f'START-{r.get("round", 0)}', plan=f'{verb} : {", ".join(names)}')
            return
        for s, st in r['targets'].items():
            if st in ('PENDING', 'WAITING'):
                r['targets'][s] = (self.step_resume if r['kind'] == 'RESUME' else self.step_pause)(n, r, s)
                self.save()
        if all(v not in ('PENDING', 'WAITING') for v in r['targets'].values()):
            self.finish_control(n, r)

    def begin_pause(self, n: str, slug: str) -> None:
        p = self.projects[slug]
        if p['desired'] == 'PAUSED':
            return
        p.update(desired='PAUSED', pause_request=n, drain_since=time.time(), quiet_since=0, http_before=self.sys.http(p.get('url')))
        p['was_active'] = self.sys.active(p['service'])
        p['observed'] = 'PAUSE_REQUESTED'
        self.save()  # intention écrite avant d'agir : reprise sûre après un arrêt brutal

    def step_pause(self, n: str, r: dict, slug: str) -> str:
        p = self.projects[slug]
        if p['desired'] != 'PAUSED':
            return 'CANCELLED'  # une reprise plus récente l'emporte
        if p['observed'] == 'PAUSED':
            return 'PAUSED'
        d = self.engines.drain(p)  # idempotent : bloque la prise de tickets, puis observe
        p['note'] = d['note']
        if p['observed'] == 'PAUSE_REQUESTED':
            p['observed'] = 'DRAINING'
            self.log(f'{slug} : DRAINING — {d["note"]}')
        if not d['done']:
            p['quiet_since'] = 0
            self.alert_drain(n, slug, p, d)
            return 'WAITING'
        if not d['certain']:
            p['quiet_since'] = p.get('quiet_since') or time.time()
            if time.time() - p['quiet_since'] < QUIET_SECONDS:
                return 'WAITING'
        for unit in [p['service'], *p.get('extra_units', [])]:
            self.sys.sudo('systemctl', 'disable', '--now', unit)
        if self.sys.active(p['service']):
            raise RuntimeError(f'{p["service"]} encore actif après l\'arrêt')
        left = [s for s in p.get('tmux', []) if not self.sys.tmux_close(s, self.dir / 'consoles')]
        p.update(observed='PAUSED', paused_at=iso(), left=left, http_after=self.sys.http(p.get('url')))
        self.log(f'{slug} : PAUSED')
        return 'PAUSED'

    def alert_drain(self, n: str, slug: str, p: dict, d: dict) -> None:
        late = time.time() - p['drain_since'] > DRAIN_ALERT
        why = d.get('stuck') or ('la fin du ticket engagé prend plus de 4 h' if late else '')
        if why and p.get('alerted') != n + why:
            p['alerted'] = n + why
            key = 'ATTENTE-' + slug + '-' + hashlib.sha256(why.encode()).hexdigest()[:6]
            self.comment(n, key, f'## Pause en attente — `{slug}`\n\n{why}. État : {d["note"]}.\n\nRien n\'est interrompu ni abandonné ; '
                                 'aucun nouveau ticket n\'est pris. `[RESUME PROJECT][GO] ' + slug + '` annule la pause.')
            self.mail('BLOCKED', n, key, reason=f'{slug} : {why}', action='regarder le ticket engagé, ou annuler la pause')

    def begin_resume(self, n: str, slug: str) -> None:
        p = self.projects[slug]
        if p['desired'] == 'RUNNING' and p['observed'] == 'RUNNING' and self.sys.active(p['service']):
            return
        p.update(desired='RUNNING', observed='RESUMING', resume_request=n, resumed_at=time.time())
        self.save()

    def step_resume(self, n: str, r: dict, slug: str) -> str:
        p = self.projects[slug]
        if p['desired'] != 'RUNNING':
            return 'CANCELLED'
        if p['observed'] == 'RUNNING':
            return 'RUNNING'
        if not self.sys.active(p['service']):
            self.sys.capacity()
        self.engines.resume(p)
        for unit in [*p.get('extra_units', []), p['service']]:
            self.sys.sudo('systemctl', 'enable', '--now', unit)
        beat = self.engines.heartbeat(p)
        if self.sys.active(p['service']) and beat > p['resumed_at']:
            p.update(observed='RUNNING', note='', heartbeat=iso(beat))
            self.log(f'{slug} : RUNNING, battement {iso(beat)}')
            return 'RUNNING'
        if time.time() - p['resumed_at'] > RESUME_TIMEOUT:
            p['resumed_at'] = time.time()
            raise Blocked(f'{slug} : service {"actif" if self.sys.active(p["service"]) else "inactif"} mais aucun battement de cœur depuis la reprise',
                          f'lire le journal de {p["service"]}')
        return 'WAITING'

    def finish_control(self, n: str, r: dict) -> None:
        rows = []
        for s, st in r['targets'].items():
            p = self.projects[s]
            unit = f'{self.sys.unit("is-active", p["service"])} / {self.sys.unit("is-enabled", p["service"])}'
            if r['kind'] == 'RESUME':
                proof = f'battement {p.get("heartbeat", "—")}'
            else:
                proof = p.get('note', '') + (f' ; session tmux laissée ouverte (occupée) : {", ".join(p["left"])}' if p.get('left') else '')
            site = f'{p.get("url") or "—"} {self.sys.http(p.get("url")) or ""}'
            if r['kind'] != 'RESUME' and p.get('url'):
                site += f' (avant : {p.get("http_before")})'
            rows.append(f'| `{s}` | {st} | `{p["service"]}` {unit} | {proof} | {site} |')
        what = 'Reprise' if r['kind'] == 'RESUME' else 'Pause'
        self.comment(n, f'FIN-{r.get("round", 0)}', f'## FIN — {what}\n\n| Projet | État | Service actif / au démarrage | Preuve | Site |\n|---|---|---|---|---|\n'
                     + '\n'.join(rows))
        self.mail('REPORT', n, f'FIN-{r.get("round", 0)}', summary=f'{what} terminée : ' + ', '.join(f'{s} {v}' for s, v in r['targets'].items()))
        self.close(n, r)

    # -- surveillance --------------------------------------------------------------------------------
    def upgrade(self, slug: str, p: dict) -> None:
        """Aligne l'orchestrateur du projet sur la version du master, une fois son ticket en cours terminé."""
        run = p['observed'] == 'RUNNING'
        if run:
            d = self.engines.drain(p)
            if not (d['done'] and d['certain']):
                return
            self.sys.sudo('systemctl', 'stop', p['service'])
            self.engines.resume(p)
        self.prov.install_orch(*p['orch'], start=run)
        p['version'] = self.prov.version()
        self.log(f'{slug} : orchestrateur mis à jour ({p["version"]})')

    def console(self, slug: str) -> None:
        orch = f'{sys.executable} /opt/dev-{slug}/orchestrator/orch.py --env /etc/dev-{slug}/orch.env'
        self.sys.tmux_ensure(f'{slug}-dev', [
            ('session', f'{orch} follow'), ('journal', f'tail -n 100 -F {self.projects[slug]["state_dir"]}/logs/orch.log'),
            ('etat', f'watch -n 15 -t "{orch} status | head -60"')])

    def watch(self) -> None:
        """Consoles tmux recréées si elles manquent ; écart entre état voulu et état réel signalé une fois."""
        self.sys.tmux_ensure('dev-template-master', [
            ('etat', f'watch -n 5 -t {sys.executable} {HERE}/master.py --env {self.env["MASTER_ENV_FILE"]} status'),
            ('journal', f'tail -n 100 -F {self.dir}/journal.log')])
        for slug, p in self.projects.items():
            if p['engine'] == 'none' or p['observed'] not in ('RUNNING', 'PAUSED'):
                continue
            if p['observed'] == 'PAUSED' and p.get('left'):  # session occupée au moment de la pause : réessai une fois calme
                p['left'] = [s for s in p['left'] if not self.sys.tmux_close(s, self.dir / 'consoles')]
                if not p['left']:
                    self.log(f'{slug} : session tmux restante fermée')
            if p['engine'] == 'dev' and p.get('orch') and p.get('version') != self.prov.version():
                self.upgrade(slug, p)
            up = self.sys.active(p['service'])
            if p['engine'] == 'dev' and p['observed'] == 'RUNNING' and up:
                self.console(slug)
            wrong = up != (p['observed'] == 'RUNNING')
            p['drift'] = p.get('drift', 0) + 1 if wrong else 0
            if p['drift'] == 3:
                what = 'arrêté alors qu\'il doit tourner' if not up else 'actif alors qu\'il est suspendu'
                self.log(f'ÉCART {slug} : {p["service"]} {what}')
                self.sys.notify('BLOCKED', '', f'{slug} : service {what}', f'https://github.com/{self.repo}', {
                    'reason': f'{p["service"]} {what} (changement fait hors du master)',
                    'action': f'[RESUME PROJECT][GO] {slug} ou [PAUSE PROJECT][GO] {slug}'}, f'drift-{slug}-{iso()[:13]}')

    def tick(self) -> None:
        if time.time() >= self.next_poll:
            self.next_poll = time.time() + self.poll_seconds
            self.sys.flush_mail()
            self.watch()
            self.poll()
        self.advance()

    def loop(self) -> None:
        self.log(f'démarrage (pid {os.getpid()}, {len(self.projects)} projets, {len(self.active())} demande(s) en cours)')
        self.state['started'] = iso()
        while True:
            try:
                self.tick()
            except Exception as err:  # GitHub injoignable, etc. : le service continue
                self.log(f'erreur : {type(err).__name__}: {err}')
            ready = any(self.state['requests'][n].get('not_before', 0) <= time.time() for n in self.active())
            time.sleep(3 if ready else max(1, min(self.next_poll - time.time(), 10 if self.active() else 60)))

    def status(self) -> str:
        age = '—'
        if self.state.get('last_poll'):
            age = f'{int(time.time() - datetime.strptime(self.state["last_poll"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp())} s'
        out = [f'dev-template-master — dernière lecture GitHub il y a {age} ({self.state["polls"]} lectures)', '',
               f'{"PROJET":20} {"VOULU":8} {"OBSERVÉ":15} {"SERVICE":26} URL']
        for s, p in sorted(self.projects.items()):
            out.append(f'{s:20} {p["desired"]:8} {p["observed"]:15} {p.get("service") or "—":26} {p.get("url") or "—"}')
        out += ['', 'DEMANDES']
        for n, r in sorted(self.state['requests'].items(), key=lambda x: -int(x[0]))[:12]:
            out.append(f'#{n:5} {r["state"]:13} {r["kind"]:7} {r["rest"][:60]}')
        return '\n'.join(out)


def main() -> int:
    ap = argparse.ArgumentParser(description='dev-template-master')
    ap.add_argument('--env', required=True)
    ap.add_argument('cmd', choices=['loop', 'status', 'register', 'adopt'])
    ap.add_argument('arg', nargs='?')
    a = ap.parse_args()
    env = load_env(a.env)
    env['MASTER_ENV_FILE'] = a.env
    if a.cmd == 'status':
        print(Master(env).status())
        return 0
    lock = open(Path(env['MASTER_STATE_DIR']) / 'master.lock', 'w')
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print('✗ un master tourne déjà (verrou)', file=sys.stderr)
        return 1
    m = Master(env)
    if a.cmd == 'loop':
        m.loop()
    elif a.cmd == 'register':  # n'écrase jamais l'état d'un projet déjà inscrit
        for slug, p in json.loads(Path(a.arg).read_text(encoding='utf-8')).items():
            m.projects.setdefault(slug, p)
        m.save()
        print(m.status())
    elif a.cmd == 'adopt':
        m.prov.adopt(a.arg)
        m.save()
        print(m.status())
    return 0


if __name__ == '__main__':
    sys.exit(main())
