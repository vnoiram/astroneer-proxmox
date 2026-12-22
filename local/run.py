#!/usr/bin/env python3
"""Container entrypoint and offline maintenance; runs the kit's launcher."""
import argparse, collections, os, pathlib, secrets, shutil, signal, socket, sys, time
import policy as p
from headless import run_launcher

LAUNCHER = pathlib.Path(__file__).resolve().with_name('astro_launcher.py')
STEAM_BOOTSTRAP = pathlib.Path('/opt/steam-bootstrap')
RESTART_EXIT = 75             # the launcher asks for a new start (crash, schedule, unlisted, manual)
CRASH_LIMIT = 3               # crash restarts allowed within CRASH_WINDOW
CRASH_WINDOW = 3600
RESTART_REASONS = {'crash', 'scheduled', 'unlisted', 'manual', 'ddns'}
CONSOLE_SOCKET = os.environ.get('ASTRO_CONSOLE_SOCKET', '/tmp/astro-console.sock')


def launcher(action):
    # Parent holds the lock for the entire supervised run; the launcher inherits
    # it so a killed supervisor cannot immediately allow a concurrent update.
    with p.lock() as lockfile:
        marker = p.DATA / 'update.failed'
        if action == 'start' and marker.exists():
            raise RuntimeError('Previous update incomplete; run update offline')
        p.preflight(action == 'start')
        for n in ('registered', 'last-save', 'last-exit', 'restart-reason'):
            (p.DATA / n).unlink(missing_ok=True)
        if action == 'update':
            p.atomic(marker, 'Update requested; awaiting confirmed completion\n')
        steam = p.DATA / 'steamcmd/steamcmd.sh'
        for path in (steam,p.DATA/'wine',p.DATA/'home'):
            p.reject_symlinks(path)
        if not steam.is_file():
            # copytree follows symlinked subdirectories; refuse a planted link
            # that would redirect bootstrap files outside the steamcmd tree.
            if steam.parent.exists():
                for entry in steam.parent.rglob('*'):
                    if entry.is_symlink(): raise ValueError('Symlink in steamcmd tree: '+str(entry))
            shutil.copytree(STEAM_BOOTSTRAP, steam.parent, dirs_exist_ok=True)
        if not steam.is_file():
            raise RuntimeError('SteamCMD bootstrap missing steamcmd.sh')
        if not os.access(steam,os.X_OK):
            raise RuntimeError('SteamCMD bootstrap is not executable: '+str(steam))
        os.chdir(p.DATA)
        cmd = [sys.executable, '-s', str(LAUNCHER), action, '-c', str(p.DATA / 'launcher.toml')]
        # Both modes get the same private display and stop-signal supervision.
        code = run_launcher(cmd, pass_fds=(lockfile.fileno(),))
        if action == 'update':
            if code != 0 or marker.exists() or not all(
                (p.GAME / n).is_file() and (p.GAME / n).stat().st_size > 0
                for n in ('AstroServer.exe', 'build.version')
            ):
                p.atomic(marker, 'Update not confirmed; explicit retry required\n')
                print('Update not confirmed; start remains blocked.', file=sys.stderr)
                return code or 1
        elif code == RESTART_EXIT and p.read_marker('restart-reason', RESTART_REASONS) in RESTART_REASONS:
            return code  # markers were written by the launcher for this run
        else:
            # Exit 0 alone is not proof: require the registration and graceful
            # exit markers the launcher writes only on observed events.
            if code != 0 or p.read_marker('registered',{'startup registration observed'}) is None or p.read_marker('last-exit',{'graceful','unverified'}) != 'graceful':
                p.record_exit(False)
                print('Server exit not confirmed as graceful.', file=sys.stderr)
                return code or 1
        return code


def pause(seconds):
    """Sleep between runs; True when a stop signal arrived meanwhile."""
    stopped = False
    def stop(*_):
        nonlocal stopped
        stopped = True
    sigs = [signal.SIGTERM, signal.SIGINT] + ([signal.SIGPWR] if hasattr(signal, 'SIGPWR') else [])
    old = {s: signal.signal(s, stop) for s in sigs}
    try:
        deadline = time.monotonic() + seconds
        while not stopped and time.monotonic() < deadline: time.sleep(.1)
    finally:
        for s, h in old.items(): signal.signal(s, h)
    return stopped


def serve(clock=time.monotonic, wait=pause, start=lambda: launcher('start')):
    """Run the server; start it again when the launcher asks, with a limit on crash restarts."""
    crashes = collections.deque()
    while True:
        code = start()
        if code != RESTART_EXIT: return code
        reason = p.read_marker('restart-reason', RESTART_REASONS)
        if reason not in RESTART_REASONS: reason = 'crash'  # unknown or tampered marker: count it against the limit
        if reason == 'crash':
            now = clock()
            crashes.append(now)
            while crashes and now - crashes[0] > CRASH_WINDOW: crashes.popleft()
            if len(crashes) > CRASH_LIMIT:
                print(f'Server stopped unexpectedly {len(crashes)} times within {CRASH_WINDOW // 60} minutes; not restarting. Check the logs.', flush=True)
                return 1
            print(f'Server stopped unexpectedly; starting again in 30 s ({len(crashes)}/{CRASH_LIMIT} within the hour)', flush=True)
            delay = 30
        else:
            print(f'Restarting the server ({reason}) in 5 s', flush=True)
            delay = 5
        if wait(delay):
            # A stop request between runs: the last run already ended cleanly
            # (or as recorded), so leave as that run left the markers.
            return 0 if p.read_marker('last-exit', {'graceful', 'unverified'}) == 'graceful' else 1


def console(command, path=None, timeout=75):
    """Send one operator command to the running launcher and print its reply."""
    line = ' '.join(command).strip()
    if not line or len(line) > 1000 or any(ord(c) < 32 for c in line): raise ValueError('Give one console command, e.g. astro-local console savegame list')
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(path or CONSOLE_SOCKET)
    except OSError:
        s.close()
        raise RuntimeError('Server is not running (no console socket)') from None
    with s:
        s.sendall(line.encode() + b'\n')
        out = b''
        while True:
            chunk = s.recv(65536)
            if not chunk: break
            out += chunk
    print(out.decode('utf-8', 'replace'), end='')
    return 0


def netcheck(wait=3.0):
    """Offline: does a packet sent to PublicIP:7777 come back to this host (port forward + NAT loopback)?"""
    mode = p.network_mode()
    ip = p.require_ip(p.read_ini(p.SETTINGS, p.SECTION, 'PublicIP'), mode)
    token = secrets.token_bytes(16)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as rx, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as tx:
        try: rx.bind(('0.0.0.0', p.GAME_PORT))
        except OSError: raise RuntimeError('UDP 7777 is in use; stop the server before netcheck') from None
        rx.settimeout(.5)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            tx.sendto(token, (ip, p.GAME_PORT))
            try:
                data, _ = rx.recvfrom(64)
                if data == token:
                    print(f'OK: a UDP packet sent to {ip}:{p.GAME_PORT} came back to this server'+(' (local mode: this only proves the LAN address reaches this host; test joining from another LAN client).' if mode=='local' else ' (port forwarding and NAT loopback work).'))
                    return 0
            except socket.timeout: pass
    if mode=='local':
        print(f'No packet came back from {ip}:{p.GAME_PORT}. In local mode the configured LAN IPv4 must be an address of this host/container; '
              'check the CT/container address and that UDP 7777 is allowed from the LAN.')
    else:
        print(f'No packet came back from {ip}:{p.GAME_PORT}. Either the router does not forward UDP 7777 here, or it has no NAT loopback '
              '(then players on your own LAN must use the LAN address). Test from outside your network to tell which.')
    return 1


def ddns_command(action):
    """`astro-local ddns check|apply`: compare ini PublicIP with the
    current global IPv4.  check only reports (exit 1 on difference or
    fetch failure); apply rewrites the ini offline (server stopped,
    lock held) and updates Cloudflare when configured."""
    import ddns as ddns_mod
    mode=p.network_mode()
    if mode=='local':
        print('Local mode: PublicIP is the LAN IPv4; DDNS does not apply.');return 1
    cfg=ddns_mod.load_config()
    configured=p.require_ip(p.read_ini(p.SETTINGS,p.SECTION,'PublicIP'),mode)
    fetched=ddns_mod.fetch_public_ip(cfg['check_urls'])
    print('Configured PublicIP:',configured)
    print('Fetched global IPv4:',fetched or 'could not be fetched')
    print('DDNS tracking:','enabled' if cfg['enabled'] else 'disabled (configure --ddns to enable)')
    if fetched is None: return 1
    if fetched==configured and action=='check':
        print('Match; nothing to do.');return 0
    if fetched!=configured: print('DIFFERS.')
    if action=='check': return 1
    with p.lock():
        # Re-fetch under the lock: the address (or a concurrent
        # configure) may have changed since the unlocked fetch.
        fetched=ddns_mod.fetch_public_ip(cfg['check_urls'])
        if fetched is None:
            print('Fetched global IPv4: could not be fetched',file=sys.stderr);return 1
        configured=p.require_ip(p.read_ini(p.SETTINGS,p.SECTION,'PublicIP'),mode)
        if fetched!=configured:
            p.reject_symlinks(p.SETTINGS)
            p.update_ini(p.SETTINGS,p.SECTION,{'PublicIP':fetched})
            print('PublicIP updated to',fetched,'(takes effect at next start)')
        else:
            print('Match; ini unchanged.')
        ddns_mod.clear_pending()
    if cfg['cloudflare'] and cfg['cloudflare'].get('enabled',True):
        try:
            ddns_mod.update_cloudflare(cfg['cloudflare'],fetched)
            print('Cloudflare DNS',cfg['cloudflare']['record_name'],'updated to',fetched)
        except ValueError as e:
            print(str(e),file=sys.stderr);return 1
    return 0

def wait_offline():
    # Signal handler only sets a flag; polling avoids a lost wakeup or handler lock.
    stopped=False
    def stop(*_):
        nonlocal stopped
        stopped=True
    for sig in (signal.SIGTERM,signal.SIGINT,signal.SIGPWR):
        signal.signal(sig,stop)
    print('Offline maintenance mode; use astro-local configure/update/backup via exec.',flush=True)
    while not stopped: time.sleep(.1)

def mounted_data(path, mountinfo=None):
    if mountinfo is None: mountinfo=pathlib.Path('/proc/self/mountinfo').read_text()
    return any(len(line.split())>4 and line.split()[4]==str(path) for line in mountinfo.splitlines())

def main():
    os.umask(0o077)
    if (os.getuid(),os.getgid(),os.geteuid(),os.getegid()) != (10000,10000,10000,10000) or any(g!=10000 for g in os.getgroups()):
        raise RuntimeError('Run only as UID/GID 10000 with no extra groups; check OCI USER and pct exec setpriv --clear-groups')
    a=argparse.ArgumentParser();sub=a.add_subparsers(dest='cmd',required=True)
    c=sub.add_parser('configure');c.add_argument('--public-ip',required=True);c.add_argument('--owner',required=True);c.add_argument('--name',default='ASTRONEER-3');c.add_argument('--save',default='SAVE_1');c.add_argument('--new-world',action='store_true');c.add_argument('--local',action='store_true',help='LAN-only mode: --public-ip is this host/container private LAN IPv4 (no port forwarding)')
    c.add_argument('--ddns',action='store_true',default=None,help='track a dynamic global IPv4 and restart (when empty) after it changes')
    c.add_argument('--no-ddns',action='store_false',dest='ddns',help='disable dynamic global IPv4 tracking')
    c.add_argument('--ddns-interval-minutes',type=int,default=None,help='DDNS check interval (default 10)')
    c.add_argument('--ddns-check-url',action='append',default=None,help='https plain-text IP echo URL (repeatable; replaces the defaults)')
    for cmd in ('run','update','backup','doctor','password','maintenance','netcheck'):sub.add_parser(cmd)
    k=sub.add_parser('console');k.add_argument('command',nargs='+')
    d=sub.add_parser('ddns');d.add_argument('action',choices=('check','apply'))
    r=sub.add_parser('restore');r.add_argument('archive')
    i=sub.add_parser('import');i.add_argument('folder')
    args=a.parse_args()
    if args.cmd=='console':return console(args.command)
    if p.DATA == pathlib.Path('/data') and not mounted_data(p.DATA):
        if args.cmd in ('run','maintenance'):
            print('Separate /data mount missing; game will not start.',flush=True)
            return wait_offline()
        raise RuntimeError('Separate /data mount missing; refusing operation')
    if args.cmd=='ddns':return ddns_command(args.action)
    if args.cmd=='run' and not os.access(p.DATA,os.R_OK|os.W_OK|os.X_OK):
        print('Data volume not accessible; repair ownership inside CT before restarting.',flush=True)
        return wait_offline()
    if args.cmd=='maintenance' or (args.cmd=='run' and ((p.DATA/'maintenance').exists() or not (p.DATA/'world-policy').exists())):
        return wait_offline()
    if args.cmd=='run':return serve()
    elif args.cmd=='update':return launcher('update')
    elif args.cmd=='doctor':p.doctor()
    elif args.cmd=='netcheck':
        with p.lock():return netcheck()
    elif args.cmd=='password':
        p.reject_symlinks(p.SETTINGS)
        password=p.read_ini(p.SETTINGS,p.SECTION,'ServerPassword')
        if not password: raise ValueError('Server password not configured')
        print(password)
    elif args.cmd=='configure':
        with p.lock():p.configure(args.public_ip,args.owner,args.name,args.save,args.new_world,args.local,ddns=args.ddns,ddns_interval=args.ddns_interval_minutes,ddns_urls=args.ddns_check_url)
    elif args.cmd=='restore':
        with p.lock():p.restore(args.archive)
    elif args.cmd=='import':
        with p.lock():p.import_world(args.folder)
    elif args.cmd=='backup':
        with p.lock():
            p.directories();normal=p.read_marker('last-exit',{'graceful','unverified'})=='graceful';saved=p.read_marker('last-save',{'observed','unverified'})=='observed'
            result=p.backup('confirmed-stop' if normal and saved else 'unverified')
            if result is None:
                print('No save files; no backup created.',file=sys.stderr);return 1
            print(result)
def cli():
    try:sys.exit(main())
    except (OSError,ValueError,RuntimeError,p.tarfile.TarError,EOFError) as e:sys.exit(str(e))

if __name__=='__main__':
    cli()
