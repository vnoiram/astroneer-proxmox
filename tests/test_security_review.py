"""Independent adversarial fixtures for the v0.9 pre-audit. No network/game access."""
import importlib, io, os, shutil, subprocess, sys, tarfile, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'local'),str(ROOT/'proxmox')]
import policy as p, local_steam as steam, check
from test_proxmox import CT,FW

class SecurityPolicy(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.env=patch.dict(os.environ,{'ASTRO_DATA':self.tmp.name});self.env.start()
        self.addCleanup(self.reset)
        importlib.reload(p);importlib.reload(steam)
        p.directories();self.save=p.SAVES/'BASE$2026.12.17-12.34.56.savegame'
        self.save.write_bytes(b'local synthetic save')
        p.configure('8.8.8.8','Owner','Test','BASE')
    def reset(self):
        self.env.stop();importlib.reload(p);importlib.reload(steam)
    def test_notifications_and_status_rejected(self):
        cfg=p.DATA/'launcher.toml';old=cfg.read_text()
        for text in ('[launcher.notifications]\nmethod="discord"\n[launcher.notifications.discord]\nwebhookURL="https://example.invalid/hook"\n','[launcher.notifications]\nmethod="ntfy"\n','[launcher.status]\nSendStatus=true\nEndpointURL="https://example.invalid/status"\n'):
            with self.subTest(text=text):
                cfg.write_text(old+'\n'+text)
                with self.assertRaises(ValueError):p.preflight(False)
        cfg.write_text(old+'\n[launcher.notifications]\nmethod=""\n[launcher.status]\nSendStatus=false\n');self.assertEqual(p.preflight(False),'BASE')
    def test_wrong_boolean_type(self):
        cfg=p.DATA/'launcher.toml';cfg.write_text(cfg.read_text().replace('CheckNetwork = false','CheckNetwork = 0'))
        with self.assertRaises(ValueError):p.preflight(False)
    def test_symlink_intermediate_directory(self):
        with tempfile.TemporaryDirectory() as outside:
            d=Path(outside)/'Astro';shutil.move(str(p.GAME/'Astro'),d);(p.GAME/'Astro').symlink_to(d,target_is_directory=True)
            with self.assertRaises(ValueError):p.preflight(False)
            with self.assertRaises(ValueError):p.backup()
    def test_config_symlink(self):
        target=p.DATA/'original.ini';p.SETTINGS.rename(target);p.SETTINGS.symlink_to(target)
        with self.assertRaises(ValueError):p.preflight(False)
    def test_lock_symlink_and_fifo(self):
        path=p.DATA/'server.lock';target=p.DATA/'target';target.write_text('do not touch');path.symlink_to(target)
        with self.assertRaises((ValueError,OSError)):
            with p.lock():pass
        self.assertEqual(target.read_text(),'do not touch');path.unlink();os.mkfifo(path)
        with self.assertRaises((ValueError,OSError)):
            with p.lock():pass
    def test_archive_permissions(self):
        old=os.umask(0o022)
        try: archive=p.backup()
        finally:os.umask(old)
        self.assertEqual(archive.stat().st_mode & 0o777,0o600)
    def test_failed_preflight_does_not_promote(self):
        (p.DATA/'world-policy').write_text('new\n');p.update_ini(p.ENGINE,'URL',{'Port':9999})
        with self.assertRaises(ValueError):p.preflight(False)
        self.assertEqual((p.DATA/'world-policy').read_text(),'new\n')
    def test_duplicate_normalized_archive_rejected(self):
        good=p.backup();bad=p.DATA/'duplicate.tar.gz'
        with tarfile.open(good) as source,tarfile.open(bad,'w:gz') as out:
            for m in source.getmembers():out.addfile(m,source.extractfile(m) if m.isfile() else None)
            m=tarfile.TarInfo('Saved//SaveGames/'+self.save.name);m.size=1;out.addfile(m,io.BytesIO(b'x'))
        with tempfile.TemporaryDirectory() as target,patch.dict(os.environ,{'ASTRO_DATA':target}):
            importlib.reload(p)
            try:
                with self.assertRaisesRegex(ValueError,'duplicate'):p.restore(bad)
                self.assertFalse(p.SETTINGS.exists())
            finally:pass
    def test_steam_destination_rejected_before_writes(self):
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'new'
            with self.assertRaises(ValueError):steam.update(path,min_free=0)
            self.assertFalse(path.exists())
    def test_lock_hardlink(self):
        target=p.DATA/'target';target.write_text('test');os.link(target,p.DATA/'server.lock')
        with self.assertRaises(ValueError):
            with p.lock():pass

class SecurityPVE(unittest.TestCase):
    def test_duplicate_options(self):
        self.assertTrue(check.checks(CT,'[OPTIONS]\nenable: 1\nenable: 0',FW))
        self.assertTrue(check.checks(CT,'[OPTIONS]\nenable: 1\nEnable: 0',FW))
        self.assertTrue(check.checks(CT,'[OPTIONS]\nenable: 1',FW.replace('policy_in: DROP','policy_in: DROP\npolicy_in: ACCEPT')))
    def test_duplicate_ct_network_property(self):
        with self.assertRaises(ValueError):check.checks(CT.replace('firewall=1','firewall=0,firewall=1'),'[OPTIONS]\nenable: 1',FW)

    def test_proxmox_raw_config_and_expected_environment(self):
        baseline=CT+'lxc.environment.runtime: LANG=C.UTF-8\nlxc.environment.runtime: HOME=/data/home\n'
        self.assertEqual(check.checks(baseline,'[OPTIONS]\nenable: 1',FW),[])
        for extra in ('lxc.init_cmd = /bad\n','lxc.hook.pre-start: /bad\n','hookscript: local:snippets/bad.sh\n','lxc.environment.hooks: PATH=/bad\n','lxc.environment.runtime: LD_PRELOAD=/bad\n','lxc.environment.runtime: LANG=C\n'):
            with self.subTest(extra=extra):self.assertTrue(check.checks(baseline+extra,'[OPTIONS]\nenable: 1',FW))

class ExportTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.fake=self.root/'skopeo';self.fake.write_text('#!'+sys.executable+'\nimport os,sys,pathlib\np=pathlib.Path(sys.argv[3].removeprefix("oci-archive:").rsplit(":",1)[0]);p.write_bytes(b"fake oci archive")\nsys.exit(int(os.environ.get("FAKE_SKOPEO_EXIT", "0")))\n');self.fake.chmod(0o700)
        # Hermetic: a host docker CLI with no daemon must not decide the result.
        docker=self.root/'docker';docker.write_text('#!/bin/sh\necho "amd64 10000:10000"\n');docker.chmod(0o700)
        self.env={**os.environ,'PATH':str(self.root)+':'+os.environ['PATH']}
    def call(self,out,code='0'):
        return subprocess.run(['sh',str(ROOT/'export-oci.sh'),str(out)],cwd=self.root,env={**self.env,'FAKE_SKOPEO_EXIT':code},capture_output=True,text=True,timeout=10)
    def test_export_failure_leaves_no_published_file(self):
        out=self.root/'partial.tar';self.assertNotEqual(self.call(out,'1').returncode,0)
        self.assertFalse(out.exists());self.assertFalse(Path(str(out)+'.sha256').exists());self.assertFalse(list(self.root.glob('.astro-oci.*')))
    def test_export_space_and_checksum(self):
        out=self.root/'name with spaces.tar';r=self.call(out);self.assertEqual(r.returncode,0,r.stderr)
        r=subprocess.run(['sha256sum','-c',out.name+'.sha256'],cwd=self.root,capture_output=True,text=True);self.assertEqual(r.returncode,0,r.stderr)
        self.assertEqual(out.stat().st_mode & 0o777,0o600)
    def test_existing_checksum_never_overwritten(self):
        out=self.root/'test.tar';sha=Path(str(out)+'.sha256');sha.write_text('old');self.assertNotEqual(self.call(out).returncode,0);self.assertEqual(sha.read_text(),'old');self.assertFalse(out.exists())
    def test_dangling_symlink_not_followed(self):
        out=self.root/'test.tar';dest=self.root/'outside';out.symlink_to(dest);self.assertNotEqual(self.call(out).returncode,0);self.assertFalse(dest.exists())
