import test from 'node:test';
import assert from 'node:assert/strict';
import { AMCRole, isAdminRole } from './rbac.js';

test('isAdminRole grants access only to admin / compliance officer roles', () => {
  assert.equal(isAdminRole(AMCRole.COMPLIANCE_OFFICER), true);
  assert.equal(isAdminRole('admin'), true);
  assert.equal(isAdminRole('Administrator'), true);
  assert.equal(isAdminRole('compliance_officer'), true);

  assert.equal(isAdminRole(AMCRole.FUND_MANAGER), false);
  assert.equal(isAdminRole(AMCRole.ESG_ANALYST), false);
  assert.equal(isAdminRole(AMCRole.SALES_MANAGER), false);
  assert.equal(isAdminRole(AMCRole.RETAIL_INVESTOR), false);
  assert.equal(isAdminRole('analyst'), false);
  assert.equal(isAdminRole('viewer'), false);
  assert.equal(isAdminRole(''), false);
  assert.equal(isAdminRole(null), false);
  assert.equal(isAdminRole(undefined), false);
});
