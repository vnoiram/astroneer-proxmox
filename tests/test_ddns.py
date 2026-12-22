"""DDNS (dynamic global IPv4 tracking) tests.  No real service is
contacted: echo services and Cloudflare are local doubles via opener
injection / monkeypatching."""
import importlib, io, json, os, sys, tempfile, types, unittest, urllib.error
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'local'),str(ROOT/'tests')]
import policy as p, ddns, astro_launcher as L

class FakeResponse:
    def __init__(self,body): self.body=body if isinstance(body,bytes) else body.encode()
    def read(self,n=-1): return self.body[:n] if n>=0 else self.body
    def __enter__(self): return self
    def __exit__(self,*_): return False

def opener_for(mapping,calls=None):
    def opener(request,timeout=None):
        url=request.full_url
        if calls is not None: calls.append(request)
        if url not in mapping: raise OSError('no route')
        value=mapping[url]
        if isinstance(value,Exception): raise value
        return FakeResponse(value)
    return opener

class FetchTest(unittest.TestCase):
    def test_first_valid_global_wins(self):
        urls=['https://a.example/ip','https://b.example/ip']
        got=ddns.fetch_public_ip(urls,opener=opener_for({urls[0]:' 1.2.3.4\n',urls[1]:'5.6.7.8'}))
        self.assertEqual(got,'1.2.3.4')
    def test_private_garbage_and_failure_fall_through(self):
        urls=['https://a.example/ip','https://b.example/ip','https://c.example/ip','https://d.example/ip']
        got=ddns.fetch_public_ip(urls,opener=opener_for({
            urls[0]:'192.168.1.1',urls[1]:'<html>nope</html>',
            urls[2]:OSError('down'),urls[3]:'100.64.0.1'}))
        self.assertIsNone(got)  # CGNAT is not global either
    def test_all_fail_is_none_not_exception(self):
        self.assertIsNone(ddns.fetch_public_ip(['https://a.example/'],opener=opener_for({})))

class DdnsBase(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        env=patch.dict(os.environ,{'ASTRO_DATA':self.tmp.name});env.start();self.addCleanup(env.stop)
        importlib.reload(p);importlib.reload(ddns);importlib.reload(L)
        self.addCleanup(importlib.reload,L);self.addCleanup(importlib.reload,ddns);self.addCleanup(importlib.reload,p)
        p.directories();self.save=p.SAVES/'BASE$2026.12.17-12.34.56.savegame';self.save.write_bytes(b'world')
    def configure(self,**kw):
        p.configure('8.8.8.8','Owner','Srv','BASE',**kw)

class ConfigTest(DdnsBase):
    def test_defaults_when_absent(self):
        cfg=ddns.load_config()
        self.assertFalse(cfg['enabled']);self.assertEqual(cfg['interval_minutes'],10)
        self.assertTrue(all(u.startswith('https://') for u in cfg['check_urls']))
    def test_configure_ddns_writes_private_file_and_preserves(self):
        self.configure(ddns=True,ddns_interval=5,ddns_urls=['https://echo.example/ip'])
        path=p.DATA/'ddns.toml'
        self.assertEqual(oct(path.stat().st_mode & 0o777),'0o600')
        cfg=ddns.load_config()
        self.assertTrue(cfg['enabled']);self.assertEqual(cfg['interval_minutes'],5)
        self.assertEqual(cfg['check_urls'],['https://echo.example/ip'])
        self.configure()  # plain re-configure keeps DDNS settings
        self.assertTrue(ddns.load_config()['enabled'])
        self.configure(ddns=False)
        self.assertFalse(ddns.load_config()['enabled'])
    def test_local_disables_and_ddns_with_local_refused(self):
        self.configure(ddns=True)
        p.configure('192.168.10.50','Owner','Srv','BASE',local=True)
        self.assertFalse(ddns.load_config()['enabled'])
        with self.assertRaises(ValueError):
            p.configure('192.168.10.50','Owner','Srv','BASE',local=True,ddns=True)
    def test_invalid_values_refused_without_clobbering(self):
        self.configure(ddns=True)
        before=(p.DATA/'ddns.toml').read_text()
        for kw in ({'ddns_interval':0},{'ddns_interval':99999},
                   {'ddns_urls':['http://echo.example/ip']},
                   {'ddns_urls':['https://user:pass@echo.example/ip']}):
            with self.assertRaises(ValueError): self.configure(**kw)
            self.assertEqual((p.DATA/'ddns.toml').read_text(),before)
    def test_malformed_file_raises_key_names_only(self):
        (p.DATA/'ddns.toml').write_text('[cloudflare]\nEnabled = true\nZoneId = "z"\n')
        with self.assertRaises(ValueError) as ctx: ddns.load_config()
        self.assertIn('ZoneId',str(ctx.exception))
    def test_cloudflare_section_round_trip_and_token_preserved(self):
        self.configure(ddns=True)
        text=(p.DATA/'ddns.toml').read_text()
        (p.DATA/'ddns.toml').write_text(text+'''
[cloudflare]
Enabled = true
ZoneId = "zone123456"
RecordId = "record123456"
RecordName = "astro.example.com"
ApiToken = "secret-token-value"
''')
        cfg=ddns.load_config()
        self.assertEqual(cfg['cloudflare']['record_name'],'astro.example.com')
        self.configure()  # token survives a plain re-configure
        self.assertEqual(ddns.load_config()['cloudflare']['api_token'],'secret-token-value')
        self.configure(ddns_interval=3)  # and a DDNS re-configure
        cfg=ddns.load_config()
        self.assertEqual((cfg['interval_minutes'],cfg['cloudflare']['api_token']),(3,'secret-token-value'))

class CloudflareTest(unittest.TestCase):
    CF={'zone_id':'zone123456','record_id':'record123456','record_name':'astro.example.com',
        'api_token':'secret-token-value','api_token_file':None}
    def test_patch_payload_and_auth_header(self):
        calls=[]
        ok=ddns.update_cloudflare(self.CF,'1.2.3.4',
            opener=opener_for({'https://api.cloudflare.com/client/v4/zones/zone123456/dns_records/record123456':
                               json.dumps({'success':True})},calls))
        self.assertTrue(ok)
        (request,)=calls
        self.assertEqual(request.get_method(),'PATCH')
        self.assertEqual(request.get_header('Authorization'),'Bearer secret-token-value')
        body=json.loads(request.data)
        self.assertEqual(body,{'type':'A','name':'astro.example.com','content':'1.2.3.4','ttl':60,'proxied':False})
    def test_error_is_sanitized(self):
        def opener(request,timeout=None):
            raise urllib.error.HTTPError(request.full_url,403,'Forbidden',{},io.BytesIO(b'secret-token-value'))
        with self.assertRaises(ValueError) as ctx:
            ddns.update_cloudflare(self.CF,'1.2.3.4',opener=opener)
        self.assertNotIn('secret-token-value',str(ctx.exception))
        self.assertIn('403',str(ctx.exception))
    def test_non_global_refused_and_token_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            token=Path(tmp)/'token';token.write_text('file-token-value\n');token.chmod(0o600)
            cf=dict(self.CF,api_token=None,api_token_file=str(token))
            calls=[]
            ddns.update_cloudflare(cf,'1.2.3.4',
                opener=opener_for({'https://api.cloudflare.com/client/v4/zones/zone123456/dns_records/record123456':'{"success":true}'},calls))
            self.assertEqual(calls[0].get_header('Authorization'),'Bearer file-token-value')
        with self.assertRaises(ValueError):
            ddns.update_cloudflare(self.CF,'192.168.1.1',opener=opener_for({}))

class LauncherDdnsTest(DdnsBase):
    def server(self,players=None):
        settings=L.load_settings(p.DATA/'launcher.toml')
        console=types.SimpleNamespace(connected=True,close=lambda:None)
        srv=L.Server(settings,playfab=types.SimpleNamespace(),events=L.Events(),
                     console=console,wine='/bin/true',wineserver='/bin/true')
        srv.state='running';srv.players=players
        import time as _t;srv.last_refresh_ok=_t.monotonic()
        return srv
    def enable(self):
        self.configure(ddns=True,ddns_interval=1)
    def test_disabled_by_default_and_in_local_mode(self):
        self.configure()
        self.assertIsNone(self.server().ddns)
        p.configure('192.168.10.50','Owner','Srv','BASE',local=True,ddns=False)
        (p.DATA/'ddns.toml').write_text('[ddns]\nEnabled = true\n')
        settings=L.load_settings(p.DATA/'launcher.toml')
        self.assertIsNone(settings['ddns'])  # local mode never tracks
    def test_apply_at_start_rewrites_ini(self):
        self.enable()
        with patch.object(ddns,'fetch_public_ip',return_value='1.2.3.4'):
            srv=self.server();srv.apply_ddns_at_start()
        self.assertEqual(p.read_ini(p.SETTINGS,p.SECTION,'PublicIP'),'1.2.3.4')
        self.assertEqual(srv.game_id,'1.2.3.4:7777')
    def test_apply_at_start_fetch_failure_keeps_configured(self):
        self.enable()
        with patch.object(ddns,'fetch_public_ip',return_value=None):
            srv=self.server();srv.apply_ddns_at_start()
        self.assertEqual(p.read_ini(p.SETTINGS,p.SECTION,'PublicIP'),'8.8.8.8')
    def test_apply_at_start_uses_pending_when_fetch_fails(self):
        self.enable();ddns.write_pending('1.2.3.4')
        with patch.object(ddns,'fetch_public_ip',return_value=None):
            self.server().apply_ddns_at_start()
        self.assertEqual(p.read_ini(p.SETTINGS,p.SECTION,'PublicIP'),'1.2.3.4')
        self.assertIsNone(ddns.read_pending())
    def test_change_restarts_only_when_empty(self):
        self.enable()
        online=[{'playerGuid':'g','playerName':'Owner','inGame':True}]
        srv=self.server(players=online)
        srv._ddns_result='1.2.3.4';srv._ddns_thread=types.SimpleNamespace(is_alive=lambda:False)
        srv.check_ddns()  # detected, but a player is online: no restart
        self.assertEqual(srv.ddns_pending,'1.2.3.4')
        self.assertFalse(srv.stop.is_set())
        self.assertEqual(ddns.read_pending(),'1.2.3.4')
        srv.check_ddns()
        self.assertFalse(srv.stop.is_set())
        srv.players=[]  # player left
        srv.check_ddns()
        self.assertTrue(srv.stop.is_set())
        self.assertEqual(srv.restart_reason,'ddns')
        # ini is NOT rewritten while running (game rewrites it on shutdown)
        self.assertEqual(p.read_ini(p.SETTINGS,p.SECTION,'PublicIP'),'8.8.8.8')
    def test_unknown_players_postpone(self):
        self.enable()
        srv=self.server(players=None)
        srv._ddns_result='1.2.3.4';srv._ddns_thread=types.SimpleNamespace(is_alive=lambda:False)
        srv.check_ddns();srv.check_ddns()
        self.assertFalse(srv.stop.is_set())
    def test_ip_returning_cancels_pending(self):
        self.enable()
        srv=self.server(players=[{'playerGuid':'g','playerName':'Owner','inGame':True}])
        srv._ddns_result='1.2.3.4';srv._ddns_thread=types.SimpleNamespace(is_alive=lambda:False)
        srv.check_ddns()
        srv._ddns_result='8.8.8.8';srv._ddns_thread=types.SimpleNamespace(is_alive=lambda:False)
        srv.check_ddns()
        self.assertIsNone(srv.ddns_pending);self.assertIsNone(ddns.read_pending())
        srv.players=[];srv.check_ddns()
        self.assertFalse(srv.stop.is_set())
    def test_fetch_failure_keeps_running(self):
        self.enable()
        srv=self.server(players=[])
        srv._ddns_result=None;srv._ddns_thread=types.SimpleNamespace(is_alive=lambda:False)
        srv.check_ddns()
        self.assertIsNone(srv.ddns_pending);self.assertFalse(srv.stop.is_set())

class DoctorDdnsTest(DdnsBase):
    def doctor_output(self,fetch):
        out=io.StringIO()
        with patch('sys.stdout',out):
            p._doctor_ddns('public',fetch=lambda urls:fetch)
        return out.getvalue()
    def test_disabled(self):
        self.configure()
        self.assertIn('DDNS: disabled',self.doctor_output('1.2.3.4'))
    def test_match_and_differs(self):
        self.configure(ddns=True)
        self.assertIn('fetched 8.8.8.8 (match)',self.doctor_output('8.8.8.8'))
        text=self.doctor_output('1.2.3.4')
        self.assertIn('configured 8.8.8.8; fetched 1.2.3.4 (DIFFERS',text)
    def test_fetch_failure(self):
        self.configure(ddns=True)
        self.assertIn('could not be fetched',self.doctor_output(None))
    def test_token_never_printed(self):
        self.configure(ddns=True)
        with open(p.DATA/'ddns.toml','a') as f:
            f.write('\n[cloudflare]\nEnabled = true\nZoneId = "zone123456"\n'
                    'RecordId = "record123456"\nRecordName = "astro.example.com"\n'
                    'ApiToken = "secret-token-value"\n')
        text=self.doctor_output('8.8.8.8')
        self.assertIn('astro.example.com',text)
        self.assertNotIn('secret-token-value',text)

if __name__=='__main__':
    unittest.main()
