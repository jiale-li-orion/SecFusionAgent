import assert from 'node:assert/strict'
import { test } from 'node:test'
import { loadPresentationModule } from './load-presentation-module.mjs'

const { feedReadStatus } = await loadPresentationModule('src/components/intelligence/feedPresentation.ts')
const idle = { isPaused: false, isFetchingNextPage: false, isFetching: false, isFetchNextPageError: false, isError: false }
const status = (overrides, count = 0) => feedReadStatus({ ...idle, ...overrides }, count, (_zh, en) => en)

test('feed distinguishes loaded rows, empty results, stale rows and unavailable results', () => {
  assert.equal(status({}, 1), '1 update loaded')
  assert.equal(status({}), '0 updates loaded')
  assert.equal(status({ isError: true }, 12), 'Update failed. Showing previous results.')
  assert.equal(status({ isError: true }), 'Update failed. Try again.')
})

test('pagination, retry and paused reads report their active operation', () => {
  assert.equal(status({ isFetchingNextPage: true, isFetching: true }), 'Loading more updates…')
  assert.equal(status({ isFetchNextPageError: true, isError: true }), 'Could not load more updates')
  assert.equal(status({ isFetching: true, isError: true }), 'Loading updates…')
  assert.equal(status({ isPaused: true }), 'Waiting for connection')
})
