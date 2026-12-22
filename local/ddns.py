"""Dynamic global IPv4 tracking (DDNS equivalent) for public mode.

The game advertises ini PublicIP to PlayFab; on a dynamic-IP line that
address goes stale and registration fails.  When enabled in
/data/ddns.toml, the launcher periodically fetches the current global
IPv4 from plain-text echo services (configurable), and when it differs
from the configured PublicIP it records the new address and restarts
the server once nobody is online; the next start writes the new
address into the ini before the game launches (writing it while the
game runs is useless: the game rewrites its config on shutdown).

Optionally the same address is pushed to a Cloudflare DNS A record.
The API token lives only in ddns.toml (mode 0600, excluded from
backups) or in a token file it points at, and is never logged.

Every failure here is non-fatal: a failed fetch or DNS update keeps
the current address and the server running.
"""
import json, os, re, tomllib, urllib.error, urllib.parse, urllib.request
from pathlib import Path
import policy as p

CONFIG_NAME='ddns.toml'
PENDING_NAME='ddns-pending-ip'
DEFAULT_CHECK_URLS=('https://api.ipify.org','https://icanhazip.com','https://ifconfig.me/ip')
DEFAULT_INTERVAL_MINUTES=10
FETCH_TIMEOUT=5
USER_AGENT='astroneer-selfhost-launcher/0.21'
CLOUDFLARE_API='https://api.cloudflare.com/client/v4'

def config_path(root=None):
    return (p.DATA if root is None else Path(root))/CONFIG_NAME

def _check_url(value):
    if not isinstance(value,str) or len(value)>512: raise ValueError('Invalid DDNS check URL')
    parts=urllib.parse.urlsplit(value)
    if parts.scheme!='https' or not parts.hostname or parts.username or parts.password or parts.fragment:
        raise ValueError('DDNS check URL must be https without credentials')
    return value

def _hostname(value):
    if not isinstance(value,str) or len(value)>253 or not re.fullmatch(r'[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+',value):
        raise ValueError('Invalid Cloudflare record name')
    return value

def defaults():
    return {'enabled':False,'interval_minutes':DEFAULT_INTERVAL_MINUTES,
            'check_urls':list(DEFAULT_CHECK_URLS),'cloudflare':None,'insecure_permissions':False}

def load_config(root=None):
    """Parsed /data/ddns.toml, or defaults when absent.  Raises ValueError
    (key names only, never values of secrets) on a malformed file; callers
    that must keep the server running catch it and disable DDNS."""
    path=config_path(root)
    cfg=defaults()
    if not path.exists(): return cfg
    p.reject_symlinks(path,root)
    try: document=tomllib.loads(p.read_small(path,256*1024).decode())
    except (OSError,UnicodeDecodeError,tomllib.TOMLDecodeError) as e:
        raise ValueError('ddns.toml unreadable: '+type(e).__name__) from None
    if not isinstance(document,dict): raise ValueError('ddns.toml must contain tables')
    # Unknown keys are refused, not ignored: a typo (Enabld = true) must
    # not silently disable tracking, and a stray secret-bearing table
    # must not ride along unnoticed.
    for key in document:
        if key not in ('ddns','cloudflare'): raise ValueError('Unknown ddns.toml table: '+str(key)[:40])
    try: cfg['insecure_permissions']=bool(os.lstat(path).st_mode & 0o077)
    except OSError: pass
    node=document.get('ddns',{})
    if not isinstance(node,dict): raise ValueError('ddns.toml [ddns] must be a table')
    for key in node:
        if key not in ('Enabled','CheckIntervalMinutes','CheckUrls'):
            raise ValueError('Unknown DDNS setting: '+str(key)[:40])
    enabled=node.get('Enabled',False)
    if not isinstance(enabled,bool): raise ValueError('Invalid DDNS setting: Enabled')
    cfg['enabled']=enabled
    interval=node.get('CheckIntervalMinutes',DEFAULT_INTERVAL_MINUTES)
    if isinstance(interval,bool) or not isinstance(interval,int) or not 1<=interval<=1440:
        raise ValueError('Invalid DDNS setting: CheckIntervalMinutes (1-1440)')
    cfg['interval_minutes']=interval
    urls=node.get('CheckUrls',list(DEFAULT_CHECK_URLS))
    if not isinstance(urls,list) or not 1<=len(urls)<=8: raise ValueError('Invalid DDNS setting: CheckUrls (1-8 URLs)')
    cfg['check_urls']=[_check_url(u) for u in urls]
    cf=document.get('cloudflare')
    if cf is not None:
        if not isinstance(cf,dict): raise ValueError('ddns.toml [cloudflare] must be a table')
        for key in cf:
            if key not in ('Enabled','ZoneId','RecordId','RecordName','ApiToken','ApiTokenFile'):
                raise ValueError('Unknown Cloudflare setting: '+str(key)[:40])
        cf_enabled=cf.get('Enabled',False)
        if not isinstance(cf_enabled,bool): raise ValueError('Invalid Cloudflare setting: Enabled')
        if True:  # parse (and preserve on rewrite) even when disabled
            zone,record,name=cf.get('ZoneId'),cf.get('RecordId'),cf.get('RecordName')
            for key,value in (('ZoneId',zone),('RecordId',record)):
                if not isinstance(value,str) or not re.fullmatch(r'[A-Za-z0-9_-]{8,128}',value):
                    raise ValueError('Invalid Cloudflare setting: '+key)
            token,token_file=cf.get('ApiToken'),cf.get('ApiTokenFile')
            if bool(token)==bool(token_file):
                raise ValueError('Cloudflare needs exactly one of ApiToken / ApiTokenFile')
            if token is not None and (not isinstance(token,str) or not 8<=len(token)<=512 or any(c.isspace() for c in token)):
                raise ValueError('Invalid Cloudflare setting: ApiToken')
            if token_file is not None and (not isinstance(token_file,str) or not token_file.startswith('/') or len(token_file)>512):
                raise ValueError('Invalid Cloudflare setting: ApiTokenFile (absolute path)')
            cfg['cloudflare']={'enabled':cf_enabled,'zone_id':zone,'record_id':record,'record_name':_hostname(name),
                               'api_token':token,'api_token_file':token_file}
    return cfg

def render_config(cfg):
    """ddns.toml text for configure; keeps an existing Cloudflare section
    (including its token) when cfg carries one."""
    lines=['# Dynamic global IPv4 tracking. See README (DDNS).',
           '# This file may hold a Cloudflare API token: keep it private;',
           '# it is excluded from backups.','[ddns]',
           'Enabled = '+('true' if cfg['enabled'] else 'false'),
           'CheckIntervalMinutes = '+str(cfg['interval_minutes']),
           'CheckUrls = ['+', '.join(json.dumps(u) for u in cfg['check_urls'])+']']
    cf=cfg.get('cloudflare')
    if cf:
        lines+=['','[cloudflare]','Enabled = '+('true' if cf.get('enabled',True) else 'false'),
                'ZoneId = '+json.dumps(cf['zone_id']),
                'RecordId = '+json.dumps(cf['record_id']),
                'RecordName = '+json.dumps(cf['record_name'])]
        if cf.get('api_token_file'): lines.append('ApiTokenFile = '+json.dumps(cf['api_token_file']))
        else: lines.append('ApiToken = '+json.dumps(cf['api_token']))
    return '\n'.join(lines)+'\n'

def write_config(cfg,root=None):
    path=config_path(root)
    p.reject_symlinks(path,root)
    p.atomic(path,render_config(cfg))  # mkstemp: mode 0600

class _HttpsRedirects(urllib.request.HTTPRedirectHandler):
    # A check URL is https-only; a redirect must not downgrade it to
    # http or smuggle credentials into the request.
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        parts=urllib.parse.urlsplit(newurl)
        if parts.scheme!='https' or parts.username or parts.password: return None
        return super().redirect_request(req,fp,code,msg,headers,newurl)

class _NoRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl): return None

def _default_opener(redirects=True):
    handler=_HttpsRedirects() if redirects else _NoRedirects()
    return urllib.request.build_opener(handler).open

def fetch_public_ip(urls=None,opener=None,timeout=FETCH_TIMEOUT):
    """Current global IPv4 as text, or None.  Tries each echo service in
    order; a reply that is not a global IPv4 is ignored, never trusted."""
    opener=opener or _default_opener()
    for url in (urls or DEFAULT_CHECK_URLS):
        try:
            request=urllib.request.Request(url,headers={'User-Agent':USER_AGENT})
            with opener(request,timeout=timeout) as response:
                body=response.read(256).decode('ascii','strict').strip()
        except Exception:  # network, TLS, HTTP, decoding: try the next service
            continue
        if p.public_ipv4(body): return body
    return None

def _cloudflare_token(cf):
    if cf.get('api_token'): return cf['api_token']
    token_path=Path(cf['api_token_file'])
    try:
        if os.lstat(token_path).st_mode & 0o077:
            raise ValueError('Cloudflare token file must be mode 0600 (not group/other accessible)')
    except OSError:
        raise ValueError('Cloudflare token file unreadable') from None
    try: raw=p.read_small(token_path,4096).decode().strip()
    except (OSError,UnicodeDecodeError,ValueError):
        # e.g. root-owned 0600 file: unreadable for UID 10000.  A plain
        # OSError would escape callers that only expect ValueError.
        raise ValueError('Cloudflare token file unreadable (owner must be UID 10000, mode 0600)') from None
    if not raw or any(c.isspace() for c in raw): raise ValueError('Cloudflare token file is empty or malformed')
    return raw

def update_cloudflare(cf,ip,opener=None,timeout=FETCH_TIMEOUT):
    """PATCH the configured A record to `ip`.  Returns True on success;
    raises ValueError with a sanitized message (never the token)."""
    if not p.public_ipv4(ip): raise ValueError('Refusing to publish a non-global IPv4 to Cloudflare')
    if not cf.get('enabled',True): raise ValueError('Cloudflare DNS update is disabled in ddns.toml')
    opener=opener or _default_opener(redirects=False)
    url=f"{CLOUDFLARE_API}/zones/{cf['zone_id']}/dns_records/{cf['record_id']}"
    body=json.dumps({'type':'A','name':cf['record_name'],'content':ip,'ttl':60,'proxied':False}).encode()
    request=urllib.request.Request(url,data=body,method='PATCH',headers={
        'Authorization':'Bearer '+_cloudflare_token(cf),'Content-Type':'application/json',
        'User-Agent':USER_AGENT})
    try:
        with opener(request,timeout=timeout) as response:
            result=json.loads(response.read(65536).decode('utf-8','replace'))
    except urllib.error.HTTPError as e:
        raise ValueError(f'Cloudflare DNS update failed (HTTP {e.code})') from None
    except Exception as e:
        raise ValueError('Cloudflare DNS update failed: '+type(e).__name__) from None
    if not isinstance(result,dict) or result.get('success') is not True:
        raise ValueError('Cloudflare DNS update was not confirmed')
    return True

def read_pending(root=None):
    """Address recorded by a previous run for the next start, or None."""
    path=(p.DATA if root is None else Path(root))/PENDING_NAME
    try:
        p.reject_symlinks(path,root)
        value=p.read_small(path,64).decode().strip()
    except (OSError,ValueError,UnicodeDecodeError):
        return None
    return value if p.public_ipv4(value) else None

def write_pending(ip,root=None):
    if not p.public_ipv4(ip): raise ValueError('Refusing to record a non-global IPv4')
    p.atomic((p.DATA if root is None else Path(root))/PENDING_NAME,ip+'\n')

def clear_pending(root=None):
    ((p.DATA if root is None else Path(root))/PENDING_NAME).unlink(missing_ok=True)
