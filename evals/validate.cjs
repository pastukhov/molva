const Ajv = require('ajv')
const validate = new Ajv().compile(require('../schemas/run.json'))
function check(run) {
  if (!validate(run)) throw Error(JSON.stringify(validate.errors))
  const ids = new Set(), turns = new Map()
  for (const p of run.interviews) {
    if (ids.has(p.id) || (p.group === 'holdout' && run.mode !== 'isolated')) throw Error(p.id)
    ids.add(p.id)
    if (!p.turns.length && p.status !== 'failed') throw Error('missing answers')
    for (const t of p.turns) {
      if (turns.has(t.id)) throw Error(t.id)
      turns.set(t.id,p)
    }
  }
  for (const f of run.findings) {
    const seen = new Set()
    for (const id of [...f.support,...f.counter]) {
      const p = turns.get(id)
      if (!p || p.group !== f.group || p.status === 'failed' || seen.has(p.id)) throw Error(id)
      seen.add(p.id)
    }
  }
}
module.exports = check
if (require.main === module) check(JSON.parse(require('fs').readFileSync(process.argv[2],'utf8')))
