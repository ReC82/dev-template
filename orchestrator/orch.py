#!/usr/bin/env python3
"""Orchestrateur de référence (Python 3, bibliothèque standard ; outils externes : git, gh, claude).

Il travaille SANS ChatGPT connecté : il consomme les issues GitHub `agent:auto`, envoie l'e-mail START
avant de lancer Claude Code dans un worktree dédié, lit le rapport JSON de la session, passe la porte
locale, puis (si autorisé par la configuration) fusionne, déploie et vérifie l'URL publique.
DONE n'existe qu'après fusion + déploiement + smoke public réussi.

  orch.py --env /etc/<orch>/orch.env cycle     # une passe (pour un timer systemd)
  orch.py --env … loop                         # boucle (service systemd ou fenêtre tmux)
  orch.py --env … status | pause | resume | stop
  orch.py --env … drain                        # pause différée : finit le ticket engagé, n'en prend aucun autre
  orch.py --env … follow                       # suit la session en cours (console tmux, lecture seule)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from notify import Config as NotifyConfig, Notifier, iso, redact  # noqa: E402

HERE = Path(__file__).resolve().parent
PRIORITIES = {'priority:P0': 0, 'priority:P1': 1, 'priority:P2': 2}
SKIP_LABELS = {'agent:blocked', 'agent:human'}
FINAL = {'DONE', 'FAILED'}


def load_env(path: str | None) -> dict:
    env = dict(os.environ)
    if path:
        for line in Path(path).read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            k, v = line.split('=', 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


class Orchestrator:
    def __init__(self, env: dict):
        self.env = env
        g = env.get
        self.name = g('ORCH_NAME', 'orch')
        self.repo = g('GITHUB_REPO', '')
        self.repo_dir = Path(g('REPO_DIR', '.'))
        self.worktrees = Path(g('WORKTREES_DIR', str(self.repo_dir.parent / 'worktrees')))
        self.state_dir = Path(g('ORCH_STATE_DIR', '.orch-state'))
        self.gh = g('GH_BIN', 'gh')
        self.claude = g('CLAUDE_BIN', 'claude')
        self.claude_args = shlex.split(g('CLAUDE_ARGS', '-p'))
        self.session_timeout = int(g('SESSION_TIMEOUT_MINUTES', '120')) * 60
        self.max_attempts = int(g('MAX_ATTEMPTS', '2'))
        self.max_sessions_day = int(g('MAX_SESSIONS_PER_DAY', '6'))
        self.gate_cmd = g('GATE_CMD', 'scripts/check-contract.sh')
        self.auto_merge = g('AUTO_MERGE', '0') == '1'
        self.deploy_cmd = g('DEPLOY_CMD', '')
        self.public_url = g('PUBLIC_URL', '')
        self.smoke_file = g('SMOKE_FILE', 'config/smoke.txt')
        self.base_branch = g('BASE_BRANCH', 'main')
        self.state_dir.mkdir(parents=True, exist_ok=True)
        (self.state_dir / 'sessions').mkdir(exist_ok=True)
        (self.state_dir / 'logs').mkdir(exist_ok=True)
        ncfg = dict(env)
        ncfg.setdefault('NOTIFY_STATE_DIR', str(self.state_dir / 'notify'))
        ncfg.setdefault('ORCH_NAME', self.name)
        self.notifier = Notifier(NotifyConfig(ncfg))
        self.state_file = self.state_dir / 'state.json'
        self.state = self._load()

    # -- état -----------------------------------------------------------------------------------
    def _load(self) -> dict:
        if self.state_file.exists():
            return json.loads(self.state_file.read_text(encoding='utf-8'))
        return {'tickets': {}, 'sessions': []}

    def save(self) -> None:
        tmp = self.state_file.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding='utf-8')
        os.replace(tmp, self.state_file)

    def log(self, msg: str) -> None:
        line = f'{iso()} {redact(msg, self.env)}'
        with (self.state_dir / 'logs' / 'orch.log').open('a', encoding='utf-8') as f:
            f.write(line + '\n')
        print(line, flush=True)

    def ticket(self, n: int | str) -> dict:
        return self.state['tickets'].setdefault(str(n), {'status': 'READY', 'attempts': 0})

    # -- outils externes -------------------------------------------------------------------------
    def run(self, args: list[str], cwd: Path | None = None, timeout: int = 300, check: bool = True,
            env_extra: dict | None = None) -> subprocess.CompletedProcess:
        env = dict(self.env)
        env.update(env_extra or {})
        p = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout, env=env)
        if check and p.returncode != 0:
            raise RuntimeError(f'{args[0]} {" ".join(args[1:3])} → code {p.returncode} : {redact(p.stderr.strip()[-400:], self.env)}')
        return p

    def gh_json(self, *args: str):
        out = self.run([self.gh, *args]).stdout
        return json.loads(out or 'null')

    # -- commandes de contrôle -------------------------------------------------------------------
    def paused(self) -> str:
        for flag in ('STOP', 'PAUSE'):
            if (self.state_dir / flag).exists():
                return flag
        return ''

    def sessions_today(self) -> int:
        today = datetime.now(timezone.utc).strftime('%Y-%m-%d')
        return sum(1 for s in self.state['sessions'] if s.get('start', '').startswith(today))

    def draining(self) -> str:
        """Jeton du drain demandé (contenu du drapeau DRAIN), ou vide."""
        try:
            return (self.state_dir / 'DRAIN').read_text(encoding='utf-8').strip() or 'drain'
        except FileNotFoundError:
            return ''

    @staticmethod
    def engaged(t: dict) -> bool:
        """Ticket déjà pris en charge et pas encore arrivé à une borne propre."""
        return t.get('status') == 'RUNNING' or (t.get('status') == 'READY' and bool(t.get('claimed')))

    def heartbeat(self, phase: str) -> None:
        tmp = self.state_dir / 'heartbeat.tmp'
        tmp.write_text(json.dumps({'at': iso(), 'pid': os.getpid(), 'phase': phase}), encoding='utf-8')
        os.replace(tmp, self.state_dir / 'heartbeat.json')

    # -- sélection --------------------------------------------------------------------------------
    def queue(self) -> list[dict]:
        issues = self.gh_json('issue', 'list', '--repo', self.repo, '--state', 'open', '--label', 'agent:auto',
                              '--limit', '100', '--json', 'number,title,labels,url') or []
        eligible = []
        for it in issues:
            labels = {lb['name'] for lb in it.get('labels', [])}
            t = self.ticket(it['number'])
            t.update(title=it['title'], url=it['url'])
            prio = min([PRIORITIES[lb] for lb in labels if lb in PRIORITIES] or [2])
            t['priority'] = f'P{prio}'
            if t['status'] == 'BLOCKED' and 'agent:blocked' not in labels:
                self.log(f'#{it["number"]} : agent:blocked retiré par le propriétaire → relance')
                # déjà fusionné : c'est la livraison qui reprend, pas une nouvelle session
                t.update(status='WAITING_OWNER' if t.get('merge_sha') else 'READY', attempts=0)
            if labels & SKIP_LABELS or t['status'] in FINAL | {'WAITING_OWNER', 'BLOCKED'}:
                continue
            if t.get('deps') and any(self.ticket(d).get('status') != 'DONE' for d in str(t['deps']).split(',') if d.strip()):
                continue
            eligible.append({'number': it['number'], 'prio': prio, **t})
        eligible.sort(key=lambda x: (x['prio'], x['number']))
        self.save()
        return eligible

    # -- cycle --------------------------------------------------------------------------------------
    def cycle(self) -> str:
        if self.paused():
            self.log(f'{self.paused()} : aucun nouveau ticket')
            return self.paused().lower()
        self.heartbeat('cycle')
        self.notifier.flush()
        # 1. reprise d'une session interrompue (arrêt machine, crash, délai dépassé)
        running = [n for n, t in self.state['tickets'].items() if t['status'] == 'RUNNING']
        for n in running:
            t = self.ticket(n)
            self.notifier.send('RESUMED', n, t.get('title', ''), t.get('url', ''),
                               {'reason': f'session {t.get("session", "?")} interrompue ; reprise sur la branche {t.get("branch", "?")}',
                                'attempts': str(t.get('attempts', 0))}, key=t.get('session', ''))
            t['status'] = 'READY'
        self.save()
        # 2. livraison des PR prêtes, si la configuration l'autorise
        for n, t in list(self.state['tickets'].items()):
            if t['status'] == 'WAITING_OWNER' and t.get('gate') == 'ok' and (self.auto_merge or self.owner_merged(t)):
                self.ship(n)
        # 3. ticket suivant ; pendant un drain, seulement un ticket déjà engagé
        q = self.queue()
        drain = self.draining()
        if drain:
            q = [x for x in q if self.engaged(self.ticket(x['number']))]
            if not q:
                if self.state.get('drained') != drain:
                    self.state['drained'] = drain
                    self.save()
                    self.log('DRAIN terminé : aucun ticket engagé')
                return 'drained'
        if not q:
            return 'idle'
        if self.sessions_today() >= self.max_sessions_day:
            self.log(f'plafond de {self.max_sessions_day} sessions/jour atteint : attente du lendemain')
            return 'budget'
        return self.work(q[0]['number'])

    def work(self, n: int | str) -> str:
        t = self.ticket(n)
        n = str(n)
        first = not t.get('claimed')
        t['attempts'] = t.get('attempts', 0) + 1
        t['session'] = uuid.uuid4().hex[:8]
        slug = re.sub(r'[^a-z0-9]+', '-', t.get('title', '').lower()).strip('-')[:40] or 'ticket'
        t.setdefault('branch', f'agent/{n}-{slug}')
        t['status'] = 'RUNNING'
        self.state['sessions'].append({'issue': n, 'session': t['session'], 'start': iso()})
        self.save()
        # Course prise de ticket / pause : l'engagement est écrit AVANT de relire le drapeau. Soit on voit
        # le drain et on renonce, soit le demandeur du drain voit ce ticket engagé et attend sa fin.
        if first and self.draining():
            self.state['sessions'].pop()
            t.update(status='READY', attempts=t['attempts'] - 1)
            t.pop('session')
            self.save()
            self.log(f'#{n} : pause différée demandée pendant la prise en charge → ticket non démarré')
            return 'drain'
        if first:
            # START avant de lancer Claude : prise en charge visible même si la session échoue ensuite
            self.run([self.gh, 'issue', 'edit', n, '--repo', self.repo, '--add-label', 'agent:in-progress'], check=False)
            plan = (f'1) session Claude Code sur la branche {t["branch"]} ; 2) PR + porte locale ({self.gate_cmd}) ; '
                    f'3) {"fusion, déploiement et smoke public automatiques" if self.auto_merge else "fusion par le propriétaire"}')
            self.run([self.gh, 'issue', 'comment', n, '--repo', self.repo, '--body',
                      f'<!-- {self.name} -->\nPrise en charge par **{self.name}** (session `{t["session"]}`).\n\nPlan : {plan}'], check=False)
            res = self.notifier.send('START', n, t.get('title', ''), t.get('url', ''),
                                     {'priority': t.get('priority', 'P2'), 'session': t['session'], 'plan': plan})
            t['claimed'] = 1
            t['start_mail'] = res['status']
            self.save()
        try:
            wt = self.prepare_worktree(n, t['branch'])
            status = self.launch_session(n, t, wt)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as err:
            status = {'status': 'ERROR', 'blockers': str(err)}
        return self.apply_status(n, t, status)

    def prepare_worktree(self, n: str, branch: str) -> Path:
        wt = self.worktrees / f'ticket-{n}'
        if wt.exists():
            return wt
        self.worktrees.mkdir(parents=True, exist_ok=True)
        self.run(['git', '-C', str(self.repo_dir), 'fetch', 'origin'])
        remote = self.run(['git', '-C', str(self.repo_dir), 'ls-remote', '--heads', 'origin', branch]).stdout.strip()
        if remote:
            self.run(['git', '-C', str(self.repo_dir), 'worktree', 'add', str(wt), branch])
        else:
            self.run(['git', '-C', str(self.repo_dir), 'worktree', 'add', '-b', branch, str(wt), f'origin/{self.base_branch}'])
        return wt

    def render_prompt(self, n: str, t: dict, wt: Path, status_file: Path) -> str:
        tpl = (HERE / 'session-prompt.md').read_text(encoding='utf-8')
        values = {'ISSUE': n, 'TITLE': t.get('title', ''), 'REPO': self.repo, 'BRANCH': t['branch'],
                  'WORKTREE': str(wt), 'STATUS_FILE': str(status_file), 'ORCH_NAME': self.name,
                  'ATTEMPT': str(t['attempts']), 'NOTE': t.get('note', '') or 'aucune', 'GATE_CMD': self.gate_cmd}
        return re.sub(r'\{\{([A-Z_]+)\}\}', lambda m: values.get(m.group(1), m.group(0)), tpl)

    def launch_session(self, n: str, t: dict, wt: Path) -> dict:
        status_file = self.state_dir / 'sessions' / f'{t["session"]}.status.json'
        prompt = self.render_prompt(n, t, wt, status_file)
        self.log(f'#{n} : lancement de la session {t["session"]} (tentative {t["attempts"]})')
        logf = self.state_dir / 'logs' / f'session-{t["session"]}.log'
        with logf.open('w', encoding='utf-8') as out:
            p = subprocess.Popen([self.claude, *self.claude_args, prompt], cwd=wt, stdout=out, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, env={**self.env, 'ORCH_STATUS_FILE': str(status_file)})
            end = time.monotonic() + self.session_timeout
            while p.poll() is None:
                self.heartbeat(f'session {t["session"]} (ticket #{n})')
                if time.monotonic() > end:
                    p.terminate()
                    try:
                        p.wait(30)
                    except subprocess.TimeoutExpired:
                        p.kill()
                        p.wait()
                    raise subprocess.TimeoutExpired('claude', self.session_timeout)
                try:
                    p.wait(20)
                except subprocess.TimeoutExpired:
                    pass
        if not status_file.exists():
            return {'status': 'ERROR', 'blockers': f'aucun rapport de session (code {p.returncode})'}
        try:
            return json.loads(status_file.read_text(encoding='utf-8'))
        except ValueError:
            return {'status': 'ERROR', 'blockers': 'rapport de session illisible'}

    def apply_status(self, n: str, t: dict, s: dict) -> str:
        st = s.get('status', 'ERROR')
        for k in ('pr', 'commit_sha', 'tests', 'summary', 'deps', 'next_action'):
            if s.get(k):
                t[k] = s[k]
        self.state['sessions'][-1]['end'] = iso()
        if st == 'WAITING_OWNER' and s.get('pr'):
            gate = self.gate(n)
            t['gate'] = 'ok' if gate['ok'] else 'failed'
            if not gate['ok']:
                t['note'] = f'porte locale en échec : {gate["detail"]}'
                return self.retry_or_fail(n, t, t['note'])
            t['status'] = 'WAITING_OWNER'
            self.notifier.send('PR_READY', n, t.get('title', ''), t.get('url', ''),
                               {'pr': s['pr'], 'sha': s.get('commit_sha', '?'), 'summary': s.get('summary', ''),
                                'tests': f'{s.get("tests", "")} ; porte locale : OK'}, key=s.get('commit_sha', ''))
        elif st == 'BLOCKED':
            t['status'] = 'BLOCKED'
            self.run([self.gh, 'issue', 'edit', n, '--repo', self.repo, '--add-label', 'agent:blocked'], check=False)
            self.notifier.send('BLOCKED', n, t.get('title', ''), t.get('url', ''),
                               {'reason': s.get('blockers') or 'décision nécessaire',
                                'action': '; '.join(s.get('questions') or []) or 'répondre dans le ticket puis retirer agent:blocked'},
                               key=t['session'])
        elif st == 'READY' and s.get('deps'):
            t['status'] = 'READY'
            t['deps'] = s['deps']
        elif st == 'RUNNING':
            t['status'] = 'READY'  # reprise au prochain cycle, sur la même branche
            t['note'] = s.get('next_action', '')
        else:
            return self.retry_or_fail(n, t, s.get('blockers') or f'statut inattendu : {st}')
        self.save()
        return t['status']

    def retry_or_fail(self, n: str, t: dict, reason: str) -> str:
        if t['attempts'] < self.max_attempts:
            t['status'] = 'READY'
            t['note'] = reason
            self.log(f'#{n} : {reason} → nouvelle tentative au prochain cycle')
        else:
            t['status'] = 'FAILED'
            self.run([self.gh, 'issue', 'edit', n, '--repo', self.repo, '--add-label', 'agent:blocked'], check=False)
            self.notifier.send('FAILED', n, t.get('title', ''), t.get('url', ''),
                               {'reason': reason, 'attempts': str(t['attempts']),
                                'logs': f'{self.state_dir}/logs/session-{t["session"]}.log (expurgé)'}, key=t['session'])
        self.save()
        return t['status']

    def gate(self, n: str) -> dict:
        wt = self.worktrees / f'ticket-{n}'
        if not wt.exists():
            return {'ok': False, 'detail': 'worktree absent'}
        try:
            self.run(['git', '-C', str(wt), 'fetch', 'origin'], check=False)
            p = self.run(['bash', '-c', self.gate_cmd], cwd=wt, timeout=1800, check=False)
        except subprocess.TimeoutExpired:
            return {'ok': False, 'detail': 'délai dépassé'}
        tail = redact((p.stdout + p.stderr).strip()[-300:], self.env)
        return {'ok': p.returncode == 0, 'detail': f'code {p.returncode} : {tail}'}

    def owner_merged(self, t: dict) -> bool:
        """PR fusionnée à la main par le propriétaire : à déployer et vérifier."""
        if not t.get('pr'):
            return False
        try:
            return (self.gh_json('pr', 'view', t['pr'], '--repo', self.repo, '--json', 'state') or {}).get('state') == 'MERGED'
        except (RuntimeError, ValueError, subprocess.TimeoutExpired):
            return False

    def ship(self, n: str) -> str:
        """Fusion → déploiement → smoke public. DEPLOYED seulement si tout passe."""
        t = self.ticket(n)
        try:
            if not self.owner_merged(t):
                self.run([self.gh, 'pr', 'merge', t['pr'], '--repo', self.repo, '--squash'])
            merged = self.gh_json('pr', 'view', t['pr'], '--repo', self.repo, '--json', 'mergeCommit,state')
            sha = (merged.get('mergeCommit') or {}).get('oid', '')
            t['merge_sha'] = sha
            self.run([self.gh, 'issue', 'edit', n, '--repo', self.repo, '--add-label', 'status:merged'], check=False)
        except RuntimeError as err:
            t['status'] = 'BLOCKED'
            self.notifier.send('BLOCKED', n, t.get('title', ''), t.get('url', ''),
                               {'reason': f'fusion impossible : {err}', 'action': 'vérifier la PR (conflit, protection de branche)'}, key='merge')
            self.save()
            return t['status']
        if not self.deploy_cmd or not self.public_url:
            t['status'] = 'BLOCKED'
            self.notifier.send('BLOCKED', n, t.get('title', ''), t.get('url', ''),
                               {'reason': f'fusionné ({sha[:12]}) mais aucun déploiement configuré (DEPLOY_CMD/PUBLIC_URL)',
                                'action': 'configurer le déploiement ou déclarer le ticket hors production'}, key=f'nodeploy:{sha}')
            self.save()
            return t['status']
        dep = self.run(['bash', '-c', self.deploy_cmd], cwd=self.repo_dir, timeout=1800, check=False,
                       env_extra={'DEPLOY_SHA': sha})
        smoke = self.run(['bash', str(HERE.parent / 'scripts' / 'smoke-test.sh'), self.public_url, sha,
                          str(self.repo_dir / self.smoke_file)], check=False, timeout=300) if dep.returncode == 0 else None
        if dep.returncode == 0 and smoke and smoke.returncode == 0:
            t['status'] = 'DONE'
            self.run([self.gh, 'issue', 'edit', n, '--repo', self.repo, '--add-label', 'status:deployed',
                      '--remove-label', 'agent:in-progress'], check=False)
            self.run([self.gh, 'issue', 'close', n, '--repo', self.repo, '--comment',
                      f'<!-- {self.name} -->\nLivré : fusionné ({sha}), déployé, `{self.public_url}/healthz` = {sha[:12]}, smoke public OK.'], check=False)
            self.notifier.send('DEPLOYED', n, t.get('title', ''), t.get('url', ''),
                               {'pr': t['pr'], 'sha': sha, 'public_url': self.public_url,
                                'healthz': f'commit = {sha[:12]}', 'tests': f'{t.get("tests", "")} ; smoke public : OK',
                                'changes': t.get('summary', ''), 'verify': f'ouvrir {self.public_url} et suivre les tests humains de la PR'},
                               key=sha)
        else:
            detail = redact(((smoke.stdout + smoke.stderr) if smoke else (dep.stdout + dep.stderr)).strip()[-400:], self.env)
            t['status'] = 'BLOCKED'
            self.log(f'#{n} : livraison en échec : {detail}')
            self.run([self.gh, 'issue', 'reopen', n, '--repo', self.repo], check=False)  # « Closes #n » l'a fermé à la fusion
            self.run([self.gh, 'issue', 'edit', n, '--repo', self.repo, '--add-label', 'agent:blocked'], check=False)
            self.run([self.gh, 'issue', 'comment', n, '--repo', self.repo, '--body',
                      f'<!-- {self.name} -->\nFusionné ({sha}) mais **pas livré** : le déploiement ou la vérification publique a échoué. '
                      'Retirer le label `agent:blocked` relance la livraison.'], check=False)
            self.notifier.send('FAILED', n, t.get('title', ''), t.get('url', ''),
                               {'reason': f'fusionné ({sha[:12]}) mais {"smoke public" if smoke else "déploiement"} en échec : {detail}',
                                'attempts': '1', 'action': 'voir docs/RECOVERY.md (retour arrière)'}, key=f'ship:{sha}')
        self.save()
        return t['status']


def refresh_dashboard(o: Orchestrator) -> None:
    """Réécrit l'issue « tableau de bord » (DASHBOARD_ISSUE) ; un échec n'arrête jamais la file."""
    n = o.env.get('DASHBOARD_ISSUE', '')
    if n:
        o.run([sys.executable, str(HERE.parent / 'scripts' / 'status_report.py'), '--repo', o.repo, '--public-url',
               o.public_url, '--orch-state', str(o.state_dir), '--update-issue', n], check=False, timeout=120)


def follow(state_dir: Path) -> None:
    """Console : texte et outils de la session la plus récente, sans contenu de fichier ni résultat."""
    cur, f = None, None
    while True:
        logs = sorted((state_dir / 'logs').glob('session-*.log'), key=lambda p: p.stat().st_mtime)
        if logs and logs[-1] != cur:
            cur = logs[-1]
            f = cur.open(encoding='utf-8', errors='replace')
            print(f'\n=== {cur.name} ===', flush=True)
        if cur is None:
            print('Aucune session pour le moment : la file attend un ticket agent:auto.', flush=True)
            while not list((state_dir / 'logs').glob('session-*.log')):
                time.sleep(5)
            continue
        line = f.readline()
        if not line:
            time.sleep(1)
            continue
        try:
            d = json.loads(line)
        except ValueError:
            print(redact(line.rstrip(), dict(os.environ))[:300], flush=True)
            continue
        if not isinstance(d, dict):
            continue
        for b in (d.get('message') or {}).get('content') or [] if d.get('type') == 'assistant' else []:
            if b.get('type') == 'text':
                print(redact(b['text'], dict(os.environ)), flush=True)
            elif b.get('type') == 'tool_use':
                print(f'  → {b.get("name")} {redact(str((b.get("input") or {}).get("description") or ""), dict(os.environ))[:120]}', flush=True)
        if d.get('type') == 'result':
            print(f'=== fin de session : {d.get("subtype")} · coût estimé {d.get("total_cost_usd", "?")} $ ===', flush=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='Orchestrateur de référence')
    ap.add_argument('--env', help='fichier KEY=VALUE (hors Git, ex. /etc/<orch>/orch.env)')
    ap.add_argument('cmd', choices=['cycle', 'loop', 'status', 'pause', 'resume', 'stop', 'drain', 'follow', 'ship'])
    ap.add_argument('issue', nargs='?')
    a = ap.parse_args(argv)
    if a.cmd == 'follow':
        follow(Path(load_env(a.env)['ORCH_STATE_DIR']))
        return 0
    o = Orchestrator(load_env(a.env))
    if a.cmd == 'cycle':
        print(o.cycle())
    elif a.cmd == 'loop':
        o.state['started'] = iso()
        o.save()
        shown, shown_at = None, 0.0
        while True:
            try:
                r = o.cycle()
                o.heartbeat(r)
                if r != shown or time.monotonic() - shown_at > 1800:
                    refresh_dashboard(o)
                    shown, shown_at = r, time.monotonic()
            except Exception as err:  # la boucle survit ; l'erreur est journalisée expurgée
                o.log(f'erreur de cycle : {type(err).__name__}: {err}')
                r = 'error'
            if r == 'stop':
                return 0
            time.sleep(int(o.env.get('POLL_SECONDS', '300')))
    elif a.cmd == 'status':
        print(json.dumps({'paused': o.paused(), 'draining': o.draining(), 'drained': o.state.get('drained', ''), 'sessions_today': o.sessions_today(),
                          'tickets': o.state['tickets'], 'notifications': o.notifier.status()}, ensure_ascii=False, indent=1))
    elif a.cmd in ('pause', 'stop'):
        (o.state_dir / a.cmd.upper()).write_text(iso())
    elif a.cmd == 'drain':  # idempotent : un drain déjà demandé garde son jeton
        if not o.draining():
            (o.state_dir / 'DRAIN').write_text(uuid.uuid4().hex)
    elif a.cmd == 'resume':
        for f in ('PAUSE', 'STOP', 'DRAIN'):
            (o.state_dir / f).unlink(missing_ok=True)
    elif a.cmd == 'ship':
        print(o.ship(a.issue))
    return 0


if __name__ == '__main__':
    sys.exit(main())
