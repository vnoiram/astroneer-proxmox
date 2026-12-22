"""Unit tests of the kit's own launcher: console client, PlayFab client, launcher logic.

The console server and PlayFab are local doubles built from the public
protocol descriptions (tests/fakes.py); no real service is contacted.
"""
import importlib, io, json, os, socket, sys, tempfile, threading, time, types, unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'local'),str(ROOT/'tests')]
import policy as p, playfab_client, astro_launcher as L
from astro_console import Console, ConsoleError, argument, status_of
from fakes import MockPlayFab

class ConsoleServer:
    """One-client TCP console like the game's: password line first, then commands."""
    def __init__(self,password='secret-password-123',replies=None):
        self.password=password;self.replies=replies or {};self.lines=[];self.auth_ok=[]
        self.sock=socket.socket();self.sock.bind(('127.0.0.1',0));self.sock.listen(1);self.port=self.sock.getsockname()[1]
        threading.Thread(target=self.serve,daemon=True).start()
    def serve(self):
        while True:
            try: conn,_=self.sock.accept()
            except OSError: return
            with conn:
                buf=b'';authed=False
                try:
                    while True:
                        chunk=conn.recv(4096)
                        if not chunk: break
                        buf+=chunk
                        while b'\n' in buf:
                            line,buf=buf.split(b'\n',1);line=line.decode()
                            if not authed:
                                authed=line==self.password;self.auth_ok.append(authed)
                                if not authed: raise OSError
                                continue
                            self.lines.append(line)
                            reply=self.replies.get(line.split(' ')[0])
                            if callable(reply): reply=reply(line)
                            if reply is not None: conn.sendall(reply)
                except OSError: pass
    def close(self): self.sock.close()

STATS={'build':'1.0','ownerName':'Owner','maxInGamePlayers':3,'playersInGame':0,'playersKnownToGame':0,'saveGameName':'BASE','playerActivityTimeout':0,'secondsInGame':1,'serverName':'S','serverURL':'8.8.8.8:7777','averageFPS':30.0,'hasServerPassword':True,'isEnforcingWhitelist':False,'creativeMode':False,'isAchievementProgressionDisabled':False}

class ConsoleTest(unittest.TestCase):
    def server(self,**replies):
        s=ConsoleServer(replies=replies);self.addCleanup(s.close)
        c=Console(s.port,s.password,timeout=2);self.addCleanup(c.close)
        self.assertTrue(c.open());return s,c
    def test_password_first_then_json_commands(self):
        s,c=self.server(DSServerStatistics=json.dumps(STATS).encode()+b'\r\n',
            DSListPlayers=b'{"playerInfo":[{"playerGuid":"g1","playerCategory":"Owner","playerName":"Owner","inGame":true,"index":0}]}\r\n',
            DSListGames=b'{"activeSaveName":"BASE","gameList":[{"name":"BASE","date":"2026.12.17-12.34.56","bHasBeenFlaggedAsCreativeModeSave":false}]}\r\n')
        self.assertEqual(c.statistics()['saveGameName'],'BASE')
        self.assertEqual(c.players()[0]['playerName'],'Owner')
        self.assertEqual(c.games()['activeSaveName'],'BASE')
        self.assertEqual(s.auth_ok,[True]);self.assertEqual(s.lines,['DSServerStatistics','DSListPlayers','DSListGames'])
    def test_text_replies_and_silent_commands(self):
        s,c=self.server(DSSetDenyUnlisted=lambda l:b'UAstroServerCommExecutor::DSSetDenyUnlisted: SetDenyUnlistedPlayers changed 1\r\n',
            DSKickPlayerGuid=lambda l:b'UAstroServerCommExecutor::DSKickPlayerGuid: request to kick player '+l.split()[1].encode()+b'\r\n',
            DSServerStatistics=json.dumps(STATS).encode()+b'\r\n')
        self.assertEqual(c.deny_unlisted(True)[0],True)
        self.assertTrue(c.kick('abc')[0])
        c.save();c.save('My World')
        self.assertIsNone(c.load('OTHER'))  # documented as silent: no reply within the short wait
        self.assertEqual(c.statistics()['build'],'1.0')  # no reply was left behind to desync
        self.assertEqual(s.lines,['DSSetDenyUnlisted true','DSKickPlayerGuid abc','DSSaveGame','DSSaveGame "My World"','DSLoadGame OTHER','DSServerStatistics'])
    def test_late_reply_is_discarded_before_next_request(self):
        s,c=self.server(DSLoadGame=b'{"status":true,"message":""}\r\n',DSServerStatistics=json.dumps(STATS).encode()+b'\r\n')
        c.request('DSLoadGame X',reply=False);time.sleep(.2)
        self.assertEqual(c.statistics()['saveGameName'],'BASE')
    def test_wrong_password_closes(self):
        s=ConsoleServer();self.addCleanup(s.close)
        c=Console(s.port,'wrong-password-0000',timeout=1);self.assertTrue(c.open())
        with self.assertRaises(ConsoleError): c.statistics()
        self.assertFalse(c.connected)
    def test_refused_port_is_false_not_exception(self):
        with socket.socket() as t: t.bind(('127.0.0.1',0));port=t.getsockname()[1]
        self.assertFalse(Console(port,'x',timeout=.5).open())
    def test_non_json_reply_rejected(self):
        s,c=self.server(DSListPlayers=b'garbage\r\n')
        with self.assertRaises(ConsoleError): c.players()
    def test_argument_injection_refused(self):
        for bad in ('a\nDSServerShutdown','a\rb','a"b','','a\u2028b','\x1b[31m'):
            with self.assertRaises(ValueError): argument(bad)
        self.assertEqual(argument('two words'),'"two words"')
        with self.assertRaises(ValueError): Console(1,'x').set_category('a','Owner')
    def test_status_of(self):
        self.assertIsNone(status_of(None));self.assertTrue(status_of(b'{"status":true}\r\n'));self.assertFalse(status_of(b'{"status":false,"message":"x"}'))
        self.assertEqual(status_of(b'some text\r\n'),'some text')

class PlayFabTest(unittest.TestCase):
    def setUp(self):
        self.mock=MockPlayFab();self.addCleanup(self.mock.close);self.pf=playfab_client.PlayFab(self.mock.url,timeout=5)
    def test_login_creates_account_then_reuses(self):
        self.assertEqual(self.pf.login('guid1234567890ab'),'TICKET-guid1234567890ab')
        self.assertEqual([c[1]['CreateAccount'] for c in self.mock.calls],[False,True])
        self.pf.login('guid1234567890ab');self.assertEqual(self.mock.calls[-1][1]['CreateAccount'],False)
        self.assertEqual(self.mock.calls[0][1]['TitleId'],'5EA1')
    def test_lobbies_and_deregister(self):
        self.pf.login('g');self.mock.lobbies.update({'L1':'8.8.8.8:7777','L2':'1.1.1.1:7777'})
        self.assertEqual([g['LobbyID'] for g in self.pf.lobbies('8.8.8.8:7777')],['L1'])
        self.assertTrue(self.pf.deregister('L1'));self.assertEqual(self.pf.lobbies('8.8.8.8:7777'),[])
        self.assertEqual(self.mock.calls[-2][2],'TICKET-g')  # X-Authorization carried
    def test_errors_and_health(self):
        with self.assertRaises(playfab_client.PlayFabError): self.pf.lobbies('x')  # not logged in
        self.pf.login('g');self.mock.fail['GetCurrentGames']=1
        with self.assertRaises(playfab_client.PlayFabError): self.pf.lobbies('8.8.8.8:7777')
        self.assertTrue(self.pf.healthy());self.mock.unhealthy=True;self.assertFalse(self.pf.healthy())
        with socket.socket() as t: t.bind(('127.0.0.1',0));port=t.getsockname()[1]
        self.assertFalse(playfab_client.PlayFab(f'http://127.0.0.1:{port}',timeout=1).healthy())
    def test_production_endpoint_is_https_and_fixed(self):
        self.assertEqual(playfab_client.BASE,'https://5ea1.playfabapi.com')
        self.assertNotIn('PLAYFAB',''.join(k for k in os.environ if 'ASTRO' in k))

class LauncherBase(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        env=patch.dict(os.environ,{'ASTRO_DATA':self.tmp.name});env.start();self.addCleanup(env.stop)
        importlib.reload(p);importlib.reload(L);self.addCleanup(importlib.reload,L);self.addCleanup(importlib.reload,p)
        p.directories();self.save=p.SAVES/'BASE$2026.12.17-12.34.56.savegame';self.save.write_bytes(b'world')
        p.configure('8.8.8.8','Owner','Srv','BASE')  # documentation-only IP; nothing registers it
        (p.DATA/'logs').mkdir(exist_ok=True)
    def server(self,console=None,playfab=None):
        settings=L.load_settings(p.DATA/'launcher.toml')
        return L.Server(settings,playfab=playfab or types.SimpleNamespace(),events=L.Events(),console=console or FakeConsole(self),wine='/bin/true',wineserver='/bin/true')

class FakeConsole:
    """Stands in for astro_console.Console inside the launcher."""
    def __init__(self,test,connect=True):
        self.test=test;self.connected=False;self.can_connect=connect;self.calls=[];self.save_effect=None
        self.stats=dict(STATS);self.player_rows=[];self.games_reply={'activeSaveName':'BASE','gameList':[{'name':'BASE','date':'2026.12.17-12.34.56'}]}
    def open(self):
        self.calls.append('open');self.connected=self.can_connect;return self.connected
    def close(self): self.connected=False
    def statistics(self): self.calls.append('stats');return dict(self.stats)
    def players(self): return [dict(r) for r in self.player_rows]
    def games(self): return json.loads(json.dumps(self.games_reply))
    def save(self,name=None):
        self.calls.append('save')
        if self.save_effect: self.save_effect()
    def shutdown(self): self.calls.append('shutdown')
    def kick(self,guid): self.calls.append('kick '+guid);return True,'UAstroServerCommExecutor::DSKickPlayerGuid: request to kick player '+guid
    def deny_unlisted(self,on): self.calls.append(f'deny {on}');return True,'UAstroServerCommExecutor::DSSetDenyUnlisted: SetDenyUnlistedPlayers changed 1'
    def set_category(self,name,cat): self.calls.append(f'category {name} {cat}');return True
    def load(self,name): self.calls.append('load '+name);self.games_reply['activeSaveName']=name;return None

class SettingsTest(LauncherBase):
    def test_configured_file_loads(self):
        s=L.load_settings(p.DATA/'launcher.toml')
        self.assertEqual((s['public_ip'],s['port'],s['console_port']),('8.8.8.8',7777,1234))
        self.assertGreaterEqual(len(s['console_password']),16)
    def test_unsafe_overrides_refused(self):
        base=(p.DATA/'launcher.toml').read_text()
        for extra in ('DisableEncryption = true','AstroServerPath = "/tmp/x"','PlayfabAPIInterval = 0','WineBootTimeout = 5','LogDebugMessages = "yes"'):
            key=extra.split(' ')[0]
            text='\n'.join(l for l in base.splitlines() if not l.startswith(key+' '))+'\n'
            (p.DATA/'launcher.toml').write_text(text.replace('[launcher]\n','[launcher]\n'+extra+'\n'))
            with self.assertRaises(L.LaunchError,msg=extra): L.load_settings(p.DATA/'launcher.toml')
    def test_build_version(self):
        self.assertIsNone(L.build_version())
        (p.GAME/'build.version').write_text('1.32.65.0 build\n');self.assertEqual(L.build_version(),'1.32.65.0 build')
        (p.GAME/'build.version').write_text('\n');self.assertIsNone(L.build_version())
        (p.GAME/'build.version').write_text('bad\x1b[31m\n');self.assertIsNone(L.build_version())

class EventsTest(LauncherBase):
    def test_join_leave_save_and_world_change(self):
        srv=self.server();c=srv.console;c.connected=True
        self.assertTrue(srv.refresh())
        c.player_rows=[{'playerGuid':'g1','playerName':'Ann','playerCategory':'Unlisted','inGame':True}];srv.refresh()
        c.games_reply['gameList'][0]['date']='2026.12.17-12.40.00';srv.refresh()
        c.player_rows[0]['inGame']=False;srv.refresh()
        c.games_reply={'activeSaveName':'OTHER','gameList':[{'name':'OTHER','date':'2026.01.01-00.00.00'}]};srv.refresh()
        events=[json.loads(l) for l in (p.DATA/'logs/events.jsonl').read_text().splitlines()]
        self.assertEqual([e['event'] for e in events],['player_join','save','player_leave','savegame_change'])
        self.assertEqual(events[0]['name'],'Ann');self.assertEqual(events[3]['save'],'OTHER')
    def test_events_file_symlink_not_followed(self):
        target=Path(self.tmp.name)/'outside';(p.DATA/'logs/events.jsonl').symlink_to(target)
        L.Events().emit('shutdown');self.assertFalse(target.exists())

class CommandTest(LauncherBase):
    def setUp(self):
        super().setUp();self.srv=self.server();self.c=self.srv.console;self.c.connected=True;self.srv.state='running'
        self.c.player_rows=[{'playerGuid':'g1','playerName':'Ann Lee','playerCategory':'Unlisted','inGame':True},{'playerGuid':'g2','playerName':'Bob','playerCategory':'Whitelisted','inGame':False}]
        self.srv.refresh()
    def run_cmd(self,line):
        self.srv.submit(line);self.srv.run_commands()
    def test_commands(self):
        self.run_cmd('kick "Ann Lee"');self.run_cmd('kick Bob')  # Bob is offline: refused
        self.run_cmd('whitelist enable');self.run_cmd('player set Bob admin');self.run_cmd('player set Bob owner')
        self.run_cmd('savegame save');self.run_cmd('savegame new');self.run_cmd('nonsense')
        self.assertEqual([x for x in self.c.calls if x not in ('stats','open')],['kick g1','deny True','category Bob Admin','save'])
    def test_world_switch_confirms_active_save(self):
        self.c.games_reply['gameList'].append({'name':'OTHER','date':'2026.01.01-00.00.00'})
        with patch.object(L.time,'sleep'): self.run_cmd('savegame load OTHER')
        self.assertIn('load OTHER',self.c.calls);self.assertEqual(self.srv.save_list['activeSaveName'],'OTHER')
        self.run_cmd('savegame load MISSING');self.assertNotIn('load MISSING',self.c.calls)
    def test_shutdown_command_sets_stop(self):
        self.run_cmd('shutdown');self.assertTrue(self.srv.stop.is_set())
    def test_commands_wait_for_running_state(self):
        self.srv.state='starting';self.run_cmd('kick Bob');self.assertNotIn('kick g2',self.c.calls)

class GameLogTest(LauncherBase):
    def test_game_output_always_saved_to_file(self):
        srv=self.server();handle=srv.open_game_log()
        self.assertIsNotNone(handle)
        srv._pump(io.BytesIO(b'line one\nPlayFab failed\n'),handle)
        self.assertEqual(srv.game_log_path.parent,p.DATA/'logs')
        self.assertEqual(srv.game_log_path.read_text(),'line one\nPlayFab failed\n')
        self.assertEqual(list(srv.output),['line one','PlayFab failed'])
    def test_dump_game_file_log_tail(self):
        logs=p.SAVED/'Logs';logs.mkdir(parents=True,exist_ok=True)
        (logs/'AstroServer.log').write_text('\n'.join(f'log {i}' for i in range(50))+'\n')
        srv=self.server()
        with self.assertLogs(L.LOG,level='WARNING') as captured: srv.dump_game_file_log(lines=3)
        text='\n'.join(captured.output)
        self.assertIn('AstroServer.log',text);self.assertIn('[gamelog] log 49',text);self.assertNotIn('log 46',text)
    def test_dump_game_file_log_missing(self):
        srv=self.server()
        with self.assertLogs(L.LOG,level='WARNING') as captured: srv.dump_game_file_log()
        self.assertIn('No game log file',captured.output[0])

class StopTest(LauncherBase):
    def test_graceful_stop_saves_then_shuts_down(self):
        srv=self.server();srv.state='running';c=srv.console;c.connected=True
        c.save_effect=lambda:self.save.write_bytes(b'WORLD')  # same size, new content
        srv.stop.set()
        self.assertFalse(srv.stopping_step())
        self.assertEqual([x for x in c.calls if x!='stats'],['save','shutdown']);self.assertEqual(srv.state,'stopping')
        self.assertEqual(p.read_marker('last-save',{'observed','unverified'}),'observed')
        self.assertFalse(srv.stopping_step());self.assertEqual(c.calls.count('shutdown'),1)
    def test_console_drop_at_stop_reconnects_before_save(self):
        srv=self.server();srv.state='running';c=srv.console;c.connected=True
        c.save_effect=lambda:self.save.write_bytes(b'WORLD')
        first=c.statistics
        def dropped():
            c.statistics=first;c.connected=False;raise L.ConsoleError('ConnectionResetError')
        c.statistics=dropped;srv.stop.set()
        self.assertFalse(srv.stopping_step())
        self.assertEqual([x for x in c.calls if x!='stats'],['open','save','shutdown'])
        self.assertEqual(p.read_marker('last-save',{'observed','unverified'}),'observed')
    def test_save_of_other_world_is_not_confirmation(self):
        srv=self.server();srv.state='running';c=srv.console;c.connected=True
        c.save_effect=lambda:(p.SAVES/'OTHER$2026.12.17-12.34.56.savegame').write_bytes(b'x')
        with patch.object(L,'SAVE_CONFIRM',.3): self.assertFalse(srv.confirm_save())
        self.assertEqual(p.read_marker('last-save',{'observed','unverified'}),'unverified')
    def test_console_drop_retried_within_grace_then_killed(self):
        c=FakeConsole(self,connect=False);srv=self.server(console=c);srv.state='running';srv.stop.set()
        killed=[];srv.kill=lambda:killed.append(1)
        with patch.object(L.time,'sleep'): self.assertFalse(srv.stopping_step())
        self.assertFalse(killed)
        c.can_connect=True;self.assertFalse(srv.stopping_step());self.assertIn('shutdown',c.calls)
        c2=FakeConsole(self,connect=False);srv2=self.server(console=c2);srv2.state='running';srv2.stop.set();srv2.kill=lambda:killed.append(2)
        srv2.console_lost_at=time.monotonic()-L.RCON_RECONNECT_GRACE-1
        self.assertTrue(srv2.stopping_step());self.assertEqual(killed,[2])
        self.assertEqual(p.read_marker('last-exit',{'graceful','unverified'}),'unverified')
    def test_grace_counts_from_console_loss_not_stop_request(self):
        # Save check used most of the stop budget, then the console drops once.
        c=FakeConsole(self,connect=False);srv=self.server(console=c);srv.state='running';srv.stop.set()
        killed=[];srv.kill=lambda:killed.append(1)
        srv.stop_at=time.monotonic()-L.SAVE_CONFIRM-1;srv.shutdown_announced=True
        with patch.object(L.time,'sleep'): self.assertFalse(srv.stopping_step())
        self.assertFalse(killed)
        c.can_connect=True;self.assertFalse(srv.stopping_step());self.assertIn('shutdown',c.calls);self.assertFalse(killed)
    def test_deadline_never_resets(self):
        srv=self.server();srv.state='running';srv.console.connected=True;srv.stop.set();killed=[];srv.kill=lambda:killed.append(1)
        with patch.object(L,'SAVE_CONFIRM',.1): self.assertFalse(srv.stopping_step())
        srv.stop_at=time.monotonic()-L.STOP_DEADLINE-1
        self.assertTrue(srv.stopping_step());self.assertEqual(killed,[1])

class RegistrationTest(LauncherBase):
    def setUp(self):
        super().setUp();self.mock=MockPlayFab();self.addCleanup(self.mock.close)
        self.pf=playfab_client.PlayFab(self.mock.url,timeout=5)
    def test_stale_lobbies_removed_and_new_one_awaited(self):
        self.mock.lobbies.update({'OLD1':'8.8.8.8:7777','ELSE':'9.9.9.9:7777'})
        srv=self.server(playfab=self.pf);srv.ensure_ticket()
        old=srv.remove_stale_lobbies();self.assertEqual(old,{'OLD1'});self.assertEqual(self.mock.lobbies,{'ELSE':'9.9.9.9:7777'})
        srv.process=types.SimpleNamespace(poll=lambda:None)
        threading.Timer(.3,lambda:self.mock.lobbies.update({'NEW':'8.8.8.8:7777'})).start()
        with patch.object(L,'REGISTRATION_SETTLE',.5): self.assertTrue(srv.register(old))
        self.assertEqual(srv.lobby,'NEW')
    def test_errors_back_off_and_process_exit_ends_wait(self):
        srv=self.server(playfab=self.pf);srv.ensure_ticket();self.mock.fail['GetCurrentGames']=2
        state={'n':0}
        def poll():
            state['n']+=1;return 3 if state['n']>4 else None
        srv.process=types.SimpleNamespace(poll=poll,returncode=3)
        with patch.object(L.Server,'connect_console',lambda self:False): self.assertFalse(srv.register(set()))
    def test_login_retries_then_fails(self):
        srv=self.server(playfab=self.pf);self.mock.fail['LoginWithCustomID']=99
        with patch.object(srv.stop,'wait',lambda t:False):
            with self.assertRaises(L.LaunchError): srv.ensure_ticket()
        self.assertEqual(self.mock.names().count('LoginWithCustomID'),L.LOGIN_TRIES)
    def test_local_mode_skips_playfab_entirely(self):
        p.configure('192.168.10.50','Owner','Srv','BASE',local=True)
        settings=L.load_settings(p.DATA/'launcher.toml')
        self.assertTrue(settings['local_mode']);self.assertEqual(settings['public_ip'],'192.168.10.50')
        class Exploding:
            def __getattr__(self,name): raise AssertionError('PlayFab must not be consulted in local mode: '+name)
        srv=self.server(playfab=Exploding());srv.s=settings;srv.game_id='192.168.10.50:7777'
        srv.ensure_ticket();self.assertEqual(srv.remove_stale_lobbies(),set())
        srv.process=types.SimpleNamespace(poll=lambda:None)
        srv.console=FakeConsole(self)
        self.assertTrue(srv.wait_local_ready())
        self.assertIsNone(srv.lobby)
        srv.check_lobby();self.assertEqual(srv.unlisted_checks,0);self.assertIsNone(srv.lobby)
        # Console never answering still fails startup (process alive alone is not ready).
        srv.console=FakeConsole(self,connect=False)
        with patch.object(L,'LOCAL_READY_TIMEOUT',.2):
            self.assertFalse(srv.wait_local_ready())
        # TCP connect alone (wrong password / another app on 1234) is not ready:
        # statistics/players/games replies must actually come back.
        class SilentConsole(FakeConsole):
            def statistics(self): raise L.ConsoleError('closed')
        srv.console=SilentConsole(self)
        with patch.object(L,'LOCAL_READY_TIMEOUT',.2):
            self.assertFalse(srv.wait_local_ready())
        # No PlayFab object is even constructed in local mode.
        bare=L.Server(settings,events=L.Events(),console=FakeConsole(self),wine='/bin/true',wineserver='/bin/true')
        self.assertIsNone(bare.playfab)
    def test_lobby_check_reports_missing_once(self):
        srv=self.server(playfab=self.pf);srv.ensure_ticket();srv.lobby='MINE'
        srv.check_lobby();srv.last_lobby_check=None;srv.check_lobby()
        self.mock.lobbies['MINE']='8.8.8.8:7777';srv.last_lobby_check=None;srv.check_lobby()
        events=[json.loads(l)['event'] for l in (p.DATA/'logs/events.jsonl').read_text().splitlines()]
        self.assertEqual(events,['lobby_missing','lobby_back'])


class SilentCrashDiagTest(LauncherBase):
    def test_wine_debug_marker_one_shot_and_override(self):
        srv=self.server()
        self.assertEqual(srv.env().get('WINEDEBUG','-all'),'-all')
        (p.DATA/'wine-debug-next').write_text('x\n')
        self.assertEqual(srv.env()['WINEDEBUG'],'err+all,fixme-all')
        with patch.dict(os.environ,{'ASTRO_WINEDEBUG':'warn+all'}):
            self.assertEqual(srv.env()['WINEDEBUG'],'warn+all')
        with patch.dict(os.environ,{'ASTRO_WINEDEBUG':'bad;rm'}):
            self.assertEqual(srv.env()['WINEDEBUG'],'err+all,fixme-all')
    def test_dump_searches_wine_prefix_appdata(self):
        d=p.DATA/'wine/drive_c/users/astro/AppData/Local/Astro/Saved/Logs'
        d.mkdir(parents=True);(d/'Astro.log').write_text('quit reason here\n')
        srv=self.server()
        with self.assertLogs(L.LOG,level='WARNING') as captured:
            self.assertTrue(srv.dump_game_file_log())
        self.assertIn('quit reason here','\n'.join(captured.output))
    def test_dump_missing_reports_state_and_saved_files(self):
        srv=self.server()
        with self.assertLogs(L.LOG,level='WARNING') as captured:
            self.assertFalse(srv.dump_game_file_log())
        text='\n'.join(captured.output)
        self.assertIn('No game log file found',text);self.assertIn('[saved]',text)

if __name__=='__main__':unittest.main()
