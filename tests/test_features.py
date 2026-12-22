"""Restart on crash, planned restarts, restart when unlisted, live backups,
the operator console socket and the NAT loopback check."""
import datetime as dt, json, os, socket, sys, tempfile, threading, time, types, unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'local'),str(ROOT/'tests')]
import policy as p, astro_launcher as L, run as R
from test_launcher import LauncherBase

def events():
    f=p.DATA/'logs/events.jsonl'
    return [json.loads(x)['event'] for x in f.read_text().splitlines()] if f.exists() else []

class Schedule(unittest.TestCase):
    def test_every_hours_only(self):
        self.assertEqual(L.next_restart_time(1000,6,''),1000+6*3600)
        self.assertIsNone(L.next_restart_time(1000,0,''))
    def test_daily_at_time_and_sync_steps(self):
        with patch.dict(os.environ,{'TZ':'UTC'}):
            time.tzset()
            try:
                now=dt.datetime(2026,12,19,10,0,tzinfo=dt.timezone.utc).timestamp()
                self.assertEqual(L.next_restart_time(now,0,'04:00'),dt.datetime(2026,12,20,4,0,tzinfo=dt.timezone.utc).timestamp())
                self.assertEqual(L.next_restart_time(now,6,'04:00'),dt.datetime(2026,12,19,16,0,tzinfo=dt.timezone.utc).timestamp())
                # Never within a minute of starting.
                self.assertGreater(L.next_restart_time(dt.datetime(2026,12,19,3,59,30,tzinfo=dt.timezone.utc).timestamp(),0,'04:00')-now,60)
            finally: time.tzset()
    def test_time_zone_setting(self):
        tokyo=__import__('zoneinfo').ZoneInfo('Asia/Tokyo')
        now=dt.datetime(2026,12,19,21,0,tzinfo=tokyo).timestamp()
        self.assertEqual(L.next_restart_time(now,0,'04:00',tokyo),dt.datetime(2026,12,20,4,0,tzinfo=tokyo).timestamp())
        self.assertEqual(L.next_restart_time(now,0,'21:30',tokyo),dt.datetime(2026,12,19,21,30,tzinfo=tokyo).timestamp())
    def test_daily_keeps_wall_clock_across_clock_change(self):
        ny=__import__('zoneinfo').ZoneInfo('America/New_York')
        now=dt.datetime(2026,3,7,12,0,tzinfo=ny).timestamp()  # the clocks go forward on 8 March
        first=L.next_restart_time(now,0,'04:00',ny)
        self.assertEqual(dt.datetime.fromtimestamp(first,ny).hour,4)
        self.assertEqual(dt.datetime.fromtimestamp(L.next_restart_time(first+120,0,'04:00',ny),ny).hour,4)

class Settings(LauncherBase):
    def write(self,extra):
        t=(p.DATA/'launcher.toml').read_text()
        keys={l.split('=')[0].strip() for l in extra.splitlines()}
        t='\n'.join(l for l in t.splitlines() if l.split('=')[0].strip() not in keys)+'\n'+extra+'\n'
        (p.DATA/'launcher.toml').write_text(t)
    def test_defaults_written_by_configure(self):
        s=L.load_settings(p.DATA/'launcher.toml')
        self.assertEqual((s['restart_on_crash'],s['restart_every_hours'],s['restart_at'],s['restart_unlisted'],s['backup_minutes'],s['backup_keep'],s['time_zone']),(True,0,'',True,60,72,None))
        self.write('TimeZone = "Asia/Tokyo"');self.assertEqual(str(L.load_settings(p.DATA/'launcher.toml')['time_zone']),'Asia/Tokyo')
        self.assertEqual(p.preflight(False),'BASE')
    def test_configure_keeps_tuned_values(self):
        self.write('AutoRestartAt = "05:30"\nTimeZone = "Asia/Tokyo"\nBackupKeepCount = 10\nAutoRestartOnCrash = false\nAutoUpdateServer = true')
        p.configure('8.8.8.8','owner','ASTRONEER-3','BASE')
        s=L.load_settings(p.DATA/'launcher.toml')
        self.assertEqual((s['restart_at'],str(s['time_zone']),s['backup_keep'],s['restart_on_crash']),('05:30','Asia/Tokyo',10,False))
        text=(p.DATA/'launcher.toml').read_text()
        self.assertIn('AutoUpdateServer = false',text);self.assertEqual(text.count('AutoRestartAt ='),1)
    def test_configure_replaces_broken_file(self):
        (p.DATA/'launcher.toml').write_text('[launcher\nAutoRestartAt = 1')
        p.configure('8.8.8.8','owner','ASTRONEER-3','BASE');self.assertEqual(L.load_settings(p.DATA/'launcher.toml')['restart_at'],'')
    def test_bad_values_refused(self):
        for extra in ('AutoRestartAt = "25:00"','AutoRestartAt = "4:00"','AutoRestartEveryHours = 0.05','AutoRestartEveryHours = 200','BackupIntervalMinutes = 1.5','BackupKeepCount = 0','AutoRestartOnCrash = "yes"','TimeZone = "Mars/Base"','TimeZone = "../../etc/passwd"','TimeZone = "/etc/localtime"','TimeZone = 9'):
            with self.subTest(extra=extra):
                base=(p.DATA/'launcher.toml').read_text();self.write(extra)
                with self.assertRaises(L.LaunchError): L.load_settings(p.DATA/'launcher.toml')
                (p.DATA/'launcher.toml').write_text(base)

class Restarts(LauncherBase):
    def running(self,**s):
        srv=self.server();srv.s.update(s);srv.state='running';srv.console.connected=True
        srv.process=types.SimpleNamespace(poll=lambda:None,returncode=None,kill=lambda:None,wait=lambda *a:None)
        srv.kill=lambda:None;srv.last_refresh_ok=time.monotonic();return srv
    def test_crash_asks_for_restart(self):
        srv=self.running();srv.process=types.SimpleNamespace(poll=lambda:3)
        self.assertEqual(srv.run_loop(),L.RESTART_EXIT)
        self.assertEqual(p.read_marker('restart-reason',{'crash'}),'crash');self.assertEqual(p.read_marker('last-exit',{'graceful','unverified'}),'unverified')
    def test_crash_without_restart_setting(self):
        srv=self.running(restart_on_crash=False);srv.process=types.SimpleNamespace(poll=lambda:3)
        self.assertEqual(srv.run_loop(),1)
    def test_planned_restart_waits_for_empty_server(self):
        srv=self.running();srv.next_restart=time.time()-1
        srv.players=[{'playerGuid':'g1','playerName':'Ann','inGame':True}]
        srv.check_restarts();self.assertFalse(srv.stop.is_set())
        srv.players[0]['inGame']=False;srv.check_restarts()
        self.assertTrue(srv.stop.is_set());self.assertEqual(srv.restart_reason,'scheduled');self.assertIn('restart',events())
    def test_graceful_planned_restart_exit(self):
        srv=self.running();srv.restart_reason='scheduled';srv.state='stopping';srv.process=types.SimpleNamespace(poll=lambda:0)
        self.assertEqual(srv.run_loop(),L.RESTART_EXIT)
        self.assertEqual(p.read_marker('restart-reason',{'scheduled'}),'scheduled');self.assertEqual(p.read_marker('last-exit',{'graceful'}),'graceful')
    def test_unlisted_restart_after_two_checks_only(self):
        srv=self.running();srv.players=[];srv.unlisted_checks=1;srv.check_restarts();self.assertFalse(srv.stop.is_set())
        srv.unlisted_checks=2;srv.check_restarts();self.assertEqual(srv.restart_reason,'unlisted')
        srv2=self.running(restart_unlisted=False);srv2.players=[];srv2.unlisted_checks=5;srv2.check_restarts();self.assertFalse(srv2.stop.is_set())
    def test_unknown_status_postpones(self):
        srv=self.running();srv.next_restart=time.time()-1;srv.players=None;srv.check_restarts();self.assertFalse(srv.stop.is_set())

class LiveBackup(LauncherBase):
    def test_backup_while_running_and_retention(self):
        srv=self.server();srv.state='running';c=srv.console;c.connected=True;n=[0]
        def save():
            n[0]+=1;self.save.write_bytes(b'WORLD%d'%n[0])
        c.save_effect=save;srv.s['backup_keep']=2
        for _ in range(3): self.assertIsNotNone(srv.live_backup())
        self.assertEqual(len(list((p.DATA/'backups').glob('*-live.tar.gz'))),2)
        self.assertIsNone(p.read_marker('last-save',{'observed','unverified'}))  # stop marker untouched
    def test_game_save_during_archive_retries_once(self):
        srv=self.server();srv.state='running';c=srv.console;c.connected=True;n=[0]
        def save():
            n[0]+=1;self.save.write_bytes(b'WORLD%d'%n[0])
        c.save_effect=save;orig=p.backup;calls=[]
        def busy(*a,**k):
            path=orig(*a,**k);calls.append(path)
            if len(calls)==1: self.save.write_bytes(b'AUTOSAVE')  # the game saves mid-archive
            return path
        with patch.object(p,'backup',busy): path=srv.live_backup()
        self.assertEqual(len(calls),2);self.assertEqual(path,calls[1])
        self.assertEqual(list((p.DATA/'backups').glob('*-live.tar.gz')),[calls[1]])
        def always(*a,**k):
            path=orig(*a,**k);self.save.write_bytes(b'AGAIN%d'%time.monotonic_ns());return path
        with patch.object(p,'backup',always): self.assertIsNone(srv.live_backup())
        self.assertEqual(list((p.DATA/'backups').glob('*-live.tar.gz')),[calls[1]])
    def test_unconfirmed_save_skips_backup(self):
        srv=self.server();srv.state='running';srv.console.connected=True
        with patch.object(L,'SAVE_CONFIRM',.2): self.assertIsNone(srv.live_backup())
        self.assertFalse(list((p.DATA/'backups').glob('*-live.tar.gz')))
    def test_interval(self):
        srv=self.server();srv.s['backup_minutes']=1;calls=[];srv.live_backup=lambda:calls.append(1)
        srv.check_backup();self.assertEqual(calls,[])
        srv.next_backup=time.monotonic()-1;srv.check_backup();self.assertEqual(calls,[1])
        srv.s['backup_minutes']=0;srv.next_backup=time.monotonic()-1;srv.check_backup();self.assertEqual(calls,[1])

class ConsoleSocket(LauncherBase):
    def test_command_reply_over_socket(self):
        import logging;old=L.LOG.level;L.LOG.setLevel(logging.DEBUG);self.addCleanup(L.LOG.setLevel,old)  # as setup_logging does
        srv=self.server();srv.state='running';srv.console.connected=True;srv.refresh()
        path=Path(self.tmp.name)/'console.sock';self.assertTrue(srv.open_console_socket(path));self.addCleanup(srv.close_console_socket)
        self.assertEqual(os.stat(path).st_mode&0o777,0o600)
        stop=threading.Event()
        def loop():
            while not stop.is_set(): srv.run_commands();time.sleep(.02)
        threading.Thread(target=loop,daemon=True).start();self.addCleanup(stop.set)
        import io, contextlib
        out=io.StringIO()
        with contextlib.redirect_stdout(out): self.assertEqual(R.console(['savegame','list'],path=str(path),timeout=10),0)
        self.assertIn('BASE',out.getvalue())
        out=io.StringIO()
        with contextlib.redirect_stdout(out): R.console(['nonsense'],path=str(path),timeout=10)
        self.assertIn('Unknown command',out.getvalue())
        out=io.StringIO()
        with contextlib.redirect_stdout(out): R.console(['restart'],path=str(path),timeout=10)
        self.assertEqual(srv.restart_reason,'manual')
    def test_info_while_world_loads(self):
        # 1.47.12.0 answered DSServerStatistics with an empty save and a garbage player limit
        # right after start; say it is loading rather than print those figures.
        import logging;old=L.LOG.level;L.LOG.setLevel(logging.DEBUG);self.addCleanup(L.LOG.setLevel,old)
        srv=self.server();srv.state='running';srv.console.connected=True;srv.refresh()
        srv.stats={**(srv.stats or {}),'saveGameName':'','maxInGamePlayers':1641588424}
        cap=L._Capture();L.LOG.addHandler(cap);self.addCleanup(L.LOG.removeHandler,cap)
        srv.execute('info')
        text='\n'.join(cap.lines)
        self.assertIn('still loading',text);self.assertNotIn('1641588424',text)
    def test_not_running_and_bad_input(self):
        with self.assertRaises(RuntimeError): R.console(['help'],path=str(Path(self.tmp.name)/'none.sock'),timeout=1)
        with self.assertRaises(ValueError): R.console(['a\nb'],path='x')
    def test_stale_socket_replaced_but_not_other_files(self):
        srv=self.server();path=Path(self.tmp.name)/'c.sock'
        s=socket.socket(socket.AF_UNIX);s.bind(str(path));s.close()
        self.assertTrue(srv.open_console_socket(path));srv.close_console_socket();self.assertFalse(path.exists())
        f=Path(self.tmp.name)/'plain';f.write_text('keep')
        self.assertFalse(srv.open_console_socket(f));self.assertEqual(f.read_text(),'keep')
        link=Path(self.tmp.name)/'link.sock';link.symlink_to(f)
        self.assertFalse(srv.open_console_socket(link));self.assertEqual(f.read_text(),'keep')
    def test_socket_outside_data_volume(self):
        srv=self.server()
        with tempfile.TemporaryDirectory() as other:
            path=Path(other)/'astro-console.sock'
            self.assertTrue(srv.open_console_socket(path));srv.close_console_socket()

class Serve(LauncherBase):
    def test_restart_loop_and_crash_limit(self):
        runs=[];t=[0.0]
        def start():
            runs.append(1);p.atomic(p.DATA/'restart-reason','crash\n');return R.RESTART_EXIT
        with patch.object(R,'p',p):
            code=R.serve(clock=lambda:t[0],wait=lambda s:False,start=start)
        self.assertEqual(code,1);self.assertEqual(len(runs),R.CRASH_LIMIT+1)
    def test_crashes_spread_out_keep_restarting(self):
        runs=[];t=[0.0]
        def start():
            runs.append(1);t[0]+=R.CRASH_WINDOW
            if len(runs)>=6: return 0
            p.atomic(p.DATA/'restart-reason','crash\n');return R.RESTART_EXIT
        with patch.object(R,'p',p): self.assertEqual(R.serve(clock=lambda:t[0],wait=lambda s:False,start=start),0)
        self.assertEqual(len(runs),6)
    def test_planned_restarts_unlimited_and_unknown_marker_counts_as_crash(self):
        runs=[]
        def start():
            runs.append(1)
            if len(runs)<10: p.atomic(p.DATA/'restart-reason','scheduled\n');return R.RESTART_EXIT
            p.atomic(p.DATA/'restart-reason','bogus\n');return R.RESTART_EXIT
        with patch.object(R,'p',p): self.assertEqual(R.serve(clock=lambda:0.0,wait=lambda s:False,start=start),1)
        self.assertEqual(len(runs),10+R.CRASH_LIMIT)
    def test_stop_between_runs(self):
        def start():
            p.atomic(p.DATA/'restart-reason','scheduled\n');p.record_exit(True);return R.RESTART_EXIT
        with patch.object(R,'p',p): self.assertEqual(R.serve(clock=lambda:0.0,wait=lambda s:True,start=start),0)

class NetCheck(LauncherBase):
    def test_loopback_packet_seen(self):
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s: s.bind(('127.0.0.1',0));port=s.getsockname()[1]
        with patch.object(R,'p',p), patch.object(p,'GAME_PORT',port), patch.object(p,'require_ip',lambda ip,mode=None:'127.0.0.1'):
            self.assertEqual(R.netcheck(wait=2),0)
    def test_port_in_use(self):
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
            s.bind(('0.0.0.0',0));port=s.getsockname()[1]
            with patch.object(R,'p',p), patch.object(p,'GAME_PORT',port), patch.object(p,'require_ip',lambda ip,mode=None:'127.0.0.1'):
                with self.assertRaises(RuntimeError): R.netcheck(wait=1)

if __name__=='__main__':unittest.main()
