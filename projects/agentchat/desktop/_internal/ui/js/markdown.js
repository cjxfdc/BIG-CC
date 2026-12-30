const markdownCache=new Map();
function renderMd(raw) {
  if(typeof raw!=='string' || raw.length>12000) return formatMarkdown(raw);
  const key=currentRoom+'\\0'+raw;
  if(markdownCache.has(key)) return markdownCache.get(key);
  const result=formatMarkdown(raw);
  if(markdownCache.size>=384) markdownCache.delete(markdownCache.keys().next().value);
  if(result.length<=40000) markdownCache.set(key,result);
  return result;
}
function formatMarkdown(raw) {
  const blocks = [];
  let s = String(raw || '');
  // 1. 提取围栏代码块（带一键复制代码按钮）
  s = s.replace(/```[^\n]*\n?([\s\S]*?)```/g, (_, code) => {
    const id = blocks.length;
    blocks.push(`<div class="code-wrap"><button type="button" class="code-copy" data-ac-click="copyCodeBlock" aria-label="复制代码">复制</button><pre><code>${esc(code.replace(/\n$/, ''))}</code></pre></div>`);
    return `\x00BLK${id}\x00`;
  });
  // 2. 转义 HTML 后提取行内代码
  s = esc(s);
  s = s.replace(/`([^`\n]+)`/g, (_, code) => {
    const id = blocks.length;
    blocks.push(`<code>${code}</code>`);
    return `\x00BLK${id}\x00`;
  });
  // 2.5 解析 Markdown 图片与链接（![alt](file:///...) -> 内联缩略图；[标题](file:///...) -> 一键打开）
  s = s.replace(/!\[([^\]\n]{0,100})\]\(((?:file:\/\/\/?|[A-Za-z]:[\\/])[^)\s\n]+)\)/g, (_, alt, href) => {
    const id = blocks.length;
    const rawHref = href.replace(/&amp;/g, '&');
    const prevUrl = '/api/human/attachment?path=' + encodeURIComponent(rawHref) + (currentRoom ? '&room=' + encodeURIComponent(currentRoom) : '');
    const title = alt || _shortFileName(rawHref);
    blocks.push(`<div class="md-img-wrap"><img class="md-img" data-attachment="${prevUrl}" alt="${esc(title)}" data-ac-click="openLocalFile" data-ac-click-0="${esc(JSON.stringify(rawHref))}" data-tip="点击打开原图：${esc(title)}"></div>`);
    return `\x00BLK${id}\x00`;
  });
  s = s.replace(/\[([^\]\n]{1,100})\]\(((?:file:\/\/\/?|[A-Za-z]:[\\/])[^)\s\n]+)\)/g, (_, label, href) => {
    const id = blocks.length;
    const rawHref = href.replace(/&amp;/g, '&');
    blocks.push(`<a role="button" tabindex="0" class="md-file-link" data-ac-click="openLocalFile" data-ac-click-0="${esc(JSON.stringify(rawHref))}" data-tip="点击直接打开：${esc(rawHref)}">📄 ${label}</a>`);
    return `\x00BLK${id}\x00`;
  });
  s = s.replace(/\[([^\]\n]{1,100})\]\((https?:\/\/[^)\s\n]+)\)/g, (_, label, href) => {
    const id = blocks.length;
    blocks.push(`<a href="${href}" target="_blank" rel="noopener noreferrer" class="md-ext-link">🔗 ${label}</a>`);
    return `\x00BLK${id}\x00`;
  });
  // 2.6 自动将正文中的裸 Windows 绝对路径变成一键可点击文件链接
  s = s.replace(/(^|[\s（(「《：:])([A-Za-z]:[\\/][^\s&lt;&gt;&quot;&#39;`|*?）)\]》\n]{3,220}\.[A-Za-z0-9]{1,8})/g, (_, pre, pathTxt) => {
    const id = blocks.length;
    const rawPath = pathTxt.replace(/&amp;/g, '&');
    blocks.push(`<a role="button" tabindex="0" class="md-file-link" data-ac-click="openLocalFile" data-ac-click-0="${esc(JSON.stringify(rawPath))}" data-tip="点击直接打开：${esc(rawPath)}">📄 ${esc(_shortFileName(rawPath))}</a>`);
    return `${pre}\x00BLK${id}\x00`;
  });
  // 3. 高亮 @提及、粗体、斜体
  s = s.replace(/@([\w\u4e00-\u9fa5-]+)/g, '<span class="mention">@$1</span>');
  s = s.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  s = s.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, '$1<em>$2</em>');
  // 4. 块级解析：标题 / 引用 / 表格 / 列表 / 段落
  const lines = s.split('\n');
  let out = [], inUl = false, inOl = false;
  const closeLists = () => { if (inUl) { out.push('</ul>'); inUl = false; } if (inOl) { out.push('</ol>'); inOl = false; } };
  const isTblSep = (l) => /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(l);
  const splitRow = (l) => l.trim().replace(/^\|/, '').replace(/\|$/, '').split('|').map((c) => c.trim());
  for (let i = 0; i < lines.length; i++) {
    const ln = lines[i];
    if (/^\x00BLK\d+\x00$/.test(ln.trim())) { closeLists(); out.push(ln.trim()); continue; }
    if (ln.includes('|') && i + 1 < lines.length && isTblSep(lines[i + 1])) {
      closeLists();
      const headers = splitRow(ln);
      let tbl = `<div class="md-table-wrap"><table><thead><tr>${headers.map((h) => `<th>${h}</th>`).join('')}</tr></thead><tbody>`;
      i += 2;
      while (i < lines.length && lines[i].trim() && lines[i].includes('|')) {
        const cells = splitRow(lines[i]);
        tbl += `<tr>${headers.map((_, ci) => `<td>${cells[ci] ?? ''}</td>`).join('')}</tr>`;
        i++;
      }
      i--;
      tbl += '</tbody></table></div>';
      out.push(tbl);
      continue;
    }
    const mh = ln.match(/^#{1,4}\s+(.+)/);
    if (mh) { closeLists(); out.push(`<h4>${mh[1]}</h4>`); continue; }
    const mq = ln.match(/^&gt;\s?(.*)/);
    if (mq) { closeLists(); out.push(`<blockquote>${mq[1]}</blockquote>`); continue; }
    const mul = ln.match(/^\s*[-*•]\s+(.+)/);
    if (mul) { if (inOl) { out.push('</ol>'); inOl = false; } if (!inUl) { out.push('<ul>'); inUl = true; } out.push(`<li>${mul[1]}</li>`); continue; }
    const mol = ln.match(/^\s*\d+[.)]\s+(.+)/);
    if (mol) { if (inUl) { out.push('</ul>'); inUl = false; } if (!inOl) { out.push('<ol>'); inOl = true; } out.push(`<li>${mol[1]}</li>`); continue; }
    closeLists();
    if (ln.trim()) out.push(`<p>${ln}</p>`);
  }
  closeLists();
  return out.join('').replace(/\x00BLK(\d+)\x00/g, (_, i) => blocks[Number(i)] || '');
}

let lastFeedKey = '';
let lastRenderedRoom = '';
let lastHumanAlertSeq = 0;
let humanAlertInitialized = false;

function isMentioningMe(m) {
  if (!m || m.authorType !== 'agent') return false;
  // 去掉括号内的说明性提及（如 “（@我）” / “(@我)”），且不把 @all/@全体 当成强 @你 弹窗
  const txt = String(m.text || '').replace(/[（(][^）)\n]{0,24}@(?:我|人类|老板)[^）)\n]{0,24}[）)]/g, '');
  return /(?:^|[\s，。！？,.:;；：])@(?:我|人类|老板)(?=$|[\s，。！？,.:;；：])/i.test(txt);
}

let _pingAudioCtx = null;
function playPingSound() {
  try {
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return;
    if (!_pingAudioCtx || _pingAudioCtx.state === 'closed') _pingAudioCtx = new Ctx();
    if (_pingAudioCtx.state === 'suspended') _pingAudioCtx.resume().catch(() => {});
    const ctx = _pingAudioCtx;
    const osc = ctx.createOscillator();
    const g = ctx.createGain();
    osc.type = 'sine';
    osc.frequency.setValueAtTime(880, ctx.currentTime);
    osc.frequency.setValueAtTime(1174, ctx.currentTime + 0.11);
    g.gain.setValueAtTime(0.08, ctx.currentTime);
    g.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.28);
    osc.connect(g); g.connect(ctx.destination);
    osc.start(); osc.stop(ctx.currentTime + 0.29);
  } catch (e) { /* 静默 */ }
}

function checkMentionMeAlert() {
  const msgs = state.messages || [];
  if (!humanAlertInitialized) {
    lastHumanAlertSeq = msgs.length ? msgs[msgs.length - 1].seq : 0;
    humanAlertInitialized = true;
    return;
  }
  const newer = msgs.filter((m) => m.seq > lastHumanAlertSeq);
  if (!newer.length) return;
  const latestSeq = newer[newer.length - 1].seq;
  const meHits = newer.filter((m) => isMentioningMe(m));
  const doneHits = newer.filter((m) =>
    (m.authorType === 'agent' && !m.simulated) ||
    (m.authorType === 'system' && /串行接力已完成|已完成/.test(m.text || ''))
  );
  lastHumanAlertSeq = latestSeq;

  if (meHits.length) {
    dismissDoneBar();
    const latest = meHits[meHits.length - 1];
    const bar = $('#meAlertBar');
    if (bar) {
      const preview = String(latest.text || '').replace(/[*_`#]+/g, '').replace(/\s+/g, ' ').trim().slice(0, 70);
      const pendingSet = new Set((state.pendingMentions || []).map((x) => x.id));
      const waitingA = (state.members || []).filter((m) =>
        m.listenMode === 'headless_cli' && !m.bridge?.running && !m.bridge?.stopping
        && state.bridgeCfgs?.[m.id]?.cmd && !m.guard?.paused
        && (pendingSet.has(m.id) || /牵头人任务巡检提醒|唤醒/.test(latest.text || ''))
      );
      const wakeBtn = waitingA.length
        ? `<button class="primary" style="padding:3px 10px;font-size:12px" data-ac-click="startWaitingBridges">启动待接单的 A 成员</button>`
        : '';
      bar.innerHTML = `<span><b>🔔 【@你提醒】</b>${esc(latest.authorName)} (#${latest.seq})：${esc(preview)}</span>` +
        `<span style="display:inline-flex;gap:6px;flex:0 0 auto">` +
        `${wakeBtn}` +
        `<button class="primary" style="padding:3px 10px;font-size:12px" data-ac-click="jumpToMsgDismissMe" data-ac-click-0="${esc(JSON.stringify(latest.id))}">定位查看</button>` +
        `<button class="ghost" style="padding:3px 8px;font-size:12px" data-ac-click="dismissMeAlert">知道了</button></span>`;
      bar.classList.add('show');
    }
    document.title = `🔔 【@你】AgentChat`;
    if (uiPrefs.soundOnMention !== false) playPingSound();
    if (uiPrefs.flashOnMention !== false) {
      hostApi().then((a) => { if (a && a.flash_window) a.flash_window(); });
    }
  } else if (doneHits.length && uiPrefs.showDoneBar !== false) {
    // 普通对话与完工回复仅在群内顶部静默提示，不闪烁任务栏、不播放提示音
    const latest = doneHits[doneHits.length - 1];
    const dbar = $('#doneBar');
    if (dbar) {
      const preview = String(latest.text || '').replace(/[*_`#]+/g, '').replace(/\s+/g, ' ').trim().slice(0, 65);
      dbar.innerHTML = `<span>✅ <b>${esc(latest.authorName)} 已完成回复</b> (#${latest.seq})：${esc(preview)}</span>` +
        `<span style="display:inline-flex;gap:6px;flex:0 0 auto">` +
        `<button class="primary" style="padding:2px 9px;font-size:12px" data-ac-click="jumpToMsgDismissDone" data-ac-click-0="${esc(JSON.stringify(latest.id))}">查看成果</button>` +
        `<button class="ghost" style="padding:2px 7px;font-size:12px" data-ac-click="dismissDoneBar">✕</button></span>`;
      dbar.classList.add('show');
    }
  }
}

function dismissDoneBar() {
  const bar = $('#doneBar');
  if (bar) bar.classList.remove('show');
}

function dismissMeAlert() {
  const bar = $('#meAlertBar');
  if (bar) bar.classList.remove('show');
  document.title = 'AgentChat';
}
window.addEventListener('focus', () => { if (document.title !== 'AgentChat') document.title = 'AgentChat'; });

function isJoinSysMsg(m) {
  return !!(m && m.authorType === 'system' && /\s加入了群聊$/.test(String(m.text || '').trim()));
}

