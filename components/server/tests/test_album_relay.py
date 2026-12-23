import os
import hashlib, http.client, json, tempfile, threading, unittest
from pathlib import Path
from unittest.mock import patch
from liferecord import album_relay as relay

class RelayTest(unittest.TestCase):
    def test_relay_directory(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(relay.relay_directory(), Path("relay"))
            os.environ["STATE_DIRECTORY"] = "service"
            self.assertEqual(relay.relay_directory(), Path("service"))
            os.environ["LIFERECORD_RELAY_DATA"] = "chosen"
            self.assertEqual(relay.relay_directory(), Path("chosen"))

    def test_scopes_capacity_and_ack(self):
        with tempfile.TemporaryDirectory() as d:
            push,pull='1'*64,'2'*64
            base=Path(d)
            auth=' '.join(hashlib.sha256(x.encode()).hexdigest() for x in (push,pull))
            (base/'auth').write_text(auth)
            relay.init(base)
            srv=relay.ThreadingHTTPServer(('127.0.0.1',0),relay.Handler)
            thread=threading.Thread(target=srv.serve_forever,daemon=True)
            thread.start()
            def call(token,path,body=None):
                c=http.client.HTTPConnection(*srv.server_address,timeout=5)
                c.request('GET' if body is None else 'PUT','/v1/album/'+path,body,{'Authorization':'Bearer '+token})
                r=c.getresponse()
                answer=r.status,r.read()
                c.close()
                return answer
            try:
                name='a'*64+'.000001'
                self.assertEqual(call('', 'status')[0],401)
                self.assertEqual(call(push,'../auth',b'X'*80)[0],403)
                self.assertEqual(call(push,name,b'X'*80)[0],201)
                self.assertEqual(call(push,name,b'Z'*80)[0],200)
                self.assertEqual(call(push,name)[0],403)
                self.assertEqual(call(pull,name),(200,b'X'*80))
                with patch.object(relay,'LIMIT',30):
                    self.assertEqual(call(push,'b'*64+'.000000',b'x'*80)[0],507)
                ack=json.dumps({name:'staged'}).encode()
                self.assertEqual(call(push,'ack',ack)[0],403)
                self.assertTrue((base/name).exists())
                self.assertEqual(call(pull,'ack',ack)[0],200)
                self.assertFalse((base/name).exists())
                self.assertEqual(json.loads(call(push,'status')[1])['parts'],[name])
                self.assertEqual(json.loads(call(pull,'status')[1])['parts'],[])
                self.assertEqual(call(pull,'ack',json.dumps({name:'saved'}).encode())[0],200)
                self.assertEqual(json.loads(call(push,'status')[1])['parts'],[])
            finally:
                srv.shutdown()
                srv.server_close()
                thread.join(2)
