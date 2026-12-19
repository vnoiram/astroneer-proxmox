"""Game install/update through Valve SteamCMD (anonymous, app 728470)."""
import os,re,shutil,signal,subprocess,tempfile,time
from pathlib import Path
from policy import DATA, atomic, backup, reject_symlinks

def steam_environment(cpuinfo=None):
    env=os.environ.copy()
    if cpuinfo is None:
        try: cpuinfo=Path('/proc/cpuinfo').read_text()
        except OSError: cpuinfo=''
    matches=re.findall(r'^cpu MHz\s*:\s*([0-9]+(?:\.[0-9]+)?)\s*$',cpuinfo,re.M)
    if not any(float(v)>0 for v in matches):
        env.setdefault('CPU_MHZ','1500.000')
    return env

def prepare_steam(dest):
    for d in (dest/'steamapps',DATA/'home/.steam',DATA/'home/.steam/sdk32',DATA/'home/.steam/sdk64'):
        reject_symlinks(d)
        d.mkdir(parents=True,exist_ok=True)

def refresh_sdk(steam):
    root=Path(steam).parent
    for bits in (32,64):
        src=root/f'linux{bits}/steamclient.so'
        if src.is_file():
            target=DATA/f'home/.steam/sdk{bits}/steamclient.so'
            reject_symlinks(target)
            fd,tmp=tempfile.mkstemp(dir=target.parent)
            os.close(fd)
            try:
                shutil.copyfile(src,tmp); os.replace(tmp,target)
            finally: Path(tmp).unlink(missing_ok=True)


ANSI=re.compile(r'\x1b\[[0-9;?]*[ -/]*[@-~]')

def succeeded(text,code):
    # Anchor outcomes to line starts so a quoted success line inside an error
    # message cannot win, and treat any later failure mentioning the app as
    # the final outcome even if its wording is not the classic Error! form.
    outcomes=[]
    # Real SteamCMD colours its lines: "\x1b[0mSuccess! App ..." must still match.
    text=ANSI.sub('',text)
    for line in text.splitlines():
        if re.match(r"\s*Success!? App '728470' (?:fully installed|already up to date)\.",line,re.I): outcomes.append(True)
        elif re.search(r"\b(?:error|failed|failure)\b[^\n]*728470|728470[^\n]*\b(?:error|failed|failure)\b",line,re.I): outcomes.append(False)
    return code==0 and bool(outcomes and outcomes[-1])

def run_steamcmd(cmd,timeout,cancel):
    """One SteamCMD run; returns (output, exit code). Output is bounded and echoed (tail only)."""
    with tempfile.TemporaryFile(mode='w+b') as log:
        proc=subprocess.Popen(cmd,stdout=log,stderr=subprocess.STDOUT,start_new_session=True,env=steam_environment())
        try:
            deadline=time.monotonic()+timeout
            while proc.poll() is None:
                if cancel(): raise RuntimeError('Update cancelled; explicit retry required')
                if time.monotonic()>=deadline: raise TimeoutError('SteamCMD timeout')
                if os.fstat(log.fileno()).st_size>64*1024*1024: raise RuntimeError('SteamCMD output exceeded 64 MiB; update blocked')
                time.sleep(.2)
        except BaseException:
            try: os.killpg(proc.pid,signal.SIGKILL)
            except ProcessLookupError: pass
            proc.wait();raise
        finally:
            size=os.fstat(log.fileno()).st_size
            log.seek(0);text=log.read().decode('utf-8',errors='replace')  # parse all; print tail only
            if size>256*1024: print('[SteamCMD output truncated; showing last 256 KiB]',flush=True)
            print(text[-256*1024:],end='',flush=True)
    return text,proc.returncode

def update(directory,timeout=1800,min_free=5*1024**3,cancel=lambda:False):
    dest=Path(directory)
    reject_symlinks(dest)
    if dest != DATA/'game': raise ValueError('SteamCMD destination must be the configured game directory')
    dest.mkdir(parents=True,exist_ok=True)
    marker=DATA/'update.failed'; atomic(marker,'SteamCMD update incomplete; explicit retry required\n')
    # Offline, before touching game files. Preserve one backup per retry series.
    before=DATA/'update.backed-up'
    reject_symlinks(before)
    if not before.exists():
        backup('pre-update');atomic(before,'yes\n')
    if shutil.disk_usage(dest).free<min_free: raise RuntimeError('Less than 5 GiB free after backup')
    steam=os.environ.get('STEAMCMD','/data/steamcmd/steamcmd.sh')
    # The executable must live inside the data volume; an environment override
    # pointing elsewhere is never a legitimate configuration here.
    if DATA not in Path(steam).parents: raise ValueError('STEAMCMD must be inside the data directory')
    reject_symlinks(Path(steam))
    if not Path(steam).is_file(): raise RuntimeError('SteamCMD executable missing: '+steam)
    prepare_steam(dest)
    cmd=[steam,'+@ShutdownOnFailedCommand','1','+@NoPromptForPassword','1','+@sSteamCmdForcePlatformType','windows','+force_install_dir',str(dest),'+login','anonymous','+app_update','728470','validate','+quit']
    text,code=run_steamcmd(cmd,timeout,cancel)
    if not succeeded(text,code) and 'Missing configuration' in ANSI.sub('',text):
        # A first install often fails once with "Missing configuration" until
        # SteamCMD has cached the app's info; the second run then installs.
        print('[SteamCMD reported missing configuration; retrying once]',flush=True)
        text,code=run_steamcmd(cmd,timeout,cancel)
    if not succeeded(text,code) or not (dest/'AstroServer.exe').is_file() or not (dest/'build.version').is_file(): raise RuntimeError('SteamCMD did not confirm installation; update blocked')
    refresh_sdk(steam)
    # The launcher checks build.version before it removes the marker.
    return True
