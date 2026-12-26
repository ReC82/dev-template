"""Création d'un projet, en étapes idempotentes : chacune constate ce qui existe déjà avant d'agir.
Les valeurs du ticket sont validées par liste blanche, figées, puis passées en arguments séparés."""
from __future__ import annotations

import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

from system import Blocked

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE.parent
BLOCK = re.compile(r'```projet[ \t]*\r?\n(.*?)```', re.S)
KEYS = {'slug', 'nom', 'type', 'fusion_auto', 'api_ia', 'langues'}
RESERVED = {'www', 'dev', 'api', 'mail', 'admin', 'master', 'dev-template', 'dev-template-master', 'template'}
EXAMPLE = '```projet\nslug: mon-projet\nnom: Mon Projet\ntype: static\nfusion_auto: non\n```'


class Provisioner:
    def __init__(self, master):
        self.m = master
        self.sys = master.sys
        self.env = master.env
        self.zone = self.env.get('DEV_ZONE', 'dev.lodylands.com')
        self.owner = self.env.get('GITHUB_OWNER') or master.repo.split('/')[0]
        self.user = self.env.get('USER') or 'ubuntu'

    # -- validation ---------------------------------------------------------------------------------
    def validate(self, n: str, r: dict) -> dict:
        blocks = BLOCK.findall(r['body'])
        if len(blocks) != 1:
            raise Blocked('le ticket doit contenir un bloc « projet », et un seul', 'ajouter au corps du ticket :\n\n' + EXAMPLE)
        d = {}
        for line in blocks[0].splitlines():
            if line.strip():
                k, sep, v = line.partition(':')
                k = k.strip().lower()
                if not sep or k not in KEYS or k in d:
                    raise Blocked(f'ligne du bloc « projet » refusée : {line.strip()[:80]}', 'clés acceptées, une fois chacune : ' + ', '.join(sorted(KEYS)))
                d[k] = v.strip()
        slug, name, typ = d.get('slug', ''), d.get('nom', ''), d.get('type', '').lower()
        err = []
        if not re.fullmatch(r'[a-z][a-z0-9-]{1,24}[a-z0-9]', slug) or '--' in slug or slug in RESERVED:
            err.append('slug : 3 à 26 caractères a-z, 0-9, tiret, non réservé')
        if not re.fullmatch(r"[\w][\w .,!?'’&+()-]{0,59}", name):
            err.append('nom : 1 à 60 caractères simples')
        if typ not in ('static', 'node', 'python'):
            err.append('type : static, node ou python')
        auto = d.get('fusion_auto', 'non').lower()
        if auto not in ('oui', 'non'):
            err.append('fusion_auto : oui ou non')
        ia = [x.strip().lower() for x in d.get('api_ia', '').split(',') if x.strip() and x.strip().lower() != 'aucune']
        if set(ia) - {'openai', 'anthropic'} or (ia and typ == 'static'):
            err.append('api_ia : openai, anthropic ou aucune (et type node ou python)')
        loc = d.get('langues', 'fr')
        if not re.fullmatch(r'[a-z]{2}(,[a-z]{2})*', loc):
            err.append('langues : par exemple fr ou fr,en')
        if err:
            raise Blocked(' ; '.join(err))
        brief = BLOCK.sub('', r['body']).strip()
        if len(brief) > 60000:
            raise Blocked('brief trop long (60 000 caractères au plus)')
        if self.sys.redact(brief) != brief:
            raise Blocked('le brief semble contenir un secret', 'le retirer du ticket et le renouveler s\'il est réel')
        for k in ia:
            if not self.env.get(f'KEY_FILE_{k.upper()}'):
                raise Blocked(f'aucune clé {k} configurée sur le serveur')
        self.sys.capacity()
        repo = f'{self.owner}/{slug}'
        p = self.m.projects.get(slug)
        if p and p.get('request') != n:
            raise Blocked(f'le projet « {slug} » existe déjà dans le registre', 'choisir un autre slug')
        if not p:  # rien ne doit préexister : le master n'adopte jamais une ressource qu'il n'a pas créée
            if self.repo_desc(repo) is not None:
                raise Blocked(f'le dépôt {repo} existe déjà', 'choisir un autre slug')
            sites = self.sys.run(['cat', '/etc/devsites/registry.tsv'], check=False).stdout
            if Path(f'/srv/{slug}').exists() or Path(f'/etc/dev-{slug}').exists() or re.search(rf'^{re.escape(slug)}\t', sites, re.M):
                raise Blocked(f'« {slug} » est déjà utilisé sur le serveur', 'choisir un autre slug')
        return {'slug': slug, 'name': name, 'type': typ, 'auto_merge': auto == 'oui', 'ia': ia, 'locales': loc, 'brief': brief,
                'repo': repo, 'url': f'https://{slug}.{self.zone}', 'port': p['port'] if p else self.free_port() if typ != 'static' else 0}

    def free_port(self) -> int:
        used = {p.get('port') for p in self.m.projects.values()}
        used |= {int(x) for x in re.findall(r':(\d+)\s', self.sys.run(['ss', '-Hltn']).stdout)}
        used |= {int(x) for x in re.findall(r'\t(\d+)\t', self.sys.run(['cat', '/etc/devsites/registry.tsv'], check=False).stdout)}
        return next(x for x in range(8700, 8900) if x not in used)

    def repo_desc(self, repo: str) -> str | None:
        p = self.sys.run([self.env.get('GH_BIN', 'gh'), 'api', f'repos/{repo}', '--jq', '.full_name + " " + (.description // "")'], check=False, timeout=60)
        if p.returncode == 0:
            return p.stdout.strip()
        if 'HTTP 404' in p.stderr:
            return None
        raise RuntimeError(f'GitHub ne répond pas sur {repo} : {p.stderr[-200:]}')

    # -- étapes -------------------------------------------------------------------------------------
    def step_repo(self, n: str, r: dict, s: dict) -> None:
        mark = f'({self.m.repo}#{n})'
        desc = self.repo_desc(s['repo'])
        if desc is None:
            self.sys.gh('repo', 'create', s['repo'], '--private', '--description', f'{s["name"]} — créé par dev-template-master {mark}')
        elif mark not in desc:
            raise Blocked(f'le dépôt {s["repo"]} existe et ne vient pas de cette demande', 'choisir un autre slug')

    def step_code(self, n: str, r: dict, s: dict) -> None:
        home = Path(f'/var/lib/dev-{s["slug"]}')
        repo, url = home / 'repo', f'https://github.com/{s["repo"]}.git'
        self.sys.sudo('install', '-d', '-o', self.user, '-g', self.user, '-m', '0750', str(home))
        git = lambda *a, **k: self.sys.run(['git', '-C', str(repo), *a], **k)  # noqa: E731
        if self.sys.run(['git', 'ls-remote', '--heads', url, 'main']).stdout.strip():
            if not (repo / '.git').exists():
                shutil.rmtree(repo, ignore_errors=True)
                self.sys.run(['git', 'clone', '-q', url, str(repo)])
            git('fetch', '-q', 'origin')
            git('checkout', '-q', '-B', 'main', 'origin/main')
        else:
            tmp = Path(tempfile.mkdtemp(prefix='.code-', dir=home))
            try:
                shutil.copytree(TEMPLATE, tmp / 'repo', ignore=shutil.ignore_patterns('.git', '__pycache__', 'VERSION'))
                self.sys.run([sys.executable, 'scripts/init_project.py', '--name', s['name'], '--slug', s['slug'], '--repo', s['repo'],
                              '--stack', s['type'], '--domain', f'{s["slug"]}.{self.zone}', '--port', str(s['port'] or 8080),
                              '--orch', f'dev-{s["slug"]}', '--locales', s['locales']], cwd=tmp / 'repo')
                (tmp / 'repo' / 'plan' / 'brief.md').write_text(
                    f'# Brief — {s["name"]}\n\nSource : {r["url"]} (figé, sha256 `{r["sha256"]}`).\n\n{s["brief"]}\n', encoding='utf-8')
                shutil.rmtree(repo, ignore_errors=True)
                (tmp / 'repo').rename(repo)
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            git('init', '-q', '-b', 'main')
            git('add', '-A')
            git('commit', '-q', '-m', f'chore: initialisation depuis dev-template {self.version()} ({self.m.repo}#{n})')
            git('remote', 'add', 'origin', url)
            git('push', '-q', '-u', 'origin', 'main')
        r['sha'] = git('rev-parse', 'origin/main').stdout.strip()

    @staticmethod
    def version() -> str:
        f = TEMPLATE / 'VERSION'
        return f.read_text(encoding='utf-8').strip() if f.exists() else 'dev'

    def step_site(self, n: str, r: dict, s: dict) -> None:
        slug = s['slug']
        if s['type'] != 'static':
            self.sys.sudo('install', '-d', '-o', self.user, '-g', self.user, '-m', '0755', f'/srv/{slug}', f'/srv/{slug}/releases')
            cred = ''.join(f'LoadCredential={k}.key:{self.env["KEY_FILE_" + k.upper()]}\nEnvironment={k.upper()}_API_KEY_FILE=%d/{k}.key\n' for k in s['ia'])
            self.sys.write_root(f'/etc/systemd/system/web-{slug}.service', WEB_UNIT.format(slug=slug, name=s['name'], port=s['port'], cred=cred))
            self.sys.write_root(f'/etc/systemd/system/web-{slug}-restart.service', RESTART_UNIT.format(slug=slug))
            self.sys.write_root(f'/etc/systemd/system/web-{slug}-restart.path', PATH_UNIT.format(slug=slug, target=f'/srv/{slug}/restart.request'))
            self.sys.sudo('systemctl', 'daemon-reload')
            self.sys.sudo('systemctl', 'enable', f'web-{slug}.service')
            self.sys.sudo('systemctl', 'enable', '--now', f'web-{slug}-restart.path')
        mode = ['--static'] if s['type'] == 'static' else ['--port', str(s['port'])]
        self.sys.sudo('/opt/devsites/devsite', 'add', slug, *mode, '--apply', timeout=240)

    def step_labels(self, n: str, r: dict, s: dict) -> None:
        r['dashboard'] = self.labels(s['repo'])

    def labels(self, repo: str) -> str:
        self.sys.run([sys.executable, str(TEMPLATE / 'scripts' / 'github_bootstrap.py'), '--repo', repo, '--labels',
                      str(TEMPLATE / 'config' / 'labels.tsv'), '--dashboard', '--apply'], timeout=240)
        for it in self.sys.gh_json('issue', 'list', '--repo', repo, '--state', 'open', '--limit', '200', '--json', 'number,title') or []:
            if 'tableau de bord' in it['title']:
                return str(it['number'])
        return ''

    def step_deploy(self, n: str, r: dict, s: dict) -> None:
        self.sys.run(['bash', str(HERE / 'deploy.sh'), s['slug'], s['type'], r['sha']], timeout=900)

    def step_orch(self, n: str, r: dict, s: dict) -> None:
        self.install_orch(s['slug'], s['name'], s['repo'], s['url'], s['auto_merge'], r.get('dashboard', ''),
                          f'bash {HERE}/deploy.sh {s["slug"]} {s["type"]} $DEPLOY_SHA')

    def install_orch(self, slug: str, name: str, repo: str, url: str, auto: bool, dashboard: str, deploy: str, start: bool = True) -> None:
        sd, home = f'dev-{slug}', f'/var/lib/dev-{slug}'
        for d in ('orchestrator', 'scripts'):
            self.sys.sudo('install', '-d', '-m', '0755', f'/opt/{sd}/{d}')
            for f in sorted((TEMPLATE / d).iterdir()):
                if f.is_file():
                    self.sys.sudo('install', '-m', '0644', str(f), f'/opt/{sd}/{d}/{f.name}')
        self.sys.sudo('install', '-m', '0644', str(HERE / 'claude-settings.json'), f'/opt/{sd}/claude-settings.json')
        conf = {
            'ORCH_NAME': sd, 'PROJECT_NAME': name, 'GITHUB_REPO': repo, 'REPO_DIR': f'{home}/repo', 'WORKTREES_DIR': f'{home}/worktrees',
            'ORCH_STATE_DIR': home, 'POLL_SECONDS': '60', 'GH_BIN': self.env.get('GH_BIN', 'gh'), 'CLAUDE_BIN': self.env['CLAUDE_BIN'],
            'CLAUDE_ARGS': f'-p --dangerously-skip-permissions --strict-mcp-config --settings /opt/{sd}/claude-settings.json '
                           '--output-format stream-json --verbose',
            'SESSION_TIMEOUT_MINUTES': '120', 'MAX_ATTEMPTS': '2', 'MAX_SESSIONS_PER_DAY': self.env.get('PROJECT_SESSIONS_PER_DAY', '40'),
            'AUTO_MERGE': '1' if auto else '0', 'DEPLOY_CMD': deploy, 'PUBLIC_URL': url, 'DASHBOARD_ISSUE': dashboard,
            **{k: v for k, v in self.env.items() if k.startswith(('NOTIFY_', 'SMTP_')) and k != 'NOTIFY_STATE_DIR'}}
        for k, v in conf.items():  # la lecture du fichier retire les guillemets d'extrémité : une valeur altérée casserait la commande
            if v != v.strip().strip('"').strip("'") or '\n' in v:
                raise RuntimeError(f'valeur de configuration non représentable : {k}')
        self.sys.write_root(f'/etc/{sd}/orch.env', '# Écrit par dev-template-master ; aucun secret\n'
                            + ''.join(f'{k}={v}\n' for k, v in conf.items()), '0640', f'root:{self.user}')
        self.sys.write_root(f'/etc/systemd/system/{sd}.service', ORCH_UNIT.format(
            slug=slug, name=name, user=self.user, home=home, userhome=self.env.get('HOME', '/home/' + self.user), python='/usr/bin/python3'))
        self.sys.sudo('systemctl', 'daemon-reload')
        if start:
            self.sys.sudo('systemctl', 'enable', '--now', f'{sd}.service')
        if slug in self.m.projects:
            self.m.projects[slug].update(orch=[slug, name, repo, url, auto, dashboard, deploy], version=self.version())

    def step_ci(self, n: str, r: dict, s: dict) -> bool | None:
        d = self.sys.gh_json('api', f'repos/{s["repo"]}/commits/{r["sha"]}/check-runs') or {}
        runs = [c for c in d.get('check_runs', []) if c['name'] == 'contract']
        r.setdefault('ci_since', time.time())
        if runs and runs[0]['status'] == 'completed':
            if runs[0]['conclusion'] != 'success':
                raise RuntimeError(f'CI GitHub : {runs[0]["conclusion"]}')
            r['ci'] = 'CI GitHub verte'
        elif time.time() - r['ci_since'] < 480:
            return False
        else:
            r['ci'] = 'CI GitHub non terminée après 8 min (porte locale verte)'
        return None

    def step_live(self, n: str, r: dict, s: dict) -> bool | None:
        unit, p = f'dev-{s["slug"]}.service', self.m.projects[s['slug']]
        beat = self.m.engines.heartbeat(p)
        r.setdefault('live_since', time.time())
        if not self.sys.active(unit) or time.time() - beat > 180:
            if time.time() - r['live_since'] < 180:
                return False
            raise RuntimeError(f'{unit} sans battement de cœur')
        self.sys.run(['bash', str(TEMPLATE / 'scripts' / 'smoke-test.sh'), s['url'], r['sha']])
        # Seul appel IA du master, une fois par création : prouve que les sessions du projet peuvent démarrer.
        out = self.sys.run([self.env['CLAUDE_BIN'], '-p', '--model', 'haiku', '--strict-mcp-config', '--max-turns', '1', 'Réponds seulement : OK'],
                           cwd=f'/var/lib/dev-{s["slug"]}', timeout=120).stdout
        if 'OK' not in out:
            raise RuntimeError('Claude Code ne répond pas (connexion ou quota)')
        self.m.console(s['slug'])
        r['proof'] = {
            'Dépôt privé': f'https://github.com/{s["repo"]}', 'URL': s['url'], 'Commit': f'`{r["sha"]}`',
            'Modèle': f'dev-template {self.version()}',
            'Orchestrateur': f'`{unit}` {self.sys.unit("is-active", unit)} / {self.sys.unit("is-enabled", unit)}, session tmux `{s["slug"]}-dev` '
                             + ('présente' if self.sys.tmux_has(f'{s["slug"]}-dev') else 'absente'),
            'Vérifications': f'{r["ci"]} ; `/healthz` public au bon commit ; battement de cœur reçu ; Claude Code répond',
            'Tableau de bord': f'https://github.com/{s["repo"]}/issues/{r.get("dashboard")}' if r.get('dashboard') else 'non créé'}
        return None

    # -- projet existant --------------------------------------------------------------------------------
    def adopt(self, slug: str) -> None:
        """Donne un orchestrateur dev-<slug> à un dépôt existant inscrit avec engine=none et deploy_cmd."""
        p = self.m.projects[slug]
        if p['engine'] != 'none' or not p.get('deploy_cmd'):
            raise SystemExit(f'{slug} : adoption impossible (déjà un orchestrateur, ou deploy_cmd absent)')
        home = Path(f'/var/lib/dev-{slug}')
        self.sys.sudo('install', '-d', '-o', self.user, '-g', self.user, '-m', '0750', str(home))
        if not (home / 'repo').exists():
            self.sys.run(['git', 'clone', '-q', f'https://github.com/{p["repo"]}.git', str(home / 'repo')])
        self.install_orch(slug, p['name'], p['repo'], p['url'], False, self.labels(p['repo']), p['deploy_cmd'])
        p.update(engine='dev', service=f'dev-{slug}.service', tmux=[f'{slug}-dev'], state_dir=str(home), desired='RUNNING', observed='RUNNING')


P = Provisioner
STEPS = [('dépôt privé', 'PROVISIONING', P.step_repo), ('code initial', 'PROVISIONING', P.step_code), ('site HTTPS', 'PROVISIONING', P.step_site),
         ('labels', 'BOOTSTRAPPING', P.step_labels), ('déploiement', 'BOOTSTRAPPING', P.step_deploy), ('orchestrateur', 'BOOTSTRAPPING', P.step_orch),
         ('CI', 'VERIFYING', P.step_ci), ('service réel', 'VERIFYING', P.step_live)]

ORCH_UNIT = """[Unit]
Description={name} : orchestrateur de développement (console : tmux attach -t {slug}-dev)
After=network-online.target
Wants=network-online.target

[Service]
User={user}
Environment=HOME={userhome}
Environment=PATH={userhome}/.local/bin:/usr/local/bin:/usr/bin:/bin
WorkingDirectory={home}
ExecStart={python} /opt/dev-{slug}/orchestrator/orch.py --env /etc/dev-{slug}/orch.env loop
Restart=on-failure
RestartSec=30
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=full
MemoryMax=1500M
OOMPolicy=continue

[Install]
WantedBy=multi-user.target
"""
WEB_UNIT = """[Unit]
Description={name} : application web
After=network.target
ConditionPathExists=/srv/{slug}/current

[Service]
DynamicUser=yes
WorkingDirectory=/srv/{slug}/current
StateDirectory=web-{slug}
Environment=HOST=127.0.0.1 PORT={port} APP_DATA_DIR=/var/lib/web-{slug}
{cred}ExecStart=/bin/bash scripts/start.sh
Restart=on-failure
RestartSec=5
ProtectSystem=strict
ProtectHome=yes
MemoryMax=400M

[Install]
WantedBy=multi-user.target
"""
RESTART_UNIT = """[Unit]
Description={slug} : redémarre l'application après un déploiement

[Service]
Type=oneshot
ExecStart=/usr/bin/systemctl restart web-{slug}.service
"""
PATH_UNIT = """[Unit]
Description={slug} : redémarrage demandé par deploy.sh, sans sudo

[Path]
PathModified={target}

[Install]
WantedBy=multi-user.target
"""
