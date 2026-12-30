# Verification bug fixes: FR 5413034

Source implementation for the nine issues in the 2026-12-23 version-2 review,
plus Sentinel outage follow-up #5544719.
SDK baseline: `12c3b1a`; UFM baseline: `708db1cec8`.
Both isolated branches are named `issue-5539233/verification-bugs`.

## Implementation

| Redmine | SDK changes | UFM changes |
| --- | --- | --- |
| 5539233 | Name the stale handoff in preflight errors; retain fail-closed authority checks; guarded lifecycle cleanup | Post-delete handoff cleanup; supported recovery for older leftovers |
| 5539235 | Per-path error suppression with failure accounting; incomplete import metric, `/ready` details, waiter/subscriber diagnostics. Wait timeout is opt-in (1–86400 seconds), zero waits indefinitely | Existing non-root sidecar policy retained |
| 5539237 | Shared lifecycle CLI; plugin pre-delete stop/wait hooks | UFM pre-delete stop/wait hook; enough default grace for app and final save |
| 5539239 | Named handoff reads for Redis; adapter exposes labels; report bootstrap command | Named runtime Redis ConfigMap permissions and report bootstrap; bounded hook-only create privilege |
| 5539240 | Coherent transactional Redis body/metadata reads with pre-fetch format guard | Consume matching SDK image |
| 5539243 | Plugin uninstall/removed-entry hooks; claimant-prefix CAS cleanup; disabled owners and saved data retained; manual recovery | No direct change |
| 5539270 | No direct change | Trap SIGTERM and Linux image-declared RTMIN+3 through the same stop function |
| 5539271 | Explicit `retiredExports` required before claim release or manifest retirement; uncertain activation acknowledgements are reconciled before claim rollback; restart/reload/last-export cases tested | `stateMirror.retiredExports` passthrough and validation |
| 5539274 | Restore log reports existing-state reuse; retention and claim recovery documentation | Clean-start steps for both backends, stale-handoff recovery, chart NOTES and troubleshooting documentation |
| 5544719 | Explicit Sentinel connect/read timeouts; context-local progress before discovery attempts without extra retries; separate master/Sentinel authentication and TLS retained | Consume matching SDK image; no UFM source change |

The guard covers export names only. A replacement classifier that keeps an
export but omits a member can still remove files from consumer views. Review
member coverage before takeover. This remains a limitation of #5539271.

The export-retirement policy is explicit authorization: removing an existing export
without listing it in `retiredExports` is refused. Intentional retirement still
empties consumer views; already-synchronized readiness remains latched. Missing
unreadable files keep manifests incomplete and never authorize consumer deletion.

## Integration

Build and publish the new StateMirror `2.0.0-2` image before installing these charts.
The UFM chart pins that upcoming version. The plugin chart version is `1.0.0-5`;
set its `stateMirror.image.tag` to the matching image. No images have been built,
published or deployed by this change. Existing source checkouts were left intact.

Hooks require ordinary Helm hook execution: `--no-hooks` bypasses shutdown and
cleanup protection. Configure Helm timeout above the pod grace period plus hook
overhead. Plugin entry removal must retain the deployment ID, backend and hook
image settings for that upgrade. See both chart READMEs for failure recovery.

## Automated validation

- SDK: full pytest suite **1,788 passed, four skipped**; focused lifecycle, claimant cleanup, wire, readiness,
  retirement and upgrade regressions; Ruff 0.6.9 lint/format.
- Plugin chart: seventeen lifecycle/render tests; all 66 existing validation checks;
  Helm lint; rendered classifiers also exercised by SDK publisher tests.
- UFM: 156 tests passed, two Linux realtime-signal cases skipped, across lifecycle,
  classifier/sharing/watchdog rendering, handoff/init, skeleton-upgrade and Docker
  configuration suites. SDK imports were enabled against the paired checkout.
- `bash -n docker_ubuntu/docker_init.sh` and both repositories' `git diff --check`.
- Five review roles completed; findings about ConfigMap conflict protection,
  controller-convergence waiting and failed pre-upgrade recovery were addressed.

The Mac cannot execute the Linux inotify cases. Its native watchdog extension
crashed in an existing FSEvents test, so the final SDK run uses an isolated test
environment without that extension. Linux CI must run those skipped cases.

A broader run of two existing Docker/Infra shell suites had 41 failures and 64
passes. The same suites against unmodified `origin/master` script sources produce
exactly 41 failures and 64 passes: these require GNU/Linux shell tools unavailable
on this Mac (`timeout`, GNU `getopt`, Bash lowercase expansion). They are not
claimed as passing verification of this change.

## Required cluster checks before release

Use a disposable namespace and back up state before the destructive cases.
Run with pinned image digests and chart packages on both ConfigMap and Redis/Valkey:

1. Install, write state, upgrade, uninstall, reinstall and upgrade again. Cover
   retained backend, different backend and recreated Redis. Confirm stale-handoff
   recovery works without bypassing checks on an active transaction.
2. Make the application write during graceful stop. Uninstall with hooks enabled;
   verify final-scan completion occurs before access disappears and that checksums
   restore on reinstall. Capture actual UFM stop signal and service-stop duration.
3. Install plugin A, uninstall it, and let plugin B claim the same path. Repeat by
   removing A through upgrade. Confirm disabled entries and other releases keep
   their claims; simulate backend failure and follow documented hook recovery.
4. Create an unreadable shared file and start a required consumer. Confirm named
   diagnostics, incomplete metrics, retained view files and successful recovery
   after permissions are repaired.
5. Exercise Redis concurrent reads/writes and confirm no false integrity errors.
   Verify runtime named ConfigMap permissions with live authorization checks.
6. Try a smaller classifier on restart and reload: confirm claims, epoch and views
   survive refusal. Explicitly retire an export and confirm intentional deletion.
7. Follow each backend's clean-start instructions and confirm bootstrap rather
   than restore. Verify metadata and state of another deployment remain intact.

8. Repeat #5544719's plugin-only Redis/Sentinel network cut for at least 85 seconds
   while an imported export changes. Confirm `/healthz` remains 200, restart count
   is unchanged, existing view files survive and synchronization catches up after
   reconnect. Include authenticated/TLS Sentinel where deployed. Capture previous
   container logs, lastState.terminated reason, signal and timestamps, kubelet
   kill and grace-period messages, and node OOM logs for each exit 137.
   Keep #5544719 open until these checks run because
   the later short-lived restarts in the report remain unexplained until verified.

No cluster tests or external manual publication were performed in this workspace.
