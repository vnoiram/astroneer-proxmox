"""Local guardrails: configuration, ports, save policy, backup and restore.

The launcher (astro_launcher.py) runs the game, console, PlayFab and stop
sequence; this module holds the checks both it and run.py rely on.
"""
import codecs, errno, contextlib, datetime as dt, fcntl, ipaddress, json, os, re, secrets, shlex, shutil, socket, stat, sys, tarfile, tempfile, time, tomllib, unicodedata, uuid
from pathlib import Path
DATA=Path(os.environ.get('ASTRO_DATA','/data'))
GAME=DATA/'game'; SAVED=GAME/'Astro/Saved'; SAVES=SAVED/'SaveGames'; CONFIG=SAVED/'Config/WindowsServer'
SETTINGS=CONFIG/'AstroServerSettings.ini'; ENGINE=CONFIG/'Engine.ini'; SECTION='/Script/Astro.AstroServerSettings'
GAME_PORT=7777; CONSOLE_PORT=1234

def _ipv4(value):
    # Only the canonical dotted-quad text form: IPv4Address also accepts
    # ints and 4-byte strings, which would corrupt the INI if written back.
    if not isinstance(value,str): return None
    try: ip=ipaddress.IPv4Address(value)
    except ValueError: return None
    return ip if str(ip)==value else None

def public_ipv4(value):
    ip=_ipv4(value)
    return ip is not None and ip.is_global and not ip.is_multicast and not ip.is_reserved

LAN_NETWORKS=tuple(ipaddress.IPv4Network(x) for x in ('10.0.0.0/8','172.16.0.0/12','192.168.0.0/16'))

def lan_ipv4(value):
    ip=_ipv4(value)
    return ip is not None and any(ip in net for net in LAN_NETWORKS)

def network_mode(root=None):
    # Marker written by configure; absent means the original public mode, so
    # data volumes configured before local mode existed keep working.
    root=DATA if root is None else Path(root)
    path=root/'network-mode'
    reject_symlinks(path,root)
    try: st=os.lstat(path)
    except FileNotFoundError: return 'public'
    except OSError as e: raise ValueError('network-mode unreadable; rerun configure') from e
    # A directory/FIFO/hardlink marker is tampering or corruption, not the
    # pre-local-mode absence above: never silently fall back to public.
    if not stat.S_ISREG(st.st_mode) or st.st_nlink!=1:
        raise ValueError('Invalid network-mode; rerun configure')
    try: value=read_small(path,64).decode().strip()
    except (OSError,ValueError,UnicodeDecodeError) as e: raise ValueError('network-mode unreadable; rerun configure') from e
    if value not in ('public','local'): raise ValueError('Invalid network-mode; rerun configure')
    return value

def require_ip(value,mode=None):
    if mode is None: mode=network_mode()
    if mode not in ('public','local'): raise ValueError('Invalid network mode: '+repr(mode))
    if mode=='local':
        if not lan_ipv4(value): raise ValueError('Local mode PublicIP must be a private LAN IPv4 (10/8, 172.16/12 or 192.168/16; no loopback/CGNAT/link-local/global)')
    elif not public_ipv4(value):
        raise ValueError('PublicIP must be a global IPv4 (no LAN/CGNAT/placeholder); for LAN-only use configure --local')
    return value

def require_public(value):
    return require_ip(value,'public')

# External IP discovery is opt-in only (DDNS, local/ddns.py): configure
# still requires an explicit PublicIP, and nothing fetches one unless
# /data/ddns.toml enables it.

def field(value):
    # Reject controls and Unicode line separators too: splitlines() would treat
    # U+2028/U+2029 as a new INI line, and ESC enables terminal/log injection.
    if not isinstance(value,str) or not value or value!=value.strip() or '"' in value or ';' in value or any(unicodedata.category(x) in ('Cc','Zl','Zp') for x in value):
        raise ValueError('Empty or invalid INI value')
    return value

def safe_save(name):
    field(name)
    if any(x in name for x in '/\\$*?[]:<>|') or name in ('.','..') or name.endswith('.') or name.startswith('.'): raise ValueError('Use the save name before $')
    return name

def atomic(path, text, encoding="utf-8"):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.astro-')
    try:
        with os.fdopen(fd, 'w', encoding=encoding, newline='\n') as fp:
            fp.write(text)
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp, path)
        # fsync the directory so the rename itself survives a host crash.
        try:
            dfd=os.open(path.parent,os.O_RDONLY)
            try: os.fsync(dfd)
            finally: os.close(dfd)
        except OSError: pass  # some filesystems cannot fsync directories
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)

def read_small(path,cap=4*1024*1024):
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode): raise ValueError('Not a regular file: '+str(path))
        chunks=[];total=0
        while total<=cap:
            chunk=os.read(fd,min(65536,cap+1-total))
            if not chunk: break
            chunks.append(chunk);total+=len(chunk)
        if total>cap: raise ValueError('File too large: '+str(path))
        return b''.join(chunks)
    finally: os.close(fd)

def ini_text(path):
    raw=read_small(path)
    if raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE):
        # Preserve the exact byte order and BOM, not just Unicode text.
        enc='utf-16-le' if raw.startswith(codecs.BOM_UTF16_LE) else 'utf-16-be'
        return raw[2:].decode(enc),enc
    if raw.startswith(codecs.BOM_UTF8): return raw.decode('utf-8-sig'),'utf-8-sig'
    text=raw.decode('utf-8')
    if '\0' in text: raise ValueError('Unrecognized INI encoding: '+str(path))
    return text,'utf-8'

def update_ini(path, section, changes, defaults=None):
    # UE config can contain repeated PlayerProperties and Paths. Do not use configparser.
    text,encoding=ini_text(path) if path.exists() else ('','utf-8')
    lines=text.splitlines()
    starts = [i for i,line in enumerate(lines) if section_name(line)==section.casefold()]
    if len(starts)>1:
        raise ValueError('Duplicate target section in '+str(path))
    if not starts:
        lines += ['', '['+section+']']
        starts = [len(lines)-1]
    start=starts[0]+1
    end=next((i for i in range(start,len(lines)) if section_name(lines[i]) is not None),len(lines))
    old=lines[start:end]
    keys={line.split('=',1)[0].strip().casefold() for line in old if '=' in line}
    values=dict(changes)
    for k,v in (defaults or {}).items():
        if k.casefold() not in keys:
            values[k]=v
    target={k.casefold() for k in values}
    old=[line for line in old if not ('=' in line and line.split('=',1)[0].strip().lstrip('+-.!').casefold() in target)]
    lines[start:end]=old+[f'{k}={v}' for k,v in values.items()]
    output='\n'.join(lines).lstrip('\n')+'\n'
    atomic(path, ('\ufeff' if encoding in ('utf-16-le','utf-16-be') else '')+output,encoding)

def section_name(line):
    match=re.fullmatch(r'\[([^\]]+)\]\s*(?:;.*)?',line.strip())
    return match.group(1).strip().casefold() if match else None

def valid_save_filename(filename,name):
    if not filename.startswith(name+'$') or not filename.endswith('.savegame'):
        return False
    try:
        dt.datetime.strptime(filename[len(name)+1:-9],'%Y.%m.%d-%H.%M.%S')
        return True
    except ValueError:
        return False

def save_snapshot(name, saves=None):
    result = {}
    for p in (SAVES if saves is None else saves).glob('*.savegame'):
        if not valid_save_filename(p.name,name) or not p.is_file() or p.is_symlink():
            continue
        try:
            st=p.stat()
        except FileNotFoundError:
            continue
        if st.st_size>0: result[p.name]=(st.st_mtime_ns,st.st_size)
    return result

def read_ini(path,section,key,default=None):
    if not path.is_file(): return default
    found=[]; active=False
    for line in ini_text(path)[0].splitlines():
        line=line.strip()
        if section_name(line) is not None: active=section_name(line)==section.casefold()
        elif active and '=' in line and line.split('=',1)[0].strip().casefold()==key.casefold():
            found.append(line.split('=',1)[1].strip())
    if len(found)>1: raise ValueError('Duplicate key: '+key)
    return found[0] if found else default

def require_single_section(path,section):
    if not path.is_file(): return
    starts=[line for line in ini_text(path)[0].splitlines() if section_name(line)==section.casefold()]
    if len(starts)>1: raise ValueError('Duplicate section ['+section+'] in '+str(path))

def reject_operator_keys(path,section,keys):
    if not path.is_file(): return
    active=False
    for line in ini_text(path)[0].splitlines():
        line=line.strip()
        if section_name(line) is not None: active=section_name(line)==section.casefold()
        elif active and '=' in line:
            key=line.split('=',1)[0].strip()
            if key[:1] in '+-.!' and key[1:].casefold() in {k.casefold() for k in keys}:
                raise ValueError('Operator-prefixed policy key not permitted: '+key)

def read_marker(name,allowed):
    # Markers are tiny state files. Never follow a link or echo file contents:
    # a planted symlink must not turn doctor/backup into a config disclosure.
    path=DATA/name
    try: reject_symlinks(path)
    except ValueError: return 'unrecognized'
    if not path.is_file(): return None
    try: value=read_small(path,256).decode().strip()
    except (OSError,ValueError): return 'unrecognized'
    return value if value in allowed else 'unrecognized'

def reject_symlinks(path, root=None):
    # Check each component within the data root, not just the final directory.
    root=DATA if root is None else Path(root)
    relative=Path(path).relative_to(root)
    current=root
    for part in (None, *relative.parts):
        if part is not None: current=current/part
        if current.is_symlink(): raise ValueError('Symlink not permitted: '+str(current))


def directories():
    for p in (DATA,GAME,SAVED,SAVES,CONFIG,SAVED/'Logs',DATA/'home',DATA/'backups',DATA/'logs'):
        reject_symlinks(p)
        p.mkdir(parents=True,exist_ok=True)
        if p.stat().st_uid==os.geteuid(): p.chmod(0o700)
        else: print('Warning: '+str(p)+' is not owned by this user; leaving its mode unchanged',file=sys.stderr)
        with tempfile.NamedTemporaryFile(dir=p): pass

@contextlib.contextmanager
def lock():
    reject_symlinks(DATA)
    DATA.mkdir(parents=True,exist_ok=True)
    # O_NOFOLLOW prevents an existing link from redirecting the lock.
    fd=os.open(DATA/'server.lock',os.O_WRONLY|os.O_CREAT|os.O_APPEND|os.O_NOFOLLOW|os.O_NONBLOCK,0o600)
    with os.fdopen(fd,'a') as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode) or os.fstat(f.fileno()).st_nlink != 1:
            raise ValueError('Lock must be a regular file with one link')
        try: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError: raise RuntimeError('Stop the server before maintenance') from None
        yield f

LAUNCHER_TEMPLATE='''[launcher]
AutoUpdateServer = false
CheckNetwork = false
OverwritePublicIP = false
DisableEncryption = false
LogDebugMessages = false
AstroServerPath = "/data/game"
WinePrefixPath = "/data/wine"
WineBootTimeout = 120
LogPath = "/data/logs"
# Start again after an unexpected end (at most 3 times an hour).
AutoRestartOnCrash = true
# Planned restart: daily at AutoRestartAt (HH:MM), or every N hours (0 = off),
# lined up on AutoRestartAt when both are set. A due restart waits until no player is online.
AutoRestartEveryHours = 0
AutoRestartAt = ""
# Time zone for AutoRestartAt, e.g. "Asia/Tokyo" ("" = the container's, normally UTC).
TimeZone = ""
# Restart when PlayFab no longer lists the server (2 checks, 5 minutes apart) and nobody is online.
RestartWhenUnlisted = true
# Save and back up while running every N minutes (0 = off); keep the newest N such backups.
BackupIntervalMinutes = 60
BackupKeepCount = 72
'''

# Settings an operator may tune; configure keeps their current values.
TUNABLE=('LogDebugMessages','WineBootTimeout','AutoRestartOnCrash','AutoRestartEveryHours','AutoRestartAt','TimeZone',
         'RestartWhenUnlisted','BackupIntervalMinutes','BackupKeepCount')

def _toml_value(v):
    if isinstance(v,bool): return 'true' if v else 'false'
    if isinstance(v,(int,float)): return repr(v)
    return json.dumps(v,ensure_ascii=False)

def _kept_launcher_settings():
    """Tunable values from the current launcher.toml (unreadable or odd values are dropped:
    the template's default then applies, and the launcher validates the result)."""
    path=DATA/'launcher.toml'
    if not path.is_file(): return {}
    try: cfg=tomllib.loads(read_small(path,1024*1024).decode()).get('launcher',{})
    except (OSError,ValueError,UnicodeDecodeError): return {}
    if not isinstance(cfg,dict): return {}
    return {k:cfg[k] for k in TUNABLE if k in cfg and isinstance(cfg[k],(bool,int,float,str))
            and not (isinstance(cfg[k],str) and ('\n' in cfg[k] or len(cfg[k])>64))}

SAVEGAME_NAME=re.compile(r'(?P<name>[^/\\$]+)\$\d{4}\.\d{2}\.\d{2}-\d{2}\.\d{2}\.\d{2}\.savegame')
IMPORT_DEPTH=8

def _copy_in(source,dest):
    """Copy one regular file (never through a link) to dest, private, without replacing anything."""
    fd=os.open(source,os.O_RDONLY|os.O_NOFOLLOW)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode): raise ValueError('Not a regular file: '+str(source))
        out,tmp=tempfile.mkstemp(dir=dest.parent,prefix='.astro-import-',suffix='.partial')
        try:
            with os.fdopen(out,'wb') as w, os.fdopen(os.dup(fd),'rb') as r:
                shutil.copyfileobj(r,w,1024*1024);w.flush();os.fsync(w.fileno())
            os.chmod(tmp,0o600)
            os.link(tmp,dest)  # fails if dest exists: nothing is overwritten
        finally: os.unlink(tmp)
    finally: os.close(fd)

def import_world(src):
    """Copy a world (*.savegame) and, if present, AstroServerSettings.ini from a folder the operator
    filled (pct push, a mount, a copy) into an empty data volume. Prints the next command."""
    src=Path(src)
    if src.is_symlink() or not src.is_dir(): raise ValueError('Import folder not found (or a link): '+str(src))
    saves=[];inis=[]
    for here,dirs,files in os.walk(src,followlinks=False):
        if len(Path(here).relative_to(src).parts)>=IMPORT_DEPTH: dirs[:]=[]
        dirs[:]=[d for d in dirs if not (Path(here)/d).is_symlink()]
        for f in files:
            path=Path(here)/f
            if path.is_symlink(): continue
            if f.endswith('.savegame'):
                if not SAVEGAME_NAME.fullmatch(f): raise ValueError('Unexpected save file name (expected NAME$YYYY.MM.DD-hh.mm.ss.savegame): '+f)
                saves.append(path)
            elif f.casefold()=='astroserversettings.ini': inis.append(path)
    if not saves: raise ValueError('No .savegame files found in '+str(src))
    names=[p.name for p in saves]
    if len(set(names))!=len(names): raise ValueError('The same save file appears twice; keep one copy in the import folder')
    if len(inis)>1: raise ValueError('More than one AstroServerSettings.ini found; keep only the one from the old server')
    worlds=sorted({SAVEGAME_NAME.fullmatch(n)['name'] for n in names})
    for w in worlds: safe_save(w)
    directories()
    for target in (SAVES,SETTINGS): reject_symlinks(target)
    if any(SAVES.glob('*.savegame')): raise ValueError('SaveGames is not empty; import only into a new data volume')
    if SETTINGS.exists(): raise ValueError('AstroServerSettings.ini already exists; import only into a new data volume')
    active=None
    if inis:
        ini_text(inis[0]);require_single_section(inis[0],SECTION)  # readable, one settings section
        active=read_ini(inis[0],SECTION,'ActiveSaveFileDescriptiveName')
    copied=[]
    try:
        pairs=([(inis[0],SETTINGS)] if inis else [])+[(f,SAVES/f.name) for f in sorted(saves,key=lambda f:f.name)]
        for path,dest in pairs:
            _copy_in(path,dest);copied.append(dest)
    except BaseException:
        # All or nothing: the volume was empty, so take back only what this run wrote.
        for dest in copied: dest.unlink(missing_ok=True)
        raise
    if active not in worlds:
        newest=max(saves,key=lambda p:p.name.split('$',1)[1])
        active=SAVEGAME_NAME.fullmatch(newest.name)['name']
    print('Imported',len(saves),'save file(s); worlds:',', '.join(worlds))
    print('Settings file:','imported' if inis else 'none (a new one is made by configure)')
    print('Next: astro-local configure --public-ip ... --owner ... --save '+shlex.quote(active)+'  (LAN-only: add --local and use the LAN IPv4)')
    return active

def configure(ip,owner,name,save,new=False,local=False,ddns=None,ddns_interval=None,ddns_urls=None):
    require_ip(ip,'local' if local else 'public');field(owner);field(name);safe_save(save);directories()
    if not new and not save_snapshot(save): raise ValueError('Expected existing save missing or empty')
    if new and any(SAVES.glob('*.savegame')): raise ValueError('New world requires empty SaveGames; use separate instance')
    for target in (SETTINGS,ENGINE,DATA/'launcher.toml',DATA/'world-policy',DATA/'network-mode',DATA/'ddns.toml'):
        reject_symlinks(target)
    if ddns and local: raise ValueError('DDNS tracks a dynamic global IPv4; it does not apply to --local (LAN) mode')
    require_single_section(SETTINGS,SECTION);require_single_section(ENGINE,'URL');require_single_section(ENGINE,'SystemSettings')
    for target in (SETTINGS,ENGINE,DATA/'launcher.toml',DATA/'world-policy',DATA/'network-mode',DATA/'ddns.toml'):
        if target.exists() and not target.is_file(): raise ValueError('Configuration target is not a regular file: '+str(target))
    for target in (SETTINGS,ENGINE):
        if target.is_file(): ini_text(target)
    # Validate DDNS changes before writing anything: a bad interval/URL
    # must not leave a half-applied configure (ini/mode already changed).
    ddns_plan=_prepare_ddns(local,ddns,ddns_interval,ddns_urls)
    old=read_ini(SETTINGS,SECTION,'OwnerName')
    for n in ('registered','last-save','last-exit'): (DATA/n).unlink(missing_ok=True)
    defaults={'ServerGuid':uuid.uuid4().hex,'OwnerGuid':'','ServerPassword':secrets.token_hex(12),'ConsolePassword':secrets.token_hex(24),'DenyUnlistedPlayers':'False'}
    changes={'PublicIP':ip,'OwnerName':owner,'ServerName':name,'ActiveSaveFileDescriptiveName':save,'MaximumPlayerCount':3,'ConsolePort':CONSOLE_PORT,'AutoSaveGameInterval':300,'BackupSaveGamesInterval':1800,'bLoadAutoSave':'True','bWaitForPlayersBeforeShutdown':'False'}
    if old!=owner: changes['OwnerGuid']=''
    update_ini(SETTINGS,SECTION,changes,defaults)
    # Existing empty/weak secrets are not acceptable on this private server.
    # (An empty ServerGuid left in an older settings file is filled too.)
    def usable(value):
        try: return len(field(value))>=16
        except ValueError: return False
    if not usable(read_ini(SETTINGS,SECTION,'ServerGuid')): update_ini(SETTINGS,SECTION,{'ServerGuid':uuid.uuid4().hex})
    for key in ('ServerPassword','ConsolePassword'):
        if not usable(read_ini(SETTINGS,SECTION,key)): update_ini(SETTINGS,SECTION,{key:secrets.token_hex(24)})
    update_ini(ENGINE,'URL',{'Port':GAME_PORT});update_ini(ENGINE,'SystemSettings',{'net.AllowEncryption':'True'})
    atomic(DATA/'world-policy','new\n' if new else 'existing\n')
    atomic(DATA/'network-mode','local\n' if local else 'public\n')
    kept=_kept_launcher_settings()
    text=LAUNCHER_TEMPLATE
    for key,value in kept.items():
        text=re.sub(r'(?m)^'+re.escape(key)+r' = .*$',lambda _m,k=key,v=value:k+' = '+_toml_value(v),text)
    atomic(DATA/'launcher.toml',text)
    if ddns_plan is not None:
        import ddns as ddns_mod;ddns_mod.write_config(ddns_plan)

def _prepare_ddns(local,ddns,interval,urls):
    # Preserve an existing ddns.toml (check URLs, Cloudflare section and
    # its token) unless the operator asked to change it.  Switching to
    # local mode disables tracking but keeps the file for a later switch
    # back.  A malformed existing file is only replaced when the
    # operator explicitly configures DDNS again.
    import ddns as ddns_mod
    try: cfg=ddns_mod.load_config()
    except ValueError:
        if ddns is None and interval is None and not urls: return None
        cfg=ddns_mod.defaults()
    changed=False
    if ddns is not None: cfg['enabled']=bool(ddns);changed=True
    if interval is not None: cfg['interval_minutes']=interval;changed=True
    if urls: cfg['check_urls']=list(urls);changed=True
    if local and cfg['enabled']: cfg['enabled']=False;changed=True
    if not changed: return None
    # Validate before writing, so a bad value cannot clobber an
    # existing file (and its Cloudflare token).
    if isinstance(cfg['interval_minutes'],bool) or not isinstance(cfg['interval_minutes'],int) or not 1<=cfg['interval_minutes']<=1440:
        raise ValueError('Invalid DDNS setting: CheckIntervalMinutes (1-1440)')
    if not 1<=len(cfg['check_urls'])<=8: raise ValueError('Invalid DDNS setting: CheckUrls (1-8 URLs)')
    cfg['check_urls']=[ddns_mod._check_url(u) for u in cfg['check_urls']]
    return cfg

PORT_RELEASE_WAIT=75  # A previous game process may still be closing its sockets.

def check_ports(game_port,console_port,wait=None):
    deadline=time.monotonic()+(PORT_RELEASE_WAIT if wait is None else wait);told=False
    while True:
        try: return _probe_ports(game_port,console_port)
        except OSError as e:
            if e.errno!=errno.EADDRINUSE or time.monotonic()>=deadline: raise
            if not told: print('Port still held (previous server or closing connection); waiting up to',PORT_RELEASE_WAIT,'s',flush=True);told=True
            time.sleep(1)

def _probe_ports(game_port,console_port):
    for family,address in ((socket.AF_INET,'0.0.0.0'),(socket.AF_INET6,'::')):
        try:
            with socket.socket(family,socket.SOCK_DGRAM) as udp,socket.socket(family) as tcp:
                # A console connection left in TIME_WAIT by the last stop does not stop
                # the game from listening again (seen with 1.47.12.0), so only a socket
                # that is still open counts as busy.
                tcp.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1)
                udp.bind((address,game_port));tcp.bind((address,console_port))
        except OSError as e:
            if family==socket.AF_INET6 and e.errno in (97,99): continue  # no IPv6 on this host
            raise

def validate_tree(root, saved, probe_ports=False, promote=False):
    settings=saved/'Config/WindowsServer/AstroServerSettings.ini'
    engine=saved/'Config/WindowsServer/Engine.ini'
    saves=saved/'SaveGames'
    for target in (settings,engine,saves,saved/'Logs',root/'world-policy',root/'launcher.toml',root/'network-mode',root/'ddns.toml'):
        reject_symlinks(target,root)
    if (saved/'Logs').exists() and not (saved/'Logs').is_dir():
        raise ValueError('Astro/Saved/Logs exists but is not a directory; move it aside (the game cannot write its log)')
    # Migrated PC data: a stray *.savegame that does not match
    # NAME$YYYY.MM.DD-hh.mm.ss.savegame (e.g. a co-op SAVE_1.savegame copied
    # as-is) or two worlds differing only by case can confuse the game's
    # save enumeration; refuse before start instead of dying silently.
    seen_worlds={}
    if saves.is_dir():
        for f in saves.glob('*.savegame'):
            m=SAVEGAME_NAME.fullmatch(f.name)
            if not m: raise ValueError('Unexpected save file name (expected NAME$YYYY.MM.DD-hh.mm.ss.savegame): '+f.name+'; rename only after checking the original, or move it out of SaveGames')
            key=m['name'].casefold()
            if key in seen_worlds and seen_worlds[key]!=m['name']:
                raise ValueError('Save worlds differ only by case: '+seen_worlds[key]+' / '+m['name'])
            seen_worlds[key]=m['name']
    require_single_section(settings,SECTION);require_single_section(engine,'URL');require_single_section(engine,'SystemSettings')
    reject_operator_keys(settings,SECTION,('PublicIP','OwnerName','ServerName','ActiveSaveFileDescriptiveName','MaximumPlayerCount','ConsolePort','ServerPassword','ConsolePassword','ServerGuid','OwnerGuid','DenyUnlistedPlayers','AutoSaveGameInterval','BackupSaveGamesInterval','bLoadAutoSave','bWaitForPlayersBeforeShutdown'))
    reject_operator_keys(engine,'URL',('Port',));reject_operator_keys(engine,'SystemSettings',('net.AllowEncryption',))
    require_ip(read_ini(settings,SECTION,'PublicIP'),network_mode(root))
    mode=read_small(root/'world-policy',64).decode().strip()
    name=safe_save(read_ini(settings,SECTION,'ActiveSaveFileDescriptiveName'))
    if mode not in ('new','existing'): raise ValueError('Invalid world policy')
    if mode=='existing' and not save_snapshot(name,saves): raise ValueError('Selected existing save missing; stop before creating a world')
    if mode=='new' and any(saves.glob('*.savegame')):
        if not save_snapshot(name,saves): raise ValueError('Unexpected save found')
        # Promote only after all checks pass (including optional socket probes).
        promote_existing=promote
    else:
        promote_existing=False
    for key in ('OwnerName','ServerName','ServerGuid'):
        try: field(read_ini(settings,SECTION,key))
        except ValueError as e: raise ValueError(key+': '+str(e)+' (rerun configure)') from e
    truthy={'true','1','yes'};falsy={'false','0','no'}
    if (read_ini(settings,SECTION,'bLoadAutoSave','True') or '').lower() not in truthy: raise ValueError('bLoadAutoSave must be True')
    if (read_ini(settings,SECTION,'bWaitForPlayersBeforeShutdown','False') or '').lower() not in falsy: raise ValueError('bWaitForPlayersBeforeShutdown must be False')
    for key in ('ServerPassword','ConsolePassword'):
        try: value=field(read_ini(settings,SECTION,key))
        except ValueError as e: raise ValueError(key+': '+str(e)+' (rerun configure to regenerate)') from e
        if len(value)<16: raise ValueError(key+' too short; rerun configure to regenerate')
    for key in ('DenyUnlistedPlayers','bLoadAutoSave','bWaitForPlayersBeforeShutdown'):
        value=read_ini(settings,SECTION,key)
        if value is not None and value.lower() not in truthy|falsy: raise ValueError('Invalid boolean setting: '+key)
    for key in ('AutoSaveGameInterval','BackupSaveGamesInterval'):
        value=read_ini(settings,SECTION,key)
        if value is not None and not (value.isdigit() and int(value)>0): raise ValueError('Invalid interval setting: '+key)
    # The game rewrites its config files on start and leaves out every value
    # equal to its default (seen with 1.47.12.0: ConsolePort, [URL] Port and
    # [SystemSettings] net.AllowEncryption all disappear). Absent means default;
    # a key that is present but empty is not a default and is refused below.
    console=read_ini(settings,SECTION,'ConsolePort',str(CONSOLE_PORT))
    port=read_ini(engine,'URL','Port',str(GAME_PORT))
    encryption=read_ini(engine,'SystemSettings','net.AllowEncryption','True').lower()
    if read_ini(settings,SECTION,'MaximumPlayerCount')!='3' or console!=str(CONSOLE_PORT) or port!=str(GAME_PORT) or encryption not in truthy:
        raise ValueError('Port, player count or encryption differs from expected policy')
    import tomllib
    try: document=tomllib.loads(read_small(root/'launcher.toml',1024*1024).decode())
    except UnicodeDecodeError as e: raise ValueError('launcher.toml is not UTF-8') from e
    cfg=document.get('launcher') if isinstance(document,dict) else None
    if not isinstance(cfg,dict): raise ValueError('launcher.toml must contain a [launcher] table')
    for k,v in {'AutoUpdateServer':False,'CheckNetwork':False,'OverwritePublicIP':False,'DisableEncryption':False,'LogDebugMessages':False,'AstroServerPath':'/data/game','WinePrefixPath':'/data/wine','LogPath':'/data/logs'}.items():
        if (cfg.get(k) is not v) if isinstance(v,bool) else (cfg.get(k)!=v): raise ValueError('Unsafe launcher setting: '+k)
    for key in ('WrapperPath','OverrideWinePath'):
        if cfg.get(key) not in (None,''): raise ValueError('Unexpected executable override: '+key)
    for table in ('notifications','status'):
        node=document.get(table)
        if isinstance(node,dict) and (node.get('method') not in (None,'') or node.get('SendStatus',False) is not False):
            raise ValueError('External notifications/status disabled by local policy')
    timeout=cfg.get('WineBootTimeout',120)
    if isinstance(timeout,bool) or not isinstance(timeout,int) or not 10<=timeout<=600: raise ValueError('Unsafe launcher setting: WineBootTimeout')
    for key,low,high in (('PlayfabAPIInterval',0.5,60),('ServerStatusInterval',1,60)):
        interval=cfg.get(key)
        if interval is not None and (isinstance(interval,bool) or not isinstance(interval,(int,float)) or not low<=interval<=high): raise ValueError('Unsafe launcher setting: '+key)
    # Any webhook/endpoint URL anywhere in the file is an outbound channel,
    # even if the method/SendStatus switches above are left off.
    def scan_urls(node):
        if isinstance(node,dict):
            for k,v in node.items():
                if isinstance(v,str) and v.strip() and re.search(r'webhook|endpoint|(^|_)url($|_)|URL$',str(k)): raise ValueError('External notification/status URL disabled by local policy: '+str(k))
                scan_urls(v)
        elif isinstance(node,list):
            for v in node: scan_urls(v)
    scan_urls(document)
    # Older launcher.toml files may carry notification/status tables inside
    # [launcher]; this launcher has no outbound channel, so refuse them.
    notifications=cfg.get('notifications',{})
    status=cfg.get('status',{})
    if not isinstance(notifications,dict) or notifications.get('method','') != '':
        raise ValueError('External notifications disabled by local policy')
    if not isinstance(status,dict) or status.get('SendStatus',False) is not False:
        raise ValueError('External status reporting disabled by local policy')
    if probe_ports:
        check_ports(GAME_PORT,CONSOLE_PORT)
    if promote_existing: atomic(root/'world-policy','existing\n')
    return name


def preflight(probe_ports=True, promote=True):
    directories()
    return validate_tree(DATA,SAVED,probe_ports,promote)

def backup(reason='offline',keep=7):
    if not re.fullmatch(r'[A-Za-z0-9-]+',reason) or not isinstance(keep,int) or keep<1: raise ValueError('Invalid backup reason/retention')
    for target in (SAVED,SAVES,SETTINGS,DATA/'backups',DATA/'world-policy',DATA/'launcher.toml',DATA/'network-mode'):
        reject_symlinks(target)
    if not any(SAVES.glob('*.savegame')): return None
    for name in ('world-policy','launcher.toml'):
        if not (DATA/name).is_file(): raise ValueError('Cannot back up: '+name+' missing; run configure first')
    # Never publish (and prune older backups for) an archive restore would
    # refuse: the marker must be valid and agree with the configured IP.
    if not SETTINGS.is_file(): raise ValueError('Cannot back up: AstroServerSettings.ini missing; run configure first')
    require_ip(read_ini(SETTINGS,SECTION,'PublicIP'),network_mode())
    for p in SAVED.rglob('*'):
        if p.is_symlink() or not (p.is_file() or p.is_dir()): raise ValueError('Unsafe backup member')
    stamp=dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    dest=DATA/'backups'/f'{stamp}-{reason}.tar.gz'
    fd,tmp=tempfile.mkstemp(dir=dest.parent,prefix='.astro-backup-',suffix='.partial');os.close(fd);partial=Path(tmp)
    try:
        with tarfile.open(partial,'w:gz',dereference=True) as t:
            t.add(SAVED,arcname='Saved');t.add(DATA/'world-policy',arcname='world-policy');t.add(DATA/'launcher.toml',arcname='launcher.toml')
            if (DATA/'network-mode').is_file(): t.add(DATA/'network-mode',arcname='network-mode')
        with tarfile.open(partial,'r:gz') as t:
            for m in t:
                parts=Path(m.name).parts
                if not parts or parts[0] not in ('Saved','world-policy','launcher.toml','network-mode') or not (m.isfile() or m.isdir()):
                    raise ValueError('Backup verification failed: unrestorable member '+m.name)
                if m.isfile():
                    with t.extractfile(m) as fp:
                        while fp.read(1024*1024): pass
        fd=os.open(partial,os.O_RDONLY)
        try: os.fsync(fd)
        finally: os.close(fd)
        os.replace(partial,dest)
        dfd=os.open(dest.parent,os.O_RDONLY)
        try: os.fsync(dfd)
        finally: os.close(dfd)
    finally: partial.unlink(missing_ok=True)
    # Unverified snapshots never evict confirmed/maintenance backups.
    # Only our own timestamped regular files count toward retention; a stray
    # directory or link with a matching name must not break or skew pruning.
    try:
        stamped=[]
        for f in dest.parent.glob(f'*-{reason}.tar.gz'):
            if f==dest or f.is_symlink() or not re.fullmatch(r'\d{8}T\d{12}Z-'+re.escape(reason)+r'\.tar\.gz',f.name): continue
            try:
                st=f.stat()
            except OSError: continue  # vanished mid-prune; ignore
            if stat.S_ISREG(st.st_mode): stamped.append((st.st_mtime_ns,f.name,f))
        stamped.sort(reverse=True)
        for _,_,old in stamped[max(0,keep-1):]:
            try: old.unlink()
            except OSError: pass
    except OSError: pass  # retention must never fail a published backup
    return dest

def record_exit(normal):
    atomic(DATA/'last-exit','graceful\n' if normal else 'unverified\n')

RCON_RECONNECT_GRACE=15  # seconds a dropped console may take to reconnect during a stop


def _stat_line(path):
    try: st=path.lstat()
    except OSError: return str(path)+': missing'
    kind='dir' if stat.S_ISDIR(st.st_mode) else 'file' if stat.S_ISREG(st.st_mode) else 'other'
    if path.is_symlink(): kind+=' (symlink)'
    writable=os.access(path,os.W_OK)
    return f"{path}: {kind} uid={st.st_uid} gid={st.st_gid} mode={oct(stat.S_IMODE(st.st_mode))} writable_by_euid={writable} size={st.st_size}"

def _safe_text(value):
    # Names/keys come from migrated files; control/escape characters
    # must not reach the terminal or a pasted doctor report.
    return ''.join(c if c.isprintable() else '?' for c in str(value))[:120]

def migration_diagnostics():
    """Safe-to-paste checks for migrated PC data. Prints names/metadata only,
    never INI values (ServerPassword/ConsolePassword must not leak)."""
    print('euid:',os.geteuid(),'egid:',os.getegid())
    for path in (SAVED,SAVES,CONFIG,SAVED/'Logs',SETTINGS,ENGINE):
        print(_stat_line(path))
    if SAVES.is_dir():
        for f in sorted(SAVES.glob('*.savegame')):
            print('save:',_safe_text(f.name),'bytes=',f.stat().st_size if f.is_file() and not f.is_symlink() else 'not-regular',
                  'name_ok=',bool(SAVEGAME_NAME.fullmatch(f.name)))
        others=[f.name for f in SAVES.iterdir() if not f.name.endswith('.savegame')]
        if others: print('SaveGames non-savegame entries:',', '.join(_safe_text(x) for x in sorted(others)[:20]))
    # Stray client-side config copied with a whole PC Saved folder.
    cfg_root=SAVED/'Config'
    if cfg_root.is_dir():
        print('Saved/Config subdirs:',', '.join(_safe_text(d.name) for d in sorted(cfg_root.iterdir(),key=lambda d:d.name)) or '-')
        for stray in ('Windows','WindowsNoEditor'):
            if (cfg_root/stray).exists():
                print('Warning: Saved/Config/'+stray+' present (PC client config); the dedicated server reads Config/WindowsServer only; consider moving it aside')
    if SETTINGS.is_file():
        raw=read_small(SETTINGS)
        print('AstroServerSettings.ini encoding/line-endings:',
              'utf-16' if raw[:2] in (codecs.BOM_UTF16_LE,codecs.BOM_UTF16_BE) else 'utf-8',
              'CRLF' if b'\r\n' in raw else 'LF')
        text,_enc=ini_text(SETTINGS);active=False;keys=[]
        for line in text.splitlines():
            name=section_name(line)
            if name is not None: active=(name==SECTION.casefold());continue
            if active and '=' in line: keys.append(line.split('=',1)[0].strip())
        print('Settings keys (names only, password keys masked):',', '.join('(password)' if 'password' in k.casefold() else _safe_text(k) for k in keys) or '-')
        dup=sorted({k for k in keys if keys.count(k)>1})
        if dup: print('Warning: duplicate settings keys:',', '.join(_safe_text(k) for k in dup))
        def _one(key,default=''):
            try: return read_ini(SETTINGS,SECTION,key,default)
            except ValueError: return '(duplicate)'
        print('OwnerGuid:', 'set' if (_one('OwnerGuid') or '') not in ('','(duplicate)') else _one('OwnerGuid') or 'empty',
              '; DenyUnlistedPlayers:', _safe_text(_one('DenyUnlistedPlayers','(absent)')),
              '; PlayerProperties entries:', keys.count('PlayerProperties'))
    logs=SAVED/'Logs'
    print('Saved/Logs entries:', ', '.join(_safe_text(x) for x in sorted(f.name for f in logs.iterdir())[:20]) if logs.is_dir() else '(no directory)')

def _doctor_ddns(mode,fetch=None):
    # Configured vs fetched global IPv4.  Fetching happens only when
    # DDNS is enabled (doctor must not surprise-contact echo services);
    # `astro-local ddns check` fetches on demand.  Never prints tokens.
    import ddns as ddns_mod
    configured=read_ini(SETTINGS,SECTION,'PublicIP')
    try: cfg=ddns_mod.load_config()
    except ValueError as e:
        print('DDNS: ddns.toml invalid ('+str(e)+'); tracking disabled until fixed');return
    if cfg.get('insecure_permissions'):
        print('Warning: ddns.toml is group/other accessible; it may hold a Cloudflare token, chmod 0600 it')
    if mode=='local':
        print('DDNS: not applicable in local mode');return
    if not cfg['enabled']:
        print('DDNS: disabled (enable with configure --ddns; check on demand with: astro-local ddns check)');return
    fetched=(fetch or ddns_mod.fetch_public_ip)(cfg['check_urls'])
    cf='; Cloudflare record '+cfg['cloudflare']['record_name'] if cfg['cloudflare'] and cfg['cloudflare'].get('enabled',True) else ''
    if fetched is None:
        print(f"DDNS: enabled, every {cfg['interval_minutes']} min{cf}; configured {configured}; current global IPv4 could not be fetched (keeping configured address)")
    elif fetched==configured:
        print(f"DDNS: enabled, every {cfg['interval_minutes']} min{cf}; configured {configured}; fetched {fetched} (match)")
    else:
        pending=ddns_mod.read_pending()
        print(f"DDNS: enabled, every {cfg['interval_minutes']} min{cf}; configured {configured}; fetched {fetched} (DIFFERS; "
              +('restart pending, applied at next start)' if pending==fetched else 'will be applied when no player is online)'))

def doctor():
    name=preflight(False,promote=False)
    print('Configuration, directories and selected save policy: OK; world:',name)
    mode=network_mode();print('Network mode:',mode,'; PublicIP:',read_ini(SETTINGS,SECTION,'PublicIP'))
    for proto,port in (('udp',GAME_PORT),('tcp',CONSOLE_PORT)):
        try:
            rows=[line for name in (proto,proto+'6') if Path('/proc/net/'+name).exists() for line in Path('/proc/net/'+name).read_text().splitlines()[1:]]
            bound=any(int(row.split()[1].split(':')[-1],16)==port and (proto=='udp' or row.split()[3]=='0A') for row in rows)
            print(proto.upper(),port,'local socket present' if bound else 'not listening')
        except (OSError,ValueError,IndexError): print(proto.upper(),port,'not observable')
    _doctor_ddns(mode)
    migration_diagnostics()
    print('Update failure marker:',(DATA/'update.failed').exists())
    if (DATA/'import').is_dir() and not (DATA/'import').is_symlink():
        print('Note: data/import still holds the files used by import; delete it once the world is confirmed (backups do not include it)')
    if DATA.stat().st_mode & 0o077: print('Warning: data directory is group/other accessible; expected mode 0700')
    for name,allowed in (('last-exit',{'graceful','unverified'}),('last-save',{'observed','unverified'}),('registered',{'startup registration observed'})):
        print(name,read_marker(name,allowed) or 'not observed')
    print('Startup marker is an observation only'+(' (local mode: console answered, PlayFab skipped; verify joining from the LAN by direct IP:port)' if mode=='local' else '; verify live connections from LAN and WAN')+'.')

def restore(archive):
    """Restore only to an empty, offline instance, using the local backup format."""
    for target in (SETTINGS,SAVES,DATA/'world-policy',DATA/'launcher.toml',DATA/'network-mode'):
        reject_symlinks(target)
    # ddns.toml may hold a Cloudflare token from a previous life and is
    # deliberately not in backups; a restored volume must not silently
    # inherit it (or stale pending/diagnostic markers).
    for name in ('ddns.toml','ddns-pending-ip','wine-debug-next'):
        if (DATA/name).exists() or (DATA/name).is_symlink():
            raise ValueError('Restore requires a fresh data volume; move aside stale '+name+' first')
    if (DATA/'world-policy').exists() or (DATA/'network-mode').exists() or SETTINGS.exists() or any(SAVES.glob('*.savegame')):
        raise ValueError('Restore requires a fresh data volume, never overwrite live data')
    directories()
    with tempfile.TemporaryDirectory(dir=DATA,prefix='restore-') as tmp:
        stage=Path(tmp)
        free=shutil.disk_usage(DATA).free
        with tarfile.open(archive,'r:gz') as t:
            seen=set();total=0;count=0
            for m in t:  # stream: caps apply before the whole archive is read
                count+=1
                if count>100000: raise ValueError('Archive has too many members')
                parts=Path(m.name).parts
                if not parts or m.name.startswith('/') or '..' in parts or parts[0] not in ('Saved','world-policy','launcher.toml','network-mode') or not (m.isfile() or m.isdir()) or parts in seen:
                    raise ValueError('Unsafe or duplicate archive member')
                if parts[0]!='Saved' and (len(parts)!=1 or not m.isfile()): raise ValueError('Invalid archive metadata')
                seen.add(parts);total+=m.size
                if total>free:raise ValueError('Not enough space for restore')
                t.extract(m,stage,filter='data')
        for name in ('world-policy','launcher.toml'):
            if not (stage/name).is_file(): raise ValueError('Backup lacks '+name)
        ini=stage/'Saved/Config/WindowsServer/AstroServerSettings.ini'
        require_ip(read_ini(ini,SECTION,'PublicIP'),network_mode(stage)); name=safe_save(read_ini(ini,SECTION,'ActiveSaveFileDescriptiveName'))
        mode=read_small(stage/'world-policy',64).decode().strip()
        if mode not in ('existing','new'):raise ValueError('Invalid backup policy')
        if not any(valid_save_filename(f.name,name) and f.stat().st_size>0 for f in (stage/'Saved/SaveGames').glob('*.savegame')):raise ValueError('Backup lacks active world')
        # Validate all policy on staged files, before changing the destination.
        validate_tree(stage,stage/'Saved')
        if any(f.is_file() or f.is_symlink() for f in SAVED.rglob('*')):raise ValueError('Destination Saved directory is not empty')
        if (DATA/'launcher.toml').exists():raise ValueError('Destination launcher.toml already exists')
        (stage/'Saved').chmod(0o700)
        for entry in (stage/'Saved').rglob('*'):
            entry.chmod(0o700 if entry.is_dir() else 0o600)
        # Move the empty tree aside. Roll back ordinary I/O errors; a host crash
        # during commit still requires inspection of the retained staging/old tree.
        old=stage/'old-empty-saved';published=False;launcher_published=False;mode_published=False
        os.replace(SAVED,old)
        try:
            os.replace(stage/'Saved',SAVED);published=True
            os.replace(stage/'launcher.toml',DATA/'launcher.toml');launcher_published=True
            if (stage/'network-mode').is_file():
                os.replace(stage/'network-mode',DATA/'network-mode');mode_published=True
            atomic(DATA/'world-policy','existing\n')
            # Stale update state from a previous life must not block the
            # restored world or skip its first pre-update backup. The
            # maintenance flag is deliberately kept (operator-controlled).
            for name in ('update.failed','update.backed-up'):
                marker=DATA/name
                if marker.is_dir() and not marker.is_symlink(): marker.rmdir()  # empty dir only; non-empty still fails closed
                else: marker.unlink(missing_ok=True)
        except BaseException:
            (DATA/'world-policy').unlink(missing_ok=True)
            if mode_published: (DATA/'network-mode').unlink(missing_ok=True)
            if launcher_published: (DATA/'launcher.toml').unlink(missing_ok=True)
            if published: os.replace(SAVED,stage/'Saved')
            os.replace(old,SAVED)
            raise
    print('Restore complete; verify configuration and original world before starting.')
