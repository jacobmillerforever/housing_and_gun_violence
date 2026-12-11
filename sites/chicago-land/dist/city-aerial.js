// Annual city photographs share the atlas's Web Mercator frame. Only the visible
// WebP byte ranges are read from each archived year.
import {frame} from "./cartography.js";

const ROOT = new URL("./", import.meta.url);
const HALF = Math.PI * 6378137;
const indices = new Map();
const photos = new Map();
const airportPhotos = new Map();
const overlayIndices = new Map();
const overlayPhotos = new Map();
let catalog;
let municipalGrid;
let refreshingCatalog;
const missingYears=new Map();

function json(path,options) {
  return fetch(new URL(path,ROOT),options).then(response=>{
    if (!response.ok) throw Error("The annual imagery index could not be loaded.");
    return response.json();
  });
}

export function cityAerialManifest() {
  if (!catalog) catalog=json("citywide/aerial/index.json").catch(error=>{catalog=null;throw error;});
  return catalog;
}

export async function getCityAerialYear(year) {
  const key=Number(year);
  if (!Number.isInteger(key)||key<2010||key>2025) return null;
  let entry=(await cityAerialManifest()).years[key];
  if(entry)return entry;
  // A tab may remain open while a private release gains another completed year.
  // Revalidate the shared tiny catalog once per selection, coalescing concurrent
  // requests and suppressing repeated fetches during a continuous slider drag.
  const now=Date.now();
  if(!refreshingCatalog&&now-(missingYears.get(key)||0)<10000)return null;
  missingYears.set(key,now);
  if(!refreshingCatalog){
    refreshingCatalog=json("citywide/aerial/index.json",{cache:"no-cache"}).then(data=>{
      catalog=Promise.resolve(data);return data;
    }).finally(()=>{refreshingCatalog=null;});
  }
  entry=(await refreshingCatalog).years[key];
  if(entry)missingYears.delete(key);
  return entry||null;
}

export async function regionPreview(region,year,loadImage) {
  const single=year===2025||region.layer==="wards";
  const epoch=single?year:2010+5*Math.floor((year-2010)/5);
  const entry=getCityAerialYear(year);
  const path=`citywide/aerial/first/${region.layer}/${epoch}/${region.id}.webp`;
  const regionImage=loadImage(path,"high").then(async sheet=>{
    if(single)return sheet;
    const stride=sheet.naturalHeight/5;
    if(!Number.isInteger(stride)||stride<=2)throw Error("Incomplete annual area preview");
    return createImageBitmap(sheet,0,(year-epoch)*stride,sheet.naturalWidth,stride-2);
  }).catch(()=>null);
  const [asset,image]=await Promise.all([entry,regionImage]);
  if(!asset)throw Error("This annual aerial is unavailable.");
  if(image)return {asset,image,bounds:null};
  return {asset,image:await loadImage(asset.preview,"high"),bounds:asset.bounds};
}

function grid() {
  if(!municipalGrid)municipalGrid=json("assets/aerial-grid.json").catch(error=>{
    municipalGrid=null;throw error;
  });
  return municipalGrid;
}

function annualIndex(entry) {
  if (!indices.has(entry.year)) indices.set(entry.year,json(entry.tileIndex).catch(error=>{
    indices.delete(entry.year);throw error;
  }));
  return indices.get(entry.year);
}

function cropBounds(b) {
  return Array.isArray(b)&&b.length===4&&b.every(Number.isFinite)&&b[2]>b[0]&&b[3]>b[1];
}

function tileFrame(bounds) {
  const [w,s,e,n]=bounds;
  const lon=x=>x*180/HALF;
  const lat=y=>Math.atan(Math.sinh(y*Math.PI/HALF))*180/Math.PI;
  return frame([lon(w),lat(s),lon(e),lat(n)]);
}

async function sparseOverlay(indexPath,airport,bounds3857,display,isCurrent) {
  if (!overlayIndices.has(indexPath))overlayIndices.set(indexPath,json(indexPath).catch(error=>{
    overlayIndices.delete(indexPath);throw error;
  }));
  const [left,bottom,right,top]=bounds3857;
  const patches=(await overlayIndices.get(indexPath)).filter(p=>{
    const [w,s,e,n]=p.bounds3857;return w<right&&e>left&&s<top&&n>bottom;
  });
  let next=0,loaded=0;
  async function worker(){
    while(next<patches.length&&(!isCurrent||isCurrent())){
      const patch=patches[next++],path=patch.image,[w,s,e,n]=patch.bounds3857;
      if(!overlayPhotos.has(path)){
        const promise=(async()=>{
          const res=await fetch(new URL(path,ROOT));if(!res.ok)throw Error("Supplemental imagery unavailable");
          const blob=await res.blob();
          if(patch.bytes&&patch.bytes!==blob.size)throw Error("Incomplete supplemental aerial tile");
          let image;
          if(typeof createImageBitmap==="function"){
            if(airport)image=await createImageBitmap(blob);
            else{
              // Sentinel-2 source pixels span about 13.4 projected metres. A
              // 4 m decode retains the clipped edges with a smaller texture.
              image=await createImageBitmap(blob,{resizeWidth:Math.max(1,Math.ceil((e-w)/4)),
                         resizeHeight:Math.max(1,Math.ceil((n-s)/4)),resizeQuality:"high"});
            }
          }else{
            image=new Image();const url=URL.createObjectURL(blob);
            try{image.src=url;await image.decode();}finally{URL.revokeObjectURL(url);}
          }
          return {image,bounds3857:patch.bounds3857,rect:tileFrame(patch.bounds3857),zoom:airport?18:0,
                  satelliteFill:!airport,airportFill:airport};
        })().catch(error=>{overlayPhotos.delete(path);throw error;});
        overlayPhotos.set(path,promise);
        if(overlayPhotos.size>24)overlayPhotos.delete(overlayPhotos.keys().next().value);
      }
      try{display(await overlayPhotos.get(path));loaded++;}catch{/* The overview remains visible. */}
    }
  }
  await Promise.all(Array.from({length:Math.min(3,patches.length)},worker));
  return {matched:patches.length,loaded};
}

function airportOverview(path,bounds3857,display) {
  let photo=airportPhotos.get(path);
  if(!photo){
    const image=new Image();
    image.src=new URL(path,ROOT).href;
    photo=image.decode().then(()=>({image,bounds3857,rect:tileFrame(bounds3857),zoom:17,airportFill:true}))
      .catch(error=>{airportPhotos.delete(path);throw error;});
    airportPhotos.set(path,photo);
    if(airportPhotos.size>3)airportPhotos.delete(airportPhotos.keys().next().value);
  }
  return photo.then(display).catch(()=>{});
}

function select(entry,index,b,step) {
  const z=Math.max(entry.minZoom,Math.min(entry.maxZoom,
    Math.round(Math.log2(2*HALF/(entry.tileSize*step)))));
  const span=2*HALF/(2**z);
  // The Illinois mirror has a small, measured translation in some vintages
  // relative to the study's original photos. Request its source-space cell and
  // place that cell on the original study lattice.
  const [sx,sy]=entry.sourceSampleOffset3857Meters||[0,0];
  const [w,s,e,n]=[b[0]+sx,b[1]+sy,b[2]+sx,b[3]+sy];
  const cx=(w+e)/2,cy=(s+n)/2;
  const out=[];
  for(let y=Math.floor((HALF-n)/span);y<Math.ceil((HALF-s)/span);y++) {
    const row=index[z]?.[y];
    if (!row) continue;
    for(let i=0;i<row.length;i+=2) {
      const first=Math.max(row[i],Math.floor((w+HALF)/span));
      const end=Math.min(row[i+1]+1,Math.ceil((e+HALF)/span));
      for(let x=first;x<end;x++){
        const left=x*span-HALF,top=HALF-y*span;
        const tileBounds=[left-sx,top-span-sy,left+span-sx,top-sy];
        out.push({key:[entry.year,z,x,y].join("/"),z,x,y,bounds3857:tileBounds,rect:tileFrame(tileBounds),
          priority:Math.hypot(left+span/2-cx,top-span/2-cy)});
      }
    }
  }
  return out.sort((a,b)=>a.priority-b.priority);
}

async function readTile(entry,tile,priority="auto") {
  const newest=photos.get(tile.key);
  if (newest) {
    photos.delete(tile.key); photos.set(tile.key,newest);
    return newest;
  }
  const result=(async()=>{
    let res=await fetch(new URL("citywide/aerial/"+tile.key+".webp",ROOT),{priority});
    const mediaType=res.headers.get("Content-Type")?.split(";")[0].trim().toLowerCase();
    if (res.status!==200 || (mediaType!=="image/webp" && mediaType!=="application/octet-stream")) {
      await res.body?.cancel();
      const annual=await annualIndex(entry),row=annual[tile.z]?.[tile.y]||[];
      const i=row.findIndex((x,p)=>p%3===0&&x===tile.x);
      if(i<0)throw Error("Missing aerial tile offset.");
      const start=row[i+1],last=start+row[i+2]-1;
      res=await fetch(new URL(entry.tileArchive,ROOT),{headers:{Range:"bytes="+start+"-"+last},priority});
      if (res.status!==206||res.headers.get("Content-Range")!=="bytes "+start+"-"+last+"/"+entry.bytes) {
        await res.body?.cancel();
        throw Error("The aerial server did not return the requested tile.");
      }
    }
    const bytes=await res.arrayBuffer();
    const signature=new DataView(bytes);
    if(bytes.byteLength<12 || signature.getUint32(0)!==0x52494646 ||
       signature.getUint32(4,true)+8!==bytes.byteLength || signature.getUint32(8)!==0x57454250)
      throw Error("The aerial tile was not a WebP image.");
    const blob=new Blob([bytes],{type:"image/webp"});
    let image;
    if (typeof createImageBitmap==="function") {
      image=await createImageBitmap(blob);
    } else {
      image=new Image();
      const url=URL.createObjectURL(blob);
      try { image.src=url; await image.decode(); }
      finally { URL.revokeObjectURL(url); }
    }
    return {image,bounds3857:tile.bounds3857,rect:tile.rect,zoom:tile.z};
  })().catch(error=>{if(photos.get(tile.key)===result)photos.delete(tile.key);throw error;});
  photos.set(tile.key,result);
  if (photos.size>64) photos.delete(photos.keys().next().value);
  return result;
}

// Slider changes retain the camera. Fetch its central detail tile while the
// newly selected year's small first-view photo is still in flight.
export async function warmAerialCenter(year,bounds3857,metresPerScreenPixel,isCurrent) {
  if(!cropBounds(bounds3857)||!(metresPerScreenPixel>0))return;
  const [entry,index]=await Promise.all([getCityAerialYear(year),grid()]);
  if(!entry||(isCurrent&&!isCurrent()))return;
  const tile=select(entry,index,bounds3857,metresPerScreenPixel)[0];
  if(tile)await readTile(entry,tile,"high");
}

// onTile supports progressive painting; check the caller's selected-year token
// before applying its result, just as for other asynchronous map work.
export async function cityAerialTiles(year,bounds3857,metresPerScreenPixel,onTile,isCurrent,previewStep=Infinity) {
  if (!cropBounds(bounds3857)||!(metresPerScreenPixel>0)) return [];
  const [entry,index]=await Promise.all([getCityAerialYear(year),grid()]);
  if (!entry) throw Error("This annual aerial is unavailable.");
  if(isCurrent&&!isCurrent())return [];
  const requested=select(entry,index,bounds3857,metresPerScreenPixel),completed=[];
  function display(item) {
    if(isCurrent&&!isCurrent())return;
    completed.push(item);
    completed.sort((a,b)=>a.zoom-b.zoom);
    onTile?.(item,completed.slice());
  }
  async function fetchBatch(batch,concurrency) {
    let next=0;
    async function worker() {
      while(next<batch.length&&(!isCurrent||isCurrent())){
        const tile=batch[next++];
        try { display(await readTile(entry,tile,tile===requested[0]?"high":"auto")); }
        catch { /* A coarser photo remains visible on a failed request. */ }
      }
    }
    await Promise.all(Array.from({length:Math.min(concurrency,batch.length)},worker));
  }
  const work=[];
  if(entry.gaps&&metresPerScreenPixel<23)work.push(sparseOverlay(entry.gaps.index,false,bounds3857,display,isCurrent).catch(()=>{}));
  if (onTile&&requested[0]?.z>13&&previewStep>2*HALF/(entry.tileSize*2**13)) {
    const coarse=select(entry,index,bounds3857,2*HALF/(entry.tileSize*2**13));
    work.push(fetchBatch(coarse,3));
  }
  if (entry.edge) {
    const [w,s,e,n]=entry.edge.bounds3857;
    const [vw,vs,ve,vn]=bounds3857;
    if (w<ve&&e>vw&&s<vn&&n>vs) {
      const nav=entry.edge.navigation;
      const fine=nav&&metresPerScreenPixel<3;
      if(fine){
        const fallback=()=>airportOverview(nav.medium,entry.edge.bounds3857,display);
        work.push(sparseOverlay(nav.index,true,bounds3857,display,isCurrent).then(({matched,loaded})=>{
          if(loaded<matched&&(!isCurrent||isCurrent()))return fallback();
        }).catch(fallback));
      }
      // Interactive camera movement shows the small airport photo immediately.
      // A parcel request uses only the intersecting full-resolution photo tiles.
      if(!fine||onTile){
        let path=nav?.medium||entry.edge.image;
        if(metresPerScreenPixel>9||fine)path=entry.edge.thumb;
        work.push(airportOverview(path,entry.edge.bounds3857,display));
      }
    }
  }
  // The central tile is usually the one visitors are looking at. Let its
  // response use the available bandwidth before filling the surrounding ring.
  if(onTile&&requested.length>1){
    work.push(fetchBatch(requested.slice(0,1),1).then(()=>fetchBatch(requested.slice(1),5)));
  }else{
    work.push(fetchBatch(requested,6));
  }
  await Promise.all(work);
  return completed;
}

function visibleSources(top,bottom,bounds) {
  const [w,s,e,n]=bounds,size=32;
  const canvas=document.createElement("canvas");
  canvas.width=canvas.height=size;
  const ctx=canvas.getContext("2d",{willReadFrequently:true});
  function sample(layers) {
    ctx.clearRect(0,0,size,size);
    for (const {image,bounds3857:[l,b,r,t]} of layers) {
      ctx.drawImage(image,(l-w)*size/(e-w),(n-t)*size/(n-s),(r-l)*size/(e-w),(t-b)*size/(n-s));
    }
    return ctx.getImageData(0,0,size,size).data;
  }
  const above=sample(top),below=sample(bottom);
  let front=false,back=false;
  for(let i=3;i<above.length;i+=4){
    if(above[i]>127) front=true;
    else if(below[i]>127) back=true;
  }
  return {front,back};
}

export async function cityParcelAerial(year,bounds3857) {
  if (!cropBounds(bounds3857)) return null;
  const entry=await getCityAerialYear(year);
  if(!entry)return null;
  const [w,s,e,n]=bounds3857;
  const size=384;
  const [tiles,index]=await Promise.all([cityAerialTiles(year,bounds3857,Math.min(e-w,n-s)/size),
    entry.satelliteCoverage?annualIndex(entry):{}]);
  if (!tiles.length) return null;
  const canvas=document.createElement("canvas");
  canvas.width=canvas.height=size;
  const ctx=canvas.getContext("2d",{willReadFrequently:true});
  const dx=size/(e-w),dy=size/(n-s);
  for (const {image,bounds3857:[l,b,r,t]} of tiles) ctx.drawImage(image,(l-w)*dx,(n-t)*dy,(r-l)*dx,(t-b)*dy);
  if (!ctx.getImageData(184,184,16,16).data.some((v,i)=>i%4===3&&v>127)) return null;
  let sourceName=entry.credit,source=entry.source,sourceUrl=entry.sourceUrl;
  if(entry.edge){
    const edge=tiles.filter(tile=>tile.airportFill);
    if(edge.length){
      const visible=visibleSources(edge,tiles.filter(tile=>!tile.airportFill),bounds3857);
      if(visible.front&&!visible.back){
        source=entry.edge.source;sourceName=entry.edge.source;sourceUrl=entry.edge.sourceUrl;
      }else if(visible.front){
        sourceName=entry.credit+" · "+entry.edge.source;
        source=source+" with "+entry.edge.source+" in western O’Hare";
      }
    }
  }
  if (index.sourceGrid) {
    const span=2*HALF/(2**entry.maxZoom);
    let county=false,satellite=false;
    for(let y=Math.floor((HALF-n)/span);y<Math.ceil((HALF-s)/span);y++) {
      for(let x=Math.floor((w+HALF)/span);x<Math.ceil((e+HALF)/span);x++) {
        const grid=index.sourceGrid[x+"/"+y];
        if(grid===1) county=true;
        if(grid===2) satellite=true;
        if(typeof grid!=="string") continue;
        const bits=atob(grid);
        const left=x*span-HALF,top=HALF-y*span;
        const cell=span/32;
        for(let row=Math.max(0,Math.floor((top-n)/cell));row<Math.min(32,Math.ceil((top-s)/cell));row++){
          for(let col=Math.max(0,Math.floor((w-left)/cell));col<Math.min(32,Math.ceil((e-left)/cell));col++){
            const i=row*32+col,bit=128>>(i&7);
            if(bits.charCodeAt(i>>3)&bit)county=true;
            if(bits.charCodeAt(128+(i>>3))&bit)satellite=true;
          }
        }
      }
    }
    if(county&&!satellite){sourceName="Cook County GIS";source="Cook County aerial photograph";}
    if(satellite&&!county){
      sourceName="Copernicus Sentinel-2";source="10 m Sentinel-2 satellite image";
      sourceUrl="https://planetarycomputer.microsoft.com/dataset/sentinel-2-l2a";
    }
    const fillTiles=tiles.filter(tile=>tile.satelliteFill);
    if(fillTiles.length){
      const visible=visibleSources(tiles.filter(tile=>!tile.satelliteFill),fillTiles,bounds3857);
      if(visible.back){
        if(!county||!visible.front){
          sourceName="Copernicus Sentinel-2";source="10 m Sentinel-2 satellite image";
          sourceUrl="https://planetarycomputer.microsoft.com/dataset/sentinel-2-l2a";
        }else{
          sourceName=entry.credit;source=entry.source;sourceUrl=entry.sourceUrl;
        }
      }
    }
  }
  return {src:canvas.toDataURL("image/png"),source:source+" · "+year,sourceName,sourceUrl};
}
