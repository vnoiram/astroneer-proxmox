import os,sys,tempfile,unittest,subprocess,time,signal,shutil,importlib
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'local'))
import policy,local_steam,headless

class SteamCompatibility(unittest.TestCase):
    def test_cpu_frequency(self):
        from unittest.mock import patch
        with patch.dict(os.environ,{},clear=True):
            self.assertEqual(local_steam.steam_environment('processor : 0\n')['CPU_MHZ'],'1500.000')
            self.assertEqual(local_steam.steam_environment('cpu MHz : 0.000\n')['CPU_MHZ'],'1500.000')
            self.assertNotIn('CPU_MHZ',local_steam.steam_environment('cpu MHz : 2400.123\n'))
            os.environ['CPU_MHZ']='2100';self.assertEqual(local_steam.steam_environment('')['CPU_MHZ'],'2100')
    def test_steamcmd_actual_child_requires_dirs_and_copies_sdk(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ,{'ASTRO_DATA':tmp}):
            importlib.reload(policy);importlib.reload(local_steam)
            try:
                root=Path(tmp); policy.directories(); policy.configure('8.8.8.8','Test','Test','BASE',True)
                steam=root/'steamcmd';steam.mkdir();f=steam/'steamcmd.sh';f.write_text('#!'+sys.executable+'\n'+'''import sys,pathlib
p=pathlib.Path(sys.argv[sys.argv.index('+force_install_dir')+1])
assert (p/'steamapps').is_dir()
for b in (32,64):
    d=pathlib.Path(__file__).parent/f'linux{b}'; d.mkdir(exist_ok=True); (d/'steamclient.so').write_bytes(str(b).encode())
(p/'AstroServer.exe').write_bytes(b'exe'); (p/'build.version').write_text('1.2.3')
print("Success! App '728470' fully installed.")
''');f.chmod(0o700)
                with patch.dict(os.environ,{'STEAMCMD':str(f)}):self.assertTrue(local_steam.update(policy.GAME,min_free=0))
                for b in (32,64):self.assertEqual((root/f'home/.steam/sdk{b}/steamclient.so').read_bytes(),str(b).encode())
            finally:pass
        importlib.reload(policy);importlib.reload(local_steam)

@unittest.skipUnless(shutil.which('Xvfb') and shutil.which('xdpyinfo'),'real Xvfb/xdpyinfo not installed')
class RealHeadless(unittest.TestCase):
    def test_private_display(self):
        with headless.display() as (env,proc):
            self.assertEqual(subprocess.run(['xdpyinfo'],env=env,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode,0)
            with tempfile.NamedTemporaryFile() as auth:
                self.assertNotEqual(subprocess.run(['xdpyinfo'],env={**env,'XAUTHORITY':auth.name},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode,0)
        self.assertIsNotNone(proc.poll())
    def test_signal_forwarding_while_display_alive(self):
        with tempfile.TemporaryDirectory() as tmp:
            ready=Path(tmp)/'ready'; saved=Path(tmp)/'saved'
            code='''import os,signal,time,subprocess,sys,pathlib
ready,saved=map(pathlib.Path,sys.argv[1:])
def stop(*_):
    assert subprocess.run(['xdpyinfo'],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL).returncode==0
    saved.write_text('shutdown');sys.exit(0)
signal.signal(signal.SIGTERM,stop)
ready.write_text(os.environ['DISPLAY'])
while True:time.sleep(.05)
'''
            env={**os.environ,'PYTHONPATH':str(Path(headless.__file__).parent)}
            p=subprocess.Popen([sys.executable,'-c','import headless,sys;sys.exit(headless.run_launcher(sys.argv[1:]))',sys.executable,'-c',code,str(ready),str(saved)],env=env)
            try:
                until=time.monotonic()+10
                while not ready.exists() and p.poll() is None and time.monotonic()<until:time.sleep(.05)
                self.assertTrue(ready.exists());p.send_signal(signal.SIGTERM);self.assertEqual(p.wait(10),0);self.assertEqual(saved.read_text(),'shutdown')
            finally:
                if p.poll() is None:p.kill();p.wait()
    def test_missing_display_binary(self):
        with self.assertRaises(FileNotFoundError):
            with headless.display(executable='/nonexistent/Xvfb'):pass
