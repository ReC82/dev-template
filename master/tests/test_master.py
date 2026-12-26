"""Tests du master : GitHub, systemd et tmux simulés ; orch.py et ses fichiers d'état réels."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace as NS

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'master'), str(ROOT / 'orchestrator')]
import master as M  # noqa: E402
import provision  # noqa: E402
from system import Blocked, System  # noqa: E402

BODY = 'Un petit site.\n\n```projet\nslug: essai-un\nnom: Essai Un\ntype: static\n```\n'


class Fake(System):
    """Aucun processus : GitHub et systemd sont des dictionnaires."""

    def __init__(self, env):
        super().__init__(env)
        self.issues, self.comments, self.mails, self.units, self.calls = {}, {}, [], {}, []
        self.crash_after_comment = False

    def add(self, n, title, body='', user='boss', editor=None):
        self.issues[n] = {'number': n, 'title': title, 'body': body, 'user': {'login': user}, 'editor': editor, 'html_url': f'https://github.com/o/t/issues/{n}',
                          'updated_at': M.iso(), 'state': 'open'}

    def gh_json(self, *a):
        self.calls.append(a)
        if a[1] == 'graphql':
            n = int(a[-1].split('=')[1])
            e = self.issues[n]['editor']
            return {'data': {'repository': {'issue': {'editor': {'login': e} if e else None, 'timelineItems': {'nodes': []}}}}}
        if '/comments' in a[1]:
            return self.comments.get(int(a[1].split('/issues/')[1].split('/')[0]), [])
        return [i for i in self.issues.values() if i['state'] == 'open']

    def gh(self, *a, check=True):
        self.calls.append(a)
        if a[:2] == ('issue', 'comment'):
            self.comments.setdefault(int(a[2]), []).append({'body': a[-1], 'user': {'login': 'boss'}, 'created_at': M.iso()})
            if self.crash_after_comment:
                self.crash_after_comment = False
                raise KeyboardInterrupt
        elif a[:2] == ('issue', 'close'):
            self.issues[int(a[2])]['state'] = 'closed'
        return ''

    def sudo(self, *a, check=True, **kw):
        self.calls.append(a)
        if a[0] == 'systemctl' and a[1] in ('enable', 'disable'):
            self.units[a[-1]] = a[1] == 'enable'
        return NS(returncode=0, stdout='', stderr='')

    def unit(self, verb, unit):
        up = self.units.get(unit, False)
        return {'is-active': 'active' if up else 'inactive', 'is-enabled': 'enabled' if up else 'disabled'}[verb]

    def notify(self, event, issue, title, url, fields, key):
        self.mails.append((event, issue, key))
        return 'sent'

    def tmux_ensure(self, name, windows):
        self.calls.append(('tmux', name))

    def tmux_close(self, name, keep):
        self.calls.append(('tmux-close', name))
        return True

    def http(self, url):
        return 200 if url else 0

    def capacity(self):
        pass


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.env = {'MASTER_REPO': 'o/t', 'MASTER_APPROVERS': 'boss', 'MASTER_MIN_ISSUE': '5', 'MASTER_STATE_DIR': str(self.dir / 'm'),
                    'MASTER_ENV_FILE': 'x', 'NOTIFY_TRANSPORT': 'file', 'CLAUDE_BIN': 'claude', 'HOME': str(self.dir)}
        self.sys = Fake(self.env)
        self.m = M.Master(self.env, self.sys)
        self.m.log = lambda msg: None

    def restart(self):
        self.m = M.Master(self.env, self.sys)
        self.m.log = lambda msg: None

    def go(self, times=30):
        self.m.poll()
        for _ in range(times):
            for r in self.m.state['requests'].values():
                r['not_before'] = 0
            for p in self.m.projects.values():
                if p.get('quiet_since'):
                    p['quiet_since'] -= 60
            self.m.advance()

    def req(self, n):
        return self.m.state['requests'].get(str(n))


class Approval(Base):
    def test_unapproved_requests_are_ignored_silently(self):
        self.sys.add(6, '[NEW PROJECT][GO] a', BODY, user='mallory')
        self.sys.add(7, '[NEW PROJECT] sans go', BODY)
        self.sys.add(8, '[NEW PROJECT][GO] modifiée', BODY, editor='mallory')
        self.sys.add(9, 'Parler de [NEW PROJECT][GO]', BODY)
        self.sys.add(3, '[NEW PROJECT][GO] ancienne', BODY)
        self.go()
        self.assertEqual(self.m.state['requests'], {})
        self.assertEqual((self.sys.comments, self.sys.mails), ({}, []))

    def test_empty_queue_only_reads_github(self):
        self.go()
        self.assertEqual(len(self.sys.calls), 1)

    def test_bad_specs_block_and_can_be_corrected(self):
        for i, bad in enumerate(['rien', BODY + BODY, BODY.replace('essai-un', '../x'), BODY.replace('essai-un', 'a; rm -rf /'), BODY.replace('static', 'php'),
                                 BODY.replace('nom:', 'commande:'), BODY + 'clé ghp_' + 'a' * 36]):
            self.sys.add(20 + i, '[NEW PROJECT][GO] x', bad)
        self.go()
        self.assertEqual({r['state'] for r in self.m.state['requests'].values()}, {'BLOCKED'})
        self.assertEqual(self.m.projects, {})
        self.assertNotIn('ghp_a', json.dumps(self.sys.comments))


class New(Base):
    def setUp(self):
        super().setUp()
        self.done, self.boom = [], {}
        real = list(provision.STEPS)
        self.addCleanup(lambda: provision.STEPS.__setitem__(slice(None), real))

        def make(name):
            def step(prov, n, r, s):
                if self.boom.get(name):
                    self.boom[name] -= 1
                    raise self.exc
                self.done.append(name)
                r['proof'] = {'Commit': '`abc`', 'Vérifications': 'ok'}
            return step
        provision.STEPS[:] = [(n, ph, make(n)) for n, ph, _ in real]
        self.m.prov.repo_desc = lambda repo: None
        self.exc = RuntimeError('panne')

    def test_creates_once_and_reports(self):
        self.sys.add(6, '[NEW PROJECT][GO] Essai', BODY)
        self.go()
        self.go()
        self.assertEqual(self.req(6)['state'], 'DONE')
        self.assertEqual(len(self.done), len(provision.STEPS))
        self.assertEqual([m[0] for m in self.sys.mails], ['START', 'DEPLOYED'])
        self.assertEqual(self.m.projects['essai-un']['observed'], 'RUNNING')
        states = [h[1] for h in self.req(6)['history']]
        self.assertEqual(states, ['REQUESTED', 'VALIDATING', 'PROVISIONING', 'BOOTSTRAPPING', 'VERIFYING', 'DONE'])

    def test_duplicate_slug_is_blocked(self):
        self.sys.add(6, '[NEW PROJECT][GO] Essai', BODY)
        self.sys.add(7, '[NEW PROJECT][GO] Encore', BODY)
        self.go()
        self.assertEqual((self.req(6)['state'], self.req(7)['state']), ('DONE', 'BLOCKED'))

    def test_existing_repository_is_never_adopted(self):
        self.m.prov.repo_desc = lambda repo: 'o/essai-un à moi'
        self.sys.add(6, '[NEW PROJECT][GO] Essai', BODY)
        self.go()
        self.assertEqual((self.req(6)['state'], self.done), ('BLOCKED', []))

    def test_request_is_frozen(self):
        self.sys.add(6, '[NEW PROJECT][GO] Essai', BODY)
        self.go(2)
        self.sys.issues[6]['body'] = BODY.replace('essai-un', 'autre')
        self.go()
        self.assertEqual(list(self.m.projects), ['essai-un'])

    def test_crash_at_every_step_resumes_without_redoing(self):
        self.exc = KeyboardInterrupt()
        self.boom = {n: 1 for n, _, _ in provision.STEPS}
        self.sys.add(6, '[NEW PROJECT][GO] Essai', BODY)
        for _ in range(len(provision.STEPS) + 1):
            try:
                self.go()
            except KeyboardInterrupt:
                self.restart()
                self.m.prov.repo_desc = lambda repo: None
        self.assertEqual(self.req(6)['state'], 'DONE')
        self.assertEqual(len(self.done), len(provision.STEPS))
        self.assertEqual(len(self.sys.comments[6]), 2)

    def test_retries_are_bounded_then_resume_where_it_failed(self):
        self.boom = {'déploiement': 99}
        self.sys.add(6, '[NEW PROJECT][GO] Essai', BODY)
        self.go()
        self.assertEqual(self.req(6)['state'], 'FAILED')
        self.assertEqual(self.boom['déploiement'], 95)
        self.boom = {}
        self.req(6)['stopped_at'] = '2020-01-01T00:00:00Z'
        self.sys.comments[6].append({'body': 'reprendre', 'user': {'login': 'mallory'}, 'created_at': M.iso()})
        self.go()
        self.assertEqual(self.req(6)['state'], 'FAILED')
        self.sys.comments[6].append({'body': 'REPRENDRE', 'user': {'login': 'boss'}, 'created_at': M.iso()})
        self.go()
        self.assertEqual(self.req(6)['state'], 'DONE')
        self.assertEqual(self.done.count('dépôt privé'), 1)

    def test_comment_is_not_doubled_after_a_crash(self):
        self.sys.add(6, '[NEW PROJECT][GO] Essai', BODY)
        self.sys.crash_after_comment = True
        with self.assertRaises(KeyboardInterrupt):
            self.go()
        self.restart()
        self.m.prov.repo_desc = lambda repo: None
        self.go()
        self.assertEqual(sum('START' in c['body'] for c in self.sys.comments[6]), 1)


class Control(Base):
    """Moteur dev-template réel (orch.py) avec gh et claude factices."""

    def setUp(self):
        super().setUp()
        b = self.dir / 'bin'
        b.mkdir()
        self.gate = self.dir / 'finir'
        (self.dir / 'tickets.json').write_text(json.dumps([self.issue(1), self.issue(2)]))
        (b / 'gh').write_text(f'#!/bin/sh\n[ -e {self.dir}/lent ] && sleep 0.4\ncase "$1 $2" in "issue list") cat {self.dir}/tickets.json;; "pr view") echo \'{{"state":"OPEN"}}\';; esac\n')
        (b / 'claude').write_text(f'#!/bin/sh\necho debut >> {self.dir}/sessions\nwhile [ ! -e {self.gate} ]; do sleep 0.05; done\n'
                                  'echo \'{"status":"WAITING_OWNER","pr":"https://x/pull/1","commit_sha":"abc"}\' > "$ORCH_STATUS_FILE"\n')
        for f in b.iterdir():
            f.chmod(0o755)
        repo = self.dir / 'depot'
        git = ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.org']
        subprocess.run([*git, 'init', '-q', '-b', 'main', repo], check=True)
        subprocess.run([*git, '-C', repo, 'commit', '-q', '--allow-empty', '-m', 'x'], check=True)
        subprocess.run([*git, 'clone', '-q', '--bare', repo, self.dir / 'origine'], check=True, capture_output=True)
        subprocess.run([*git, '-C', repo, 'remote', 'add', 'origin', self.dir / 'origine'], check=True)
        subprocess.run([*git, '-C', repo, 'fetch', '-q', 'origin'], check=True)
        self.st = self.dir / 'etat'
        self.conf = self.dir / 'orch.env'
        self.conf.write_text(f'ORCH_NAME=dev-a\nGITHUB_REPO=o/a\nREPO_DIR={repo}\nWORKTREES_DIR={self.dir}/wt\nORCH_STATE_DIR={self.st}\nGH_BIN={b}/gh\n'
                             f'CLAUDE_BIN={b}/claude\nGATE_CMD=true\nNOTIFY_TRANSPORT=file\nNOTIFY_TO=t@example.org\nNOTIFY_FROM=t@example.org\nPOLL_SECONDS=0\n')
        self.cli = [sys.executable, str(ROOT / 'orchestrator' / 'orch.py'), '--env', str(self.conf)]
        self.m.projects['a'] = self.project('a', 'dev', cli=self.cli, state_dir=str(self.st))
        self.sys.units['dev-a.service'] = True

    @staticmethod
    def issue(n):
        return {'number': n, 'title': f't{n}', 'url': 'u', 'labels': [{'name': 'agent:auto'}]}

    @staticmethod
    def project(slug, engine, **kw):
        return {'name': slug.upper(), 'engine': engine, 'url': 'https://x', 'service': f'dev-{slug}.service', 'desired': 'RUNNING', 'observed': 'RUNNING',
                'tmux': [f'{slug}-dev'], **kw}

    def cycle(self):
        return subprocess.run([*self.cli, 'cycle'], capture_output=True, text=True).stdout.strip().split('\n')[-1]

    def sessions(self):
        f = self.dir / 'sessions'
        return f.read_text().count('debut') if f.exists() else 0

    def wait(self, cond):
        end = time.time() + 10
        while not cond():
            self.assertLess(time.time(), end, 'délai')
            time.sleep(0.02)

    def test_pause_lets_the_running_ticket_finish_and_takes_no_other(self):
        t = threading.Thread(target=self.cycle)
        t.start()
        self.wait(self.sessions)
        self.sys.add(6, '[PAUSE PROJECT][GO] A')
        self.go(5)
        self.assertEqual((self.m.projects['a']['observed'], self.sys.units['dev-a.service']), ('DRAINING', True))
        self.restart()  # redémarrage du master pendant le drain
        self.go(3)
        self.assertEqual(self.m.projects['a']['observed'], 'DRAINING')
        self.gate.touch()
        t.join()
        self.assertEqual(self.cycle(), 'drained')
        self.go(3)
        self.assertEqual((self.m.projects['a']['observed'], self.sys.units['dev-a.service'], self.sessions()), ('PAUSED', False, 1))
        self.assertEqual(json.loads((self.st / 'state.json').read_text())['tickets']['1']['status'], 'WAITING_OWNER')
        self.assertIn(('tmux-close', 'a-dev'), self.sys.calls)
        self.assertEqual(self.req(6)['state'], 'DONE')
        self.assertEqual(self.cycle(), 'drained')  # même relancé par erreur, il ne prend rien
        # reprise : la file repart avec le ticket suivant
        self.sys.add(7, '[RESUME PROJECT][GO] a')
        self.m.poll()
        self.m.advance()
        self.m.advance()
        self.assertEqual(self.cycle(), 'WAITING_OWNER')
        self.go(3)
        self.assertEqual((self.m.projects['a']['observed'], self.sys.units['dev-a.service'], self.sessions()), ('RUNNING', True, 2))

    def test_reboot_during_drain_finishes_the_engaged_ticket(self):
        p = subprocess.Popen([*self.cli, 'cycle'], stdout=subprocess.DEVNULL, start_new_session=True)
        self.wait(self.sessions)
        self.sys.add(6, '[PAUSE PROJECT][GO] a')
        self.go(2)
        os.killpg(p.pid, 9)
        p.wait()
        self.gate.touch()
        self.restart()
        self.assertEqual(self.cycle(), 'WAITING_OWNER')
        self.assertEqual(self.cycle(), 'drained')
        self.go(3)
        self.assertEqual(self.m.projects['a']['observed'], 'PAUSED')
        self.assertEqual(json.loads((self.st / 'state.json').read_text())['tickets']['2']['status'], 'READY')

    def test_race_between_pickup_and_pause(self):
        """Pause posée à des instants variés de la prise : le ticket finit, ou n'a jamais commencé ; jamais les deux."""
        self.gate.touch()
        (self.dir / 'lent').touch()
        for delay in (0.05, 0.3, 0.5, 0.6, 0.8):
            subprocess.run([*self.cli, 'resume'], check=True)
            (self.st / 'state.json').unlink(missing_ok=True)
            before = self.sessions()
            t = threading.Thread(target=self.cycle)
            t.start()
            time.sleep(delay)
            r = self.m.engines.drain(self.m.projects['a'])
            t.join()
            while self.cycle() != 'drained':
                pass
            self.assertTrue(self.m.engines.drain(self.m.projects['a'])['done'], r)
            tickets = json.loads((self.st / 'state.json').read_text())['tickets']
            ran = self.sessions() - before
            self.assertLessEqual(ran, 1)
            self.assertEqual(sum(t['status'] == 'WAITING_OWNER' for t in tickets.values()), ran)

    def test_dead_worker_during_drain_is_reported_not_killed(self):
        self.st.mkdir(exist_ok=True)
        (self.st / 'state.json').write_text(json.dumps({'tickets': {'1': {'status': 'RUNNING'}}, 'sessions': []}))
        self.sys.add(6, '[PAUSE PROJECT][GO] a')
        self.go(2)
        self.sys.units['dev-a.service'] = False
        self.go(5)
        self.assertEqual(self.m.projects['a']['observed'], 'DRAINING')
        self.assertEqual([m[0] for m in self.sys.mails], ['START', 'BLOCKED'])

    def test_resume_cancels_a_pending_pause(self):
        t = threading.Thread(target=self.cycle)
        t.start()
        self.wait(self.sessions)
        self.sys.add(6, '[PAUSE PROJECT][GO] a')
        self.go(2)
        self.sys.add(7, '[RESUME PROJECT][GO] a')
        self.go(2)
        self.gate.touch()
        t.join()
        self.assertEqual(self.cycle(), 'WAITING_OWNER')
        self.go(3)
        self.assertEqual((self.req(6)['targets'], self.req(7)['targets']), ({'a': 'CANCELLED'}, {'a': 'RUNNING'}))
        self.assertNotIn(('systemctl', 'disable', '--now', 'dev-a.service'), self.sys.calls)
        self.assertEqual(self.sessions(), 2)

    def test_focus_pauses_the_others_only(self):
        for s in 'bc':
            self.m.projects[s] = self.project(s, 'dev', cli=['true'], state_dir=str(self.dir / s))
            (self.dir / s).mkdir()
            (self.dir / s / 'DRAIN').write_text('j')
            (self.dir / s / 'state.json').write_text('{"tickets": {}, "drained": "j"}')
            self.sys.units[f'dev-{s}.service'] = True
        self.m.projects['cron'] = self.project('cron', 'none')
        self.sys.add(6, '[FOCUS PROJECT][GO] A')
        self.go(5)
        self.assertEqual({s: p['desired'] for s, p in self.m.projects.items()}, {'a': 'RUNNING', 'b': 'PAUSED', 'c': 'PAUSED', 'cron': 'RUNNING'})
        self.assertEqual(self.req(6)['state'], 'DONE')

    def test_busy_console_is_closed_later(self):
        self.m.projects['b'] = self.project('b', 'dev', observed='PAUSED', desired='PAUSED', left=['b-dev'])
        self.sys.tmux_close = lambda name, keep: False
        self.m.watch()
        self.assertEqual(self.m.projects['b']['left'], ['b-dev'])
        self.sys.tmux_close = lambda name, keep: True
        self.m.watch()
        self.assertEqual(self.m.projects['b']['left'], [])

    def test_unknown_project_is_blocked(self):
        self.sys.add(6, '[PAUSE PROJECT][GO] a, inconnu')
        self.go(3)
        self.assertEqual((self.req(6)['state'], self.m.projects['a']['desired']), ('BLOCKED', 'RUNNING'))

    def test_failed_delivery_is_retried_without_a_new_session(self):
        self.gate.touch()
        ok = self.dir / 'deploiement-ok'
        curl = self.dir / 'curl'
        curl.write_text('#!/bin/sh\necho \'{"ok": true, "commit": "abc"}\'\n')
        curl.chmod(0o755)
        self.conf.write_text(self.conf.read_text() + f'AUTO_MERGE=1\nPUBLIC_URL=https://x\nDEPLOY_CMD=test -e {ok}\nPATH={self.dir}:{os.environ["PATH"]}\n')
        (self.dir / 'tickets.json').write_text(json.dumps([self.issue(1)]))
        blocked = self.issue(1)
        blocked['labels'].append({'name': 'agent:blocked'})
        gh = self.dir / 'bin' / 'gh'
        gh.write_text(gh.read_text().replace('#!/bin/sh', f'#!/bin/sh\necho "$1 $2" >> {self.dir}/appels').replace('"state":"OPEN"', '"state":"OPEN","mergeCommit":{"oid":"abc"}'))
        self.assertEqual(self.cycle(), 'WAITING_OWNER')
        (self.dir / 'tickets.json').write_text(json.dumps([blocked]))
        self.cycle()
        st = lambda: json.loads((self.st / 'state.json').read_text())['tickets']['1']  # noqa: E731
        self.assertEqual(st()['status'], 'BLOCKED')
        self.assertIn('issue reopen', (self.dir / 'appels').read_text())
        ok.touch()
        (self.dir / 'tickets.json').write_text(json.dumps([self.issue(1)]))
        self.cycle()
        self.cycle()
        self.assertEqual((st()['status'], self.sessions()), ('DONE', 1))

    def test_update_waits_for_the_running_ticket(self):
        done = []
        self.m.prov.version = lambda: 'v2'
        self.m.prov.install_orch = lambda *a, **k: done.append(k['start'])
        p = self.m.projects['a']
        p.update(orch=['a'], version='v1')
        t = threading.Thread(target=self.cycle)
        t.start()
        self.wait(self.sessions)
        self.m.watch()
        self.assertEqual((done, p['version']), ([], 'v1'))
        self.gate.touch()
        t.join()
        self.cycle()
        self.m.watch()
        self.assertEqual((done, p['version'], (self.st / 'DRAIN').exists()), ([True], 'v2', False))

    def test_deploy_command_survives_the_configuration_file(self):
        from system import load_env
        files = {}
        self.sys.write_root = lambda path, text, *a: files.update({path: text})
        s = {'slug': 'a', 'type': 'static', 'name': 'A', 'repo': 'o/a', 'url': 'https://a', 'auto_merge': True}
        self.m.prov.step_orch('1', {'dashboard': '1'}, s)
        f = self.dir / 'relu.env'
        f.write_text(files['/etc/dev-a/orch.env'])
        r = subprocess.run(['bash', '-c', load_env(str(f))['DEPLOY_CMD'].replace('bash ', 'echo ', 1)], env={'DEPLOY_SHA': 'abc'}, capture_output=True, text=True)
        self.assertTrue(r.stdout.strip().endswith('a static abc'), r)
        with self.assertRaises(RuntimeError):
            self.m.prov.install_orch('a', 'A', 'o/a', 'https://a', True, '', 'x "$DEPLOY_SHA"')

    # -- anciens moteurs --
    def lq(self, tasks, mode='RUNNING', session=None):
        d = self.dir / 'lq'
        d.mkdir(exist_ok=True)
        con = sqlite3.connect(d / 'state.db')
        con.executescript('DROP TABLE IF EXISTS control; DROP TABLE IF EXISTS tasks; DROP TABLE IF EXISTS sessions;'
                          'CREATE TABLE control(key TEXT PRIMARY KEY, value TEXT); CREATE TABLE tasks(issue INTEGER, status TEXT, not_before TEXT);'
                          'CREATE TABLE sessions(issue INTEGER, ended_at TEXT);')
        con.execute('INSERT INTO control VALUES("mode", ?)', (mode,))
        con.executemany('INSERT INTO tasks VALUES(?,?,?)', tasks)
        if session:
            con.execute('INSERT INTO sessions VALUES(?, NULL)', (session,))
        con.commit()
        con.close()
        p = self.m.projects.setdefault('lq', self.project('lq', 'lq', cli=['lq'], state_dir=str(d)))
        self.sys.units['dev-lq.service'] = True
        sent = []
        self.sys.run = lambda a, **k: sent.append(a[-1]) or NS(stdout='', returncode=0)
        return p, sent

    def test_lq_engine(self):
        p, sent = self.lq([(1, 'RUNNING', ''), (2, 'READY', '')], session=1)
        self.assertFalse(self.m.engines.drain(p)['done'])
        self.assertEqual(sent, ['pause'])
        p, sent = self.lq([(1, 'RUNNING', ''), (2, 'READY', '')], mode='PAUSED')  # entre deux sessions du même ticket
        self.assertFalse(self.m.engines.drain(p)['done'])
        self.assertEqual(sent, ['resume'])
        p, sent = self.lq([(1, 'RUNNING', '2999-01-01T00:00:00Z'), (2, 'READY', '')])  # différé : un autre passerait devant
        self.m.engines.drain(p)
        self.assertEqual(sent, ['pause'])
        p, sent = self.lq([(1, 'DONE', ''), (2, 'READY', '')], mode='PAUSED')
        self.assertTrue(self.m.engines.drain(p)['done'])
        self.assertEqual(sent, [])

    def test_already_stopped_project_is_recorded_with_its_unfinished_ticket(self):
        d = self.dir / 'k'
        d.mkdir()
        (d / 'PAUSE').touch()
        (d / 'state.json').write_text('{"tickets": {"238": {"status": "RUNNING"}}}')
        self.m.projects['k'] = self.project('k', 'flag', cli=['k'], state_dir=str(d))
        self.sys.add(6, '[PAUSE PROJECTS][GO] k')
        self.go(4)
        self.assertEqual(self.m.projects['k']['observed'], 'PAUSED')
        self.assertIn('#238', self.m.projects['k']['note'])


if __name__ == '__main__':
    unittest.main()
