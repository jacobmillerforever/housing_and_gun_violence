"""Mirror the validated geographic release into its dedicated private GCS prefix."""
import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import threading
import time

import requests

from build_citywide_geography import DEST, read
from provision_citywide import BUCKET, session


PREFIX='releases/citywide-2010-2025-v1/citywide/'
API=f'https://storage.googleapis.com/storage/v1/b/{BUCKET}/o'


def paths():
    manifest=json.loads((DEST/'geography-release.json').read_bytes())
    files={'geography-release.json'}
    for layer in ('groups','wards'):
        name=f'geography/{layer}.json.gz';files.add(name)
        files.update(f'areas/{layer}/{a["id"]}.json.gz' for a in read(DEST/name)['areas'])
    for shard in manifest['shards']:
        files.update(f'{kind}/{shard}.json.gz' for kind in ('plots','footprints'))
    files.update(f'shootings/{i}.json.gz' for i in range(51))
    return sorted(files)


def upload():
    files=paths();checks={f:base64.b64encode(hashlib.md5((DEST/f).read_bytes()).digest()).decode() for f in files}
    auth=session();local=threading.local()
    def remote():
        result={}
        # The sibling evidence/aerial prefixes can have millions of entries.
        for folder in ('areas/','plots/','footprints/','geography/','shootings/','geography-release.json'):
            params={'prefix':PREFIX+folder,'fields':'nextPageToken,items(name,md5Hash)','maxResults':'1000'}
            while True:
                response=auth.get(API,params=params,timeout=60);response.raise_for_status();data=response.json()
                result.update({x['name'][len(PREFIX):]:x['md5Hash'] for x in data.get('items',[])})
                if 'nextPageToken' not in data: break
                params['pageToken']=data['nextPageToken']
        return result
    existing=remote()
    if any(checks.get(n)!=v for n,v in existing.items()):
        raise ValueError('The private geographic release prefix contains different objects')
    def put(f):
        if not hasattr(local,'client'):
            local.client=requests.Session();local.client.headers.update(auth.headers)
        url=f'https://storage.googleapis.com/upload/storage/v1/b/{BUCKET}/o'
        params={'name':PREFIX+f,'uploadType':'media','ifGenerationMatch':'0','fields':'md5Hash'}
        headers={'Content-Type':'application/gzip' if f.endswith('.gz') else 'application/json'}
        payload=(DEST/f).read_bytes()
        for retry in range(6):
            try:
                r=local.client.post(url,params=params,headers=headers,data=payload,timeout=(15,60))
            except requests.RequestException:
                if retry==5: raise
                time.sleep(2**retry);continue
            if r.status_code==412: return # verified with checksum in final inventory
            if r.status_code in (408,429,500,502,503,504) and retry<5:
                time.sleep(2**retry);continue
            r.raise_for_status()
            if r.json()['md5Hash']!=checks[f]: raise ValueError('Cloud checksum mismatch: '+f)
            return
    todo=[f for f in files if f not in existing]
    with ThreadPoolExecutor(max_workers=12) as pool:
        for i,_ in enumerate(pool.map(put,todo),1):
            if i%500==0: print(f'Uploaded {i:,} of {len(todo):,} new geographic files.',flush=True)
    if remote()!=checks: raise ValueError('Private GCS inventory differs from verified local files')
    print(f'Verified {len(files):,} objects and {sum((DEST/f).stat().st_size for f in files):,} bytes at gs://{BUCKET}/{PREFIX}.')


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--upload-private',required=True,action='store_true')
    parser.parse_args();upload()
