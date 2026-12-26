// Object ids already include depth, occlusion and access checks. Trace only the
// visible silhouette, keeping internal material and triangle edges unmarked.
function objectContours(ids, width, height, count) {
  const paths = Array.from({ length: count }, () => new Path2D());
  for (let y = 0, i = 0; y < height; y++) {
    for (let x = 0; x < width; x++, i++) {
      const id = ids[i];
      if (!id) continue;
      const path = paths[id - 1];
      if (x > 0 && ids[i - 1] !== id) {
        path.moveTo(x, y); path.lineTo(x, y + 1);
      }
      if (x + 1 < width && ids[i + 1] !== id) {
        path.moveTo(x + 1, y); path.lineTo(x + 1, y + 1);
      }
      if (y > 0 && ids[i - width] !== id) {
        path.moveTo(x, y); path.lineTo(x + 1, y);
      }
      if (y + 1 < height && ids[i + width] !== id) {
        path.moveTo(x, y + 1); path.lineTo(x + 1, y + 1);
      }
    }
  }
  return paths;
}

// Orthographic room. Colour, depth and object id are rasterized together so picking
// follows the visible furniture even after orbiting. No assets or frame loop at rest.
export function mountScene(root, options) {
  const q = s => root.querySelector(s);
  const room = q('.room'), scene = q('.room>canvas');
  const events = new AbortController();
  const listen = (el, name, handler, config = {}) =>
    el.addEventListener(name, handler, { ...config, signal: events.signal });
  const isDark = () => document.documentElement.dataset.theme === 'dark';
  let c,night=false,dim=false,trace=null;
  const save=()=>c.save(),restore=()=>c.restore();
  function grad(x,y,u,v,...colors){
    const g=c.createLinearGradient(x,y,u,v);
    colors.forEach((a,i)=>g.addColorStop(i/(colors.length-1),a));return g;
  }
  function rect(x,y,w,h,f,r=0){
    c.fillStyle=f;c.beginPath();if(r)c.roundRect(x,y,w,h,r);else c.rect(x,y,w,h);c.fill();
  }
  function oval(x,y,w,h,f,a=0){
    c.beginPath();c.ellipse(x,y,w,h,a,0,Math.PI*2);c.fillStyle=f;c.fill();
  }
  function shape(points,f,stroke,width=1,close=true){
    c.beginPath();points.forEach(([x,y],i)=>i?c.lineTo(x,y):c.moveTo(x,y));if(close)c.closePath();
    if(f){c.fillStyle=f;c.fill()}if(stroke){c.lineWidth=width;c.strokeStyle=stroke;c.stroke()}
  }
  const line=(a,b,s,w)=>shape([a,b],null,s,w,false);
  function glow(x,y,w,h,col){
    save();c.translate(x,y);c.scale(w,h);let radial=c.createRadialGradient(0,0,0,0,0,1);
    radial.addColorStop(0,col);radial.addColorStop(1,col.slice(0,7)+'00');rect(-1,-1,2,2,radial);restore();
  }
  function landscape(w,h,style){
    save();c.scale(w/120,h/120);c.beginPath();c.rect(0,0,120,120);c.clip();
    const rose=style==='art',dusk=style==='night';
    const sky=dusk?['#52658b','#c39fbb','#faca9d']:rose?['#6095ae','#f6b28d','#ffe4a5']:['#6cb8d1','#abdfed','#fff2c9'];
    rect(0,0,120,83,grad(0,0,0,72,...sky));
    const sun=rose?14:10;
    oval(81,32,sun*h/w,sun,'#ffefb6');
    if(dusk){for(let i=0;i<26;i++)oval((i*43)%120,(i*17)%36,.6,.7,'#fff7c8')}
    for(const [x,y,k] of [[27,24,1],[98,42,.65],[59,13,.5]]){
      oval(x,y,17*k,2*k,'#fff4dfb0');oval(x-2,y-2,7*k,3.4*k,'#fff4dfab');oval(x+5,y-1,5*k,2.5*k,'#fff4dfac');
    }
    shape([[-1,63],[17,48],[29,55],[51,34],[61,49],[68,44],[84,60],[103,42],[121,56],[121,82],[-1,82]],rose?'#b67a70':'#6c9ba8');
    shape([[39,46],[51,34],[58,45],[50,41],[48,45],[47,42]],'#ffefd3');
    shape([[0,60],[22,52],[41,67],[65,58],[93,67],[111,56],[121,56],[121,83],[0,83]],rose?'#835d61':'#387d7a');
    rect(0,75,120,46,grad(0,75,0,121,rose?'#ffe0a6':'#bcded1',rose?'#d67462':'#367c94'));
    for(let i=0;i<12;i++)rect(63+(i*5)%16,76+i*3.1,12+(i*7)%21,.8,'#fff0bdad');
    shape([[0,64],[18,68],[26,76],[52,82],[19,86],[48,96],[83,109],[103,120],[0,120]],rose?'#384849':'#26605a');
    shape([[120,62],[99,73],[86,76],[112,80],[120,86]],rose?'#534451':'#284f54');
    for(let i=0;i<16;i++){
      const x=i<10?i*4:120-(i-10)*5,y=i<10?82+x*.36:82-(120-x)*.18,h=13+(i*117)%23;
      for(let j=0;j<3;j++){
        const t=y-h+j*h*.25,k=h*(.13+.03*j);
        shape([[x-k,t+h*.53],[x,t],[x+k,t+h*.53]],rose?'#27393c':'#174944');
      }
    }
    for(let i=0;i<31;i++)oval(i*31%62,100+i*7%20,1.7,1,rose?'#ee914d':'#91b34a');
    restore();
  }
  function plant(x,y,z,s,basket=false){
    save();c.translate(125,234);c.scale(s,s);
    glow(4,1,35,12,'#50291363');
    const pot= basket?['#aa7544','#ebbf74','#885839']:['#faefda','#efd7b1','#bf936d'];
    const f=grad(-22,0,21,0,...pot);
    oval(0,-2,17,8,f);shape([[-21,-30],[21,-30],[17,-1],[-17,-1]],f);
    if(basket)for(let i=0;i<5;i++)shape([[-18,-27+i*5],[-10,-22+i*5],[6,-22+i*5],[17,-26+i*5]],null,'#81552e57',1.2,false);
    oval(0,-29,22,10,f);oval(0,-31,20,8,'#71503a');
    const palette=['#2d7153','#87ab50','#396e49','#6a9945','#549367','#82aa54','#337458'];
    for(let i=0;i<13;i++){
      let xx=Math.cos(i*2.38)*(21+i%4*5),yy=-41-((i*23)%41),a=Math.atan2(yy+30,xx);
      line([0,-30],[xx,yy],'#315f37',1.9);
      save();c.translate(xx,yy);c.rotate(a);c.scale(1.2,.96);
      c.beginPath();c.moveTo(-14,0);c.bezierCurveTo(-10,-15,10,-10,20,0);c.bezierCurveTo(7,9,-7,12,-14,0);c.fillStyle=palette[i%7];c.fill();
      shape([[-13,0],[8,-.6],[19,0],[0,5]],'#eae37536');line([-14,0],[11,-.2],'#e4dd8c70',.8);restore();
    }
    restore();
  }
  // Orthographic camera. The same depth test determines the visible colour and the picked object.
  const cut=(x,a,b)=>Math.max(a,Math.min(b,x)),rad=Math.PI/180;
  const W=580,D=530,wall=262;
  const add=(a,b)=>a.map((x,i)=>x+b[i]),sub=(a,b)=>a.map((x,i)=>x-b[i]),mul=(a,n)=>a.map(x=>x*n);
  const cross=(a,b)=>[a[1]*b[2]-a[2]*b[1],a[2]*b[0]-a[0]*b[2],a[0]*b[1]-a[1]*b[0]];
  const normal=a=>mul(a,1/(Math.hypot(...a)||1));
  let worldKey='',objects=[],anchors={},part=0,origin=[0,0],cs=1,sn=0,unitSize=1,visibility=0,current=null;
  let samples,depth,picking,output,scr=scene.getContext('2d',{alpha:true});
  const world=(x,y,z)=>[origin[0]+cs*x-sn*y,origin[1]+sn*x+cs*y,z*unitSize];
  function local(k,x,y,a,fn,scale=1){
    part=locations.findIndex(place=>place[0]===k)+1;origin=[x,y];unitSize=scale;
    cs=Math.cos(rad*a)*scale;sn=Math.sin(rad*a)*scale;fn();
  }
  function anchor(x,y,z){if(part)anchors[locations[part-1][0]]=world(x,y,z)}
  function tex(w,h,paint){
    const b=document.createElement('canvas');b.width=w;b.height=h;
    c=b.getContext('2d',{willReadFrequently:true});c.lineCap='round';c.lineJoin='round';paint(w,h);
    return {w,h,buf:new Uint32Array(c.getImageData(0,0,w,h).data.buffer)};
  }
  function tone(hex,f){
    const v=parseInt(hex.slice(1),16),stateLight=dim?[.90,.91,.96]:[1,1,1];
    let r=Math.min(255,Math.round((v>>16)*f*stateLight[0])),g=Math.min(255,Math.round(((v>>8)&255)*f*stateLight[1])),b=Math.min(255,Math.round((v&255)*f*stateLight[2]));
    return (255<<24)|(b<<16)|(g<<8)|r;
  }
  function face(aa,bb,dd,material,triangle=false,two=false){
    const a=world(...aa),b=world(...bb),d=world(...dd),n=normal(cross(sub(b,a),sub(d,a)));
    const col=typeof material==='string'?tone(material,.87+.19*n[2]+.066*n[1]-.085*n[0]):material;
    objects.push({a,b,d,col,triangle,two,id:part,side:visibility});
  }
  function top(x,y,z,w,d,m){face([x,y,z],[x+w,y,z],[x,y+d,z],m)}
  function front(x,y,z,w,h,m){face([x,y,z+h],[x+w,y,z+h],[x,y,z],m)}
  function box(x,y,z,w,d,h,m,lid=m,panel=m){
    front(x,y+d,z,w,h,panel);
    face([x+w,y,z+h],[x,y,z+h],[x+w,y,z],m);
    face([x,y,z+h],[x,y+d,z+h],[x,y,z],m);
    face([x+w,y+d,z+h],[x+w,y,z+h],[x+w,y+d,z],m);
    top(x,y,z+h,w,d,lid);
  }
  function rings(a,b,r,s,m,count=12,lid=m){
    const n=normal(sub(b,a)),u=normal(cross(Math.abs(n[2])>.92?[0,1,0]:[0,0,1],n)),v=cross(n,u);
    let p=add(a,mul(u,r)),q=add(b,mul(u,s));
    for(let i=1;i<=count;i++){
      const t=2*Math.PI*i/count,k=add(mul(u,Math.cos(t)),mul(v,Math.sin(t)));
      const j=add(a,mul(k,r)),l=add(b,mul(k,s));
      if(s===r)face(p,j,q,m);
      else{face(p,j,q,m,true);face(q,j,l,m,true)}
      if(s)face(b,q,l,lid,true);
      if(r&&n[2]<.98)face(a,j,p,m,true);
      p=j;q=l;
    }
  }
  function cyl(x,y,z,r,h,m,s=r,lid=m,n=16){rings([x,y,z],[x,y,z+h],r,s,m,n,lid)}
  const beam=(a,b,r,m)=>rings(a,b,r,r,m,7);
  function pad(x,y,z,w,d,h,m){
    const e=Math.min(6,w/5,d/5,h/3);
    const ring=(v,a)=>[[e,a],[w-e,a],[w-a,e],[w-a,d-e],[w-e,d-a],[e,d-a],[a,d-e],[a,e]].map(([i,j])=>[x+i,y+j,v]);
    const lo=ring(z,0),mid=ring(z+h-e*.68,0),hi=ring(z+h,.58*e);
    for(let i=0;i<8;i++){
      const j=(i+1)%8;face(lo[i],lo[j],mid[i],m);face(mid[i],mid[j],hi[i],m,true);face(hi[i],mid[j],hi[j],m,true);
      face([x+w*.5,y+d*.5,z+h],hi[i],hi[j],m,true);
    }
  }
  function camera(){
    const a=(state.angle-45)*rad,p=state.pitch*rad,ca=Math.cos(a),sa=Math.sin(a),cp=Math.cos(p),sp=Math.sin(p);
    const diag=Math.hypot(W+22,D+22),f=Math.min(839/diag,641/(diag*sp+(wall+33)*cp))*state.zoom/100;
    return {ca,sa,sp,cp,f,ox:450+state.dx,oy:350+state.dy+(wall-26)*.5*cp*f};
  }
  function project(q,t){
    const x=q[0]-W*.5,y=q[1]-D*.5,z=q[2],u=x*t.ca-y*t.sa,d=x*t.sa+y*t.ca;
    return [t.ox+u*t.f,t.oy+(d*t.sp-z*t.cp)*t.f,d*t.cp+z*t.sp];
  }
  function raster(obj,t,w,h,scale){
    if(obj.side&&!t.visible[obj.side])return;
    const A=project(obj.a,t),B=project(obj.b,t),F=project(obj.d,t);
    const x=A[0]*scale-.5,y=A[1]*scale-.5,bx=(B[0]-A[0])*scale,by=(B[1]-A[1])*scale,fx=(F[0]-A[0])*scale,fy=(F[1]-A[1])*scale;
    const det=bx*fy-by*fx;
    if(obj.two?Math.abs(det)<.005:det<.005)return;
    const x0=Math.max(0,Math.ceil(x+Math.min(0,bx)+Math.min(0,fx))),x1=Math.min(w-1,Math.floor(x+Math.max(0,bx)+Math.max(0,fx)));
    const y0=Math.max(0,Math.ceil(y+Math.min(0,by)+Math.min(0,fy))),y1=Math.min(h-1,Math.floor(y+Math.max(0,by)+Math.max(0,fy)));
    if(x1<x0||y1<y0)return;
    const du=fy/det,dv=-by/det,iy=-fx/det,jy=bx/det,m=obj.col,texture=typeof m!=='number',limit=obj.triangle?1.000001:2.1;
    const base=A[2],z1=B[2]-base,z2=F[2]-base,inc=z1*du+z2*dv,dx=x0-x;
    for(let j=y0;j<=y1;j++){
      let u=dx*du+(j-y)*iy,v=dx*dv+(j-y)*jy,z=base+z1*u+z2*v;
      for(let i=x0+j*w,end=x1+j*w;i<=end;i++,u+=du,v+=dv,z+=inc){
        if(u<-.000001||v<-.000001||u>1.000001||v>1.000001||u+v>limit||z<depth[i])continue;
        samples[i]=texture?m.buf[Math.min(m.w-1,u*m.w|0)+Math.min(m.h-1,v*m.h|0)*m.w]:m;
        depth[i]=z;picking[i]=obj.id;
      }
    }
  }
  let contours = [], selectedKey = '', focusKey = '';
  function paintContours() {
    if (!contours.length || !room.clientWidth) return;
    const scale = scene.width / room.clientWidth;
    const active = focusKey || hoverKey || selectedKey;
    scr.putImageData(output, 0, 0);
    scr.lineCap = 'round';
    for (const [i, path] of contours.entries()) {
      const hot = locations[i][0] === active;
      scr.strokeStyle = hot ? 'rgba(209,119,20,.85)' : 'rgba(113,74,24,.24)';
      scr.lineWidth = scale * (hot ? 4 : 2.3);
      scr.stroke(path);
      scr.strokeStyle = hot ? '#fffbd6' : night ? 'rgba(255,219,149,.65)' : 'rgba(255,251,207,.88)';
      scr.lineWidth = scale * (hot ? 2.2 : 1.15);
      scr.stroke(path);
    }
  }
  function pixels(){return Math.max(630,Math.min(1440,Math.ceil(room.clientWidth*2/90)*90))}
  const buckets=new Map();
  function render(fast){
    if(room.hidden||!room.clientWidth)return;
    const key=isDark();
    if(worldKey!==key){build();worldKey=key}
    const w=fast?Math.min(720,pixels()):pixels(),h=w*7/9;
    if(scene.width!==w){scene.width=w;scene.height=h}
    if(!buckets.has(w)){
      if(buckets.size>1)buckets.clear();
      const image=scr.createImageData(w,h);
      buckets.set(w,[image,new Uint32Array(image.data.buffer),new Float32Array(w*h),new Uint8Array(w*h)]);
    }
    [output,samples,depth,picking]=buckets.get(w);
    depth.fill(-10000);samples.fill(0);picking.fill(0);
    const t=camera();t.visible=[true,t.sa>.02,t.ca>.02,t.sa<-.02,t.ca<-.02];
    for(const obj of objects)raster(obj,t,w,h,w/900);
    // While dragging, leave the fast raster alone. The final render rebuilds paths.
    contours = fast ? [] : objectContours(picking, w, h, locations.length);
    if (fast) scr.putImageData(output, 0, 0);
    else paintContours();
    current=t;
    q('.ground').style.transform='translate('+state.dx/8.28+'%,'+state.dy/3.43+'%) scale('+state.zoom/100+')';
    labels(fast);
  }
  const wood='#c28251',honey='#eaba7f',pine='#f5d29a',ink='#344441',iron='#516664',cream='#f7e9c3';
  function hands() {
    if (!trace) return [];
    return [trace.minute / 60, trace.minute / 720].map(turn => {
      const a = turn * 2 * Math.PI;
      return [Math.sin(a), Math.cos(a)];
    });
  }
  let mats={},style;
  function campus(w,h){
    save();c.scale(w/400,h/260);
    rect(0,0,400,260,grad(0,0,0,210,...(night?['#405580','#bc95b0','#ffcc99']:['#79c9ec','#c5effa','#fff2be'])));
    const phase = trace ? (trace.minute + 360) % 720 / 720 : .79;
    const sx = 60 + 280 * phase, sy = 90 - 47 * Math.sin(Math.PI * phase);
    oval(sx,sy,27,27,night?'#fff4cc':'#fff6c6');glow(sx,sy,65,65,'#ffe99866');
    for(let i=0;i<5;i++){
      const x=27+i*81,y=31+i*47%74;
      oval(x,y,44,4,'#fffaf4aa');oval(x+5,y-4,20,7,'#fffaf4aa');
      if(night)for(let n=0;n<5;n++)oval(x+13*n,(n*27+i*21)%81+4,1.35,1.35,'#fff5bf');
    }
    for(let i=0;i<12;i++)oval(i*42,178-(i*13%39),72,36,night?'#606486':'#79acc1');
    const roof=night?'#58405d':'#a76450',brick=night?'#aa7471':'#e3a874';
    for(const [x,y,b] of [[-12,165,163],[148,140,142],[267,161,157]]){
      rect(x,y,b,90,brick);shape([[x-7,y],[x+12,y-19],[x+b-15,y-19],[x+b+8,y]],roof);
      rect(x,y,b,5,cream);
      for(let i=0;i<7;i++)for(let j=0;j<3;j++)rect(x+9+i*(b-14)/7,y+12+j*24,11,15,night&&(j+i)%3?'#ffe8a2':'#416572');
    }
    rect(102,87,47,118,brick);rect(105,88,5,114,cream);rect(141,88,5,114,cream);
    shape([[97,87],[125,41],[154,87]],roof);rect(98,85,55,6,cream);rect(101,123,50,6,cream);
    oval(125,106,14,14,roof);oval(125,106,12,12,'#fff7d5');
    hands().forEach(([x,y],i) => line([125,106],[125+x*(9-3*i),106-y*(9-3*i)],ink,2));
    oval(125,106,1.8,1.8,wood);
    for(let i=0;i<37;i++){
      const x=i*45%440-20,y=182+(i*63)%58;
      oval(x,y,39,31,(night?['#365661','#4a6970','#627475']:['#799966','#57866e','#90b666'])[i%3]);
      oval(x-10,y-15,21,12,'#ffe88b33');
    }
    rect(0,226,400,36,night?'#344d5a':'#548063');
    for(const x of [68,162,314])shape([[x,0],[x+28,0],[x-88,260],[x-115,260]],'#fffadc27');
    restore();
  }
  function weave(base,band){
    return tex(288,178,(w,h)=>{
      rect(0,0,w,h,base);
      for(let i=0;i<=w;i+=36){
        rect(i,0,10,h,'#fffae631');rect(0,i,w,10,'#fff6d53b');
        rect(i+19,0,2,h,band);rect(0,i+19,w,2,band);
        rect(i+12,0,1.2,h,'#fffcea94');rect(0,i+12,w,1.2,'#fffcea91');
      }
      for(let i=0;i<w;i+=4)rect(i,0,.8,h,'#fffbe72e');
      rect(0,0,w,h,grad(0,0,0,h,'#48636c24','#fff7dc11','#fffcde25','#5341261f'));
    });
  }
  function bulletin(w,h){
    rect(0,0,w,h,'#855330');rect(5,5,w-10,h-10,'#ca935f');
    for(let i=0;i<420;i++)rect(i*103%w,i*67%h,1.8,1.8,'#53351729');
    for(const [x,y,r,f] of [[58,62,-.12,'#fff8df'],[138,54,.08,'#ffe299'],[216,70,-.08,'#faf7e5']]){
      save();c.translate(x,y);c.rotate(r);
      rect(-30,-35,66,79,'#85533066');rect(-33,-39,66,79,f);
      if(x===138){
        for(let j=0;j<6;j++)rect(-24,-20+j*9,j===5?30:45,2,'#be9563');
      }else{
        save();c.translate(-27,-31);landscape(54,52,x===58?'day':'art');restore();
      }
      oval(0,-31,5,5,x===58?'#316565':'#bb4a38');restore();
    }
    rect(81,91,46,28,'#9ccac0');rect(95,88,18,6,'#fff6ceb0');
  }
  function makeMaterials(){
    mats={
      art:tex(196,202,(w,h)=>{rect(0,0,w,h,'#fff5d5');save();c.translate(7,7);landscape(w-14,h-14,'art');restore()}),
      poster:tex(132,156,(w,h)=>{rect(0,0,w,h,'#fffae5');save();c.translate(10,10);landscape(w-20,h-27,'day');restore()}),
      display:tex(240,142,(w,h)=>{
        landscape(w,h,'night');rect(63,125,114,14,'#213a42c3',4);
        for(let i=0;i<8;i++)rect(71+i*13,127,9,9,['#f8ebad','#8ac3cb','#df7347','#739edf'][i%4],2);
        shape([[0,0],[77,0],[10,h],[0,h]],'#ffffff1c');
      }),
      phone:tex(100,182,()=>{
        rect(0,0,100,182,grad(12,2,82,182,'#8de8dc','#2494aa','#214963'));rect(35,3,30,6,'#203c3f',3);
        rect(20,27,60,10,'#eafeec',4);
        for(let i=0;i<9;i++)rect(12+i%3*28,59+Math.floor(i/3)*30,21,21,['#ffe8b1','#82db6b','#72c8f5','#efa268','#e6eff6','#80d4aa','#70c8e4','#ffe697','#fba59a'][i],5);
        rect(31,172,38,3,'#fffff3',1);
      }),
      keys:tex(160,52,()=>{
        rect(0,0,160,52,'#dedabe');
        for(let i=0;i<4;i++)for(let j=0;j<14;j++)if(i!==3||j<4||j>9)rect(5+11*j,5+i*11,9,9,i+j===0?'#c45c42':'#4e645f',1);
        rect(49,38,64,9,'#437268',1);
      }),
      day:tex(116,108,()=>{
        rect(0,0,116,108,'#fff6dd');rect(0,0,116,24,'#c45f47');
        for(let i=0;i<6;i++)rect(12+i*18,0,5,13,'#454c43',2);
        if (trace) {
          c.textAlign='center';c.fillStyle='#35372b';c.font='bold 64px Georgia,serif';c.fillText(String(trace.day),58,82);
        } else {
          line([43,79],[64,42],ink,3);
          oval(66,49,10,18,'#7c9567',.6);oval(47,57,8,12,'#498170',-.46);
        }
        for(let i=0;i<7;i++)rect(12+i*14,94,8,4,i>4?'#c45f47':'#bcba98');
      }),
      case:tex(184,112,(w,h)=>{
        rect(0,0,w,h,grad(0,0,w,h,'#397769','#1e504b'));
        c.strokeStyle='#e4bd79';c.lineWidth=3;c.strokeRect(7,7,w-14,h-14);
        for (const x of [14,w-14]) for (const y of [14,h-14]) oval(x,y,3,3,'#edc578');
        oval(92,56,28,28,'#f5cd86');oval(99,48,26,26,'#285e53');
        for (const [x,y,s] of [[105,55,11],[129,34,6],[57,66,6]]) {
          shape([[x-s,y],[x-2,y-2],[x,y-s],[x+2,y-2],[x+s,y],[x+2,y+2],[x,y+s],[x-2,y+2]],'#fff0b0');
        }
      }),
      sheet:tex(152,96,(w,h)=>{
        rect(0,0,w,h,'#fff6dc');rect(12,10,4,76,'#cf7a52');
        for (let i=0;i<7;i++) {
          const y=14+11*i;
          line([25,y],[133,y],'#dac7a4',1);
          for (let j=0;j<4-(i%3===0);j++) line([26+j*27,y-4],[39+j*27+(i*7+j*3)%11,y-4],'#77796a',2);
        }
      }),
      window:tex(400,260,campus),bulletin:tex(262,128,bulletin),
      check:weave(style.bed,'#36587654'),
      wallA:tex(256,164,(w,h)=>rect(0,0,w,h,grad(0,0,w,h,...style.left))),
      wallB:tex(256,164,(w,h)=>rect(0,0,w,h,grad(w,0,0,h,...style.right)))
    };
    if(dim)for(const item of Object.values(mats)){
      if(item!==mats.wallA&&item!==mats.wallB)continue;
      const ch=new Uint8ClampedArray(item.buf.buffer);
      for(let i=0;i<ch.length;i+=4){ch[i]*=.8;ch[i+1]*=.84;ch[i+2]*=.91}
    }
  }
  // Cache the shadow of each piece of furniture with the floor. Camera movement reuses it.
  function floorShadow(){
    const mask=document.createElement('canvas');mask.width=480;mask.height=440;
    const pen=mask.getContext('2d');
    pen.scale(mask.width/W,mask.height/D);
    pen.fillStyle='#45251d';
    const cast=([x,y,z])=>[x+z*.25,y-z*.115];
    pen.beginPath();
    for(const f of objects){
      if(f.side)continue;
      const [x,y]=cast(f.a),[u,v]=cast(f.b),[a,b]=cast(f.d);
      if((u-x)*(b-y)-(v-y)*(a-x)<.6)continue;
      pen.moveTo(x,y);pen.lineTo(u,v);
      if(!f.triangle)pen.lineTo(a+u-x,b+v-y);
      pen.lineTo(a,b);pen.closePath();
    }
    pen.fill();
    save();c.globalAlpha=night?.21:.18;
    c.filter='blur(5px)';c.drawImage(mask,0,0,W,D);restore();
  }
  function planks(furniture){
    return tex(832,832,(w,h)=>{
      c.scale(w/W,h/D);rect(0,0,W,D,'#b5804e');
      for(let i=0;i<W/22;i++)for(let j=0;j<6;j++){
        const x=i*22,y=j*136-((i*71)%136);
        rect(x+.35,y+.35,21.3,135.3,style.boards[(i*3+j)%5]);rect(x+.5,y+.9,1,133,'#fff7c058');
        for(let k=0;k<3;k++)rect(x+3+6*k,y+4+(27*k+11*i)%57,.62,35+(k+2)*12,'#913c1924');
      }
      rect(0,0,W,D,grad(0,0,W,D,'#99462624','#ffda8f13','#fbe3b433'));
      for(let i=0;i<4;i++){
        save();c.translate(i===1||i===2?W:0,i>=2?D:0);c.rotate(i*Math.PI/2);
        rect(0,0,Math.max(W,D),50,grad(0,0,0,50,'#562a1859','#69372300'));restore();
      }
      save();c.translate(W*.43,D*.637);
      const R=Math.min(W,D)*.262;
      rect(-R*1.19,-R*.88,2.38*R,1.76*R,'#78463055',10);
      rect(-R*1.2,-R*.9,2.38*R,1.76*R,style.rim,8);rect(-R*1.12,-R*.82,2.22*R,1.6*R,'#eee1ba',6);
      rect(-R*1.07,-R*.77,2.12*R,1.5*R,style.mat,6);
      for(let i=-6;i<=6;i++)for(let j=-4;j<=4;j++){
        let a=i*20,b=j*20;shape([[a-6,b],[a,b-6],[a+6,b],[a,b+6]],'#fff7dc75');
      }
      restore();
      for(let i=0;i<2;i++)for(let j=0;j<3;j++){
        const a=47+96*i,b=D*.455+61*j+29*i;
        shape([[a,b],[a+90,b+27],[a+90,b+81],[a,b+54]],night?'#ffcf7628':'#fff3ac6a');
      }
      for(const [k,u,v,a,,w,d,s=1] of furniture){
        save();c.translate(u+7,v+6);c.rotate(a*rad);glow(0,0,w*.85,d*.95,'#3b2117a6');
        glow(-5,-4,w*.63,d*.66,'#36170e7c');
        if(k==='computer')glow(0,87*s,64*s,57*s,'#4421178f');
        if(k==='art')glow(61*s,28*s,39*s,33*s,'#44211799');restore();
      }
      floorShadow();
      if(night)rect(0,0,W,D,'#3434592a');
      if(night || selectedKey==='desk')glow(W*.56,D*.28,165,119,selectedKey==='desk'?'#ffdf8d92':'#ffc75d5f');
    });
  }
  function campusWindow(m,w){
    const x=m-w/2;
    box(x-6,.8,85,w+12,6,147,'#946744',pine);
    box(x-2,7,89,w+4,3,139,'#fcdeb0',cream,mats.window);
    for(let j=0;j<4;j++)box(x+j*w/3-2.4,10,89,4.8,4,139,'#fff5dc');
    for(const z of [88,169,226])box(x-4,10,z,w+8,5,5,'#fff5df');
    box(x-12,0,80,w+24,21,8,'#be8b58',pine);
    beam([x-15,19,239],[x+w+15,19,239],2.1,ink);
    for(const side of [1,-1]){
      const edge=side===1?x:x+w;
      for(let j=0;j<7;j++){
        const u=edge+side*(j*6.5-7),v=18+(j%2)*5;
        const a=[u,v,236],b=[u+6.9*side,18+((j+1)%2)*5,236],d=[edge+side*(j*3-7),v,139],e=[d[0]+3.4*side,b[1],139];
        const f=[u,v,73],g=[b[0],b[1],73],color=j%2?'#f5d19a':'#fff0c5';
        face(a,b,d,color,true,true);face(d,b,e,color,true,true);
        face(d,e,f,color,true,true);face(e,g,f,color,true,true);
        if(j%2===0)beam([u,v,235],[u,19,241],1.35,'#d3a26d');
      }
      box(edge+(side>0?-9:-16),22,135,25,3,7,style.trim);
    }
  }
  function stringLights(x,z,width){
    const count=14;
    let last=[x,10,z];
    for(let i=1;i<=count;i++){
      const f=i/count,to=[x+width*f,10,z-24*Math.abs(Math.sin(2*Math.PI*f))];
      beam(last,to,.85,'#896947');last=to;
      beam(to,add(to,[0,0,-4]),1.1,'#905535');
      cyl(to[0],to[1],to[2]-11,3.7,7,night?'#ffce6e':'#ffe088',4,'#fff1a9',7);
      cyl(to[0],to[1],to[2]-9,4.2,5,'#fff7ba',3.5,cream,7);
    }
  }
  function walls(i,x,y,rotation,L){
    local('',x,y,rotation,()=>{
      visibility=i;
      box(0,-12,0,L,12,wall,'#c28e62',cream,i%2?mats.wallA:mats.wallB);
      box(-2,-13,wall-3,L+4,16,6,'#ebc499',cream);
      for(const k of [0,L-7])box(k,-12,0,7,15,wall-3,'#d19b65');
      box(0,-1,0,L,5,13,'#ba8054',pine);
      box(1,.5,12,L-2,1,58,style.wainscot);
      for(let k=10;k<L-7;k+=20)box(k,1.6,12,1,1,58,'#aeb5a3');
      box(1,1,69,L-2,4,4,pine);
      if(i===1)campusWindow(L*.405,L*.465);
      if(i===4)campusWindow(L*.514,L*.389);
      if(i===1){
        const a=L*.806;
        rings([a,1,204],[a,9,204],27,27,'#9c5f36',28);
        rings([a,9,204],[a,11,204],24,24,'#ffefce',28);
        for(let j=0;j<12;j++){
          let v=Math.PI*j/6;beam([a+19*Math.cos(v),11,204+19*Math.sin(v)],[a+22*Math.cos(v),11,204+22*Math.sin(v)],1.2,wood);
        }
        hands().forEach(([x,y],i) => {
          const length = i ? 12 : 18;
          beam([a,12,204],[a+x*length,12,204+y*length],i?2.2:1.5,ink);
        });
        rings([a,12,204],[a,14,204],2.5,2.5,wood,10,honey);
      }
      if(i===2){
        box(.754*L-65.5,1,172,131,4,66,'#9d6b47',pine,mats.bulletin);
        box(55,1,113,137,5,70,wood,honey,mats.window);
        stringLights(22,248,L*.48);
      }
      if(i===4){
        const a=60;
        box(a-49,0,0,98,6,216,'#b8855c',pine);
        box(a-44,6,0,88,3,211,style.trim);
        for(const z of [26,108])box(a-36,9,z,72,1.3,69,'#537b72');
        box(a-23,10,155,46,2,22,cream);
        for(let k=0;k<4;k++)box(a-17+9*k,12.1,162,6,1,8,style.trim);
        rings([a-29,11,92],[a-29,18,92],5,5,honey,9);
      }
      if(i===3||i===4){
        const a=L*(i===3?.36:.865);
        box(a-39,1,124,78,5,90,'#875030',pine);
        front(a-35,6.2,128,70,82,i===3?mats.poster:mats.art);
      }
    });
    visibility=0;
  }
  function leaves(x,y,z,s=1){
    cyl(x,y,z,16*s,31*s,'#d59b67',21*s,'#573a30',12);
    cyl(x,y,z+27*s,22*s,4*s,'#f4cc8e',22*s,'#5f4132',12);
    const greens=['#427450','#7caa50','#70a469','#97b452','#388064','#437652'];
    for(let i=0;i<14;i++){
      const t=i*2.4,r=43-i*1.8,a=[x,y,z+29*s],reach=mul([Math.cos(t),Math.sin(t),0],s),lat=mul([-reach[1],reach[0],0],7+(i%5));
      const b=add(add(a,mul(reach,r*.57)),[0,0,(26+i*1.3)*s]),tip=add(add(a,mul(reach,r)),[0,0,(28+i*3.2)*s]),f=add(b,[0,0,4*s]);
      for(let n of [-1,1]){
        const e=add(b,mul(lat,n)),color=greens[(i+(n>0?1:0))%6];
        face(a,f,e,color,true,true);face(f,tip,e,color,true,true);
      }
    }
  }
  function legs(x,y,h,col=wood,r=4){
    for(const j of [-1,1])for(const k of [-1,1])beam([x*j,y*k,2],[(x-3)*j,(y-3)*k,h],r,col);
  }
  function puff(x,y,z,rx,ry,rz,m,p=.72){
    const curve=a=>Math.sign(a)*Math.pow(Math.abs(a),p);
    const ring=t=>Array.from({length:12},(_,i)=>{
      const a=i*Math.PI/6,r=curve(Math.cos(t));
      return [x+rx*r*curve(Math.cos(a)),y+ry*r*curve(Math.sin(a)),z+rz*curve(Math.sin(t))];
    });
    let prev=ring(-Math.PI/2);
    for(let k=1;k<=6;k++){
      const next=ring((k-3)*Math.PI/6);
      for(let i=0;i<12;i++){
        const j=(i+1)%12;
        face(prev[i],prev[j],next[i],m,true);face(next[i],prev[j],next[j],m,true);
      }
      prev=next;
    }
  }
  function plush(x,y,z){
    puff(x,y,z+12,13,9,14,'#f5c27d');
    puff(x,y,z+27,16,12,13,'#fff1cc');
    for(const d of [-1,1]){
      rings([x+10*d,y,z+35],[x+12*d,y-1,z+45],6,1,'#d99a66',6);
      rings([x+5*d,y+10,z+29],[x+5*d,y+12.5,z+29],1.6,1.6,'#55392f',7);
      puff(x+9*d,y+5,z+4,5,5,5,cream);
    }
    rings([x,y+11,z+25],[x,y+13,z+25],2,1.3,'#bd664d',7);
    pad(x-12,y+7,z+13,24,4,5,style.trim);
  }
  function mattress(z){
    const color=style.bed,fabric=mats.check;
    pad(-104,-49,z,208,98,12,'#fff1d5');
    pad(-99,-42,z+11,40,80,15,'#f4dec3');
    puff(-81,-2,z+23,19,38,12,'#fff6db',.52);
    puff(-89,-27,z+32,12,20,19,'#efb767',.6);
    pad(-54,-50,z+11,159,101,12,color);
    top(-51,-47,z+23.1,152,95,fabric);
    front(-50,51.15,z+9,152,10,fabric);
    pad(-59,-49,z+15,28,101,12,'#fff2d3');
    pad(-40,-48,z+26,3,98,1,color);
    for(let j=0;j<2;j++){
      const x=75+8*j;
      top(x,-47,z+23.25,4,95,cream);front(x,51.4,z+9,4,11,cream);
    }
  }
  function dormBed(){
    for(const x of [-109,103])for(const y of [-54,48]){
      const h=x<0?93:51;
      box(x,y,0,6,6,h,style.trim,pine);box(x-.45,y-.45,h-3,7,7,4,honey,cream);
    }
    box(-107,-51,22,214,102,9,wood,pine);
    for(let i=0;i<2;i++){
      box(-101+102*i,-47,2,100,95,20,'#a86238',wood,i===0?'#dfab73':'#e0ae79');
      box(-63+102*i,48,12,24,3,4,style.trim);
    }
    for(let i=0;i<3;i++)box(-108,-50,44+i*15,6,102,13,honey,pine);
    mattress(31);
    plush(-62,25,47);
    pad(28,-51,54,48,105,5,'#cf7955');
    box(28,52,24,48,3,32,'#d07653');box(28,55,28,48,.5,3,cream);
    for(let j=0;j<10;j++)box(29+j*4.9,53,19,2,1,6,pine);
  }
  function locker(){
    anchor(0,34,122);
    box(-36,-31,3,72,62,189,'#a87650',pine);
    for(let j=0;j<2;j++){
      const x=j*35-34;
      box(x,31,5,33.5,3,184,style.cabinet,pine);
      for(let i=0;i<4;i++)box(x+7,34.1,159+i*4,19,1,1.5,style.trim);
      box(x+10,34.2,131,14,1.2,8,cream);
      box(x+(j?4:26),34.5,84,3,3,24,ink);
    }
    box(-37,-32,190,74,66,5,wood,pine);
    pad(-27,-26,195,54,43,20,'#b57248');
    for(const j of [-15,12])box(j,-26,195,4,44,21,'#7e4c33',cream);
    box(-7,17,204,14,2,3,ink);
  }
  function workspace(){
    legs(96,39,82,ink,5);
    box(46,-39,10,48,76,71,wood,honey);box(-110,-47,79,220,94,10,wood,pine);
    for(let i=0;i<3;i++){
      box(47,36,13+21*i,46,4,19,'#dca161');box(63,40,24+21*i,14,3,3,ink);
    }
    box(-66,3,89,130,39,1,'#725541');
    box(-27,-34,89,48,30,4,iron);box(-9,-25,93,13,6,40,iron);
    box(-67,-24,109,130,8,81,ink,iron);front(-63,-15.8,115,122,71,mats.display);
    box(-14,-25,140,23,1.5,10,iron);box(-44,11,90,77,23,4,'#cec3a5',mats.keys);
    pad(42,13,90,12,20,6,cream);
    anchor(0,-16,151);
    cyl(-88,3,89,13,5,'#a36d44');beam([-88,3,94],[-98,-13,128],2.7,ink);beam([-98,-13,128],[-83,0,153],2.7,ink);
    cyl(-83,0,136,17,20,'#efa846',8,'#f9c779');cyl(-83,0,134,16,3,'#fff3bd');
    cyl(83,-11,89,13,4,ink);cyl(83,-11,93,2.4,22,iron);cyl(83,-11,114,8,28,'#233536');
    for(let i=0;i<6;i++)cyl(83,-11,120+i*3.5,8.3,.9,'#748482');
    beam([70,-11,126],[70,-11,113],1.8,iron);beam([96,-11,126],[96,-11,113],1.8,iron);
    beam([70,-11,113],[96,-11,113],1.8,iron);
    cyl(86,24,89,8,16,cream,9,'#8f5530');
    for(let i=0;i<5;i++){
      let a=i*Math.PI*.4,b=29*Math.cos(a),e=29*Math.sin(a);
      beam([0,90,17],[b,90+e,6],3,ink);cyl(b,90+e,1,4,6,ink);
    }
    cyl(0,90,12,4.6,35,iron);
    pad(-30,62,43,60,56,13,'#417265');pad(-30,111,55,60,10,56,'#37645f');
    box(-8,121,52,16,3,26,wood);box(-21,121,76,42,3,5,'#80ab88');
    for(let x of [-30,30]){
      beam([x,91,48],[x,91,69],2,iron);beam([x,75,69],[x,105,69],3.5,wood);
    }
  }
  // A low writing case next to the desk. Its geometry shares the room's
  // depth and picking buffers. The textures contain no manuscript content.
  function writingCase(){
    const brass='#d99a47',cedar='#914e32',jade='#275f56';
    const open=selectedKey==='desk', count=Math.min(4,trace?.sheets || 0);
    for (const x of [-35,35]) for (const y of [-21,21]) {
      cyl(x,y,1,4,20,cedar,6);cyl(x,y,2,4.6,5,brass);
    }
    box(-44,-27,14,88,54,6,cedar,pine);
    box(-42,-26,20,84,52,19,jade,honey,'#367469');
    box(-36,26,23,72,1,13,'#29554d');
    box(-8,27,25,16,2,8,brass,pine);box(-5,29,28,10,1,2,cedar);
    box(-46,-30,39,92,60,6,wood,pine);
    const tray=open?12:0;
    box(-39,-24+tray,45,78,48,4,cedar,'#b37753');
    for (const x of [-40,36]) box(x,-25+tray,45,4,50,12,cedar,honey);
    box(-40,22+tray,45,80,4,10,wood,honey);
    const topZ=50+count*3;
    if(count) {
      for (let i=0;i<count;i++) {
        box(-32+i%2,-19+tray,49+i*3,64,40,3,i%2?'#d9bc89':'#f0d9ad',cream);
      }
      top(-32,-19+tray,topZ,64,40,mats.sheet);
      if(trace.sealed){
        box(-14,-20+tray,topZ,7,42,1.5,'#b13a26');
        box(-33,1+tray,topZ,66,6,1.5,'#ab3826');
        cyl(-10,4+tray,topZ+1,8,4,'#a43225',7,'#c8462b',14);
        cyl(-10,4+tray,topZ+5,3,1,brass);
        box(-14,21+tray,39,7,6,topZ-38,'#b83a2c');
      } else {
        beam([-23,15+tray,topZ+2],[24,6+tray,topZ+2],2.3,jade);
        beam([21,6+tray,topZ+2],[25,5+tray,topZ+2],2.6,brass);
        box(17,22+tray,44,9,6,11,'#d8a23f');
      }
    }
    // The hinged lid and sliding tray move only with selection and real paper.
    const angle=open?Math.PI*.55:count?Math.PI/3:0;
    const lift=52*Math.sin(angle),reach=-26+52*Math.cos(angle);
    const a=[-41,-26,56],b=[41,-26,56],d=[-41,reach,56+lift],e=[41,reach,56+lift];
    face(a,b,d,mats.case,false,true);
    for(const [p,q] of [[a,b],[a,d],[d,e],[b,e]])beam(p,q,2.4,cedar);
    for(const x of [-27,27])beam([x-5,-26,56],[x+5,-26,56],3.2,brass);
    box(-6,reach-1,52+lift,12,4,8,brass,pine);
    anchor(0,9+tray,Math.max(56,topZ));
  }
  function bookcase(){
    legs(55,20,19,'#976039');
    box(-64,-28,13,128,6,140,'#805131',wood);
    for(let i=0;i<4;i++)box(-65,-27,12+i*46,130,55,6,wood,honey);
    for(let x of [-63,57])box(x,-25,16,6,52,136,wood,honey);
    box(-68,-30,153,136,60,7,wood,pine);
    const colors=['#ce7254','#82a794','#f2d78d','#738695','#eee4c9','#b58961','#456a62','#d87b53'];
    for(let i=0;i<2;i++){
      box(-53+55*i,-13,18,50,39,30,i?'#85a390':'#d39b6d',cream);
      box(-54+55*i,-14,47,52,41,5,i?'#b1bca1':'#dfad7b',cream);
      box(-37+55*i,26,31,18,1,7,cream);
      for(let j=0;j<8;j++){
        const h=26+(j*37+11*i)%13,x=i?j*8-52:j*8-9,z=64+46*i;
        box(x,-6,z,7,29,h,colors[(j+i)%8],cream);
        box(x+.8,23,z+5,5,.5,1,cream);box(x+.8,23,z+h-5,5,.5,1.5,cream);
      }
    }
    for(let j=0;j<3;j++)box(-51+j%2*2,-7,64+j*9,38,32,8,colors[5+j],cream);
    box(23,6,110,29,13,33,'#b57d47');front(26,20,114,23,26,mats.art);
    leaves(19,-3,160,.74);box(-51,-12,160,42,25,24,'#d99559',honey);
    box(-49,13,163,38,1,18,ink);
    for(let i=0;i<9;i++)box(-47+i*2.1,14,165,.95,1,14,wood);
    rings([-19,14,172],[-19,16,172],4,4,cream,11);
    anchor(0,22,120);
  }
  function sofa(){
    const fabric=style.sofa;legs(68,33,19,'#925d45');
    pad(-79,-42,14,158,84,25,fabric[0]);pad(-75,-41,26,150,20,63,fabric[1]);
    for(let i=0;i<2;i++){
      pad(-62+63*i,-21,38,61,65,14,fabric[2]);pad(-62+63*i,-25,50,61,14,38,fabric[1]);
      pad(i*142-79,-34,26,16,77,41,fabric[1]);
      const x=i?26:-54;
      pad(x,-9,52,30,14,29,i?'#e7b355':'#faedc3');
      for(let j=0;j<3;j++)box(x+5,5,58+j*7,20,1,2,i?'#fce2a3':'#d2a363');
    }
    box(4,-4,52,27,51,1.5,'#d48156');box(4,45,22,27,2,31,'#cf7552');box(5,47,28,25,.5,3,cream);
    for(let i=0;i<7;i++)box(5+i*4,46,17,2,1,6,pine);
  }
  function cameraCabinet(){
    legs(44,23,20);box(-53,-31,13,106,62,53,wood,honey);box(-56,-33,66,112,66,7,wood,pine);
    for(let i=0;i<2;i++){
      box(-51+52*i,31,16,50,3,47,'#dc965e');
      for(let j=0;j<10;j++)box(-49+52*i+j*4.9,34,19,1,1,40,'#b27b4a');
      box(-33+52*i,35,48,13,2,3,ink);
    }
    box(-22,-14,73,54,30,30,'#263e42',iron);box(-23,-15,98,56,32,7,'#dbc08a',cream);
    box(-5,-11,105,20,21,6,'#c7ad81',cream);
    cyl(24,0,105,5,4,ink);cyl(-15,1,105,4,3,iron);
    for(const [i,j,r,col] of [[14,25,15,iron],[25,30,16,'#172833'],[30,32,13,'#bba881'],[32,33,11,'#26333c'],[33,34,8,'#0b2434']])rings([4,i,88],[4,j,88],r,r,col,18);
    rings([6,34,91],[6,34.2,91],3,3,'#7190a4',10);
    box(-15,-15,79,31,1,16,'#152837');leaves(-40,-5,73,.46);
    anchor(4,13,94);
  }
  function calendar(){
    legs(21,21,56);box(-27,-25,39,54,50,20,wood,honey);box(-31,-28,58,62,56,6,wood,pine);
    box(-26,-9,64,52,21,4,'#aa623b');
    face([-25,0,112],[25,0,112],[-25,12,67],mats.day,false,true);
    face([25,0,112],[-25,0,112],[25,-11,67],mats.day,false,true);
    beam([-26,0,112],[26,0,112],2,'#684739');anchor(0,5,90);
  }
  function painting(){
    const stick=(a,b)=>beam(a,b,5,'#c0834a');
    stick([-44,21,2],[-10,-25,198]);stick([44,21,2],[10,-25,198]);stick([0,-38,2],[0,-23,184]);
    box(-6,-28,80,12,9,131,wood,honey);
    box(-55,-3,62,110,33,7,wood,honey);
    const a=[-52,-10,184],b=[52,-10,184],d=[-52,16,69];
    face(a,b,d,mats.art);face([52,-14,184],[-52,-14,184],[52,12,69],'#dec09a');
    face(a,[-52,-14,184],d,'#a9734d',false,true);face(b,[52,-14,184],[52,16,69],'#ae7548',false,true);
    top(-52,-14,184,104,4,honey);
    box(-16,-30,181,32,27,8,wood,pine);
    for(let i=0;i<4;i++)cyl(14+i*10,24,69,4,3,['#a4493a','#488e9b','#e2b33d',cream][i]);
    for(let i=0;i<3;i++){
      const a=Math.PI*2*i/3,b=19*Math.cos(a),d=19*Math.sin(a);
      beam([62+b,36+d,2],[62+b*.6,36+d*.6,42],3.1,wood);
    }
    cyl(62,36,41,24,5,wood,24,honey);cyl(62,36,46,10,20,'#527a68',12,'#284541');
    for(let i=0;i<7;i++){
      const tip=[48+4*i,32+i*8%13,87+i*11%17];
      beam([60+i,36,63],tip,1.3,i%3?'#985a31':'#da8748');beam(tip,add(tip,[i*.85-2,0,7]),2.5,i%2?'#fff0bf':'#624328');
    }
    anchor(0,3,125);
  }
  function coffee(){
    for(let i=0;i<3;i++){
      const a=Math.PI*2*i/3+.7,b=40*Math.cos(a),d=40*Math.sin(a);
      beam([b,d,3],[b*.74,d*.74,52],5,wood);
    }
    cyl(0,0,50,57,9,'#b67c4b',58,pine,36);
    box(8,-34,59,32,29,5,'#588372',cream);box(11,-31,64,26,25,4,cream,'#c96a50');
    cyl(-34,0,59,10,18,cream,12,'#845136');
    beam([-45,0,62],[-50,0,66],2,cream);beam([-50,0,66],[-50,0,72],2,cream);beam([-50,0,72],[-45,0,73],2,cream);
    pad(-19,3,59,42,20,6,ink);
    pad(-18,9,64,38,6,68,'#293f46');front(-16,15.3,67,34,62,mats.phone);
    box(-13,8,120,14,1,8,'#1f3134');anchor(1,15,95);
  }
  function build(){
    // The theme can dim the room, but should not replace a midday sky with stars.
    night=trace ? trace.minute<6*60 || trace.minute>=18*60 : isDark();
    dim=night || isDark();
    objects=[];anchors={};
    style={
      left:['#e3e4d1','#f4dfc6','#cebfa8'],right:['#f6d9bd','#e9b79c','#d39085'],
      boards:['#d6ac78','#cb975e','#dfad79','#d09060','#d9a86c'],bed:'#8eaf95',
      trim:'#456957',cabinet:'#b5c8a1',wainscot:'#eedfca',mat:'#8ca999',rim:'#f5ce8d',
      sofa:['#ab6546','#d98c5d','#f1b579']
    };
    const deco=()=>leaves(0,0,0,1.09);
    const list=[];
    function place(key,model,w,d,x,y,a=0,s=1){list.push([key,x,y,a,model,w*s,d*s,s])}
    place('',dormBed,220,113,128,68);
    place('computer',workspace,220,100,W*.769,54,0,.91);
    place(options.owner?'desk':'',writingCase,92,60,W*.54,D*.33,-40);
    place(options.owner?'wardrobe':'',locker,72,63,W*.503,42);
    place('books',bookcase,132,62,37,D*.452,-90,.84);
    place('art',painting,103,89,77,D*.798,-48,.95);
    place('cam',cameraCabinet,112,69,W-64,D*.462,-15,.89);
    place('calendar',calendar,64,62,W*.45,D-45,-14,.97);
    place('phone',coffee,120,120,W*.47,D*.604,-20,.99);
    place('',sofa,159,88,W-107,D*.73,32,.86);
    place('',deco,65,65,W*.65,D-48,0,.83);
    makeMaterials();
    for(const [k,x,y,a,fn,,,s] of list)local(k,x,y,a,fn,s);
    const floor=planks(list);
    local('',0,0,0,()=>{
      box(-10,-10,-26,W+20,D+20,20,'#9b6040',wood);
      box(-11,-11,-8,W+22,D+22,8,'#d3965b',honey);
      top(0,0,.15,W,D,floor);
      for(let z of [-13,-20])for(let y of [-10.2,D+10])box(-10,y,z,W+20,.6,1.1,'#834b33');
    });
    walls(1,0,D,-90,D);walls(2,0,0,0,W);walls(3,W,0,90,D);walls(4,W,D,180,W);
  }
  const locations=[['phone','手机'],['computer','电脑'],['cam','相机'],['art','画架'],['calendar','日历'],['books','书柜']];
  if (options.owner) locations.push(['wardrobe','衣柜'],['desk','手稿匣']);
  const defaults={angle:88,pitch:30,zoom:94,dx:0,dy:0};

  const state = { ...defaults, pins: false, ...options.camera.current };
  function keep() { options.camera.current = { ...state }; }
  function normalize(){
    state.angle=((state.angle%360)+360)%360;
    state.pitch=cut(state.pitch,22,64);state.zoom=cut(state.zoom,70,175);
    const reach=state.zoom/100;
    state.dx=cut(state.dx,-280*reach,280*reach);
    state.dy=cut(state.dy,-212*reach,212*reach);
  }
  const wire=q('.wires');
  wire.innerHTML =
    locations.map(([k])=>'<g class="pin" data-pin="'+k+'"><path class="pin-line"/><path class="line2"/><circle class="pin-end" r="6"/></g>').join('');
  q('.locations').innerHTML=locations.map(([k,name])=>

    '<button type="button" data-to="'+k+'" class="spot" aria-label="'+name+'"><span class="tag">'+name+'</span></button>'
  ).join('');
  const pins=locations.map(([k])=>({key:k,button:q('.spot[data-to="'+k+'"]'),pin:q('[data-pin="'+k+'"]')}));
  function pointClose(k){
    const target=project(anchors[k],current),u=target[0],v=target[1];
    if(u<0||v<0||u>=900||v>=700)return target;
    const id=locations.findIndex(([j])=>j===k)+1;
    if(pick(u,v)===id)return target;
    for(let i=4;i<143;i+=5)for(let j=0;j<20;j++){
      const a=j*.314159,x=u+Math.cos(a)*i,y=v+Math.sin(a)*i;
      if(pick(x,y)===id)return [x,y];
    }
    return target;
  }
  function labels(fast=false){
    if(!current)return;
    const pos={};
    for(const p of pins)pos[p.key]=fast?project(anchors[p.key],current):pointClose(p.key);
    if(fast)return;
    const unit=room.clientWidth/900,used=[],pivots=Object.values(pos);
    const meta=pins.map(p=>({...p,w:(p.button.offsetWidth+6)*.5/unit,h:23/unit}));
    for(const {key,button,pin,w,h} of meta){
      const [a,b]=pos[key];
      let x,y,min=Infinity;
      const dir=Math.atan2((b-350)*1.25,a-450),reach=Math.max(93,34/unit);
      function tryAt(x0,y0,penalty){
        const X=cut(x0,w+2,898-w),Y=cut(y0,h+1,699-h);
        if(used.some(([i,j,a,b])=>Math.abs(i-X)<w+a&&Math.abs(j-Y)<h+b))return;
        let loss=Math.hypot(X-x0,Y-y0)*.85+penalty;
        for(const [u,v] of pivots)if(Math.abs(X-u)<w+6/unit&&Math.abs(Y-v)<h+6/unit)loss+=400;
        if(loss<min){min=loss;x=X;y=Y}
      }
      for(const length of [1,1.4,1.9,2.6]){
        for(let i=0;i<16;i++){
          const t=dir+i*Math.PI/8;tryAt(a+reach*length*Math.cos(t),b+reach*length*Math.sin(t),Math.min(i,16-i)*17+(length-1)*95);
        }
      }
      if(min===Infinity)for(let j=h+1;j<700-h;j+=h*.5)for(let i=w+2;i<900-w;i+=w*.5)tryAt(i,j,Math.hypot(i-a,j-b));
      if(min===Infinity){x=cut(a,w+2,898-w);y=cut(b,h+1,699-h)}
      used.push([x,y,w,h]);button.style.left=(x/9)+'%';button.style.top=(y/7)+'%';
      const start='M'+x+' '+y+' L'+cut(a,5,895)+' '+cut(b,5,695);
      pin.children[0].setAttribute('d',start);pin.children[1].setAttribute('d',start);
      pin.children[2].setAttribute('cx',cut(a,6,894));pin.children[2].setAttribute('cy',cut(b,6,694));
    }
  }
  function pick(x,y){
    const w=scene.width,h=scene.height;
    if(!picking||x<0||x>=900||y<0||y>=700)return 0;
    return picking[(x*w/900|0)+w*(y*h/700|0)];
  }
  function updateTools(){
    q('.rotation').textContent=(Math.round(state.angle)%360)+'°';q('.measure').textContent=Math.round(state.zoom)+'%';
    q('[data-action="in"]').disabled=state.zoom>=175;
    q('[data-action="out"]').disabled=state.zoom<=70;
  }

  let lastTap = null;
  listen(room, 'focusin', e => {
    focusKey = e.target.closest('.spot')?.dataset.to || '';
    paintContours();
  });
  listen(room, 'focusout', () => {
    focusKey = '';
    paintContours();
  });
  function selection(key) {
    const changed=(key==='desk')!==(selectedKey==='desk');
    selectedKey = key;
    if(changed){worldKey='';render(false)}else paintContours();
    for (const p of pins) {
      p.button.setAttribute('aria-pressed', String(p.key === key));
      p.pin.classList.toggle('on', p.key === key);
    }
  }
  function update(value) {
    if (!options.owner || (trace?.day===value?.day && trace?.minute===value?.minute
        && trace?.sheets===value?.sheets && trace?.sealed===value?.sealed)) return;
    trace=value;
    const target=pins.find(p=>p.key==='desk').button;
    if (trace?.sheets) target.setAttribute('aria-description', trace.sealed?'有已核对的成稿':'有已保存的手稿');
    else target.removeAttribute('aria-description');
    worldKey='';
    render(false);
  }
  function labelsVisible() {
    q('.label-control').setAttribute('aria-pressed',String(state.pins));
    room.classList.toggle('clean', !state.pins);
  }
  function open(key) {
    const rect = scene.getBoundingClientRect();
    const [x,y] = current ? pointClose(key) : [450,350];
    options.open(key, rect.left + rect.width * cut(x/900,0,1), rect.top + rect.height * cut(y/700,0,1));
  }
  listen(q('.label-control'),'click',()=>{
    lastTap=null;
    state.pins = !state.pins;
    labelsVisible();
    keep();
  });
  listen(room,'click',e=>{
    const k = e.target.closest('.spot')?.dataset.to;
    if (e.detail === 0 && k) {
      if (options.embedded) options.select(k);
      else open(k);
    }
  });
  function tapItem(k,e){
    const tap={k,x:e.clientX,y:e.clientY,t:e.timeStamp,type:e.pointerType||'mouse'},prev=lastTap;
    const paired=prev&&prev.k===k&&prev.type===tap.type&&tap.t-prev.t<=460&&
      Math.hypot(tap.x-prev.x,tap.y-prev.y)<=(tap.type==='touch'?20:9);
    lastTap=paired?null:tap;
    options.select(k);
    if(paired)open(k);
  }
  let pending=0,hoverKey='',finishWheel=0;
  const pointers=new Map();
  function hover(id){
    const k=locations[id-1]?.[0]||'';
    if(k===hoverKey)return;
    hoverKey=k;
    paintContours();
    for(const p of pins){p.pin.classList.toggle('hot',k===p.key);p.button.classList.toggle('hot',k===p.key)}
    scene.classList.toggle('cursor-interaction',!!k);
  }
  function preview(){
    normalize();
    if(!pending)pending=requestAnimationFrame(()=>{pending=0;updateTools();render(true)});
  }
  function finish(saveIt=true){
    clearTimeout(finishWheel);finishWheel=0;cancelAnimationFrame(pending);pending=0;
    normalize();hover(0);room.classList.remove('turning','moving','dragging');updateTools();render(false);if(saveIt)keep();
  }
  function zoomBy(next,x=450,y=350){
    const z=cut(next,70,175),r=z/state.zoom;
    state.dx=(x-450)*(1-r)+state.dx*r;state.dy=(y-350)*(1-r)+state.dy*r;state.zoom=z;
    normalize();
  }
  listen(q('.cameras'),'click',e=>{
    const id=e.target.closest('button')?.dataset.action;
    if(!id)return;
    lastTap=null;
    if(id==='left'||id==='right')state.angle+=id==='left'?-45:45;
    if(id==='out'||id==='in')zoomBy(Math.round(state.zoom)+(id==='out'?-10:10));
    if(id==='reset')Object.assign(state,defaults);
    finish();
  });
  function where(e){
    const r=scene.getBoundingClientRect();return [(e.clientX-r.left)*900/r.width,(e.clientY-r.top)*700/r.height];
  }
  function fingerState(){
    const pts=Array.from(pointers.values());
    if(pts.length===1)return [...pts[0],0];
    const [[x,y],[a,b]]=pts;return [(x+a)/2,(y+b)/2,Math.max(1,Math.hypot(x-a,y-b))];
  }
  let motion=null;
  function beginGesture(kind,id=0,skipClick=false){
    const [x,y,d]=fingerState();
    motion={kind,id,x,y,d,started:skipClick,axis:'',slop:900/scene.getBoundingClientRect().width,
      base:{angle:state.angle,pitch:state.pitch,zoom:state.zoom,dx:state.dx,dy:state.dy}};
  }
  function softStart(n,tolerance){
    return Math.abs(n)<=tolerance?0:n-tolerance*tolerance/n;
  }
  function applyMotion(e){
    if(!motion||!pointers.has(e.pointerId))return;
    pointers.set(e.pointerId,where(e));
    const [x,y,d]=fingerState(),m=motion,base=m.base,dx=x-m.x,dy=y-m.y;
    const slop=m.slop*(e.pointerType==='touch'?8:5);
    if(!m.started){
      if(Math.hypot(dx,dy)<slop)return;
      m.axis=Math.abs(dx)>2*Math.abs(dy)?'x':Math.abs(dy)>2*Math.abs(dx)?'y':'';
      m.started=true;
    }
    hover(0);room.classList.add('turning','dragging');room.classList.toggle('moving',m.kind!=='orbit');
    if(m.kind==='pinch'){
      state.zoom=cut(base.zoom*d/Math.max(1,m.d),70,175);
      const ratio=state.zoom/base.zoom;
      state.dx=x-450-(m.x-450-base.dx)*ratio;
      state.dy=y-350-(m.y-350-base.dy)*ratio;
    }else if(m.kind==='move'){
      state.dx=base.dx+dx;state.dy=base.dy+dy;
    }else{
      // Positive yaw moves the near side to the left. Map the gesture to the near side.
      const yaw=softStart(dx,slop*(m.axis==='y'?2.2:.78));
      const tilt=softStart(dy,slop*(m.axis==='x'?2.2:.78));
      state.angle=base.angle-yaw*.215*100/base.zoom;
      state.pitch=cut(base.pitch+tilt*.151*100/base.zoom,22,64);
    }
    preview();
  }
  function itemAt(target,point){
    const spot=target.closest('.spot');
    if(!spot)return pick(...point);
    const label=pins.findIndex(p=>p.button===spot)+1;
    // A visible object under the transparent padding wins over the expanded label target.
    return target===spot?(pick(...point)||label):label;
  }
  listen(room,'pointerdown',e=>{
    if(!current||pointers.size>=2||e.button<0||e.button>2)return;
    if(pointers.size&&e.pointerType!=='touch')return;
    if(finishWheel)finish();
    const point=where(e),id=itemAt(e.target,point);
    const pan=e.button===1||e.button===2||e.shiftKey||(e.ctrlKey&&e.pointerType==='mouse');
    if(pan||!id||pointers.size)lastTap=null;
    if(pan)e.preventDefault();
    pointers.set(e.pointerId,point);
    room.setPointerCapture(e.pointerId);
    if(pointers.size===2)beginGesture('pinch',0,true);
    else beginGesture(pan?'move':'orbit',pan?0:id);
  });
  listen(room,'pointermove',e=>{
    if(pointers.has(e.pointerId))applyMotion(e);
    else if(!pointers.size&&!finishWheel&&e.pointerType==='mouse')hover(itemAt(e.target,where(e)));
  });
  function pointerDone(e){
    if(!pointers.has(e.pointerId))return;
    const released=e.type==='pointerup';
    if(released)applyMotion(e);
    pointers.delete(e.pointerId);
    if(pointers.size){beginGesture('orbit',0,true);return}
    const ended=motion;motion=null;
    if(ended.started){lastTap=null;finish();return}
    if(released&&ended.id&&ended.kind==='orbit')tapItem(pins[ended.id-1].key,e);
    else lastTap=null;
  }
  function cancelMotion(){
    lastTap=null;
    if(!motion&&!finishWheel)return;
    const ids=Array.from(pointers.keys());
    pointers.clear();motion=null;
    for(const id of ids)if(room.hasPointerCapture(id))room.releasePointerCapture(id);
    finish();
  }
  listen(room,'pointercancel',pointerDone);
  listen(room,'pointerup',pointerDone);
  listen(room,'lostpointercapture',e=>{if(e.target===room)pointerDone(e)});
  listen(room,'pointerleave',()=>{if(!pointers.size)hover(0)});
  listen(window,'blur',cancelMotion);
  // Pointer clicks have already been disambiguated on release. Keep keyboard activation intact.
  listen(room,'contextmenu',e=>{if(e.button===2||e.ctrlKey||motion)e.preventDefault()});
  listen(room,'auxclick',e=>{if(e.button===1)e.preventDefault()});
  // On the overview the wheel belongs to the page, even over the canvas.
  if (!options.embedded) listen(room,'wheel',e=>{
    lastTap=null;
    if(!current||!e.deltaY||pointers.size)return;
    const [x,y]=where(e);
    if(x<0||x>900||y<0||y>700)return;
    e.preventDefault();
    const dy=e.deltaY*(e.deltaMode===1?32:e.deltaMode===2?120:1);
    const step=cut(-dy*(e.ctrlKey?.008:.00115),-.22,.22);
    const next=cut(state.zoom*Math.exp(step),70,175);
    if(Math.abs(next-state.zoom)<.0001)return;
    zoomBy(next,x,y);hover(0);room.classList.add('turning');preview();
    clearTimeout(finishWheel);finishWheel=setTimeout(()=>finish(),120);
  },{passive:false});

  // During a scroll transition the existing bitmap scales with the room.
  // Re-rasterize once the size settles, not for each intermediate width.
  let resizeTimer;
  function refit() {
    if (!room.clientWidth || pointers.size) return;
    if (scene.width !== pixels()) render(false);
    else { paintContours(); labels(); }
  }
  const resize = new ResizeObserver(() => {
    if (!options.embedded || scene.width <= 1) return refit();
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(refit, 85);
  });
  const theme = new MutationObserver(()=>render(false));
  theme.observe(document.documentElement,{attributes:true,attributeFilter:['data-theme']});
  resize.observe(room);
  labelsVisible();
  finish(false);
  return {selection,update,dispose(){
    events.abort();
    resize.disconnect();
    clearTimeout(resizeTimer);
    theme.disconnect();
    cancelAnimationFrame(pending);
    clearTimeout(finishWheel);
    wire.replaceChildren();
    q('.locations').replaceChildren();
  }};
}
