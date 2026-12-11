let D=/*DATA*/null;
const POLL_MS=15000, PX=(D&&D.config&&D.config.px_per_mm)||20;
const $=id=>document.getElementById(id);
const fmt=(n,d=0)=>n==null?'–':Number(n).toLocaleString('en-US',{maximumFractionDigits:d,minimumFractionDigits:d});
const esc=s=>String(s??'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
let C, REF, byId, LABEL, stepsOrder, lastPoll=0, lastOk=0, pollFail=false, newSteps=new Set();
let cur=null, sel=null;
let ZONES=true; try{ZONES=localStorage.getItem('lm_zones')!=='off'}catch(e){}
const W={ls:null,ll:'F.Cu',rs:null,rl:'F.Cu',link:true,mode:'side',op:.5,s:1,tx:0,ty:0,fitted:true,div:.5,hunks:[],hi:-1,blink:false,hover:null};

/* ---------- data ---------- */
function index(){
  C=D.config||{}; REF=C.reference_step||null;
  byId=Object.fromEntries(D.steps.map(s=>[s.step,s]));
  LABEL=Object.fromEntries(D.steps.map(s=>[s.step,s.label]));
  stepsOrder=D.steps.map(s=>s.step);
}
const lastStep=()=>D.steps.filter(s=>s.step!==REF).slice(-1)[0]||D.steps[D.steps.length-1];
const layersOf=st=>(byId[st]?.copper_layers||[]).map(L=>({id:L.id,idx:L.idx,user:L.user,col:L.color,type:L.type}));
const layerInfo=(st,id)=>layersOf(st).find(l=>l.id===id);
const imgSrc=(st,id)=>{const s=byId[st];if(!s)return null;const set=(!ZONES&&s.images_nozone)?s.images_nozone:s.images;return set[id]?`${set[id]}?v=${encodeURIComponent(s.stamp||'')}`:null};
function setZones(on){ZONES=on;try{localStorage.setItem('lm_zones',on?'on':'off')}catch(e){}const b=$('zones');b.setAttribute('aria-pressed',String(on));b.innerHTML=on?'Zones: on':'Zones: off';grid();wsLoad()}
const roleOf=id=>(C.layer_roles||{})[id]||'';
const shortOf=(id,u)=>(C.layer_short||{})[id]||(u||'').replace(/^L\d+_/,'').toLowerCase();

/* ---------- polling ---------- */
async function poll(manual){
  lastPoll=Date.now();
  try{
    const r=await fetch('data.json?t='+Date.now(),{cache:'no-store'});
    if(!r.ok) throw new Error(r.status);
    const nd=await r.json(); lastOk=Date.now(); pollFail=false;
    if(nd.version&&nd.version!==D.version){
      const old=D, oldLast=lastStep().step, oldIds=new Set(old.steps.map(s=>s.step));
      D=nd; index();
      D.steps.forEach(s=>{if(!oldIds.has(s.step)) newSteps.add(s.step)});
      const nl=lastStep().step;
      if(cur===oldLast||!byId[cur]) cur=nl;
      if(W.rs===oldLast||!byId[W.rs]) W.rs=nl;
      if(!byId[W.ls]) W.ls=REF||nl;
      pulse(); renderAll(); wsRebuildSelects(); wsLoad(); rpLoadReg();
    }
  }catch(e){ pollFail=true; }
  tick();
}
function pulse(){const d=$('dot');d.classList.remove('pulse');void d.offsetWidth;d.classList.add('pulse')}
function tick(){
  const now=Date.now(), dot=$('dot');
  if(pollFail&&!lastOk){dot.className='dot off';$('refresh').textContent='Offline copy: live data unavailable here';return}
  const a=Math.round((now-lastPoll)/1000), next=Math.max(0,Math.round((lastPoll+POLL_MS-now)/1000));
  dot.className='dot'+((now-lastOk)>POLL_MS*3?' stale':'');
  const la=$('liveage'); if(la){const P=(C.progress&&C.progress.phases)||[];const lv=P.find(p=>p.live&&p.live.running);if(lv)la.textContent=`reading ${Math.max(0,Math.round(Date.now()/1000-lv.live.at_epoch))} s old`}
  $('refresh').textContent=`Last refresh ${a} s ago · next in ${next} s · data from ${C.updated||'–'}${pollFail?' · last check failed':''}`;
}


/* ---------- overall progress ---------- */
function phaseDone(p){
  if(typeof p.done==='number')return Math.max(0,Math.min(1,p.done));
  if(p.live&&p.live.running)return Math.max(0,Math.min(0.99,p.live.frac)); // a pass is running: follow the router
  if(p.auto==='routing'){ // share of unconnected items closed since the first measured step
    let st=D.steps.filter(s=>s.step!==REF&&s.unconnected!=null); if(p.from){const k=st.findIndex(s=>s.step===p.from);if(k>=0)st=st.slice(k)} if(!st.length)return 0;
    const base=Math.max(...st.map(s=>s.unconnected)), now=st[st.length-1].unconnected; return base?Math.max(0,Math.min(1,1-now/base)):1;
  }
  if(p.auto==='drc'){ // real DRC errors driven to zero, measured from the worst step after routing began
    const st=D.steps.filter(s=>s.step!==REF); if(!st.length)return 0; const f=realN(st[st.length-1]);
    const base=Math.max(1,...st.slice(-4).map(realN)); return f===0?1:Math.max(0,1-f/base);
  }
  return 0;
}
function progress(){
  const P=(C.progress&&C.progress.phases)||[]; if(!P.length){$('prog').hidden=true;return} $('prog').hidden=false;
  const tw=P.reduce((a,p)=>a+(p.weight||1),0); let pct=0, active=null;
  const segs=P.map(p=>{const d=phaseDone(p);pct+=(p.weight||1)*d;if(active==null&&d<1)active=p;return {p,d}});
  pct=Math.round(pct/tw*100);
  $('prog').setAttribute('aria-valuenow',pct);
  $('prog').innerHTML=`<div class="row"><div style="display:flex;align-items:baseline;gap:12px"><span class="pct">${pct}%</span><span class="now">${active?`Now: <b>${esc(active.name)}</b>${active.live&&active.live.running?` · router: ${esc(active.live.stage)} · <span id="liveage"></span>`:(active.detail?' · '+esc(active.detail):'')}`:'<b>All phases complete</b>'}</span></div><span class="now">${esc(C.progress.eta||'')}</span></div>
    <div class="pbar">${segs.map(({p,d})=>`<div class="seg ${d>=1?'done':(p===active?'active':'')}" style="flex:${p.weight||1}" title="${esc(p.name)}: ${Math.round(d*100)}%"><div class="fill" style="width:${d*100}%"></div></div>`).join('')}</div>
    <div class="plegend">${segs.map(({p,d})=>`<span><i style="background:${d>=1?'var(--ok)':p===active?'var(--copper)':'var(--line)'}"></i>${esc(p.name)} <b>${Math.round(d*100)}%</b></span>`).join('')}</div>`;
}

/* ---------- header, status, steps ---------- */
function header(){
  $('metaline').textContent=C.meta||''; $('intro').textContent=C.intro||'';
  $('stknote').textContent=C.stackup_note||''; $('rulesnote').textContent=C.rules_note||'';
}
const realN=s=>Object.values(s.real||{}).reduce((a,b)=>a+b,0);
function status(){
  const f=lastStep(), rn=realN(f);
  const chips=[[rn,'real DRC errors',rn?'bad':'ok'],[fmt(f.unconnected),'unconnected',f.unconnected?'bad':'ok'],[fmt(f.parts),'parts',''],[fmt(f.vias),'vias','']];
  if(C.status) chips.push([esc(C.status),'','txt']);
  (C.extra_chips||[]).forEach(c=>chips.push([c.value,c.label,c.state||'']));
  $('status').innerHTML=chips.map(([v,l,c])=>`<div class="chip ${c}"><b>${v}</b>${l?`<span>${l}</span>`:''}</div>`).join('');
}
function steps(){
  let i=0;
  $('steps').innerHTML=D.steps.map(s=>`<button data-s="${s.step}" class="${newSteps.has(s.step)?'new':''}" aria-pressed="${s.step===cur}"><span class="n">${s.step===REF?'REF':(++i)}</span>${esc(s.label)}</button>`).join('');
  $('steps').querySelectorAll('button').forEach(b=>b.onclick=()=>{cur=b.dataset.s;newSteps.delete(cur);if(cur!==REF){W.rs=cur;wsRebuildSelects();wsLoad()}renderAll()});
  const s=byId[cur]; $('stepnote').innerHTML=`<b>${esc(s.label)}.</b> ${esc(s.note||'')}`;
}

/* ---------- stackup, cards, tables ---------- */
function stackup(){
  const last=lastStep(); const rows=(last.stackup||[]).filter(r=>r.type&&!/silk|paste/i.test(r.type));
  let y=6,s='';
  rows.forEach(r=>{
    const th=parseFloat(r.thickness||0);
    if(r.type==='copper'){const L=layerInfo(last.step,r.name)||{col:'#888',idx:'?',user:''};
      s+=`<g data-l="${r.name}" tabindex="0" role="button" aria-label="L${L.idx} ${r.name}"><rect class="cu" x="4" y="${y}" width="150" height="12" fill="${L.col}"/><text x="158" y="${y+9.5}" font-size="10">L${L.idx} · ${r.name}</text><text class="sub" x="232" y="${y+9.5}" font-size="9">${esc(shortOf(r.name,L.user))}</text></g>`;y+=13;}
    else if(/mask/i.test(r.type)){s+=`<rect x="4" y="${y}" width="150" height="4" fill="#2f6b4f" opacity=".85"/>`;y+=5;}
    else{const h=Math.max(11,th*55);s+=`<rect x="4" y="${y}" width="150" height="${h}" fill="var(--panel2)" stroke="var(--line)"/><text class="sub" x="10" y="${y+h/2+3.5}" font-size="9">${r.type} ${r.thickness} mm${r.epsilon_r?' · εr '+r.epsilon_r:''}</text>`;y+=h+1;}
  });
  const tot=rows.reduce((a,r)=>a+parseFloat(r.thickness||0),0);
  s+=`<text class="sub" x="4" y="${y+12}" font-size="9.5">total ≈ ${tot.toFixed(2)} mm</text>`;
  $('stk').setAttribute('viewBox',`0 0 300 ${y+18}`);$('stk').innerHTML=s;
  $('stk').querySelectorAll('g').forEach(g=>{const go=()=>{setLayer(g.dataset.l,'both');$('ws').scrollIntoView({behavior:'smooth',block:'start'})};g.onclick=go;g.onkeydown=e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();go()}}});
}
function prevOf(st){const list=D.steps.filter(s=>s.step!==REF);const i=list.findIndex(s=>s.step===st);return i>0?list[i-1]:null}
function delta(a,b,d=0){if(b==null)return'';const x=a-b;if(Math.abs(x)<(d?0.05:0.5))return'';return `<span class="delta ${x>0?'up':'dn'}">${x>0?'+':''}${fmt(x,d)}</span>`}
function grid(){
  const s=byId[cur],p=prevOf(cur);
  $('grid').innerHTML=layersOf(cur).map(L=>{
    const st=(s.stats||{})[L.id], ps=p&&p.stats?p.stats[L.id]:null, src=imgSrc(cur,L.id);
    return `<article class="card${W.rl===L.id?' sel':''}" data-l="${L.id}"><header><span class="nm"><span class="sw" style="background:${L.col}"></span>L${L.idx} · ${L.id}</span><span class="role">${esc(roleOf(L.id)||L.user)}</span></header>
      <button class="thumb" data-l="${L.id}" aria-label="Open L${L.idx} in compare">${src?`<img src="${src}" alt="L${L.idx} ${L.id} at ${esc(s.label)}" loading="lazy">`:''}<span>${ZONES?'':'zones hidden · '}compare ↗</span></button>
      ${st?`<div class="stats"><div><b>${fmt(st.tracks)} ${delta(st.tracks,ps&&ps.tracks)}</b><span>tracks</span></div><div><b>${fmt(st.length,1)} ${delta(st.length,ps&&ps.length,1)}</b><span>track mm</span></div><div><b>${fmt(st.zone_area)} ${delta(st.zone_area,ps&&ps.zone_area)}</b><span>pour mm²</span></div><div><b>${fmt(st.pads)}</b><span>pads</span></div></div>`:''}</article>`}).join('');
  $('grid').querySelectorAll('.thumb').forEach(b=>b.onclick=()=>{if(cur!==REF){W.rs=cur}setLayer(b.dataset.l,'both');wsRebuildSelects();wsLoad();$('ws').scrollIntoView({behavior:'smooth',block:'start'})});
}
function hist(){
  let i=0;
  $('hist').innerHTML=`<thead><tr><th>#</th><th>Step</th><th>Parts</th><th>Vias</th><th>Unconnected</th><th>Real errors</th><th>Import warnings</th></tr></thead><tbody>`+D.steps.map(s=>{const rn=realN(s);const real=Object.entries(s.real||{});
    const rt=rn?`<span class="pill ${s.step===REF?'p-warn':'p-bad'}">${rn}</span> <span class="muted" style="font-size:12px">${real.map(([k,v])=>k.replace(/_/g,' ')+' '+v).join(', ')}</span>`:'<span class="pill p-ok">0</span>';
    const un=s.unconnected==null?'–':(s.unconnected?`<span class="pill p-warn">${s.unconnected}</span>`:'<span class="pill p-ok">0</span>');
    return `<tr class="${s.step===cur?'cur':''}"><td class="num">${s.step===REF?'REF':(++i)}</td><td><b>${esc(s.label)}</b><br><span class="muted" style="font-size:12px">${esc(s.note||'')}</span></td><td class="num">${fmt(s.parts)}</td><td class="num">${fmt(s.vias)}</td><td class="num">${un}</td><td>${rt}</td><td class="num muted">${fmt(s.cosm)}</td></tr>`}).join('')+'</tbody>';
}
function rails(){
  if(!D.rails||!D.rails.length){$('railsec').hidden=true;return} $('railsec').hidden=false;
  const P=D.paths||{};
  $('rails').innerHTML=`<thead><tr><th>Net</th><th>Role</th><th>Design current</th><th>Pour mm² by layer</th><th>Widest track</th><th>Vias</th><th>Wide path</th></tr></thead><tbody>`+D.rails.map(r=>{const p=P[r.net];let chk='<span class="muted">n/a</span>';
    if(p){const bad=p.bad.filter(x=>!(C.path_waivers||[]).some(w=>x.endsWith(w)));chk=bad.length?`<span class="pill p-bad">${bad.length} open</span>`:`<span class="pill p-ok">pass</span> <span class="muted">${p.ok} pairs</span>`}
    if(r.plane)chk='<span class="pill p-ok">planes</span>';
    const pour=Object.entries(r.pour||{}).map(([k,v])=>`${k} ${fmt(v,1)}`).join(' · ')||'<span class="muted">tracks only</span>';
    return `<tr><td class="num">${esc(r.net)}</td><td>${esc(r.desc||'')}</td><td class="num">${fmt(r.amps,1)} A</td><td class="num">${pour}</td><td class="num">${fmt(r.wmax,2)} mm</td><td class="num">${r.vias}</td><td>${chk}</td></tr>`}).join('')+'</tbody>';
}
function renderAll(){
  header();progress();status();steps();stackup();grid();hist();rails();
  $('roles').innerHTML=layersOf(lastStep().step).map(L=>`<li><b>L${L.idx} · ${L.id}</b>${L.user?' ('+esc(L.user)+')':''}: ${(C.layer_details||{})[L.id]||esc(roleOf(L.id)||L.type)}</li>`).join('');
  $('review').innerHTML=(C.review||[]).map(r=>`<li>${r}</li>`).join('')||'<li class="muted">Nothing flagged.</li>';
}

/* ---------- compare workspace ---------- */
const imgCache={}, maskCache={}, diffCache={};
function loadImg(src){if(!src)return Promise.resolve(null);if(!imgCache[src])imgCache[src]=new Promise(res=>{const im=new Image();im.onload=()=>res(im);im.onerror=()=>res(null);im.src=src});return imgCache[src]}
function pixels(im){const c=document.createElement('canvas');c.width=im.naturalWidth;c.height=im.naturalHeight;const x=c.getContext('2d');x.drawImage(im,0,0);return x.getImageData(0,0,c.width,c.height)}
function maskOf(src,im){
  if(maskCache[src])return maskCache[src];
  const d=pixels(im).data, n=d.length/4, m=new Uint8Array(n);
  for(let i=0;i<n;i++){const r=d[4*i],g=d[4*i+1],b=d[4*i+2];const mx=Math.max(r,g,b),mn=Math.min(r,g,b);m[i]=(mx-mn>55&&mx>70)?1:((mx>60)?2:0)} // 1 copper, 2 outline/fab/holes-gray, 0 background
  return maskCache[src]={m,w:im.naturalWidth,h:im.naturalHeight};
}
function diffOf(a,b,ia,ib){
  const key=a+'|'+b; if(diffCache[key])return diffCache[key];
  const A=maskOf(a,ia),B=maskOf(b,ib),w=Math.min(A.w,B.w),h=Math.min(A.h,B.h);
  const c=document.createElement('canvas');c.width=w;c.height=h;const x=c.getContext('2d');const img=x.createImageData(w,h);const o=img.data;
  let add=0,del=0,both=0; const T=16,tw=Math.ceil(w/T),th=Math.ceil(h/T),tiles=new Uint16Array(tw*th);
  for(let yy=0;yy<h;yy++)for(let xx=0;xx<w;xx++){
    const ia_=yy*A.w+xx, ib_=yy*B.w+xx, k=4*(yy*w+xx), pa=A.m[ia_]===1, pb=B.m[ib_]===1;
    let r=14,g=19,bl=17;
    if(pa&&pb){r=86;g=96;bl=92;both++}
    else if(pa){r=255;g=93;bl=93;del++;tiles[((yy/T)|0)*tw+((xx/T)|0)]++}
    else if(pb){r=61;g=220;bl=132;add++;tiles[((yy/T)|0)*tw+((xx/T)|0)]++}
    else if(A.m[ia_]===2||B.m[ib_]===2){r=48;g=56;bl=53}
    o[k]=r;o[k+1]=g;o[k+2]=bl;o[k+3]=255;
  }
  x.putImageData(img,0,0);
  // hunks: connected groups of changed tiles
  const seen=new Uint8Array(tw*th), hunks=[];
  for(let t=0;t<tw*th;t++){ if(tiles[t]<6||seen[t])continue;
    let q=[t],x0=1e9,y0=1e9,x1=-1,y1=-1,px=0;seen[t]=1;
    while(q.length){const u=q.pop();const ux=u%tw,uy=(u/tw)|0;px+=tiles[u];x0=Math.min(x0,ux);y0=Math.min(y0,uy);x1=Math.max(x1,ux);y1=Math.max(y1,uy);
      for(let dy=-1;dy<=1;dy++)for(let dx=-1;dx<=1;dx++){const vx=ux+dx,vy=uy+dy;if(vx<0||vy<0||vx>=tw||vy>=th)continue;const v=vy*tw+vx;if(!seen[v]&&tiles[v]>=6){seen[v]=1;q.push(v)}}}
    hunks.push({x:x0*T,y:y0*T,w:(x1-x0+1)*T,h:(y1-y0+1)*T,px});
  }
  // split very large regions into ~12 mm tiles so navigation stays useful when boards differ a lot
  const big=w*h/14, out=[];
  for(const hk of hunks){ if(hk.w*hk.h<=big){out.push(hk);continue}
    const S2=240; for(let yy=hk.y;yy<hk.y+hk.h;yy+=S2)for(let xx=hk.x;xx<hk.x+hk.w;xx+=S2){
      let px=0; for(let ty=(yy/T)|0;ty<Math.min(th,((yy+S2)/T)|0);ty++)for(let tx=(xx/T)|0;tx<Math.min(tw,((xx+S2)/T)|0);tx++)px+=tiles[ty*tw+tx];
      if(px>60)out.push({x:xx,y:yy,w:Math.min(S2,hk.x+hk.w-xx),h:Math.min(S2,hk.y+hk.h-yy),px});}}
  hunks.length=0; out.forEach(o=>hunks.push(o));
  hunks.sort((p,q)=>(Math.round(p.y/80)-Math.round(q.y/80))||(p.x-q.x));
  return diffCache[key]={canvas:c,add,del,both,hunks,w,h};
}
let IA=null,IB=null,DF=null,panes=[],blinkTimer=null,blinkB=false;
function wsRebuildSelects(){
  const opt=(sel)=>D.steps.map(s=>`<option value="${s.step}"${s.step===sel?' selected':''}>${esc(s.label)} (${layersOf(s.step).length}L)</option>`).join('');
  $('lstep').innerHTML=opt(W.ls); $('rstep').innerHTML=opt(W.rs);
  if(!W.ll) W.ll=layersOf(W.ls)[0]?.id; if(!W.rl) W.rl=layersOf(W.rs)[0]?.id;
  const lopt=(st,sel)=>{const Ls=layersOf(st);let h=Ls.map(L=>`<option value="${L.id}"${L.id===sel?' selected':''}>L${L.idx} · ${L.id}${L.user?' · '+esc(shortOf(L.id,L.user)):''}</option>`).join('');
    if(sel&&!Ls.some(L=>L.id===sel)) h=`<option value="${sel}" selected disabled>${sel}: not on this board</option>`+h; return h};
  $('llayer').innerHTML=lopt(W.ls,W.ll); $('rlayer').innerHTML=lopt(W.rs,W.rl);
  // chips: union of both sides' layers, in physical order of the larger stack
  const A=layersOf(W.ls), B=layersOf(W.rs), big=B.length>=A.length?B:A, ids=big.map(l=>l.id).concat((big===B?A:B).map(l=>l.id).filter(i=>!big.some(l=>l.id===i)));
  $('chips').innerHTML=ids.map(id=>{const L=big.find(l=>l.id===id)||A.find(l=>l.id===id)||B.find(l=>l.id===id);const inA=A.some(l=>l.id===id),inB=B.some(l=>l.id===id);
    const miss=!inA?'not on A':!inB?'not on B':'';
    return `<button data-l="${id}" class="${miss?'miss':''}" aria-pressed="${id===W.rl||(!inB&&id===W.ll)}" title="${esc(id)}${miss?' · '+miss:''}"><span class="sw" style="background:${L.col}"></span>L${L.idx}${miss?`<em>${!inA?'A':'B'}∅</em>`:''}</button>`}).join('');
  $('chips').querySelectorAll('button').forEach(b=>b.onclick=()=>setLayer(b.dataset.l,'both'));
}
function setLayer(id,side){
  if(side==='L') W.ll=id; else W.rl=id;
  if(W.link||side==='both'){ W.ll=id; W.rl=id; }
  sel=W.rl; wsRebuildSelects(); wsLoad(); grid();
}
function buildPanes(){
  const v=$('view'); v.innerHTML=''; panes=[];
  const two=W.mode==='side'; v.className='view'+(two?' two':'');
  const mk=(lab,tagc)=>{const p=document.createElement('div');p.className='pane';const c=document.createElement('canvas');const l=document.createElement('div');l.className='plabel';l.innerHTML=lab;p.append(c,l);v.append(p);const o={p,c,l};panes.push(o);attachPan(o);return o};
  if(two){mk('','L');mk('','R')} else mk('','');
  if(W.mode==='swipe'){const h=document.createElement('div');h.className='handle';h.innerHTML='<span>A | B</span>';panes[0].p.append(h);panes[0].h=h;
    h.onpointerdown=e=>{e.stopPropagation();h.setPointerCapture(e.pointerId);const r=panes[0].p.getBoundingClientRect();h.onpointermove=ev=>{W.div=Math.min(1,Math.max(0,(ev.clientX-r.left)/r.width));draw()};h.onpointerup=()=>{h.onpointermove=null}}}
}
function attachPan(o){
  let drag=null;
  o.p.onpointerdown=e=>{drag={x:e.clientX,y:e.clientY,tx:W.tx,ty:W.ty};o.p.setPointerCapture(e.pointerId);o.p.classList.add('drag')};
  o.p.onpointermove=e=>{
    const r=o.p.getBoundingClientRect();const mx=e.clientX-r.left,my=e.clientY-r.top;
    if(drag){W.tx=drag.tx+(e.clientX-drag.x);W.ty=drag.ty+(e.clientY-drag.y);W.fitted=false}
    W.hover={x:(mx-W.tx)/W.s,y:(my-W.ty)/W.s}; draw(); readout();
  };
  o.p.onpointerup=()=>{drag=null;o.p.classList.remove('drag')};
  o.p.onpointerleave=()=>{W.hover=null;draw();readout()};
  o.p.addEventListener('wheel',e=>{e.preventDefault();const r=o.p.getBoundingClientRect();zoomAt(e.clientX-r.left,e.clientY-r.top,Math.exp(-e.deltaY*0.0015))},{passive:false});
}
function zoomAt(mx,my,f){const ns=Math.min(12,Math.max(0.1,W.s*f));f=ns/W.s;W.tx=mx-(mx-W.tx)*f;W.ty=my-(my-W.ty)*f;W.s=ns;W.fitted=false;draw()}
function paneSize(){const r=panes[0].p.getBoundingClientRect();return {w:r.width,h:r.height}}
function fit(){const im=IB||IA;if(!im||!panes.length)return;const {w,h}=paneSize();W.s=Math.min(w/im.naturalWidth,h/im.naturalHeight)*0.97;W.tx=(w-im.naturalWidth*W.s)/2;W.ty=(h-im.naturalHeight*W.s)/2;W.fitted=true;draw()}
function focusBox(b){const {w,h}=paneSize();const pad=1.8;W.s=Math.min(12,Math.min(w/(b.w*pad),h/(b.h*pad)));W.tx=w/2-(b.x+b.w/2)*W.s;W.ty=h/2-(b.y+b.h/2)*W.s;W.fitted=false;draw()}
function labelHTML(side){const st=side==='L'?W.ls:W.rs,id=side==='L'?W.ll:W.rl,L=layerInfo(st,id)||{};return `<span class="tag ${side==='L'?'tagL':'tagR'}">${side==='L'?'A':'B'}</span>${esc(LABEL[st]||st)} · L${L.idx??'?'} ${id||''}`}
function missingNote(side){const st=side==='L'?W.ls:W.rs,id=side==='L'?W.ll:W.rl;return `${id} is not on ${LABEL[st]||st} (${layersOf(st).length} copper layers)`}
function drawMissing(o,x,dpr,text){
  x.setTransform(1,0,0,1,0,0);const w=o.c.width,h=o.c.height;
  x.fillStyle='#121816';x.fillRect(0,0,w,h);x.strokeStyle='#1c2521';x.lineWidth=8*dpr;
  for(let k=-h;k<w;k+=22*dpr){x.beginPath();x.moveTo(k,0);x.lineTo(k+h,h);x.stroke()}
  x.fillStyle='#c9d2cd';x.font=`${13*dpr}px IBM Plex Mono, monospace`;x.textAlign='center';x.fillText(text,w/2,h/2);
  x.fillStyle='#8a948f';x.font=`${11.5*dpr}px IBM Plex Sans, sans-serif`;x.fillText('Nothing to compare on this layer. Pick another layer or step.',w/2,h/2+20*dpr);
}
function drawImg(ctx,im,alpha){if(!im)return;ctx.globalAlpha=alpha??1;ctx.drawImage(im,0,0);ctx.globalAlpha=1}
function draw(){
  if(!panes.length)return; const dpr=window.devicePixelRatio||1;
  panes.forEach((o,i)=>{
    const r=o.p.getBoundingClientRect();o.c.width=Math.round(r.width*dpr);o.c.height=Math.round(r.height*dpr);
    const x=o.c.getContext('2d');x.setTransform(1,0,0,1,0,0);x.fillStyle='#0e1311';x.fillRect(0,0,o.c.width,o.c.height);
    x.setTransform(dpr*W.s,0,0,dpr*W.s,dpr*W.tx,dpr*W.ty);x.imageSmoothingEnabled=W.s<2;
    let lab='';
    const missA=!layerInfo(W.ls,W.ll), missB=!layerInfo(W.rs,W.rl);
    if(W.mode==='side'&&((i===0&&missA)||(i===1&&missB))){drawMissing(o,x,dpr,missingNote(i===0?'L':'R'));o.l.innerHTML=labelHTML(i===0?'L':'R')+' · <span style="color:#ffb86b">missing</span>';return}
    if(W.mode!=='side'&&(missA||missB)){drawImg(x,missA?IB:IA);o.l.innerHTML=`${labelHTML(missA?'R':'L')} · <span style="color:#ffb86b">${esc(missingNote(missA?'L':'R'))}: comparison off</span>`;return}
    if(W.mode==='side'){drawImg(x,i===0?IA:IB);lab=labelHTML(i===0?'L':'R')}
    else if(W.mode==='overlay'){drawImg(x,IA);drawImg(x,IB,W.op);lab=labelHTML('L')+' <span style="opacity:.6">+</span> '+labelHTML('R')}
    else if(W.mode==='blink'){drawImg(x,blinkB?IB:IA);lab=labelHTML(blinkB?'R':'L')}
    else if(W.mode==='diff'){if(DF)x.drawImage(DF.canvas,0,0);lab='Diff · <span style="color:var(--del)">■ only in A</span> · <span style="color:var(--add)">■ only in B</span>'}
    else if(W.mode==='swipe'){drawImg(x,IB);const cut=(W.div*r.width-W.tx)/W.s;x.save();x.beginPath();x.rect(-1e5,-1e5,cut+1e5,2e5);x.clip();drawImg(x,IA);x.restore();lab=labelHTML('L')+' | '+labelHTML('R');if(o.h)o.h.style.left=(W.div*100)+'%'}
    // current hunk frame
    if(W.hi>=0&&W.hunks[W.hi]&&W.mode!=='blink'){const b=W.hunks[W.hi];x.strokeStyle='#ffd166';x.lineWidth=2/W.s;x.setLineDash([6/W.s,4/W.s]);x.strokeRect(b.x-4,b.y-4,b.w+8,b.h+8);x.setLineDash([])}
    // synced crosshair
    if(W.hover){x.strokeStyle='rgba(255,255,255,.55)';x.lineWidth=1/W.s;x.beginPath();x.moveTo(W.hover.x,-1e4);x.lineTo(W.hover.x,1e4);x.moveTo(-1e4,W.hover.y);x.lineTo(1e4,W.hover.y);x.stroke()}
    o.l.innerHTML=lab;
  });
  $('zlabel').textContent=Math.round(W.s*100)+'%';
}
function readout(){
  const h=W.hover; if(!h||!IA&&!IB){ $('readout').innerHTML='Scroll to zoom, drag to pan. Keys: <span class="kbd">[</span> <span class="kbd">]</span> layer · <span class="kbd">n</span> <span class="kbd">p</span> change · <span class="kbd">d</span> diff · <span class="kbd">s</span> swap · <span class="kbd">z</span> zones · <span class="kbd">f</span> fit';return}
  const flip=W.rl==='B.Cu', im=IB||IA, xmm=((flip?im.naturalWidth-h.x:h.x)/PX), ymm=h.y/PX;
  const at=(src,im_)=>{if(!src||!im_)return'–';const M=maskOf(src,im_);const xi=Math.floor(h.x),yi=Math.floor(h.y);if(xi<0||yi<0||xi>=M.w||yi>=M.h)return'–';return M.m[yi*M.w+xi]===1?'copper':'—'};
  $('readout').innerHTML=`x ${xmm.toFixed(2)} mm · y ${ymm.toFixed(2)} mm from board top-left${flip?' (bottom view)':''} · A: ${at(imgSrc(W.ls,W.ll),IA)} · B: ${at(imgSrc(W.rs,W.rl),IB)}`;
}
function legend(){
  const missA=!layerInfo(W.ls,W.ll), missB=!layerInfo(W.rs,W.rl);
  if(missA||missB){$('legend').innerHTML=`<span style="color:var(--warn)">⚠ ${esc(missingNote(missA?'L':'R'))}. Only side-by-side view; no diff for this layer.</span>`;return}
  if(W.mode==='diff'&&DF){const mm2=px=>(px/(PX*PX)).toFixed(1);
    $('legend').innerHTML=`<span><i style="background:var(--del)"></i>only in A ${mm2(DF.del)} mm²</span><span><i style="background:var(--add)"></i>only in B ${mm2(DF.add)} mm²</span><span><i style="background:#56605c"></i>in both ${mm2(DF.both)} mm²</span>`}
  else $('legend').innerHTML=W.mode==='overlay'?'Overlay: B drawn over A at the chosen opacity':W.mode==='blink'?'Blink: A and B alternate every 0.65 s':W.mode==='swipe'?'Swipe: drag the white divider':'Side by side: zoom and pan are synced';
}
function hunkLabel(){const n=W.hunks.length;if(!layerInfo(W.ls,W.ll)||!layerInfo(W.rs,W.rl)){$('hlabel').textContent='n/a';$('hprev').disabled=$('hnext').disabled=true;return}$('hlabel').textContent=n?`change ${W.hi+1>0?W.hi+1:'–'} / ${n}`:'no changes';$('hprev').disabled=$('hnext').disabled=!n}
async function wsLoad(){
  const a=layerInfo(W.ls,W.ll)?imgSrc(W.ls,W.ll):null, b=layerInfo(W.rs,W.rl)?imgSrc(W.rs,W.rl):null;
  const miss=!a||!b; document.querySelectorAll('#modes button').forEach(bt=>{const off=miss&&bt.dataset.m!=='side';bt.disabled=off;bt.title=off?'Layer exists on one side only':''});
  const [ia,ib]=await Promise.all([loadImg(a),loadImg(b)]); IA=ia;IB=ib;
  DF=(ia&&ib)?diffOf(a,b,ia,ib):null; W.hunks=DF?DF.hunks:[]; if(W.hi>=W.hunks.length)W.hi=-1;
  if(miss&&W.mode!=='side'){W.prevMode=W.mode;setMode('side')} else if(!miss&&W.prevMode){const m=W.prevMode;W.prevMode=null;setMode(m)}
  hunkLabel(); legend(); if(W.fitted)fit(); else draw();
}
function setMode(m){
  W.mode=m; document.querySelectorAll('#modes button').forEach(b=>b.setAttribute('aria-pressed',b.dataset.m===m));
  $('opgrp').hidden=m!=='overlay'; clearInterval(blinkTimer);
  if(m==='blink') blinkTimer=setInterval(()=>{blinkB=!blinkB;draw()},650);
  buildPanes(); legend(); requestAnimationFrame(()=>{W.fitted?fit():draw()});
}
function wsInit(){
  const last=lastStep().step; W.rs=last; W.ls=REF||prevOf(last)?.step||last; cur=last;
  $('lstep').onchange=e=>{W.ls=e.target.value;wsRebuildSelects();wsLoad()};
  $('rstep').onchange=e=>{W.rs=e.target.value;wsRebuildSelects();wsLoad()};
  $('llayer').onchange=e=>setLayer(e.target.value,'L');
  $('rlayer').onchange=e=>setLayer(e.target.value,'R');
  $('link').onchange=e=>{W.link=e.target.checked};
  $('swap').onclick=swap;
  document.querySelectorAll('#modes button').forEach(b=>b.onclick=()=>setMode(b.dataset.m));
  $('op').oninput=e=>{W.op=e.target.value/100;draw()};
  $('zin').onclick=()=>{const {w,h}=paneSize();zoomAt(w/2,h/2,1.4)}; $('zout').onclick=()=>{const {w,h}=paneSize();zoomAt(w/2,h/2,1/1.4)};
  $('zfit').onclick=fit; $('z1').onclick=()=>{const {w,h}=paneSize();zoomAt(w/2,h/2,1/W.s)};
  $('hnext').onclick=()=>stepHunk(1); $('hprev').onclick=()=>stepHunk(-1);
  $('refreshnow').onclick=()=>poll(true);
  $('zones').onclick=()=>setZones(!ZONES); setZones(ZONES);
  new ResizeObserver(()=>{W.fitted?fit():draw()}).observe($('view'));
  document.addEventListener('keydown',e=>{
    if(/INPUT|SELECT|TEXTAREA/.test(document.activeElement?.tagName))return;
    const Ls=layersOf(W.rs).map(l=>l.id), i=Ls.indexOf(W.rl);
    if(e.key===']'&&i<Ls.length-1)setLayer(Ls[i+1],'both');
    else if(e.key==='['&&i>0)setLayer(Ls[i-1],'both');
    else if(e.key==='n')stepHunk(1); else if(e.key==='p')stepHunk(-1);
    else if(e.key==='d')setMode(W.mode==='diff'?'side':'diff');
    else if(e.key==='s')swap(); else if(e.key==='z')setZones(!ZONES); else if(e.key==='f')fit(); else return;
    e.preventDefault();
  });
  wsRebuildSelects(); buildPanes(); legend(); wsLoad();
}
function swap(){[W.ls,W.rs]=[W.rs,W.ls];[W.ll,W.rl]=[W.rl,W.ll];wsRebuildSelects();wsLoad()}
function stepHunk(d){const n=W.hunks.length;if(!n)return;W.hi=(W.hi+d+n)%n;hunkLabel();focusBox(W.hunks[W.hi])}

/* ---------- routing replay (event-journal player) ---------- */
const RP={reg:[],id:null,idx:null,ev:[],loaded:{},layer:'all',playing:false,clock:'even',speed:40,pos:0,follow:false,
  s:1,tx:0,ty:0,fitted:true,segs:new Map(),vias:new Map(),erased:new Map(),applied:0,last:0,imgs:{},hover:null};
const SPEEDS={even:[[5,'5 ev/s'],[20,'20 ev/s'],[40,'40 ev/s'],[100,'100 ev/s'],[300,'300 ev/s'],[1000,'1000 ev/s']],real:[[1,'1× router time'],[5,'5×'],[20,'20×'],[60,'60×'],[200,'200×']]};
const KCOL={route:null,rip:'#ff5d5d',restore:'#ffb86b'};
function rpLayers(){return RP.idx?RP.idx.layers:[]}
function rpColor(li){const id=rpLayers()[li];const L=byId[RP.idx?.backdrop_step]?.copper_layers?.find(l=>l.id===id)||lastStep().copper_layers.find(l=>l.id===id);return L?L.color:'#ccc'}
async function rpLoadReg(){
  RP.reg=D.replays||[]; const sel=$('rpass');
  if(!RP.reg.length){$('rp').hidden=true;return} $('rp').hidden=false;
  if(!RP.id||!RP.reg.some(r=>r.id===RP.id)) RP.id=RP.reg[RP.reg.length-1].id;
  sel.innerHTML=RP.reg.map(r=>`<option value="${r.id}"${r.id===RP.id?' selected':''}>${esc(r.label)}${r.live?' · live':''}</option>`).join('');
  await rpLoadPass(false);
}
async function rpLoadPass(fresh){
  const r=RP.reg.find(x=>x.id===RP.id); if(!r)return;
  if(fresh){RP.idx=null;RP.ev=[];RP.loaded={};rpReset();RP.pos=0}
  let idx; try{idx=await (await fetch(r.index+'?t='+Date.now(),{cache:'no-store'})).json()}catch(e){$('rpmeta').textContent='replay data unavailable here';return}
  RP.idx=idx;
  for(const c of idx.chunks){ const have=RP.loaded[c.f];
    if(have===c.n) continue;
    try{const rows=await (await fetch(`replay/${idx.id}/${c.f}?n=${c.n}`,{cache:'no-store'})).json();
      const base=idx.chunks.indexOf(c)*(idx.chunk_size||2500); // chunk k starts at event k*chunkSize
      for(let i=0;i<rows.length;i++) RP.ev[base+i]=rows[i]; RP.loaded[c.f]=rows.length;}catch(e){}
  }
  const n=RP.ev.length; $('rscrub').max=n; if(RP.follow&&idx.live) RP.pos=n;
  rpMarks(); rpLayerChips(); rpMeta(); rpBackdrop(); rpDraw();
}
function rpMeta(){const x=RP.idx;if(!x)return;const mins=(x.t_end/60000).toFixed(1);
  $('rpmeta').textContent=`${fmt(x.n)} events · ${fmt(x.adds)} laid · ${fmt(x.dels)} ripped · ${mins} min of router time${x.live?' · LIVE, still routing':''}`;
  $('rfollow').disabled=!x.live; if(!x.live&&RP.follow){RP.follow=false;$('rfollow').setAttribute('aria-pressed','false')}}
function rpMarks(){const x=RP.idx,n=Math.max(1,RP.ev.length);$('rmarks').innerHTML=(x?.stages||[]).map(s=>{const i=RP.ev.findIndex(e=>e&&e[0]>s.seq);const p=((i<0?n:i)/n)*100;return `<span style="left:${p}%" data-l="${esc(s.label)}"></span>`}).join('')}
function rpLayerChips(){const ls=rpLayers();$('rlayers').innerHTML=[`<button data-l="all" aria-pressed="${RP.layer==='all'}">All</button>`].concat(ls.map((id,i)=>`<button data-l="${id}" aria-pressed="${RP.layer===id}"><span class="sw" style="background:${rpColor(i)}"></span>L${i+1}</button>`)).join('');
  $('rlayers').querySelectorAll('button').forEach(b=>b.onclick=()=>{RP.layer=b.dataset.l;rpLayerChips();rpBackdrop();rpDraw()})}
function rpBackdrop(){const st=byId[RP.idx?.backdrop_step];const lid=RP.layer==='all'?'F.Cu':RP.layer;const set=st?(st.images_nozone||st.images):null;const src=set&&set[lid]?`${set[lid]}?v=${st.stamp||''}`:null;
  if(!src){RP.bg=null;return} loadImg(src).then(im=>{RP.bg=im;if(RP.fitted)rpFit();else rpDraw()})}
function rpReset(){RP.segs.clear();RP.vias.clear();RP.erased.clear();RP.applied=0}
function rpApply(upto){
  if(upto<RP.applied) rpReset();
  for(let i=RP.applied;i<upto&&i<RP.ev.length;i++){const e=RP.ev[i];if(!e)continue;const [seq,t,k,net,aS,aV,dS,dV]=e;
    for(let j=0;j<dS.length;j+=6){const key=dS[j]+','+dS[j+1]+','+dS[j+2]+','+dS[j+3]+','+dS[j+5];if(RP.segs.has(key))RP.segs.delete(key);else RP.erased.set(key,[dS[j],dS[j+1],dS[j+2],dS[j+3],dS[j+4],dS[j+5]])}
    for(let j=0;j<dV.length;j+=3){RP.vias.delete(dV[j]+','+dV[j+1])}
    for(let j=0;j<aS.length;j+=6){const key=aS[j]+','+aS[j+1]+','+aS[j+2]+','+aS[j+3]+','+aS[j+5];RP.segs.set(key,[aS[j],aS[j+1],aS[j+2],aS[j+3],aS[j+4],aS[j+5]]);RP.erased.delete(key)}
    for(let j=0;j<aV.length;j+=3){RP.vias.set(aV[j]+','+aV[j+1],[aV[j],aV[j+1],aV[j+2]])}
  }
  RP.applied=Math.min(upto,RP.ev.length);
}
function rpScale(){const W=RP.bg?RP.bg.naturalWidth:1040,bb=RP.idx?.bbox||[0,0,52,37];return W/bb[2]} // image px per mm
function rpPaint(x,w,h,s,tx,ty,pos){
  x.setTransform(1,0,0,1,0,0);x.fillStyle='#0e1311';x.fillRect(0,0,w,h);
  x.setTransform(s,0,0,s,tx,ty);
  if(RP.bg){x.globalAlpha=RP.layer==='all'?0.35:1;x.drawImage(RP.bg,0,0);x.globalAlpha=1}
  rpApply(Math.floor(pos));
  const sc=rpScale()/100, ls=rpLayers(), single=RP.layer!=='all', li0=single?ls.indexOf(RP.layer):-1, flip=RP.layer==='B.Cu', W=RP.bg?RP.bg.naturalWidth:1040;
  const X=v=>flip?W-v*sc:v*sc, Y=v=>v*sc;
  x.lineCap='round';
  if(single){x.strokeStyle='#0e1311';for(const g of RP.erased.values()){if(g[5]!==li0)continue;x.lineWidth=g[4]/1000*rpScale()+1.2;x.beginPath();x.moveTo(X(g[0]),Y(g[1]));x.lineTo(X(g[2]),Y(g[3]));x.stroke()}}
  const order=single?[li0]:ls.map((_,i)=>ls.length-1-i);
  for(const li of order){x.strokeStyle=rpColor(li);x.globalAlpha=single?1:0.85;
    for(const g of RP.segs.values()){if(g[5]!==li)continue;x.lineWidth=Math.max(g[4]/1000*rpScale(),0.8);x.beginPath();x.moveTo(X(g[0]),Y(g[1]));x.lineTo(X(g[2]),Y(g[3]));x.stroke()}}
  x.globalAlpha=1;x.fillStyle='#c9d2cd';
  for(const v of RP.vias.values()){x.beginPath();x.arc(X(v[0]),Y(v[1]),v[2]/200*rpScale(),0,6.2832);x.fill()}
  // recent activity highlight (last 12 events)
  const i1=Math.floor(pos),i0=Math.max(0,i1-12);
  for(let i=i0;i<i1&&i<RP.ev.length;i++){const e=RP.ev[i];if(!e)continue;const age=(i1-i)/12,kind=RP.idx.kinds[e[2]]||'';
    const add=e[4],del=e[6];x.globalAlpha=Math.max(0.15,1-age);
    x.strokeStyle=kind==='restore'?'#ffb86b':'#ffffff';for(let j=0;j<add.length;j+=6){if(single&&add[j+5]!==li0)continue;x.lineWidth=Math.max(add[j+4]/1000*rpScale(),1)+1.5;x.beginPath();x.moveTo(X(add[j]),Y(add[j+1]));x.lineTo(X(add[j+2]),Y(add[j+3]));x.stroke()}
    x.strokeStyle='#ff5d5d';for(let j=0;j<del.length;j+=6){if(single&&del[j+5]!==li0)continue;x.lineWidth=Math.max(del[j+4]/1000*rpScale(),1)+1.5;x.beginPath();x.moveTo(X(del[j]),Y(del[j+1]));x.lineTo(X(del[j+2]),Y(del[j+3]));x.stroke()}}
  x.globalAlpha=1;
}
function rpStage(seq){let l='';for(const s of RP.idx?.stages||[]){if(s.seq<=seq)l=s.label}return l}
function rpStats(){const i=Math.min(Math.floor(RP.pos),RP.ev.length),e=RP.ev[Math.max(0,i-1)];if(!RP.idx)return;
  const t=e?e[1]:0,mm=String(Math.floor(t/60000)).padStart(2,'0'),ss=String(Math.floor(t/1000)%60).padStart(2,'0');
  $('rstats').textContent=`event ${fmt(i)}/${fmt(RP.ev.length)} · router time ${mm}:${ss} · ${rpStage(e?e[0]:0)||'–'} · ${e?(RP.idx.kinds[e[2]]||'')+' '+(RP.idx.nets[e[3]]||''):''} · on board: ${fmt(RP.segs.size)} segments, ${fmt(RP.vias.size)} vias`;
  $('rscrub').value=i; $('rlabel').innerHTML=`${esc(RP.idx.label)} · ${RP.layer==='all'?'all layers (top view)':esc(RP.layer)+(RP.layer==='B.Cu'?' (bottom view)':'')}`;
}
function rpDraw(){const c=$('rcv'),p=$('rpane'),r=p.getBoundingClientRect(),dpr=window.devicePixelRatio||1;c.width=Math.round(r.width*dpr);c.height=Math.round(r.height*dpr);
  const x=c.getContext('2d');rpPaint(x,c.width,c.height,dpr*RP.s,dpr*RP.tx,dpr*RP.ty,RP.pos);rpStats()}
function rpFit(){const r=$('rpane').getBoundingClientRect(),W=RP.bg?RP.bg.naturalWidth:1040,H=RP.bg?RP.bg.naturalHeight:740;RP.s=Math.min(r.width/W,r.height/H)*0.97;RP.tx=(r.width-W*RP.s)/2;RP.ty=(r.height-H*RP.s)/2;RP.fitted=true;rpDraw()}
function rpTimeToIdx(tms){let lo=0,hi=RP.ev.length;while(lo<hi){const m=(lo+hi)>>1;if((RP.ev[m]?RP.ev[m][1]:0)<=tms)lo=m+1;else hi=m}return lo}
let rpRaf=null,rpLast=0,rpRT=0;
function rpLoop(ts){if(!RP.playing){rpRaf=null;return}const dt=rpLast?(ts-rpLast)/1000:0;rpLast=ts;const n=RP.ev.length;
  if(RP.clock==='even') RP.pos=Math.min(n,RP.pos+RP.speed*dt); else {rpRT+=dt*1000*RP.speed;RP.pos=rpTimeToIdx(rpRT)}
  if(RP.pos>=n&&!(RP.follow&&RP.idx?.live)){RP.playing=false;$('rplay').textContent='▶ Play'}
  rpDraw();rpRaf=requestAnimationFrame(rpLoop)}
function rpPlay(on){RP.playing=on;$('rplay').textContent=on?'❚❚ Pause':'▶ Play';if(on){if(RP.pos>=RP.ev.length)RP.pos=0;const e=RP.ev[Math.max(0,Math.floor(RP.pos)-1)];rpRT=e?e[1]:0;rpLast=0;if(!rpRaf)rpRaf=requestAnimationFrame(rpLoop)}}
function rpSpeeds(){const S=SPEEDS[RP.clock];if(!S.some(s=>s[0]===RP.speed))RP.speed=RP.clock==='even'?40:20;$('rspeed').innerHTML=S.map(([v,l])=>`<option value="${v}"${v===RP.speed?' selected':''}>${l}</option>`).join('')}
async function rpExport(){
  if(!RP.ev.length)return; const st=$('rexstat'), dur=+$('rexdur').value, Wd=+$('rexres').value, fps=30, N=dur*fps;
  const bgW=RP.bg?RP.bg.naturalWidth:1040,bgH=RP.bg?RP.bg.naturalHeight:740, H=Math.round(Wd*bgH/bgW/2)*2+60, W=Wd;
  const cv=document.createElement('canvas');cv.width=W;cv.height=H;const x=cv.getContext('2d');
  const s=Math.min(W/bgW,(H-60)/bgH),tx=(W-bgW*s)/2,ty=(H-60-bgH*s)/2, keep={pos:RP.pos};
  const frame=i=>{const pos=RP.clock==='real'?rpTimeToIdx((i/(N-1))*RP.idx.t_end):Math.round(i/(N-1)*RP.ev.length);
    rpPaint(x,W,H,s,tx,ty,pos);x.setTransform(1,0,0,1,0,0);x.fillStyle='#0e1311';x.fillRect(0,H-60,W,60);x.fillStyle='#c9d2cd';x.font=`${Math.round(W/64)}px IBM Plex Mono, monospace`;
    const e=RP.ev[Math.max(0,pos-1)];x.fillText(`${RP.idx.label} · ${RP.layer==='all'?'all layers':RP.layer} · event ${pos}/${RP.ev.length} · ${rpStage(e?e[0]:0)}`,16,H-24);};
  rpReset();
  const name=`${(C.title||'layout').replace(/\W+/g,'_')}_${RP.idx.id}_${RP.layer.replace('.','')}.mp4`;
  let blob=null;
  try{
    if(window.VideoEncoder&&window.Mp4Muxer){
      const cfg={codec:'avc1.640028',width:W,height:H,bitrate:W>=1920?8e6:5e6,framerate:fps};
      const sup=await VideoEncoder.isConfigSupported(cfg); if(!sup.supported) throw new Error('codec');
      const mux=new Mp4Muxer.Muxer({target:new Mp4Muxer.ArrayBufferTarget(),video:{codec:'avc',width:W,height:H},fastStart:'in-memory'});
      const enc=new VideoEncoder({output:(c,m)=>mux.addVideoChunk(c,m),error:e=>{throw e}}); enc.configure(cfg);
      for(let i=0;i<N;i++){frame(i);const vf=new VideoFrame(cv,{timestamp:Math.round(i*1e6/fps),duration:Math.round(1e6/fps)});enc.encode(vf,{keyFrame:i%(fps*2)===0});vf.close();
        if(i%15===0){st.textContent=`Encoding ${Math.round(i/N*100)}%`;await new Promise(r=>setTimeout(r,0))}
        while(enc.encodeQueueSize>8) await new Promise(r=>setTimeout(r,5));}
      await enc.flush();mux.finalize();blob=new Blob([mux.target.buffer],{type:'video/mp4'});
    } else throw new Error('nowebcodecs');
  }catch(err){
    // fallback: real-time capture (WebM unless the browser records MP4 natively)
    const mt=['video/mp4;codecs=avc1','video/mp4','video/webm;codecs=vp9','video/webm'].find(m=>window.MediaRecorder&&MediaRecorder.isTypeSupported(m));
    if(!mt){st.textContent='This browser cannot encode video. Ask Claude for a server-side MP4.';return}
    const rec=new MediaRecorder(cv.captureStream(fps),{mimeType:mt,videoBitsPerSecond:6e6});const parts=[];rec.ondataavailable=e=>parts.push(e.data);
    const done=new Promise(r=>rec.onstop=r);rec.start();
    for(let i=0;i<N;i++){frame(i);st.textContent=`Recording ${Math.round(i/N*100)}% (real time)`;await new Promise(r=>setTimeout(r,1000/fps))}
    rec.stop();await done;blob=new Blob(parts,{type:mt.split(';')[0]});
    if(!mt.startsWith('video/mp4')) st.textContent='This browser records WebM only; saving .webm.';
  }
  RP.applied=0;rpReset();RP.pos=keep.pos;rpDraw();
  const ext=blob.type.includes('mp4')?'mp4':'webm', fn=name.replace(/\.mp4$/,'.'+ext);
  const dl=window.claude?await window.claude.use('downloads'):null;
  if(!dl){st.textContent='Video ready, but saving is not available in this view. Ask Claude for a server-side export.';return}
  try{await dl.save({filename:fn,data:blob});st.textContent=`Saved ${fn} (${(blob.size/1048576).toFixed(1)} MB)`}
  catch(e){st.textContent=e&&e.code==='declined'?'Save declined.':`Save failed: ${e&&e.code||e}`}
}
function rpInit(){
  $('rpass').onchange=e=>{RP.id=e.target.value;rpLoadPass(true)};
  $('rplay').onclick=()=>rpPlay(!RP.playing);
  document.querySelectorAll('#rclock button').forEach(b=>b.onclick=()=>{RP.clock=b.dataset.c;document.querySelectorAll('#rclock button').forEach(x=>x.setAttribute('aria-pressed',x===b));rpSpeeds();const e=RP.ev[Math.max(0,Math.floor(RP.pos)-1)];rpRT=e?e[1]:0});
  $('rspeed').onchange=e=>{RP.speed=+e.target.value};
  $('rfollow').onclick=()=>{RP.follow=!RP.follow;$('rfollow').setAttribute('aria-pressed',String(RP.follow));if(RP.follow){RP.pos=RP.ev.length;rpDraw()}};
  $('rfit').onclick=rpFit;
  $('rscrub').oninput=e=>{RP.pos=+e.target.value;RP.follow=false;$('rfollow').setAttribute('aria-pressed','false');const ev=RP.ev[Math.max(0,RP.pos-1)];rpRT=ev?ev[1]:0;rpDraw()};
  $('rexport').onclick=()=>{rpPlay(false);rpExport()};
  const p=$('rpane');let drag=null;
  p.onpointerdown=e=>{drag={x:e.clientX,y:e.clientY,tx:RP.tx,ty:RP.ty};p.setPointerCapture(e.pointerId);p.classList.add('drag')};
  p.onpointermove=e=>{if(drag){RP.tx=drag.tx+e.clientX-drag.x;RP.ty=drag.ty+e.clientY-drag.y;RP.fitted=false;rpDraw()}};
  p.onpointerup=()=>{drag=null;p.classList.remove('drag')};
  p.addEventListener('wheel',e=>{e.preventDefault();const r=p.getBoundingClientRect(),mx=e.clientX-r.left,my=e.clientY-r.top,f=Math.exp(-e.deltaY*0.0015),ns=Math.min(12,Math.max(0.1,RP.s*f));const k=ns/RP.s;RP.tx=mx-(mx-RP.tx)*k;RP.ty=my-(my-RP.ty)*k;RP.s=ns;RP.fitted=false;rpDraw()},{passive:false});
  new ResizeObserver(()=>{RP.fitted?rpFit():rpDraw()}).observe($('rview'));
  rpSpeeds(); rpLoadReg();
}

/* ---------- boot ---------- */
index(); wsInit(); renderAll(); rpInit();
poll(); setInterval(poll,POLL_MS); setInterval(tick,1000);
