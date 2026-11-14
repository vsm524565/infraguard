# InfraGuard — Test evidence and reproduction

## 2026-11-14 local tests, developer laptop (Ubuntu)

- tests/test_agent_communication_resilience.sh: **10 passed, 0 failed** — timeouts/return codes, HTTP rejection, signing failure handling, eight collector attempts, runtime continuation/fatal failure.
- tests/test_agent_resilience_integration.sh: **8 passed, 0 failed** — actual temporary Ed25519 key and signature verification, signed heartbeat/diagnostic JSON, mocked HTTP outage and restoration, missing key, critical result, collector failure.
- Bash -n on modified files: **PASS**; git diff --check **PASS**.
- The mocked suites do not demonstrate actual VM outage or queued replay.

~~~bash
# Developer workstation; normal user
cd ~/projects/infraguard
bash -n tests/test_agent_communication_resilience.sh
bash -n tests/test_agent_resilience_integration.sh
bash tests/test_agent_communication_resilience.sh
bash tests/test_agent_resilience_integration.sh
git diff --check
~~~

## 2026-11-12 Master installer acceptance

Six suites totaled **72/72 assertions**: tests/test_master_external_recovery.sh (12), tests/test_master_software_rollback.sh (4), tests/test_master_transaction.sh (23), tests/test_master_installer_integration.sh (22), tests/test_master_download_integrity.sh (5), tests/test_master_bootstrap_integrity.sh (6). Same-version Master upgrade, receiver HTTP 200, and eight persisted categories were observed in lab.

~~~bash
# Developer workstation; normal user, from newer laptop checkout only
cd ~/projects/infraguard
for test in tests/test_master_external_recovery.sh \
  tests/test_master_software_rollback.sh \
  tests/test_master_transaction.sh \
  tests/test_master_installer_integration.sh \
  tests/test_master_download_integrity.sh \
  tests/test_master_bootstrap_integrity.sh; do
    bash "$test" || exit 1
done
~~~

## Pending verification

Existing Agent regression suites: test_agent_endpoint.sh, test_agent_transaction.sh, test_agent_installer_lifecycle.sh, test_agent_installer_integration.sh, test_agent_external_recovery.sh. No fresh seven-suite aggregate results were provided. Live patched-Agent Master outage/recovery, packaging dependency completeness, and retention are pending. Do not claim full release acceptance.
