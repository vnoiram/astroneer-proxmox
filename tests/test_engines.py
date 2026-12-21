"""Docker/Podman branching in build-image.sh and export-oci.sh, and the GitHub workflow.
Engines are faked; no image is built and nothing leaves the machine."""
import json, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]
WORKFLOW=ROOT/'.github'/'workflows'/'build-oci.yml'
ID='a'*64
TOOLS=('sh','grep','dirname','basename','mktemp','rm','sha256sum','ln','chmod')

# One fake for docker, podman and skopeo; it logs its argv and acts on a few commands.
FAKE='''#!%s
import json,os,sys,pathlib
name=pathlib.Path(sys.argv[0]).name;a=sys.argv[1:];env=os.environ.get
with open(env("FAKE_LOG"),"a") as f:f.write(json.dumps([name]+a)+"\\n")
if a==["--version"]:print(env("FAKE_DOCKER_VERSION","Docker version 29.0.0") if name=="docker" else name+" version 1");sys.exit(0)
if name=="docker" and a[:1]==["version"]:sys.exit(int(env("FAKE_DAEMON_EXIT","0")))
if a[:2]==["image","inspect"]:
    if env("FAKE_MISSING")==name:sys.exit(1)
    meta=env("FAKE_META","amd64 10000:10000")
    print(meta+" "+env("FAKE_ID","%s") if "{{.Id}}" in a[3] else meta);sys.exit(0)
def write(target):
    p=pathlib.Path(target.removeprefix("oci-archive:").rsplit(":",1)[0]);p.write_bytes(b"fake oci archive");p.chmod(0o644)
if name=="skopeo":write(a[2]);sys.exit(int(env("FAKE_COPY_EXIT","0")))
if name=="podman" and a[:2]==["image","push"]:write(a[-1]);sys.exit(int(env("FAKE_COPY_EXIT","0")))
sys.exit(0)
'''%(sys.executable,ID)

class Engines(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.addCleanup(self.tmp.cleanup);self.root=Path(self.tmp.name)
        self.fakes=self.root/'fakes';self.fakes.mkdir();self.tools=self.root/'tools';self.tools.mkdir()
        for tool in TOOLS:(self.tools/tool).symlink_to(shutil.which(tool,path='/usr/bin:/bin'))
        self.log=self.root/'calls.log'
    def install(self,*names):
        for name in names:f=self.fakes/name;f.write_text(FAKE);f.chmod(0o700)
    def run_script(self,script,*args,**env):
        full={'PATH':f'{self.fakes}:{self.tools}','FAKE_LOG':str(self.log),'HOME':str(self.root),**env}
        return subprocess.run(['sh',str(ROOT/script),*args],cwd=self.root,env=full,capture_output=True,text=True,timeout=20)
    def export(self,name='out.tar',**env):
        return self.run_script('export-oci.sh',str(self.root/name),**env)
    def calls(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []
    def published(self,name='out.tar'):
        return (self.root/name).exists() or (self.root/(name+'.sha256')).exists()
    def assert_ok(self,r,name='out.tar'):
        self.assertEqual(r.returncode,0,r.stderr)
        out=self.root/name;self.assertEqual(out.stat().st_mode&0o777,0o600)
        c=subprocess.run(['sha256sum','-c',name+'.sha256'],cwd=self.root,capture_output=True,text=True);self.assertEqual(c.returncode,0,c.stderr)
        self.assertFalse(list(self.root.glob('.astro-oci.*')))
    def copy_call(self):
        return [c for c in self.calls() if c[0]=='skopeo' or c[:3]==['podman','image','push']]

    def test_docker_only_uses_skopeo_from_daemon(self):
        self.install('docker','skopeo');r=self.export();self.assert_ok(r);self.assertIn('(docker)',r.stdout)
        (c,)=self.copy_call();self.assertEqual(c[:3],['skopeo','copy','docker-daemon:local/astroneer-upstream:0.18']);self.assertTrue(c[3].endswith('/out.tar:0.18'))
    def test_podman_only_needs_no_skopeo(self):
        self.install('podman');r=self.export();self.assert_ok(r);self.assertIn('(podman)',r.stdout)
        self.assertIn(['podman','image','inspect','--format','{{.Architecture}} {{.Config.User}} {{.Id}}','localhost/local/astroneer-upstream:0.18'],self.calls())
        (c,)=self.copy_call();self.assertEqual(c[:6],['podman','image','push','--quiet','--format','oci']);self.assertEqual(c[6],ID);self.assertTrue(c[7].startswith('oci-archive:') and c[7].endswith('/out.tar:0.18'))
    def test_both_installed_daemon_decides(self):
        self.install('docker','podman','skopeo')
        self.assertIn('(docker)',self.export('a.tar').stdout)
        r=self.export('b.tar',FAKE_DAEMON_EXIT='1');self.assert_ok(r,'b.tar');self.assertIn('(podman)',r.stdout)
    def test_podman_docker_shim(self):
        self.install('docker','podman')
        r=self.export(FAKE_DOCKER_VERSION='podman version 5.4.0');self.assert_ok(r);self.assertIn('(podman)',r.stdout)
        r=self.export('x.tar',ASTRO_ENGINE='docker',FAKE_DOCKER_VERSION='podman version 5.4.0');self.assertNotEqual(r.returncode,0);self.assertIn('ASTRO_ENGINE=podman',r.stderr);self.assertFalse(self.published('x.tar'))
    def test_engine_override(self):
        self.install('docker','podman','skopeo')
        r=self.export(ASTRO_ENGINE='podman');self.assert_ok(r);self.assertIn('(podman)',r.stdout)
        for value in ('Podman','docker ','buildah','podman;id'):
            with self.subTest(value=value):
                r=self.export('y.tar',ASTRO_ENGINE=value);self.assertNotEqual(r.returncode,0);self.assertFalse(self.published('y.tar'))
    def test_forced_engine_missing(self):
        self.install('docker','skopeo');r=self.export(ASTRO_ENGINE='podman');self.assertNotEqual(r.returncode,0);self.assertIn('not installed',r.stderr);self.assertFalse(self.published())
    def test_no_engine(self):
        self.install('skopeo');r=self.export();self.assertNotEqual(r.returncode,0);self.assertIn('Neither Docker nor Podman',r.stderr);self.assertFalse(self.published());self.assertEqual(self.copy_call(),[])
    def test_docker_without_skopeo(self):
        self.install('docker');r=self.export();self.assertNotEqual(r.returncode,0);self.assertIn('skopeo',r.stderr);self.assertFalse(self.published())
    def test_image_checks_on_both_engines(self):
        self.install('docker','podman','skopeo')
        for engine in ('docker','podman'):
            for meta in ('arm64 10000:10000','amd64 0:0','amd64 ','amd64 10000:10000 extra'):
                with self.subTest(engine=engine,meta=meta):
                    r=self.export('z.tar',ASTRO_ENGINE=engine,FAKE_META=meta);self.assertNotEqual(r.returncode,0);self.assertFalse(self.published('z.tar'))
            with self.subTest(engine=engine,missing=True):
                r=self.export('z.tar',ASTRO_ENGINE=engine,FAKE_MISSING=engine);self.assertIn('build first',r.stderr);self.assertFalse(self.published('z.tar'))
        self.assertEqual(self.copy_call(),[])
    def test_podman_image_id_checked(self):
        self.install('podman')
        for bad in ('A'*64,'a'*63,'a'*65,'','../x','a'*32+' '+'a'*31):
            with self.subTest(bad=bad):r=self.export(FAKE_ID=bad);self.assertNotEqual(r.returncode,0);self.assertFalse(self.published())
        self.assertEqual(self.copy_call(),[])
    def test_copy_failure_publishes_nothing(self):
        for engines,engine in ((('docker','skopeo'),'docker'),(('podman',),'podman')):
            with self.subTest(engine=engine):
                for f in self.fakes.iterdir():f.unlink()
                self.install(*engines);r=self.export(FAKE_COPY_EXIT='1');self.assertNotEqual(r.returncode,0)
                self.assertFalse(self.published());self.assertFalse(list(self.root.glob('.astro-oci.*')))
    def test_existing_output_kept(self):
        self.install('podman');(self.root/'out.tar').write_text('old');r=self.export();self.assertNotEqual(r.returncode,0);self.assertEqual((self.root/'out.tar').read_text(),'old');self.assertEqual(self.copy_call(),[])

    def builds(self):
        return [c for c in self.calls() if c[1:2]==['build']]
    def test_build_podman_keeps_docker_format(self):
        self.install('podman');r=self.run_script('build-image.sh');self.assertEqual(r.returncode,0,r.stderr)
        (c,)=self.builds();self.assertEqual(c,['podman','build','--pull=always','--format','docker','--no-hosts','--platform','linux/amd64','--build-arg','BASE_IMAGE=docker.io/library/debian:trixie-slim','-t','local/astroneer-upstream:0.18','.'])
    def test_build_podman_qualifies_short_base_names(self):
        self.install('podman');sha='0123456789abcdef'*4
        for given,used in (('debian:trixie-slim@sha256:'+sha,'docker.io/library/debian:trixie-slim@sha256:'+sha),('quay.io/x/debian:13','quay.io/x/debian:13'),('docker.io/library/debian:trixie','docker.io/library/debian:trixie')):
            with self.subTest(given=given):
                self.log.unlink(missing_ok=True);r=self.run_script('build-image.sh',BASE_IMAGE=given);self.assertEqual(r.returncode,0,r.stderr)
                (c,)=self.builds();self.assertIn('BASE_IMAGE='+used,c)
    def test_build_docker_without_base_passes_none(self):
        self.install('docker');r=self.run_script('build-image.sh');self.assertEqual(r.returncode,0,r.stderr)
        (c,)=self.builds();self.assertFalse([a for a in c if a.startswith('BASE_IMAGE=')])
    def test_build_image_missing_after_build(self):
        self.install('docker');r=self.run_script('build-image.sh',FAKE_MISSING='docker');self.assertNotEqual(r.returncode,0);self.assertIn('--load',r.stderr)
    def test_build_docker_and_args(self):
        self.install('docker');sha='0123456789abcdef'*4
        r=self.run_script('build-image.sh',BASE_IMAGE='debian:trixie-slim@sha256:'+sha,WINE_VERSION='10.0.0.0~trixie-1',STEAMCMD_SHA256=sha);self.assertEqual(r.returncode,0,r.stderr)
        (c,)=self.builds();self.assertEqual(c,['docker','build','--pull','--platform','linux/amd64','--build-arg','BASE_IMAGE=debian:trixie-slim@sha256:'+sha,'--build-arg','WINE_VERSION=10.0.0.0~trixie-1','--build-arg','STEAMCMD_SHA256='+sha,'-t','local/astroneer-upstream:0.18','.'])
    def test_build_rejects_bad_values_before_building(self):
        self.install('docker','podman')
        for key,value in (('STEAMCMD_SHA256','abc'),('STEAMCMD_SHA256','g'*64),('BASE_IMAGE','debian trixie'),('BASE_IMAGE','debian:trixie\nslim'),('BASE_IMAGE','-debian'),('WINE_VERSION','10;id'),('ASTRO_ENGINE','nerdctl')):
            with self.subTest(key=key,value=value):r=self.run_script('build-image.sh',**{key:value});self.assertNotEqual(r.returncode,0)
        self.assertEqual(self.builds(),[])
    def test_build_checks_result(self):
        self.install('podman');r=self.run_script('build-image.sh',FAKE_META='amd64 0:0');self.assertNotEqual(r.returncode,0);self.assertIn('Unexpected',r.stderr)
    def test_build_refuses_arguments(self):
        self.install('docker');self.assertNotEqual(self.run_script('build-image.sh','--no-cache').returncode,0);self.assertEqual(self.builds(),[])

class Workflow(unittest.TestCase):
    def setUp(self):
        self.text=WORKFLOW.read_text()
        try:import yaml
        except ImportError:self.skipTest('PyYAML missing')
        self.doc=yaml.safe_load(self.text)
    def test_manual_only_least_permission(self):
        self.assertEqual(list(self.doc[True]),['workflow_dispatch'])
        self.assertEqual(self.doc['permissions'],{'contents':'read'})
        for job in self.doc['jobs'].values():self.assertNotIn('permissions',job)
    def test_actions_pinned_and_no_secrets(self):
        uses=[s['uses'] for job in self.doc['jobs'].values() for s in job['steps'] if 'uses' in s]
        self.assertTrue(uses)
        for u in uses:self.assertRegex(u,r'^actions/(checkout|upload-artifact)@[0-9a-f]{40}$')
        self.assertNotIn('secrets.',self.text);self.assertNotIn('GITHUB_TOKEN',self.text)
        self.assertNotRegex(self.text,r'(?i)docker login|podman login|skopeo login|\bpush\b.*(ghcr|docker\.io)')
    def test_inputs_never_expanded_inside_scripts(self):
        for job in self.doc['jobs'].values():
            for step in job['steps']:
                self.assertNotIn('${{',step.get('run',''),step.get('name'))
    def test_checkout_without_stored_credentials(self):
        (checkout,)=[s for job in self.doc['jobs'].values() for s in job['steps'] if s.get('uses','').startswith('actions/checkout@')]
        self.assertIs(checkout['with']['persist-credentials'],False)
    def test_uses_kit_scripts(self):
        runs='\n'.join(s.get('run','') for job in self.doc['jobs'].values() for s in job['steps'])
        self.assertIn('sh build-image.sh',runs);self.assertIn('sh export-oci.sh',runs);self.assertIn('sha256sum -c',runs)
        self.assertEqual(set(self.doc['on' if 'on' in self.doc else True]['workflow_dispatch']['inputs']['engine']['options']),{'docker','podman'})

if __name__=='__main__':unittest.main()
