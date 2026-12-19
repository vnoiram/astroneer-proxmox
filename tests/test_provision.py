"""Provisioning a fresh data volume from files placed by the operator (for example with
`pct push` on Proxmox): `astro-local import FOLDER`, then configure."""
import importlib, io, contextlib, os, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/'local'),str(ROOT/'tests')]
import policy as p

INI=('[/Script/Astro.AstroServerSettings]\r\nPublicIP=203.0.113.9\r\nServerName=Old\r\n'
     'ActiveSaveFileDescriptiveName=MYBASE\r\nServerGuid=0123456789abcdef0123456789abcdef\r\n'
     'ServerPassword=short\r\nPlayerProperties=(PlayerFirstJoinName="Alice",PlayerCategory=Admin,PlayerGuid="",PlayerRecentJoinName="Alice")\r\n')

class Import(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup)
        self.data=Path(self.tmp.name)/'data';self.src=Path(self.tmp.name)/'import'
        self.data.mkdir();self.src.mkdir()
        env=patch.dict(os.environ,{'ASTRO_DATA':str(self.data)});env.start();self.addCleanup(env.stop)
        importlib.reload(p);self.addCleanup(importlib.reload,p)
    def put(self,rel,data):
        f=self.src/rel;f.parent.mkdir(parents=True,exist_ok=True)
        f.write_bytes(data if isinstance(data,bytes) else data.encode());return f
    def run_import(self):
        out=io.StringIO()
        with contextlib.redirect_stdout(out): name=p.import_world(self.src)
        return name,out.getvalue()

    def test_flat_folder_then_configure_keeps_identity(self):
        self.put('MYBASE$2026.12.01-10.00.00.savegame',b'old');self.put('MYBASE$2026.12.18-22.00.00.savegame',b'new')
        self.put('OTHER$2025.01.01-00.00.00.savegame',b'other');self.put('AstroServerSettings.ini',INI)
        name,out=self.run_import()
        self.assertEqual(name,'MYBASE');self.assertIn('--save MYBASE',out)
        for f in p.SAVES.iterdir(): self.assertEqual(f.stat().st_mode&0o777,0o600)
        self.assertEqual(len(list(p.SAVES.glob('*.savegame'))),3)
        self.assertEqual(p.read_ini(p.SETTINGS,p.SECTION,'ServerGuid'),'0123456789abcdef0123456789abcdef')
        p.configure('8.8.8.8','Owner','ASTRONEER-3',name)
        self.assertEqual(p.read_ini(p.SETTINGS,p.SECTION,'ServerGuid'),'0123456789abcdef0123456789abcdef')
        self.assertIn('Alice',p.ini_text(p.SETTINGS)[0]);self.assertEqual(len(p.read_ini(p.SETTINGS,p.SECTION,'ServerPassword')),48)
        self.assertEqual(p.preflight(False),'MYBASE')
        self.assertFalse(list(p.SAVES.glob('.astro-import-*')))

    def test_windows_folder_layout_without_settings(self):
        self.put('Astro/Saved/SaveGames/SAVE_1$2026.12.17-12.34.56.savegame',b'w')
        self.put('Astro/Saved/Logs/Astro.log','log')
        name,out=self.run_import()
        self.assertEqual(name,'SAVE_1');self.assertIn('none',out);self.assertFalse(p.SETTINGS.exists())

    def test_ini_naming_a_missing_world_falls_back_to_newest(self):
        self.put('A$2026.01.01-00.00.00.savegame',b'a');self.put('B$2026.06.01-00.00.00.savegame',b'b')
        self.put('AstroServerSettings.ini',INI)
        self.assertEqual(self.run_import()[0],'B')

    def test_refuses_existing_world_and_keeps_it(self):
        p.directories();keep=p.SAVES/'KEEP$2026.01.01-00.00.00.savegame';keep.write_bytes(b'keep')
        self.put('NEW$2026.12.01-00.00.00.savegame',b'new')
        with self.assertRaises(ValueError): self.run_import()
        self.assertEqual([f.name for f in p.SAVES.iterdir()],[keep.name])

    def test_refuses_bad_input(self):
        with self.subTest('empty'):
            with self.assertRaises(ValueError): self.run_import()
        self.put('X$2026.01.01-00.00.00.savegame',b'x')
        with self.subTest('odd name'):
            bad=self.put('renamed.savegame',b'x')
            with self.assertRaises(ValueError): self.run_import()
            bad.unlink()
        with self.subTest('two settings files'):
            a=self.put('a/AstroServerSettings.ini',INI);b=self.put('b/AstroServerSettings.ini',INI)
            with self.assertRaises(ValueError): self.run_import()
            a.unlink();b.unlink()
        with self.subTest('binary settings file'):
            bad=self.put('AstroServerSettings.ini',b'\x00\x01\x02')
            with self.assertRaises(ValueError): self.run_import()
            bad.unlink()
        with self.subTest('folder is a link'):
            link=Path(self.tmp.name)/'link';link.symlink_to(self.src)
            with self.assertRaises(ValueError): p.import_world(link)
        self.assertFalse(p.SAVES.exists() and list(p.SAVES.glob('*')))

    def test_failed_copy_leaves_volume_empty(self):
        self.put('A$2026.01.01-00.00.00.savegame',b'a');self.put('B$2026.01.02-00.00.00.savegame',b'b');self.put('AstroServerSettings.ini',INI)
        orig=p._copy_in;calls=[]
        def flaky(src,dest):
            calls.append(dest)
            if len(calls)==3: raise OSError(28,'No space left on device')
            orig(src,dest)
        with patch.object(p,'_copy_in',flaky):
            with self.assertRaises(OSError): self.run_import()
        self.assertFalse(p.SETTINGS.exists());self.assertFalse(list(p.SAVES.iterdir()))
        self.assertEqual(self.run_import()[0],'B')  # and a second try works
    def test_duplicate_section_refused_before_copying(self):
        self.put('A$2026.01.01-00.00.00.savegame',b'a');self.put('AstroServerSettings.ini',INI+INI)
        with self.assertRaises(ValueError): self.run_import()
        self.assertFalse(p.SETTINGS.exists())
    def test_links_inside_the_folder_are_not_followed(self):
        outside=Path(self.tmp.name)/'secret';outside.mkdir()
        (outside/'S$2026.01.01-00.00.00.savegame').write_bytes(b'secret')
        (self.src/'sub').symlink_to(outside);(self.src/'L$2026.01.01-00.00.00.savegame').symlink_to(outside/'S$2026.01.01-00.00.00.savegame')
        self.put('REAL$2026.02.02-00.00.00.savegame',b'real')
        self.assertEqual(self.run_import()[0],'REAL')
        self.assertEqual([f.name for f in p.SAVES.glob('*.savegame')],['REAL$2026.02.02-00.00.00.savegame'])

if __name__=='__main__': unittest.main()
