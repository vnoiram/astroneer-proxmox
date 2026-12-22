#!/usr/bin/env python3
"""Opt-in, local audit runner. Never installs tools or builds/starts CTs; PVE firewall compile may refresh compiled firewall state."""
import argparse
import datetime
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('mode', choices=['source','image','pve'])
    ap.add_argument('--project', type=Path, default=Path.cwd())
    ap.add_argument('--out', type=Path, required=True, help='new private output directory')
    ap.add_argument('--image', default='local/astroneer-upstream:0.21')
    ap.add_argument('--ctid', type=int)
    ap.add_argument('--backend', choices=['iptables','nftables'])
    ap.add_argument('--live', action='store_true', help='read live CT data; requires existing running CT')
    a = ap.parse_args()
    project = a.project.resolve()
    if not (project/'Dockerfile').is_file(): ap.error('point --project to extracted project')
    if a.mode=='pve' and (a.ctid is None or not 100 <= a.ctid <= 999999999 or not a.backend):
        ap.error('pve requires --ctid and actual --backend')
    if a.mode=='pve' and not a.live: ap.error('pve full audit requires --live (running CT); static only: run proxmox/check.py directly')
    if a.mode=='image' and not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_./:@-]*',a.image): ap.error('invalid image reference')
    if a.mode=='source' and any((project/name).exists() for name in ('docker-compose.override.yml','docker-compose.override.yaml','compose.override.yml','compose.override.yaml')):
        raise SystemExit('Compose override file present; audit the effective configuration manually first')
    os.umask(0o077)
    out = a.out.resolve(); out.mkdir(mode=0o700, parents=True, exist_ok=False)
    rows=[]
    def note(name,status,detail):
        rows.append({'check':name,'status':status,'detail':detail});print(f'{status:12} {name}',flush=True)
    def run(name,args,cwd=None,timeout=600,env=None):
        log=out/(name+'.log')
        if not shutil.which(args[0]):
            log.write_text('Missing executable: '+args[0]+'\n');note(name,'NOT_RUN','missing executable');return False
        try:
            with log.open('w') as f:
                f.write('Command: '+repr(args)+'\n');f.flush()
                r=subprocess.run(args,cwd=cwd,env=env,stdout=f,stderr=subprocess.STDOUT,timeout=timeout,check=False)
            note(name,'PASS' if r.returncode==0 else 'NONZERO',f'exit={r.returncode}; see {log.name}');return r.returncode==0
        except (OSError,subprocess.TimeoutExpired) as e:
            note(name,'ERROR',type(e).__name__);return False
    def version(tool,args): run('version-'+tool,[tool,*args],timeout=30)
    if a.mode=='source':
        for t in ('bandit','shellcheck','hadolint','trivy','gitleaks','docker'): version(t,['--version'] if t!='gitleaks' else ['version'])
        run('version-compose',['docker','compose','version'])
        # Restrict source scans to the code/build inputs, not data, .env, saves or logs.
        with tempfile.TemporaryDirectory(prefix='astro-audit-') as temp:
            stage=Path(temp)
            names=['Dockerfile','compose.yml','export-oci.sh','build-image.sh','.github','.dockerignore','.gitleaks.toml','.trivyignore.yaml','local','proxmox','tests','audit']
            for name in names:
                src=project/name
                if not src.exists(): continue
                if src.is_symlink() or (src.is_dir() and any(p.is_symlink() for p in src.rglob('*'))):
                    raise SystemExit('Symlink in scan input; review manually before scanning: '+name)
                if src.is_dir(): shutil.copytree(src,stage/name,ignore=shutil.ignore_patterns('__pycache__','.git','.pytest_cache'))
                else: shutil.copy2(src,stage/name)
            run('bandit-local',['bandit','-r','local','proxmox','audit','-f','txt'],stage)
            shells=[str(p.relative_to(stage)) for p in stage.rglob('*.sh')]
            run('shellcheck',['shellcheck','--severity=style',*shells],stage)
            run('hadolint',['hadolint','--failure-threshold','warning','Dockerfile'],stage)
            run('trivy-source',['trivy','fs','--scanners','vuln,misconfig,secret','--exit-code','1','--ignorefile','.trivyignore.yaml','.'],stage,timeout=1200)
            run('gitleaks',['gitleaks','dir','--redact=100','.'],stage)
            # Build checks only, no real Docker build. Use actual project env for interpolation below.
            env=os.environ.copy();env['BUILDKIT_DOCKERFILE_CHECK']='error=true'
            run('docker-build-check',['docker','compose','build','--check'],project,env=env)
        run('compose-config',['docker','compose','config','--quiet'],project)
        note('launcher-behaviour','MANUAL','first real start: registration, LAN/WAN join, save and graceful stop against the real game')
    elif a.mode=='image':
        for t in ('docker','trivy'): version(t,['--version'])
        if run('local-image',['docker','image','inspect','--format','{{.Id}}',a.image]):
            # Scan only the local Docker image, never fetch the game image from a registry.
            run('trivy-image',['trivy','image','--image-src','docker','--scanners','vuln,secret','--image-config-scanners','misconfig,secret','--exit-code','1',a.image],timeout=1800)
            run('sbom',['trivy','image','--image-src','docker','--format','cyclonedx','--output',str(out/'sbom.cdx.json'),a.image],timeout=1800)
        else: note('trivy-image','NOT_RUN','local image missing or engine unavailable')
        if a.image!='local/astroneer-upstream:0.21':
            note('image-identity','MANUAL','non-default image reference; confirm it is the locally built kit image')
        note('post-download-game','MANUAL','scan installed /data/game after download on isolated machine; build image does not include it')
    else:
        i=str(a.ctid)
        run('pveversion',['pveversion','-v'])
        run('pct-config',['pct','config',i,'--current','1'])
        run('pct-status',['pct','status',i])
        run('pct-check',[sys.executable,str(project/'proxmox/check.py'),i,'--live'])
        if a.backend=='iptables':
            run('firewall-status',['pve-firewall','status'])
            run('firewall-compile',['pve-firewall','compile'])
        else:
            run('firewall-status',['systemctl','is-active','proxmox-firewall'])
            run('firewall-compile',['/usr/libexec/proxmox/proxmox-firewall','compile'])
        note('firewall-wire-test','MANUAL','test from another authorized LAN client; TCP 1234 blocked, actual game UDP 7777 works')
        note('pve-recovery','MANUAL','normal shutdown, host reboot and vzdump/PBS restore into separate isolated CT')
    result={'utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'mode':a.mode,'results':rows}
    (out/'summary.json').write_text(json.dumps(result,indent=2)+'\n')
    # Missing/failed/manual checks cannot be presented as a complete security pass.
    return 1 if any(r['status']!='PASS' for r in rows) else 0

if __name__=='__main__': sys.exit(main())
