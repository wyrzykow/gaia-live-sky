"use strict";
const $ = id => document.getElementById(id);
const number = new Intl.NumberFormat("en-GB");
const sky = $("sky"), skyContext = sky.getContext("2d");
const gaiaLogo = $("gaia-logo");
gaiaLogo.addEventListener("load",()=>paintSky());
const raster = document.createElement("canvas"); raster.width = 1400; raster.height = 700;
const rasterContext = raster.getContext("2d");
let lookup = null, state = null, mapVersion = -1, clockOffset = 0, loadingMap = false;
let currentScope = "release", lastReceived = 0;
let settingsHydrated = false,applyingBuild = false,pendingBuild = null;
let recordedView = false;
const OPENING_TIME_MS=Date.parse("2026-12-02T12:00:00+01:00");
let showCountdown=true,lastCountdown=null;
try{showCountdown=localStorage.getItem("gaia-opening-countdown")!=="off";}catch{}
$("show-countdown").checked=showCountdown;
function openingSeconds(now, enabled=showCountdown){
  return enabled && now<OPENING_TIME_MS?Math.ceil((OPENING_TIME_MS-now)/1000):null;
}
$("show-countdown").addEventListener("change",()=>{
  showCountdown=$("show-countdown").checked;
  try{localStorage.setItem("gaia-opening-countdown",showCountdown?"on":"off");}catch{}
});
const chartData = {queries: [], rows: []}, chartScale = {queries: 1, rows: 1};
const monitorHistory = new Map();
let statsGeneration = null, statsRequestEpoch = 0, flushingStats = false;

function clearStatistics(generation) {
  statsGeneration=generation;
  monitorHistory.clear();
  chartScale.queries=chartScale.rows=1;
  if(state)state.monitor={available:false,rows:[],message:"Statistics cache cleared · fetching fresh measurements…",empty_message:"Fetching fresh statistics…"};
  prepareCharts({rows:[]});
}

function monitorKey(app=state) {
  if(currentScope==="build")return "build:"+(app?.cache_id || "ready");
  if(currentScope==="compare")return "archive:compare";
  if(currentScope==="dr3")return "release:gaiadr3";
  return currentScope==="archive"?"archive:all":"release:gaiadr4";
}
function retainedMeasurement(monitor, message) {
  return {...monitor,stale:true,delayed:true,
    chart_now_ms:monitor.rows.at(-1)?.end_ms || monitor.chart_now_ms,
    message:message+" · showing the last valid measurement"};
}
function acceptMonitor(app) {
  const generation=app.stats_generation ?? 0;
  if(statsGeneration!==null && generation!==statsGeneration)clearStatistics(generation);
  statsGeneration=generation;
  if(currentScope==="compare" && app.monitor.available && !Array.isArray(app.monitor.comparison_rows)){
    app.monitor={available:false,rows:[],message:"Restart the local server to enable the DR4 comparison",empty_message:"Restart server for the comparison view"};
  }
  const key=monitorKey(app), previous=monitorHistory.get(key);
  if(app.monitor.available)monitorHistory.set(key,app.monitor);
  else if(!app.monitor.available && previous)app.monitor=retainedMeasurement(previous,app.monitor.message);
}

class CompletionEstimate {
  constructor(){this.reset();}
  reset(){this.key=null;this.samples=[];}
  update(app, now){
    const fraction=app.completed_fraction;
    if(app.phase!=="running" || !Number.isFinite(fraction) || fraction>=1){this.reset();return null;}
    const key=JSON.stringify([app.cache_id,app.config.profile,app.config.magnitude,app.config.order,app.config.hps_per_query]);
    const previous=this.samples.at(-1);
    if(this.key!==key || (previous && (fraction<previous.fraction || now-previous.time>10000 || now<previous.time))){
      this.reset();this.key=key;
    }
    this.samples.push({time:now,fraction});
    while(this.samples.length>2 && this.samples[1].time<=now-60000)this.samples.shift();
    const first=this.samples[0],elapsed=(now-first.time)/1000,covered=fraction-first.fraction;
    if(elapsed<5 || covered<=0)return null;
    return Math.max(0,elapsed*(1-fraction)/covered);
  }
  label(app, now=performance.now()){
    const seconds=this.update(app,now);
    if(app.phase!=="running")return "";
    if(seconds===null)return " · estimating time left…";
    const minutes=Math.ceil(seconds/60);
    let duration;
    if(seconds<60)duration=Math.max(1,Math.round(seconds))+" s";
    else if(minutes<60)duration=minutes+" min";
    else if(minutes<1440)duration=Math.floor(minutes/60)+" h "+(minutes%60)+" min";
    else duration=Math.floor(minutes/1440)+" d "+Math.floor(minutes%1440/60)+" h";
    return " · ≈ "+duration+" left";
  }
}
const completionEstimate = new CompletionEstimate();

function sizeCanvas(canvas) {
  const dpr = Math.min(devicePixelRatio || 1, 2), box = canvas.getBoundingClientRect();
  const w = Math.max(1, Math.round(box.width * dpr)), h = Math.max(1, Math.round(box.height * dpr));
  if (canvas.width !== w || canvas.height !== h) {canvas.width = w; canvas.height = h;}
  const ctx = canvas.getContext("2d"); ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return {ctx, width: box.width, height: box.height};
}
function project(lon, lat, width, height) {
  let lambda = -lon * Math.PI / 180;
  lambda = ((lambda + Math.PI) % (2 * Math.PI) + 2 * Math.PI) % (2 * Math.PI) - Math.PI;
  const phi = lat * Math.PI / 180; let theta = phi;
  if (Math.abs(lat) >= 89.99) theta = Math.sign(lat) * Math.PI / 2;
  else for (let i = 0; i < 12; i++) theta -= (2 * theta + Math.sin(2 * theta) - Math.PI * Math.sin(phi)) / (2 + 2 * Math.cos(2 * theta));
  return [width / 2 + width / 2 * lambda / Math.PI * Math.cos(theta), height / 2 - height / 2 * Math.sin(theta)];
}
function paintSky() {
  const {ctx, width, height} = sizeCanvas(sky);
  ctx.fillStyle = "#080b12"; ctx.fillRect(0, 0, width, height);
  const h = Math.min(height - 8, width / 2), w = h * 2, x0 = (width - w) / 2, y0 = (height - h) / 2;
  ctx.save(); ctx.translate(x0, y0);
  ctx.fillStyle = "#020407"; ctx.beginPath(); ctx.ellipse(w / 2, h / 2, w / 2, h / 2, 0, 0, 2 * Math.PI); ctx.fill();
  ctx.drawImage(raster, 0, 0, w, h);
  ctx.strokeStyle = "rgba(135,158,193,.12)"; ctx.lineWidth = .65;
  for (const b of [-60, -30, 0, 30, 60]) {
    ctx.beginPath(); for (let l = -179.9; l <= 179.9; l += 2) {const [x,y] = project(l,b,w,h); if(l === -179.9)ctx.moveTo(x,y);else ctx.lineTo(x,y);} ctx.stroke();
  }
  for (const l of [-120, -60, 0, 60, 120]) {
    ctx.beginPath(); for (let b = -89; b <= 89; b += 2) {const [x,y] = project(l,b,w,h); if(b === -89)ctx.moveTo(x,y);else ctx.lineTo(x,y);} ctx.stroke();
  }
  ctx.strokeStyle = "#253044"; ctx.beginPath(); ctx.ellipse(w/2,h/2,w/2,h/2,0,0,Math.PI*2);ctx.stroke();
  ctx.restore();
  ctx.save();
  if(gaiaLogo.complete && gaiaLogo.naturalWidth){
    const padding=width<600?6:12;
    let logoSize=Math.min(280,width*.16,height*.48);
    while(logoSize>24){
      let fits=true;
      for(let angle=0;angle<Math.PI*2;angle+=Math.PI/32){
        const radius=logoSize/2+6;
        const x=padding+logoSize/2+radius*Math.cos(angle);
        const y=padding+logoSize/2+radius*Math.sin(angle);
        if(((x-width/2)/(w/2))**2+((y-height/2)/(h/2))**2<1){fits=false;break;}
      }
      if(fits)break;
      logoSize*=.95;
    }
    ctx.drawImage(gaiaLogo,padding,padding,logoSize,logoSize);
  }
  const credit="Credit: ESA/Gaia/DPAC/Lukasz Wyrzykowski (Warsaw).";
  const creditLines=width<520?["Credit: ESA/Gaia/DPAC/","Lukasz Wyrzykowski (Warsaw)."]:[credit];
  ctx.font=(width<520?11:14)+"px -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif";
  ctx.textAlign="left";ctx.textBaseline="bottom";ctx.lineWidth=3;
  ctx.strokeStyle="#080b12";ctx.fillStyle="#a9b7ca";
  creditLines.forEach((line,i)=>{
    const y=height-10-(creditLines.length-1-i)*15;
    ctx.strokeText(line,12,y);ctx.fillText(line,12,y);
  });
  ctx.restore();
}
async function updateMap(version) {
  if (loadingMap || !lookup || version === mapVersion) return;
  loadingMap = true;
  try {
    const response = await fetch("/api/map-colors"); if(!response.ok) throw Error("Map fetch failed");
    const colors = new Uint8Array(await response.arrayBuffer());
    const image = rasterContext.createImageData(raster.width, raster.height), data = image.data;
    for (let i=0; i<lookup.length; i++) {
      const p = lookup[i]; if (p === 0xffffffff) continue;
      const src = p * 4, dst = i * 4;
      data[dst] = colors[src]; data[dst+1] = colors[src+1]; data[dst+2] = colors[src+2]; data[dst+3] = colors[src+3];
    }
    rasterContext.putImageData(image, 0, 0); mapVersion = version; paintSky();
  } finally {loadingMap = false;}
}
function movingAverage(values, n=10) {
  return values.map((row,i) => {
    if(i<n-1) return {t:row.t,v:null};
    let total=0;for(let j=i-n+1;j<=i;j++){if(values[j].v===null)return {t:row.t,v:null};total+=values[j].v;}
    return {t:row.t,v:total/n};
  });
}
function prepareCharts(monitor) {
  chartData.queries = monitor.rows.map(r=>({t:r.end_ms,v:r.count/.5}));
  chartData.rows = monitor.rows.map(r=>({t:r.end_ms,v:r.count>0 && r.queries_with_rows===0 ? null : r.rows_returned/.5}));
  const dr4=monitor.compare?(monitor.comparison_rows || []):[];
  chartData.queriesDR4=dr4.map(r=>({t:r.end_ms,v:r.count/.5}));
  chartData.rowsDR4=dr4.map(r=>({t:r.end_ms,v:r.count>0 && r.queries_with_rows===0?null:r.rows_returned/.5}));
  for(const id of ["queries","rows"]) {
    const max = Math.max(1,...chartData[id].map(r=>r.v || 0));
    chartScale[id] = Math.max(max*1.15,chartScale[id]*.99,1);
    chartData[id+"Average"] = movingAverage(chartData[id]);
    chartData[id+"DR4Average"] = movingAverage(chartData[id+"DR4"]);
  }
}
function timeLabel(ms) {return new Date(ms+3600000).toISOString().slice(11,19);}
function compact(x) {if(x>=1e6)return (x/1e6).toFixed(x>=1e7?0:1)+"M";if(x>=1e3)return (x/1e3).toFixed(x>=1e4?0:1)+"k";return x<10?Number(x.toFixed(1)).toString():Math.round(x).toString();}
function chartView(now) {
  const monitor=state?.monitor;
  const latestBin=monitor?.rows.at(-1)?.end_ms;
  const eventBin=Number.isFinite(monitor?.latest_event_ms)?(Math.floor(monitor.latest_event_ms/500)+1)*500:latestBin;
  const reportedUntil=Math.min(latestBin ?? -Infinity,eventBin ?? -Infinity);
  return {reference:recordedView && Number.isFinite(reportedUntil)?reportedUntil:now,reportedUntil};
}
function paintChart(id, now, reportedUntil, countdown) {
  const {ctx,width,height}=sizeCanvas($(id));ctx.clearRect(0,0,width,height);
  const left=48,right=14,top=16,bottom=27,w=width-left-right,h=height-top-bottom;
  const start=now-120000,end=now+30000,max=chartScale[id];
  const countdownFont=Math.max(20,Math.min(44,w/4.5,h*.4)),countdownY=top+countdownFont+4;
  const x=t=>left+(t-start)/(end-start)*w,y=v=>top+h-v/max*h;
  ctx.font="14px -apple-system, BlinkMacSystemFont, Segoe UI, sans-serif";
  ctx.fillStyle="#77869b";ctx.strokeStyle="#e0e7ef";ctx.lineWidth=.7;
  for(let i=0;i<=3;i++){const value=max*i/3,yy=y(value);ctx.beginPath();ctx.moveTo(left,yy);ctx.lineTo(width-right,yy);ctx.stroke();ctx.textAlign="right";ctx.fillText(compact(value),left-9,yy+4);}
  const tickInterval=[30000,60000,120000,300000].find(interval=>interval/(end-start)*w>=78)||300000;
  for(let t=Math.ceil((start+6000)/tickInterval)*tickInterval;t<end-6000;t+=tickInterval){const xx=x(t);ctx.beginPath();ctx.moveTo(xx,top);ctx.lineTo(xx,top+h);ctx.stroke();ctx.textAlign="center";ctx.fillText(timeLabel(t),xx,height-7);}
  const available=state?.monitor?.available;
  if(available && !recordedView && reportedUntil<now) {
    const from=Math.max(left,x(reportedUntil)),to=Math.min(width-right,x(now));
    ctx.fillStyle="rgba(190,145,68,.08)";ctx.fillRect(from,top,Math.max(0,to-from),h);
    if(to-from>175){ctx.fillStyle="#8a775d";ctx.textAlign="center";ctx.fillText("No newer events received",(from+to)/2,top+h/2);}
  }
  if(available) {
    ctx.save();ctx.beginPath();ctx.rect(left,top,w,h);ctx.clip();
    for(const series of ["","DR4"])for(const smooth of [false,true]) {
      const values=chartData[id+series+(smooth?"Average":"")] || [], color=series?"#c86718":id==="queries"?"#286be3":"#13988a";
      ctx.strokeStyle=color;ctx.globalAlpha=smooth?1:.24;ctx.lineWidth=smooth?2.3:1;ctx.lineJoin="round";ctx.beginPath();let prev=null;
      for(const row of values){if(row.v===null || row.t>reportedUntil){prev=null;continue;}const xx=x(row.t),yy=y(row.v);if(!prev)ctx.moveTo(xx,yy);else{if(!smooth)ctx.lineTo(x(prev.t),yy);ctx.lineTo(xx,yy);}prev=row;}
      ctx.stroke();
    }
    ctx.restore();
  } else {ctx.fillStyle="#7c8ba1";ctx.textAlign="center";ctx.fillText(state?.monitor?.empty_message || "Connecting to statistics…",left+w/2,countdown===null?top+h/2:Math.min(top+h-4,Math.max(top+h/2,countdownY+24)));}
  ctx.strokeStyle="#b96727";ctx.lineWidth=1.1;ctx.setLineDash([4,4]);ctx.beginPath();ctx.moveTo(x(now),top);ctx.lineTo(x(now),top+h);ctx.stroke();ctx.setLineDash([]);
  ctx.fillStyle="#a46735";ctx.textAlign="center";ctx.fillText(recordedView?"Recorded view":"Now",x(now),11);
  if(countdown!==null){
    ctx.save();ctx.textAlign="center";
    ctx.font="600 "+countdownFont+"px ui-monospace, SFMono-Regular, Menlo, Consolas, monospace";
    ctx.strokeStyle="#f8fafc";ctx.lineWidth=4;ctx.fillStyle="#dc2626";
    ctx.strokeText(String(countdown),left+w/2,countdownY);
    ctx.fillText(String(countdown),left+w/2,countdownY);
    ctx.restore();
  }
}
function animate() {
  const now=Date.now()+clockOffset, monitor=state?.monitor;
  const view=chartView(now);
  const remaining=openingSeconds(now),expired=now>=OPENING_TIME_MS;
  const countdown=remaining===null?null:Math.min(remaining,lastCountdown??remaining);
  lastCountdown=countdown;
  if($("countdown-control").hidden!==expired)$("countdown-control").hidden=expired;
  paintChart("queries",view.reference,view.reportedUntil,countdown);paintChart("rows",view.reference,view.reportedUntil,countdown);
  const footer=(recordedView?"Recorded view · current CET ":"0.5 s display · 1 s archive checks · CET · ")+timeLabel(now);
  if($("monitor-clock").textContent!==footer)$("monitor-clock").textContent=footer;
  $("timeline").disabled=!monitor?.available;
  if(monitor){
    let message=monitor.message || "Connecting to statistics…";
    if(monitor.scope==="archive" && Number.isFinite(monitor.latest_event_ms) && !monitor.stale){
      const selection=monitor.compare?"all Gaia + final DR4":monitor.selection==="all"?"all releases":(monitor.selection || "selected release")+" only";
      const age=Math.max(0,Math.floor((now-monitor.latest_event_ms)/1000)),ageText=age<60?age+" s":Math.floor(age/60)+" min "+(age%60)+" s";
      message="ESDC Gaia · "+selection+" · latest event "+timeLabel(monitor.latest_event_ms)+" CET ("+ageText+" ago)";
      if(monitor.window_queries!==undefined)message+=" · recorded 2 min: "+monitor.window_queries+" queries"+(monitor.window_dr4_queries!==null?", "+monitor.window_dr4_queries+" DR4":"");
    }
    if(lastReceived && Date.now()-lastReceived>=15000)message="Connection interrupted · retaining recorded data; retrying";
    if($("monitor-message").textContent!==message){$("monitor-message").textContent=message;$("monitor-message").title=message;}
  }
  requestAnimationFrame(animate);
}
async function control(path, body={}) {
  const response=await fetch(path,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)});
  const result=await response.json();if(!response.ok || result.ok===false)throw Error(result.error||result.message||"Request failed");return result;
}
async function poll() {
  const started = performance.now();
  const requestedScope=currentScope;
  const requestEpoch=statsRequestEpoch;
  try {
    const response=await fetch("/api/state?scope="+encodeURIComponent(requestedScope));if(!response.ok)throw Error("Local server unavailable");
    const received=await response.json();
    if(requestedScope!==currentScope || requestEpoch!==statsRequestEpoch || flushingStats)return;
    acceptMonitor(received);
    state=received;lastReceived=Date.now();clockOffset=state.now_ms-Date.now();
    if(pendingBuild && (Object.entries(pendingBuild).every(([key,value])=>state.config[key]===value) || (state.phase==="error" && !applyingBuild)))pendingBuild=null;
    if(!settingsHydrated){for(const id of ["profile","magnitude","order","hps_per_query"])$(id).value=state.config[id]??(id==="hps_per_query"?1:"");settingsHydrated=true;}
    $("phase").textContent=state.phase.toUpperCase();
    $("release").textContent=state.requested_catalogue || state.profile?.label || $("profile").selectedOptions[0]?.textContent || "Gaia DR4";
    if(state.previous_map)$("release").textContent+=" · showing previous "+state.profile.label+" map";
    $("archive-access").textContent=state.connection?.account?(state.connection.signed_in?"Signed in: ":"ESA account: ")+state.connection.account:"Public access";
    $("source-count").textContent=number.format(state.sources);$("scan-message").textContent=state.message;
    $("source-count-label").textContent=" SOURCES ACQUIRED";
    $("progress-label").textContent=(state.previous_map?"Previous map: ":"")+(state.completed_fraction*100).toFixed(1)+"% of partitions"+completionEstimate.label(state);
    $("progress").style.width=(state.completed_fraction*100)+"%";
    updateBuildControls();
    for(const key of document.querySelectorAll('.comparison-key'))key.hidden=currentScope!=="compare";
    $("queries-title").firstChild.nodeValue="Queries ";
    $("rows-title").firstChild.nodeValue="Returned rows ";
    $("activity-label").textContent=currentScope==="build"?"MAP ACTIVITY":"ARCHIVE ACTIVITY";
    $("queries").setAttribute("aria-label","Queries per second over time");
    $("rows").setAttribute("aria-label","Returned rows per second over time");
    $("map-empty").style.display=state.sources>0?"none":"block";
    $("map-empty").firstChild.nodeValue=state.phase==="waiting"?"Waiting for the archive":"A galaxy assembled from real responses.";
    $("map-empty").querySelector("small").textContent=state.phase==="waiting"?(state.archive_retry_seconds>1?state.message:"Checking every 1 s. Building starts when the archive responds."):"Start a scan. Each validated tile adds its sources to the map.";
    const bins=state.monitor.rows,queries=bins.reduce((s,r)=>s+r.count,0),reported=bins.reduce((s,r)=>s+r.queries_with_rows,0);
    let coverage=!state.monitor.available?"Waiting for the archive":queries?"Row-count coverage: "+(reported/queries*100).toFixed(1)+"% · known rows only":"No query responses in the recorded window.";
    if(state.monitor.scope==="archive" && state.monitor.fetched_at_utc)coverage+=" · checked "+timeLabel(Date.parse(state.monitor.fetched_at_utc))+" CET";
    $("coverage").textContent=coverage;
    prepareCharts(state.monitor);await updateMap(state.map_version);
  } catch(error) {
    $("scan-message").textContent="Connection interrupted. Keep the local server running.";$("phase").textContent="DISCONNECTED";
    if(state?.monitor?.available){state.monitor=retainedMeasurement(state.monitor,"Connection interrupted; retrying");$("monitor-message").textContent=state.monitor.message;}
  }
  finally {setTimeout(poll,Math.max(0,500-(performance.now()-started)));}
}
function selectedSettings(){
  return {profile:$("profile").value,magnitude:Number($("magnitude").value),order:Number($("order").value),hps_per_query:Number($("hps_per_query").value)};
}
function updateBuildControls(){
  if(!state)return;
  const running=["running","connecting","restarting","switching","waiting"].includes(state.phase);
  const transitioning=["restarting","switching"].includes(state.phase);
  const busy=applyingBuild || pendingBuild!==null || transitioning;
  const changed=Object.entries(selectedSettings()).some(([key,value])=>(state.config[key]??(key==="hps_per_query"?1:undefined))!==value);
  $("start").disabled=busy || (running && !changed) || (state.phase==="complete" && !changed);
  $("start").textContent="Build";
  $("pause").disabled=!running && !busy;
  $("restart").disabled=busy;
  $("restart").textContent=state.phase==="restarting"?"Restarting…":"Restart map";
  for(const id of ["profile","magnitude","order","hps_per_query"])$(id).disabled=busy;
}
async function beginScan(restart=false){
  if(!state || applyingBuild || pendingBuild)return;
  const settings=selectedSettings();
  const active=["running","connecting","waiting"].includes(state.phase);
  applyingBuild=true;
  updateBuildControls();
  try{
    const result=await control(restart?"/api/restart":active?"/api/switch":"/api/start",settings);
    pendingBuild=settings;
    if(result.message)$("scan-message").textContent=result.message;
  }catch(e){$("scan-message").textContent=e.message;}
  finally{applyingBuild=false;updateBuildControls();}
}
$("start").addEventListener("click",()=>beginScan());
$("restart").addEventListener("click",()=>beginScan(true));
for(const id of ["profile","magnitude","order","hps_per_query"])$(id).addEventListener("input",updateBuildControls);
$("pause").addEventListener("click",async()=>{try{const r=await control("/api/pause");pendingBuild=null;updateBuildControls();$("scan-message").textContent=r.message;}catch(e){$("scan-message").textContent=e.message;}});
$("scope").addEventListener("change",()=>{
  currentScope=$("scope").value;
  chartScale.queries=chartScale.rows=1;
  if(state){const cached=monitorHistory.get(monitorKey());state.monitor=cached?retainedMeasurement(cached,"Updating selected statistics"):{available:false,rows:[],empty_message:"Checking the selected statistics…"};prepareCharts(state.monitor);}
});
const liveDisplay = $("live-display");
$("flush-stats").addEventListener("click",async()=>{
  if(flushingStats)return;
  flushingStats=true;statsRequestEpoch++;
  $("flush-stats").disabled=true;$("flush-stats").textContent="Flushing…";
  try {
    const result=await control("/api/stats/flush");
    statsRequestEpoch++;
    clearStatistics(result.stats_generation);
    $("flush-stats").textContent="Cache cleared";
    $("flush-stats").title=result.message;
  } catch(error) {
    $("flush-stats").textContent="Flush failed · retry";
    $("flush-stats").title=error.message;
  } finally {
    flushingStats=false;$("flush-stats").disabled=false;
    setTimeout(()=>{if(!flushingStats)$("flush-stats").textContent="Flush stats cache";},2000);
  }
});
$("timeline").addEventListener("click",()=>{
  recordedView=!recordedView;
  $("timeline").textContent=recordedView?"Return to live clock":"Inspect latest logs";
  $("timeline").setAttribute("aria-pressed",String(recordedView));
  $("timeline").title=recordedView?"Resume the continuously scrolling current-time axis":"Inspect the interval around the latest recorded events";
});
let fullscreenReturnScroll = 0;
function activeFullscreen() {return document.fullscreenElement || document.webkitFullscreenElement;}
function syncFullscreen() {
  const active=activeFullscreen()===liveDisplay, wasActive=liveDisplay.classList.contains("is-fullscreen");
  liveDisplay.classList.toggle("is-fullscreen",active);
  $("fullscreen").textContent=active?"Exit full screen":"Full screen";
  $("fullscreen").setAttribute("aria-pressed",String(active));
  $("fullscreen").title=active?"Exit full screen (Esc)":"Show controls, map and histograms full screen; press Esc to exit";
  if(wasActive && !active)requestAnimationFrame(()=>window.scrollTo(0,fullscreenReturnScroll));
  requestAnimationFrame(paintSky);
}
$("fullscreen").addEventListener("click",async()=>{
  $("fullscreen-status").textContent="";
  try {
    if(activeFullscreen()) {
      if(document.exitFullscreen)await document.exitFullscreen();
      else if(document.webkitExitFullscreen)await document.webkitExitFullscreen();
    } else {
      fullscreenReturnScroll=window.scrollY;
      if(liveDisplay.requestFullscreen)await liveDisplay.requestFullscreen({navigationUI:"hide"});
      else if(liveDisplay.webkitRequestFullscreen)await liveDisplay.webkitRequestFullscreen();
      else throw Error("Full screen is unavailable");
    }
    syncFullscreen();
  } catch(error) {
    $("fullscreen-status").textContent="Full screen could not open. Try your browser’s Full Screen command.";
  }
});
document.addEventListener("fullscreenchange",syncFullscreen);
document.addEventListener("webkitfullscreenchange",syncFullscreen);
$("export").addEventListener("click",()=>{const link=document.createElement("a");link.download="gaia-live-galaxy-"+new Date().toISOString().slice(0,10)+".png";link.href=sky.toDataURL("image/png");link.click();});
new ResizeObserver(paintSky).observe(sky);
(async()=>{try{const response=await fetch("/api/map-lookup");lookup=new Uint32Array(await response.arrayBuffer());paintSky();}catch(e){$("scan-message").textContent="Could not load the sky projection.";}poll();animate();})();
