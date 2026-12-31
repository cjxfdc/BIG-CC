/* Only explicitly saved notes are shared. Desktop quick templates remain local. */
window.wtDesktop = (() => {
  const bound = new Map();
  // An old send failure must never attach its files, reply or handoff token
  // to a draft typed while the POST was outstanding. Keep each alternative in
  // memory in its own room and restore the original request ID with the draft.
  const saved = new Map();
  function keep(rid, draft, pending, version, failed = true) {
    let queue = saved.get(rid);
    if (!queue) saved.set(rid, queue = []);
    queue.push({draft, pending, version, failed});
    if (pending) delete pendingSendByRoom[rid];
    if (version && bound.get(rid) === version) bound.delete(rid);
    update();
  }
  $('#wtSavedSend').addEventListener('click', () => {
    const rid = currentRoom, queue = saved.get(rid);
    if (!roomReady(rid) || !queue?.length || isSending) return;
    _saveCurrentRoomDraft(rid);
    const d = roomDraftByRoom[rid], alt = queue.shift();
    const pending = pendingSendByRoom[rid], version = bound.get(rid);
    const selected = evidenceByRoom.get(rid), options = taskOptions.get(rid);
    if (d.rawText || d.attachments?.length || d.replySnap || version || selected || options)
      queue.push({draft:{...d,selected,options}, pending, version, failed:!!pending});
    if (alt.draft.selected) evidenceByRoom.set(rid,alt.draft.selected);
    else evidenceByRoom.delete(rid);
    if (alt.draft.options) taskOptions.set(rid,alt.draft.options);
    else taskOptions.delete(rid);
    updateFollow();
    if (!queue.length) saved.delete(rid);
    if (alt.pending) pendingSendByRoom[rid] = alt.pending;
    else delete pendingSendByRoom[rid];
    if (alt.version) bound.set(rid, alt.version);
    else bound.delete(rid);
    roomDraftByRoom[rid] = alt.draft;
    _applyRoomDraft(rid);
    update();
    $('#input').focus();
  });
  const spaces = ()=>(state?.rooms||[]).filter(x=>!x.archived);
  const count = ()=>spaces().reduce((n,s)=>n+(s.statusInfo?.newResults||0),0);
  const roomReady = rid=>!!rid && currentRoom===rid && state?.room?.id===rid && !roomOf()?.archived;
  const kit=AgentChatWorkspace.create({
    context(feed){
      if(!feed && !roomReady(currentRoom)){ toast('请先进入一个未归档的空间');return null; }
      return {rid:currentRoom,name:roomOf()?.name,gen:roomReqGen,count:count(),spaces:spaces().map(r=>r.id)};
    },
    valid:(c,feed)=>feed?c.spaces.every(id=>spaces().some(r=>r.id===id)):roomReady(c.rid)&&c.gen===roomReqGen,
    spaces,
    op:()=>Array.from(crypto.getRandomValues(new Uint8Array(16)),b=>b.toString(16).padStart(2,'0')).join(''),
    feed:q=>api('/api/human/returns?'+new URLSearchParams(q)),
    forecast:(rid,body)=>api('/api/human/compose/preview',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({...body,room:rid})}),
    read:rid=>api('/api/human/compose?room='+encodeURIComponent(rid)),
    change:(rid,body)=>api('/api/human/compose',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({...body,room:rid})}),
    refresh:()=>refresh(),
    submit:stamp=>send(stamp),
    error:err=>{if(!kit.isOpen())toast(err.message);},
    jump:i=>wbJump(i.roomId,i.id,i.seq),
    snapshot(c){
      let block='';
      if(isSending) block='请等待当前发言完成。';
      else if(pendingAttachments.chat.length||replyToMsg) block='接力只共享文字。请先处理当前附件和引用。';
      else if($('#as').value && $('#as').value!=='human') block='请先切回本人发言。';
      return {text:$('#input').value,version:bound.get(c.rid)||'',block,hasPicks:evidenceByRoom.has(c.rid)};
    },
    set(c,text,version) {
      if(!roomReady(c.rid)||isSending) throw Error('请等当前空间同步或发送完成');
      const input=$('#input');
      input.value=text;
      if(version)bound.set(c.rid,version);else bound.delete(c.rid);
      _saveCurrentRoomDraft(c.rid); autoGrow(input); update();
    },
    focus:()=>$('#input').focus(),
  });
  function updateBroadcast(){
    kit.showBroadcast(currentRoom, roomReady(currentRoom) && state.members?.length>1);
  }
  function update(){
    kit.check();
    updateBroadcast();
    const n=count();
    $('#wtDelivery b').textContent=n?`${n} 未看`:'';
    const toggle=$('#wtSavedSend'), alternatives=saved.get(currentRoom);
    toggle.hidden=!roomReady(currentRoom)||!alternatives?.length;
    if(!toggle.hidden) toggle.textContent=(alternatives[0].failed?'上一条未确认 · 找回原稿':'切回刚才的草稿')+
      (alternatives.length>1?`（另有 ${alternatives.length-1} 份）`:'');
    const el=$('#wtHandoff');
    const working=bound.has(currentRoom);
    el.hidden=!roomReady(currentRoom) || (!working&&!roomOf()?.statusInfo?.hasHandoff);
    el.textContent=working?'接力编辑中 · 查看或更新共享稿':'本空间有接力草稿 · 查看';
  }
  const draft=()=>kit.compose('draft');
  $('#wtDelivery').addEventListener('click',()=>{closeSideDrawer();kit.feed();});
  $('#wtHandoff').addEventListener('click',draft);
  $('#quickAtBar').addEventListener('click',e=>{if(e.target.closest('#wtCards'))kit.compose();});
  $('#input').addEventListener('keydown',e=>{
    if((e.metaKey||e.ctrlKey)&&!e.altKey&&!e.shiftKey&&e.key.toLowerCase()==='s'&&!e.isComposing){
      e.preventDefault();e.stopPropagation();draft();
    }
  });
  return {bound, update, updateBroadcast, kit, keep};
})();

