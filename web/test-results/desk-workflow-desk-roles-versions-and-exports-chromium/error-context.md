# Instructions

- Following Playwright test failed.
- Explain why, be concise, respect Playwright best practices.
- Provide a snippet of code with the fix, if possible.

# Test info

- Name: desk-workflow.spec.ts >> desk_roles_versions_and_exports
- Location: e2e\desk-workflow.spec.ts:866:1

# Error details

```
Error: page.goto: net::ERR_CONNECTION_REFUSED at http://127.0.0.1:4173/
Call log:
  - navigating to "http://127.0.0.1:4173/", waiting until "load"

```

# Test source

```ts
  770 |         schema_version: 'desk-export/1',
  771 |         historical_policy: false,
  772 |         current_policy_id: POL_V2_ID,
  773 |         actor_id: actor.user_id ?? CHECKER_ID,
  774 |         actor_role: actor.role,
  775 |         idempotency_key: idemKey,
  776 |         replayed: false,
  777 |         status_code: 201,
  778 |         files: ['policy.csv', 'policy.json', 'calls.csv', 'calls.json', 'manifest.json'],
  779 |         manifest: {
  780 |           schema_version: 'desk-export/1',
  781 |           package_kind: 'approved_batch',
  782 |           batch_id: BATCH_ID,
  783 |           policy_id: POL_V2_ID,
  784 |           policy_version: 2,
  785 |           call_snapshot_id: body.call_snapshot_id,
  786 |           files: [
  787 |             { filename: 'policy.csv', byte_count: 256, sha256: SHA_POLICY_CSV },
  788 |             { filename: 'policy.json', byte_count: 612, sha256: SHA_POLICY_JSON },
  789 |             { filename: 'calls.csv', byte_count: 412, sha256: SHA_CALLS_CSV },
  790 |             { filename: 'calls.json', byte_count: 1024, sha256: SHA_CALLS_JSON },
  791 |           ],
  792 |         },
  793 |         audit_event_ids: ['eeeeeeee-eeee-4eee-8eee-eeeeeeeeee92'],
  794 |         created_at: '2026-12-11T09:35:00Z',
  795 |       };
  796 |       await route.fulfill({ status: 201, contentType: 'application/json', body: JSON.stringify(receipt) });
  797 |       return;
  798 |     }
  799 | 
  800 |     const dlMatch = subPath.match(/^\/exports\/([^/]+)\/files\/([^/]+)$/);
  801 |     if (dlMatch && method === 'GET') {
  802 |       const filename = decodeURIComponent(dlMatch[2]);
  803 |       await route.fulfill({
  804 |         status: 200,
  805 |         contentType: filename.endsWith('.csv') ? 'text/csv; charset=utf-8' : 'application/json',
  806 |         headers: {
  807 |           'Content-Disposition': `attachment; filename="${filename}"`,
  808 |           'X-Export-Sha256': SHA_POLICY_CSV,
  809 |         },
  810 |         body: filename.endsWith('.csv') ? 'schema_version,ticker\ndesk-export/1,HBS\n' : '{"schema_version":"desk-export/1"}',
  811 |       });
  812 |       return;
  813 |     }
  814 | 
  815 |     if (subPath === '/policies' && method === 'GET') {
  816 |       await route.fulfill({
  817 |         status: 200,
  818 |         contentType: 'application/json',
  819 |         body: JSON.stringify({
  820 |           items: state.policies,
  821 |           next_cursor: null,
  822 |           limit: 100,
  823 |           workspace_id: wsId,
  824 |         }),
  825 |       });
  826 |       return;
  827 |     }
  828 | 
  829 |     const polSnapMatch = subPath.match(/^\/policies\/([^/]+)$/);
  830 |     if (polSnapMatch && method === 'GET') {
  831 |       const pid = polSnapMatch[1];
  832 |       const version = state.policies.find((p) => p.id === pid);
  833 |       await route.fulfill({
  834 |         status: 200,
  835 |         contentType: 'application/json',
  836 |         body: JSON.stringify({
  837 |           version: version ?? state.policies[0],
  838 |           items: state.policyItemsByPolicy[pid] ?? [],
  839 |         }),
  840 |       });
  841 |       return;
  842 |     }
  843 | 
  844 |     if (subPath === '/audit' && method === 'GET') {
  845 |       const cursor = url.searchParams.get('cursor');
  846 |       const offset = cursor === 'page2' ? 2 : 0;
  847 |       const pageItems = state.auditEvents.slice(offset, offset + 2);
  848 |       const nextCursor = offset + 2 < state.auditEvents.length ? 'page2' : null;
  849 |       await route.fulfill({
  850 |         status: 200,
  851 |         contentType: 'application/json',
  852 |         body: JSON.stringify({
  853 |           items: pageItems,
  854 |           next_cursor: nextCursor,
  855 |           limit: 2,
  856 |           workspace_id: wsId,
  857 |         }),
  858 |       });
  859 |       return;
  860 |     }
  861 | 
  862 |     await route.fulfill({ status: 404, contentType: 'application/json', body: JSON.stringify({ detail: 'Unknown endpoint' }) });
  863 |   });
  864 | }
  865 | 
  866 | test('desk_roles_versions_and_exports', async ({ page }) => {
  867 |   const state = createInitialState();
  868 |   await installDeskMocks(page, state);
  869 | 
> 870 |   await page.goto('/');
      |              ^ Error: page.goto: net::ERR_CONNECTION_REFUSED at http://127.0.0.1:4173/
  871 |   // Wait for bundle to finish loading
  872 |   await expect(page.locator('.topbar')).toBeVisible();
  873 | 
  874 |   // Navigate to DESK via sidebar
  875 |   await page.locator('.sidebar button[title="Risk Desk [DESK]"]').click();
  876 | 
  877 |   // Anonymous visitor sees all three panels, demo credentials, reset notice, and read-only guard
  878 |   await expect(page.locator('[data-panel-id="proposals"]')).toBeVisible();
  879 |   await expect(page.locator('[data-panel-id="calls"]')).toBeVisible();
  880 |   await expect(page.locator('[data-panel-id="audit"]')).toBeVisible();
  881 |   await expect(page.getByText(/Nightly at 00:17 ICT/i)).toBeVisible();
  882 |   await expect(page.getByText(MAKER_EMAIL)).toBeVisible();
  883 |   await expect(page.getByText(CHECKER_EMAIL)).toBeVisible();
  884 | 
  885 |   // Visitor cannot decide
  886 |   const proposalsPanel = page.locator('[data-panel-id="proposals"]');
  887 |   await expect(proposalsPanel.getByText(/Read-only visitor/i)).toBeVisible();
  888 |   await expect(proposalsPanel.getByRole('button', { name: /^Approve$/i })).toHaveCount(0);
  889 | 
  890 |   // Check HBS regulatory details, source link, null p_ineligible as Unavailable, and evidence date
  891 |   const hbsRow = proposalsPanel.locator('tr', { hasText: 'HBS' });
  892 |   await expect(hbsRow).toContainText('40%');
  893 |   await expect(hbsRow).toContainText('0%');
  894 |   await expect(hbsRow).toContainText(/Unavailable/i);
  895 |   await expect(hbsRow).toContainText('2026-12-11');
  896 |   const regLink = hbsRow.locator('a[href="https://hnx.vn/hbs"]');
  897 |   await expect(regLink).toBeVisible();
  898 | 
  899 |   // CALL panel: synthetic book, approved v1, 0.68 -> 0.75555556, VND 25,000,000 shortfall, DATA_MISSING group
  900 |   const callPanel = page.locator('[data-panel-id="calls"]');
  901 |   await expect(callPanel).toContainText(/Synthetic Book/i);
  902 |   await expect(callPanel).toContainText(/Policy v1/i);
  903 |   await expect(callPanel).toContainText('0.68');
  904 |   await expect(callPanel).toContainText('0.75555556');
  905 |   await expect(callPanel).toContainText('25,000,000');
  906 |   await expect(callPanel).toContainText('ACC-MISS');
  907 |   await expect(callPanel).toContainText('DATA_MISSING');
  908 | 
  909 |   // Sign in as Maker using DeskLogin
  910 |   await page.getByRole('button', { name: /Sign In as Maker/i }).click();
  911 |   await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/MAKER/i);
  912 |   expect(state.restTableRequests).toEqual([]);
  913 | 
  914 |   // Maker cannot submit empty/whitespace override reason on AAA
  915 |   const aaaRow = proposalsPanel.locator('tr', { hasText: 'AAA' });
  916 |   await aaaRow.getByRole('button', { name: /Override/i }).click();
  917 |   await proposalsPanel.getByLabel(/Override Ratio/i).selectOption('30');
  918 |   await proposalsPanel.getByLabel(/Override Reason/i).fill('   ');
  919 |   await proposalsPanel.getByRole('button', { name: /Submit Override/i }).click();
  920 |   await expect(proposalsPanel.getByText(/Override reason is required/i)).toBeVisible();
  921 | 
  922 |   // Valid override on AAA (40% -> 30%, reason "liquidity cut")
  923 |   await proposalsPanel.getByLabel(/Override Reason/i).fill('liquidity cut');
  924 |   await proposalsPanel.getByRole('button', { name: /Submit Override/i }).click();
  925 |   await expect(aaaRow).toContainText('liquidity cut');
  926 |   await expect(aaaRow).toContainText(/decided/i);
  927 | 
  928 |   // Approve HBS regulatory removal
  929 |   await hbsRow.getByRole('button', { name: /^Approve$/i }).click();
  930 |   await expect(hbsRow).toContainText(/decided/i);
  931 | 
  932 |   // Create and submit batch as Maker
  933 |   await proposalsPanel.getByRole('button', { name: /Create Batch/i }).click();
  934 |   await expect(proposalsPanel).toContainText(/draft/i);
  935 |   await proposalsPanel.getByRole('button', { name: /Submit Batch/i }).click();
  936 |   await expect(proposalsPanel).toContainText(/submitted/i);
  937 | 
  938 |   // Maker cannot approve/reject own submitted batch; Policy export is NOT enabled while pending
  939 |   await expect(proposalsPanel.getByRole('button', { name: /Approve Batch/i })).toHaveCount(0);
  940 |   const policyExportBtnPending = proposalsPanel.getByRole('button', { name: /Export Policy/i });
  941 |   if ((await policyExportBtnPending.count()) > 0) {
  942 |     await expect(policyExportBtnPending).toBeDisabled();
  943 |   }
  944 | 
  945 |   // Pending v2 batch does NOT relabel CALL as v2
  946 |   await expect(callPanel).toContainText(/Policy v1/i);
  947 |   await expect(callPanel).not.toContainText(/Policy v2/i);
  948 | 
  949 |   // Call-only export works while batch is still pending
  950 |   await callPanel.getByRole('button', { name: /Export Call List/i }).click();
  951 |   await expect(callPanel).toContainText(SHA_CALLS_CSV.slice(0, 16));
  952 |   await expect(callPanel.getByRole('button', { name: /calls\.csv/i })).toBeVisible();
  953 | 
  954 |   // Sign out Maker and sign in as Checker
  955 |   await page.getByRole('button', { name: /Sign Out/i }).click();
  956 |   await page.getByRole('button', { name: /Sign In as Checker/i }).click();
  957 |   await expect(page.locator('[data-testid="desk-role-badge"]')).toContainText(/CHECKER/i);
  958 | 
  959 |   // Checker approves the submitted batch -> Policy v2
  960 |   await proposalsPanel.getByRole('button', { name: /Approve Batch/i }).click();
  961 | 
  962 |   // CALL shows recomputing until matching v2 snapshot arrives
  963 |   await expect(callPanel).toContainText(/Recomputing/i);
  964 |   // Trigger refresh / poll to get the v2 ready snapshot
  965 |   await callPanel.getByRole('button', { name: /Refresh/i }).click();
  966 |   await expect(callPanel).toContainText(/Policy v2/i);
  967 |   await expect(callPanel).toContainText('88,000,000');
  968 | 
  969 |   // Policy export activates only after checker approval -> exports 5 files with SHA-256 manifest
  970 |   await proposalsPanel.getByRole('button', { name: /Export Policy/i }).click();
```