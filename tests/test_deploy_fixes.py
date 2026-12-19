"""Regressions found by running the kit in Docker (stop path, RCON reads, build context, docs)."""
import socket,sys,threading,time,unittest,re
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'local'))
import policy as p, rcon_recv

class WhitespaceReply(unittest.TestCase):
    def test_leading_whitespace_is_not_a_reply(self):
        a,b=socket.socketpair();self.addCleanup(a.close);self.addCleanup(b.close)
        def send():
            b.sendall(b'\r\n');time.sleep(.8);b.sendall(b'{"saveGameName":"X"}\r\n')
        threading.Thread(target=send,daemon=True).start()
        self.assertEqual(rcon_recv.receive(a,timeout=3),b'{"saveGameName":"X"}')
    def test_whitespace_only_times_out(self):
        a,b=socket.socketpair();self.addCleanup(a.close);self.addCleanup(b.close)
        b.sendall(b'\0\r\n')
        with self.assertRaises(OSError):rcon_recv.receive(a,timeout=.5)

class BuildAndDocs(unittest.TestCase):
    def test_bytecode_never_enters_build_context(self):
        lines=(ROOT/'.dockerignore').read_text().splitlines()
        self.assertIn('**/__pycache__',lines);self.assertIn('**/*.pyc',lines)
    def test_readme_creates_every_data_level_as_10000(self):
        text=(ROOT/'README.md').read_text()
        made=set(re.findall(r'install -d -m 0700 -o 10000 -g 10000 ((?:data\S*\s*)+)',text))
        dirs={d for group in made for d in group.split()}
        for d in ('data','data/game','data/game/Astro','data/game/Astro/Saved','data/game/Astro/Saved/SaveGames'):
            self.assertIn(d,dirs)

class PortReleaseWait(unittest.TestCase):
    def free(self):
        with socket.socket() as s: s.bind(('127.0.0.1',0)); return s.getsockname()[1]
    def test_server_side_time_wait_is_not_busy(self):
        # The game closes the RCON connection first, so port 1234 sits in TIME_WAIT after a
        # stop; the real game listens again at once, so the check must not wait for it.
        srv=socket.socket();srv.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);srv.bind(('0.0.0.0',0));srv.listen(1)
        port=srv.getsockname()[1];cli=socket.create_connection(('127.0.0.1',port));conn,_=srv.accept()
        conn.close();time.sleep(.1);cli.close();srv.close()
        p._probe_ports(self.free(),port)
    def test_busy_port_is_waited_for(self):
        calls=[]
        def probe(g,c):
            calls.append(1)
            if len(calls)<3: raise OSError(98,'Address already in use')
        orig=p._probe_ports;p._probe_ports=probe
        try: p.check_ports(1,2,wait=10)
        finally: p._probe_ports=orig
        self.assertEqual(len(calls),3)
    def test_running_listener_still_refused(self):
        with socket.socket() as srv:
            srv.bind(('0.0.0.0',0));srv.listen(1)
            t=time.monotonic()
            with self.assertRaises(OSError):p.check_ports(self.free(),srv.getsockname()[1],wait=1.5)
            self.assertGreater(time.monotonic()-t,1)

class OwnLauncher(unittest.TestCase):
    """The launcher is the kit's own code; nothing upstream is vendored or patched in."""
    def test_no_vendored_or_patch_machinery(self):
        for name in ('vendor','patch_upstream.py','local/verify_vendor.py'): self.assertFalse((ROOT/name).exists(),name)
        docker=(ROOT/'Dockerfile').read_text()+(ROOT/'compose.yml').read_text()
        for word in ('vendor','UPSTREAM_SHA','pip install','venv','astrotux','requirements.txt'): self.assertNotIn(word,docker)
        self.assertIn('COPY local/ /opt/astro/launcher/',docker)
    def test_standard_library_only(self):
        import ast
        allowed=set(sys.stdlib_module_names)|{p.stem for p in (ROOT/'local').glob('*.py')}
        for f in (ROOT/'local').glob('*.py'):
            for n in ast.walk(ast.parse(f.read_text())):
                names=[a.name for a in n.names] if isinstance(n,ast.Import) else [n.module] if isinstance(n,ast.ImportFrom) and n.module else []
                for name in names: self.assertIn(name.split('.')[0],allowed,f.name)
    def test_credit_and_licence_stated(self):
        readme=(ROOT/'README.md').read_text()
        self.assertIn('AstroTuxLauncher',readme);self.assertIn('MIT',(ROOT/'LICENSE').read_text())

if __name__=='__main__':unittest.main()
