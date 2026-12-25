import { test } from 'node:test'
import assert from 'node:assert/strict'
import { extractErrorMessage } from '../src/utils/error-message.js'

test('extracts the three backend error wrappers in priority order', () => {
  assert.equal(extractErrorMessage({ message: '优先' }), '优先')
  assert.equal(extractErrorMessage({ detail: 'DRF 文案' }), 'DRF 文案')
  assert.equal(extractErrorMessage({ error: '业务文案' }), '业务文案')
})

test('joins serializer field error dictionaries', () => {
  assert.equal(
    extractErrorMessage({ is_public: ['必须为布尔值'], title: ['不能为空', '过长'] }),
    'is_public: 必须为布尔值；title: 不能为空、过长'
  )
})

test('returns empty string for non-object or unknown payloads', () => {
  assert.equal(extractErrorMessage(null), '')
  assert.equal(extractErrorMessage('oops'), '')
  assert.equal(extractErrorMessage({}), '')
  assert.equal(extractErrorMessage({ page: 3 }), '')
})
