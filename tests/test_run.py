"""Process-level tests of the real entrypoint and the real launcher.

run.py, astro_launcher.py, headless.py and policy.py run unmodified under
tini as UID 10000. Only the outside world is replaced by doubles from
tests/fakes.py: the game (started through a fake `wine`), SteamCMD and
PlayFab. Passing here does not prove the real game or PlayFab behave the same.
"""
import json, os, signal, shutil, socket, subprocess, sys, tarfile, tempfile, time, unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tests'))
import fakes

NEEDED=('setpriv','Xvfb','tini')

@unittest.skipUnless(os.getuid()==0 and all(shutil.which(x) for x in NEEDED),'root, setpriv, Xvfb and tini required (run inside the test image)')
class RunLifecycle(unittest.TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory();self.addCleanup(t.cleanup);self.root=Path(t.name);self.root.chmod(0o755)
        self.data=self.root/'data';self.data.mkdir(mode=0o700);os.chown(self.data,10000,10000)
        self.bootstrap=self.root/'bootstrap';self.bootstrap.mkdir();f=self.bootstrap/'steamcmd.sh';f.write_text('#!'+sys.executable+'\n'+fakes.FAKE_STEAM);f.chmod(0o755)
        self.fakes=fakes.install(self.root/'fakes')
        self.playfab=fakes.MockPlayFab();self.addCleanup(self.playfab.close)
        self.env={**os.environ,'ASTRO_DATA':str(self.data),'STEAMCMD':str(self.data/'steamcmd/steamcmd.sh'),'PYTHONUNBUFFERED':'1','PYTHONDONTWRITEBYTECODE':'1',
                  'PATH':str(self.root/'fakes')+':'+os.environ['PATH'],'WINEPREFIX':str(self.data/'wine'),'HOME':str(self.data/'home'),
                  'ASTRO_TEST_PLAYFAB':self.playfab.url,'ASTRO_TEST_LOCAL':str(ROOT/'local'),'FAKE_GAME':str(self.fakes['game']),'ASTRO_TEST_SETTLE':'1'}
        for k in ('DISPLAY','XAUTHORITY','PYTHONPATH'): self.env.pop(k,None)
        self.save=self.data/'game/Astro/Saved/SaveGames/BASE$2026.12.17-12.34.56.savegame'
        self.children=[];self.logs=[];self.addCleanup(self.cleanup_children)
    def cleanup_children(self):
        for proc in self.children:
            if proc.poll() is None:
                proc.terminate()
                try:proc.wait(timeout=30)
                except subprocess.TimeoutExpired:proc.kill();proc.wait()
            if proc.stdin:
                try:proc.stdin.close()
                except OSError:pass
        for log in self.logs: log.close()
    def command(self,*args):
        # Only the test harness swaps in the shim (mock PlayFab URL) and the fake Steam bootstrap.
        bootstrap='import sys;sys.path.insert(0,sys.argv.pop(1));import run;from pathlib import Path;run.LAUNCHER=Path(sys.argv.pop(1));run.STEAM_BOOTSTRAP=Path(sys.argv.pop(1));run.cli()'
        return ['setpriv','--reuid=10000','--regid=10000','--clear-groups','tini','-s','--',sys.executable,'-c',bootstrap,str(ROOT/'local'),str(self.fakes['launcher_shim.py']),str(self.bootstrap),*args]
    def call(self,*args,ok=True,env=None,timeout=60):
        r=subprocess.run(self.command(*args),env=env or self.env,capture_output=True,text=True,timeout=timeout)
        if ok:self.assertEqual(r.returncode,0,r.stdout+r.stderr)
        else:self.assertNotEqual(r.returncode,0,r.stdout+r.stderr)
        return r
    def start(self,*args):
        self.log=open(self.root/f'run-{len(self.children)}.log','w+');self.logs.append(self.log)
        proc=subprocess.Popen(self.command(*args),env=self.env,stdin=subprocess.PIPE,stdout=self.log,stderr=subprocess.STDOUT,text=True)
        self.children.append(proc);return proc
    def output(self):
        self.log.flush();return (self.root/f'run-{len(self.children)-1}.log').read_text()
    def wait_for(self,proc,check,what,timeout=30):
        until=time.monotonic()+timeout
        while time.monotonic()<until:
            if check(): return
            if proc.poll() is not None: break
            time.sleep(.1)
        self.fail(f'{what} not observed (exit={proc.poll()})\n'+self.output())
    def events(self):
        f=self.data/'logs/events.jsonl'
        return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []
    def wait_event(self,proc,kind,count=1):
        self.wait_for(proc,lambda:sum(e['event']==kind for e in self.events())>=count,'event '+kind)
    def send(self,proc,line):
        proc.stdin.write(line+'\n');proc.stdin.flush()
    def put(self,path,text):
        path.parent.mkdir(parents=True,exist_ok=True);path.write_text(text);os.chown(path,10000,10000)
    def players(self,rows): self.put(self.data/'fake-players.json',json.dumps(rows))
    def configure(self,new=False):
        if not new:
            self.save.parent.mkdir(parents=True,exist_ok=True)
            for d in self.save.parents:
                if d==self.root:break
                os.chown(d,10000,10000)
            self.put(self.save,'original world')
        self.call('configure','--public-ip','8.8.8.8','--owner','Owner','--save','BASE',*(['--new-world'] if new else []))
    def scenario(self,mode):self.put(self.data/'scenario',mode)
    def game_mode(self,mode):self.put(self.data/'fake-mode',mode)
    def stop(self,proc,timeout=60):
        t=time.monotonic();proc.send_signal(signal.SIGTERM);code=proc.wait(timeout);return code,time.monotonic()-t

    def test_full_lifecycle_register_console_players_world_switch_stop_backup_restore(self):
        proc=self.start('run')
        # No world-policy yet: the entrypoint waits instead of starting a launcher.
        self.wait_for(proc,lambda:'Offline maintenance' in self.output(),'offline wait')
        self.configure();proc.send_signal(signal.SIGPWR);self.assertEqual(proc.wait(10),0)
        self.call('doctor');self.call('update');self.assertFalse((self.data/'update.failed').exists())
        password=self.call('password').stdout.strip();self.assertTrue(password)
        # A lobby left over from an earlier run of this IP:port must be removed first.
        self.playfab.lobbies['STALE']='8.8.8.8:7777';self.playfab.lobbies['OTHER-SERVER']='203.0.113.9:7777'
        self.put(self.data/'game/Astro/Saved/SaveGames/OTHER$2026.11.01-10.00.00.savegame','second world')
        proc=self.start('run');self.wait_for(proc,lambda:(self.data/'registered').exists(),'registration')
        self.assertNotIn('STALE',self.playfab.lobbies);self.assertIn('OTHER-SERVER',self.playfab.lobbies)
        self.assertEqual([v for v in self.playfab.lobbies.values()].count('8.8.8.8:7777'),1)
        self.assertEqual(self.playfab.names()[:3],['LoginWithCustomID','LoginWithCustomID','GetCurrentGames'])
        for action in ('backup','update'):
            self.assertIn('Stop the server',self.call(action,ok=False).stderr)
        self.call('doctor')
        # Players join and leave; the launcher sees it through DSListPlayers.
        self.players([{'name':'Ann Lee','guid':'111','online':True},{'name':'Bob','guid':'222','online':True}])
        self.wait_event(proc,'player_join',2)
        self.send(proc,'list');self.send(proc,'kick "Ann Lee"');self.wait_event(proc,'player_leave')
        self.send(proc,'whitelist enable');self.send(proc,'player set Bob admin');self.send(proc,'info')
        self.wait_for(proc,lambda:'Whitelist: UAstroServerCommExecutor::DSSetDenyUnlisted' in self.output() and 'Category for Bob: set to Admin' in self.output(),'whitelist and category')
        self.send(proc,'savegame load OTHER');self.wait_event(proc,'savegame_change')
        self.send(proc,'savegame load BASE');self.wait_event(proc,'savegame_change',2)
        self.send(proc,'savegame new');self.wait_for(proc,lambda:'disabled' in self.output(),'savegame new refused')
        code,took=self.stop(proc)
        out=self.output()
        self.assertEqual(code,0,out);self.assertLess(took,15,out)
        self.assertEqual((self.data/'last-exit').read_text().strip(),'graceful');self.assertEqual((self.data/'last-save').read_text().strip(),'observed')
        self.assertNotIn('8.8.8.8:7777',self.playfab.lobbies.values())
        kinds=[e['event'] for e in self.events()]
        for kind in ('start','registered','player_join','player_leave','command','savegame_change','shutdown','stopped'): self.assertIn(kind,kinds)
        self.assertNotIn('crash',kinds)
        self.assertNotIn(password,out);self.assertNotIn(password,(self.data/'logs/events.jsonl').read_text())
        # The world written by the stop is the one in the backup and the restore.
        current=sorted((self.data/'game/Astro/Saved/SaveGames').glob('BASE$*.savegame'))[-1]
        self.call('backup');archive=next((self.data/'backups').glob('*confirmed-stop.tar.gz'))
        with tarfile.open(archive) as t:self.assertEqual(t.extractfile('Saved/SaveGames/'+current.name).read(),current.read_bytes())
        dst=self.root/'restored';dst.mkdir(mode=0o700);os.chown(dst,10000,10000);env={**self.env,'ASTRO_DATA':str(dst)}
        self.call('restore',str(archive),env=env);self.assertEqual(self.call('password',env=env).stdout.strip(),password);self.call('doctor',env=env)
        self.assertTrue(any(f.name.startswith('launcher-') for f in (self.data/'logs').iterdir()))

    def test_restart_does_not_wait_for_time_wait(self):
        self.configure();self.call('update');self.game_mode('time-wait')
        proc=self.start('run');self.wait_event(proc,'registered')
        self.send(proc,'list');time.sleep(1.5)
        code,_=self.stop(proc);self.assertEqual(code,0,self.output())
        # The game closed the console connection first: port 1234 is in TIME_WAIT now.
        t=time.monotonic();proc=self.start('run')
        self.wait_for(proc,lambda:sum(e['event']=='registered' for e in self.events())>=2,'second registration',timeout=120)
        self.assertNotIn('Port still held',self.output());self.assertLess(time.monotonic()-t,40)
        code,_=self.stop(proc);self.assertEqual(code,0,self.output())
        # Leave the console port free for the next test.
        until=time.monotonic()+80
        while time.monotonic()<until:
            try:
                with socket.socket() as probe: probe.bind(('0.0.0.0',1234));break
            except OSError: time.sleep(1)

    def test_update_failures_retry_and_block(self):
        self.configure()
        for mode in ('steam_error','bad_version'):
            self.scenario(mode);self.call('update',ok=False);self.assertTrue((self.data/'update.failed').exists(),mode)
            self.assertIn('Previous update incomplete',self.call('run',ok=False).stderr)
        self.scenario('already');self.call('update');self.assertFalse((self.data/'update.failed').exists());self.assertFalse((self.data/'update.backed-up').exists())

    def test_cancel_running_update(self):
        self.configure();self.scenario('cancel');proc=self.start('update')
        self.wait_for(proc,lambda:(self.data/'steam-ready').exists(),'steam start')
        proc.send_signal(signal.SIGTERM);self.assertNotEqual(proc.wait(20),0)
        self.assertTrue((self.data/'update.failed').exists());self.scenario('normal');self.call('update');self.assertFalse((self.data/'update.failed').exists())

    def test_crash_restarts_and_stop_while_waiting(self):
        self.configure();self.call('update');self.game_mode('crash');self.env['FAKE_CRASH_AFTER']='3'
        proc=self.start('run')
        self.wait_for(proc,lambda:'starting again in 30 s' in self.output(),'restart after crash',timeout=60)
        self.assertEqual((self.data/'last-exit').read_text().strip(),'unverified')
        code,took=self.stop(proc);self.assertEqual(code,1,self.output());self.assertLess(took,10)

    def test_crash_and_missing_registration_are_not_success(self):
        self.configure();self.call('update')
        toml=self.data/'launcher.toml'
        self.put(toml,toml.read_text().replace('AutoRestartOnCrash = true','AutoRestartOnCrash = false'))
        self.put(self.data/'last-exit','graceful\n');self.put(self.data/'last-save','observed\n');self.put(self.data/'registered','old\n')
        self.game_mode('crash');self.env['FAKE_CRASH_AFTER']='3'
        r=self.call('run',ok=False);self.assertIn('ended unexpectedly',r.stdout+r.stderr)
        self.assertEqual((self.data/'last-exit').read_text().strip(),'unverified');self.assertFalse((self.data/'last-save').exists())
        self.assertIn('crash',[e['event'] for e in self.events()])
        self.game_mode('no-register');self.env['ASTRO_TEST_REG_TIMEOUT']='4'
        r=self.call('run',ok=False);self.assertIn('Registration not observed',r.stdout+r.stderr)
        self.assertFalse((self.data/'registered').exists())
        self.call('backup');self.assertTrue(list((self.data/'backups').glob('*unverified.tar.gz')))

    def test_stop_during_registration_shuts_game_down(self):
        self.configure();self.call('update');self.game_mode('no-register')
        proc=self.start('run');self.wait_for(proc,lambda:'Started AstroServer.exe' in self.output(),'game start')
        time.sleep(1);code,took=self.stop(proc)
        self.assertNotEqual(code,0);self.assertLess(took,20,self.output())
        self.assertIn('Stop requested',self.output());self.assertIn('shutdown',[e['event'] for e in self.events()])
        self.assertFalse((self.data/'registered').exists())

    def test_unreachable_console_is_killed_after_grace(self):
        self.configure();self.call('update');self.game_mode('no-console')
        proc=self.start('run');self.wait_for(proc,lambda:(self.data/'registered').exists(),'registration')
        code,took=self.stop(proc,timeout=90)
        self.assertNotEqual(code,0);self.assertGreater(took,14);self.assertLess(took,60)
        self.assertIn('Console unavailable',self.output());self.assertEqual((self.data/'last-exit').read_text().strip(),'unverified')

    def test_playfab_down_starts_nothing(self):
        self.configure();self.call('update');self.playfab.unhealthy=True
        r=self.call('run',ok=False);self.assertIn('PlayFab API unavailable',r.stdout+r.stderr)
        self.assertFalse((self.data/'wine/fake-game.pid').exists())

    def test_doctor_does_not_promote_new_world(self):
        self.configure(new=True);self.put(self.save,'created world');self.call('doctor');self.assertEqual((self.data/'world-policy').read_text().strip(),'new')
    def test_missing_mount_refuses_maintenance_command(self):
        if any(x.split()[4]=='/data' for x in Path('/proc/self/mountinfo').read_text().splitlines()):self.skipTest('/data really mounted; do not touch it')
        env={**self.env,'ASTRO_DATA':'/data'}
        self.assertIn('Separate /data mount missing',self.call('password',ok=False,env=env).stderr)
    def test_no_password_and_missing_bootstrap(self):
        self.assertIn('not configured',self.call('password',ok=False).stderr)
        self.configure();(self.bootstrap/'steamcmd.sh').unlink();self.assertIn('bootstrap missing',self.call('update',ok=False).stderr);self.assertTrue((self.data/'update.failed').exists())
    def test_start_without_game_files_refused(self):
        self.configure();r=self.call('run',ok=False);self.assertIn('run update first',r.stdout+r.stderr)

if __name__=='__main__':unittest.main()
