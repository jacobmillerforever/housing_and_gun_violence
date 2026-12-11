// All camera positions and canvas paths use the same local Web Mercator frame.
const R = 6378137, rad = Math.PI / 180, originLon = -87.7, originLat = 41.83;
const originY = Math.asinh(Math.tan(originLat * rad));
export function xy(lon,lat) {return [(lon-originLon)*rad*R,(originY-Math.asinh(Math.tan(lat*rad)))*R];}
function geographic(x,y) {return [originLon+x/(R*rad),Math.atan(Math.sinh(originY-y/R))/rad];}
const cityBounds = [-87.944,41.642,-87.523,42.023];
const baseBounds = [-88.13,41.52,-87.28,42.13];
const placeNames = [
  ["Chicago",-87.63,41.885,"city"],["Lake Michigan",-87.502,41.905,"water"],
  ["EVANSTON",-87.688,42.05],["SKOKIE",-87.752,42.034],["PARK RIDGE",-87.838,42.012],
  ["O’HARE",-87.905,41.97],["NILES",-87.803,42.028],["ELMWOOD PARK",-87.812,41.921],
  ["OAK PARK",-87.798,41.888],["CICERO",-87.757,41.845],["BERWYN",-87.79,41.829],
  ["OAK LAWN",-87.75,41.718],["EVERGREEN PARK",-87.707,41.719],["CALUMET CITY",-87.529,41.61],
  ["HYDE PARK",-87.592,41.796,"district"],["ENGLEWOOD",-87.642,41.774,"district"],
  ["AUSTIN",-87.76,41.893,"district"],["LINCOLN PARK",-87.654,41.922,"district"],
  ["ROGERS PARK",-87.67,42.012,"district"],["SOUTH CHICAGO",-87.55,41.742,"district"],
  ["PULLMAN",-87.606,41.693,"district"],["BEVERLY",-87.674,41.715,"district"],
  ["LOGAN SQUARE",-87.704,41.929,"district"],["NORTH LAWNDALE",-87.717,41.86,"district"],
  ["ARCHER HEIGHTS",-87.727,41.81,"district"],["WEST RIDGE",-87.694,42.0,"district"],
  ["SOUTH SHORE",-87.578,41.759,"district"],["PORTAGE PARK",-87.763,41.953,"district"]];

export const measures = {
  vacant:{label:"Vacant lots",unit:n=>n===1?"vacant lot":"vacant lots",year:"2025",palette:["#f2f3e6","#d9e5c6","#b3cf9e","#85ae80","#567f63","#315c49"],limits:{groups:[0,1,5,15,35,75],wards:[0,1,100,350,800,1500],communities:[0,1,60,200,500,1000]}},
  converted:{label:"Plots converted to housing",unit:n=>n===1?"vacant plot converted to housing":"vacant plots converted to housing",year:"2025",palette:["#f2f0e6","#e5dbc4","#d8be95","#c39968","#a16d40","#764a29"],limits:{groups:[0,1,2,4,8,15],wards:[0,1,15,40,80,150],communities:[0,1,10,25,50,100]}},
  shootings:{label:"Shooting incidents",unit:n=>n===1?"shooting incident":"shooting incidents",year:"2025",palette:["#f3eef1","#e9dae6","#d0b6d0","#b18cad","#90648e","#684566"],limits:{groups:[0,1,2,4,6,10],wards:[0,1,10,25,50,85],communities:[0,1,5,15,35,70]}}
};
export const overlays = {
  city:["City-owned vacant","#41a28a"],county:["County / land bank vacant","#71a6db"],
  certificate:["Vacant with tax certificate","#dbaa51"],other:["Other vacant","#b3c982"],
  vacant:["Vacant and unused","#b3c982"],converted:["Converted to housing since 2010","#e48462"],
  housing:["Other housing","#d4d4ca"],C:["Construction or demolition","#de9f74"],
  Y:["Side yard","#98b997"],A:["Accessory structure","#b6afa2"],N:["Nonresidential building","#849eb4"],
  B:["Building of unknown use","#ae9db0"],O:["Other active open land","#b1a36f"]
};
export function plotKinds(row) {
  if(row[3]==="V" && row[11]){
    const tags=[];
    if(["city","county"].includes(row[4]))tags.push(row[4]);
    if(row[5])tags.push("certificate");
    return tags.length?tags:["other"];
  }
  return row[3]==="R" && row[6]?["converted"]:["background"];
}
export function frame(bounds){const [w,s,e,n]=bounds;const [x,y]=xy(w,n);const [x2,y2]=xy(e,s);return {x,y,w:x2-x,h:y2-y};}
function inside(box,x,y){return x>=box.x && y>=box.y && x<=box.x+box.w && y<=box.y+box.h;}
export function prepareArea(area){
  const path=new Path2D();
  for(const ring of area.rings){
    if(!ring.length)continue;
    path.moveTo(...xy(...ring[0]));
    for(let i=1;i<ring.length;i++)path.lineTo(...xy(...ring[i]));
    path.closePath();
  }
  return {...area,box:frame(area.bounds),path};
}
export function preparePlot(origin,row){
  const [x,y]=xy(row[1],row[2]),rings=row[10],kinds=plotKinds(row);
  if(!rings?.length)return {row,x,y,path:null,kinds};
  const path=new Path2D();
  let west=Infinity,north=Infinity,east=-Infinity,south=-Infinity;
  for(const ring of rings){
    for(let i=0;i<ring.length;i+=2){
      const [px,py]=xy(origin[0]+ring[i]*1e-6,origin[1]+ring[i+1]*1e-6);
      west=Math.min(west,px);east=Math.max(east,px);
      north=Math.min(north,py);south=Math.max(south,py);
      if(i===0)path.moveTo(px,py);else path.lineTo(px,py);
    }
    if(ring.length)path.closePath();
  }
  return {row,x,y,path,box:{x:west,y:north,w:east-west,h:south-north},kinds};
}
export function preparePlots(data){
  return data.rows.map(row=>preparePlot(data.origin,row));
}
export async function zipped(url){
  const r=await fetch(url);if(!r.ok)throw Error("Map data could not be loaded.");
  const b=await r.arrayBuffer(), head=new Uint8Array(b,0,Math.min(2,b.byteLength));
  if(head[0]===31&&head[1]===139)return new Response(new Blob([b]).stream().pipeThrough(new DecompressionStream("gzip"))).json();
  return JSON.parse(new TextDecoder().decode(b));
}
export class AtlasMap {
  constructor(canvas,actions){
    this.canvas=canvas;this.ctx=canvas.getContext("2d",{alpha:false});this.actions=actions;
    this.view={x:0,y:0,k:.013};this.areas=[];this.plots=[];this.enabled=new Set(Object.keys(overlays));
    this.shootingLocations=[];this.shootingSymbols=[];
    this.metric="vacant";this.layer="groups";this.photo=false;this.resizeFit={bounds:cityBounds,home:true};this.pointers=new Map();
    this.bg=new Image();this.bg.onload=()=>this.drawSoon();this.bgFrame=frame(baseBounds);
    this.cache=new Map();this.imgSerial=0;this.events();this.observer=new ResizeObserver(()=>this.resize());this.observer.observe(canvas);
  }
  set boundaries(index){
    if(this.boundaryIndex!==index)this.boundaryIndex?.pause();
    this.boundaryIndex=index;
    if(index)this.resolvePendingNeighbor();
  }
  get boundaries(){return this.boundaryIndex;}
  loadCityBasemap(full=false){
    const src=full?"assets/chicago.webp":"assets/chicago-overview.webp";
    if(!this.bg.hasAttribute("src")){this.bg.src=src;return;}
    if(!full||this.bg.getAttribute("src")===src||this.loadingBase)return;
    const image=new Image();this.loadingBase=true;
    image.onload=()=>{this.bg=image;this.loadingBase=false;this.drawSoon();};
    image.onerror=()=>{this.loadingBase=false;};
    image.src=src;
  }
  resize(){
    const {width,height}=this.canvas.getBoundingClientRect();if(!width||!height)return;
    this.w=width;this.h=height;this.dpr=Math.min(window.devicePixelRatio||1,2);
    this.canvas.width=Math.round(width*this.dpr);this.canvas.height=Math.round(height*this.dpr);
    if(this.resizeFit)this.fit(this.resizeFit.bounds,this.resizeFit.home);else this.drawSoon();
  }
  fit(bounds=cityBounds,home=false){
    this.cancelPendingNeighbor();
    this.resizeFit=home||this.group?{bounds,home}:null;
    if(!this.w)return;
    const b=frame(bounds),mobile=this.w<540;
    const wardMobile=mobile&&this.group&&this.layer==="wards";
    const top=home?(mobile?42:68):(wardMobile?88:mobile?45:68),bottom=home?(mobile?22:30):wardMobile?13:48;
    this.view.k=Math.min((this.w-(wardMobile?22:mobile?36:95))/Math.max(b.w,30),(this.h-top-bottom)/Math.max(b.h,30))*(home?1:wardMobile?.96:.9);
    this.view.x=b.x+b.w/2;this.view.y=b.y+b.h/2+(bottom-top)/(2*this.view.k);
    this.hover=null;this.drawSoon();
  }
  screen(x,y){return [(x-this.view.x)*this.view.k+this.w/2,(y-this.view.y)*this.view.k+this.h/2];}
  world(x,y){return [(x-this.w/2)/this.view.k+this.view.x,(y-this.h/2)/this.view.k+this.view.y];}
  zoom(factor,x=this.w/2,y=this.h/2){
    this.cancelPendingNeighbor();
    const [wx,wy]=this.world(x,y);const k=Math.max(.004,Math.min(14,this.view.k*factor));
    if(!this.group && factor>1 && this.bgFrame.w*k*this.dpr>960)this.loadCityBasemap(true);
    this.view={k,x:wx-(x-this.w/2)/k,y:wy-(y-this.h/2)/k};this.resizeFit=null;this.drawSoon();
  }
  worldTransform(){
    const {k,x,y}=this.view,d=this.dpr;
    this.ctx.setTransform(k*d,0,0,k*d,(this.w/2-x*k)*d,(this.h/2-y*k)*d);
  }
  screenTransform(){this.ctx.setTransform(this.dpr,0,0,this.dpr,0,0);}
  drawSoon(){if(this.queued)return;this.queued=requestAnimationFrame(()=>{this.queued=0;this.draw();});}
  draw(){
    if(!this.w)return;
    const c=this.ctx,k=this.view.k;this.screenTransform();c.fillStyle=this.photo?"#33443b":"#eaece5";c.fillRect(0,0,this.w,this.h);
    this.worldTransform();
    const paint=(img,rect)=>{if((typeof ImageBitmap!=="undefined"&&img instanceof ImageBitmap)||(img?.complete&&img.naturalWidth))c.drawImage(img,rect.x,rect.y,rect.w,rect.h);};
    if(!this.photo)paint(this.bg,this.bgFrame);
    if(this.photo&&this.aerialBackdrop)paint(this.aerialBackdrop.image,this.aerialBackdrop.rect);
    if(this.photo&&this.aerial)paint(this.aerial.image,this.aerial.rect);
    if(this.photo)for(const tile of this.detailTiles||[])paint(tile.image,tile.rect);
    if(this.photo&&this.detailImage)paint(this.detailImage.image,this.detailImage.rect);
    const detail=!!this.group;
    const m=measures[this.metric],cut=m.limits[this.layer],viewNW=this.world(0,0),viewSE=this.world(this.w,this.h);
    if(detail&&this.aerial){
      const surround=new Path2D();
      surround.rect(viewNW[0],viewNW[1],viewSE[0]-viewNW[0],viewSE[1]-viewNW[1]);
      surround.addPath(this.group.path);c.fillStyle="#17282043";c.fill(surround,"evenodd");
      c.strokeStyle="#23372bbc";c.lineWidth=3.5/k;c.stroke(this.group.path);
    }
    if(detail && this.boundaries?.layer===this.layer){
      const index=this.boundaries;
      index.request(viewNW,viewSE,()=>{
        this.drawSoon();this.resolvePendingNeighbor();
      },()=>{
        this.actions.boundaryError?.(index);this.resolvePendingNeighbor();
      },this.pendingNeighbor?.world);
      c.lineWidth=1.25/k;c.strokeStyle="#fff5d4c9";
      for(const a of index.areas){
        if(a.id===this.group.id || a.box.x+a.box.w<viewNW[0] || a.box.x>viewSE[0] ||
           a.box.y+a.box.h<viewNW[1] || a.box.y>viewSE[1])continue;
        c.stroke(a.path);
      }
      if(this.hover?.id && this.hover.id!==this.group.id){
        c.fillStyle="#ffedaa31";c.fill(this.hover.path,"evenodd");
        c.strokeStyle="#fff3ba";c.lineWidth=2.2/k;c.stroke(this.hover.path);
      }
    }
    for(const a of this.areas){
      if(a.box.x+a.box.w<viewNW[0]||a.box.x>viewSE[0]||a.box.y+a.box.h<viewNW[1]||a.box.y>viewSE[1])continue;
      if(detail && a.id!==this.group.id)continue;
      let idx=cut.findLastIndex(v=>a[this.metric]>=v);if(idx<0)idx=0;
      if(!detail){c.fillStyle=m.palette[idx];c.globalAlpha=this.photo?.56:.87;c.fill(a.path,"evenodd");c.globalAlpha=1;}
      c.lineWidth=(detail?1.7:this.layer==="groups"?.55:1.1)/k;c.strokeStyle=detail?(this.photo?"#fff9ce":"#497158"):(this.photo?"#f7f9eacc":"#a8b8a4");c.stroke(a.path);
    }
    if(this.scope&&!detail){c.lineWidth=2.2/k;c.strokeStyle="#234f43";c.stroke(this.scope.path);}
    if(this.hover?.path&&!detail){c.fillStyle="#6d916b61";c.fill(this.hover.path,"evenodd");c.strokeStyle="#314f3e";c.lineWidth=1.7/k;c.stroke(this.hover.path);}
    if(detail && this.plots.length)this.drawPlotOverlay(viewNW,viewSE);
    this.screenTransform();
    this.shootingSymbols=detail?this.drawShootings():[];
    if(!detail&&!this.photo)this.labels();
    this.actions.position?.();
    this.actions.camera?.();
    if(this.areas.length)this.actions.ready?.();
    const groundPerPixel=Math.cos(geographic(this.view.x,this.view.y)[1]*rad)/k;
    const feet=groundPerPixel*72/0.3048;const steps=[25,50,100,250,500,1000,2640,5280,10560,26400,52800];const unit=steps.findLast(v=>v<=feet)||10;
    document.querySelector("#scale b").style.width=(unit*.3048/groundPerPixel)+"px";
    document.querySelector("#scale em").textContent=unit>=5280?(unit/5280)+" mi":unit===2640?"½ mi":unit+" ft";
  }
  drawPlotOverlay(viewNW,viewSE){
    const k=this.view.k;
    const key=[this.view.x,this.view.y,k,this.canvas.width,this.canvas.height,this.dpr,
               this.activePlot,this.photo,...this.enabled].join(",");
    let layer=this.plotOverlay;
    if(!layer || layer.key!==key || layer.plots!==this.plots || layer.length>this.plots.length){
      const bitmap=layer?.bitmap || document.createElement("canvas");
      bitmap.width=this.canvas.width;bitmap.height=this.canvas.height;
      layer=this.plotOverlay={bitmap,key,plots:this.plots,length:0};
    }
    if(layer.length<this.plots.length){
      const c=layer.bitmap.getContext("2d");
      c.setTransform(this.ctx.getTransform());
      for(let i=layer.length;i<this.plots.length;i++){
        const p=this.plots[i];
        const b=p.box;
        if(b&&(b.x+b.w<viewNW[0]||b.x>viewSE[0]||b.y+b.h<viewNW[1]||b.y>viewSE[1]))continue;
        const active=p.kinds.find(a=>this.enabled.has(a));if(!active)continue;
        const selected=p.row[0]===this.activePlot,other=active==="housing";const color=overlays[active][1];
        if(p.path){
          c.globalAlpha=selected?.86:other?(this.photo?.09:.23):.59;c.fillStyle=color;c.fill(p.path,"evenodd");c.globalAlpha=1;
          c.strokeStyle=selected?"#fffbe7":other?(this.photo?"#eef2d875":"#83958b77"):color;c.lineWidth=(selected?2.8:other?.65:1.45)/k;c.stroke(p.path);
        }else{c.beginPath();c.arc(p.x,p.y,(selected?5:3)/k,0,2*Math.PI);c.fillStyle=color;c.fill();}
      }
      layer.length=this.plots.length;
    }
    this.ctx.save();this.ctx.setTransform(1,0,0,1,0,0);
    this.ctx.drawImage(layer.bitmap,0,0);
    this.ctx.restore();
  }
  drawShootings(){
    const atCoordinate=new Map();
    for(const location of this.shootingLocations){
      const incident=location.incident;
      const key=incident.lon+","+incident.lat;
      if(!atCoordinate.has(key)){
        const [x,y]=this.screen(location.x,location.y);
        atCoordinate.set(key,{x,y,incidents:[]});
      }
      atCoordinate.get(key).incidents.push(incident);
    }
    const symbols=[...atCoordinate.values()];
    const ctx=this.ctx;ctx.save();
    ctx.font='bold 12px "Segoe UI", sans-serif';ctx.textAlign="center";ctx.textBaseline="middle";
    for(const mark of symbols){
      mark.count=mark.incidents.length;
      const wardOverview=this.layer==="wards"&&this.view.k<.35;
      mark.radius=mark.count===1?(wardOverview?3.5:6):10;
      ctx.beginPath();ctx.arc(mark.x,mark.y,mark.radius,0,2*Math.PI);
      ctx.fillStyle="#70345d";ctx.fill();ctx.lineWidth=wardOverview?1.3:2;ctx.strokeStyle="#fff";ctx.stroke();
      if(mark.count>1){ctx.fillStyle="white";ctx.fillText(String(mark.count),mark.x,mark.y+.5);}
    }
    ctx.restore();return symbols;
  }
  shootingHit(x,y,pointerType){
    if(!this.group||!this.shootingLocations.length)return null;
    const incidents=[];
    for(const mark of this.shootingSymbols){
      const hitRadius=Math.max(mark.radius+2,pointerType==="touch"?13:8);
      if(Math.hypot(x-mark.x,y-mark.y)<=hitRadius)incidents.push(...mark.incidents);
    }
    if(!incidents.length)return null;
    return {incidents,count:incidents.length,labels:[...new Set(incidents.map(r=>r.label))]};
  }
  labels(){
    const c=this.ctx,occupied=[];c.textAlign="center";c.textBaseline="middle";
    for(const [title,lon,lat,type] of placeNames){const [x,y]=this.screen(...xy(lon,lat));
      if(x<15||x>this.w-15||y<15||y>this.h-15)continue;
      const compact=this.w<580;
      c.font=type==="city"?(compact?"600 18px":"600 23px")+' Georgia':type==="water"?'italic '+(compact?'15px':'21px')+' Georgia':(type==="district"?"600 ":"500 ")+(compact?"8px":"10px")+' "Segoe UI", sans-serif';
      c.letterSpacing=type==="water"?"1.5px":type==="city"?"-.7px":".95px";
      const width=c.measureText(title).width+7,b={x:x-width/2,y:y-8,w:width,h:16};
      if(occupied.some(z=>b.x<z.x+z.w && b.x+b.w>z.x && b.y<z.y+z.h&&b.y+b.h>z.y))continue;
      occupied.push(b);c.lineWidth=type==="water"?0:2.8;c.strokeStyle="#f5f5ebce";c.lineJoin="round";
      if(type!=="water")c.strokeText(title,x,y);
      c.fillStyle=type==="water"?"#678e98":type==="city"?"#2f493b":type==="district"?"#526653":"#778073";c.fillText(title,x,y);
    }c.letterSpacing="0px";
  }
  hit(x,y){
    const [wx,wy]=this.world(x,y),c=this.ctx;c.save();c.setTransform(1,0,0,1,0,0);
    const containsPoint=a=>inside(a.box,wx,wy)&&c.isPointInPath(a.path,wx,wy,"evenodd");
    let found=null;
    if(this.group){
      let distance=Infinity;
      for(const p of this.plots){
        // Eligibility is independent of which visual overlays are enabled.
        if(p.path && inside(p.box,wx,wy) && c.isPointInPath(p.path,wx,wy,"evenodd")){found=p;break;}
        if(!p.path){const d=Math.hypot(p.x-wx,p.y-wy)*this.view.k;if(d<7&&d<distance){distance=d;found=p;}}
      }
      // Active parcel outlines win, including ones that straddle the boundary.
      // A click on a street or open space in this area keeps the current view.
      if(!found && this.boundaries?.layer===this.layer && !containsPoint(this.group)){
        found=this.boundaries.areas.find(a=>a.id!==this.group.id && containsPoint(a));
      }
    }else{
      found=this.areas.find(containsPoint);
    }
    c.restore();return found;
  }
  cancelPendingNeighbor(){
    if(!this.pendingNeighbor)return;
    clearTimeout(this.pendingNeighbor.timer);
    this.pendingNeighbor=null;
  }
  deferNeighbor(point,pointerType){
    const intent=this.actions.neighborIntent?.();
    if(!this.group || intent==null)return;
    const world=this.world(...point),c=this.ctx;
    c.save();c.setTransform(1,0,0,1,0,0);
    const current=inside(this.group.box,...world) && c.isPointInPath(this.group.path,...world,"evenodd");
    c.restore();
    if(current || (this.boundaries && !this.boundaries.pendingAt(world)))return;
    this.pendingNeighbor={world,point,pointerType,intent,group:this.group,expires:performance.now()+4000,
      timer:setTimeout(()=>this.cancelPendingNeighbor(),4000)};
  }
  resolvePendingNeighbor(){
    const tap=this.pendingNeighbor;
    if(!tap || !this.boundaries)return;
    const [x,y]=this.screen(...tap.world);
    if(performance.now()>=tap.expires || this.group!==tap.group || this.actions.neighborIntent?.()!==tap.intent ||
       Math.abs(x-tap.point[0])>.001 || Math.abs(y-tap.point[1])>.001){
      this.cancelPendingNeighbor();return;
    }
    const hit=this.hit(...tap.point),symbol=this.shootingHit(...tap.point,tap.pointerType);
    if(!hit && !symbol && this.boundaries.pendingAt(tap.world))return;
    this.cancelPendingNeighbor();
    if(hit || symbol)this.actions.pick(hit,symbol);
  }
  events(){
    const el=this.canvas,loc=e=>{const b=el.getBoundingClientRect();return [e.clientX-b.left,e.clientY-b.top];};
    // A later gesture or keyboard action supersedes an unresolved map tap.
    document.addEventListener("pointerdown",()=>this.cancelPendingNeighbor(),true);
    document.addEventListener("keydown",()=>this.cancelPendingNeighbor(),true);
    el.addEventListener("wheel",e=>{e.preventDefault();this.hover=null;this.zoom(Math.exp(-Math.sign(e.deltaY)*.18),...loc(e));this.actions.hover(null);},{passive:false});
    el.addEventListener("pointerdown",e=>{const p=loc(e);el.setPointerCapture(e.pointerId);this.pointers.set(e.pointerId,p);this.press=p;this.drag=this.pointers.size>1;this.actions.hover(null);if(this.hover?.id)this.drawSoon();this.hover=null;});
    el.addEventListener("pointermove",e=>{const p=loc(e),old=this.pointers.get(e.pointerId);
      if(!old){const hit=this.hit(...p),symbol=this.shootingHit(...p,e.pointerType);
        const previous=this.hover;this.hover=symbol?null:hit;el.classList.toggle("pick",Boolean(hit||symbol));
        this.actions.hover(hit,p,symbol);if(!this.group || (previous!==this.hover && (previous?.id || this.hover?.id)))this.drawSoon();return;}
      const previous=[...this.pointers.values()];this.pointers.set(e.pointerId,p);
      if(this.pointers.size===2){const next=[...this.pointers.values()];const dist=pts=>Math.hypot(pts[0][0]-pts[1][0],pts[0][1]-pts[1][1]);this.drag=true;this.zoom(dist(next)/Math.max(dist(previous),1),(next[0][0]+next[1][0])/2,(next[0][1]+next[1][1])/2);return;}
      if(!this.drag&&Math.hypot(p[0]-this.press[0],p[1]-this.press[1])<=4)return;
      this.drag=true;this.resizeFit=null;this.view.x+=(old[0]-p[0])/this.view.k;this.view.y+=(old[1]-p[1])/this.view.k;el.classList.add("drag");this.drawSoon();
    });
    const end=e=>{if(!this.pointers.has(e.pointerId))return;this.pointers.delete(e.pointerId);
      if(!this.drag&&e.type==="pointerup"){
        const point=loc(e),hit=this.hit(...point),symbol=this.shootingHit(...point,e.pointerType);
        if(hit||symbol)this.actions.pick(hit,symbol);
        else this.deferNeighbor(point,e.pointerType);
      }
      if(!this.pointers.size){el.classList.remove("drag");this.drag=false;}
    };
    el.addEventListener("pointerup",end);el.addEventListener("pointercancel",end);
    el.addEventListener("pointerleave",()=>{this.hover=null;el.classList.remove("pick");this.actions.hover(null);this.drawSoon();});
  }
  image(url,priority="auto"){if(!this.cache.has(url)){
    if(this.cache.size>=10)this.cache.delete(this.cache.keys().next().value);
    const p=new Promise((resolve,reject)=>{const image=new Image();image.fetchPriority=priority;image.onload=()=>resolve(image);image.onerror=()=>reject(Error("Aerial unavailable"));image.src=url;});
    this.cache.set(url,p);p.catch(()=>this.cache.delete(url));
  }return this.cache.get(url);}
}
