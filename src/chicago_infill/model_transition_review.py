"""Read-only comparison against the original frozen human test histories."""
import json
from pathlib import Path
from urllib.parse import parse_qs
from .plot_year_review import digest


class ModelTransitionReview:
    def __init__(self, root):
        self.root=Path(root)
        self.directory=self.root/'data/interim/research/model_transition_comparison_v1'
        ready=json.loads((self.directory/'READY.json').read_text())
        self.hashes={Path(k).as_posix():v for k,v in ready['artifacts'].items()}
        self.summary=self.read('SUMMARY.json')
        self.items=self.read('queue.json');self.ids={x['plot_id'] for x in self.items}
        images=self.read('images.json')
        if (self.directory/'WIDE_READY.json').exists():
            wide=json.loads((self.directory/'WIDE_READY.json').read_text())
            assert digest(self.directory/'wide_images.json')==wide['manifest_sha256']
            images+=json.loads((self.directory/'wide_images.json').read_text())
        self.images={(x['plot_id'],x['year'],x['view']):x for x in images}
        self.codebook=json.loads((self.root/'config/cmap_review_codebook_v1.json').read_text())

    def read(self, name):
        if name not in self.hashes or digest(self.directory/name)!=self.hashes[name]:
            raise ValueError('Frozen comparison artifact changed')
        return json.loads((self.directory/name).read_text())

    def evidence(self, plot):
        if plot not in self.ids:raise ValueError('Unknown comparison parcel')
        evidence=self.read('evidence/'+plot+'.json')
        for row in evidence['years']:
            row['images']={v:'/api/model-transition-review/image?id='+plot+'&year='+str(row['year'])+'&view='+v
                for p,y,v in self.images if p==plot and y==row['year']}
        return evidence

    def get(self, handler, url):
        assets=Path(__file__).parent/'plot_review_web'
        pages={'/model-transition-review':('model-transition-review.html','text/html'),
               '/model-transition-review.js':('model-transition-review.js','text/javascript'),
               '/model-transition-review.css':('model-transition-review.css','text/css')}
        if url.path in pages:
            file,mime=pages[url.path]
            return handler.send(200,(assets/file).read_bytes(),mime+'; charset=utf-8')
        q=parse_qs(url.query);route=url.path.removeprefix('/api/model-transition-review/')
        if route=='state':return handler.send(200,dict(summary=self.summary,items=self.items,codebook=self.codebook))
        if route=='plot':return handler.send(200,self.evidence(q.get('id',[''])[0]))
        if route=='image':
            key=(q.get('id',[''])[0],int(q.get('year',['0'])[0]),q.get('view',['original'])[0])
            if key not in self.images:raise ValueError('Image unavailable')
            row=self.images[key];path=(self.root/row['path']).resolve()
            allowed=[self.root/'data/interim/research/plot_review_600_v3/images',self.directory/'images']
            if not any(path.is_relative_to(p.resolve()) for p in allowed):raise ValueError('Image escaped allowed evidence directories')
            if digest(path)!=row['sha256']:raise ValueError('Frozen aerial checksum changed')
            return handler.send(200,path.read_bytes(),'image/png' if path.suffix=='.png' else 'image/jpeg')
        exports={'metrics':'transition_metrics.csv','parcels':'parcel_comparison.csv','annual':'annual_comparison.csv','events':'event_matches.csv','report':'COMPARISON.json'}
        if route in exports:
            file=exports[route];mime='application/json' if file.endswith('.json') else 'text/csv; charset=utf-8'
            return handler.send(200,(self.root/'output/model-transition-comparison-v1'/file).read_bytes(),mime,file)
        return handler.send(404,{'error':'Unknown comparison endpoint'})
