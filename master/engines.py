"""Pause différée et reprise, selon la famille d'orchestrateur :
  dev   modèle dev-template (drain natif)   · flag  anciens orch.py (drapeau PAUSE, state.json)
  lq    superviseurs à base SQLite (mode RUNNING/PAUSED)   · none  pas d'orchestrateur

drain(p) est idempotent et rend {'done', 'certain', 'note', 'stuck'} : done = rien d'engagé ;
certain = garanti par l'orchestrateur lui-même (sinon le master exige un calme de 30 s)."""
from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path


class Engines:
    def __init__(self, system):
        self.sys = system

    def drain(self, p: dict) -> dict:
        return getattr(self, f'drain_{p["engine"]}')(p)

    def cli(self, p: dict, *args: str) -> str:
        cmd = p.get('cli') or ['/usr/bin/python3', f'/opt/{p["service"].removesuffix(".service")}/orchestrator/orch.py',
                               '--env', f'/etc/{p["service"].removesuffix(".service")}/orch.env']
        return self.sys.run([*cmd, *args], timeout=60).stdout

    @staticmethod
    def read(p: dict) -> dict:
        try:
            return json.loads((Path(p['state_dir']) / 'state.json').read_text(encoding='utf-8'))
        except FileNotFoundError:
            return {'tickets': {}}

    @staticmethod
    def res(done: bool, note: str, certain: bool = False, stuck: str = '') -> dict:
        return {'done': done, 'certain': certain, 'note': note, 'stuck': stuck}

    def stopped(self, p: dict, engaged: list[str]) -> dict:
        """Service inactif. Déjà arrêté avant la demande : rien à interrompre, on enregistre l'état."""
        names = ', '.join('#' + str(x) for x in engaged)
        if not engaged:
            return self.res(True, 'aucun ticket engagé', True)
        if not p.get('was_active'):
            return self.res(True, f'déjà arrêté avant la demande ; {names} inachevé, repris à la reprise du projet', True)
        return self.res(False, f'{names} engagé, service arrêté', stuck=f'l\'orchestrateur s\'est arrêté avec {names} engagé')

    # -- modèle dev-template ------------------------------------------------------------------------
    def drain_dev(self, p: dict) -> dict:
        flag = Path(p['state_dir']) / 'DRAIN'
        if not flag.exists():
            self.cli(p, 'drain')
        token, st = flag.read_text(encoding='utf-8').strip(), self.read(p)
        engaged = [n for n, t in st['tickets'].items() if t.get('status') == 'RUNNING' or (t.get('status') == 'READY' and t.get('claimed'))]
        if not self.sys.active(p['service']):
            return self.stopped(p, engaged)
        if st.get('drained') == token:
            return self.res(True, 'file drainée, aucun ticket engagé', True)
        return self.res(False, 'fin du ticket ' + ', '.join('#' + n for n in engaged) if engaged else 'attente de la fin du cycle en cours')

    # -- drapeau PAUSE --------------------------------------------------------------------------------
    def drain_flag(self, p: dict) -> dict:
        if not (Path(p['state_dir']) / 'PAUSE').exists():
            self.cli(p, 'pause')
        tickets = self.read(p)['tickets']
        running = [n for n, t in tickets.items() if t.get('status') == 'RUNNING']
        between = [n for n, t in tickets.items() if t.get('status') == 'READY' and t.get('claimed')]
        if not self.sys.active(p['service']):
            return self.stopped(p, running + between)
        if running:
            return self.res(False, 'fin du ticket ' + ', '.join('#' + n for n in running))
        if between:
            names = ', '.join('#' + n for n in between)
            return self.res(False, f'{names} engagé, entre deux sessions',
                            stuck=f'{names} attend une nouvelle session, que cet orchestrateur ne lance pas pendant une pause')
        ready = [n for n, t in tickets.items() if t.get('status') == 'WAITING_OWNER' and t.get('gate') == 'ok']
        return self.res(True, 'aucun ticket engagé' + (f' ; PR prête non livrée : {", ".join("#" + n for n in ready)}' if ready else ''))

    # -- superviseurs SQLite ----------------------------------------------------------------------------
    def drain_lq(self, p: dict) -> dict:
        con = sqlite3.connect(f'file:{p["state_dir"]}/state.db?mode=ro', uri=True, timeout=10)
        try:
            ctl = dict(con.execute('SELECT key, value FROM control').fetchall())
            now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            engaged = [str(r[0]) for r in con.execute("SELECT issue FROM tasks WHERE status IN ('RUNNING','TESTING')")]
            ready = [str(r[0]) for r in con.execute("SELECT issue FROM tasks WHERE status IN ('RUNNING','TESTING') "
                                                    "AND COALESCE(not_before,'') <= ?", (now,))]
            session = con.execute('SELECT issue FROM sessions WHERE ended_at IS NULL').fetchone()
        finally:
            con.close()
        mode = ctl.get('mode') or 'RUNNING'
        p.setdefault('mode_before', mode)
        if not self.sys.active(p['service']):
            if mode != 'PAUSED':
                self.cli(p, 'pause')
            return self.stopped(p, engaged)
        if session or not engaged:
            if mode != 'PAUSED':
                self.cli(p, 'pause')  # la session en cours continue ; aucune autre ne démarre
            return self.res(not session, f'session #{session[0]} en cours' if session else 'aucun ticket engagé')
        names = ', '.join('#' + n for n in engaged)
        if p['mode_before'] == 'PAUSED':
            return self.res(False, f'{names} engagé', stuck=f'{names} est inachevé et le projet était déjà en pause avant la demande')
        # Ticket engagé entre deux sessions : ce moteur reprend toujours l'inachevé avant un nouveau ticket.
        # On le laisse donc continuer, et la session suivante remet aussitôt la pause (relecture toutes les 3 s).
        if mode == 'PAUSED' and ready == engaged:
            self.cli(p, 'resume')
        elif mode != 'PAUSED' and ready != engaged:
            self.cli(p, 'pause')
        return self.res(False, f'suite du ticket {names}')

    # -- reprise --------------------------------------------------------------------------------------------
    def resume(self, p: dict) -> None:
        """Lève la pause (sans effet si elle est déjà levée)."""
        d = Path(p['state_dir'])
        if p['engine'] == 'lq':
            con = sqlite3.connect(f'file:{d}/state.db?mode=ro', uri=True, timeout=10)
            try:
                row = con.execute("SELECT value FROM control WHERE key='mode'").fetchone()
            finally:
                con.close()
            if row and row[0] != 'RUNNING':
                self.cli(p, 'resume')
        elif any((d / f).exists() for f in ('PAUSE', 'STOP', 'DRAIN')):
            self.cli(p, 'resume')
        p.pop('mode_before', None)

    def heartbeat(self, p: dict) -> float:
        """Dernière preuve de vie écrite par l'orchestrateur (0 si aucune)."""
        d = Path(p['state_dir'])
        if p['engine'] == 'lq':  # écrit par le superviseur seul (la commande resume n'y touche pas)
            con = sqlite3.connect(f'file:{d}/state.db?mode=ro', uri=True, timeout=10)
            try:
                rows = con.execute("SELECT value FROM control WHERE key IN ('supervisor_started','last_sync')").fetchall()
            finally:
                con.close()
            return max([0.0] + [datetime.strptime(v, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp() + 1 for (v,) in rows if v])
        names = {'dev': ['heartbeat.json'], 'flag': ['state.json', 'logs/orch.log', 'heartbeat.json']}[p['engine']]
        return max([0.0] + [os.stat(d / f).st_mtime for f in names if (d / f).exists()])
