"""Accès au système (gh, sudo systemctl, tmux, mail) : le seul endroit qui lance des processus.
Toujours des listes d'arguments, jamais de shell : le texte d'un ticket ne peut pas devenir une commande."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'orchestrator'))
from notify import Config, Notifier, redact  # noqa: E402

VIEWERS = {'watch', 'tail', 'journalctl', 'less', 'sudo', 'sh', 'bash', 'sleep', 'tmux', 'python3', 'node'}


class Blocked(Exception):
    """Décision ou correction humaine nécessaire : pas de réessai automatique."""

    def __init__(self, reason: str, action: str = 'corriger le ticket'):
        super().__init__(reason)
        self.action = action


def load_env(path: str) -> dict:
    env = dict(os.environ)
    for line in Path(path).read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            k, v = line.split('=', 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


class System:
    def __init__(self, env: dict):
        self.env = env
        ncfg = dict(env)
        ncfg.setdefault('ORCH_NAME', 'dev-template-master')
        ncfg.setdefault('PROJECT_NAME', 'dev-template-master')
        ncfg.setdefault('NOTIFY_STATE_DIR', str(Path(env['MASTER_STATE_DIR']) / 'notify'))
        self.notifier = Notifier(Config(ncfg))

    def redact(self, s: str) -> str:
        return redact(s, self.env)

    def run(self, args: list[str], check: bool = True, timeout: int = 300, cwd: str | Path | None = None,
            input: str | None = None, env: dict | None = None) -> subprocess.CompletedProcess:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout, cwd=cwd, input=input,
                           env={**os.environ, **(env or {})}, stdin=subprocess.DEVNULL if input is None else None)
        if check and p.returncode != 0:
            raise RuntimeError(f'{" ".join(args[:4])} → code {p.returncode} : {self.redact((p.stderr or p.stdout).strip()[-500:])}')
        return p

    def sudo(self, *args: str, check: bool = True, **kw) -> subprocess.CompletedProcess:
        return self.run(['sudo', '-n', *args], check=check, **kw)

    def write_root(self, path: str, text: str, mode: str = '0644', owner: str = 'root:root') -> None:
        u, g = owner.split(':')
        self.sudo('install', '-D', '-m', mode, '-o', u, '-g', g, '/dev/stdin', path, input=text)

    def gh(self, *args: str, check: bool = True) -> str:
        return self.run([self.env.get('GH_BIN', 'gh'), *args], check=check, timeout=90).stdout

    def gh_json(self, *args: str):
        return json.loads(self.gh(*args) or 'null')

    # -- systemd ----------------------------------------------------------------------------------
    def unit(self, verb: str, unit: str) -> str:
        return self.run(['systemctl', verb, unit], check=False, timeout=20).stdout.strip() or 'inconnu'

    def active(self, unit: str) -> bool:
        return self.unit('is-active', unit) in ('active', 'activating', 'deactivating')

    # -- tmux -------------------------------------------------------------------------------------
    def tmux_has(self, name: str) -> bool:
        return self.run(['tmux', 'has-session', '-t', f'={name}'], check=False, timeout=10).returncode == 0

    def tmux_ensure(self, name: str, windows: list[tuple[str, str]]) -> None:
        """Console d'observation. Lancée dans une portée systemd à part : si elle démarre le serveur tmux,
        un redémarrage du master ne ferme les sessions de personne."""
        if self.tmux_has(name):
            return
        user = self.env.get('USER') or 'ubuntu'
        self.sudo('systemd-run', '--scope', '--quiet', '--collect', f'--uid={user}', f'--gid={user}', '--slice=system.slice',
                  f'--unit=tmux-{name}-{int(time.time())}', 'env', f'HOME={self.env.get("HOME", "/home/" + user)}', 'TERM=xterm-256color',
                  'tmux', 'new-session', '-d', '-x', '180', '-y', '50', '-s', name, '-n', windows[0][0], windows[0][1])
        for w, cmd in windows[1:]:
            self.run(['tmux', 'new-window', '-d', '-t', f'={name}:', '-n', w, cmd], check=False)

    def tmux_close(self, name: str, keep: Path) -> bool:
        """Ferme une session résiduelle si rien n'y travaille ; son affichage est gardé. Faux = laissée ouverte."""
        if not self.tmux_has(name):
            return True
        panes = self.run(['tmux', 'list-panes', '-s', '-t', f'={name}', '-F', '#{pane_id} #{pane_pid} #{window_activity}']).stdout.split('\n')
        ps = [x.split(None, 2) for x in self.run(['ps', '-eo', 'pid=,ppid=,comm=']).stdout.splitlines()]
        keep.mkdir(parents=True, exist_ok=True)
        for line in filter(None, panes):
            pane, pid, activity = line.split()
            tree, todo = [], [pid]
            while todo:
                cur = todo.pop()
                tree.append(cur)
                todo += [a for a, b, _ in ps if b == cur]
            comms = {c for a, _, c in ps if a in tree}
            if 'claude' in comms and time.time() - self.claude_activity(tree) < 900:
                return False  # conversation récente : quelqu'un ou quelque chose travaille
            below = {c for a, _, c in ps if a in tree and a != pid}
            if 'claude' in comms and below & {'bash', 'sh'}:
                return False  # commande en cours lancée par Claude
            if comms - VIEWERS - {'claude'}:
                return False
        for line in filter(None, panes):
            pane = line.split()[0]
            out = self.run(['tmux', 'capture-pane', '-p', '-S', '-', '-t', pane], check=False).stdout
            f = keep / f'{name}{pane}-{int(time.time())}.txt'
            f.write_text(out, encoding='utf-8')
            f.chmod(0o600)
        self.run(['tmux', 'kill-session', '-t', f'={name}'])
        return True

    @staticmethod
    def claude_activity(pids: list[str]) -> float:
        """Dernière écriture de la conversation (dossier du projet Claude correspondant au dossier courant)."""
        last = 0.0
        for pid in pids:
            try:
                if Path(f'/proc/{pid}/comm').read_text().strip() != 'claude':
                    continue
                cwd = os.readlink(f'/proc/{pid}/cwd')
            except OSError:
                continue
            d = Path.home() / '.claude' / 'projects' / ''.join(c if c.isalnum() else '-' for c in cwd)
            sid = [p.read_text(encoding='utf-8') for p in (Path.home() / '.claude' / 'sessions').glob(f'{pid}.json')]
            files = [d / f'{json.loads(sid[0])["sessionId"]}.jsonl'] if sid else list(d.glob('*.jsonl'))
            last = max([last] + [f.stat().st_mtime for f in files if f.exists()])
        return last

    # -- divers -----------------------------------------------------------------------------------
    def http(self, url: str | None) -> int:
        if not url:
            return 0
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'dev-template-master'})
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status
        except urllib.error.HTTPError as err:
            return err.code
        except (OSError, ValueError):
            return 0

    def capacity(self) -> None:
        mem = {k: int(v.split()[0]) // 1024 for k, v in (ln.split(':') for ln in Path('/proc/meminfo').read_text().splitlines())}
        free = mem['MemAvailable'] + mem['SwapFree']
        disk = shutil.disk_usage('/').free // 2 ** 20
        need_m, need_d = int(self.env.get('MIN_FREE_MEMORY_MB', '900')), int(self.env.get('MIN_FREE_DISK_MB', '3000'))
        if free < need_m or disk < need_d:
            raise Blocked(f'capacité insuffisante : {free} Mo de mémoire+swap libres (minimum {need_m}), {disk} Mo de disque (minimum {need_d})',
                          'suspendre un autre projet, puis commenter REPRENDRE')

    def notify(self, event: str, issue: str, title: str, url: str, fields: dict, key: str) -> str:
        try:
            return self.notifier.send(event, issue, title, url, {k: self.redact(str(v)) for k, v in fields.items()}, key=key)['status']
        except Exception as err:  # un mail raté reste en file et ne bloque jamais une opération
            return f'erreur {type(err).__name__}'

    def flush_mail(self) -> None:
        try:
            self.notifier.flush()
        except Exception as err:
            print(f'mail : {type(err).__name__}', flush=True)
