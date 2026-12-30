// Standalone script embedded by the server in the offline review sheet.
(function trialReviewer() {
  const form = document.querySelector('form');
  const message = document.querySelector('[role=status]');
  const clocks = new Map();
  for (const timer of document.querySelectorAll('[data-clock]')) {
    const seconds = form.elements[timer.dataset.clock+'Time'];
    timer.onclick = () => {
      if (!clocks.has(timer)) {
        clocks.set(timer,performance.now());
        seconds.readOnly = true;
        timer.textContent = '结束计时';
      } else {
        const elapsed = Math.max(1, Math.round((performance.now()-clocks.get(timer))/1000));
        seconds.value = Number(seconds.value || 0) + elapsed;
        clocks.delete(timer);
        timer.textContent = '继续计时';
        seconds.readOnly = false;
      }
    };
  }
  form.onsubmit = e => {
    e.preventDefault();
    if (clocks.size) {message.textContent = '请先结束计时。'; return;}
    const data = new FormData(form);
    const scores = {};
    for (const label of 'ABC') {
      const issues = data.get(label+'Issues').split(/\r?\n/).map(s=>s.trim()).filter(Boolean);
      if (issues.length>200 || issues.some(v=>[...v].length>80 || /[\x00-\x1f]/.test(v))) {
        message.textContent = '请检查 '+label+'，最多 200 条，每条不超过 80 字。';
        return;
      }
      scores[label] = {issues, invalid:Number(data.get(label+'Invalid')), seconds:Number(data.get(label+'Time')),
        note:data.get(label+'Note').trim()};
    }
    const result = {id:form.dataset.id, stamp:form.dataset.stamp, scores, reviewed:true};
    const a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([JSON.stringify(result,null,2)],{type:'application/json'}));
    a.download = '评审结果-'+result.id.slice(-8)+'.json';
    a.click();
    setTimeout(()=>URL.revokeObjectURL(a.href),20000);
    message.textContent = '已请求保存评分文件。请将下载的 JSON 文件交回组织人。';
  };
})();
