"""Test doubles for the parts that cannot run here: the game, Wine, SteamCMD and PlayFab.

They follow the documented behaviour (console protocol, PlayFab REST shapes)
closely enough to drive the launcher end to end. They are not the real
services: passing tests here does not prove the real game or PlayFab agree.
"""
import json, sys, threading, http.server
from pathlib import Path

class MockPlayFab:
    """In-process PlayFab title API: health, login, lobby list, deregistration.

    The fake game adds its lobby through /mock/register, as the real game
    registers itself; the launcher only sees the documented client calls.
    """
    def __init__(self,host='127.0.0.1',port=0):
        self.lock=threading.Lock();self.lobbies={};self.next_id=1;self.calls=[];self.accounts=set()
        self.fail={}  # call name -> remaining failures (HTTP 500 with error wrapper)
        self.unhealthy=False
        mock=self
        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self,*_): pass
            def reply(self,code,body):
                data=json.dumps(body).encode()
                self.send_response(code);self.send_header('Content-Type','application/json');self.send_header('Content-Length',str(len(data)));self.end_headers();self.wfile.write(data)
            def do_GET(self):
                if self.path=='/healthstatus': return self.reply(200,{'Healthy':not mock.unhealthy})
                if self.path=='/mock/state':
                    with mock.lock: return self.reply(200,{'lobbies':mock.lobbies,'calls':mock.names()})
                self.reply(404,{})
            def do_POST(self):
                length=int(self.headers.get('Content-Length','0'))
                try: body=json.loads(self.rfile.read(length) or b'{}')
                except ValueError: return self.reply(400,{'code':400,'status':'BadRequest','error':'InvalidRequest'})
                name=self.path.split('?')[0].rsplit('/',1)[-1]
                with mock.lock:
                    mock.calls.append((name,body,self.headers.get('X-Authorization')))
                    if mock.fail.get(name,0)>0:
                        mock.fail[name]-=1
                        return self.reply(500,{'code':500,'status':'InternalServerError','error':'InternalServerError','errorCode':1123,'errorMessage':'mock failure'})
                    if self.path.startswith('/mock/register'):
                        lobby=f'LOBBY{mock.next_id:04d}';mock.next_id+=1
                        mock.lobbies[lobby]=body.get('gameId');return self.reply(200,{'LobbyID':lobby})
                    if self.path.startswith('/mock/drop'):
                        mock.lobbies.pop(body.get('LobbyID'),None);return self.reply(200,{})
                    if name=='LoginWithCustomID':
                        cid=body.get('CustomId')
                        if body.get('TitleId')!='5EA1' or not cid: return self.reply(400,{'code':400,'status':'BadRequest','error':'InvalidParams'})
                        if cid not in mock.accounts and not body.get('CreateAccount'):
                            return self.reply(400,{'code':400,'status':'BadRequest','error':'AccountNotFound','errorCode':1001,'errorMessage':'User not found'})
                        mock.accounts.add(cid)
                        return self.reply(200,{'code':200,'status':'OK','data':{'SessionTicket':'TICKET-'+cid,'PlayFabId':'PF'+cid[:8]}})
                    if not (self.headers.get('X-Authorization') or '').startswith('TICKET-'):
                        return self.reply(401,{'code':401,'status':'Unauthorized','error':'NotAuthenticated'})
                    if name=='GetCurrentGames':
                        want=body['TagFilter']['Includes'][0]['Data']['gameId']
                        games=[{'LobbyID':k,'Tags':{'gameId':v}} for k,v in mock.lobbies.items() if v==want]
                        return self.reply(200,{'code':200,'status':'OK','data':{'Games':games,'PlayerCount':0,'GameCount':len(games)}})
                    if name=='ExecuteCloudScript' and body.get('FunctionName')=='deregisterDedicatedServer':
                        mock.lobbies.pop(body['FunctionParameter']['lobbyId'],None)
                        return self.reply(200,{'code':200,'status':'OK','data':{'FunctionName':'deregisterDedicatedServer','FunctionResult':None}})
                self.reply(404,{'code':404,'status':'NotFound','error':'NotFound'})
        self.server=http.server.ThreadingHTTPServer((host,port),Handler)
        self.url=f'http://{host}:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever,daemon=True).start()
    def names(self): return [c[0] for c in self.calls]
    def close(self): self.server.shutdown();self.server.server_close()

# The game: launched by the fake `wine` as `wine .../AstroServer.exe -log`.
# Control files in the data directory steer it: fake-players.json (who is
# online), fake-mode (crash, no-register, slow-shutdown, no-console).
FAKE_GAME=r'''
import datetime, json, os, signal, socket, sys, threading, time, urllib.request
from pathlib import Path
DATA=Path(os.environ['ASTRO_DATA']);GAME=DATA/'game';SAVES=GAME/'Astro/Saved/SaveGames'
CFG=GAME/'Astro/Saved/Config/WindowsServer'
def ini(path,key):
    for line in path.read_text(encoding='utf-8',errors='replace').splitlines():
        if '=' in line and line.split('=',1)[0].strip()==key: return line.split('=',1)[1].strip()
settings=CFG/'AstroServerSettings.ini'
password=ini(settings,'ConsolePassword');console_port=int(ini(settings,'ConsolePort'));port=int(ini(CFG/'Engine.ini','Port'))
game_id=ini(settings,'PublicIP')+':'+str(port);active=ini(settings,'ActiveSaveFileDescriptiveName')
mode=(DATA/'fake-mode').read_text().strip() if (DATA/'fake-mode').exists() else 'normal'
playfab=os.environ['ASTRO_TEST_PLAYFAB']
(Path(os.environ['WINEPREFIX'])/'fake-game.pid').write_text(str(os.getpid()))
print('LogInit: fake AstroServer starting',flush=True)
udp=socket.socket(socket.AF_INET,socket.SOCK_DGRAM);udp.bind(('0.0.0.0',port))
tcp=socket.socket();tcp.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);tcp.bind(('0.0.0.0',console_port));tcp.listen(1)
state={'deny':False,'lobby':None,'stop':False,'categories':{}}
def stamp(): return datetime.datetime.now().strftime('%Y.%m.%d-%H.%M.%S')
def save(name=None):
    name=name or active
    for old in SAVES.glob(name+'$*.savegame'): old.unlink()
    time.sleep(1.05)  # distinct timestamp, like a real save taking a moment
    (SAVES/f'{name}${stamp()}.savegame').write_bytes(b'world '+name.encode()+b' '+str(time.time()).encode())
def games():
    rows=[]
    for f in sorted(SAVES.glob('*$*.savegame')):
        n,d=f.name[:-9].split('$',1);rows.append({'name':n,'date':d,'bHasBeenFlaggedAsCreativeModeSave':False})
    return {'activeSaveName':active,'gameList':rows}
def players():
    try: rows=json.loads((DATA/'fake-players.json').read_text())
    except (OSError,ValueError): rows=[]
    out=[]
    for i,r in enumerate(rows):
        cat=state['categories'].get(r['name'],r.get('category','Unlisted'))
        out.append({'playerGuid':r['guid'],'playerCategory':cat,'playerName':r['name'],'inGame':r.get('online',True),'index':i})
    return out
def post(path,body):
    req=urllib.request.Request(playfab+path,data=json.dumps(body).encode(),headers={'Content-Type':'application/json'},method='POST')
    with urllib.request.urlopen(req,timeout=5) as r: return json.load(r)
def register():
    time.sleep(float(os.environ.get('FAKE_REGISTER_DELAY','0.5')))
    if mode!='no-register': state['lobby']=post('/mock/register',{'gameId':game_id})['LobbyID'];print('LogOnline: registered',flush=True)
def shutdown():
    save()
    if state['lobby']: post('/mock/drop',{'LobbyID':state['lobby']})
    time.sleep(3 if mode=='slow-shutdown' else .5)
    print('LogExit: exiting',flush=True);os._exit(0)
def handle(conn):
    buf=b'';authed=False
    while True:
        chunk=conn.recv(4096)
        if not chunk: return
        buf+=chunk
        while b'\n' in buf:
            line,buf=buf.split(b'\n',1);line=line.decode().strip()
            if not authed:
                if line!=password: conn.close();return
                authed=True;continue
            words=line.split(' ',1);cmd=words[0];arg=words[1].strip('"') if len(words)>1 else ''
            out=None
            if cmd=='DSServerStatistics':
                online=sum(1 for p in players() if p['inGame'])
                out={'build':'1.0.fake','ownerName':ini(settings,'OwnerName'),'maxInGamePlayers':3,'playersInGame':online,'playersKnownToGame':len(players()),'saveGameName':active,'playerActivityTimeout':0,'secondsInGame':10,'serverName':ini(settings,'ServerName'),'serverURL':game_id,'averageFPS':30.0,'hasServerPassword':True,'isEnforcingWhitelist':state['deny'],'creativeMode':False,'isAchievementProgressionDisabled':False}
            elif cmd=='DSListPlayers': out={'playerInfo':players()}
            elif cmd=='DSListGames': out=games()
            elif cmd=='DSSaveGame': threading.Thread(target=save,args=(arg or None,)).start()
            elif cmd=='DSLoadGame':
                globals()['active']=arg
            elif cmd=='DSServerShutdown': threading.Thread(target=shutdown).start()
            elif cmd=='DSSetDenyUnlisted':
                new=arg=='true';changed=new!=state['deny'];state['deny']=new
                out='UAstroServerCommExecutor::DSSetDenyUnlisted: SetDenyUnlistedPlayers '+('changed' if changed else 'unchanged')+' '+('1' if new else '0')
            elif cmd=='DSKickPlayerGuid':
                rows=json.loads((DATA/'fake-players.json').read_text())
                for r in rows:
                    if r['guid']==arg: r['online']=False
                (DATA/'fake-players.json').write_text(json.dumps(rows))
                out='UAstroServerCommExecutor::DSKickPlayerGuid: request to kick player '+arg
            elif cmd=='DSSetPlayerCategoryForPlayerName':
                name,cat=arg.rsplit(' ',1);state['categories'][name.strip('"')]=cat;out={'status':True,'message':''}
            else: out={'status':False,'message':'unknown command'}
            if out is not None: conn.sendall((json.dumps(out) if isinstance(out,dict) else out).encode()+b'\r\n')
threading.Thread(target=register,daemon=True).start()
if mode=='crash':
    time.sleep(float(os.environ.get('FAKE_CRASH_AFTER','4')));print('LogCrash: fatal error',flush=True);os._exit(3)
while True:
    if mode=='no-console': time.sleep(1);continue
    conn,_=tcp.accept()
    if 'time-wait' not in mode:
        # Reset on close so consecutive tests do not wait out TIME_WAIT on the
        # console port. Mode 'time-wait' keeps the real game's orderly close.
        conn.setsockopt(socket.SOL_SOCKET,socket.SO_LINGER,__import__('struct').pack('ii',1,0))
    try: handle(conn)
    except OSError: pass
    finally: conn.close()
'''

# `wine`: wineboot succeeds (or uses a real Wine when one is installed);
# an .exe argument runs the fake game.
FAKE_WINE=r'''
import os, sys
from pathlib import Path
args=sys.argv[1:]
if args[:1]==['wineboot']:
    Path(os.environ['WINEPREFIX']).mkdir(parents=True,exist_ok=True)
    if os.path.exists('/usr/bin/wine') and os.environ.get('ASTRO_TEST_REAL_WINEBOOT')=='1': os.execv('/usr/bin/wine',['/usr/bin/wine',*args])
    sys.exit(int(os.environ.get('FAKE_WINEBOOT_EXIT','0')))
if args and args[0].endswith('AstroServer.exe'):
    os.execv(sys.executable,[sys.executable,'-c',open(os.environ['FAKE_GAME']).read(),*args[1:]])
sys.exit('fake wine: unexpected arguments '+repr(args))
'''

FAKE_WINESERVER=r'''
import os, signal, sys
from pathlib import Path
if sys.argv[1:2]==['-k']:
    pid=Path(os.environ['WINEPREFIX'])/'fake-game.pid'
    try: os.kill(int(pid.read_text()),signal.SIGKILL)
    except (OSError,ValueError): pass
    if os.path.exists('/usr/bin/wineserver') and os.environ.get('ASTRO_TEST_REAL_WINEBOOT')=='1': os.execv('/usr/bin/wineserver',['/usr/bin/wineserver',*sys.argv[1:]])
sys.exit(0)
'''

FAKE_STEAM=r'''
import pathlib,sys,time
root=pathlib.Path.cwd()
mode=(root/'scenario').read_text().strip() if (root/'scenario').exists() else 'normal'
assert '+login' in sys.argv and 'anonymous' in sys.argv and '728470' in sys.argv
p=pathlib.Path(sys.argv[sys.argv.index('+force_install_dir')+1]); assert (p/'steamapps').is_dir()
if mode=='cancel':
    (root/'steam-ready').write_text('yes');time.sleep(120)
if mode=='steam_error':print("Error! App '728470' state is 0x202 after update job.");sys.exit(0)
(p/'AstroServer.exe').write_bytes(b'fixture exe')
(p/'build.version').write_text('\n' if mode=='bad_version' else '1.0.fake build 0001\n')
print("Success! App '728470' already up to date." if mode=='already' else "Success! App '728470' fully installed.")
'''

# Test-only entry used in place of astro_launcher.py: points the PlayFab
# client at the mock and shortens the registration settle time.
LAUNCHER_SHIM=r'''
import os, sys
sys.path.insert(0,os.environ['ASTRO_TEST_LOCAL'])
import playfab_client, astro_launcher
playfab_client.BASE=os.environ['ASTRO_TEST_PLAYFAB']
astro_launcher.REGISTRATION_SETTLE=float(os.environ.get('ASTRO_TEST_SETTLE','1'))
astro_launcher.REGISTRATION_TIMEOUT=float(os.environ.get('ASTRO_TEST_REG_TIMEOUT','600'))
astro_launcher.cli()
'''

def install(directory):
    """Write the fakes as executables into directory; return the paths."""
    directory=Path(directory);directory.mkdir(parents=True,exist_ok=True)
    out={}
    for name,body in (('wine',FAKE_WINE),('wineserver',FAKE_WINESERVER),('launcher_shim.py',LAUNCHER_SHIM)):
        f=directory/name;f.write_text('#!'+sys.executable+'\n'+body);f.chmod(0o755);out[name]=f
    game=directory/'fake_game.py';game.write_text(FAKE_GAME);game.chmod(0o644);out['game']=game
    return out
