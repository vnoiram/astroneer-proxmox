import contextlib,io,os,sys,tempfile,unittest,socket,importlib,tarfile
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'local'))
import policy as p,local_steam as steam

class PolicyTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        os.environ['ASTRO_DATA']=self.tmp.name;importlib.reload(p);importlib.reload(steam)
        self.addCleanup(os.environ.pop,'ASTRO_DATA',None)
        p.directories(); self.save=p.SAVES/'BASE$2026.12.17-12.34.56.savegame';self.save.write_bytes(b'world')
    def cfg(self):p.configure('8.8.8.8','Owner','Test','BASE') # documentation test only; never register this IP
    def test_ip(self):
        for ip in ('192.168.1.2','10.0.0.1','100.64.0.2','127.0.0.1','203.0.113.1','224.1.1.1','240.0.0.1','::1','example.com','8.8'):
            with self.subTest(ip=ip):self.assertFalse(p.public_ipv4(ip))
        self.assertTrue(p.public_ipv4('8.8.8.8'))
    def test_lan_ipv4(self):
        for ip in ('192.168.1.2','10.0.0.1','172.16.0.2','172.31.255.254'):
            with self.subTest(ip=ip):self.assertTrue(p.lan_ipv4(ip))
        for ip in ('172.32.0.1','100.64.0.2','127.0.0.1','169.254.1.1','8.8.8.8','203.0.113.1','224.1.1.1','::1','example.com'):
            with self.subTest(ip=ip):self.assertFalse(p.lan_ipv4(ip))
    def test_local_configure_and_preflight(self):
        with self.assertRaises(ValueError):p.configure('192.168.10.50','Owner','Test','BASE')
        p.configure('192.168.10.50','Owner','Test','BASE',local=True)
        self.assertEqual(p.network_mode(),'local');self.assertEqual(p.preflight(False),'BASE')
        self.assertEqual(p.read_ini(p.SETTINGS,p.SECTION,'PublicIP'),'192.168.10.50')
        with self.assertRaises(ValueError):p.configure('8.8.8.8','Owner','Test','BASE',local=True)
        with self.assertRaises(ValueError):p.configure('100.64.0.2','Owner','Test','BASE',local=True)
        # Switching back to public mode rewrites the marker.
        p.configure('8.8.8.8','Owner','Test','BASE')
        self.assertEqual(p.network_mode(),'public');self.assertEqual(p.preflight(False),'BASE')
    def test_local_marker_mismatch_and_tamper(self):
        p.configure('192.168.10.50','Owner','Test','BASE',local=True)
        (p.DATA/'network-mode').write_text('public\n')
        with self.assertRaises(ValueError):p.preflight(False)
        (p.DATA/'network-mode').write_text('bogus\n')
        with self.assertRaises(ValueError):p.preflight(False)
    def test_local_backup_restore_roundtrip(self):
        p.configure('192.168.10.50','Owner','Test','BASE',local=True)
        p.backup('offline');archive=next((p.DATA/'backups').glob('*.tar.gz'))
        with tarfile.open(archive) as t:self.assertEqual(t.extractfile('network-mode').read().decode().strip(),'local')
        with tempfile.TemporaryDirectory() as dest:
            os.environ['ASTRO_DATA']=dest;importlib.reload(p)
            p.restore(archive);self.assertEqual(p.network_mode(),'local');self.assertEqual(p.preflight(False),'BASE')
    def test_marker_directory_and_hardlink_rejected(self):
        p.configure('192.168.10.50','Owner','Test','BASE',local=True)
        (p.DATA/'network-mode').unlink();(p.DATA/'network-mode').mkdir()
        with self.assertRaises(ValueError):p.network_mode()
        with self.assertRaises(ValueError):p.backup('offline')
        (p.DATA/'network-mode').rmdir();(p.DATA/'other').write_text('local\n')
        os.link(p.DATA/'other',p.DATA/'network-mode')
        with self.assertRaises(ValueError):p.network_mode()
    def test_backup_refuses_bogus_or_mismatched_marker(self):
        p.configure('192.168.10.50','Owner','Test','BASE',local=True)
        for content in ('bogus\n','public\n'):
            (p.DATA/'network-mode').write_text(content)
            with self.assertRaises(ValueError,msg=content):p.backup('offline')
        self.assertEqual(list((p.DATA/'backups').glob('*.tar.gz')),[])
    def test_ip_canonical_text_only(self):
        for ip in (b'\xc0\xa8\x0a2',3232238130,'192.168.010.50',' 192.168.10.50'):
            with self.subTest(ip=ip):self.assertFalse(p.lan_ipv4(ip))
        with self.assertRaises(ValueError):p.require_ip('8.8.8.8','bogus')
        for ip in ('172.15.0.1','172.32.0.1','100.127.0.1','169.254.0.1','127.0.0.1'):
            with self.subTest(ip=ip):self.assertFalse(p.lan_ipv4(ip))
    def test_missing_empty(self):
        self.save.write_bytes(b'')
        with self.assertRaises(ValueError):self.cfg()
    def test_existing_and_secrets(self):
        self.cfg(); pwd=p.read_ini(p.SETTINGS,p.SECTION,'ConsolePassword');guid=p.read_ini(p.SETTINGS,p.SECTION,'ServerGuid')
        self.cfg(); self.assertEqual(p.preflight(False),'BASE');self.assertEqual(p.read_ini(p.SETTINGS,p.SECTION,'ConsolePassword'),pwd);self.assertEqual(p.read_ini(p.SETTINGS,p.SECTION,'ServerGuid'),guid)
    def test_utf16_and_repeat(self):
        p.SETTINGS.write_text(f'[{p.SECTION}]\nPlayerProperties=one\nPlayerProperties=two\nOther=保持\n',encoding='utf-16')
        self.cfg();s=p.SETTINGS.read_text(encoding='utf-16');self.assertIn('PlayerProperties=one\nPlayerProperties=two',s);self.assertIn('Other=保持',s)
    def test_wrong_world(self):
        self.cfg();self.save.unlink();(p.SAVES/'OTHER$2026.12.17-12.34.56.savegame').write_bytes(b'other')
        with self.assertRaises(ValueError):p.preflight(False)
    def test_new_policy(self):
        self.save.unlink();p.configure('8.8.8.8','Owner','Test','BASE',True);p.preflight(False)
        self.save.write_bytes(b'new');p.preflight(False);self.assertEqual((p.DATA/'world-policy').read_text().strip(),'existing')
        self.save.unlink();self.assertRaises(ValueError,p.preflight,False)
    def test_config_tamper(self):
        self.cfg();p.update_ini(p.ENGINE,'SystemSettings',{'net.AllowEncryption':'False'})
        self.assertRaises(ValueError,p.preflight,False)
    def test_port_collision(self):
        self.cfg()
        with socket.socket(socket.AF_INET,socket.SOCK_DGRAM) as s:
            s.bind(('0.0.0.0',7777));self.assertRaises(OSError,p.preflight)
    def test_lock(self):
        with p.lock():
            with self.assertRaises(RuntimeError):
                with p.lock():pass
    def test_archive_and_retention(self):
        self.cfg();a=p.backup('confirmed-stop',1);p.backup('unverified',1);p.backup('unverified',1)
        self.assertTrue(a.exists());self.assertEqual(len(list(a.parent.glob('*-unverified.tar.gz'))),1)
        with tarfile.open(a) as t:self.assertEqual(t.extractfile('Saved/SaveGames/'+self.save.name).read(),b'world')
    def test_restore_roundtrip(self):
        self.cfg();p.backup('offline');archive=next((p.DATA/'backups').glob('*.tar.gz'));original=p.read_ini(p.SETTINGS,p.SECTION,'ServerGuid')
        with tempfile.TemporaryDirectory() as dest:
            os.environ['ASTRO_DATA']=dest;importlib.reload(p)
            p.restore(archive);self.assertEqual(p.preflight(False),'BASE');self.assertEqual(p.read_ini(p.SETTINGS,p.SECTION,'ServerGuid'),original)
            self.assertRaises(ValueError,p.restore,archive)
    def test_restore_rejects_path_escape(self):
        import io
        archive=p.DATA/'bad.tar.gz'
        with tarfile.open(archive,'w:gz') as t:
            m=tarfile.TarInfo('../escape');m.size=1;t.addfile(m,io.BytesIO(b'x'))
        with self.assertRaises(ValueError):p.restore(archive)
    def fake_steam(self,body):
        path=p.DATA/'fake-steam';path.write_text('#!'+sys.executable+'\n'+body);path.chmod(0o700);os.environ['STEAMCMD']=str(path);self.addCleanup(os.environ.pop,'STEAMCMD',None)
    def test_real_subprocess_error_then_success(self):
        self.cfg();self.fake_steam('print("Error! App \'728470\' state is 0x202 after update job.")')
        with self.assertRaises(RuntimeError):steam.update(p.GAME,min_free=0)
        self.assertTrue((p.DATA/'update.failed').exists());count=len(list((p.DATA/'backups').glob('*-pre-update.tar.gz')))
        (p.DATA/'fake-steam').write_text('#!'+sys.executable+'\nimport sys,pathlib\np=pathlib.Path(sys.argv[sys.argv.index("+force_install_dir")+1]);(p/"AstroServer.exe").write_bytes(b"exe");(p/"build.version").write_text("1.2.3\\n");print("Success! App \'728470\' already up to date.")\n')
        self.assertTrue(steam.update(p.GAME,min_free=0));self.assertEqual(count,len(list((p.DATA/'backups').glob('*-pre-update.tar.gz'))))
        self.assertTrue((p.DATA/'update.failed').exists()) # only upstream adapter clears after build-version verification
    def test_timeout_and_cancel(self):
        self.cfg();self.fake_steam('import time; time.sleep(60)')
        with self.assertRaises(TimeoutError):steam.update(p.GAME,timeout=.1,min_free=0)
        with self.assertRaises(RuntimeError):steam.update(p.GAME,min_free=0,cancel=lambda:True)
    def test_disk_full(self):
        self.cfg();self.assertRaises(RuntimeError,steam.update,p.GAME,min_free=10**18);self.assertTrue((p.DATA/'update.failed').exists())
    def test_outcomes(self):
        for x in ('fully installed','already up to date'):self.assertTrue(steam.succeeded(f"Success! App '728470' {x}.",0))
        self.assertFalse(steam.succeeded("Success! App '728470' fully installed.\nError! App '728470' state is 0x202",0));self.assertFalse(steam.succeeded('nothing',0))

    def test_real_steamcmd_colour_codes(self):
        # Lines as the real SteamCMD prints them (seen 2026-12-19): an ANSI reset before the text.
        self.assertTrue(steam.succeeded("\x1b[0m Update state (0x81) verifying update\n\x1b[0mSuccess! App '728470' fully installed.\n\x1b[0mUnloading Steam API...\x1b[0mOK\n",0))
        self.assertFalse(steam.succeeded("\x1b[0mERROR! Failed to install app '728470' (Missing configuration)\n",0))
    def test_missing_configuration_retried_once(self):
        self.cfg();count=p.DATA/'runs'
        self.fake_steam('import sys,pathlib\nc=pathlib.Path(%r);n=int(c.read_text()) if c.exists() else 0;c.write_text(str(n+1))\n'
            'p=pathlib.Path(sys.argv[sys.argv.index("+force_install_dir")+1])\n'
            'if n==0: print("\\x1b[0mERROR! Failed to install app \'728470\' (Missing configuration)");sys.exit(0)\n'
            '(p/"AstroServer.exe").write_bytes(b"exe");(p/"build.version").write_text("1.47.12.0 Shipping\\r\\n");print("\\x1b[0mSuccess! App \'728470\' fully installed.")\n'%str(count))
        self.assertTrue(steam.update(p.GAME,min_free=0));self.assertEqual(count.read_text(),'2')
    def test_missing_configuration_retried_only_once(self):
        self.cfg();count=p.DATA/'runs'
        self.fake_steam('import pathlib\nc=pathlib.Path(%r);c.write_text(str(int(c.read_text())+1 if c.exists() else 1))\nprint("ERROR! Failed to install app \'728470\' (Missing configuration)")\n'%str(count))
        with self.assertRaises(RuntimeError):steam.update(p.GAME,min_free=0)
        self.assertEqual(count.read_text(),'2');self.assertTrue((p.DATA/'update.failed').exists())
    def test_no_retry_after_timeout_or_cancel(self):
        self.cfg();count=p.DATA/'runs'
        self.fake_steam('import pathlib,time\nc=pathlib.Path(%r);c.write_text(str(int(c.read_text())+1 if c.exists() else 1))\nprint("ERROR! Failed to install app \'728470\' (Missing configuration)",flush=True);time.sleep(60)\n'%str(count))
        with self.assertRaises(TimeoutError):steam.update(p.GAME,timeout=1,min_free=0)
        self.assertEqual(count.read_text(),'1')
    def test_other_errors_not_retried(self):
        self.cfg();count=p.DATA/'runs'
        self.fake_steam('import pathlib\nc=pathlib.Path(%r);c.write_text(str(int(c.read_text())+1 if c.exists() else 1))\nprint("Error! App \'728470\' state is 0x202 after update job.")\n'%str(count))
        with self.assertRaises(RuntimeError):steam.update(p.GAME,min_free=0)
        self.assertEqual(count.read_text(),'1')
    def test_config_as_rewritten_by_the_game(self):
        # After its first start the real server (1.47.12.0) rewrote Engine.ini to
        # [Core.System] only and dropped ConsolePort: values equal to defaults.
        self.cfg()
        p.ENGINE.write_text('[Core.System]\nPaths=../../../Engine/Content\n')
        p.SETTINGS.write_text('\n'.join(l for l in p.SETTINGS.read_text().splitlines() if not l.startswith('ConsolePort='))+'\n')
        self.assertEqual(p.preflight(False),'BASE')
        for path,text in ((p.ENGINE,'[URL]\nPort=7778\n'),(p.ENGINE,'[URL]\nPort=\n'),(p.ENGINE,'[SystemSettings]\nnet.AllowEncryption=False\n'),(p.ENGINE,'[SystemSettings]\nnet.AllowEncryption=\n'),(p.SETTINGS,None)):
            with self.subTest(text=text):
                old=path.read_text()
                path.write_text(old+'\n'+text if text else old.replace('[/Script/Astro.AstroServerSettings]\n','[/Script/Astro.AstroServerSettings]\nConsolePort=1235\n'))
                with self.assertRaises(ValueError): p.preflight(False)
                path.write_text(old)
    def test_migrated_pc_data_checks(self):
        self.cfg()
        (p.SAVES/'SAVE_1.savegame').write_bytes(b'x')  # co-op name without $date
        with self.assertRaisesRegex(ValueError,'Unexpected save file name'): p.preflight(False)
        (p.SAVES/'SAVE_1.savegame').unlink()
        (p.SAVES/'base$2026.12.17-12.34.56.savegame').write_bytes(b'x')
        with self.assertRaisesRegex(ValueError,'differ only by case'): p.preflight(False)
        (p.SAVES/'base$2026.12.17-12.34.56.savegame').unlink()
        self.assertEqual(p.preflight(False),'BASE')
        self.assertTrue((p.SAVED/'Logs').is_dir())
    def test_doctor_output_has_no_passwords(self):
        self.cfg();out=io.StringIO()
        with contextlib.redirect_stdout(out): p.doctor()
        text=out.getvalue()
        self.assertIn('Settings keys (names only, password keys masked):',text)
        self.assertIn('OwnerGuid:',text)
        for key in ('ServerPassword','ConsolePassword'):
            self.assertNotIn(p.read_ini(p.SETTINGS,p.SECTION,key),text)

if __name__=='__main__':unittest.main()
