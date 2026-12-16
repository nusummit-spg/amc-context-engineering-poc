import test from 'node:test';
import assert from 'node:assert/strict';
import { AMCRole, isAdminRole, getRolePermissions, formatRoleLabel } from './rbac.js';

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

test('getRolePermissions resolves both display and backend role keys', () => {
  assert.equal(getRolePermissions('viewer').can_access_compare_tab, false);
  assert.equal(getRolePermissions('viewer').can_access_analytics_tab, false);
  assert.equal(getRolePermissions('compliance_officer').can_view_admin_panel, true);
  assert.equal(getRolePermissions('admin').can_view_audit_logs, true);
  assert.equal(getRolePermissions('reviewer').can_review_answers, true);
  assert.equal(formatRoleLabel('compliance_officer'), AMCRole.COMPLIANCE_OFFICER);
});
