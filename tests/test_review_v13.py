"""v0.13 adversarial-review regressions. Each test names a confirmed v0.9 bug."""
import contextlib, re, importlib, io, os, shutil, socket, sys, tempfile, threading, time, unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'local'),str(ROOT/'proxmox'),str(ROOT)]
import policy as p, local_steam as steam, check
from rcon_recv import receive

class PolicyV13(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.env=patch.dict(os.environ,{'ASTRO_DATA':self.tmp.name});self.env.start();self.addCleanup(self.env.stop)
        importlib.reload(p);importlib.reload(steam)
        p.directories();p.configure('8.8.8.8','Owner','Srv','BASE',True)
        self.save=p.SAVES/'BASE$2026.12.17-12.34.56.savegame';self.save.write_bytes(b'world')
        self.assertEqual(p.preflight(False),'BASE')
    def tearDown(self): importlib.reload(p);importlib.reload(steam)

    def test_field_rejects_line_separators_controls_and_semicolon(self):
        for bad in ('a\u2028ConsolePassword=x','a\x1b[31m','a;b',' trailing','trailing '):
            with self.assertRaises(ValueError): p.field(bad)
        with self.assertRaises(ValueError): p.safe_save('.hidden')

    def test_doctor_marker_symlink_does_not_disclose_config(self):
        (p.DATA/'last-exit').symlink_to(p.SETTINGS)
        out=io.StringIO()
        with contextlib.redirect_stdout(out): p.doctor()
        self.assertNotIn('ConsolePassword',out.getvalue())
        self.assertIn('last-exit unrecognized',out.getvalue())

    def test_launcher_toml_structure_and_urls(self):
        cfg=p.DATA/'launcher.toml';orig=cfg.read_text()
        for text in ('launcher = 1\n','[other]\nx=1\n',
                     orig+'\n[launcher.notifications.discord]\nwebhookURL="https://example.invalid/h"\n',
                     orig+'\n[launcher.status]\nEndpointURL="https://example.invalid/s"\n',
                     orig.replace('WineBootTimeout = 120','WineBootTimeout = "x"'),
                     orig+'PlayfabAPIInterval = 0\n',
                     orig+'WrapperPath = 0\n'):
            cfg.write_text(text)
            with self.assertRaises(ValueError,msg=text): p.preflight(False,promote=False)
        cfg.write_text(orig);self.assertEqual(p.preflight(False,promote=False),'BASE')

    def test_weak_passwords_and_empty_guid_regenerated_by_configure(self):
        text=p.ini_text(p.SETTINGS)[0]
        import re
        text=re.sub(r'ServerGuid=.*','ServerGuid=',text)
        text=re.sub(r'(ServerPassword|ConsolePassword)=.*',r'\1=a',text)
        p.atomic(p.SETTINGS,text)
        with self.assertRaises(ValueError): p.preflight(False,promote=False)
        p.configure('8.8.8.8','Owner','Srv','BASE')
        self.assertTrue(p.read_ini(p.SETTINGS,p.SECTION,'ServerGuid'))
        self.assertGreaterEqual(len(p.read_ini(p.SETTINGS,p.SECTION,'ConsolePassword')),16)
        self.assertEqual(p.preflight(False,promote=False),'BASE')

    def test_duplicate_section_and_operator_key_rejected(self):
        orig=p.ini_text(p.SETTINGS)[0]
        p.atomic(p.SETTINGS,orig+'\n[/Script/Astro.AstroServerSettings]\nDenyUnlistedPlayers=True\n')
        with self.assertRaises(ValueError): p.preflight(False,promote=False)
        p.atomic(p.SETTINGS,orig.replace('MaximumPlayerCount=3','MaximumPlayerCount=3\n+MaximumPlayerCount=99'))
        with self.assertRaises(ValueError): p.preflight(False,promote=False)

    def test_fifo_world_policy_fails_instead_of_hanging(self):
        (p.DATA/'world-policy').unlink();os.mkfifo(p.DATA/'world-policy')
        with self.assertRaises((ValueError,OSError)): p.preflight(False,promote=False)

    def test_hardlink_backup_is_restorable(self):
        os.link(self.save,p.SAVES/'copy.bin')
        archive=p.backup('offline');self.assertTrue(archive.is_file())
        with tempfile.TemporaryDirectory() as dst,patch.dict(os.environ,{'ASTRO_DATA':dst}):
            importlib.reload(p);p.restore(archive)
            self.assertEqual(p.preflight(False),'BASE')

    def test_retention_never_eats_new_backup_or_raises(self):
        for i in range(7): (p.DATA/'backups'/f'29990101T00000{i}000000Z-offline.tar.gz').write_bytes(b'old')
        (p.DATA/'backups'/'0000-offline.tar.gz').mkdir()
        archive=p.backup('offline')
        self.assertTrue(archive.is_file())

    def test_restore_clears_stale_update_markers_keeps_maintenance(self):
        archive=p.backup('offline')
        with tempfile.TemporaryDirectory() as dst,patch.dict(os.environ,{'ASTRO_DATA':dst}):
            importlib.reload(p);p.directories()
            for name in ('update.failed','update.backed-up','maintenance'):
                (p.DATA/name).write_text('stale\n')
            p.restore(archive)
            self.assertFalse((p.DATA/'update.failed').exists())
            self.assertFalse((p.DATA/'update.backed-up').exists())
            self.assertTrue((p.DATA/'maintenance').exists())

    def test_configure_failure_is_not_partial(self):
        p.ENGINE.unlink();p.ENGINE.mkdir()
        with self.assertRaises(ValueError): p.configure('1.1.1.1','Other','Srv','BASE')
        self.assertEqual(p.read_ini(p.SETTINGS,p.SECTION,'PublicIP'),'8.8.8.8')
        self.assertEqual(p.read_ini(p.SETTINGS,p.SECTION,'OwnerName'),'Owner')

    def test_steam_outcome_anchoring(self):
        self.assertTrue(steam.succeeded("Success! App '728470' fully installed.\n",0))
        self.assertFalse(steam.succeeded("Failed: Success! App '728470' fully installed.\n",0))
        self.assertFalse(steam.succeeded("Success! App '728470' fully installed.\nFailed to install app '728470' (disk)\n",0))
        self.assertFalse(steam.succeeded("Error! App '728470' state is 0x202\nlog: Success! App '728470' fully installed.\n",0))

    def test_steamcmd_must_live_in_data_and_sdk_symlink_rejected(self):
        with patch.dict(os.environ,{'STEAMCMD':'/bin/true'}):
            with self.assertRaises(ValueError): steam.update(p.GAME,min_free=0)
        outside=Path(self.tmp.name)/'outside';outside.mkdir()
        sdk=p.DATA/'home/.steam/sdk64';sdk.parent.mkdir(parents=True,exist_ok=True);sdk.symlink_to(outside,target_is_directory=True)
        steam_dir=p.DATA/'steamcmd/linux64';steam_dir.mkdir(parents=True)
        (steam_dir/'steamclient.so').write_bytes(b'lib')
        with self.assertRaises(ValueError): steam.refresh_sdk(p.DATA/'steamcmd/steamcmd.sh')
        self.assertFalse((outside/'steamclient.so').exists())

class TransportV13(unittest.TestCase):
    def transfer(self,parts,delay=.05,**kw):
        a,b=socket.socketpair()
        def send():
            try:
                for item in parts:b.sendall(item);time.sleep(delay)
            except OSError:pass
            finally:b.close()
        t=threading.Thread(target=send);t.start()
        try:return receive(a,**kw)
        finally:a.close();t.join()
    def test_bracket_text_is_not_json(self):
        self.assertEqual(self.transfer([b'[Server] hello\n']),b'[Server] hello\n')
    def test_multiline_text_not_truncated(self):
        self.assertEqual(self.transfer([b'line1\n',b'line2\n'],delay=.1),b'line1\nline2\n')
    def test_json_with_trailing_terminator(self):
        self.assertEqual(self.transfer([b'{"a":1}\x00']),b'{"a":1}')

@unittest.skipUnless(shutil.which('Xvfb'),'Xvfb required')
class HeadlessV13(unittest.TestCase):
    def test_grandchild_killed_when_launcher_exits(self):
        import headless
        with tempfile.TemporaryDirectory() as tmp:
            pidfile=Path(tmp)/'pid'
            script=f"import subprocess,sys,time;g=subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']);open({str(pidfile)!r},'w').write(str(g.pid));time.sleep(.3)"
            code=headless.run_launcher([sys.executable,'-c',script],timeout=5)
            self.assertEqual(code,0)
            pid=int(pidfile.read_text());time.sleep(.2)
            # Killed but unreaped (no init reaper outside tini) counts as gone.
            try: state=Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[0]
            except OSError: state='gone'
            self.assertIn(state,('gone','Z'))

CT='''arch: amd64
unprivileged: 1
cmode: console
ostype: unmanaged
entrypoint: /usr/bin/tini -- /usr/local/bin/astro-local run
lxc.init.uid: 10000
lxc.init.gid: 10000
lxc.init.cwd: /
lxc.signal.halt: SIGTERM
rootfs: local-lvm:vm-150-disk-0,mp=/,size=12G
cores: 4
memory: 6144
swap: 1024
net0: name=eth0,bridge=vmbr0,firewall=1,host-managed=1,ip=192.168.10.13/24,gw=192.168.10.1
mp0: local-lvm:vm-150-disk-1,mp=/data,backup=1,size=32G
startup: order=3,down=300
'''
FW=(ROOT/'proxmox/ct-firewall.example').read_text()
CLUSTER='[OPTIONS]\nenable: 1'
class ProxmoxV13(unittest.TestCase):
    def test_baseline_with_ctid(self):
        self.assertEqual(check.checks(CT,CLUSTER,FW,ctid=150),[])
    def test_bypasses_rejected(self):
        cases=[
            (CT.replace('ip=192.168.10.13/24','ip=192.168.10.13/24,ip6=auto'),CLUSTER,FW),
            (CT.replace('bridge=vmbr0','bridge=vmbr0,tag=100,trunks=1-4094'),CLUSTER,FW),
            (CT+'onboot: 1\n',CLUSTER,FW),
            (CT.replace('vm-150-disk-1','vm-100-disk-1'),CLUSTER,FW),
            (CT.replace('size=32G','size=1G'),CLUSTER,FW),
            (CT.replace('local-lvm:vm-150-disk-0','/etc'),CLUSTER,FW),
            (CT+'lxc.hook.pre-start = /evil.sh\n',CLUSTER,FW),
            (CT+'features: nesting\n',CLUSTER,FW),
            (CT+'env: LANG=C.UTF-8 LD_PRELOAD=/data/evil.so\n',CLUSTER,FW),
            (CT,CLUSTER+'\n\n[RULES]\nIN ACCEPT -p tcp -dport 1234',FW),
            (CT,CLUSTER,FW.replace('policy_out: ACCEPT','policy_out: ACCEPT\nradv: 1')),
            (CT,CLUSTER,FW+'\n[IPSET x]\n1.2.3.4\n'),
        ]
        for ct,cluster,fw in cases:
            with self.subTest(ct=ct[-60:],cluster=cluster[-40:],fw=fw[-40:]):
                try: errors=check.checks(ct,cluster,fw,ctid=150)
                except ValueError: errors=['rejected']
                self.assertTrue(errors)


class SelfReviewV13Test(unittest.TestCase):
    def test_proxmox_real_pct_spellings(self):
        import importlib.util
        spec=importlib.util.spec_from_file_location('pve_check',ROOT/'proxmox/check.py')
        mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod)
        self.assertTrue(mod.owned_volume('local-lvm:vm-150-disk-0',150))
        self.assertTrue(mod.owned_volume('local-zfs:subvol-150-disk-1',150))
        self.assertTrue(mod.owned_volume('local:150/vm-150-disk-1.raw',150))
        self.assertFalse(mod.owned_volume('local-lvm:vm-151-disk-0',150))
        self.assertFalse(mod.owned_volume('local:151/vm-150-disk-1.raw',150))
        self.assertEqual(mod.size_gib('12288M'),12)
        self.assertEqual(mod.size_gib('32G'),32)
        self.assertEqual(mod.size_gib(''),0)
    def test_scan_urls_ignores_curl_timeout(self):
        # CurlTimeout contains 'url' but is not an outbound endpoint key.
        self.assertIsNone(re.search(r'webhook|endpoint|(^|_)url($|_)|URL$','CurlTimeout'))
        self.assertIsNotNone(re.search(r'webhook|endpoint|(^|_)url($|_)|URL$','webhook_url'))

if __name__=='__main__': unittest.main()
