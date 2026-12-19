"""Bounded receive for one console reply (JSON object, or a line of text)."""
import json,socket,time

def possible_json(raw):
    # '[Server] hello' is text, not a JSON array: only treat a leading bracket
    # as JSON when what follows could actually start a JSON value/object.
    raw=raw.lstrip()
    if raw.startswith(b'{'):
        rest=raw[1:].lstrip(); return not rest or rest[:1] in (b'"',b'}')
    if raw.startswith(b'['):
        rest=raw[1:].lstrip(); return not rest or rest[:1] in b'"{[-0123456789tfn]'
    return False

def receive(sock,timeout=5,idle=.35,limit=1024*1024):
    data=bytearray(); deadline=time.monotonic()+timeout; original=sock.gettimeout()
    try:
        while True:
            remaining=deadline-time.monotonic()
            if remaining<=0: raise TimeoutError('RCON response deadline')
            # JSON can be split at any TCP byte. Raw textual responses have no
            # documented frame terminator; after first byte use a short idle gap.
            is_json=possible_json(bytes(data))
            # Leading whitespace/NUL is not a reply yet: keep the full deadline.
            sock.settimeout(remaining if not data.strip(b' \t\r\n\0') or is_json else min(idle,remaining))
            try:chunk=sock.recv(min(4096,limit+1-len(data)))
            except socket.timeout:
                if data.strip(b' \t\r\n\0') and not is_json:return bytes(data)
                raise
            if not chunk:
                if data.strip(b' \t\r\n\0') and not is_json:return bytes(data)
                raise ConnectionError('RCON closed before a complete JSON reply')
            data.extend(chunk)
            if len(data)>limit:raise ValueError('RCON response too large')
            raw=bytes(data).lstrip()
            if possible_json(raw):
                try:
                    _,end=json.JSONDecoder().raw_decode(raw.decode('utf-8'))
                    return raw[:len(raw.decode('utf-8')[:end].encode('utf-8'))]
                except (ValueError,UnicodeDecodeError):continue
            # No newline shortcut: a multi-line text reply must not be
            # truncated at its first line and desync the next response.
    finally:sock.settimeout(original)
