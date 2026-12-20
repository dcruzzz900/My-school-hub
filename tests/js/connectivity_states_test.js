const fs=require('fs');const O=require(process.cwd()+'/static/js/offline/offline-core.js');
const S=(typeof O.createCore==='function'?O:globalThis.SHOffline);
(async()=>{let mode='ok';const env={store:S.memoryStore(),AbortController,navigator:{onLine:true},fetch:(u,o)=>{if(mode==='hang')return new Promise((_,j)=>o.signal.addEventListener('abort',()=>j(new Error('a'))));if(mode==='down')return Promise.reject(1);return Promise.resolve(new Response(JSON.stringify({ok:true,database:mode==='db'?'error':'ok'}),{status:mode==='502'?502:200}))}};
env.crypto=S.makeCrypto(null,env.store);const c=S.createCore(env);
for(const m of ['ok','db','502','down','hang','hang','hang','hang','ok']){mode=m;await c.checkConnection();const s=c.state();console.log(m,s.quality,s.online,s.network)}})();
