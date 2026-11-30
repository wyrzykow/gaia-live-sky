const fs=require('fs'),vm=require('vm'),assert=require('assert/strict');
for(const file of [require('path').join(__dirname,'../src/gaia_live_sky/static/app.js')]){
 const source=fs.readFileSync(file,'utf8');
 const code=source.slice(source.indexOf('class CompletionEstimate'),source.indexOf('const completionEstimate ='));
 const Estimate=vm.runInNewContext(code+';CompletionEstimate');
 const estimate=new Estimate();
 const app={phase:'running',completed_fraction:.2,cache_id:'one',config:{profile:'public',magnitude:13,order:4}};
 assert.equal(estimate.update(app,0),null);
 assert.equal(estimate.update({...app,completed_fraction:.21},4000),null);
 assert.ok(Math.abs(estimate.update({...app,completed_fraction:.3},5000)-35)<1e-8);
 assert.match(estimate.label({...app,completed_fraction:.3},5000),/35 s left/);
 assert.equal(estimate.label({...app,phase:'paused'},6000),'');
 assert.equal(estimate.update({...app,completed_fraction:.3},100000),null);
 assert.ok(Math.abs(estimate.update({...app,completed_fraction:.4},105000)-30)<1e-8);
 assert.equal(estimate.update({...app,completed_fraction:.1},105500),null);
 assert.equal(estimate.update({...app,cache_id:'two',completed_fraction:.9},106000),null);
 assert.equal(estimate.label({...app,phase:'complete',completed_fraction:1},107000),'');
 const split=new Estimate();
 split.update(app,0);
 const delta=1/(12*4**5);
 assert.ok(Math.abs(split.update({...app,completed_fraction:.2+delta},5000)-(1-.2-delta)*5/delta)<1e-5);
 for(let i=0;i<140;i++)split.update({...app,completed_fraction:.2+i*.001},i*1000+6000);
 assert.ok(split.samples.length<=62);
 console.log(file+': ETA checks passed (warmup, resume, restart, release isolation, split tiles, rolling window).');
}
