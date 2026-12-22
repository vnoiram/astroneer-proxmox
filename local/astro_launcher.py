#!/usr/bin/env python3
"""The kit's own ASTRONEER dedicated server launcher (Linux, Wine).

Started by run.py inside the private Xvfb display with the data lock held:
  astro_launcher.py update -c /data/launcher.toml
  astro_launcher.py start  -c /data/launcher.toml
Standard library only. Behaviour was designed with AstroTuxLauncher as a
reference; no code from it is used.
"""
import argparse, collections, datetime as dt, hashlib, json, logging, os, queue, re, shlex, shutil, signal, socket, struct, subprocess, sys, threading, time, tomllib, zoneinfo
from pathlib import Path
import policy as p
import ddns as ddns_mod
import local_steam
from astro_console import Console, ConsoleError, CATEGORIES, SETTABLE
from playfab_client import PlayFab, PlayFabError

LOG=logging.getLogger('astro')
EXE='AstroServer.exe'

REGISTRATION_TIMEOUT=600     # whole wait for the game's own lobby registration
LOCAL_READY_TIMEOUT=180  # local mode: PlayFab is skipped; wait only for process + management console
REGISTRATION_SETTLE=15       # a lobby seen sooner after launch is not trusted yet
POLL_BACKOFF_MAX=30          # PlayFab error backoff ceiling (seconds)
LOGIN_TRIES=5
TICKET_REFRESH=3600
LOBBY_CHECK=300              # how often a running server's lobby is looked up
STOP_DEADLINE=90             # graceful stop budget before the Wine processes are killed
RCON_RECONNECT_GRACE=p.RCON_RECONNECT_GRACE
SAVE_CONFIRM=25
WINESERVER_KILL=15
RESTART_EXIT=75              # exit code that asks run.py to start the server again
UNLISTED_RESTART_CHECKS=2    # consecutive lobby checks without our lobby before a restart
CONSOLE_STALE_RESTART=1800   # a due restart stops waiting after this long without a console refresh
CONSOLE_SOCKET=os.environ.get('ASTRO_CONSOLE_SOCKET','/tmp/astro-console.sock')
CONSOLE_REPLY_TIMEOUT=60

class LaunchError(Exception):
    """Start or update cannot continue."""

# ---------------------------------------------------------------- settings

def load_settings(path):
    try: document=tomllib.loads(p.read_small(Path(path),1024*1024).decode())
    except (OSError,UnicodeDecodeError,tomllib.TOMLDecodeError) as e: raise LaunchError('launcher.toml unreadable: '+type(e).__name__) from None
    cfg=document.get('launcher')
    if not isinstance(cfg,dict): raise LaunchError('launcher.toml must contain a [launcher] table')
    # Same values the configure step writes; anything else is refused, not
    # obeyed. Paths are fixed: the launcher always uses the data volume layout.
    fixed={'AutoUpdateServer':False,'CheckNetwork':False,'OverwritePublicIP':False,'DisableEncryption':False,
           'AstroServerPath':'/data/game','WinePrefixPath':'/data/wine','LogPath':'/data/logs'}
    for key,value in fixed.items():
        if key in cfg and ((cfg[key] is not value) if isinstance(value,bool) else (cfg[key]!=value)):
            raise LaunchError('Unsupported launcher setting: '+key)
    def number(key,default,low,high,kinds=(int,float)):
        v=cfg.get(key,default)
        if isinstance(v,bool) or not isinstance(v,kinds) or not low<=v<=high: raise LaunchError('Invalid launcher setting: '+key)
        return v
    def flag(key,default):
        v=cfg.get(key,default)
        if not isinstance(v,bool): raise LaunchError('Invalid launcher setting: '+key)
        return v
    debug=flag('LogDebugMessages',False)
    every=number('AutoRestartEveryHours',0,0,168)
    if 0<every<0.1: raise LaunchError('Invalid launcher setting: AutoRestartEveryHours')
    at=cfg.get('AutoRestartAt','')
    if not isinstance(at,str) or (at and not re.fullmatch(r'([01]\d|2[0-3]):[0-5]\d',at)): raise LaunchError('Invalid launcher setting: AutoRestartAt (use HH:MM)')
    backup_every=number('BackupIntervalMinutes',60,0,1440,(int,))
    zone=cfg.get('TimeZone','')
    if not isinstance(zone,str): raise LaunchError('Invalid launcher setting: TimeZone')
    tz=None
    if zone:
        if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_+-]*(/[A-Za-z0-9_+-]+)*',zone): raise LaunchError('Invalid launcher setting: TimeZone (e.g. "Asia/Tokyo")')
        try: tz=zoneinfo.ZoneInfo(zone)
        except (zoneinfo.ZoneInfoNotFoundError,ValueError,OSError): raise LaunchError('Unknown TimeZone: '+zone) from None
    settings=p.SETTINGS;engine=p.ENGINE
    # DDNS is opt-in and public-mode only.  A malformed ddns.toml must
    # not stop the server: warn and run without tracking (doctor and
    # `astro-local ddns check` surface the error).
    ddns_cfg=None
    try:
        loaded=ddns_mod.load_config()
        if loaded.get('insecure_permissions'):
            LOG.warning('ddns.toml is group/other accessible; it may hold a Cloudflare token, chmod 0600 it')
        if loaded['enabled']: ddns_cfg=loaded
    except ValueError as e:
        LOG.warning('DDNS disabled: %s',e)
    port=int(p.read_ini(engine,'URL','Port') or p.GAME_PORT)
    mode=p.network_mode()  # read once: IP validation and local_mode must agree
    return {
        'wine_boot_timeout':number('WineBootTimeout',120,10,600,(int,)),
        'playfab_interval':number('PlayfabAPIInterval',2,0.5,60),
        'status_interval':number('ServerStatusInterval',3,1,60),
        'debug':debug,
        'restart_on_crash':flag('AutoRestartOnCrash',True),
        'restart_every_hours':every,
        'restart_at':at,
        'time_zone':tz,
        'restart_unlisted':flag('RestartWhenUnlisted',True),
        'backup_minutes':backup_every,
        'backup_keep':number('BackupKeepCount',72,1,1000,(int,)),
        'public_ip':p.require_ip(p.read_ini(settings,p.SECTION,'PublicIP'),mode),
        'local_mode':mode=='local',
        'ddns':None if mode=='local' else ddns_cfg,
        'port':port,
        'console_port':int(p.read_ini(settings,p.SECTION,'ConsolePort') or p.CONSOLE_PORT),
        'console_password':p.read_ini(settings,p.SECTION,'ConsolePassword') or '',
        'server_guid':p.field(p.read_ini(settings,p.SECTION,'ServerGuid')),
    }

# ---------------------------------------------------------------- logging and events

def setup_logging(debug):
    LOG.setLevel(logging.DEBUG);LOG.propagate=False
    fmt=logging.Formatter('[%(asctime)s] [%(levelname)s] %(message)s','%Y-%m-%d %H:%M:%S')
    console=logging.StreamHandler(sys.stdout);console.setLevel(logging.DEBUG if debug else logging.INFO);console.setFormatter(fmt)
    LOG.addHandler(console)
    logs=p.DATA/'logs'
    try:
        p.reject_symlinks(logs);logs.mkdir(mode=0o700,exist_ok=True)
        stamp=dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
        fd=os.open(logs/f'launcher-{stamp}-{os.getpid()}.log',os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        handler=logging.StreamHandler(os.fdopen(fd,'a',encoding='utf-8'));handler.setLevel(logging.DEBUG if debug else logging.INFO);handler.setFormatter(fmt)
        LOG.addHandler(handler)
        old=sorted(f for f in logs.glob('launcher-*.log') if f.is_file() and not f.is_symlink())
        for f in old[:-10]: f.unlink(missing_ok=True)
    except (OSError,ValueError) as e:
        LOG.warning('File log unavailable: %s',type(e).__name__)

MESSAGES={
    'start':'Server started (build {build})',
    'registered':'Server listed with PlayFab (lobby {lobby})',
    'local_ready':'Server ready in local mode (PlayFab skipped; join {endpoint} directly)',
    'shutdown':'Server shutting down',
    'stopped':'Server stopped gracefully',
    'crash':'Server process ended unexpectedly (exit {code})',
    'player_join':"Player '{name}' ({guid}) joined",
    'player_leave':"Player '{name}' ({guid}) left",
    'save':"Game saved ('{save}')",
    'savegame_change':"Active save changed to '{save}'",
    'command':'Console command: {command}',
    'lobby_missing':'Lobby no longer listed with PlayFab',
    'lobby_back':'Lobby listed with PlayFab again',
    'restart':'Restarting the server ({reason})',
    'backup':'Backup written ({file})',
    'ddns_change':'Global IPv4 changed {old} -> {new}; restart when no player is online',
}

class _Capture(logging.Handler):
    """Collects the log lines one console command produces, for its reply."""
    def __init__(self):
        super().__init__(logging.INFO);self.lines=[];self.thread=threading.get_ident()
    def emit(self,record):
        # Only the thread running the command: other threads' lines are not its reply.
        if record.thread==self.thread: self.lines.append(record.getMessage())

class Events:
    """Local notifications: the log plus /data/logs/events.jsonl. Nothing leaves the host."""
    def __init__(self,path=None,limit=5*1024*1024):
        self.path=path or p.DATA/'logs/events.jsonl';self.limit=limit
    def emit(self,kind,**fields):
        LOG.info(MESSAGES.get(kind,kind).format_map(collections.defaultdict(str,fields)))
        record={'time':dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds'),'event':kind,**fields}
        try:
            p.reject_symlinks(self.path)
            if self.path.is_file() and self.path.stat().st_size>self.limit: os.replace(self.path,self.path.with_suffix('.jsonl.1'))
            fd=os.open(self.path,os.O_WRONLY|os.O_CREAT|os.O_APPEND|os.O_NOFOLLOW,0o600)
            with os.fdopen(fd,'a',encoding='utf-8') as f: f.write(json.dumps(record,ensure_ascii=False)+'\n')
        except (OSError,ValueError): pass  # the log line above is the notification of record

# ---------------------------------------------------------------- installation

def build_version(game=None):
    f=(game or p.GAME)/'build.version'
    try: line=p.read_small(f,4096).decode('utf-8','replace').splitlines()[0].strip()
    except (OSError,ValueError,IndexError): return None
    return line if line and line.isprintable() else None

def installed(game=None):
    game=game or p.GAME
    exe=game/EXE
    return exe.is_file() and not exe.is_symlink() and exe.stat().st_size>0 and build_version(game) is not None

def update_game(cancel):
    """SteamCMD install/update; clears the failure marker only on a confirmed result."""
    local_steam.update(p.GAME,cancel=cancel)
    if not installed(): raise LaunchError('SteamCMD did not produce AstroServer.exe and build.version')
    for name in ('update.failed','update.backed-up'): (p.DATA/name).unlink(missing_ok=True)
    LOG.info('Game files ready (build %s)',build_version())

# ---------------------------------------------------------------- schedule

def next_restart_time(now,every_hours,at,tz=None):
    """Epoch seconds of the next scheduled restart, or None. `at` is HH:MM in `tz` (the
    container's local time when None). With `at` alone the restart is daily at that time;
    with both, every `every_hours` lined up on it. Never within a minute of starting."""
    if not every_hours and not at: return None
    if not at: return now+every_hours*3600
    hour,minute=map(int,at.split(':'))
    local=dt.datetime.fromtimestamp(now,tz) if tz else dt.datetime.fromtimestamp(now).astimezone()
    if not every_hours:
        day=local.date()
        while True:  # by calendar day, so a clock change keeps the wall-clock time
            when=dt.datetime.combine(day,dt.time(hour,minute),local.tzinfo if tz else None)
            stamp=when.timestamp() if tz else when.astimezone().timestamp()
            if stamp>now+60: return stamp
            day+=dt.timedelta(days=1)
    step=every_hours*3600
    base=local.replace(hour=hour,minute=minute,second=0,microsecond=0).timestamp()
    while base>now: base-=step
    while base<=now+60: base+=step
    return base

# ---------------------------------------------------------------- server

class Server:
    def __init__(self,settings,playfab=None,events=None,console=None,wine=None,wineserver=None):
        self.s=settings
        self.playfab=playfab if playfab is not None else (None if settings.get('local_mode') else PlayFab())
        self.events=events or Events()
        self.console=console or Console(settings['console_port'],settings['console_password'])
        self.wine=wine or shutil.which('wine');self.wineserver=wineserver or shutil.which('wineserver')
        if not self.wine or not self.wineserver: raise LaunchError('wine/wineserver not found on PATH')
        self.game_id=f"{settings['public_ip']}:{settings['port']}"
        self.state='off';self.process=None;self.lobby=None;self.build=None
        self.stop=threading.Event();self.commands=queue.Queue()
        self.stop_at=None;self.console_lost_at=None;self.shutdown_sent=False;self.shutdown_announced=False
        self.output=collections.deque(maxlen=40);self.game_log_path=None
        self.stats=None;self.players=None;self.save_list=None;self.last_status=None;self.last_lobby_check=None;self.lobby_missing=False
        self.restart_reason=None;self.unlisted_checks=0;self.restart_postponed=False
        self.next_restart=next_restart_time(time.time(),settings.get('restart_every_hours',0),settings.get('restart_at',''),settings.get('time_zone'))
        self.next_backup=None;self.console_server=None
        self.ddns=settings.get('ddns');self.next_ddns_check=None
        self.ddns_pending=None;self.ddns_postponed=False;self._ddns_result=None;self._ddns_thread=None
        self._ddns_thread_started=None;self._ddns_generation=0
        self.last_refresh_ok=None;self.started_wall=None;self.wine_debug_used=False
        self.running_since=None;self.stale_restart_warned=False;self.ddns_unwritable=None;self.ddns_unwritable_warned=False

    # ---- environment

    def env(self):
        e=os.environ.copy();e['WINEPREFIX']=str(p.DATA/'wine')
        # Normal operation is silent (WINEDEBUG=-all from the wrapper). For
        # diagnosis only: ASTRO_WINEDEBUG overrides it, and after a silent
        # unexpected end (no stdout/stderr, no game log) the launcher leaves
        # a one-shot marker so the next start keeps Wine errors in game-*.log.
        override=os.environ.get('ASTRO_WINEDEBUG','')
        if override and re.fullmatch(r'[A-Za-z0-9+,=_-]{1,128}',override):
            e['WINEDEBUG']=override
        elif (p.DATA/'wine-debug-next').is_file() and not (p.DATA/'wine-debug-next').is_symlink():
            e['WINEDEBUG']='err+all,fixme-all'
        else:
            e.setdefault('WINEDEBUG','-all')
        return e

    def wineboot(self):
        """Create or refresh the Wine prefix within WineBootTimeout. Output is drained, never left in a pipe."""
        p.reject_symlinks(p.DATA/'wine')
        try:
            r=subprocess.run([self.wine,'wineboot','--init'],env=self.env(),cwd=p.GAME,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=self.s['wine_boot_timeout'],check=False)
        except subprocess.TimeoutExpired:
            raise LaunchError('wineboot did not finish within WineBootTimeout') from None
        if r.returncode!=0:
            LOG.debug('wineboot output: %s',r.stdout[-4000:].decode('utf-8','replace'))
            raise LaunchError(f'wineboot failed (exit {r.returncode})')

    def kill(self):
        """End every process in our Wine prefix (wineserver -k), bounded."""
        try:
            k=subprocess.Popen([self.wineserver,'-k'],env=self.env(),stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            try: k.wait(WINESERVER_KILL)
            except subprocess.TimeoutExpired: k.kill();k.wait()
        except OSError as e: LOG.warning('wineserver -k failed: %s',type(e).__name__)
        if self.process is not None and self.process.poll() is None:
            self.process.kill()
            try: self.process.wait(10)
            except subprocess.TimeoutExpired: pass
        self.console.close();self.state='off'
        self.close_console_socket()

    # ---- PlayFab

    def ensure_ticket(self):
        if self.s.get('local_mode'): return
        age=self.playfab.ticket_age()
        if age is not None and age<TICKET_REFRESH: return
        for attempt in range(1,LOGIN_TRIES+1):
            try:
                self.playfab.login(self.s['server_guid']);return
            except PlayFabError as e:
                LOG.warning('PlayFab login attempt %d/%d failed: %s',attempt,LOGIN_TRIES,e)
                if attempt<LOGIN_TRIES and self.stop.wait(min(10,2*attempt)): break
        raise LaunchError('PlayFab login failed')

    def remove_stale_lobbies(self):
        """Lobbies still listed for our IP:port are from an earlier run; remove them and remember their IDs."""
        if self.s.get('local_mode'): return set()
        old=[g['LobbyID'] for g in self.playfab.lobbies(self.game_id)]
        for lobby in old:
            if not self.playfab.deregister(lobby): LOG.warning('Stale lobby %s may still be listed',lobby)
        if old: LOG.info('Removed %d stale lobby listing(s) for %s',len(old),self.game_id)
        return set(old)

    # ---- process

    def open_game_log(self):
        """Always keep the game's stdout/stderr in /data/logs/game-*.log.

        It used to go only to LOG.debug, and LogDebugMessages is forced off by
        policy, so a game that quit by itself left no trace at all."""
        logs=p.DATA/'logs'
        try:
            p.reject_symlinks(logs);logs.mkdir(mode=0o700,exist_ok=True)
            stamp=dt.datetime.now(dt.timezone.utc).strftime('%Y%m%dT%H%M%SZ')
            path=logs/f'game-{stamp}-{os.getpid()}.log'
            fd=os.open(path,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            old=sorted(f for f in logs.glob('game-*.log') if f.is_file() and not f.is_symlink())
            for f in old[:-10]: f.unlink(missing_ok=True)
            self.game_log_path=path
            return os.fdopen(fd,'w',encoding='utf-8')
        except (OSError,ValueError) as e:
            LOG.warning('Game output log unavailable: %s',type(e).__name__);return None

    def start_process(self):
        exe=p.GAME/EXE
        p.reject_symlinks(exe)
        game_log=self.open_game_log()
        if self.game_log_path is not None:
            LOG.info('Game stdout/stderr: %s (game log file: %s)',self.game_log_path,p.SAVED/'Logs')
        env=self.env();self.started_wall=time.time()
        self.wine_debug_used=env.get('WINEDEBUG') not in (None,'-all')
        if self.wine_debug_used:
            LOG.info('Wine diagnostics on for this start: WINEDEBUG=%s',env['WINEDEBUG'])
            (p.DATA/'wine-debug-next').unlink(missing_ok=True)  # one-shot
        self.process=subprocess.Popen([self.wine,str(exe),'-log'],env=env,cwd=p.GAME,stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
        threading.Thread(target=self._pump,args=(self.process.stdout,game_log),daemon=True).start()

    GAME_LOG_CAP=16*1024*1024
    def _pump(self,stream,game_log=None):
        written=0;capped=False
        try:
            for raw in iter(stream.readline,b''):
                line=raw.decode('utf-8','replace').rstrip()
                self.output.append(line);LOG.debug('[game] %s',line)
                if game_log is not None:
                    # Wine diagnostics can flood: cap the file, keep draining.
                    if written>=self.GAME_LOG_CAP:
                        if not capped:
                            capped=True
                            try: game_log.write('[game log truncated at cap; further output discarded]\n');game_log.flush()
                            except OSError: game_log=None
                        continue
                    try:
                        game_log.write(line+'\n');game_log.flush();written+=len(line)+1
                    except OSError: game_log=None
        finally:
            if game_log is not None:
                try: game_log.close()
                except OSError: pass

    def game_log_candidates(self):
        """Where UE/Wine may actually write the game log. The expected place is
        Astro/Saved/Logs, but a migrated/odd layout can put it in the Wine
        prefix AppData, next to the shipping exe, or in Saved/Crashes."""
        roots=[p.SAVED/'Logs',p.SAVED/'Crashes',p.GAME,p.GAME/'Astro/Binaries/Win64']
        wine=p.DATA/'wine/drive_c/users'
        try:
            roots += [d/'AppData/Local/Astro/Saved/Logs' for d in wine.iterdir() if d.is_dir() and not d.is_symlink()]
        except OSError: pass
        found=[]
        for root in roots:
            try:
                p.reject_symlinks(root)
                if root.is_dir():
                    found += [f for f in root.rglob('*.log') if f.is_file() and not f.is_symlink()]
            except (OSError,ValueError): continue
        return found

    def dump_game_file_log(self,lines=30):
        """On an unexpected end, copy the tail of the game's own log into the
        launcher log: the game often writes its quit reason there and nothing
        to stdout. Returns True when a log file was found."""
        candidates=self.game_log_candidates()
        if self.started_wall is not None:
            # A log from a previous run must not mask this run's silent
            # end (it also suppressed the one-shot Wine diagnostics).
            fresh=[]
            for c in candidates:
                try:
                    if c.stat().st_mtime>=self.started_wall-5: fresh.append(c)
                except OSError: pass
            candidates=fresh
        if not candidates:
            logs=p.SAVED/'Logs'
            state='missing' if not logs.exists() else 'not a directory' if not logs.is_dir() else 'empty'
            LOG.warning('No game log file found (checked %s [%s], Saved/Crashes, game dir, Wine prefix AppData)',logs,state)
            try:
                newest=sorted((f for f in p.SAVED.rglob('*') if f.is_file() and not f.is_symlink()),
                              key=lambda f:f.stat().st_mtime_ns,reverse=True)[:10]
                for f in newest: LOG.warning('[saved] %s (%d bytes)',f.relative_to(p.SAVED),f.stat().st_size)
            except (OSError,ValueError): pass
            return False
        try:
            newest=max(candidates,key=lambda f:f.stat().st_mtime_ns)
            with os.fdopen(os.open(newest,os.O_RDONLY|os.O_NOFOLLOW),'rb') as fh:
                fh.seek(0,os.SEEK_END);size=fh.tell();fh.seek(max(0,size-65536))
                tail=fh.read().decode('utf-8','replace').splitlines()[-lines:]
            LOG.warning('Last %d lines of %s:',len(tail),newest)
            for line in tail: LOG.warning('[gamelog] %s',line)
            return True
        except (OSError,ValueError) as e:
            LOG.warning('Game log file unreadable: %s',type(e).__name__);return False

    # ---- console helpers

    def connect_console(self):
        if self.console.connected: return True
        if self.console.open():
            LOG.debug('Console connected');return True
        return False

    def refresh(self):
        """Read statistics, players and saves. Returns True when all three replies were usable."""
        try:
            stats=self.console.statistics();players=self.console.players();games=self.console.games()
        except ConsoleError as e:
            LOG.debug('Status read failed: %s',e);return False
        old_players,old_games=self.players,self.save_list
        self.stats,self.players,self.save_list=stats,players,games
        self.last_refresh_ok=time.monotonic()
        if old_players is not None: self.compare(old_players,old_games)
        return True

    def compare(self,old_players,old_games):
        def online(rows): return {r.get('playerGuid'):r.get('playerName') for r in rows if r.get('inGame') is True}
        before,after=online(old_players),online(self.players)
        for guid in sorted(set(after)-set(before),key=str): self.events.emit('player_join',name=after[guid],guid=guid)
        for guid in sorted(set(before)-set(after),key=str): self.events.emit('player_leave',name=before[guid],guid=guid)
        def active(g):
            name=(g or {}).get('activeSaveName')
            date=next((x.get('date') for x in (g or {}).get('gameList',[]) if isinstance(x,dict) and x.get('name')==name),None)
            return name,date
        (n0,d0),(n1,d1)=active(old_games),active(self.save_list)
        if n1 and n1!=n0: self.events.emit('savegame_change',save=n1)
        elif n1 and d1!=d0: self.events.emit('save',save=n1)

    def find_player(self,who):
        for row in self.players or []:
            if who in (row.get('playerName'),row.get('playerGuid')): return row
        return None

    # ---- registration

    def register(self,old,timeout=None):
        timeout=REGISTRATION_TIMEOUT if timeout is None else timeout
        started=time.monotonic();deadline=started+timeout;interval=self.s['playfab_interval'];backoff=interval
        LOG.info('Waiting for the server to list itself with PlayFab (up to %d s)',timeout)
        while True:
            if self.stop.is_set(): return False
            if self.process.poll() is not None:
                LOG.error('Server process ended before registration (exit %s)',self.process.returncode);return False
            now=time.monotonic()
            if now>=deadline: LOG.error('Registration not observed within %d s',timeout);return False
            try:
                fresh=[g['LobbyID'] for g in self.playfab.lobbies(self.game_id) if g['LobbyID'] not in old]
                backoff=interval
            except PlayFabError as e:
                LOG.debug('Registration lookup failed: %s',e)
                backoff=min(POLL_BACKOFF_MAX,backoff+1)
                self.stop.wait(min(backoff,max(0,deadline-time.monotonic())));continue
            if fresh and time.monotonic()-started>REGISTRATION_SETTLE:
                self.lobby=fresh[0]
                LOG.info('Registered after %.1f s',time.monotonic()-started)
                return True
            self.stop.wait(min(interval,max(0,deadline-time.monotonic())))

    def wait_local_ready(self,old=None):
        """Local mode: PlayFab is not consulted at all (no health check, login,
        stale-lobby removal, registration wait or lobby polling).  Ready means
        the process is alive and its management console answers; LAN clients
        join the LAN address directly (IP:port in the server list)."""
        deadline=time.monotonic()+LOCAL_READY_TIMEOUT
        LOG.info('Local mode: skipping PlayFab; waiting for the server console (up to %d s)',LOCAL_READY_TIMEOUT)
        while True:
            if self.stop.is_set(): return False
            if self.process.poll() is not None:
                LOG.error('Server process ended before the console answered (exit %s)',self.process.returncode);return False
            if self.connect_console() and self.refresh():
                if self.process.poll() is not None:
                    LOG.error('Server process ended before the console answered (exit %s)',self.process.returncode);return False
                self.lobby=None
                LOG.info('Local mode ready: console answers; LAN clients join %s directly',self.game_id)
                return True
            self.console.close()  # TCP connect alone (wrong password/other app) is not readiness
            if time.monotonic()>=deadline:
                LOG.error('Server console did not answer within %d s',LOCAL_READY_TIMEOUT);return False
            self.stop.wait(min(2,max(0,deadline-time.monotonic())))

    def check_lobby(self):
        """Running-time look-up only; the game keeps its own listing alive."""
        if self.s.get('local_mode'): return
        # None means never checked (the monotonic clock can be small on a freshly booted host).
        if self.last_lobby_check is not None and time.monotonic()-self.last_lobby_check<LOBBY_CHECK: return
        self.last_lobby_check=time.monotonic()
        try:
            self.ensure_ticket()
            found={g['LobbyID'] for g in self.playfab.lobbies(self.game_id)}
            if self.lobby is None and found: self.lobby=sorted(found)[0]
            listed=self.lobby in found
        except (PlayFabError,LaunchError) as e:
            LOG.debug('Lobby check failed: %s',e);return
        self.unlisted_checks=0 if listed else self.unlisted_checks+1
        if not listed and not self.lobby_missing: self.lobby_missing=True;self.events.emit('lobby_missing',lobby=self.lobby)
        elif listed and self.lobby_missing: self.lobby_missing=False;self.events.emit('lobby_back',lobby=self.lobby)

    def players_fresh(self):
        # An empty player list from a lost console is stale, not proof
        # nobody is online; restarts must wait for a recent refresh.
        if self.players is None or self.last_refresh_ok is None: return False
        return time.monotonic()-self.last_refresh_ok<=max(30,3*self.s.get('status_interval',3))

    def players_block_restart(self):
        """True while a due restart must wait: someone is online, or the
        player list is stale.  A console that stays silent for
        CONSOLE_STALE_RESTART (a hung game) stops blocking, so scheduled,
        unlisted and DDNS restarts cannot be postponed forever; the save
        before that stop cannot be confirmed."""
        if self.players_fresh():
            self.stale_restart_warned=False
            return bool(self.online_count())
        ref=self.last_refresh_ok if self.last_refresh_ok is not None else self.running_since
        if ref is not None and time.monotonic()-ref>=CONSOLE_STALE_RESTART:
            if not self.stale_restart_warned:
                self.stale_restart_warned=True
                LOG.warning('No console reply for %d s; restarting without a player count (save cannot be confirmed)',int(time.monotonic()-ref))
            return False
        return True

    def online_count(self):
        return sum(1 for r in self.players or [] if r.get('inGame') is True)

    def request_restart(self,reason):
        self.restart_reason=reason;self.events.emit('restart',reason=reason);self.stop.set()

    def check_restarts(self):
        """Scheduled restart and restart after the lobby vanished; both wait for an empty server."""
        due=None
        if self.next_restart is not None and time.time()>=self.next_restart: due='scheduled'
        elif self.s.get('restart_unlisted') and self.unlisted_checks>=UNLISTED_RESTART_CHECKS: due='unlisted'
        if due is None: self.restart_postponed=False;return
        if self.players_block_restart():
            if not self.restart_postponed:
                self.restart_postponed=True;LOG.info('%s restart postponed until no player is online',due.capitalize())
            return
        self.request_restart(due)

    # ---- dynamic global IPv4 (DDNS)

    def _ddns_fetch(self):
        """Fetch in a thread so a slow echo service never stalls stops
        or console commands.  Result lands in self._ddns_result."""
        cfg=self.ddns;self._ddns_generation+=1;generation=self._ddns_generation
        def work():
            ip=ddns_mod.fetch_public_ip(cfg['check_urls'])
            if generation==self._ddns_generation: self._ddns_result=ip
        self._ddns_thread=threading.Thread(target=work,daemon=True)
        self._ddns_thread_started=time.monotonic()
        self._ddns_thread.start()

    def _ddns_cloudflare(self,ip):
        cf=(self.ddns or {}).get('cloudflare')
        if not cf or not cf.get('enabled',True): return
        try:
            ddns_mod.update_cloudflare(cf,ip)
            LOG.info('Cloudflare DNS %s updated to %s',cf['record_name'],ip)
        except (ValueError,OSError) as e:
            LOG.warning('%s (continuing; ini tracking is unaffected)',e if isinstance(e,ValueError) else 'Cloudflare DNS update failed: '+type(e).__name__)

    def apply_ddns_at_start(self):
        """Before the game launches: if the current global IPv4 (or an
        address recorded by the previous run) differs from ini
        PublicIP, write it into the ini now.  Fetch failure keeps the
        configured address.  Public mode with DDNS enabled only."""
        if not self.ddns or self.s.get('local_mode'): return
        fetched=ddns_mod.fetch_public_ip(self.ddns['check_urls'])
        target=fetched or ddns_mod.read_pending()
        if fetched is None:
            LOG.warning('DDNS: current global IPv4 could not be fetched; keeping %s',self.s['public_ip'])
        if target and target!=self.s['public_ip']:
            try:
                p.reject_symlinks(p.SETTINGS)
                p.update_ini(p.SETTINGS,p.SECTION,{'PublicIP':target})
            except (OSError,ValueError) as e:
                # Never block the start on DDNS: keep the configured
                # address and the pending marker for the next start.
                LOG.warning('DDNS: could not apply PublicIP %s (%s); keeping %s',
                            target,type(e).__name__,self.s['public_ip'])
                # Remember it: restarting again for the same address would
                # fail the same way every check interval.
                self.ddns_unwritable=target
                return
            LOG.info('DDNS: PublicIP %s -> %s (applied before start)',self.s['public_ip'],target)
            self.s['public_ip']=target;self.game_id=f"{target}:{self.s['port']}"
            self._ddns_cloudflare(target)
        try: ddns_mod.clear_pending()
        except OSError: pass

    def check_ddns(self):
        """Periodic check while running.  On a change: record the new
        address, update Cloudflare, and restart once nobody is online
        (never force-restart over players; unknown player state also
        postpones).  The ini itself is rewritten at the next start,
        because the game rewrites its config on shutdown."""
        if not self.ddns or self.s.get('local_mode'): return
        now=time.monotonic()
        if self._ddns_thread is not None:
            if self._ddns_thread.is_alive():
                # A hung fetch (e.g. DNS) must not block a pending
                # restart forever: abandon it after a generous bound
                # and ignore its late result via the generation guard.
                bound=ddns_mod.FETCH_TIMEOUT*len(self.ddns['check_urls'])+30
                if self._ddns_thread_started is None or time.monotonic()-self._ddns_thread_started<=bound:
                    return
                LOG.warning('DDNS: fetch did not finish within %d s; abandoning it',bound)
                self._ddns_generation+=1;self._ddns_thread=None;self._ddns_result=None
            else:
                self._ddns_thread=None
            fetched,self._ddns_result=self._ddns_result,None
            if fetched is None and self._ddns_thread_started is not None and time.monotonic()-self._ddns_thread_started>ddns_mod.FETCH_TIMEOUT*len(self.ddns['check_urls'])+30:
                pass  # abandoned above; already warned
            elif fetched is None:
                LOG.warning('DDNS: current global IPv4 could not be fetched; keeping %s',self.s['public_ip'])
            elif fetched==self.s['public_ip']:
                if self.ddns_pending is not None:
                    LOG.info('DDNS: global IPv4 is %s again; pending restart cancelled',fetched)
                    self.ddns_pending=None;self.ddns_postponed=False;ddns_mod.clear_pending()
            elif fetched==self.ddns_unwritable:
                if not self.ddns_unwritable_warned:
                    self.ddns_unwritable_warned=True
                    LOG.warning('DDNS: global IPv4 is %s, but PublicIP could not be written at start; not restarting for it again (fix the ini file, then restart)',fetched)
            elif fetched!=self.ddns_pending:
                self.ddns_pending=fetched;self.ddns_postponed=False
                try: ddns_mod.write_pending(fetched)
                except (OSError,ValueError) as e: LOG.warning('DDNS: could not record pending address: %s',type(e).__name__)
                self.events.emit('ddns_change',old=self.s['public_ip'],new=fetched)
                self._ddns_cloudflare(fetched)
            self._ddns_thread_started=None
        if self.ddns_pending is not None:
            if self.players_block_restart():
                if not self.ddns_postponed:
                    self.ddns_postponed=True
                    LOG.info('DDNS restart postponed until no player is online')
                return
            LOG.info('DDNS: restarting to apply PublicIP %s',self.ddns_pending)
            self.request_restart('ddns');return
        if self.next_ddns_check is None:
            self.next_ddns_check=now+self.ddns['interval_minutes']*60;return
        if now>=self.next_ddns_check:
            self.next_ddns_check=now+self.ddns['interval_minutes']*60
            self._ddns_fetch()

    def check_backup(self):
        minutes=self.s.get('backup_minutes',0)
        if not minutes: return
        now=time.monotonic()
        if self.next_backup is None: self.next_backup=now+minutes*60
        if now<self.next_backup: return
        self.next_backup=now+minutes*60
        self.live_backup()

    def live_backup(self):
        """Save, wait for the files to settle, then archive while the server keeps running.
        If the game wrote a save while the archive was being made, try once more."""
        for attempt in (1,2):
            if not self.save_and_wait(marker=False):
                LOG.warning('Backup skipped: the save was not confirmed');return None
            before=self.saves_state()
            try: path=p.backup('live',keep=self.s.get('backup_keep',72))
            except (OSError,ValueError,p.tarfile.TarError) as e:
                LOG.warning('Backup failed: %s',e);return None
            if not path: return None
            if self.saves_state()==before:
                self.events.emit('backup',file=Path(path).name);return path
            Path(path).unlink(missing_ok=True)
            LOG.info('The game saved during the backup; %s',('trying again' if attempt==1 else 'backup skipped'))
        return None

    def saves_state(self):
        try: return sorted((f.name,f.stat().st_size,f.stat().st_mtime_ns) for f in p.SAVES.glob('*.savegame'))
        except OSError: return None

    # ---- stopping

    def confirm_save(self):
        """Ask for a save and watch the active world's files change. Writes last-save."""
        return self.save_and_wait(marker=True)

    def save_and_wait(self,marker):
        try:
            try: stats=self.console.statistics()
            except ConsoleError:
                # The console dropped just before the stop: reconnect once rather than skip the save.
                if not self.connect_console(): raise
                stats=self.console.statistics()
            name=p.safe_save(stats['saveGameName'])
            def digest(): return {n:hashlib.sha256((p.SAVES/n).read_bytes()).hexdigest() for n in p.save_snapshot(name)}
            before=digest()
            self.console.save()
            deadline=time.monotonic()+SAVE_CONFIRM
            while time.monotonic()<deadline:
                after=digest()
                if after and after!=before:
                    time.sleep(.5)
                    if digest()==after:
                        if marker: p.atomic(p.DATA/'last-save','observed\n')
                        return True
                time.sleep(.25)
        except (ConsoleError,KeyError,TypeError,ValueError,OSError) as e:
            LOG.warning('Save confirmation unavailable: %s',type(e).__name__)
        if marker: p.atomic(p.DATA/'last-save','unverified\n')
        return False

    def stopping_step(self):
        """One step of a requested stop. Returns True when the caller should stop looping."""
        if self.stop_at is None:
            self.stop_at=time.monotonic();LOG.info('Stop requested')
        waited=time.monotonic()-self.stop_at
        if waited>STOP_DEADLINE:
            LOG.error('Server did not stop within %d s; killing Wine processes',STOP_DEADLINE)
            self.kill();p.record_exit(False);return True
        if self.shutdown_sent: return False
        if not self.connect_console():
            # A dropped console is often transient (one slow reply closes it): retry
            # briefly. The grace counts from the loss, not from the stop request, so
            # a drop after the save check (up to SAVE_CONFIRM s) still gets retries.
            if self.console_lost_at is None: self.console_lost_at=time.monotonic()
            if time.monotonic()-self.console_lost_at<RCON_RECONNECT_GRACE:
                time.sleep(.5);return False
            LOG.error('Console unavailable for %d s; killing Wine processes',RCON_RECONNECT_GRACE)
            self.kill();p.record_exit(False);return True
        self.console_lost_at=None
        if not self.shutdown_announced:
            self.shutdown_announced=True;self.events.emit('shutdown')
            if self.state=='running': self.confirm_save()
        try:
            self.console.shutdown()
        except ConsoleError:
            return False  # reconnect and retry within the grace period
        self.shutdown_sent=True;self.state='stopping'
        return False

    # ---- main loop

    def run_loop(self):
        while True:
            code=self.process.poll()
            if code is not None:
                if self.state=='stopping' and code==0:
                    p.record_exit(True);self.events.emit('stopped');self.kill()
                    return self.restart_exit(self.restart_reason) if self.restart_reason else 0
                p.record_exit(False)
                if self.state!='stopping':
                    self.events.emit('crash',code=code)
                    if self.output:
                        for line in list(self.output)[-20:]: LOG.warning('[game] %s',line)
                    else:
                        LOG.warning('The game wrote nothing to stdout/stderr (WINEDEBUG=%s); see %s',
                                    self.env().get('WINEDEBUG',''),self.game_log_path or p.DATA/'logs')
                    found_log=self.dump_game_file_log()
                    if not self.output and not found_log and not self.wine_debug_used:
                        try:
                            p.atomic(p.DATA/'wine-debug-next','err+all,fixme-all\n')
                            LOG.warning('Silent end with no game log: next start will run once with WINEDEBUG=err+all,fixme-all (see game-*.log); run astro-local doctor and paste its output (it contains no passwords)')
                        except (OSError,ValueError): pass
                    self.kill();return self.crash_exit()
                self.kill();return self.crash_exit() if self.restart_reason else 1
            if self.stop.is_set():
                if self.stopping_step(): return self.crash_exit() if self.restart_reason else 1
                time.sleep(.1);continue
            if self.last_status is None or time.monotonic()-self.last_status>=self.s['status_interval']:
                self.last_status=time.monotonic()
                if self.connect_console() and not self.refresh(): self.console.close()
            self.check_lobby()
            if self.state=='running' and not self.stop.is_set():
                self.check_restarts();self.check_backup();self.check_ddns()
            self.run_commands()
            time.sleep(.05)

    def restart_exit(self,reason):
        p.atomic(p.DATA/'restart-reason',reason+'\n');return RESTART_EXIT

    def crash_exit(self):
        """After an unexpected end: ask run.py for a new start when that is enabled."""
        return self.restart_exit('crash') if self.s.get('restart_on_crash',True) else 1

    def start(self):
        """Full start. Returns the process exit code for run.py."""
        if not self.s.get('local_mode') and not self.playfab.healthy(): raise LaunchError('PlayFab API unavailable')
        if self.stop.is_set(): return 1
        self.apply_ddns_at_start()
        self.wineboot()
        self.ensure_ticket()
        old=self.remove_stale_lobbies()
        if self.stop.is_set(): return 1
        self.build=build_version()
        self.open_console_socket()
        self.start_process();self.state='starting'
        LOG.info('Started AstroServer.exe (build %s)',self.build)
        if not (self.wait_local_ready(old) if self.s.get('local_mode') else self.register(old)):
            if self.stop.is_set():
                # Stop during registration: shut down through the console if possible.
                while not self.stopping_step():
                    if self.process.poll() is not None:
                        p.record_exit(self.shutdown_sent and self.process.returncode==0);break
                    time.sleep(.1)
                self.kill();return 1
            p.record_exit(False);self.kill();return self.crash_exit()
        p.atomic(p.DATA/'registered','startup registration observed\n')
        self.state='running';self.last_lobby_check=time.monotonic();self.unlisted_checks=0;self.running_since=time.monotonic()
        self.events.emit('start',build=self.build)
        if self.s.get('local_mode'): self.events.emit('local_ready',endpoint=self.game_id)
        else: self.events.emit('registered',lobby=self.lobby or 'unlisted')
        LOG.info("Type 'help' for console commands")
        return self.run_loop()

    # ---- operator console over a local socket (astro-local console ...)

    def open_console_socket(self,path=None):
        """Accept operator commands from `astro-local console` inside the container only."""
        path=Path(path or CONSOLE_SOCKET)
        try:
            # Outside the data volume (on /tmp): never follow a link; replace only an old socket.
            if path.is_symlink() or (path.exists() and not path.is_socket()): raise OSError('not a socket: '+str(path))
            if path.is_socket(): path.unlink()
            srv=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
            old=os.umask(0o177)
            try: srv.bind(str(path))
            finally: os.umask(old)
            srv.listen(4)
        except (OSError,ValueError) as e:
            LOG.warning('Console socket unavailable (%s); use the attached terminal',e);return False
        self.console_server=(srv,path)
        threading.Thread(target=self._serve_console,args=(srv,),daemon=True).start()
        return True

    def close_console_socket(self):
        server,self.console_server=self.console_server,None
        if server is None: return
        srv,path=server
        try: srv.close()
        except OSError: pass
        try:
            if path.is_socket(): path.unlink()
        except OSError: pass

    def _serve_console(self,srv):
        while True:
            try: conn,_=srv.accept()
            except OSError: return
            threading.Thread(target=self._console_client,args=(conn,),daemon=True).start()

    def _console_client(self,conn):
        with conn:
            try:
                pid,uid,gid=struct.unpack('3i',conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,struct.calcsize('3i')))
                if uid not in (0,os.getuid()): return
                conn.settimeout(5)
                data=b''
                while b'\n' not in data and len(data)<=1024:
                    chunk=conn.recv(1024)
                    if not chunk: break
                    data+=chunk
                line=data.split(b'\n',1)[0].decode('utf-8','replace').strip()
                if not line or len(data)>1024 and b'\n' not in data:
                    conn.sendall(b'Empty or too long command\n');return
                reply=queue.Queue(1);self.commands.put((line,reply))
                try: text=reply.get(timeout=CONSOLE_REPLY_TIMEOUT)
                except queue.Empty: text='No answer yet; the command may still run. Check the log.'
                conn.settimeout(10);conn.sendall((text.rstrip('\n')+'\n').encode('utf-8','replace'))
            except OSError: pass


    HELP='''Commands:
  info                         server summary
  list [category]              online players (all, unlisted, blacklisted, whitelisted, admin, pending, owner)
  player get <name|guid>       one player's category and status
  player set <name|guid> <category>   category: unlisted, blacklisted, whitelisted, admin
  kick <name|guid>             kick an online player
  whitelist enable|disable|status
  savegame list | save [name] | load <name>
  backup                       save now and write a backup while running
  restart                      save, stop and start the server again
  shutdown                     save and stop the server'''

    def submit(self,line):
        line=line.strip()
        if line: self.commands.put(line)

    def run_commands(self):
        while True:
            try: item=self.commands.get_nowait()
            except queue.Empty: return
            line,reply=item if isinstance(item,tuple) else (item,None)
            captured=_Capture() if reply is not None else None
            if captured: LOG.addHandler(captured)
            try:
                self.execute(line)
            except ValueError as e: LOG.warning('%s',e)
            except ConsoleError as e: LOG.warning('Console error: %s',e)
            finally:
                if captured:
                    LOG.removeHandler(captured)
                    try: reply.put_nowait('\n'.join(captured.lines) or 'OK')
                    except queue.Full: pass

    def execute(self,line):
        try: words=shlex.split(line)
        except ValueError: raise ValueError('Unbalanced quotes') from None
        cmd,args=words[0].lower(),words[1:]
        if cmd=='help': LOG.info(self.HELP);return
        if cmd in ('shutdown','stop'):
            self.events.emit('command',command=cmd);LOG.info('Stopping the server');self.stop.set();return
        if self.state!='running' or not self.console.connected: raise ValueError('Server not ready for console commands yet')
        self.events.emit('command',command=' '.join([cmd,*args[:1]]))
        if cmd=='info':
            s=self.stats or {}
            if not s.get('saveGameName'):
                # Right after start the game answers with placeholder figures.
                LOG.info('The server is still loading its world; try again in a few seconds');return
            LOG.info('Build %s | save %s | players %s/%s | whitelist %s | password %s | avg FPS %s',s.get('build'),s.get('saveGameName'),
                     sum(1 for r in self.players or [] if r.get('inGame') is True),s.get('maxInGamePlayers'),
                     'on' if s.get('isEnforcingWhitelist') else 'off','yes' if s.get('hasServerPassword') else 'no',s.get('averageFPS'))
        elif cmd=='list':
            want=(args[0] if args else 'all').capitalize()
            if want!='All' and want not in CATEGORIES: raise ValueError('Unknown category')
            rows=[r for r in self.players or [] if r.get('inGame') is True and want in ('All',r.get('playerCategory'))]
            LOG.info('Online players (%d): %s',len(rows),', '.join(f"{r.get('playerName')} ({r.get('playerGuid')}, {r.get('playerCategory')})" for r in rows) or '-')
        elif cmd=='player' and args[:1]==['get'] and len(args)==2:
            r=self.find_player(args[1])
            if not r: raise ValueError('Player not known to the server')
            LOG.info('%s | guid %s | %s | %s',r.get('playerName'),r.get('playerGuid'),r.get('playerCategory'),'online' if r.get('inGame') else 'offline')
        elif cmd=='player' and args[:1]==['set'] and len(args)==3:
            r=self.find_player(args[1]);category=args[2].capitalize()
            if not r: raise ValueError('Player not known to the server')
            if category not in SETTABLE: raise ValueError('Category must be one of '+', '.join(c.lower() for c in SETTABLE))
            result=self.console.set_category(r.get('playerName'),category)
            LOG.info('Category for %s: %s',r.get('playerName'),{True:'set to '+category,False:'refused by server',None:'sent (no reply)'}.get(result,result))
            self.refresh()
        elif cmd=='kick' and len(args)==1:
            r=self.find_player(args[0])
            if not r or r.get('inGame') is not True: raise ValueError('Player not online')
            ok,text=self.console.kick(r.get('playerGuid'))
            LOG.info('Kick %s: %s',r.get('playerName'),text if ok else 'unexpected reply: '+text)
        elif cmd=='whitelist' and len(args)==1 and args[0] in ('enable','disable','status'):
            if args[0]=='status':
                LOG.info('Whitelist is %s','on' if (self.stats or {}).get('isEnforcingWhitelist') else 'off');return
            ok,text=self.console.deny_unlisted(args[0]=='enable')
            LOG.info('Whitelist: %s',text if ok else 'unexpected reply: '+text)
            self.refresh()
        elif cmd=='savegame' and args[:1]==['list']:
            for g in (self.save_list or {}).get('gameList',[]):
                LOG.info('%s %s [%s]%s',('*' if g.get('name')==(self.save_list or {}).get('activeSaveName') else ' '),g.get('name'),g.get('date'),' creative' if g.get('bHasBeenFlaggedAsCreativeModeSave') else '')
        elif cmd=='savegame' and args[:1]==['save'] and len(args)<=2:
            name=p.safe_save(args[1]) if len(args)==2 else None
            self.console.save(name);LOG.info('Save requested%s',' as '+name if name else '')
        elif cmd=='savegame' and args[:1]==['load'] and len(args)==2:
            self.switch_world(args[1])
        elif cmd=='restart' and not args:
            self.request_restart('manual')
        elif cmd=='backup' and not args:
            path=self.live_backup()
            if path: LOG.info('Backup: %s',Path(path).name)
        elif cmd=='savegame' and args[:1]==['new']:
            LOG.warning('New worlds from the console are disabled (the server crashes under Wine); create the world in the game')
        else:
            raise ValueError("Unknown command or arguments; type 'help'")

    def switch_world(self,name):
        name=p.safe_save(name)
        games=self.console.games()
        if name not in {g.get('name') for g in games['gameList'] if isinstance(g,dict)}: raise ValueError('Save not in the server list')
        if games.get('activeSaveName')==name: raise ValueError('Save already active')
        result=self.console.load(name)
        if result is False: raise ValueError('Server refused to load the save')
        # The documented reply may be silent: confirm by reading the active save back.
        deadline=time.monotonic()+30
        while time.monotonic()<deadline:
            time.sleep(1)
            try:
                if self.console.games().get('activeSaveName')==name:
                    self.refresh();LOG.info('Active save is now %s',name);return
            except ConsoleError: self.connect_console()
        LOG.warning('Load of %s sent, but the active save did not change within 30 s',name)

# ---------------------------------------------------------------- entry

def read_console(server):
    """Operator input from the attached terminal. Daemon thread: never delays exit."""
    try:
        for line in sys.stdin:
            server.submit(line)
    except (OSError,ValueError): pass

def main(argv=None):
    a=argparse.ArgumentParser(description=__doc__.splitlines()[0])
    a.add_argument('command',choices=('start','update'));a.add_argument('-c','--config',required=True)
    args=a.parse_args(argv)
    stop=threading.Event()
    def on_signal(*_): stop.set()  # flag only: work happens at loop boundaries
    for sig in (signal.SIGTERM,signal.SIGINT,getattr(signal,'SIGPWR',None)):
        if sig is not None: signal.signal(sig,on_signal)
    settings=load_settings(args.config)
    setup_logging(settings['debug'])
    if args.command=='update':
        update_game(stop.is_set);return 0
    if (p.DATA/'update.failed').exists(): raise LaunchError('Previous update incomplete; run update explicitly')
    if not installed(): raise LaunchError('Game files missing or incomplete; run update first')
    server=Server(settings);server.stop=stop
    threading.Thread(target=read_console,args=(server,),daemon=True).start()
    try:
        return server.start()
    except BaseException:
        if server.process is not None: server.kill()
        raise

def cli():
    code=1
    try: code=main()
    except SystemExit as e: code=e.code if isinstance(e.code,int) else (0 if e.code is None else 1)
    except (LaunchError,PlayFabError,OSError,ValueError,RuntimeError,p.tarfile.TarError) as e:
        (LOG.error if LOG.handlers else print)('Launcher stopped: '+str(e))
    except BaseException:
        import traceback;traceback.print_exc()
    logging.shutdown();sys.stdout.flush();sys.stderr.flush()
    # The console reader blocks in stdin; leave without waiting for it.
    os._exit(code)

if __name__=='__main__':
    cli()
