"""Bounded, opaque, add-only phone spool. No filenames, media keys or plaintext here."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib, hmac, json, re, threading, shutil, os, tempfile
from pathlib import Path

LIMIT=1024**3
CHUNK=8*1024**2+32768
KEY=r"[a-f0-9]{64}"
PART=KEY+r"\.[0-9]{6}"
lock=threading.Lock()

def relay_directory():
    # systemd sets STATE_DIRECTORY for units with StateDirectory=, even under python -I.
    return Path(os.environ.get("LIFERECORD_RELAY_DATA") or os.environ.get("STATE_DIRECTORY") or "./relay")


def init(root):
    global store, hashes
    store=root
    hashes=(Path(os.environ.get("CREDENTIALS_DIRECTORY",str(store)))/"auth").read_text().split()
    assert len(hashes)==2 and all(re.fullmatch(KEY,h) for h in hashes)
    for tmp in store.glob('*.writing'): tmp.unlink()

def put(p,body):
    tmp=p.with_name(p.name+'.writing')
    try:
        with tmp.open('xb') as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp,p)
    finally:tmp.unlink(missing_ok=True)

class Handler(BaseHTTPRequestHandler):
    protocol_version='HTTP/1.1'
    def setup(self):
        super().setup()
        self.connection.settimeout(90)
    def log_message(self,*args):pass
    def send(self,code,data=b''):
        if code>=400:self.close_connection=True
        self.send_response(code)
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Type','application/octet-stream')
        self.send_header('Content-Length',str(len(data)))
        if self.close_connection:self.send_header('Connection','close')
        self.end_headers()
        self.wfile.write(data)

    def process(self):
        prefix='/v1/album/'
        if not self.path.startswith(prefix):return self.send(404)
        name=self.path[len(prefix):]
        auth=self.headers.get('Authorization','')
        token=auth.removeprefix('Bearer ')
        if not auth.startswith('Bearer ') or not re.fullmatch(KEY,token):return self.send(401)
        digest=hashlib.sha256(token.encode()).hexdigest()
        phone=hmac.compare_digest(digest,hashes[0])
        win=hmac.compare_digest(digest,hashes[1])
        if not phone and not win:return self.send(401)
        if self.headers.get('Transfer-Encoding'):return self.send(400)
        if self.command=='GET':
            if self.headers.get('Content-Length','0')!='0':return self.send(400)
            if name=='status':
                with lock:
                    done=(store/'done').read_text() if (store/'done').exists() else ''
                    parts=sorted(f.name for f in store.iterdir() if re.fullmatch(PART,f.name))
                    if phone:parts.extend(f.name[:-3] for f in store.glob('*.ok'))
                return self.send(200,json.dumps(dict(done=done.splitlines() if phone else [],parts=parts)).encode())
            if win and re.fullmatch(PART,name):
                try:return self.send(200,(store/name).read_bytes())
                except FileNotFoundError:return self.send(404)
            return self.send(403)
        length=self.headers.get('Content-Length','')
        if not re.fullmatch('[0-9]{1,8}',length) or int(length)>CHUNK:return self.send(413)
        n=int(length)
        data=self.rfile.read(n)
        if len(data)!=n:return self.send(400)
        with lock:
            code=self.commit(name,data,phone,win)
        return self.send(code)

    def commit(self,name,data,phone,win):
        if phone and re.fullmatch(PART,name) and len(data)>28:
            if (store/name).exists() or (store/(name+'.ok')).exists():return 200
            if sum(f.stat().st_size for f in store.iterdir())+len(data)>LIMIT or shutil.disk_usage(store).free<2*1024**3+len(data):return 507
            put(store/name,data)
            return 201
        if win and name=='done':
            if any(not re.fullmatch(KEY.encode(),k) for k in data.splitlines()):return 400
            put(store/'done',data)
            return 200
        if win and name=='ack':
            try:ack=json.loads(data)
            except ValueError:return 400
            if not isinstance(ack,dict) or not all(isinstance(k,str) and re.fullmatch(PART,k) and state in ('staged','saved') for k,state in ack.items()):return 400
            for k,state in ack.items():
                f=store/k
                if state=='staged' and f.is_file():put(store/(k+'.ok'),b'1')
                f.unlink(missing_ok=True)
                if state=='saved':
                    for old in store.glob(k[:64]+'.*.ok'):old.unlink()
            return 200
        return 403
    def do_GET(self):self.process()
    def do_PUT(self):self.process()

if __name__=='__main__':
    os.umask(0o077)
    init(relay_directory())
    ThreadingHTTPServer(('127.0.0.1',18768),Handler).serve_forever()
