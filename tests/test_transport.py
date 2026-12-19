import socket,threading,time,unittest,sys,json
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'local'))
from rcon_recv import receive
class TransportTest(unittest.TestCase):
    def transfer(self,parts,delay=.04,**kw):
        a,b=socket.socketpair()
        def send():
            try:
                for item in parts:b.sendall(item);time.sleep(delay)
            except OSError:pass
            finally:b.close()
        t=threading.Thread(target=send);t.start()
        try:return receive(a,**kw)
        finally:a.close();t.join()
    def test_fragmented_three_players(self):
        expected={'playerInfo':[{'playerGuid':str(i),'playerCategory':'Owner' if i==0 else 'Unlisted','playerName':name,'inGame':True,'index':i} for i,name in enumerate(['Owner','Friend A','フレンドB'])]}
        raw=json.dumps(expected,ensure_ascii=False).encode();self.assertEqual(json.loads(self.transfer([raw[:5],raw[5:181],raw[181:193],raw[193:]])),expected)
    def test_text(self):self.assertEqual(self.transfer([b'OK',b' done']),b'OK done')
    def test_truncated(self):
        with self.assertRaises(ConnectionError):self.transfer([b'{"playerInfo":'])
    def test_limit(self):
        with self.assertRaises(ValueError):self.transfer([b'x'*30],limit=10)
    def test_timeout(self):
        a,b=socket.socketpair()
        try:
            with self.assertRaises(TimeoutError):receive(a,timeout=.05)
        finally:a.close();b.close()
