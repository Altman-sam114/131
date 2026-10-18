const assert = require('node:assert/strict');
const {test} = require('node:test');
const time = require('../web/automation-time.js');

test('wall times round-trip across fractional and negative offsets', () => {
  for (const zone of ['Asia/Taipei','Asia/Kathmandu','America/Los_Angeles','UTC']) {
    const value='2027-01-18T22:15';
    assert.equal(time.dateField(time.timestamp(value,zone),zone),value);
  }
});
test('DST gaps are rejected and repeated hours pick their first occurrence', () => {
  assert.throws(()=>time.timestamp('2027-03-14T02:30','America/Los_Angeles'),/不存在/);
  assert.equal(time.timestamp('2027-11-07T01:30','America/Los_Angeles'),Date.parse('2027-11-07T08:30:00Z')/1000);
});
test('quick times are always in the future and use the selected timezone', () => {
  const now=time.timestamp('2027-01-18T23:15','Asia/Taipei');
  assert.equal(time.dateField(time.quickTime('tonight','Asia/Taipei',now),'Asia/Taipei'),'2027-01-19T22:00');
  assert.equal(time.dateField(time.quickTime('tomorrow','Asia/Taipei',now),'Asia/Taipei'),'2027-01-19T09:00');
  assert(time.quickTime('hour','Asia/Taipei',now)>=now+3600);
});
test('choosing a past calendar day does not silently schedule today', () => {
  const now=Date.parse('2027-01-18T12:00:00Z')/1000;
  assert.equal(time.dateField(time.initialTime('2027-01-01',now)).slice(0,10),'2027-01-01');
});
test('weekly reschedule shifts weekdays without dropping other settings', () => {
  const start=time.timestamp('2035-01-01T09:00','Asia/Taipei');
  const spec={kind:'weekly',timezone:'Asia/Taipei',start_at:start,next_at:start,weekdays:[0,2,4],enabled:false};
  const patch=time.reschedule(spec,start+86400);
  assert.deepEqual(patch,{start_at:start+86400,weekdays:[1,3,5]});
  assert.deepEqual(spec.weekdays,[0,2,4]);
  assert.deepEqual(time.reschedule({...spec,kind:'once'},start+86400),{start_at:start+86400});
});
test('rescheduling cannot cross the plan deadline or use a past time', () => {
  assert.throws(()=>time.reschedule({kind:'once'},Date.now()/1000-1),/未来/);
  const future=Date.now()/1000+3600;
  assert.throws(()=>time.reschedule({kind:'once',end_at:future},future+60),/结束时间/);
});
test('batch reordering exchanges task contents but retains chronological slots', () => {
  const slots=[{at:'09:00',title:'A',path:'/a'},{at:'14:00',title:'B',path:'/b'}];
  assert.deepEqual(time.reorderSlots(slots,0,1),[{at:'09:00',title:'B',path:'/b'},{at:'14:00',title:'A',path:'/a'}]);
  assert.equal(slots[0].title,'A');
  assert.deepEqual(time.reorderSlots(slots,0,-1),slots);
});
