import os,sys,unittest,subprocess,signal,tempfile,importlib,select,shutil
from pathlib import Path
base=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(base/'proxmox'),str(base/'local')]
import check,policy as p
from run import mounted_data
from unittest.mock import patch
CT='''arch: amd64
unprivileged: 1
cmode: console
ostype: unmanaged
entrypoint: /usr/bin/tini -- /usr/local/bin/astro-local run
lxc.init.uid: 10000
lxc.init.gid: 10000
lxc.init.cwd: /
lxc.signal.halt: SIGTERM
net0: name=eth0,bridge=vmbr0,firewall=1,host-managed=1,ip=192.168.10.10/24,gw=192.168.10.1
mp0: local-lvm:vm-150-disk-1,mp=/data,backup=1,size=32G
startup: order=3,down=300
'''
FW=(base/'proxmox/ct-firewall.example').read_text()
class PVE(unittest.TestCase):
    def test_mountinfo(self):
        self.assertTrue(mounted_data(Path('/data'),'23 1 0:12 / /data rw - ext4 /dev/foo rw'))
        self.assertFalse(mounted_data(Path('/data'),'23 1 0:12 / /data-old rw - ext4 /dev/foo rw'))
    def test_config(self):self.assertEqual(check.checks(CT,'[OPTIONS]\nenable: 1',FW),[])
    def test_reject_drift(self):
        for a,b in [('unprivileged: 1','unprivileged: 0'),('lxc.init.uid: 10000','lxc.init.uid: 0'),('host-managed=1','host-managed=0'),('backup=1','backup=0'),('local-lvm:vm-150-disk-1','/mnt/nas'),('down=300','down=60'),('firewall=1','firewall=0'),('SIGTERM','SIGKILL')]:
            with self.subTest(a=a):self.assertTrue(check.checks(CT.replace(a,b),'[OPTIONS]\nenable: 1',FW))
        self.assertTrue(check.checks(CT,'[OPTIONS]\nenable: 0',FW));self.assertTrue(check.checks(CT,'[OPTIONS]\nenable: 1',FW.replace('IN DROP','IN ACCEPT')))
    def test_live_config_fixture(self):
        outputs={('cat','/proc/1/status'):'Uid:\t10000\t10000\t10000\t10000\nGid:\t10000\t10000\t10000\t10000\nGroups:\t\n',('cat','/proc/1/cmdline'):'/usr/bin/tini\0--\0/usr/local/bin/astro-local\0run\0',('readlink','/proc/1/cwd'):'/\n',('cat','/proc/1/mountinfo'):'23 1 0:12 / /data rw - ext4 /dev/foo rw\n',('stat','-c','%u:%g %a','/data'):'10000:10000 700\n',('setpriv','--reuid=10000','--regid=10000','--clear-groups','test','-w','/data'):''}
        def invoke(*args):
            self.assertEqual(args[:4],('pct','exec','150','--'))
            return outputs[args[4:]]
        with patch.object(check,'call',side_effect=invoke):
            self.assertEqual(check.live_checks('150'),[])
            outputs[('cat','/proc/1/status')]=outputs[('cat','/proc/1/status')].replace('10000','0')
            self.assertEqual(len(check.live_checks('150')),2)
    def test_restore_invalid_then_retry(self):
        with tempfile.TemporaryDirectory() as src,tempfile.TemporaryDirectory() as dst,patch.dict(os.environ,{'ASTRO_DATA':src}):
            importlib.reload(p);p.directories();(p.SAVES/'BASE$2026.12.17-12.34.56.savegame').write_bytes(b'world');p.configure('8.8.8.8','Owner','Name','BASE');good=p.backup('good');p.update_ini(p.ENGINE,'URL',{'Port':9999});bad=p.backup('bad')
            with patch.dict(os.environ,{'ASTRO_DATA':dst}):
                importlib.reload(p)
                with self.assertRaises(ValueError):p.restore(bad)
                self.assertFalse(p.SETTINGS.exists());self.assertFalse((p.DATA/'launcher.toml').exists());self.assertFalse(list(p.SAVES.glob('*.savegame')))
                p.restore(good);self.assertEqual(p.preflight(False),'BASE')
        importlib.reload(p)
    @unittest.skipUnless(os.getuid()==0 and shutil.which('setpriv'),'root/setpriv needed for real UID test')
    def test_uid_and_signals(self):
        cmd=[sys.executable,str(base/'local/run.py')]
        result=subprocess.run(cmd+['maintenance'],capture_output=True,text=True);self.assertNotEqual(result.returncode,0);self.assertIn('UID/GID',result.stderr)
        for sig in (signal.SIGTERM,signal.SIGPWR,signal.SIGINT):
            with tempfile.TemporaryDirectory() as tmp:
                # root-owned 0700 mount analogue; app must wait safely rather than start.
                env={**os.environ,'ASTRO_DATA':tmp}
                child=subprocess.Popen(['setpriv','--reuid=10000','--regid=10000','--clear-groups']+cmd+['run'],env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True)
                try:
                    self.assertTrue(select.select([child.stdout],[],[],5)[0]);self.assertIn('Data volume not accessible',child.stdout.readline())
                    self.assertIn('Offline maintenance',child.stdout.readline());child.send_signal(sig);self.assertEqual(child.wait(5),0)
                finally:
                    if child.poll() is None:child.kill();child.wait()
                    child.stdout.close()
