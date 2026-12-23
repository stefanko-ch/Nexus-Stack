// Tests for ../check-changelog-parse.mjs (#807).
//
// The script exists to stop a wrong or missing diagnostic from reaching a
// human, so the tests look at what it says and not only at its exit code.
// Each one starts the real script with the environment the workflow gives it.
//
// Run from the repository root:
//   npm install --no-save @conventional-commits/parser@0.4.1
//   node --test .github/scripts/test/check-changelog-parse.test.mjs

import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '../../..')
const SCRIPT = join(ROOT, '.github/scripts/check-changelog-parse.mjs')

// The parser gives up on an opening parenthesis with nothing after it.
const BAD_LINE = 'ENABLED_SERVICES=$('

const check = ({ title = 'fix: Correct the port', body = '', cwd = ROOT }) => {
  const { status, stdout, stderr } = spawnSync(process.execPath, [SCRIPT], {
    cwd,
    encoding: 'utf8',
    env: { ...process.env, PR_TITLE: title, PR_BODY: body, PR_NUMBER: '42' },
  })
  return { status, output: stdout + stderr }
}

const inDirectoryWith = (config, run) => {
  const directory = mkdtempSync(join(tmpdir(), 'changelog-parse-'))
  try {
    if (config !== null) writeFileSync(join(directory, 'release-please-config.json'), config)
    return run(directory)
  } finally {
    rmSync(directory, { recursive: true })
  }
}

test('a valid message passes', () => {
  const { status, output } = check({ body: 'Some text.\n\n- a list\n- of things' })
  assert.equal(status, 0, output)
  assert.match(output, /can parse the squash message for #42/)
})

test('an empty title fails instead of passing unchecked', () => {
  const { status, output } = check({ title: '' })
  assert.equal(status, 1)
  assert.match(output, /PR_TITLE is empty/)
})

test('an unparseable body names the line that fails', () => {
  const { status, output } = check({ body: `One.\n\nThree.\n${BAD_LINE}\nFive.` })
  assert.equal(status, 1)
  assert.match(output, /first fails at body line 4:/)
  assert.ok(output.includes(`>    4 | ${BAD_LINE}`), output)
  assert.match(output, /Edit the PR description/)
})

test('the message of #797, which Release Please dropped, is caught', () => {
  // Title and body exactly as GitHub returns them, not a shortened copy.
  const fixture = new URL('fixtures/pr-797.json', import.meta.url)
  const { status, output } = check(JSON.parse(readFileSync(fixture, 'utf8')))
  assert.equal(status, 1)
  assert.match(output, /first fails at body line 19:/)
})

test('an unparseable title is blamed on the title, not on body line 1', () => {
  const { status, output } = check({ title: 'Update files', body: 'Fine.' })
  assert.equal(status, 1)
  assert.match(output, /The TITLE is what the parser rejects/)
  assert.match(output, /Edit the PR title/)
  assert.doesNotMatch(output, /body line/)
})

test('a type Release Please is not configured for fails', () => {
  const { status, output } = check({ title: 'wip: Try something' })
  assert.equal(status, 1)
  assert.match(output, /`wip:` is not a type/)
  assert.match(output, /Configured: .*\bfeat\b.*\bfix\b/)
})

for (const type of ['test', 'style']) {
  test(`the hidden type ${type} passes`, () => {
    const { status, output } = check({ title: `${type}: Cover the parser` })
    assert.equal(status, 0, output)
  })
}

test('a failure beyond the scanned lines reports the cap, not a line', () => {
  // 400 is MAX_SCANNED_LINES in the script.
  const body = `${'text\n'.repeat(400)}${BAD_LINE}`
  const { status, output } = check({ body })
  assert.equal(status, 1)
  assert.match(output, /description is 401 lines; only the first/)
  assert.match(output, /400 were scanned/)
  assert.doesNotMatch(output, /first fails at body line/)
})

for (const title of ['::error::forged', 'x::error::y: forged']) {
  test(`a title cannot forge a workflow command: ${title}`, () => {
    const { status, output } = check({ title })
    assert.equal(status, 1)
    assert.ok(!output.includes('::'), output)
    assert.match(output, /forged|not a type/)
  })
}

for (const [name, config] of [
  ['missing', null],
  ['broken', '{ not json'],
  ['without sections', '{}'],
]) {
  test(`a ${name} config keeps the type check silent`, () => {
    inDirectoryWith(config, (cwd) => {
      const { status, output } = check({ title: 'wip: Try something', cwd })
      assert.equal(status, 0, output)
      // The parse check still works there.
      assert.equal(check({ title: 'Update files', cwd }).status, 1)
    })
  })
}
