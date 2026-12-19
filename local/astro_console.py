"""Client for the dedicated server's remote console (TCP, ConsolePort).

Protocol as documented by public Astroneer console clients: the server takes
one client; the client sends ConsolePassword and then one command per line,
each ended by LF. Replies end with CRLF. Statistics, player and save lists are
JSON, some commands answer with a line of text and some answer nothing. This
is not the Source RCON packet protocol.
"""
import json, socket, unicodedata
from rcon_recv import receive

CATEGORIES=('Unlisted','Blacklisted','Whitelisted','Admin','Pending','Owner')
SETTABLE=('Unlisted','Blacklisted','Whitelisted','Admin')

class ConsoleError(Exception):
    """The console connection failed or sent a reply we cannot use."""

def argument(value):
    # One argument per command line: a CR/LF or other control character
    # would let a player name or save name inject a second console command.
    if not isinstance(value,str) or not value or any(unicodedata.category(c) in ('Cc','Zl','Zp') for c in value):
        raise ValueError('Invalid console argument')
    if '"' in value: raise ValueError('Double quote not allowed in console argument')
    return '"'+value+'"' if ' ' in value else value

class Console:
    def __init__(self,port,password,host='127.0.0.1',timeout=5,connector=socket.create_connection):
        self.port=port;self.password=password;self.host=host;self.timeout=timeout
        self._connector=connector;self.sock=None

    @property
    def connected(self): return self.sock is not None

    def open(self):
        """Connect and authenticate; True on success. Never raises for a refused or reset port."""
        self.close()
        try:
            sock=self._connector((self.host,self.port),self.timeout)
            sock.settimeout(self.timeout)
            if self.password: sock.sendall(self.password.encode()+b'\n')
        except OSError:
            return False
        self.sock=sock
        return True

    def close(self):
        sock,self.sock=self.sock,None
        if sock is not None:
            try: sock.close()
            except OSError: pass

    def _discard_pending(self,limit=1024*1024):
        # A reply to an earlier no-reply command (or a late reply after a
        # timeout) must not be read as the answer to the next request.
        self.sock.setblocking(False)
        dropped=0
        try:
            while dropped<limit:
                chunk=self.sock.recv(65536)
                if not chunk: raise ConsoleError('Console closed by server')
                dropped+=len(chunk)
        except (BlockingIOError,InterruptedError): pass
        finally: self.sock.settimeout(self.timeout)

    def request(self,line,reply=True,timeout=None):
        """Send one command line. Return the raw reply bytes, or None when no reply is expected."""
        if not self.connected: raise ConsoleError('Console not connected')
        try:
            self._discard_pending()
            self.sock.sendall(line.encode()+b'\n')
            if not reply: return None
            return receive(self.sock,timeout=timeout or self.timeout)
        except (OSError,ValueError,ConsoleError) as e:
            self.close()
            raise ConsoleError(type(e).__name__+': '+str(e)) from None

    def optional_reply(self,line,wait=2.0):
        """For commands documented as silent by some sources and answering by others."""
        if not self.connected: raise ConsoleError('Console not connected')
        try:
            self._discard_pending()
            self.sock.sendall(line.encode()+b'\n')
        except (OSError,ConsoleError) as e:
            self.close();raise ConsoleError(type(e).__name__) from None
        try: return receive(self.sock,timeout=wait)
        except TimeoutError: return None
        except (OSError,ValueError) as e:
            self.close();raise ConsoleError(type(e).__name__) from None

    def json(self,line):
        raw=self.request(line)
        try: value=json.loads(raw.decode('utf-8').strip())
        except (UnicodeDecodeError,ValueError): raise ConsoleError(line.split()[0]+': reply is not JSON') from None
        if not isinstance(value,dict): raise ConsoleError(line.split()[0]+': reply is not a JSON object')
        return value

    # Typed commands. Field names follow the server's JSON replies.
    def statistics(self): return self.json('DSServerStatistics')
    def players(self):
        info=self.json('DSListPlayers').get('playerInfo')
        if not isinstance(info,list) or not all(isinstance(x,dict) for x in info): raise ConsoleError('DSListPlayers: playerInfo missing')
        return info
    def games(self):
        reply=self.json('DSListGames')
        if not isinstance(reply.get('gameList'),list): raise ConsoleError('DSListGames: gameList missing')
        return reply
    def save(self,name=None): self.request('DSSaveGame'+(' '+argument(name) if name else ''),reply=False)
    def shutdown(self): self.request('DSServerShutdown',reply=False)
    def load(self,name): return status_of(self.optional_reply('DSLoadGame '+argument(name)))
    def set_category(self,name,category):
        if category not in SETTABLE: raise ValueError('Category must be one of '+', '.join(SETTABLE))
        return status_of(self.optional_reply('DSSetPlayerCategoryForPlayerName '+argument(name)+' '+category))
    def deny_unlisted(self,enabled):
        text=self.request('DSSetDenyUnlisted '+('true' if enabled else 'false')).decode('utf-8','replace').strip()
        return text.startswith('UAstroServerCommExecutor::DSSetDenyUnlisted'),text
    def kick(self,guid):
        text=self.request('DSKickPlayerGuid '+argument(guid)).decode('utf-8','replace').strip()
        return text.startswith('UAstroServerCommExecutor::DSKickPlayerGuid'),text

def status_of(raw):
    """None: no reply; True/False: the standard {"status":..} reply; text otherwise."""
    if raw is None: return None
    try: value=json.loads(raw.decode('utf-8').strip())
    except (UnicodeDecodeError,ValueError): return raw.decode('utf-8','replace').strip()
    if isinstance(value,dict) and isinstance(value.get('status'),bool): return value['status']
    return str(value)
