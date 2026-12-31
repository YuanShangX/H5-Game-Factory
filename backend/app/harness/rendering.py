"""Browser-side observation of actual WebGL draw calls and live frame intervals.

Only the isolated test page receives these observers. They do not modify game time,
inputs or rendering parameters. No instrumentation is written to a build.
"""

from math import ceil

from playwright.async_api import Page

OBSERVE_GL = """(()=>{
 const stats={draws:0,depth_draws:0,triangles:0,first_draw_ms:null,renderer:'',lost:false};
 Object.defineProperty(window,'__factoryRenderSample',{get:()=>({...stats})});
 if(!window.WebGL2RenderingContext)return;
 const proto=WebGL2RenderingContext.prototype;
 const enabled=new WeakMap();
 for (const key of ['enable','disable']){
   const original=proto[key];proto[key]=function(cap){
     if(cap===this.DEPTH_TEST)enabled.set(this,key==='enable');
     return original.call(this,cap);
   };
 }
 for(const name of ['drawArrays','drawElements','drawArraysInstanced','drawElementsInstanced']){
   const original=proto[name];
   proto[name]=function(...args){
    const result=original.apply(this,args);
    if(this.canvas?.id!=='game')return result;
    if(stats.first_draw_ms===null){
       stats.first_draw_ms=Math.ceil(performance.now());
       const debug=this.getExtension('WEBGL_debug_renderer_info');
       stats.renderer=String(this.getParameter(debug?debug.UNMASKED_RENDERER_WEBGL:this.RENDERER)).slice(0,200);
       this.canvas.addEventListener('webglcontextlost',()=>{stats.lost=true});
    }
    stats.draws++;
    if(enabled.get(this))stats.depth_draws++;
    if(args[0]===this.TRIANGLES){
       const count=name.startsWith('drawArrays')?args[2]:args[1];
       stats.triangles+=Math.floor(count/3)*(name.endsWith('Instanced')?args.at(-1):1);
    }
    return result;
   };
 }
})()"""


async def observe_draws(page: Page):
    await page.add_init_script(script=OBSERVE_GL)


async def read_draws(page: Page) -> dict:
    return await page.evaluate("()=>window.__factoryRenderSample||{}")


async def start_frames(page: Page):
    return await page.evaluate_handle("""()=>{
       const state={running:true,prev:null,values:[]};
       function tick(t){
        if(!state.running ||state.values.length>=16000)return;
        if(state.prev!==null)state.values.push(t-state.prev);
        state.prev=t;requestAnimationFrame(tick);
       }
       requestAnimationFrame(tick);return state;
    }""")


async def stop_frames(handle) -> dict:
    try:
        intervals = sorted(await handle.evaluate("(s)=>{s.running=false;return s.values}"))
    finally:
        await handle.dispose()
    return {
        "active_samples": len(intervals),
        "active_p95_ms": round(intervals[ceil(len(intervals) * 0.95) - 1], 2)
        if intervals
        else None,
    }
