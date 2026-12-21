"""Small PlayFab Client API wrapper for the ASTRONEER server list (title 5EA1).

Requests follow the public PlayFab REST reference: POST JSON to
https://<title>.playfabapi.com/Client/<Call>, authenticate later calls with
the SessionTicket from LoginWithCustomID in X-Authorization, and read errors
from the ApiErrorWrapper (code/status/error/errorMessage). The game itself
registers its lobby; this client only looks lobbies up and removes stale ones.
"""
import json, ssl, time, urllib.error, urllib.request

TITLE='5EA1'
BASE='https://5ea1.playfabapi.com'
SDK='UE4MKPL-1.49.201027'  # SDK tag the game's own requests carry
USER_AGENT='astroneer-selfhost-launcher/0.18'
REPLY_LIMIT=2*1024*1024

class PlayFabError(Exception):
    """PlayFab was unreachable or answered with an error."""

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,*_):return None

class PlayFab:
    def __init__(self,base=None,timeout=20):
        self.base=(base or BASE).rstrip('/');self.timeout=timeout
        handlers=[_NoRedirect()]
        if self.base.startswith('https://'): handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        self._open=urllib.request.build_opener(*handlers).open
        self.ticket=None;self.ticket_at=None

    def _read(self,response):
        body=response.read(REPLY_LIMIT+1)
        if len(body)>REPLY_LIMIT: raise PlayFabError('PlayFab reply too large')
        try: value=json.loads(body.decode('utf-8'))
        except (UnicodeDecodeError,ValueError): raise PlayFabError('PlayFab reply is not JSON') from None
        if not isinstance(value,dict): raise PlayFabError('PlayFab reply is not an object')
        return value

    def call(self,name,body,auth=True):
        headers={'Content-Type':'application/json; charset=utf-8','X-PlayFabSDK':SDK,'User-Agent':USER_AGENT}
        if auth:
            if not self.ticket: raise PlayFabError('Not logged in')
            headers['X-Authorization']=self.ticket
        request=urllib.request.Request(f'{self.base}/Client/{name}?sdk={SDK}',data=json.dumps(body).encode(),headers=headers,method='POST')
        try:
            with self._open(request,timeout=self.timeout) as response: return self._read(response)
        except urllib.error.HTTPError as e:
            # 4xx/5xx still carry the documented error wrapper.
            with e: return self._read(e)
        except (OSError,ValueError) as e:
            raise PlayFabError(name+': '+type(e).__name__) from None

    def healthy(self):
        try:
            with self._open(urllib.request.Request(self.base+'/healthstatus',headers={'User-Agent':USER_AGENT}),timeout=self.timeout) as response:
                return self._read(response).get('Healthy') is True
        except (OSError,ValueError,PlayFabError):
            return False

    def login(self,custom_id):
        """Log in as the server's own PlayFab identity (CustomId = ServerGuid)."""
        body={'TitleId':TITLE,'CustomId':custom_id,'CreateAccount':False}
        reply=self.call('LoginWithCustomID',body,auth=False)
        if reply.get('error')=='AccountNotFound':
            body['CreateAccount']=True
            reply=self.call('LoginWithCustomID',body,auth=False)
        ticket=(reply.get('data') or {}).get('SessionTicket') if isinstance(reply.get('data'),dict) else None
        if reply.get('code')!=200 or not isinstance(ticket,str) or not ticket:
            raise PlayFabError('Login failed: '+str(reply.get('error') or reply.get('status')))
        self.ticket=ticket;self.ticket_at=time.monotonic()
        return ticket

    def ticket_age(self):
        return None if self.ticket_at is None else time.monotonic()-self.ticket_at

    def lobbies(self,game_id):
        """Lobbies listed for gameId PUBLICIP:PORT, as a list of dicts."""
        reply=self.call('GetCurrentGames',{'TagFilter':{'Includes':[{'Data':{'gameId':game_id}}]}})
        if reply.get('status')!='OK' or not isinstance(reply.get('data'),dict): raise PlayFabError('GetCurrentGames: '+str(reply.get('error') or reply.get('status')))
        games=reply['data'].get('Games') or []
        if not isinstance(games,list): raise PlayFabError('GetCurrentGames: Games is not a list')
        return [g for g in games if isinstance(g,dict) and isinstance(g.get('LobbyID'),str)]

    def deregister(self,lobby_id):
        reply=self.call('ExecuteCloudScript',{'FunctionName':'deregisterDedicatedServer','FunctionParameter':{'lobbyId':lobby_id},'GeneratePlayStreamEvent':True})
        return reply.get('status')=='OK'
