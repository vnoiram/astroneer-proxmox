"""A single private X display for the launcher and its Wine children."""
import contextlib, os, secrets, select, signal, struct, subprocess, tempfile, time
from pathlib import Path

@contextlib.contextmanager
def display(timeout=15, executable='Xvfb'):
    with tempfile.TemporaryDirectory(prefix='astro-x11-') as tmp:
        auth=Path(tmp)/'authority'
        # Xauthority FamilyWild entry, private cookie; no TCP listener.
        def field(v): return struct.pack('!H',len(v))+v
        auth.write_bytes(struct.pack('!H',65535)+field(b'')+field(b'')+field(b'MIT-MAGIC-COOKIE-1')+field(secrets.token_bytes(16)))
        auth.chmod(0o600)
        r,w=os.pipe(); proc=None
        try:
            proc=subprocess.Popen([executable,'-displayfd',str(w),'-screen','0','1024x768x24','-nolisten','tcp','-auth',str(auth)],pass_fds=(w,))
            os.close(w); w=None
            # Read until newline/deadline; a single read may return a partial number.
            buf=b''; deadline=time.monotonic()+timeout
            while b'\n' not in buf:
                remaining=deadline-time.monotonic()
                if remaining<=0 or not select.select([r],[],[],remaining)[0]: raise RuntimeError('Xvfb startup timed out')
                chunk=os.read(r,64)
                if not chunk: break
                buf+=chunk
            num=buf.strip()
            if not num.isdigit() or proc.poll() is not None: raise RuntimeError('Xvfb failed to create display')
            yield {**os.environ,'DISPLAY':':'+num.decode(),'XAUTHORITY':str(auth)},proc
        finally:
            os.close(r)
            if w is not None: os.close(w)
            if proc is not None and proc.poll() is None:
                proc.terminate()
                try:proc.wait(5)
                except subprocess.TimeoutExpired:proc.kill();proc.wait()

def _descendants(root_pid):
    # {pid: starttime} for root_pid and descendants (Linux /proc). The
    # launcher shares our process group for the interactive console, so
    # killpg is not an option; starttime guards against PID reuse.
    children={};starts={}
    for entry in Path('/proc').glob('[0-9]*/stat'):
        try:
            fields=entry.read_text().rsplit(')',1)[1].split()
            pid=int(entry.parent.name);children.setdefault(int(fields[1]),[]).append(pid);starts[pid]=fields[19]
        except (OSError,ValueError,IndexError): continue
    found={};stack=[root_pid]
    while stack:
        pid=stack.pop()
        if pid in starts: found[pid]=starts[pid]
        stack.extend(children.get(pid,[]))
    return found

def _start_time(pid):
    try: return Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()[19]
    except (OSError,ValueError,IndexError): return None

def _kill_pids(pids):
    for pid,start in pids.items():
        try:
            fields=Path(f'/proc/{pid}/stat').read_text().rsplit(')',1)[1].split()
            if fields[19]!=start: continue
            os.kill(pid,signal.SIGKILL)
        except (OSError,ValueError,IndexError): pass

def _kill_tree(root_pid):
    _kill_pids(_descendants(root_pid))

def run_launcher(cmd, timeout=200, pass_fds=()):
    """Forward stop only to the launcher, not Wine/Xvfb, so it can shut the game down over the console."""
    requested=False; child=None
    def handler(*_):
        nonlocal requested
        requested=True
    signals=[signal.SIGTERM,signal.SIGINT]+([signal.SIGPWR] if hasattr(signal,'SIGPWR') else [])
    old={s:signal.signal(s,handler) for s in signals}
    try:
        with display() as (env,x):
            if requested:return 1
            child=subprocess.Popen(cmd,env=env,pass_fds=pass_fds)
            stop_at=None; x_failed=False; seen={}; started=time.monotonic(); tick=0
            while child.poll() is None:
                # Snapshot descendants so exit cannot orphan them. Scan fast
                # at startup/stop, slower during steady state.
                if tick%5==0 or time.monotonic()-started<10 or requested:
                    seen.update(_descendants(child.pid))
                    seen={pid:start for pid,start in seen.items() if _start_time(pid)==start}
                tick+=1
                if x.poll() is not None:
                    x_failed=True; requested=True
                if requested and stop_at is None:
                    child.send_signal(signal.SIGTERM);stop_at=time.monotonic()
                if stop_at is not None and time.monotonic()-stop_at>timeout:
                    _kill_tree(child.pid);child.wait();return 1
                time.sleep(.02 if time.monotonic()-started<10 or requested else .1)
            # Launcher exit must not orphan Wine/SteamCMD (SteamCMD runs in
            # its own session): kill any snapshotted descendant still alive
            # before the caller releases the data lock.
            seen.pop(child.pid,None);_kill_pids(seen)
            return 1 if x_failed else (child.returncode if child.returncode>=0 else 128-child.returncode)
    finally:
        if child is not None and child.poll() is None:
            _kill_tree(child.pid);child.wait()
        for s,h in old.items():signal.signal(s,h)
