const assert = require('node:assert/strict')
const check = require('./validate.cjs')
const run = require('../examples/run.json')
check(run)
for (const mutate of [
  r=>r.synthetic=false,
  r=>r.findings[0].support=['missing'],
  r=>r.interviews[1].id='P0',
  r=>r.findings[0].counter=['T1'],
  r=>r.interviews[0].group='holdout',
  r=>{r.mode='isolated'; r.interviews[0].group='holdout'},
  r=>r.interviews[0].status='failed',
  r=>r.interviews[0].turns[0].id='A1'
]) {
  const copy=structuredClone(run)
  mutate(copy)
  assert.throws(()=>check(copy))
}
console.log('fixture and 8 negative cases passed')
