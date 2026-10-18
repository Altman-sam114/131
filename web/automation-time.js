/* Pure calendar helpers shared by the UI and its regression tests. */
const automationTime = (() => {
  const zone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
  function dayKey(date) {
    return `${date.getFullYear()}-${String(date.getMonth()+1).padStart(2,'0')}-${String(date.getDate()).padStart(2,'0')}`;
  }
  function dateField(ts, tz=zone) {
    if (!ts) return '';
    const p = Object.fromEntries(new Intl.DateTimeFormat('en-CA', {timeZone:tz, year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hourCycle:'h23'}).formatToParts(new Date(ts*1000)).map(p=>[p.type,p.value]));
    return `${p.year}-${p.month}-${p.day}T${p.hour}:${p.minute}`;
  }
  function timestamp(value, tz=zone) {
    if (!value) throw new Error('请选择日期和时间');
    const target = Date.parse(value+'Z')/1000;
    if (!Number.isFinite(target)) throw new Error('日期格式无效');
    let guess = target;
    for (let i=0;i<4;i++) guess += target-Date.parse(dateField(guess,tz)+'Z')/1000;
    const candidates = [guess-7200,guess-3600,guess,guess+3600,guess+7200].filter(t=>dateField(t,tz)===value);
    if (!candidates.length) throw new Error('此时间在该时区不存在，请避开夏令时跳时');
    return Math.min(...candidates);
  }
  function quickTime(preset, tz=zone, now=Date.now()/1000) {
    if (preset==='hour') return Math.ceil((now+3600)/300)*300;
    const wall = new Date(dateField(now,tz)+'Z');
    wall.setUTCHours(preset==='tonight'?22:9,0,0,0);
    if (preset==='tomorrow' || wall.getTime()/1000<=Date.parse(dateField(now,tz)+'Z')/1000) wall.setUTCDate(wall.getUTCDate()+1);
    return timestamp(wall.toISOString().slice(0,16),tz);
  }
  function initialTime(day, now=Date.now()/1000) {
    if (!day || day===dayKey(new Date(now*1000))) return quickTime('hour',zone,now);
    return timestamp(day+'T09:00',zone);
  }
  function reschedule(spec, start) {
    if (!Number.isFinite(start) || start<=Date.now()/1000) throw new Error('请选择未来的启动时间');
    if (spec.end_at && start>=spec.end_at) throw new Error('新时间超出了计划结束时间，请在完整编辑器中调整');
    const patch = {start_at:start};
    if (spec.kind==='weekly') {
      const previous = dateField(spec.next_at||spec.start_at,spec.timezone).slice(0,10);
      const next = dateField(start,spec.timezone).slice(0,10);
      const days = Math.round((Date.parse(next)-Date.parse(previous))/86400000);
      patch.weekdays = spec.weekdays.map(d=>((d+days)%7+7)%7).sort((a,b)=>a-b);
    }
    return patch;
  }
  function reorderSlots(slots, from, to) {
    if (to<0 || to>=slots.length) return slots;
    const times=slots.map(s=>s.at), reordered=slots.map(s=>({...s}));
    [reordered[from],reordered[to]]=[reordered[to],reordered[from]];
    return reordered.map((s,i)=>({...s,at:times[i]}));
  }
  return {zone,dayKey,dateField,timestamp,quickTime,initialTime,reschedule,reorderSlots};
})();
if (typeof module!=='undefined') module.exports=automationTime;
