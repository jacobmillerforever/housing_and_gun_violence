"""Small credential-free cloud and verified remote ZIP helpers for context v2."""
import io
import hashlib
import json
from pathlib import Path
import time
from urllib.parse import quote


def sha(path):
    with Path(path).open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def atomic_json(path, value):
    path = Path(path); path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix+'.tmp')
    temp.write_text(json.dumps(value, indent=2, default=str, allow_nan=False)+'\n', encoding='utf-8')
    temp.replace(path)


def request(session, method, url, **kwargs):
    import requests
    kwargs.setdefault('timeout', (20, 120))
    for attempt in range(6):
        try:
            response = session.request(method, url, **kwargs)
            if response.status_code not in [408,429,500,502,503,504] or attempt == 5:
                return response
            response.close()
        except (requests.ConnectionError, requests.Timeout):
            if attempt == 5: raise
        time.sleep(min(2**attempt, 20))


class RemoteZip(io.RawIOBase):
    """Read only requested archive byte ranges; verify extracted member hashes."""
    def __init__(self, session, file_id, size):
        self.session = session; self.size = int(size); self.pos = 0
        self.url = 'https://www.googleapis.com/drive/v3/files/'+file_id+'?alt=media'
        self.cache = []; self.bytes_read = 0; self.range_requests = 0

    def seekable(self): return True
    def readable(self): return True
    def tell(self): return self.pos
    def seek(self, offset, whence=0):
        self.pos = int(offset if whence==0 else self.pos+offset if whence==1 else self.size+offset)
        if self.pos < 0: raise ValueError('Negative archive offset')
        return self.pos

    def read(self, count=-1):
        if count < 0: count = self.size-self.pos
        count = min(count, self.size-self.pos)
        if count <= 0: return b''
        start = self.pos; end = start+count
        for a,b,data in self.cache:
            if a <= start and end <= b:
                self.pos=end; return data[start-a:end-a]
        # ZIP header reads often immediately precede member reads.
        stop = min(self.size, max(end, start+65536))
        response = request(self.session, 'GET', self.url,
            headers={'Range':f'bytes={start}-{stop-1}'}, stream=True)
        self.range_requests += 1
        try:
            response.raise_for_status()
            expected = f'bytes {start}-{stop-1}/{self.size}'
            if response.status_code != 206 or response.headers.get('Content-Range') != expected:
                raise ValueError('Drive ignored or changed the requested byte range')
            data = response.content
            if len(data) != stop-start: raise ValueError('Truncated archive byte range')
        finally: response.close()
        self.bytes_read += len(data)
        self.cache.append((start,stop,data)); self.cache=self.cache[-8:]
        self.pos=end
        return data[:count]


def grouped_zip_members(archive,remote,members,gap=262144,maximum_span=64*1024*1024):
    """Coalesce adjacent tile payloads, avoiding an HTTP round trip per ZIP read."""
    infos=sorted((archive.getinfo(name) for name in members),key=lambda info:info.header_offset)
    groups=[]
    for info in infos:
        start=info.header_offset
        end=min(remote.size,start+30+len(info.filename.encode('utf-8'))+len(info.extra)+info.compress_size+4096)
        if groups and start-groups[-1][1]<=gap and end-groups[-1][0]<=maximum_span:
            groups[-1][1]=max(groups[-1][1],end);groups[-1][2].append(info)
        else:groups.append([start,end,[info]])
    for start,end,group in groups:
        remote.seek(start);remote.read(end-start)
        for info in group:yield info.filename,archive.read(info)


class Cloud:
    def __init__(self, bucket):
        import google.auth
        from google.auth.transport.requests import AuthorizedSession
        credentials,_ = google.auth.default(scopes=['https://www.googleapis.com/auth/cloud-platform'])
        self.session=AuthorizedSession(credentials); self.bucket=bucket

    def object_url(self, name):
        return f'https://storage.googleapis.com/storage/v1/b/{self.bucket}/o/{quote(name,safe="")}'

    def metadata(self, name):
        response=request(self.session,'GET',self.object_url(name))
        if response.status_code==404: return None
        response.raise_for_status(); return response.json()

    def get_json(self, name):
        response=request(self.session,'GET',self.object_url(name),params={'alt':'media'})
        if response.status_code==404:return None
        response.raise_for_status();return response.json()

    def download(self, name, target, checksum=None):
        target=Path(target); target.parent.mkdir(parents=True,exist_ok=True)
        if checksum and target.exists() and sha(target)==checksum:return target
        response=request(self.session,'GET',self.object_url(name),params={'alt':'media'},stream=True)
        response.raise_for_status(); partial=target.with_suffix(target.suffix+'.tmp')
        try:
            with partial.open('wb') as stream:
                for chunk in response.iter_content(4*1024*1024):stream.write(chunk)
        finally:response.close()
        if checksum and sha(partial)!=checksum:raise ValueError('GCS payload checksum mismatch: '+name)
        partial.replace(target);return target

    def upload(self, path, name, mutable=False):
        path=Path(path)
        import base64
        import requests
        with path.open('rb') as f: md5=base64.b64encode(hashlib.file_digest(f,'md5').digest()).decode()
        existing=self.metadata(name)
        if existing and not mutable:
            if existing.get('md5Hash')!=md5:raise ValueError('Immutable cloud object differs: '+name)
            return
        params={'uploadType':'media','name':name}
        if not mutable:params['ifGenerationMatch']='0'
        # Reopen each retry so a partial POST cannot truncate a resumed object.
        for attempt in range(6):
            try:
                with path.open('rb') as f:
                    response=self.session.post(f'https://storage.googleapis.com/upload/storage/v1/b/{self.bucket}/o',
                        params=params,headers={'Content-Type':'application/octet-stream'},data=f,timeout=(20,300))
            except (requests.ConnectionError,requests.Timeout):
                existing=self.metadata(name)
                if existing and existing.get('md5Hash')==md5:return
                if attempt==5:raise
                time.sleep(min(2**attempt,20));continue
            if response.ok:
                if response.json().get('md5Hash')!=md5:raise ValueError('GCS upload checksum mismatch')
                return
            if response.status_code==412 and not mutable and self.metadata(name).get('md5Hash')==md5:return
            if response.status_code not in [408,429,500,502,503,504] or attempt==5:response.raise_for_status()
            time.sleep(min(2**attempt,20))
