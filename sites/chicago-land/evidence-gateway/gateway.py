"""Private, read-only derivative and verified JPEG gateway for Lot by Lot.

Routing never accepts a source archive path or a bucket name from a visitor.
Only eligible plot/year/view receipts can produce JPEG or outline responses.
"""
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import gzip
import hashlib
import io
import json
import logging
import re
import struct
import threading
from urllib.parse import quote
import zipfile

import google.auth
from google.auth.transport.requests import AuthorizedSession
from PIL import Image, ImageFilter
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

RELEASE_BUCKET="chicagolotbylot-atlas-prod"
RELEASE_PREFIX="releases/citywide-2010-2025-v1/"
SOURCE_BUCKET="project-caafc333-0da1-4781-8c8-parcel-runs"
SOURCE_PREFIXES=("inference-cache/parcel-images-v2-v1/","cmap-training-sample-v1-20261027/imagery/",
                 "site-state-context-v2-20261027/wide/")
STATIC=re.compile(r"citywide/(?:aerial|geography|areas|plots|footprints|shootings|evidence)/[a-zA-Z0-9_./-]+\.(?:bin|pack|json(?:\.gz)?|webp)\Z")
STATIC_FILES={"citywide/geography-release.json","citywide/release.json","citywide/aerial-release.json"}
PLOT=r"plot_[a-f0-9]{20}"
IMAGE=re.compile(rf"/v1/plots/({PLOT})/(20(?:1[0-9]|2[0-5]))/(close\.jpg|wide\.jpg|outline\.png)\Z")
CASE=re.compile(rf"/v1/plots/({PLOT})\.json\Z")
TILE=re.compile(r"/citywide/aerial/(20(?:1[0-9]|2[0-5]))/(1[0-9]|20)/(0|[1-9]\d{0,6})/(0|[1-9]\d{0,6})\.webp\Z")
RANGE=re.compile(r"bytes=(\d+)-(\d+)\Z")
local=threading.local()
pool=ThreadPoolExecutor(max_workers=16)
year_locks={str(y):threading.Lock() for y in range(2010,2026)}


class Missing(Exception):
    pass


def session():
    if not hasattr(local,"session"):
        creds,_=google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_only"])
        local.session=AuthorizedSession(creds)
        local.session.mount("https://",HTTPAdapter(max_retries=Retry(total=3,backoff_factor=.3,
            status_forcelist=[408,429,500,502,503,504],allowed_methods=["GET","HEAD"])))
    return local.session


def url(bucket,name):
    return f"https://storage.googleapis.com/storage/v1/b/{bucket}/o/{quote(name,safe='')}"


@lru_cache(maxsize=2048)
def metadata(bucket,name,generation=None):
    params={"fields":"size,generation,md5Hash"}
    if generation is not None:
        params["generation"]=str(generation)
    with session().get(url(bucket,name),params=params,timeout=(5,20)) as res:
        if res.status_code==404:
            raise Missing
        res.raise_for_status()
        record=res.json()
    if generation is not None and str(record["generation"])!=str(generation):
        raise ValueError("Archive version changed")
    return int(record["size"]),str(record["generation"]),record.get("md5Hash")


def media(bucket,name,generation,start=None,end=None,stream=False):
    headers={"Accept-Encoding":"identity"}
    if start is not None:
        headers["Range"]=f"bytes={start}-{end}"
    response=session().get(url(bucket,name),params={"alt":"media","generation":generation},headers=headers,
                           timeout=(5,40),stream=True)
    try:
        if response.status_code==404:
            raise Missing
        response.raise_for_status()
        if start is not None:
            cr=response.headers.get("Content-Range","")
            if response.status_code!=206 or not cr.startswith(f"bytes {start}-{end}/"):
                raise ValueError("Mismatched archive byte range")
        if stream:
            return response
        body=response.content
        if start is not None and len(body)!=end-start+1:
            raise ValueError("Truncated archive range")
        return body
    finally:
        if not stream or not 200<=response.status_code<300:
            response.close()


@lru_cache(maxsize=2048)
def pack_header(relative):
    key=RELEASE_PREFIX+relative
    size,generation,_=metadata(RELEASE_BUCKET,key)
    offsets=struct.unpack("<257I",media(RELEASE_BUCKET,key,generation,0,1027))
    if sorted(offsets)!=list(offsets) or offsets[0]!=1028 or offsets[-1]!=size:
        raise ValueError("Invalid lookup directory")
    return generation,offsets


@lru_cache(maxsize=128)
def section(relative,number):
    generation,offsets=pack_header(relative)
    start,stop=offsets[number:number+2]
    if start==stop:
        return {}
    if stop-start>4_000_000:
        raise ValueError("Oversized lookup member")
    content=media(RELEASE_BUCKET,RELEASE_PREFIX+relative,generation,start,stop-1)
    return json.loads(gzip.decompress(content))


def lookup(root,plot):
    return section(f"{root}/{plot[5]}.pack",int(plot[6:8],16)).get(plot)


def evidence(plot):
    facet_names=("base","features","geometry","cmap","permits","classes","map-permits")
    def get(facet):
        return lookup("citywide/evidence/"+facet,plot)
    found=dict(zip(facet_names,pool.map(get,facet_names),strict=True))
    if found["base"] is None:
        raise Missing
    if found["features"] is None or len(found["features"])!=16:
        raise ValueError("Incomplete evidence")
    return json.dumps({k:v for k,v in found.items() if v is not None},separators=(",",":"),ensure_ascii=False).encode()


@lru_cache(maxsize=16)
def archives(year):
    key=RELEASE_PREFIX+f"private/model-index/{year}/archives.json"
    size,generation,_=metadata(RELEASE_BUCKET,key)
    if size>2_000_000:
        raise ValueError("Invalid archive dictionary")
    return json.loads(media(RELEASE_BUCKET,key,generation))


class ArchiveView(io.RawIOBase):
    """Private seekable ZIP interface. Each request maintains its own read cursor."""
    def __init__(self,bucket,name,generation):
        self.bucket,self.name,self.generation=bucket,name,generation
        self.size,self.generation,_=metadata(bucket,name,generation)
        self.pos=0
        self.cache=(0,b"")

    def readable(self): return True
    def seekable(self): return True
    def tell(self): return self.pos

    def seek(self,position,whence=0):
        self.pos=position + (0 if whence==0 else self.pos if whence==1 else self.size)
        if self.pos<0:
            raise OSError("Invalid ZIP offset")
        return self.pos

    def read(self,count=-1):
        end=min(self.size,self.pos+count) if count>=0 else self.size
        if end<=self.pos:
            return b""
        start=self.pos
        cache_start,cached=self.cache
        if not cache_start<=start<end<=cache_start+len(cached):
            if start>=self.size-65536:
                cache_start=max(0,self.size-65536)
                cached=archive_tail(self.bucket,self.name,self.generation,cache_start,self.size)
            else:
                cache_start=start
                stop=min(self.size,max(end,start+65536))
                if stop-start>8_000_000:
                    raise ValueError("Unexpected ZIP member/directory size")
                cached=media(self.bucket,self.name,self.generation,start,stop-1)
            self.cache=cache_start,cached
        self.pos=end
        return cached[start-cache_start:end-cache_start]


@lru_cache(maxsize=64)
def archive_tail(bucket,name,generation,start,size):
    return media(bucket,name,generation,start,size-1)


def checked_image(plot,year,view):
    row=lookup(f"private/model-index/{year}",plot)
    if not row:
        raise Missing
    archive_index,member,digest=(row[:3] if view=="close.jpg" else row[3:6])
    if view=="outline.png":
        member,digest=row[6:]
    bucket,name,generation=archives(year)[archive_index]
    if bucket!=SOURCE_BUCKET or not name.startswith(SOURCE_PREFIXES) or not name.endswith(".zip"):
        raise ValueError("Unexpected image source")
    with ArchiveView(bucket,name,generation) as remote, zipfile.ZipFile(remote) as archive:
        info=archive.getinfo(member)
        if info.file_size>4_000_000:
            raise ValueError("Oversize image member")
        content=archive.read(info)
    if hashlib.sha256(content).hexdigest()!=digest:
        raise ValueError("Image receipt mismatch")
    with Image.open(io.BytesIO(content)) as im:
        im.load()
        if im.size!=(384,384):
            raise ValueError("Unexpected study image dimensions")
        if view!="outline.png":
            if im.format!="JPEG" or im.mode!="RGB":
                raise ValueError("Unexpected model image format")
            return content
        if im.format!="PNG":
            raise ValueError("Unexpected model mask format")
        # The output is an outline derived from the archived, checksum-verified mask.
        mask=im.convert("L").point(lambda x:255 if x else 0)
        with mask.filter(ImageFilter.MaxFilter(5)) as outside, mask.filter(ImageFilter.MinFilter(3)) as inside:
            from PIL import ImageChops
            dark=Image.new("RGBA",mask.size,(35,41,25,255))
            dark.putalpha(ImageChops.subtract(outside,inside))
            light=Image.new("RGBA",mask.size,(239,241,147,255))
            light.putalpha(ImageChops.subtract(mask,inside))
            dark.alpha_composite(light)
            result=io.BytesIO()
            dark.save(result,format="PNG")
            return result.getvalue()


def respond(start,status,body,mime,extra=()):
    start(status,[("Content-Type",mime),("Content-Length",str(len(body))),("X-Content-Type-Options","nosniff"),
          ("Cache-Control","private, max-age=86400" if status.startswith("200") else "no-store"),*extra])
    return [body]


def asset(path,environ,start):
    key=RELEASE_PREFIX+path
    size,generation,digest=metadata(RELEASE_BUCKET,key)
    tag='"'+(digest or generation)+'"'
    base=[("ETag",tag),("Cache-Control","private, max-age=86400"),("Accept-Ranges","bytes"),("X-Content-Type-Options","nosniff")]
    if environ.get("HTTP_IF_NONE_MATCH")==tag:
        start("304 Not Modified",base)
        return []
    status="200 OK"
    left,right=None,None
    length=size
    if value:=environ.get("HTTP_RANGE"):
        match=RANGE.fullmatch(value)
        if not match or int(match[1])>int(match[2]) or int(match[1])>=size:
            return respond(start,"416 Range Not Satisfiable",b"","text/plain",[("Content-Range","bytes */"+str(size))])
        left,right=int(match[1]),min(int(match[2]),size-1)
        length=right-left+1
        base.append(("Content-Range",f"bytes {left}-{right}/{size}"))
        status="206 Partial Content"
    mime="application/json" if path.endswith(".json") else "image/webp" if path.endswith(".webp") else "application/gzip" if path.endswith(".gz") else "application/octet-stream"
    headers=[*base,("Content-Type",mime),("Content-Length",str(length))]
    if environ["REQUEST_METHOD"]=="HEAD":
        start(status,headers)
        return []
    response=media(RELEASE_BUCKET,key,generation,left,right,stream=True)
    start(status,headers)
    def stream():
        try:
            yield from response.raw.stream(128*1024,decode_content=False)
        finally:
            response.close()
    return stream()


@lru_cache(maxsize=16)
def annual_tiles(year):
    folder=RELEASE_PREFIX+"citywide/aerial/"+year+"/"
    index_key=folder+"index.json"
    archive=folder+"tiles.bin"
    index_size,index_gen,_=metadata(RELEASE_BUCKET,index_key)
    if index_size>16_000_000:
        raise ValueError("Invalid aerial index")
    data=json.loads(media(RELEASE_BUCKET,index_key,index_gen))
    size,generation,_=metadata(RELEASE_BUCKET,archive)
    cells={}
    for z,rows in data.items():
        if not z.isdigit():
            continue
        for y,row in rows.items():
            if len(row)%3:
                raise ValueError("Invalid aerial index row")
            for i in range(0,len(row),3):
                x,offset,count=row[i:i+3]
                if not 0<count<=4_000_000 or not 0<=offset<=size-count:
                    raise ValueError("Invalid indexed aerial range")
                cells[(int(z),x,int(y))]=(offset,count)
    return archive,generation,cells


def tile_image(match,environ,start):
    year=match[1]
    with year_locks[year]:
        archive,generation,cells=annual_tiles(year)
    key=tuple(map(int,match.groups()[1:]))
    record=cells.get(key)
    if record is None:
        raise Missing
    offset,count=record
    tag=f'"{year}-{generation}-{offset}-{count}"'
    headers=[("ETag",tag),("Cache-Control","private, max-age=86400"),
             ("X-Content-Type-Options","nosniff")]
    if environ.get("HTTP_IF_NONE_MATCH")==tag:
        start("304 Not Modified",headers)
        return []
    headers.extend([("Content-Type","image/webp"),("Content-Length",str(count))])
    if environ["REQUEST_METHOD"]=="HEAD":
        start("200 OK",headers)
        return []
    body=media(RELEASE_BUCKET,archive,generation,offset,offset+count-1)
    if body[:4]!=b"RIFF" or body[8:12]!=b"WEBP":
        raise ValueError("Aerial index does not reference a WebP image")
    start("200 OK",headers)
    return [body]


def application(environ,start_response):
    try:
        path=environ.get("PATH_INFO","")
        if environ.get("REQUEST_METHOD") not in ("HEAD","GET"):
            return respond(start_response,"405 Method Not Allowed",b"","text/plain",[("Allow","GET, HEAD")])
        if path=="/health":
            return respond(start_response,"200 OK",b"ok","text/plain")
        if match:=TILE.fullmatch(path):
            return tile_image(match,environ,start_response)
        name=path.removeprefix("/")
        if (".." not in name and "//" not in name and (name in STATIC_FILES or STATIC.fullmatch(name))):
            return asset(name,environ,start_response)
        if m:=CASE.fullmatch(path):
            body=evidence(m[1])
            mime="application/json"
            if "gzip" in environ.get("HTTP_ACCEPT_ENCODING",""):
                return respond(start_response,"200 OK",gzip.compress(body,mtime=0),mime,[("Content-Encoding","gzip"),("Vary","Accept-Encoding")])
        elif m:=IMAGE.fullmatch(path):
            body=checked_image(m[1],int(m[2]),m[3])
            mime="image/png" if m[3].endswith("png") else "image/jpeg"
        else:
            raise Missing
        return respond(start_response,"200 OK",body,mime)
    except Missing:
        return respond(start_response,"404 Not Found",b"Not found","text/plain")
    except Exception as exc:
        # HTTP clients and public log lines never receive source bucket paths or credentials.
        logging.error("Atlas source request failed (%s)",type(exc).__name__)
        return respond(start_response,"503 Service Unavailable",b"Evidence temporarily unavailable","text/plain")
