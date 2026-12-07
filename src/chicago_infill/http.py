import json
import gzip
import os
import time
import threading
import requests

NETWORK_SLOTS=threading.BoundedSemaphore(3)

class AccessError(RuntimeError):
    pass

class Client:
    def __init__(self):
        self.session=requests.Session()
        self.session.headers['User-Agent']='chicago-infill-research/0.1 (public data; modest concurrency)'

    def get(self,url,params=None):
        with NETWORK_SLOTS:
            return self._get(url,params)

    def _get(self,url,params=None):
        headers={}
        if os.environ.get('SOCRATA_APP_TOKEN') and ('socrata' in url or 'data.cityofchicago.org' in url or 'datacatalog.cookcountyil.gov' in url):
            headers['X-App-Token']=os.environ['SOCRATA_APP_TOKEN']
        for attempt in range(5):
            try:
                r=self.session.get(url,params=params,headers=headers,timeout=(20,240))
                if r.status_code in (429,500,502,503,504):
                    if attempt==4:raise AccessError(f'HTTP {r.status_code}; retries exhausted')
                    time.sleep(min(30,float(r.headers.get('Retry-After',2**attempt))))
                    continue
                if not r.ok:raise AccessError(f'HTTP {r.status_code}: {r.text[:300]}')
                return r
            except (requests.Timeout,requests.ConnectionError) as e:
                if attempt==4:raise AccessError(type(e).__name__+'; retries exhausted') from None
                time.sleep(min(30,2**attempt))
        raise AccessError('request failed')

    def json(self,url,params=None):
        r=self.get(url,params)
        return r,decode_json(r.content)

    def post_json(self,url,params):
        """Read-only ArcGIS query via supported POST to avoid URL length limits."""
        with NETWORK_SLOTS:
            for attempt in range(5):
                try:
                    r=self.session.post(url,data=params,timeout=(20,240))
                    if r.status_code in (429,500,502,503,504):raise requests.ConnectionError('transient HTTP '+str(r.status_code))
                    if not r.ok:raise AccessError(f'Query HTTP {r.status_code}: {r.text[:300]}')
                    return r,decode_json(r.content)
                except (requests.Timeout,requests.ConnectionError):
                    if attempt==4:raise AccessError('POST query failed after retries') from None
                    time.sleep(min(30,2**attempt))

    def stream_gzip(self,url,params,path):
        with NETWORK_SLOTS:
            return self._stream_gzip(url,params,path)

    def _stream_gzip(self,url,params,path):
        """One complete HTTP response; restart unfinished response on transient failure."""
        headers={}
        if os.environ.get('SOCRATA_APP_TOKEN'):headers['X-App-Token']=os.environ['SOCRATA_APP_TOKEN']
        temporary=path.with_suffix(path.suffix+'.inprogress')
        for attempt in range(5):
            try:
                with self.session.get(url,params=params,headers=headers,timeout=(20,240),stream=True) as r:
                    if r.status_code in (429,500,502,503,504):
                        raise requests.ConnectionError('Transient HTTP '+str(r.status_code))
                    if not r.ok:raise AccessError('Export HTTP '+str(r.status_code))
                    with gzip.open(temporary,'wb',compresslevel=3) as f:
                        first=True
                        for chunk in r.iter_content(1024*1024):
                            if first:
                                if chunk.lstrip().startswith((b'<',b'{',b'[')):raise AccessError('Export returned HTML/JSON instead of CSV')
                                first=False
                            f.write(chunk)
                temporary.replace(path)
                return
            except (requests.Timeout,requests.ConnectionError,requests.exceptions.ChunkedEncodingError):
                if attempt==4:raise AccessError('Stream failed after retries; incomplete response is not committed') from None
                time.sleep(2**attempt)

def decode_json(body):
    if body.lstrip().startswith(b'<'):raise AccessError('HTML response in place of JSON (possibly missing key/access restriction)')
    try:j=json.loads(body)
    except (ValueError,UnicodeDecodeError):raise AccessError('Malformed JSON response') from None
    if isinstance(j,dict) and ('error' in j or j.get('code','').startswith('query.')):
        raise AccessError('API error: '+str(j)[:400])
    return j
