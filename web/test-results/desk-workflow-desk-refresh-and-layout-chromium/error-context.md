# Instructions

- Following Playwright test failed.
- Explain why, be concise, respect Playwright best practices.
- Provide a snippet of code with the fix, if possible.

# Test info

- Name: desk-workflow.spec.ts >> desk_refresh_and_layout
- Location: e2e\desk-workflow.spec.ts:996:1

# Error details

```
Error: page.goto: net::ERR_CONNECTION_REFUSED at http://127.0.0.1:4173/
Call log:
  - navigating to "http://127.0.0.1:4173/", waiting until "load"

```

# Test source

```ts
  900  |   const callPanel = page.locator('[data-panel-id="calls"]');
  901  |   await expect(callPanel).toContainText(/Synthetic Book/i);
  902  |   await expect(callPanel).toContainText(/Policy v1/i);
  903  |   await expect(callPanel).toContainText('0.68');
  904  |   await expect(callPanel).toContainText('0.75555556');
  905  |   await expect(callPanel).toContainText('25,000,000');
  906  |   await expect(callPanel).toContainText('ACC-MISS');
  907  |   await expect(callPanel).toContainText('DATA_MISSING');
  908  | 
  909  |   // Sign in as Maker using DeskLogin
  910  |   await page.getByRole('button', { name: /Sign In as Maker/i }).click();
  911  |   await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/MAKER/i);
  912  |   expect(state.restTableRequests).toEqual([]);
  913  | 
  914  |   // Maker cannot submit empty/whitespace override reason on AAA
  915  |   const aaaRow = proposalsPanel.locator('tr', { hasText: 'AAA' });
  916  |   await aaaRow.getByRole('button', { name: /Override/i }).click();
  917  |   await proposalsPanel.getByLabel(/Override Ratio/i).selectOption('30');
  918  |   await proposalsPanel.getByLabel(/Override Reason/i).fill('   ');
  919  |   await proposalsPanel.getByRole('button', { name: /Submit Override/i }).click();
  920  |   await expect(proposalsPanel.getByText(/Override reason is required/i)).toBeVisible();
  921  | 
  922  |   // Valid override on AAA (40% -> 30%, reason "liquidity cut")
  923  |   await proposalsPanel.getByLabel(/Override Reason/i).fill('liquidity cut');
  924  |   await proposalsPanel.getByRole('button', { name: /Submit Override/i }).click();
  925  |   await expect(aaaRow).toContainText('liquidity cut');
  926  |   await expect(aaaRow).toContainText(/decided/i);
  927  | 
  928  |   // Approve HBS regulatory removal
  929  |   await hbsRow.getByRole('button', { name: /^Approve$/i }).click();
  930  |   await expect(hbsRow).toContainText(/decided/i);
  931  | 
  932  |   // Create and submit batch as Maker
  933  |   await proposalsPanel.getByRole('button', { name: /Create Batch/i }).click();
  934  |   await expect(proposalsPanel).toContainText(/draft/i);
  935  |   await proposalsPanel.getByRole('button', { name: /Submit Batch/i }).click();
  936  |   await expect(proposalsPanel).toContainText(/submitted/i);
  937  | 
  938  |   // Maker cannot approve/reject own submitted batch; Policy export is NOT enabled while pending
  939  |   await expect(proposalsPanel.getByRole('button', { name: /Approve Batch/i })).toHaveCount(0);
  940  |   const policyExportBtnPending = proposalsPanel.getByRole('button', { name: /Export Policy/i });
  941  |   if ((await policyExportBtnPending.count()) > 0) {
  942  |     await expect(policyExportBtnPending).toBeDisabled();
  943  |   }
  944  | 
  945  |   // Pending v2 batch does NOT relabel CALL as v2
  946  |   await expect(callPanel).toContainText(/Policy v1/i);
  947  |   await expect(callPanel).not.toContainText(/Policy v2/i);
  948  | 
  949  |   // Call-only export works while batch is still pending
  950  |   await callPanel.getByRole('button', { name: /Export Call List/i }).click();
  951  |   await expect(callPanel).toContainText(SHA_CALLS_CSV.slice(0, 16));
  952  |   await expect(callPanel.getByRole('button', { name: /calls\.csv/i })).toBeVisible();
  953  | 
  954  |   // Sign out Maker and sign in as Checker
  955  |   await page.getByRole('button', { name: /Sign Out/i }).click();
  956  |   await page.getByRole('button', { name: /Sign In as Checker/i }).click();
  957  |   await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/CHECKER/i);
  958  | 
  959  |   // Checker approves the submitted batch -> Policy v2
  960  |   await proposalsPanel.getByRole('button', { name: /Approve Batch/i }).click();
  961  | 
  962  |   // CALL shows recomputing until matching v2 snapshot arrives
  963  |   await expect(callPanel).toContainText(/Recomputing/i);
  964  |   // Trigger refresh / poll to get the v2 ready snapshot
  965  |   await callPanel.getByRole('button', { name: /Refresh/i }).click();
  966  |   await expect(callPanel).toContainText(/Policy v2/i);
  967  |   await expect(callPanel).toContainText('88,000,000');
  968  | 
  969  |   // Policy export activates only after checker approval -> exports 5 files with SHA-256 manifest
  970  |   await proposalsPanel.getByRole('button', { name: /Export Policy/i }).click();
  971  |   const auditPanel = page.locator('[data-panel-id="audit"]');
  972  |   await auditPanel.getByRole('button', { name: /^Exports/i }).click();
  973  |   await expect(auditPanel).toContainText('policy.csv');
  974  |   await expect(auditPanel).toContainText('policy.json');
  975  |   await expect(auditPanel).toContainText('calls.csv');
  976  |   await expect(auditPanel).toContainText('calls.json');
  977  |   await expect(auditPanel).toContainText('manifest.json');
  978  |   await expect(auditPanel).toContainText(SHA_POLICY_CSV.slice(0, 16));
  979  | 
  980  |   // Audit panel: paginated transitions & policy diff (v2 vs v1)
  981  |   await auditPanel.getByRole('button', { name: /^Audit Log/i }).click();
  982  |   await expect(auditPanel).toContainText('approve_batch');
  983  |   const loadMoreBtn = auditPanel.getByRole('button', { name: /Load More/i });
  984  |   if (await loadMoreBtn.isVisible()) {
  985  |     await loadMoreBtn.click();
  986  |     await expect(auditPanel).toContainText('bootstrap_policy');
  987  |   }
  988  | 
  989  |   await auditPanel.getByRole('button', { name: /^Policy History/i }).click();
  990  |   await expect(auditPanel).toContainText(/v2/i);
  991  |   await auditPanel.getByRole('button', { name: /Diff vs v1/i }).click();
  992  |   await expect(auditPanel).toContainText('AAA');
  993  |   await expect(auditPanel).toContainText('30%');
  994  | });
  995  | 
  996  | test('desk_refresh_and_layout', async ({ page }) => {
  997  |   const state = createInitialState();
  998  |   await installDeskMocks(page, state);
  999  | 
> 1000 |   await page.goto('/');
       |              ^ Error: page.goto: net::ERR_CONNECTION_REFUSED at http://127.0.0.1:4173/
  1001 |   await expect(page.locator('.topbar')).toBeVisible();
  1002 | 
  1003 |   // '/' + DESK / CALL / AUDIT command palette navigation
  1004 |   await page.keyboard.press('/');
  1005 |   await expect(page.locator('.cmdk-dialog')).toBeVisible();
  1006 |   await page.locator('.cmdk-input').fill('CALL');
  1007 |   await page.keyboard.press('Enter');
  1008 |   await expect(page.locator('[data-panel-id="calls"]')).toHaveAttribute('data-focused-panel', 'true');
  1009 | 
  1010 |   await page.keyboard.press('/');
  1011 |   await page.locator('.cmdk-input').fill('AUDIT');
  1012 |   await page.keyboard.press('Enter');
  1013 |   await expect(page.locator('[data-panel-id="audit"]')).toHaveAttribute('data-focused-panel', 'true');
  1014 | 
  1015 |   await page.keyboard.press('/');
  1016 |   await page.locator('.cmdk-input').fill('DESK');
  1017 |   await page.keyboard.press('Enter');
  1018 |   await expect(page.locator('[data-panel-id="proposals"]')).toHaveAttribute('data-focused-panel', 'true');
  1019 | 
  1020 |   // Sign in as Maker
  1021 |   await page.getByRole('button', { name: /Sign In as Maker/i }).click();
  1022 |   await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/MAKER/i);
  1023 | 
  1024 |   // 409 conflict keeps user-entered reason and asks to review new evidence
  1025 |   state.forceNextDecision409 = true;
  1026 |   const proposalsPanel = page.locator('[data-panel-id="proposals"]');
  1027 |   const aaaRow = proposalsPanel.locator('tr', { hasText: 'AAA' });
  1028 |   await aaaRow.getByRole('button', { name: /Override/i }).click();
  1029 |   await proposalsPanel.getByLabel(/Override Ratio/i).selectOption('30');
  1030 |   await proposalsPanel.getByLabel(/Override Reason/i).fill('keep my liquidity cut rationale');
  1031 |   await proposalsPanel.getByRole('button', { name: /Submit Override/i }).click();
  1032 | 
  1033 |   await expect(proposalsPanel).toContainText(/409/);
  1034 |   await expect(proposalsPanel).toContainText(/review.*new evidence/i);
  1035 |   await expect(proposalsPanel.getByLabel(/Override Reason/i)).toHaveValue('keep my liquidity cut rationale');
  1036 |   await expect(aaaRow).toContainText('2026-12-12');
  1037 | 
  1038 |   // Decide HBS so we have a selection, then trigger nightly workspace rotation (409 workspace_retired)
  1039 |   const hbsRow = proposalsPanel.locator('tr', { hasText: 'HBS' });
  1040 |   await hbsRow.getByRole('button', { name: /^Approve$/i }).click();
  1041 |   const rowCheckbox = proposalsPanel.locator('[data-testid="proposals-table"] input[type="checkbox"]').first();
  1042 |   await expect(rowCheckbox).toBeChecked();
  1043 |   state.forceNextMutationRetired409 = true;
  1044 |   await proposalsPanel.getByRole('button', { name: /Submit Override/i }).click();
  1045 |   await expect(page.locator('[data-testid="desk-generation-badge"]')).toContainText(/Gen 3/i);
  1046 |   await expect(page.getByText(/rotated to generation 3/i)).toBeVisible();
  1047 |   await expect(proposalsPanel.locator('[data-testid="proposals-table"] input[type="checkbox"]:checked')).toHaveCount(0);
  1048 | 
  1049 |   // Unlock grid, drag a panel, verify vn_desk_layout_v1 persists after reload (and vn_risk_layout_v4 untouched)
  1050 |   await page.getByRole('button', { name: /Locked/i }).click();
  1051 |   await expect(page.getByRole('button', { name: /Editing Grid/i })).toBeVisible();
  1052 | 
  1053 |   const auditHandle = page.locator('[data-panel-id="audit"] .panel-drag-handle');
  1054 |   const handleBox = await auditHandle.boundingBox();
  1055 |   expect(handleBox).not.toBeNull();
  1056 |   if (handleBox) {
  1057 |     await page.mouse.move(handleBox.x + handleBox.width / 2, handleBox.y + handleBox.height / 2);
  1058 |     await page.mouse.down();
  1059 |     await page.mouse.move(handleBox.x + handleBox.width / 2 + 120, handleBox.y + handleBox.height / 2 + 80, {
  1060 |       steps: 8,
  1061 |     });
  1062 |     await page.mouse.up();
  1063 |   }
  1064 | 
  1065 |   const savedDeskLayout = await page.evaluate(() => localStorage.getItem('vn_desk_layout_v1'));
  1066 |   const savedRiskLayout = await page.evaluate(() => localStorage.getItem('vn_risk_layout_v4'));
  1067 |   expect(savedDeskLayout).not.toBeNull();
  1068 |   expect(savedRiskLayout).toBeNull();
  1069 | 
  1070 |   await page.reload();
  1071 |   await expect(page.locator('.topbar')).toBeVisible();
  1072 |   await page.locator('.sidebar button[title="Risk Desk [DESK]"]').click();
  1073 |   const persistedAfterReload = await page.evaluate(() => localStorage.getItem('vn_desk_layout_v1'));
  1074 |   expect(persistedAfterReload).toBe(savedDeskLayout);
  1075 | 
  1076 |   // Maximize panel -> single mounted dialog, Escape restores
  1077 |   await page.locator('[data-panel-id="proposals"] button[aria-label^="Maximize"]').click();
  1078 |   const dialog = page.locator('[role="dialog"]');
  1079 |   await expect(dialog).toBeVisible();
  1080 |   await expect(page.locator('[data-testid="proposals-table"]')).toHaveCount(1);
  1081 |   await page.keyboard.press('Escape');
  1082 |   await expect(dialog).toHaveCount(0);
  1083 |   await expect(page.locator('[data-testid="proposals-table"]')).toHaveCount(1);
  1084 | 
  1085 |   // Classic and Dark themes retain tabular numerals
  1086 |   const checkTabular = async () => {
  1087 |     const numCell = page.locator('[data-panel-id="calls"] .mono').first();
  1088 |     const fontVariant = await numCell.evaluate((el) => getComputedStyle(el).fontVariantNumeric);
  1089 |     expect(fontVariant).toContain('tabular-nums');
  1090 |   };
  1091 |   await expect(page.locator('html')).toHaveAttribute('data-theme', 'classic');
  1092 |   await checkTabular();
  1093 | 
  1094 |   await page.getByRole('button', { name: /Dark/i }).click();
  1095 |   await expect(page.locator('html')).toHaveAttribute('data-theme', 'dark');
  1096 |   await checkTabular();
  1097 | });
  1098 | 
```