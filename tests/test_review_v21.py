"""v0.21 self-review regressions: DDNS/diagnostic hardening."""
import importlib, io, os, sys, tempfile, time, types, unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'local'),str(ROOT/'tests')]
import policy as p, ddns, astro_launcher as L

class Base(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        env=patch.dict(os.environ,{'ASTRO_DATA':self.tmp.name});env.start();self.addCleanup(env.stop)
        importlib.reload(p);importlib.reload(ddns);importlib.reload(L)
        self.addCleanup(importlib.reload,L);self.addCleanup(importlib.reload,ddns);self.addCleanup(importlib.reload,p)
        p.directories();(p.SAVES/'BASE$2026.12.17-12.34.56.savegame').write_bytes(b'world')
    def configure(self,**kw): p.configure('8.8.8.8','Owner','Srv','BASE',**kw)
    def server(self,players=None):
        settings=L.load_settings(p.DATA/'launcher.toml')
        srv=L.Server(settings,playfab=types.SimpleNamespace(),events=L.Events(),
                     console=types.SimpleNamespace(connected=True,close=lambda:None),
                     wine='/bin/true',wineserver='/bin/true')
        srv.state='running';srv.players=players;srv.last_refresh_ok=time.monotonic()
        return srv

class DdnsReviewTest(Base):
    def test_check_url_error_never_echoes_credentials(self):
        with self.assertRaises(ValueError) as ctx:
            ddns._check_url('https://user:SECRETTOKEN@example.com/ip')
        self.assertNotIn('SECRETTOKEN',str(ctx.exception))
    def test_invalid_ddns_configure_is_not_partially_applied(self):
        self.configure()
        with self.assertRaises(ValueError):
            p.configure('1.2.3.4','Other','Srv2','BASE',ddns_interval=0)
        self.assertEqual(p.read_ini(p.SETTINGS,p.SECTION,'PublicIP'),'8.8.8.8')
        self.assertEqual(p.read_ini(p.SETTINGS,p.SECTION,'OwnerName'),'Owner')
    def test_disabled_cloudflare_section_and_token_preserved(self):
        self.configure(ddns=True)
        with open(p.DATA/'ddns.toml','a') as f:
            f.write('\n[cloudflare]\nEnabled = false\nZoneId = "zone123456"\n'
                    'RecordId = "record123456"\nRecordName = "astro.example.com"\n'
                    'ApiToken = "secret-token-value"\n')
        cfg=ddns.load_config()
        self.assertFalse(cfg['cloudflare']['enabled'])
        self.configure(ddns_interval=5)
        cfg=ddns.load_config()
        self.assertEqual(cfg['cloudflare']['api_token'],'secret-token-value')
        self.assertFalse(cfg['cloudflare']['enabled'])
        with self.assertRaises(ValueError):
            ddns.update_cloudflare(cfg['cloudflare'],'1.2.3.4',opener=lambda *a,**k:None)
    def test_unknown_keys_refused(self):
        (p.DATA/'ddns.toml').write_text('[ddns]\nEnabld = true\n')
        with self.assertRaises(ValueError): ddns.load_config()
        (p.DATA/'ddns.toml').write_text('[other]\nEnabled = true\n')
        with self.assertRaises(ValueError): ddns.load_config()
    def test_insecure_ddns_permissions_flagged(self):
        self.configure(ddns=True);(p.DATA/'ddns.toml').chmod(0o644)
        self.assertTrue(ddns.load_config()['insecure_permissions'])
    def test_token_file_permissions_enforced(self):
        with tempfile.TemporaryDirectory() as tmp:
            token=Path(tmp)/'token';token.write_text('file-token-value\n');token.chmod(0o644)
            cf={'enabled':True,'zone_id':'zone123456','record_id':'record123456',
                'record_name':'astro.example.com','api_token':None,'api_token_file':str(token)}
            with self.assertRaises(ValueError) as ctx:
                ddns.update_cloudflare(cf,'1.2.3.4',opener=lambda *a,**k:None)
            self.assertNotIn('file-token-value',str(ctx.exception))
    def test_https_redirect_downgrade_refused(self):
        handler=ddns._HttpsRedirects()
        req=types.SimpleNamespace()
        self.assertIsNone(handler.redirect_request(req,None,302,'x',{},'http://example.com/ip'))
        self.assertIsNone(handler.redirect_request(req,None,302,'x',{},'https://u:p@example.com/ip'))
    def test_stale_empty_players_do_not_restart(self):
        self.configure(ddns=True,ddns_interval=1)
        srv=self.server(players=[]);srv.last_refresh_ok=time.monotonic()-3600
        srv._ddns_result='1.2.3.4';srv._ddns_thread=types.SimpleNamespace(is_alive=lambda:False)
        srv.check_ddns()
        self.assertEqual(srv.ddns_pending,'1.2.3.4');self.assertFalse(srv.stop.is_set())
        srv.last_refresh_ok=time.monotonic();srv.check_ddns()
        self.assertTrue(srv.stop.is_set())
    def test_hung_fetch_does_not_block_pending_restart(self):
        self.configure(ddns=True,ddns_interval=1)
        srv=self.server(players=[]);srv.ddns_pending='1.2.3.4'
        srv._ddns_thread=types.SimpleNamespace(is_alive=lambda:True)
        srv._ddns_thread_started=time.monotonic()-10000
        srv.check_ddns()
        self.assertTrue(srv.stop.is_set());self.assertEqual(srv.restart_reason,'ddns')

class DiagnosticsReviewTest(Base):
    def test_old_game_log_does_not_mask_silent_end(self):
        self.configure()
        log=p.SAVED/'Logs'/'old.log';log.parent.mkdir(parents=True,exist_ok=True)
        log.write_text('previous run\n');os.utime(log,(time.time()-86400,)*2)
        srv=self.server();srv.started_wall=time.time()
        self.assertFalse(srv.dump_game_file_log())
    def test_doctor_duplicate_keys_and_escapes(self):
        self.configure()
        text=p.SETTINGS.read_text()
        p.SETTINGS.write_text(text+'OwnerGuid=abc\nOwnerGuid=def\nEvil\x1b[31mKey=x\n')
        out=io.StringIO()
        with patch('sys.stdout',out): p.migration_diagnostics()
        self.assertNotIn('\x1b',out.getvalue())
        self.assertIn('duplicate',out.getvalue())
    def test_restore_refuses_stale_ddns_secret(self):
        (p.DATA/'ddns.toml').write_text('[ddns]\nEnabled = true\n')
        with self.assertRaises(ValueError) as ctx: p.restore('/nonexistent.tar.gz')
        self.assertIn('ddns.toml',str(ctx.exception))

if __name__=='__main__':
    unittest.main()
