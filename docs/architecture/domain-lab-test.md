# Domain monitoring: lab test plan

This plan verifies the domain pilot end to end on real machines before release: probe host, Master, Telegram. Every failure is simulated on the probe side, so the live website is never changed. Record the evidence for each step (command output, log lines, Telegram screenshots) in the progress tracker, as for earlier Master releases.

| Machine | Role |
|---|---|
| Lab Master (AlmaLinux 10.2 or Ubuntu) | Master built from this branch, Telegram alerts set up (`sudo infraguard-alerts setup`) |
| Probe host (the local machine) | `domain-monitor/install-probe.sh`. It can reach the Master's port 8080 and the public internet. |

## 1. Master

1. Build and install the Master package from this branch, using the normal Master install. Confirm the installer reports `Prerequisites: OK` and that `jq` is installed. On AlmaLinux minimal it is installed automatically.
2. Run `systemctl status infraguard-master`. Expect it active, with no import error for `domain_bridge` in `journalctl -u infraguard-master`.
3. Run `curl -s http://MASTER:8080/api/v1/health`. Expect `{"status": "ok"}`.

## 2. Probe host

1. Install the probe:

   ```bash
   sudo domain-monitor/install-probe.sh install --master-url http://MASTER:8080 --domain vivekshyamm.com --marker 'Vivek Shyam'
   ```

   Expect the programs, the configuration and key, and `/etc/cron.d/infraguard-domain-probe`. The public key and the registration command are printed.
2. Before registering, wait two minutes. In `journalctl -t infraguard-domain-probe`, expect an ERROR every run: `Master does not accept this probe (403)`. The spool still holds the documents:

   ```bash
   sudo -u infraguard-probe INFRAGUARD_STATE_DIR=/var/lib/infraguard-domain-probe INFRAGUARD_CONFIG_DIR=/etc/infraguard-domain-probe /usr/local/lib/infraguard-domain-probe/domain-dispatch.sh status
   ```

   Expect `spool.documents` greater than 0.
3. Copy the public key to the Master (the configuration directory is 0750, so read it with `sudo cat /etc/infraguard-domain-probe/domain-probe.pub`, or copy the key the installer printed). Put it where `infraguard-master` can read it, such as `/tmp`, and run the printed `domain-probes.sh add …` command there as `infraguard-master`.
4. At the next minute, expect the kept documents to be delivered, the errors to stop, and the spool to be empty.

## 3. Acceptance checks on the Master

Read the state with `sudo -u infraguard-master /usr/local/lib/infraguard-master/master/domain-backend.sh list`, and `show vivekshyamm.com` for detail. Run them from a directory `infraguard-master` can enter, such as `/tmp`, or `sudo` prints a warning before the JSON.

| Check | How | Expected |
|---|---|---|
| Apex up, www TLS issue | Normal operation | `primary.status` UP. `endpoint_issues` includes www `tls` FAIL with hostname mismatch evidence. `freshness` fresh. |
| Hourly and daily checks | Wait past :00, :15 and :30, and 09:00 in the probe's timezone | `tls`, `http`, `mail_dns` and `registration` appear in `show` with their own slot and `next_due`. |
| Three failed slots | On the probe, set `marker` in `domains.json` to text the page lacks, such as `lab-test-missing-marker` | After 3 minutes, one availability incident and one Telegram message: `[DOMAIN] vivekshyamm.com is DOWN … marker is missing`. No second message on minute 4. |
| Recovery | Restore the marker | At the next minute, primary is UP, the incident is in `incidents.recent` with `recovered`, and a Telegram message says `… is UP again …`. |
| Stale probe | Comment out the job line in `/etc/cron.d/infraguard-domain-probe` for 6 minutes | `freshness` stale, with the last outcome and slot unchanged. Restore the line and it is fresh again. The first run after it logs one WARN per check for the slots that were not run, and runs only the newest. |
| Master unavailable | `systemctl stop infraguard-master` for 3 minutes | The probe logs `delivery unavailable` (INFO with `-v`). The spool grows. After `systemctl start`, the backlog is delivered oldest first and the spool empties. Because it arrives in order, no slot is marked `late`. That only happens when an older slot arrives after a newer one. |
| Replay | Re-send one spooled document twice with `domain-submit.py` | `duplicate`. No new incident transitions. |
| Registration Unknown | On the probe, add a `127.0.0.1 rdap.verisign.com` line to `/etc/hosts` until the 09:00 run, then remove it | `expiry.registration.outcome` UNKNOWN, with `checked_at`. Primary stays UP. |
| Silence | During an outage, write `{"silences": [{"agent_id": "*", "until": "<UTC time 10 min ahead>"}]}` to `/var/lib/infraguard-master/alerts/silences.json` as `infraguard-master` | No Telegram message until the silence ends, then one. |

## 4. Housekeeping evidence

- **Permissions:**
  - `ls -l /etc/infraguard-domain-probe`: the key is 0600 and owned by `infraguard-probe`.
  - `ls -ld /var/lib/infraguard-master/domain`: not world-readable.
- **SELinux (AlmaLinux):** `ausearch -m avc -ts recent` is empty.
- **Sizes after 24 hours:** `du -sh /var/lib/infraguard-master/domain` and `/var/lib/infraguard-domain-probe`. Compare them with the about 7 MB a day estimate.
- **Uninstall:** `sudo domain-monitor/install-probe.sh uninstall` removes the cron entry and programs and keeps the configuration and key.
