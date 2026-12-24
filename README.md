# Calendar Migrator

This Python tool merges Mac Calendar exports into the **existing primary Google calendar** of the account that signs in. Sources may be iCloud or Google calendars. By default each source gets a named Google event label with its exported RGB color. An optional [color map](#change-colors-after-a-migration) lets multiple files share a named color. Existing primary events from the identified primary export are recolored in place, not copied. Other existing events and labels are preserved. Nothing is deleted. Keep backups of all calendars, especially the destination, before starting.

## 1. Set up locally

Clone the repository and open Terminal in the project directory. Use Python 3.11 or newer. Keep this folder private. Run all commands from this same directory.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
mkdir -p exports
```

In a new Terminal session, return to this directory and run `source .venv/bin/activate` again.

## 2. Get one .ics file per calendar

**On a Mac** open Calendar with the source accounts fully synced. Select the first calendar in the sidebar, choose **File → Export → Export**, and save the .ics file in `exports/`. Repeat for every source using unique filenames. A Calendar Archive (.icbu) won't work. Apple’s [export instructions](https://support.apple.com/guide/calendar/import-or-export-calendars-icl1023/mac) cover this step.

**Optional bulk download for iCloud** works without a Mac for calendars actually stored in iCloud. Start with an empty exports folder. Have the account owner create a temporary [Apple app-specific password](https://support.apple.com/en-us/102654). Use it only at the local password prompt and revoke it after the download. Never enter the normal Apple password. The optional script reads calendar data over CalDAV. It does not write to Apple or save the password.

```sh
python -m pip install 'caldav>=3.7,<4'
python icloud_export.py
```

Choose calendar numbers or type ALL. Check for missing calendars, subscriptions or old events. Add exports from other providers separately if needed. Do not include two exports of the same calendar.

## 3. Preview offline

Use the calendar owner’s home time zone in every command. America/Los_Angeles is an example. This interprets times that have no zone. The destination calendar time zone is not changed. Explicit time zones are respected.

```sh
python merge.py preview --tz America/Los_Angeles
open preview.html
```

On other systems open preview.html in a browser. The local page shows colors, counts and warnings without listing event titles. The Apple color comes from X-APPLE-CALENDAR-COLOR or a hex COLOR value. The last two digits of an eight-digit RGBA value represent opacity and are dropped. If a color is missing, edit the corresponding value in colors.json to a six-digit hex color such as `"#4285F4"`. You can override any color before import. Run preview again. Fix all blocking errors before continuing. The mapping is keyed by filename and persists across runs.

### Resolving participant email addresses

Guests and organizers without usable email addresses appear at the end of the copied event description, with their role, name (or original identifier if unnamed), and RSVP status when present. Existing notes are preserved. Anyone able to read the description can see these details. Other guests with usable addresses stay in the Google guest list. Existing primary-calendar events are only recolored.

No manual edits are needed. Optional overrides in participant-review.json still work. A confirmed email address restores normal guest or organizer handling. LOCAL_ONLY keeps the entry off Google entirely. Keep this file private and leave it unchanged after sampling.

### Empty recurring series

When every date in a series is excluded, the importer reports **Empty recurring series — safely skipped**. The check includes the original start, recurrence rules, extra dates and exclusions. Even one remaining appointment, including a past appointment, keeps the series eligible. Unsupported rules or inconclusive scans stay eligible. Edited occurrences continue through import and verification independently.

The original plan fingerprint and reviewed exclusions remain valid. Empty masters require no Google write or verification. Existing Google records are left untouched. After an older import finishes, run `verify` with the same source, time zone and exclusion settings to refresh `failed-events.json`. Historical error logs remain intact. Use `errors --unresolved` for current failures. The read-only `diagnose` command also separates empty series in older reports.

### Reviewing incomplete series

The preview lists every blocker. Open `series-review.json` locally to see handled and blocked series by filename and UID. Keep this report private. Exact duplicate components collapse to one. If the export contains only individual exceptions, the script preserves active dated occurrences as standalone events and skips cancelled ones. Missing dates in the original series cannot be reconstructed. Check these against the source before applying. Existing primary-calendar matches still receive only a color change. Conflicting masters, ambiguous exceptions, and unsupported ranges block the import for review.

A fixed whole-hour offset such as GMT-0700 is interpreted as UTC−07:00 year-round (IANA Etc/GMT+7). It does not follow Los Angeles daylight saving changes. Check any such repeating events in the sample.

## 4. Authorize Google once you like the preview

1. Follow the project setup in the [Google Calendar Python quickstart](https://developers.google.com/workspace/calendar/api/quickstart/python). Create or select a Google Cloud project and enable the Google Calendar API.
2. In Google Auth Platform, configure Branding and Audience. For a personal Google account, use External in Testing and add the destination account as a test user. In Data Access, add both scopes: `https://www.googleapis.com/auth/calendar.calendars` and `https://www.googleapis.com/auth/calendar.events.owned`. These allow calendar metadata and owned-event changes. The previous app-created scope is insufficient. The script targets only the signed-in primary calendar.
3. Under Clients, create an OAuth client of type **Desktop app**. Download its JSON as `credentials.json` beside merge.py. Use your own client configuration. No service account or API key is needed. Skip Google's sample code.
4. At sign-in choose the intended destination account. Each online run asks for sign-in again. The tool does not save an OAuth token to disk.

### Calendar owner on private meeting copies

Use `--include-owner` with sample and apply if the destination account is missing from the organizer and attendees of imported meetings. Google can reject those copies with participantIsNeitherOrganizerNorAttendee. The flag adds the primary calendar email as an unanswered attendee when absent. The original organizer and guest addresses are retained. An iCloud address for the same person may therefore appear alongside their Google address. Existing primary events and already imported copies do not receive new attendees. The script prints the count before confirmation. Keep destination.json and the original inputs when resuming a partial sample. Check the sample in Google before applying.

### Read-only Google matching audit

Run `python merge.py audit --tz America/Los_Angeles --primary-source 'Personal.ics'` with the appropriate filename. The audit signs in using the same permissions as sample, reads Google data, and prints aggregate matching counts. It never writes to Google or creates destination.json. It refreshes local preview and review files. Check the account shown locally. Keep matching-review.json private because it lists affected event titles, times and IDs. The record field is the local migration identifier. The audit distinguishes missing UIDs, mismatched recurring occurrences, ambiguous matches and other source overlaps. Sample and apply block on unresolved records by default.

To leave reviewed records out of the migration, first inspect matching-review.json locally. A UID overlap does not guarantee identical event details. If you accept excluding every listed record, run `cp -i matching-review.json skip-reviewed.json` and add `--skip-reviewed` to sample, apply and verify. Keep the copy unchanged. Each run checks the current issues against that file before making Google changes. Any difference blocks the run. Verification covers only eligible records. A skipped occurrence can still inherit the label of a recolored series. Keep the source exports for manual reconciliation. To audit again after starting a migration with exclusions, use the same flag.

## 5. Identify the primary source, sample, then finish

In Google Calendar settings, find the primary calendar (its Calendar ID normally equals the account email). Identify its exact export filename. On every online run select one of the following options:

- If the primary calendar is in the exports, use `--primary-source "filename.ics"`. The script matches its events by iCalendar UID and, for edited occurrences, original recurrence date. It changes only the event label, leaving existing details, participants and recurrence intact. If it cannot uniquely match an event, it blocks the import before writes.
- If the primary calendar was NOT exported, use `--primary-not-exported` instead. Existing events are left alone. The script blocks if an imported UID overlaps an existing primary event; resolve overlaps before proceeding. This is UID-based, not fuzzy duplicate detection. Copies with different UIDs may still duplicate existing events.

Example (replace the filename and timezone):

```sh
python merge.py sample --tz America/Los_Angeles --primary-source "Personal.ics"
```

After signing in, the script displays the actual primary calendar ID and proposed action counts. Confirm that you selected the intended account. Typing IMPORT makes real changes: it adds missing labels (preserving the existing ones) and copies or recolors one record per source, preferring a record with attendees. A record can be a whole recurring series. Existing events outside the identified primary export are never intentionally edited. Events in the identified export may change color.

Check the primary calendar in [Google Calendar on the web](https://calendar.google.com/). Hide other source calendars while comparing colors, event counts, recurrence, invitations, privacy, and reminders. Keep the sample events in place. Do not delete or clear your primary calendar.

```sh
python merge.py apply --tz America/Los_Angeles --primary-source "Personal.ics"
python merge.py verify --tz America/Los_Angeles --primary-source "Personal.ics"
```

Use `--primary-not-exported` instead in both commands if appropriate. Apply fills in the rest using stable event IDs, and verify checks IDs and event labels. If a run stops, keep destination.json, filenames, exports, colors, primary-source selection, time zone, and Google account unchanged. Do not run simultaneous imports or change calendar labels during import. The destination account is locked in destination.json after the first confirmed run. The script only patches labels and uses conditional requests to protect against concurrent modifications. If a conditional write fails, inspect the calendar before retrying.

**Switching from an older version that created a secondary calendar**

Start in a fresh directory. Copy your exports and (if applicable) colors.json and credentials.json. Do NOT copy destination.json from a previous secondary-calendar import. If you already imported a secondary calendar, it is not automatically removed or modified.

## Change colors after a migration

Keep the original exports, filenames, `colors.json`, review decisions and `destination.json` intact. The optional `color-map.json` applies after the original migration plan is checked. Without a map, the importer keeps its original behavior.

### 1. Generate a starter map offline

```sh
python merge.py color-init
```

This creates `color-map.json` once, with one entry per export. It uses the saved color in `colors.json` when available. Otherwise it reads just the calendar header, stopping before any events. No time zone or Google sign-in is needed. Use `--folder` to select a different export directory. Names are suggestions based on hue. Identical hex values share a name. Edit the names, hex codes and filename assignments locally. For example, two files can share Orange even if one export used a different color.

```json
{
  "colors": {
    "Orange": "#FF7537",
    "Purple": "#CB30E0"
  },
  "files": {
    "Personal.ics": "Orange",
    "Travel.ics": "Orange",
    "foo.ics": null,
    "Community.ics": "Purple"
  }
}
```

Use exact filenames and unique names of 1–50 characters. The file assignment wins over the original color. Delete a file's entry to keep its original mapping. There are no per-event settings. If a different Google label already uses the requested name, choose a distinct name. Existing unused labels remain available in Google. A renamed color creates a new label. Changing the hex for a shared name changes all its mapped files together.

### Remove event colors for selected files

Set the filename to JSON `null` without quotes, as shown for `foo.ics`. This removes any event color override on eligible matches from that file, even if someone changed the color after import. Those events follow the destination calendar's default. Future imports from that file also omit the override. Omitting the filename entirely keeps the original source mapping. Shared palette entries and the calendar's own color are left intact.

Use `--clear-only` to ignore other pending color changes. Substitute your original source and flags as described below.

```sh
python merge.py color-audit --clear-only --tz America/Los_Angeles --primary-source 'Personal.ics' --skip-reviewed
python merge.py color-fix --clear-only --tz America/Los_Angeles --primary-source 'Personal.ics' --skip-reviewed
```

Review the **clear color** count before confirming with `RECOLOR`. Without `--clear-only`, these commands process both the null assignments and the other color mappings.

### 2. Scan and investigate

Substitute your original primary export and time zone. Omit `--skip-reviewed` if you did not use it. Use `--primary-not-exported` if appropriate.

```sh
python merge.py color-audit --tz America/Los_Angeles --primary-source 'Personal.ics' --skip-reviewed
python merge.py color-find
```

The audit requests read-only access to the original account. It reads the entire live primary calendar across all pages and dates, including records outside the migration plan. Recurring series are checked through the master and returned exceptions. Ordinary repeats inherit their series label. The audit checks Google label IDs and their RGB definitions, plus names for mapped labels. It cannot determine how a phone renders colors.

The private local `color-audit.json` includes titles, starts, Google IDs, source evidence, current and expected labels, and status. Keep it private. The optional `color-find` command searches that snapshot by title offline. It also shows other files with the same source UID. A label name or a similar title alone never establishes the source. If the export itself puts the appointment in an unexpected file, investigate before repairing. A file mapping applies to all eligible records from that file.

### Inspect a specific event and its parent

Use the existing `color-audit.json` and `destination.json` from the migration folder. No fresh audit is needed. Run one of these commands.

```sh
python merge.py color-inspect
python merge.py color-inspect --unknown
```

The first command prompts for a title or substring locally. Pick a record by number if several match. The second inspects every record marked `unknown source` in the last audit. Use `--folder` if the original exports are outside `exports/`. Neither command needs a time zone, primary filename or reviewed-exclusion flags.

Choose the original Google account. The command checks the account before requesting any event, uses read-only access and leaves files unchanged. It retrieves each selected Google record by ID and follows its live parent link if present. Output includes the original occurrence time when available, the parent start, recurrence rules, color information, migration metadata and matching export filenames. It compares the Google iCalUID, stored source UID hash and deterministic master ID with local exports. A title-only match is a hint and cannot establish a source. A missing parent link alone does not prove an event was detached. The selected record could itself be a series master.

The output is private. It can include titles, dates, rules and filenames, but omits raw Google IDs, UIDs, hashes, descriptions and attendees. Search covers the audit snapshot, so ordinary repetitions may appear only under the series master. If a record is unavailable, refresh the audit before drawing conclusions.

### 3. Repair and verify

```sh
python merge.py color-fix --tz America/Los_Angeles --primary-source 'Personal.ics' --skip-reviewed
```

This scans again and prompts for `RECOLOR` before writing. A new map with new labels can require a write for every mapped event even if its RGB already matches. The command saves a private `color-before-*.json` snapshot before writes. This is a reference, with no automatic rollback. It updates label definitions and patches only event labels, without creating events or sending guest updates. It checks all live records again, replacing the audit report. Rerun after interruption to work on remaining mismatches. Use `--threads` to adjust concurrent event writes.

Unknown or ambiguous sources, conflicting metadata, exclusions and special Google event types such as Gmail events are reported separately and left alone. The tool refuses to change a shared label definition when that would affect protected or unmatched records. A successful repair covers eligible matches only. Use the ordinary `verify` command separately to check for missing planned records. Preview, import, verification and diagnosis also use the map, so keep it alongside the migration state. Use `color-fix` for an existing import instead of rerunning `apply`.

## Limits and recovery

- For sources other than the identified primary export, this is a one-time copy. Meetings use Google's [private-copy import](https://developers.google.com/workspace/calendar/api/v3/reference/events/import). The tool sends exported guest and organizer addresses to Google, along with names, supported RSVP values, optional status and resource flags when available. It uses a separate stable iCalUID per copied record so each copy is independent. It does not issue fresh invitations. Ongoing invitation updates, attachments and conference metadata do not migrate. Keep the originals for live meetings. Review who can see the destination calendar before copying guest details.
- The tool checks returned guest and organizer addresses and reports changed RSVP values. Google may normalize names or statuses. Conflicting records for the same guest email block preview for review. Moved occurrences inherit the series guest list when no attendees are specified. The sample prioritizes guests and may include a whole series. If a previous version already wrote a sample, keep destination.json and do not force a new plan. The old sample needs review before continuing. Plain URLs are added to the description. Check the destination calendar’s sharing settings before copying sensitive material.
- Each source gets one of up to [200 custom Google labels](https://developers.google.com/workspace/calendar/api/guides/labels). Names are limited to 50 characters. Duplicate names get a number, including collisions with existing label names. Existing labels count toward the limit. Google must return the expected labels or the import stops.
- The preview counts one record per series plus separate edited occurrences. Moved exceptions become independent events and the original occurrences are excluded. They will not follow later series changes. Cancelled occurrences are excluded. Unsupported ranges, unrecognized time zones and ambiguous duplicate UIDs within a source can block the import. Identical UIDs in different sources are retained separately unless they overlap existing primary events, in which case the import stops for review. Existing primary recurring exceptions remain attached to their series.
- Basic relative display/audio alarms become up to five popup reminders per event. Unsupported alarms are omitted and counted. Calendar defaults are disabled on copies. Zero-length timed events get one minute. Inspect unusual recurrences, holidays, travel times and reminders manually.
- If Google reports a quota issue, wait and retry with the same files. For verification failures, inspect the primary calendar and retry verify. For an overlap error, inspect the matching source and avoid importing an extra copy; do not delete existing primary events as a workaround.
- There is no automatic rollback. A partial run can be resumed. Do not delete the primary calendar or clear its events to start over. Keep the original exports and state. If you need to undo changes, inspect the imported event IDs and the previous colors first.
- The automated tests use synthetic events and mock services. To run the included offline tests, use `python -m unittest -v`. The optional iCloud test requires caldav.

### Parallel event writes

`apply` and `sample` use up to four worker threads by default. Add `--threads 8` to try eight workers, or `--threads 1` for sequential writes. For example, if your primary export is named Personal.ics, you can run

```sh
python merge.py apply --tz America/Los_Angeles --primary-source 'Personal.ics' --threads 8
```

When resuming, keep your original account, files and flags, including any reviewed exclusions. Changing the worker count leaves the saved plan valid. Wait for the current process to finish or stop it with Ctrl-C and wait for the prompt before starting again. Requests already sent can still complete. A new run checks Google for prior successes before scheduling writes. Never start a second importer alongside the first.

Each worker uses a separate HTTP session. All workers share one sign-in and one rate limiter. The importer spaces Calendar request starts at least 125 ms apart across workers, including retries and readbacks. A rate-limit response pauses all workers, honors a longer `Retry-After` and slows subsequent requests. After every 20 successes the importer reduces the delay toward the original pace. More workers can help when responses are slow. If Google frequently throttles the import, try fewer workers.

The importer updates calendar labels before launching workers and verifies the destination after all workers finish. Updates to an existing series and its exceptions stay in source order. Other writes can finish out of order. The main thread counts completed attempts, updates the progress bar and writes error reports. One event failure does not stop unrelated events. On a fatal error or Ctrl-C, the importer stops scheduling work and waits for active requests to return or time out.

### Network timeouts and rate limits

Calendar reads and writes retry explicit rate limits (HTTP 429 and HTTP 403 with `rateLimitExceeded`, `userRateLimitExceeded` or `quotaExceeded`). The importer waits 1, 2, 4, 8, 16, 32 and 64 seconds plus up to a second of random jitter per retry. A longer Google `Retry-After` takes precedence. The terminal shows the reason and delay without event details. Retry waits count toward elapsed time and ETA. Reads also retry connection errors, timeouts and transient server failures. By default, persistent rate limits or read failures stop the run after seven retries. Authentication and permission rejections do not use this backoff.

For unattended runs, add `--cooldowns 32` to your usual command. After the seven short retries, each affected request gets up to 32 more attempts, spaced 15 minutes apart. This allows eight hours of additional waiting per request, plus any longer delays Google requests. The limit resets for each new request. You can choose a smaller number or use `--cooldowns 0` for the default behavior. This setting can change between runs without changing the saved plan.

During a cooldown the importer pauses on the current operation and prints the wait time. If a lookup after a timed-out write loses connectivity, the same lookup resumes when the wait ends. Press Ctrl-C to stop early. Exhausting all attempts stops the run and leaves the migration resumable. Run `python merge.py errors` to see counts of individual event failures. A network outage that stops the whole run is reported in the terminal separately.

If a connection times out before it opens, the importer can retry directly. When a write may have reached Google, it waits and checks the destination first.

- Recolors and calendar label changes refresh the resource and check for concurrent edits before another conditional write. They allow up to three conditional attempts, each with its own rate-limit handling.
- Ordinary copies are looked up by their stable event ID. A missing event can be retried with the same ID.
- Meeting copies are looked up by their migration iCalUID up to three times. An unconfirmed import is logged and left for final verification while the remaining records continue. This avoids sending another copy while the first request might still complete.

After an interruption, keep the exports, `destination.json` and any `skip-reviewed.json` in place. Once connectivity or quota has recovered, rerun the same apply command with the same account. The importer checks Google again and calculates the remaining writes. No manual progress offset is needed.

### Resuming after HTTP 412

Keep destination.json and all inputs unchanged. Run the same apply command and select the same account. A conditional label write that receives HTTP 412 now refreshes the resource and retries up to twice if safe. A changed identity, cancellation, or competing color change blocks that edit for inspection. For repeated errors, check the operation named in the message. See the progress and recovery notes below. Partial writes from earlier runs remain in Google.

### Gmail-generated events

The importer leaves existing primary events of type fromGmail unchanged, including their current visibility, attendees and color. It reports them separately and checks their presence and identity during verification. This does not exclude ordinary events created in Google Calendar. The saved plan and reviewed exclusions remain compatible with the previous release.

### Progress and failed events

Before confirming an import, check the three counts for the selected records.

- **Already imported** counts verified copies from other calendars.
- **Already correctly colored** counts existing primary events with the expected label, including those recolored in earlier runs.
- **Remaining writes** counts new events and recolors. Their sum is the progress bar total. It excludes calendar label setup, retries and verification reads.

The importer lists preserved Gmail events and existing copies needing review separately. Unresolved matches and reviewed exclusions are outside these counts. Sample shows only the selected sample. Audit and verify show the work remaining for an apply run and make no changes to Google.

### Verification by source

After verification, `sample`, `apply` and `verify` leave a table in the terminal listing every export, even with plain progress or zero pending writes. **Checked** counts the records selected for verification, including previously imported copies and unchanged primary events. **Verified** counts those that passed. **Unresolved** counts the remaining failures. A zero in Checked means the file had no selected records. Reviewed exclusions and empty series are outside these counts. A series master counts once and separately imported edits count individually. Run `verify` with your original migration settings to see the table again without writing to Google.

### Live dashboard

Run `python -m pip install -r requirements.txt` in the active virtual environment after updating. The Rich dashboard appears automatically during interactive sample and apply writes. Use `--plain` to keep the compact progress bar. If either output stream is redirected, the terminal is in dumb mode, or Rich is unavailable, the importer falls back to plain progress. Changing the display does not change the migration plan.

- **Latest successes** shows up to four recent confirmations, newest first. Each row shows the source filename and scheduled start, including the event time zone or an all-day label. On wider screens it also distinguishes imported copies from recolors and previously applied changes confirmed on recheck. A recurring series shows its start. The feed omits titles, guests and failed attempts. The feed itself is transient, but filenames and dates are private. The standard preview and review prompts may still print private information.
- **Sources** lists every export in input order, including files with no pending writes. Counts show attempts versus planned writes for this run. A ! marks provisional errors. The dashboard compacts the metrics when space is tight. Allow one terminal row per export plus nine rows for the live list. If the list is too tall at startup, the full list goes into terminal scrollback, with updates as files finish and a final summary. Enlarge the window to see all rows live.
- **Speed** compares attempts per minute over the last 60 seconds with the average since writes started. The chart shows up to five minutes of throughput in ten-second buckets, newest on the right. ETA and projected local finish time use average speed and include any remaining shared rate-limit pause. They exclude final verification.
- **Workers** shows active, waiting and idle workers, current minimum request spacing, and any long waits. The display refreshes even while workers are in cooldown.
- **Transient** counts retryable problems, including rate limits and conditional write conflicts. **Recovered events** counts distinct successful writes that encountered one or more of those problems. **Write errors** are provisional. Check the final unresolved count after verification, which also checks previously imported events.

Plain progress counts attempts and uses the average speed for ETA. Redirected progress prints every 100 attempts and at the start and finish.

Individual event API rejections, recolor failures and verification mismatches are recorded locally while other events continue. Account, quota, network, service, shared label and input errors can still stop the run. These files contain private calendar details. Do not upload them.

* event-errors.jsonl is a cumulative history with one JSON object per failed record per run. It includes the source, local ID, title, start, operation and error.
* failed-events.json lists only unresolved records after the last completed apply or verify. Sample uses sample-failures.json. An interrupted run can leave a previous report in place. Check the history for the latest errors.
* Exit code 3 means the run finished with unresolved records. Run the same apply command to retry missing copies and unfinished recolors. Existing copies that failed verification are reported for review and never blindly duplicated or overwritten. Keep destination.json, exports and reviewed exclusions unchanged. Explicitly excluded records are separate from the failure report.

### Check failed events against Google without changing anything

Run this from the migration directory in a second Terminal tab, even while an import is running. Substitute the same time zone, source selection, exports folder and flags you used for the migration.

```sh
.venv/bin/python merge.py diagnose --tz America/Los_Angeles --primary-source 'Personal.ics' --skip-reviewed --include-owner
```

- The default is a snapshot of the latest run with logged failures, deduplicated by migration record. If the current run has logged no errors, this can be a previous run. New errors after the snapshot require another check.
- After verification, add `--unresolved` to check only the last completed apply or verify report. That report can be stale during another import.
- Use `--primary-not-exported` if that was the original selection. Omit `--skip-reviewed` or `--include-owner` if you did not use them. Saved additional exclusions are honored automatically.
- Select the original destination account in the browser. This command requests only `calendar.calendars.readonly` and `calendar.events.owned.readonly`. It checks the saved plan and account, then reads paginated primary calendar entries including cancellations. It uses no writer lock and makes no changes to calendar events, exports, state, reports or logs.

The summary prints aggregate counts only. It separates missing, ambiguous and cancelled records and checks migration identity, event label, source filename metadata and expected meeting participants. Native primary events use their original UID and occurrence. An imported meeting can have a different Google event ID and still match by migration iCalUID. Each unresolved event can contribute to several field counts. A missing match means the diagnostic could not identify a copy with the available keys. It cannot prove that no copy exists. This checks current Google state, which can differ from the original response.

The source profile separates cancelled matches from other unresolved records. It counts standalone events, recurring masters, edited occurrences, recovered occurrences without a master, tentative status and all-day events. Historical means every planned occurrence has ended at the time of the check. All-day events use the migration time zone and exclusive end date. The check considers extra dates and exclusions. Unsupported rules and series that exceed the 10,000 occurrence scan limit can produce an undetermined result.

The diagnostic also requests titles, start and end times, recurrence, location and description in the same read-only scan. For cancelled matches it counts returned details, metadata alone and apparent deletion markers. It compares titles and time spans with the plan and counts links to Google series. No event details are printed or saved. Missing fields cannot establish why an event was cancelled or what Google may retain elsewhere.

### Local error summaries and crash recovery

Run `python merge.py errors` for cumulative counts (including repeated attempts), or `python merge.py errors --unresolved` for the latest completed apply or verify report. These read-only commands can run alongside the importer. They print fixed categories, HTTP statuses, known reason codes and counts only. They never contact Google. The unresolved report can be stale during a run.

Stop any earlier importer before restarting with the new code. Keep the entire folder including hidden files. A single-writer lock prevents simultaneous migrations by this version. The importer first syncs a pending error record, then replaces event-errors.jsonl with a synced same-directory snapshot. A pending record is replayed once on the next migration startup, even after an interruption between replacement and cleanup. An external change to the log during recovery can stop the process to protect history. Do not manually remove .event-error.pending.json. Existing malformed lines from earlier versions are kept and counted separately. Final JSON reports and destination.json use atomic replacement too.

A crash before the pending record is committed can lose that newest error. A Google write and a local log update cannot be one atomic operation. Resume with the same inputs to recheck the destination. Keep the folder on local storage with enough free space for a second copy of the log. All logs, hidden files, and reports are private.

### Approving additional missing primary records during resume

Keep the original skip-reviewed.json and destination.json intact. Add --review-new to your existing apply --skip-reviewed command. The script displays any newly absent primary records locally. Review the title, time and filename. If you want to leave them out, enter SKIP followed by the displayed count, then confirm IMPORT. Declining either prompt leaves the previous plan in place. The new approvals are saved atomically in destination.json together with the original plan fingerprint. Subsequent apply and verify commands still need --skip-reviewed but can omit --review-new. If an earlier exclusion changes, disappears or a different kind of conflict arises, the script stops before writing. An absent record is not proof of a deletion. Keep the original exports.
