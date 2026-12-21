#!/usr/bin/env python3
"""Small offline preflight. NOT Bandit/ShellCheck/Hadolint/Trivy/Gitleaks or a CVE scan."""
import ast, json, re, subprocess, sys
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
results=[]

def check(name, ok, detail=''):
    results.append((name,'PASS' if ok else 'FAIL',detail));print(f'{results[-1][1]:4} {name}: {detail}')

def call_name(node):
    if isinstance(node,ast.Name):return node.id
    if isinstance(node,ast.Attribute):return call_name(node.value)+'.'+node.attr
    return ''

class UniqueLoaderMixin:
    @staticmethod
    def construct(loader,node,deep=False):
        result={}
        for key,val in node.value:
            k=loader.construct_object(key,deep=deep)
            if k in result:raise ValueError('Duplicate YAML key')
            result[k]=loader.construct_object(val,deep=deep)
        return result

def main():
    sources=[*sorted((ROOT/'local').glob('*.py')),*sorted((ROOT/'proxmox').glob('*.py')),*sorted((ROOT/'audit').glob('*.py'))]
    problems=[];calls=[];binds=[]
    for file in sources:
        tree=ast.parse(file.read_text(),filename=str(file))
        for n in ast.walk(tree):
            loc=f'{file.relative_to(ROOT)}:{getattr(n,"lineno",0)}'
            if isinstance(n,ast.Assert):problems.append((loc,'assert in production'))
            if not isinstance(n,ast.Call):continue
            name=call_name(n.func);kw={k.arg:k.value for k in n.keywords}
            if 'shell' in kw and not (isinstance(kw['shell'],ast.Constant) and kw['shell'].value is False):problems.append((loc,'shell not literal False'))
            if 'verify' in kw and not (isinstance(kw['verify'],ast.Constant) and kw['verify'].value is True):problems.append((loc,'verify not literal True'))
            if name.startswith('subprocess.') and any(k.arg is None for k in n.keywords):problems.append((loc,'subprocess **kwargs'))
            if name.split('.')[-1] in ('eval','exec') or name in ('os.system','os.popen','pickle.loads','pickle.load','ssl._create_unverified_context'):problems.append((loc,name))
            if name=='yaml.load' and call_name(kw.get('Loader')) not in ('Loader','yaml.SafeLoader','SafeLoader'):problems.append((loc,'yaml.load without SafeLoader'))
            if name in ('yaml.Loader','yaml.UnsafeLoader','yaml.FullLoader'):problems.append((loc,'unsafe yaml loader class'))
            if name.endswith('.extractall') and not (isinstance(kw.get('filter'),ast.Constant) and kw['filter'].value=='data'):problems.append((loc,'extractall without data filter'))
            if name.startswith('subprocess.'):calls.append((loc,name))
            if name.endswith('.bind'):binds.append(loc)
    check('Python selected AST patterns',not problems,str(problems or 'no selected prohibited patterns in '+str(len(sources))+' files'))
    print('REVIEW subprocess call sites (not blanket-safe):',json.dumps(calls))
    print('REVIEW socket bind sites:',json.dumps(binds))
    docker='\n'.join(line for line in (ROOT/'Dockerfile').read_text().splitlines() if not line.lstrip().startswith('#'))
    # Match complete RUN instructions by joining Docker continuations explicitly.
    instructions=[];pending=''
    for line in docker.splitlines():
        pending+=line
        if pending.endswith('\\'):pending=pending[:-1]+' ';continue
        instructions.append(pending);pending=''
    runs=[s[4:] for s in instructions if s.startswith('RUN ')]
    checks=[subprocess.run(['/bin/bash','-n'],input=s,text=True,capture_output=True) for s in runs]
    check('Docker RUN Bash syntax',bool(checks) and all(r.returncode==0 for r in checks),f'{len(checks)} instructions')
    check('Build pipefail and final USER','SHELL ["/bin/bash", "-o", "pipefail", "-c"]' in docker and re.findall(r'^USER (.+)$',docker,re.M)==['10000:10000'])
    check('Docker no insecure fetch flags',not re.search(r'--(?:insecure|allow-unauthenticated|no-check-certificate|trusted=yes|trusted-host)\b|curl\s+(?:-\w*k\w*|--insecure)\b|sslVerify\s*=\s*false|Verify-Peer\s*=\s*false|GIT_SSL_NO_VERIFY',docker))
    check('Shell syntax',all(subprocess.run(['/bin/sh','-n',str(f)],capture_output=True).returncode==0 for f in ROOT.glob('*.sh')))
    try:
        import yaml
        yaml.SafeLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,UniqueLoaderMixin.construct)
        document=yaml.safe_load((ROOT/'compose.yml').read_text())
        services=document.get('services') or {}
        service=services.get('astroneer') or {}
        allowed={'image','build','platform','pull_policy','read_only','tmpfs','restart','stdin_open','tty','stop_grace_period','cpus','mem_limit','memswap_limit','pids_limit','user','cap_drop','security_opt','ports','volumes','logging','environment'}
        override=any((ROOT/name).exists() for name in ('docker-compose.override.yml','docker-compose.override.yaml','compose.override.yml','compose.override.yaml'))
        check('Compose restricted configuration',set(services)=={'astroneer'} and set(service.get('environment') or {})<={'TZ'} and not override and not ({'include','extends'}&set(document)) and set(service)<=allowed and set((service.get('build') or {}))<={'context','args'} and service.get('ports')==['7777:7777/udp'] and service.get('cap_drop')==['ALL'] and service.get('security_opt')==['no-new-privileges:true'] and service.get('volumes')==['./data:/data'] and service.get('user')=='10000:10000' and service.get('pull_policy')=='never' and service.get('read_only') is True)
    except ImportError:check('Compose YAML',False,'PyYAML missing: use official Docker Compose config instead')
    workflow=ROOT/'.github'/'workflows'/'build-oci.yml'
    try:
        import yaml
        text=workflow.read_text();flow=yaml.safe_load(text);jobs=flow.get('jobs') or {}
        steps=[s for job in jobs.values() for s in job.get('steps') or []]
        uses=[s['uses'] for s in steps if 'uses' in s]
        check('GitHub workflow restricted',list(flow.get(True) or flow.get('on') or {})==['workflow_dispatch'] and flow.get('permissions')=={'contents':'read'} and not any('permissions' in job for job in jobs.values()) and bool(uses) and all(re.fullmatch(r'actions/(?:checkout|upload-artifact)@[0-9a-f]{40}',u) for u in uses) and 'secrets.' not in text and not any('${{' in s.get('run','') for s in steps),f'{len(steps)} steps, {len(uses)} pinned actions')
    except ImportError:check('GitHub workflow',False,'PyYAML missing')
    # Deliberately narrow patterns; not a replacement for Gitleaks entropy/rule database.
    pats=[r'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----',r'\b(?:ghp_|github_pat_|AKIA|ASIA)[A-Za-z0-9_]{16,}\b',r'https://(?:discord(?:app)?\.com)/api/webhooks/\d+/[\w-]+']
    secret_hits=[]
    for f in [*sources,ROOT/'Dockerfile',ROOT/'compose.yml',*ROOT.glob('*.sh'),*ROOT.glob('.github/workflows/*.yml'),*ROOT.glob('*.md')]:
        if any(re.search(p,f.read_text()) for p in pats):secret_hits.append(str(f.relative_to(ROOT)))
    check('Narrow secret-pattern sweep',not secret_hits,str(secret_hits or 'no matches (not comprehensive)'))
    ignore=[line.strip() for line in (ROOT/'.dockerignore').read_text().splitlines() if line.strip() and not line.lstrip().startswith('#')]
    expected=['*','!Dockerfile','!local/','!local/*.py','**/__pycache__','**/*.pyc']
    check('Data excluded from build context',ignore==expected,'exact allowlist' if ignore==expected else 'unexpected .dockerignore: '+str(ignore))
    print('NOT_RUN: real image/CVE/SBOM, full secrets rules, Docker/Podman/PVE official checks, GitHub Actions run (actionlint/zizmor)')
    return 1 if any(status!='PASS' for _,status,_ in results) else 0

if __name__=='__main__':sys.exit(main())
