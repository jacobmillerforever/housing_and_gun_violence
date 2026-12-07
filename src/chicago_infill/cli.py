import argparse
import concurrent.futures
import threading
from datetime import date
from pathlib import Path
import yaml
from .download import download_socrata

def config(root):return yaml.safe_load((root/'config/sources.yaml').read_text(encoding='utf8'))

def main():
    p=argparse.ArgumentParser(prog='infill')
    p.add_argument('--root',type=Path,default=Path.cwd())
    sub=p.add_subparsers(dest='command',required=True)
    sub.add_parser('sources');sub.add_parser('status');sub.add_parser('validate')
    inspection_parser=sub.add_parser('inspect')
    inspection_parser.add_argument('--source',action='append',help='Refresh selected source diagnostics while retaining prior inspection results')
    sub.add_parser('notebook')
    crime_parser=sub.add_parser('crime',help='Import and prepare local crime/public-safety exports')
    crime_sub=crime_parser.add_subparsers(dest='crime_command',required=True)
    crime_import=crime_sub.add_parser('import')
    crime_import.add_argument('--bundle',type=Path,default=Path('for_abandoned_lots'))
    crime_prepare=crime_sub.add_parser('prepare')
    crime_prepare.add_argument('--run',help='Rebuild a specified import run; defaults to latest import')
    crime_sub.add_parser('validate')
    crime_sub.add_parser('notebook')
    d=sub.add_parser('download')
    d.add_argument('--profile',choices=['smoke','core','supplementary'],default='core')
    d.add_argument('--source',action='append')
    d.add_argument('--start-year',type=int,default=2006);d.add_argument('--end-year',type=int,default=date.today().year-1)
    d.add_argument('--refresh',action='store_true');d.add_argument('--page-size',type=int,default=25000)
    d.add_argument('--workers',type=int,default=3)
    a=p.parse_args();root=a.root.resolve();cfg=config(root)
    if a.command=='sources':
        for s in cfg['sources']:print(s['name'],s['kind'],s.get('id',s.get('url','')),s['known_coverage'])
    elif a.command=='download':
        from .local_env import load_local_env
        load_local_env(root)
        if a.start_year>a.end_year:p.error('start-year must not exceed end-year')
        if not 1<=a.workers<=4:p.error('workers must be 1 through 4')
        from . import http
        http.NETWORK_SLOTS=threading.BoundedSemaphore(min(a.workers,3))
        selected=[s for s in cfg['sources'] if s['name'] in a.source] if a.source else [s for s in cfg['sources'] if s['profile']==('core' if a.profile=='smoke' else a.profile)]
        if not selected:p.error('No matching sources')
        if any(s['kind']=='local_csv' for s in selected):p.error('Local sources use infill crime import / prepare; no network downloader')
        def run(s):
            if s['kind']=='socrata':return download_socrata(root,s,start=a.start_year,end=a.end_year,refresh=a.refresh,smoke=a.profile=='smoke',page_size=a.page_size)
            from .supplementary import download_other
            return download_other(root,s,refresh=a.refresh)
        with concurrent.futures.ThreadPoolExecutor(max_workers=a.workers) as pool:
            results=[]
            for result in pool.map(run,selected):
                results.append(result);print(result['source'],result['status'],flush=True)
        from .inspection import status
        status(root)
        if a.profile=='core' and any(r['status']!='complete_for_scope' for r in results):raise SystemExit(2)
        if a.profile=='smoke' and any(r.get('error') for r in results):raise SystemExit(2)
    elif a.command=='status':
        from .inspection import status
        status(root)
    elif a.command=='validate':
        from .validation import validate
        if not validate(root):raise SystemExit(1)
    elif a.command=='inspect':
        from .inspection import inspect
        inspect(root,source_names=a.source)
    elif a.command=='notebook':
        from .notebook import execute
        execute(root)
    elif a.command=='crime':
        from . import crime
        if a.crime_command=='import':crime.import_bundle(root,root/a.bundle)
        elif a.crime_command=='prepare':crime.prepare(root,run=a.run)
        elif a.crime_command=='validate':
            if not crime.validate_crime(root)['passed']:raise SystemExit(1)
        elif a.crime_command=='notebook':crime.notebook(root)

if __name__=='__main__':main()
