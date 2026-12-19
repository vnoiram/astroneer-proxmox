#!/usr/bin/env python3
"""Read-only conservative checks for this project's dedicated OCI CT. Not a firewall test."""
import argparse, ipaddress, re, subprocess, sys
from pathlib import Path

def props(line,positional=False):
    if not line: return {}
    out={}
    for index,item in enumerate(line.split(',')):
        if '=' not in item:
            # Only mp0's leading volume is positional. A bare flag elsewhere
            # (e.g. 'features: nesting') must not be silently ignored.
            if positional and index==0 and item: continue
            raise ValueError('Malformed CT property: '+item)
        k,v=item.split('=',1);k=k.strip();v=v.strip()
        if not k or any(ch.isspace() for ch in k+v): raise ValueError('Malformed CT property: '+item)
        if k in out: raise ValueError('Duplicate CT property: '+k)
        out[k]=v
    return out

def config(text):
    out={}
    for line in text.splitlines():
        if line.startswith('['): break
        if not line.strip() or line.lstrip().startswith('#'): continue
        line=line.strip()
        # PVE explicitly accepts both ':' and '=' for raw LXC keys, including
        # hyphenated hook names (lxc.hook.pre-start). Anything unparsed fails.
        match=re.match(r'^(lxc\.[A-Za-z0-9_.-]+)\s*[:=]\s*(.*)$',line)
        if match: k,v=match.groups()
        elif ':' in line: k,v=line.split(':',1)
        else: raise ValueError('Unparsed CT configuration line: '+line)
        k=k.strip();v=v.strip()
        if k=='lxc.environment.runtime':
            # OCI conversion legitimately emits multiple runtime env lines.
            out.setdefault(k,[]).append(v);continue
        if k in out: raise ValueError('Duplicate CT configuration key: '+k)
        out[k]=v
    return out

def firewall(text):
    sections={};current=None
    for line in text.splitlines():
        line=line.split('#',1)[0].strip()
        if not line:continue
        if line.startswith('['):current=line.lower();sections.setdefault(current,[])
        elif current:sections[current].append(line)
    return sections

def owned_volume(vol,ctid):
    # PVE-managed volume spellings: LVM vm-150-disk-0, ZFS subvol-150-disk-0,
    # dir storage 150/vm-150-disk-0.raw (storage prefix before the colon).
    return bool(re.fullmatch(r'[\w.-]+:(?:vm|subvol)-'+str(ctid)+r'-disk-\d+(?:\.\w+)?',vol)
                or re.fullmatch(r'[\w.-]+:'+str(ctid)+r'/vm-'+str(ctid)+r'-disk-\d+(?:\.\w+)?',vol))

def size_gib(size):
    match=re.fullmatch(r'(\d+(?:\.\d+)?)([MGT])',size or '')
    if not match: return 0
    return float(match.group(1))*{'M':1/1024,'G':1,'T':1024}[match.group(2)]

def checks(ct,cluster,guest,ctid=None):
    c=config(ct);g=firewall(guest);f=firewall(cluster);errors=[]
    def need(ok,label):
        if not ok: errors.append(label)
    for k,v in {'arch':'amd64','unprivileged':'1','cmode':'console','lxc.init.uid':'10000','lxc.init.gid':'10000','lxc.init.cwd':'/','lxc.signal.halt':'SIGTERM'}.items():
        need(c.get(k)==v,k+' must be '+v)
    need(c.get('entrypoint')=='/usr/bin/tini -- /usr/local/bin/astro-local run','OCI entrypoint differs')
    need(c.get('ostype')=='unmanaged','expected unmanaged OCI application container')
    need(not c.get('lock'),'CT has a lock')
    need(c.get('onboot','0') in ('0',''),'onboot must stay off until acceptance tests pass')
    need(c.get('template','0') in ('0',''),'CT is a template')
    need(not any(re.fullmatch(r'unused\d+',k) for k in c) and 'idmap' not in c and 'console' not in c,'unused volume, idmap or console override present; review manually')
    if c.get('rootfs'):
        rootfs=props(c['rootfs'],positional=True);vol=c['rootfs'].split(',')[0].removeprefix('volume=')
        size=rootfs.get('size','')
        need(bool(re.match(r'^[\w.-]+:[^/].+',vol)) and '..' not in vol,'rootfs must be a managed volume')
        if ctid is not None: need(owned_volume(vol,ctid),'rootfs volume does not belong to this CT')
        need(size_gib(size)>=12,'rootfs size must be >=12G')
    for key,limit,minimum in (('cores',16,1),('memory',32768,1),('swap',8192,0)):
        if key in c: need(c[key].isdigit() and minimum<=int(c[key])<=limit,key+' outside expected bounds')
    for server in c.get('nameserver','').split():
        try: need(ipaddress.IPv4Address(server).is_private,'nameserver must be a LAN resolver')
        except ValueError: need(False,'nameserver must be a LAN resolver')
    allowed_lxc={'lxc.init.uid','lxc.init.gid','lxc.init.cwd','lxc.signal.halt','lxc.environment.runtime'}
    need(not any(k.startswith('dev') or (k.startswith('lxc.') and k not in allowed_lxc) for k in c) and not c.get('hookscript'),'unexpected device, hook or raw LXC override; review manually')
    runtime=list(c.get('lxc.environment.runtime',[]))
    if c.get('env'):
        # pct config encoding is assumed NUL-separated; any other separator
        # spelling would hide variables from the allowlist below.
        need(not any(ch in c['env'] for ch in (' ',',')) and '\\0' not in c['env'],'env encoding requires manual review')
        runtime.extend(c['env'].split('\0'))
    names=[v.split('=',1)[0] for v in runtime]
    allowed_env={'PATH','LANG','HOME','WINEPREFIX','WINEDEBUG','WINEDLLOVERRIDES','PYTHONUNBUFFERED','PYTHONDONTWRITEBYTECODE'}
    need(len(names)==len(set(names)) and all('=' in v for v in runtime) and set(names)<=allowed_env,'unexpected or duplicate OCI runtime environment; review manually')
    for v in runtime:
        if v.startswith('PATH='): need(v=='PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin','OCI PATH differs from expected Debian path')
    need(not any(v not in ('0','') for v in props(c.get('features','')).values()),'advanced features enabled')
    nets=[v for k,v in c.items() if re.fullmatch(r'net\d+',k)]
    n=props(c.get('net0',''))
    need(len(nets)==1 and n.get('firewall')=='1' and n.get('host-managed')=='1','single net0 with firewall=1 and host-managed=1 required')
    def ipv4(value,cidr=False):
        try: return bool(ipaddress.IPv4Interface(value)) if cidr else bool(ipaddress.IPv4Address(value))
        except ValueError: return False
    need(set(n)<={'name','bridge','firewall','host-managed','ip','gw','mtu','rate','hwaddr','type'},'unexpected net0 property (VLAN/trunks/link_down/ip6 need manual review)')
    need(n.get('type','veth')=='veth' and bool(re.fullmatch(r'(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}',n.get('hwaddr','00:00:00:00:00:00'))),'net0 type/hwaddr differs from plain veth')
    try:
        interface=ipaddress.IPv4Interface(n.get('ip',''))
        need('/' in n.get('ip','') and interface.ip.is_private and not interface.ip.is_loopback and not interface.ip.is_link_local and 8<=interface.network.prefixlen<=30 and ipv4(n.get('gw','')) and ipaddress.IPv4Address(n['gw']) in interface.network,'fixed private IPv4/CIDR and in-subnet gateway required')
    except (ValueError,KeyError): need(False,'fixed private IPv4/CIDR and in-subnet gateway required')
    mounts=[v for k,v in c.items() if re.fullmatch(r'mp\d+',k)]
    mp=props(c.get('mp0',''),positional=True);vol=c.get('mp0','').split(',')[0].removeprefix('volume=')
    need(set(mp)<={'mp','backup','ro','shared','idmap','size','volume','replicate','acl'},'unexpected mp0 property; review manually')
    need(len(mounts)==1 and mp.get('mp')=='/data' and mp.get('backup')=='1' and mp.get('ro','0')=='0' and mp.get('shared','0')=='0' and not mp.get('idmap') and bool(re.match(r'^[\w.-]+:[^/].+',vol)) and '..' not in vol,'mp0 must be managed writable unshared /data volume, backup=1, no custom idmap')
    if ctid is not None: need(owned_volume(vol,ctid),'mp0 volume does not belong to this CT')
    need(size_gib(mp.get('size',''))>=32,'mp0 size must be >=32G')
    down=props(c.get('startup','')).get('down','0') if c.get('startup') else '0'
    need(down.isdigit() and int(down)>=240,'startup down timeout must be >=240 seconds')
    need([x for x in f.get('[options]',[]) if x.split(':',1)[0].strip().casefold()=='enable']==['enable: 1'],'Datacenter firewall not explicitly and unambiguously enabled')
    # Datacenter rules can precede guest rules. Flag anything that could open
    # the RCON port or block the game port; other cluster rules are the
    # operator's existing policy and are not second-guessed here.
    for rule in f.get('[rules]',[]):
        tokens=rule.split()
        if tokens[:2]==['IN','ACCEPT'] and ('-dport' not in tokens or '1234' in tokens): errors.append('Datacenter firewall may accept TCP 1234: '+rule)
        if tokens[:2]==['IN','DROP'] and '7777' in tokens: errors.append('Datacenter firewall may drop UDP 7777: '+rule)
        if tokens and tokens[0]=='GROUP': errors.append('Datacenter security group requires manual review: '+rule)
    need(all([x for x in g.get('[options]',[]) if x.split(':',1)[0].strip().casefold()==key]==[key+': '+value] for key,value in {'enable':'1','policy_in':'DROP','policy_out':'ACCEPT'}.items()),'CT firewall options differ or are ambiguous')
    need({x.split(':',1)[0].strip().casefold() for x in g.get('[options]',[])}<={'enable','policy_in','policy_out'},'unexpected CT firewall option (dhcp/radv/ndp/macfilter/ipfilter need manual review)')
    need(set(g)<={'[options]','[rules]'},'unexpected section in CT firewall file; review manually')
    cluster_options={x.split(':',1)[0].strip().casefold():x.split(':',1)[1].strip() for x in f.get('[options]',[]) if ':' in x}
    need(cluster_options.get('ebtables','1')!='0' and cluster_options.get('policy_forward','DROP')!='ACCEPT' and cluster_options.get('policy_in','DROP')!='ACCEPT','Datacenter firewall options weaken filtering; review manually')
    need(g.get('[rules]',[])==['IN DROP -p tcp -dport 1234','IN ACCEPT -p udp -dport 7777'],'CT firewall differs from dedicated example; review order/rules manually')
    return errors

def call(*args):
    return subprocess.check_output(args,text=True,timeout=30)

def live_checks(ctid):
    errors=[]
    def run(*args):return call('pct','exec',ctid,'--',*args)
    st=run('cat','/proc/1/status')
    for k in ('Uid','Gid'):
        if not re.search(r'^'+k+r':\s+10000\s+10000\s+10000\s+10000\s*$',st,re.M):errors.append('PID1 '+k+' mismatch')
    groups=re.search(r'^Groups:\s*(.*)$',st,re.M)
    if not groups or any(g!='10000' for g in groups.group(1).split()):errors.append('PID1 supplementary groups mismatch')
    if run('cat','/proc/1/cmdline').split('\0')[:4]!=['/usr/bin/tini','--','/usr/local/bin/astro-local','run']:errors.append('PID1 argv mismatch')
    if run('readlink','/proc/1/cwd').strip()!='/':errors.append('PID1 cwd mismatch')
    if not any(line.split()[4]=='/data' for line in run('cat','/proc/1/mountinfo').splitlines()):errors.append('/data not a separate mount')
    if run('stat','-c','%u:%g %a','/data').strip()!='10000:10000 700':errors.append('/data owner/mode mismatch')
    # No file writes in this checker; a real write/fsync test is in the runbook.
    run('setpriv','--reuid=10000','--regid=10000','--clear-groups','test','-w','/data')
    return errors

def main():
    a=argparse.ArgumentParser();a.add_argument('ctid',type=int);a.add_argument('--live',action='store_true');x=a.parse_args()
    if not 100<=x.ctid<=999999999:a.error('invalid CT ID')
    i=str(x.ctid)
    version=call('dpkg-query','-W','-f=${Version}','pve-container').strip()
    subprocess.run(['dpkg','--compare-versions',version,'ge','6.1.0'],check=True)
    ct=call('pct','config',i,'--current','1')
    try:
        cluster_fw=Path('/etc/pve/firewall/cluster.fw').read_text();guest_fw=Path('/etc/pve/firewall/'+i+'.fw').read_text()
    except FileNotFoundError as e:
        print('FAIL: firewall file missing ('+e.filename+'); enable Datacenter and CT firewall in the GUI first');return 1
    err=checks(ct,cluster_fw,guest_fw,ctid=x.ctid)
    if x.live and not err:err+=live_checks(i)
    for e in err:print('FAIL:',e)
    print('Static checks'+(' + live process checks' if x.live else '')+(': FAIL' if err else ': PASS (not proof of firewall enforcement or game readiness)'))
    return bool(err)
if __name__=='__main__':
    try:sys.exit(main())
    except (OSError,ValueError,subprocess.SubprocessError) as e:sys.exit('Check failed: '+type(e).__name__+'; inspect locally')
