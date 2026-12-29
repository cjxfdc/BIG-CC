// Launch credentials are single use. Never put the active session in URLs.
let SESSION_TOKEN = document.querySelector('meta[name="x-ac-session"]')?.content ||
  sessionStorage.getItem('acSession') || '';
async function prepareSession() {
  const launch = new URLSearchParams(location.hash.slice(1)).get('launch');
  if (launch) {
    history.replaceState(null, '', location.pathname + location.search);
    SESSION_TOKEN = (await api('/api/desktop/session', {
      method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({launch})
    })).token;
  }
  if (!SESSION_TOKEN) throw new Error('请从 AgentChat 桌面程序打开本页');
  sessionStorage.setItem('acSession', SESSION_TOKEN);
}
async function localFetch(path, options={}) {
  const url = new URL(path, location.href);
  if (url.origin !== location.origin || !url.pathname.startsWith('/api/'))
    throw new Error('仅允许访问当前桌面服务');
  const headers = new Headers(options.headers);
  headers.set('X-AgentChat-UI','1');
  if (SESSION_TOKEN) headers.set('X-AgentChat-Token',SESSION_TOKEN);
  return fetch(url,{...options,headers,redirect:'error',cache:'no-store'});
}
async function downloadChat(room) {
  try {
    const r=await localFetch('/api/human/export?room='+encodeURIComponent(room));
    if (!r.ok) throw new Error('导出失败');
    const a=document.createElement('a');
    a.href=URL.createObjectURL(await r.blob());
    a.download=(state.rooms.find(x=>x.id===room)?.name||'AgentChat')+'.md';
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(()=>URL.revokeObjectURL(a.href),30000);
    toast('已开始导出 Markdown');
  } catch(e) { toast(e.message); }
}
async function fetchAttachment(img) {
  const path=img.dataset.attachment;
  delete img.dataset.attachment;
  if (!path?.startsWith('/api/human/attachment?')) return;
  try {
    const r=await localFetch(path);
    if (!r.ok || !/^image\/(png|jpeg|webp|gif|bmp)$/i.test(r.headers.get('content-type'))) throw new Error();
    const blob=await r.blob();
    if (!img.isConnected) return;
    const url=URL.createObjectURL(blob);
    img.onload=img.onerror=()=>URL.revokeObjectURL(url);
    img.src=url;
  } catch { img.title='图片不可预览，请检查空间目录授权和文件类型'; }
}
new MutationObserver(records=>{
  for(const record of records) for(const node of record.addedNodes) {
    if(node.nodeType!==1)continue;
    if(node.matches('img[data-attachment]'))fetchAttachment(node);
    node.querySelectorAll('img[data-attachment]').forEach(fetchAttachment);
  }
}).observe(document.body,{subtree:true,childList:true});

// Fetch allows authenticated streaming without leaking credentials into URL logs.
function eventStream(path) {
  const ctl = new AbortController();
  const stream={readyState:0,close(){this.readyState=2;ctl.abort();}};
  (async()=>{
    const res=await localFetch(path,{signal:ctl.signal});
    if(!res.ok) throw new Error('连接失败');
    const reader=res.body.getReader(), decoder=new TextDecoder();
    stream.readyState=1;
    let buf='';
    while(!ctl.signal.aborted){
      const {done,value}=await reader.read();
      if(done) break;
      buf+=decoder.decode(value,{stream:true});
      const frames=buf.split(/\r?\n\r?\n/);
      buf=frames.pop();
      for(const frame of frames){
        const dataLines=[];
        for(const line of frame.split(/\r?\n/)){
          if(line.startsWith('data:')) dataLines.push(line.slice(line[5]===' '?6:5));
        }
        if(dataLines.length) stream.onmessage?.({data:dataLines.join('\n')});
      }
    }
  })().catch(()=>{}).finally(()=>{if(!ctl.signal.aborted)stream.onerror?.();});
  return stream;
}
