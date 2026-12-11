// Re-render the two initial vacancy maps using the same map camera, geometry,
// labels, and colors as the actual selected block-group overview.
const fs = require('node:fs');
const path = require('node:path');
const http = require('node:http');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const root = path.join(__dirname,'dist');
const page = '<style>*{margin:0}canvas{display:block;width:100vw;height:100vh}</style><canvas></canvas><span id="scale" hidden><b></b><em></em></span>';
const routes = {'/cartography.js':'text/javascript','/assets/chicago.webp':'image/webp',
                '/citywide/geography/groups.json.gz':'application/gzip'};
const server = http.createServer((req,res) => {
  if (req.url==='/') {res.setHeader('Content-Type','text/html');res.end(page);return;}
  if (!(req.url in routes)) {res.writeHead(404).end();return;}
  res.setHeader('Content-Type',routes[req.url]);fs.createReadStream(path.join(root,req.url)).pipe(res);
});

async function main() {
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  const browser=await chromium.launch({channel:'chrome',headless:true,args:['--disable-gpu']});
  try {
    for(const [width,height,name] of [[400,500,'chicago-initial.webp'],[960,640,'chicago-initial-wide.webp']]) {
      const tab=await browser.newPage({viewport:{width,height}});
      await tab.goto(`http://127.0.0.1:${server.address().port}/`);
      const result=await tab.evaluate(async()=>{
        const {AtlasMap,prepareArea,zipped,xy}=await import('./cartography.js');
        const map=new AtlasMap(document.querySelector('canvas'),{});
        map.loadCityBasemap(true);
        const [data]=await Promise.all([zipped('citywide/geography/groups.json.gz'),map.bg.decode()]);
        map.areas=data.areas.map(a=>prepareArea({...a,vacant:a.studyVacant}));
        map.resize();map.fit(undefined,true);map.draw();
        const [ox,oy]=xy(0,0),R=6378137;
        function lonlat(x,y) {
          const [u,v]=map.world(x,y);
          return [(u-ox)/R*180/Math.PI,Math.atan(Math.sinh((oy-v)/R))*180/Math.PI];
        }
        const [west,north]=lonlat(0,0),[east,south]=lonlat(map.w,map.h);
        return {bounds:[west,south,east,north],image:map.canvas.toDataURL('image/webp',0.72).split(',')[1]};
      });
      const bytes=Buffer.from(result.image,'base64');fs.writeFileSync(path.join(root,'assets',name),bytes);
      console.log(name,width,height,bytes.length,JSON.stringify(result.bounds));
      await tab.close();
    }
  } finally {await browser.close();server.close();}
}
main().catch(error=>{console.error(error.message);server.close();process.exitCode=1;});
