---
title: CLI
sidebar_position: 5
---

## Commands

The desktop main window is not available in this build. Transcription commands
run headlessly by default; `--headless` and `--hide-gui` remain accepted for
compatibility. The service supervisor still provides a system tray icon.
The packaged application does not include the Whisper.cpp engine.

### `add`

Start a new transcription task.

```
Usage: buzz add [options] [file url file...]

Options:
  -t, --task <task>              The task to perform. Allowed: translate,
                                 transcribe. Default: transcribe.
  -m, --model-type <model-type>  Model type. Allowed: whisper, huggingface,
                                 fasterwhisper, openaiapi. Default:
                                 whisper.
  -s, --model-size <model-size>  Model size. Use only when --model-type is
                                 whisper or fasterwhisper. Allowed:
                                 tiny, base, small, medium, large. Default:
                                 tiny.
  --hfid <id>                    Hugging Face model ID. Use only when
                                 --model-type is huggingface. Example:
                                 "openai/whisper-tiny"
  -l, --language <code>          Language code. Allowed: af (Afrikaans), am
                                 (Amharic), ar (Arabic), as (Assamese), az
                                 (Azerbaijani), ba (Bashkir), be (Belarusian),
                                 bg (Bulgarian), bn (Bengali), bo (Tibetan), br
                                 (Breton), bs (Bosnian), ca (Catalan), cs
                                 (Czech), cy (Welsh), da (Danish), de (German),
                                 el (Greek), en (English), es (Spanish), et
                                 (Estonian), eu (Basque), fa (Persian), fi
                                 (Finnish), fo (Faroese), fr (French), gl
                                 (Galician), gu (Gujarati), ha (Hausa), haw
                                 (Hawaiian), he (Hebrew), hi (Hindi), hr
                                 (Croatian), ht (Haitian Creole), hu
                                 (Hungarian), hy (Armenian), id (Indonesian), is
                                 (Icelandic), it (Italian), ja (Japanese), jw
                                 (Javanese), ka (Georgian), kk (Kazakh), km
                                 (Khmer), kn (Kannada), ko (Korean), la (Latin),
                                 lb (Luxembourgish), ln (Lingala), lo (Lao), lt
                                 (Lithuanian), lv (Latvian), mg (Malagasy), mi
                                 (Maori), mk (Macedonian), ml (Malayalam), mn
                                 (Mongolian), mr (Marathi), ms (Malay), mt
                                 (Maltese), my (Myanmar), ne (Nepali), nl
                                 (Dutch), nn (Nynorsk), no (Norwegian), oc
                                 (Occitan), pa (Punjabi), pl (Polish), ps
                                 (Pashto), pt (Portuguese), ro (Romanian), ru
                                 (Russian), sa (Sanskrit), sd (Sindhi), si
                                 (Sinhala), sk (Slovak), sl (Slovenian), sn
                                 (Shona), so (Somali), sq (Albanian), sr
                                 (Serbian), su (Sundanese), sv (Swedish), sw
                                 (Swahili), ta (Tamil), te (Telugu), tg (Tajik),
                                 th (Thai), tk (Turkmen), tl (Tagalog), tr
                                 (Turkish), tt (Tatar), uk (Ukrainian), ur
                                 (Urdu), uz (Uzbek), vi (Vietnamese), yi
                                 (Yiddish), yo (Yoruba), zh (Chinese). Leave
                                 empty to detect language.
  -p, --prompt <prompt>          Initial prompt.
  -w, --word-timestamps          Generate word-level timestamps.
  -e, --extract-speech           Extract speech from audio before transcribing.
  --identify-speakers            Identify speakers in the audio. Cli option available since version 1.4.6.
  --speaker-count <count>        Number of speakers in the audio. Implies
                                 --identify-speakers. Cli option available since version 1.4.6.
  --speaker-diarizer <diarizer>  Speaker diarizer algorithm. Allowed: msdd,
                                 sortformer. Default: msdd. Implies
                                 --identify-speakers. Cli option available since version 1.4.6.
  --openai-token <token>         OpenAI access token. Use only when
                                 --model-type is openaiapi. Defaults to your
                                 previously saved access token, if one exists.
  -d, --output-directory <directory>
                                 Output directory. Defaults to the directory of
                                 the input file.
  --srt                          Output result in an SRT file.
  --vtt                          Output result in a VTT file.
  --txt                          Output result in a TXT file.
  --txt-details                       Output TXT with source metadata and
                                      detected date, time, and phone.
  --hide-gui                     Accepted for compatibility.
  --headless                     Accepted for compatibility.
  -h, --help                     Displays help on commandline options.
  --help-all                     Displays help including Qt specific options.
  -v, --version                  Displays version information.

Arguments:
  files or urls                  Input file paths or urls.
```

**Examples**:

```shell
# Transcribe a single file and save the transcript as a TXT file next to it
buzz add --txt interview.mp3

# Transcribe several files at once, they will be processed one after another. 
# Support for multiple input files available since version 1.4.6
buzz add --txt lecture-1.mp3 lecture-2.mp3 lecture-3.mp3

# Transcribe a whole folder of recordings into a separate output folder
buzz add --srt --output-directory ./subtitles recordings/*.mp4

# Translate French audio to English with the OpenAI Whisper API
buzz add --task translate --language fr --model-type openaiapi meeting-fr.mp3

# Transcribe an interview and label each speaker in the transcript.
# Speaker identification options available since version 1.4.6
buzz add --txt --identify-speakers interview.mp3

# Identify speakers when the number of speakers is known (implies --identify-speakers)
buzz add --srt --speaker-count 3 panel-discussion.mp4

# Identify speakers using the Sortformer diarizer (implies --identify-speakers)
buzz add --txt --speaker-diarizer sortformer podcast.mp3

# Transcribe a YouTube video
buzz add --txt https://www.youtube.com/watch?v=dQw4w9WgXcQ

# Export TXT with source metadata and detected date, time, and phone
buzz add --txt-details --headless interview.mp3
```

### Back up credentials for a Windows installation

The Gmail OAuth credentials, Gmail token, Pub/Sub service-account credentials,
and web password can be transferred from the current Windows user's Credential
Manager to another computer:

1. Encrypt a flash drive with BitLocker To Go and unlock it. The backup file
   contains plaintext secrets while the drive is unlocked; do not use an
   unencrypted drive. Keep the drive's recovery key separately.
2. From the Buzz source directory, export directly to the unlocked drive,
   substituting its drive letter:

   ```powershell
   uv run --no-sync python -m buzz credentials export "E:\buzz-credentials.json"
   ```

   The command requires all four credentials and refuses to overwrite a file.
   For an installed copy, substitute the actual path to `Buzz.exe` and run:

   ```powershell
   $result = Start-Process -FilePath "C:\Program Files\Buzz\Buzz.exe" `
     -ArgumentList 'credentials', 'export', '"E:\buzz-credentials.json"' -Wait -PassThru
   if ($result.ExitCode -ne 0) { Write-Error "Credential export failed; see Buzz logs." }
   ```
3. Unlock the drive on the new computer. In the Buzz installer, select the
   backup file on the **Restore Buzz credentials** page. The installer imports
   the credentials into the Windows account that started it, replacing any
   existing Buzz credentials. The backup file remains on the drive.
4. To configure voicemail services, select **Configure voicemail services**,
   enter the existing Google Cloud project ID and website username, and choose
   a transcript folder. Optionally enable startup at Windows sign-in. The
   website password comes from the backup. The Gmail watch, Pub/Sub topic, and
   subscription must already exist; the installer does not create them.
   The services start after setup and run while this Windows user is signed in.
   The installer adds a **Buzz Voicemail Services** Start menu shortcut. It can
   start services manually after they have been configured for the current user.

The Windows installer bundles Caddy for 64-bit Intel/AMD Windows and configures
`https://localhost:8443`. Caddy may need permission to trust its local root
certificate on the new computer. Verify HTTPS before use and do not bypass
certificate warnings. Other architectures need a compatible Caddy build.

To build the installer, provide a Caddy distribution containing `caddy.exe`
and its `LICENSE`. Set `CADDY_SOURCE_DIR` to its directory, or pass
`CaddySourceDir` to Inno Setup. If neither is set, the installer build uses
`%USERPROFILE%\Downloads\caddy-temp`. For example:

```powershell
& "C:\path\to\ISCC.exe" /DCaddySourceDir="C:\path\to\caddy" installer.iss
```

The CI and manual build workflows build Windows installers only. They cache
the Caddy download, Vulkan SDK, Whisper binaries and application bundle, and
smoke-test the installer and installed command-line app. Caddy is SHA-256
verified even when restored from cache. The application bundle is reused only
when the runner image and tracked bundle inputs are unchanged; changes limited
to `installer.iss` can therefore reuse it. Cache entries can expire or be
evicted, so a later run may still rebuild.

To build manually, push the changes, open **Actions > Manual Build > Run
workflow**, select the branch, and download **Buzz-Windows** from the completed
run's artifacts. Select **Rebuild the application bundle** to bypass its cache.
This does not replace an existing cache entry. Manual builds are unsigned; tag
releases publish Windows installers and wheels.

On Windows,
BitLocker Drive Encryption is available in Pro, Enterprise, and Education
editions; see [Microsoft's BitLocker instructions](https://support.microsoft.com/en-us/windows/security/encryption/bitlocker-drive-encryption).

### Back up and restore voicemail data

The Buzz services tray menu has **Back up data** and **Restore data**. The backup
contains every file and subfolder in the configured transcript folder, including
transcripts, CDRs, follow-up notes and priorities, and Gmail processing state.
It may also include unrelated files in that folder. Files outside it, Buzz
configuration, and credentials are not included. Back up credentials separately
as described above and note the Google Cloud project ID, website username, topic,
subscription, and any customized service settings.
Processed Gmail message IDs are stored in a `.processed.sqlite3` file next to
the Gmail history state file. Existing `.processed.json` files are imported
automatically and kept as a backup, but are no longer updated. Older Buzz
versions cannot see IDs added to the database.
Absolute source-audio paths recorded in transcripts still point to the original
computer after restoring to a different folder.

1. Unlock an encrypted drive. The ZIP is not encrypted by Buzz and contains
   sensitive information; do not save it to an unencrypted location.
2. Stop any other programs or computers that write to the transcript folder.
   In the Buzz tray menu, choose **Back up data**, select a ZIP on the
   encrypted drive, and confirm. To replace an existing ZIP, confirm the
   replacement; the existing backup is kept if creating the new one fails.
   The listener and website pause during backup;
   an active transcription may be interrupted. Wait for the completion message.
3. On the new computer, unlock the drive and run the Buzz installer. Restore
   credentials as described above, select **Configure voicemail services**, and
   choose an empty transcript folder. On **Restore Buzz data**, select the ZIP.
   Data is restored before the listener and website start; a failed restore
   prevents services from being configured.
4. Confirm the restored messages, follow-ups, and call-history metrics before
   relying on the new installation. Do not run listeners on both computers
   against the same subscription simultaneously.

To restore outside installation, choose **Restore data** in the tray and select
an empty folder outside the current transcript folder. Existing data is never
overwritten. The current services continue using their existing folder. To use
the restored data, stop the services, rerun the installer, select **Configure
voicemail services**, choose the restored folder, and leave **Restore Buzz data**
blank. The ZIP does not include credentials; it and the encrypted drive remain
sensitive after restore.

The transcript website's **Settings** shows the Buzz version and build identifier.
GitHub Actions installers show the workflow run number and attempt, plus the
unique run ID; source checkouts show `Development`. Installers built without
GitHub Actions build information show `Unavailable`.
Its backup and restore section shows
the current transcript folder and the most recent successful backup ZIP,
restore ZIP, and restore folder recorded on this computer. Earlier operations
may not be recorded. Set optional absolute default backup and restore folders
there to choose where the tray dialogs start; the backup folder is also used
when selecting a ZIP to restore. A disconnected default folder must be reconnected
or changed before using its dialog. Defaults and recorded paths are local to
the computer and do not include credentials. Restore still requires an empty
folder. The command-line backup export does not overwrite existing files.

### `gmail`

Read Gmail messages matching a Gmail search query, download supported audio/video
attachments, and transcribe them headlessly.

```shell
uv run --no-sync python -m buzz gmail --query "subject:voicemail" --txt-details
```

The first run opens a browser for Google OAuth authorization. `credentials.json`
must be a Gmail OAuth desktop client downloaded from Google Cloud. On the first
run, the credentials and authorized token are migrated to Windows Credential
Manager through the Python `keyring` package. The plaintext JSON files are then
deleted.

Options:

- `--query <query>` — Gmail search query. Default: `subject:voicemail`.
- `--credentials <file>` — OAuth credentials JSON used for one-time migration.
- `--token <file>` — Authorized token JSON used for one-time migration.
- `--max-results <count>` — Maximum Gmail messages to search. Default: `10`.
- `--txt-details` — Include email and voicemail metadata in the TXT output.

The command downloads only supported audio/video attachments. The email's
`Date` header is written as `Email date:` in TXT details. Gmail's `internalDate`
is written separately as `Received date:` in the processing computer's local
timezone. When call information in the email body includes a valid date and
time, they are written as `Voicemail date:` and `Voicemail time:` without an
assumed timezone. The email's call-information priority is saved as `Priority:`
when present, and its Caller field is saved as `Caller ID:`. Older transcripts
retain their original email date (usually the sender's `Date` header, or Gmail's
`internalDate` when it was unavailable);
reprocess a message to add the new fields.
Extracted dates, times, and phone numbers are best-effort matches from the
transcript text. Spoken dates without a year are shown as written; the app
does not infer a year or resolve relative dates.

To recover priority for existing Gmail-linked TXT transcripts, stop the
listener and any other process editing the transcripts, then run:

```shell
buzz gmail-priority-backfill --directory "C:\path\to\transcripts"
```

The command uses the configured Gmail credentials, reads the original email
bodies without retranscribing audio, and updates files missing priority.
Messages without a Gmail ID or a priority cannot be recovered; Gmail or file
errors are reported and the command can be rerun.

To recover caller IDs from existing Gmail-linked messages, stop the listener
and transcript editors and run:

```shell
buzz gmail-caller-id-backfill --directory "C:\path\to\transcripts"
```

In the web app, **CallerID** is the number from the email and **Phone** is
the number detected in the voicemail transcript. Either may be unavailable;
transcript-based phone detection is best effort. Phone search matches both.
Backfills preserve the file's modification time. For older transcripts without
an explicit transcribed date, the web app uses a matching `transcribed on`
filename timestamp when available (without an assumed timezone), or the file
modification time otherwise.

### Private transcript web app

#### Windows logon supervision

The optional service supervisor starts the Gmail listener and transcript web
server at Windows sign-in, and can also start Caddy. Its tray menu shows service
status and opens the website or service logs. It retries exited processes with
increasing delays and restarts the web server after repeated failed authenticated
health checks. Its tray menu also shows queued and failed Gmail jobs. A running
listener reports whether Gmail watch registration or renewal succeeded, failed,
or expired. After a valid Pub/Sub notification arrives, it shows the last
notification time in local time for the current listener run. Receipt confirms
delivery to the listener, not successful email processing or transcription.
No recent notification does not by itself indicate a failure. The supervisor
runs only while the configured Windows user is signed in.

Create a JSON configuration in the current user's local Buzz data folder. Do not
put passwords, OAuth tokens, or service-account JSON in this file:

```json
{
  "project_id": "your-google-cloud-project",
  "output_directory": "C:\\Users\\you\\Downloads",
  "web_username": "your-web-username",
  "web_title": "My voicemail",
  "topic": "buzz-gmail",
  "subscription": "buzz-gmail-transcripts",
  "model_size": "small",
  "model_engine": "whisper",
  "caddy_executable": "C:\\path\\to\\caddy.exe",
  "caddy_config": "C:\\path\\to\\Caddyfile"
}
```

`web_title` is optional and sets the title on the login and transcript pages.
Change it in the service configuration and restart Buzz services to apply it.
For a manually started web app, use `buzz web --title "My voicemail"` along
with the other required options. Omit `web_title` to retain the default titles.

Set `model_engine` to `fasterwhisper` to use Faster Whisper for Gmail, or
`whisper` for OpenAI Whisper (the default). Faster Whisper uses int8 on the CPU
and requires a separate model download. Restart the supervisor to apply changes.

Omit both Caddy fields if HTTPS is configured separately. The Gmail OAuth
credentials, token, Pub/Sub service account, and web password must already be in
the signed-in user's Credential Manager. To renew Gmail authorization, choose
**Reconnect Gmail** from the tray and complete sign-in in the browser. The
listener and website pause during sign-in; an active transcription may be
interrupted. Sign-in times out after three minutes. If access is denied or
sign-in times out before a new token is saved, the existing token is not
replaced and the services resume.

From a source checkout, enable startup for the current Windows user with:

```powershell
& .\scripts\enable-buzz-service-supervisor.ps1 -ConfigPath "C:\path\to\services.json"
```

This registers a per-user Windows startup entry. For a source checkout, the
checkout and `uv` must remain at their configured paths. It also creates a
**Start Buzz Transcript services** shortcut in the current user's Start menu.
For an existing startup entry, create the shortcut with:

```powershell
& .\scripts\create-buzz-services-shortcut.ps1
```

To start immediately from a terminal:

```powershell
uv run --no-sync python -m buzz services --config "C:\path\to\services.json"
```

Only one supervisor per Windows user and one listener per subscription or state
file on that user's computer can run at a time. This does not prevent a listener
on another computer from using the same subscription. Avoid starting the older manual
startup script at the same time. To stop the supervised services, choose
**Stop services and quit** from the tray; an active transcription may be
interrupted. Before uninstalling, stop the services from the tray and remove
**Buzz Service Supervisor** from the current user's Windows startup entries.

The installer can configure the bundled version directly; the commands above
are for a source checkout.

Gmail notifications and reprocess requests are saved in
`.gmail-history.jobs.sqlite3` in the transcript folder before they are
acknowledged or removed. The listener watches for reprocess requests immediately
and recovers requests left while it was stopped at startup, without polling the
request folder. If a request cannot be saved, it remains in the folder for
another request-file change or a listener restart. Individual message-resolution
jobs are saved before advancing the Gmail history checkpoint. New notifications take priority over
recovery; recovery resolves one candidate at a time, with regular opportunities
for both recovery and transcription even when new work keeps arriving.
The worker starts queued jobs as soon as it is notified of new work. Failed jobs
wait until another Gmail notification or a listener restart before retrying;
interrupted jobs also resume after restart. Job errors are recorded in the
listener log and queue. Keep this database with the existing
history and processed-message files when moving the transcript folder.
The listener spaces Gmail API requests at least one second apart. When Gmail
reports a rate limit, listener requests pause together for at least one minute,
with increasing backoff for repeated limits; queued jobs remain saved. The
supervisor shows a tray warning and job status when quota errors occur.
Other applications and separate Buzz processes are not covered by this
listener's limiter and can still use the same Gmail quota.
The listener loads its Whisper model in a separate worker at startup and reuses
it for subsequent messages. Between queue jobs, the listener releases the
worker after one minute without transcription to save memory. The next
voicemail reloads the model; a worker failure also causes a reload.
Processing is at least once: an interruption after a transcript is written but
before completion is recorded can result in a duplicate transcript.
If Gmail history expires before a notification can be expanded into message
jobs, recovery is limited to the recent voicemail search (seven days and up to
500 results).

Start a password-protected local web page that searches the generated TXT files:

```powershell
& "$env:USERPROFILE\Downloads\start-buzz-services.ps1"
```

The startup script prompts for the web username and password, stores the
password in Windows Credential Manager, and starts the listener, Waitress
server, and Caddy HTTPS proxy.

Open `https://localhost:8443` in a browser after trusting Caddy's local
certificate. Sign in with the configured web username and password. The login
uses an HTTPS-only session cookie and expires after eight hours or when Buzz
restarts. Five failed login attempts temporarily block further attempts for
five minutes. Use **Sign out** when finished. Do not expose the HTTP backend
directly to a network.

The app provides text search,
date filtering, phone filtering, transcript detail pages, and exact Gmail
message reprocessing. **Settings** selects a light or dark appearance for the
message list and detail pages in the current browser. The calendar initially
shows today's transcripts in the server's local time zone; select another day
or navigate months to view its transcripts. The calendar uses the voicemail
date when available, otherwise the received date, email date, or source
creation date. Use **From date** and
**To date** to show matching messages across an inclusive date range; either
bound may be left blank. Selecting a calendar day returns to single-day view.
Each message shows its full transcript in a scrollable window.
Messages on the same calendar date are grouped when any Caller ID or Phone
number matches, including through other messages linked by those numbers.
Formatting such as spaces and punctuation is ignored; messages without a usable
number or date remain separate. Use **View caller's messages** to show linked
messages across all dates, clearing other filters. A shared or transcribed phone
number does not necessarily mean the same person.
Use **Call history** to search an exact phone number across imported Bell Total
Connect call records and voicemail caller IDs or transcript-detected numbers,
including calls without a voicemail. A leading North American country code is
normalized. Invalid numbers show an error below the phone field so they can be
corrected. Results are possible matches, not proof of identity or of a
specific voicemail call. They do not automatically follow other numbers.
In call history, an incoming call is hidden when it uniquely overlaps the
recorded voicemail minute for the same caller ID. Ambiguous matches remain
visible; these wall-clock matches do not prove that the call produced the voicemail.
Voicemail entries show the recording length, rounded up to whole seconds. This
is loaded from the local recording or its original Gmail attachment when available.
Configure the autoattendant, receptionist, and fax
numbers under **Business lines** before using voicemail-to-call links; business
numbers are not used as the caller for those links. Each voicemail's detail
page shows calls matching its caller ID and any distinct transcript-detected
number separately, with links to their full timelines. Autoattendant calls
remain visible unless combined into a possible reception transfer. When an
incoming caller and a transfer to reception have the same displayed end time
and the match is unambiguous, they appear as
one possible transfer from the caller to reception. The first incoming start
time and duration are shown; a shared end time does not prove the route.
Imported records are retained, and the import totals include hidden
calls. The call-history button below each message's details button searches
that message's Caller ID; it is unavailable without a usable external Caller
ID or configured business lines.

To add calls, export a CSV from Bell Total Connect's **Call reporting** page
and upload it under **Call history → Import Bell call records**. Files must be
UTF-8 Bell Detailed Call Reporting CSVs and no larger than 64 MiB. Imports are
manual; repeat them to add later calls. The page shows the range of imported
call timestamps and the last import time, not guaranteed coverage. Bell reports
may have gaps or delayed records. Call history and related calls appear in
scrollable tables, newest first by default; use **Sort calls** to choose oldest
first. Events are ordered by displayed wall-clock time because voicemail time
zones may be unknown. Undated events appear last.

The export does not contain a stable call ID. Repeated identical rows within an
export are preserved; overlapping exports merge identical rows by occurrence
count. Identical independent calls across exports may be merged, and changed
records may appear twice. Imported calls and business lines are stored in
`.buzz-call-history.sqlite3` in the transcript folder. Back up or move this
database with the transcripts, stopping the web app first for a consistent
copy, and protect it like the transcripts.
Use **Metrics** to see total CDR records, the SQLite CDR database file size,
and the live message update connections currently counted against the limit.
Each connection shows its peer IP address, start time, and browser information;
the peer IP may identify a reverse proxy instead of the browser. The connection
list is a snapshot; refresh Metrics to update it. Recently closed connections
may remain counted until the server detects the disconnect.
CDR counts include records combined into possible transfers, and multiple
records can represent one call. The database size does not include transcript
or audio files.

Use **Insights** beside Metrics for visual call-route, voicemail, fax and
transcript counts over an inclusive date range; it defaults to the current
month through today. The **Incoming calls** pie separates autoattendant-only
calls, autoattendant voicemail, receptionist transfers with a positive
duration, missed transfers without matched voicemail, receptionist voicemail
and uncertain receptionist outcomes. The incoming total also includes unknown
routes, fax, previous-line and other incoming calls, which are listed under
**Other statistics and trends** rather than in the pie. Pie percentages use
only the displayed routes.
The **Outgoing calls** pie separates calls from the receptionist and fax
lines. Calls from the previous receptionist number before activation are
included with receptionist calls; outgoing calls from other or unconfigured
lines appear under **Other statistics and trends**.
Voicemail slices are part of incoming calls, not additional calls. Positive
duration does not confirm that the receptionist answered; missing or conflicting
durations and ambiguous matches are shown as unknown. Unmatched transfer and
voicemail legs are reported separately and excluded from the pies because they
cannot reliably be counted as independent calls.
Outgoing records with the same caller, recipient and displayed end time count
once; known autoattendant-to-receptionist transfers, voicemail legs and
self-calls are excluded. Unconfigured lines may prevent transfer identification.
Unmatched legs use the leg's own start date. The pies use the
earliest incoming or outgoing leg's date, even if a later leg occurs on another
day. Line configuration, incomplete imports, ambiguous matches and grouping
can affect these estimates.
Expand **Other statistics and trends** for the remaining statistics; their
grouping and matching rules can differ from the pies. The incoming call trends
graph switches between daily and
monthly counts for known incoming calls, voicemail calls, all calls reaching the
autoattendant (including transfers), and missed calls. The series overlap and
must not be added. Monthly buckets include only the selected dates. Zero means
no matching imported records, not guaranteed call coverage; unconfigured series
are unavailable rather than zero. The autoattendant series requires both
current business lines; missed-call counts may be partial when current or
historical lines are not configured. Known incoming counts are partial when
current or historical lines are not configured. The daily graph supports up to
3,660 days and the monthly graph up to 1,200 months; select a shorter range if
needed. Use **Show trend data** for exact values.
Voicemail-call estimates count CDRs addressed
to voicemail, grouping records with the same caller and displayed end time.
They include possible voicemail access, depend on imported CDR coverage and do
not prove a message was left. The
voicemail-call and transcript counts are separate and must not be added.
Self-calls where the caller and receiving number are the same, such as the
two records for accessing voicemail shown in Bell reports, are excluded from
incoming-call estimates and voicemail-route matching. They remain in the
imported CDR record count. Access calls recorded as calls to voicemail may still
be included in voicemail-call estimates.
Insights also estimates missed incoming calls and voicemail routes from the
autoattendant and receptionist. Receptionist transfer outcomes show transfers
not identified as missed, transfers identified as missed, and transfers that
reached voicemail. The voicemail count is included in the missed count, not an
additional category. These outcomes exclude direct and previous-line calls and
use the incoming call's date, even if the voicemail leg starts on another day.
Missed calls include calls to the previous receptionist line before activation
and autoattendant calls transferred to the receptionist that reach voicemail
or have a zero-duration receptionist leg. Direct current receptionist calls
are excluded; the CDR missed-call flag is not used. Configure the previous
line and activation date for historical counts, and both current lines for
transferred calls. An unavailable or conflicting duration alone does not
establish a missed call. Incoming records are grouped by caller,
receiving line and displayed end time, and transfers are matched by end time.
The detailed incoming-route breakdown separates missed calls from previous-line calls and
receptionist transfers without double-counting; remaining calls are not
necessarily confirmed as answered. The missed-call percentages use known
incoming calls and, for transferred missed calls, receptionist transfers as
denominators. A percentage is unavailable when its denominator is zero.
A voicemail leg is matched to an incoming or transfer record for the same line
using a shared displayed start time, or a shared end time with compatible
ordering. Only unambiguous one-to-one matches are classified. Unmatched and
ambiguous voicemail calls are unclassified and may include message retrieval or
missing records. Missed calls use the incoming record group's earliest
start date; voicemail routes use the voicemail group's earliest start date, so
linked legs can fall in different periods. Configure the previous receptionist number and activation date
to classify calls to the historical line before activation. These matches are
estimates and timestamps are compared without time zones.
With both the autoattendant and receptionist numbers configured, Insights estimates
autoattendant-only calls and calls transferred to the receptionist. Incoming
records to the autoattendant with the same caller and displayed end time are
treated as one call. These are paired by end time (ignoring time zones) with
outgoing records from the autoattendant to the receptionist, counting each pair
once and unmatched incoming calls as autoattendant-only.
These are estimates: simultaneous unrelated calls and incomplete imports can
cause incorrect matches or missed transfers.
Optionally configure the previous receptionist number and autoattendant
activation date under **Call history → Business lines**. Insights then estimates
calls to that number before the date separately, limits autoattendant estimates
to calls starting on or after the date, and shows their combined main-line total.
Select a range ending before activation to see estimated voicemail calls and
indexed transcripts from before activation.
The transcript date uses voicemail metadata first, then received, email, or
source creation dates; voicemail calls use their start date.
Historical incoming records with the same caller and displayed end time count
as one call. Both estimates exclude self-directed records; the total excludes
direct calls to other lines.
With a fax number configured under **Business lines**, Insights also estimates
incoming and outgoing fax-line calls. Records in the same direction with the
same other number and displayed end time (ignoring time zones) count once;
self-directed records are excluded. Distinct calls may be merged, and these call
records do not confirm whether a fax transmission succeeded.
CDR calls are assigned to a period by their earliest
recorded start, including when a call continues past midnight. Transcript counts
use the same date precedence as the message calendar and exclude undated files.
The page also shows up to ten recent autoattendant calls and their possible
transfer or voicemail legs. Timelines require compatible routing, ordering and
the same displayed end time; ambiguous legs are not assigned. These matches
and route counts are estimates, not proof of a call path, and the imported
timestamp range does not guarantee complete coverage. Configure business lines
to see the corresponding categories; unconfigured categories are not zero.
Each message retains its own priority and follow-up. Groups containing elevated
messages appear first; messages within a group follow the selected date order.
In the web app, a phone search shows direct matches and linked messages across
all dates, grouped by matching Caller ID or Phone. Partial-number and
transcript matches remain available. Filename searches ignore source directories
and Buzz's Gmail message ID prefix. A date range or calendar day narrows the
results; other search and follow-up filters still apply.
Use **Priority type** to select a value found in the transcripts or defined by
an operator. Missing priorities are treated as **Normal**. Priority values
are matched case-insensitively; **Medium** is not highlighted as elevated.
Select any number of priorities and
follow-up statuses and click **Filter** to apply them together. Messages match
any selected value within each group and must match both groups; no selections
in a group means all values. **Clear Filters** resets both while
preserving the search, date range, and selected calendar day.
Text and phone searches combine with these filters.
Open **Configure values** beside **Settings** to add and delete priority and
follow-up values. Built-in follow-up values and the Normal priority are required.
Deleting a priority changes matching messages to Normal and maps future imports
and restored originals with that priority to Normal until the priority is added
again. Custom follow-up values cannot be deleted while used by messages.
On each message, **Change priority** applies the selected value immediately;
**Restore original priority** removes the override, subject to the same Normal
mapping. These changes do not modify transcript files.
Use **Follow-up** to filter messages by New, In progress, Called Patient,
Patient Called Reception, Technician Required, Completed, or a configured value.
Start or complete follow-up from the message list, or use **Edit follow-up**
to change the status and save an optional note in a dialog. Follow-up status is
independent of email priority. On first startup with this feature, existing
transcripts are marked Completed; later messages start as New.
When an imported outgoing CDR calls the caller ID of a New or In progress
message after its voicemail time, Buzz automatically sets the status to
**Called Patient**, including for previously imported calls. This indicates a
matching call attempt, not that the patient answered; shared numbers and
incomplete records can make matches
misleading. Only caller ID is used, not numbers extracted from the transcript.
Completed messages are not changed automatically. A later manual
status change is preserved for the same call, though a newer matching call can
update a New or In progress message again.

When an imported incoming call from the voicemail caller ID reaches reception
after the voicemail with a positive duration, Buzz sets New or In progress
messages to **Patient Called Reception**. Qualifying transfers from the
autoattendant are included. A later incoming call also replaces Called Patient;
if both directions are present when a New or In progress message is checked,
the later call determines the status. Completed and Technician Required are
preserved, as are manual changes until a newer qualifying call. Configure
reception and import call records for this to work. Ambiguous routes, voicemail
legs, zero or unknown durations, and calls in the voicemail's recorded minute
are not treated as qualifying incoming calls. Positive duration and a matching
number do not prove that the patient spoke to staff.

Open **Reports** beside Insights and select the **Doctor Actions**, **Front Desk Actions**, or
**Technician Actions** tab to see each list. The default follow-up selection is
New for Doctor and Front Desk Actions, and Technician Required for Technician
Actions. Doctor Actions also requires the transcript
to contain "Rx" or "prescription" as a case-insensitive substring, including
within longer words. A message can appear in more than one report.
Filter these lists by priority, follow-up status, transcript text, phone number,
and an inclusive date range. Phone search matches digits in caller ID, detected
phone numbers, transcript text, and source filenames. Transcript text is a
case-insensitive substring match against the transcript itself, not its metadata.
The initial priority selection includes all priorities. Select multiple priorities and follow-up statuses
to match any selected value within each group; leave a group unchecked to include
all values. Applying a follow-up filter replaces the default status rule for
Doctor and Front Desk Actions. Technician Actions requires Technician Required
regardless of the follow-up selection, and still applies the priority, transcript
text, phone, and date filters. The follow-up selection is retained for the other reports.
Use **Clear filters** to restore the selected report's default filters.
Name the current report and choose **Save report** to keep its selected tab and
filters. Multiple named reports can be opened or deleted under **Load existing reports**;
opening one immediately applies its saved tab and filters and displays a confirmation.
Saving an existing name replaces that report's filters.
To keep the displayed message list, enter a result name and choose **Save results**.
Each saved result has a timestamp and retains its message text, priority, follow-up
status and note, even if those messages later change or no longer match the report.
Open it under **Saved results** to review the saved list alongside current values.
**Manage follow-up** changes the live message. Choose **Save updated results as a new
snapshot** to retain the same list with current values in a separate timestamped
copy; the original is unchanged. Messages that are no longer available retain
their last saved contents in the new copy.
Saved results contain copies of transcripts and notes: deleting a live transcript
does not delete those copies. Delete saved results separately when no longer needed.
The Doctor Actions transcript keyword rule still applies. With no date range,
undated messages are included; otherwise dates use voicemail date first,
then received, email, or source-created date. Use **Print report** for a
print-friendly report, or **Manage follow-up** to open a message on its calendar day.

Front Desk Actions excludes messages when imported call records show a later
positive-duration call between the voicemail's caller ID and reception,
including calls transferred from the autoattendant. Configure the receptionist
and autoattendant lines in call history and import the relevant records. Choose
**Include matching messages** to show these messages subject to the other
filters. Changing this selection immediately applies all current report filters.
This does not change follow-up status, but existing automatic call
tracking may mark outgoing calls Called Patient; select All statuses to include
them. Missing caller IDs, timestamps, or uncertain call outcomes do not cause
exclusion; calls in the voicemail's
recorded minute are not considered later. Shared numbers, incomplete imports,
and positive call duration do not guarantee that the caller spoke to staff.

Use **Bulk Update** beside Reports to choose a current and new follow-up status,
an optional date range, and whether to select messages with or without a later
outgoing voice call, or regardless of calls. Preview the count and confirm with
`RESET` before changing anything. Notes are kept. Messages sharing a follow-up
are updated together, even if some fall outside the selected dates. Date ranges
exclude undated messages and use the same date as the message calendar. Current
message filters do not limit the bulk update.

The call filters require imported records and match caller ID against later
outgoing calls with a nonzero duration; configured fax-line calls do not count.
Missing caller IDs or timestamps, uncertain call durations, and calls in the
voicemail's recorded minute are excluded when a call filter is selected.
Incomplete call imports may cause incorrect results, and a nonzero duration does
not prove a conversation. Back up the transcript folder and follow-up database
first; bulk updates do not change future automatic follow-up rules.

Voicemail date and time are used when available; otherwise the received or
email timestamp is used. Timestamps are compared as displayed, without time
zone conversion. A voicemail time is only precise to the minute, so calls in
that same minute are not automatically matched. Messages without a usable
caller ID or sufficiently precise time are not updated automatically.

Follow-up statuses, notes, priority overrides, custom priority choices, saved
report filters, and saved results are stored
in `.buzz-followup.sqlite3` in the
transcript folder, not in the disposable search index. Back up or move this
database with the transcripts, stopping the web app first for a consistent
copy. It contains private notes, so protect it like the transcripts; if the
folder is cloud-synced, the database may be synced too. Gmail follow-up is
associated with its message and source filename so
reprocessing can retain it. Other transcripts are identified by their path
relative to the transcript folder; renaming them loses that association.
Deleting a transcript through the app also deletes its follow-up and priority
override when no other transcript shares that association.

Messages with an elevated effective priority appear
first and are highlighted; normal, low, and missing priorities follow.
Within each group, listings sort newest first by voicemail date and
time by default, using the displayed wall-clock values without assuming a
voicemail timezone. When the voicemail date or time is unavailable, the
corresponding received, email, or source time is used; a date without any
available time sorts at the start of that day. Transcripts without a usable
date are available under **Undated transcripts**.

The message page uses a live connection to check the current view when
transcripts or follow-ups change. It shows a notice when new messages match;
choose **Refresh** to update the list. Up to three message pages can receive
live updates at once. If the connection is unavailable, the page displays a
warning and reconnects automatically. The `--threads` setting must be at least
two; live connections are limited to one fewer than the number of threads so
that a worker remains available for other requests.

The web app caches transcript contents in a SQLite index under Buzz's
current-user cache directory, in `transcript-indexes`. The index contains
private transcript text and should be protected like the original files.
Filesystem notifications update the index for new, changed, or deleted TXT files.
If too many file changes accumulate, Buzz uses a full recheck rather than
retaining an unbounded list of paths. A full recheck also runs on the first request
after five minutes to recover missed notifications and catch unusual edits that
preserve file metadata. If the watcher stops, Buzz logs the problem and checks the
folder on requests. If necessary, stop the web app and delete its index file;
Buzz recreates it from the transcripts at startup.
Calendar dates and record IDs are indexed; arbitrary substring searches still
scan the cached text.

For Gmail listener transcripts with a message ID and source filename, use
**Download to play** in the message list or **Download to play original
audio/video** on the details page to play the attachment.
This retrieves it from Gmail and requires Gmail authorization, network access,
and a browser that supports the audio format. Older transcripts without the
required metadata cannot provide the player.

To reprocess a deleted or missing transcript, expand **Reprocess a Gmail
message** on the main page and enter the Gmail message ID. The listener
downloads and transcribes that exact message again. The message ID is also
shown in TXT details for transcripts created by the Gmail listener.
After all replacement transcripts are written successfully, older TXT
transcripts with the same Gmail message ID are removed. A failed
transcription leaves the older files in place.

The web command uses Waitress instead of Flask's development server. It binds
to `127.0.0.1` by default. Use `--source-directory` when source audio/video is
stored in a separate trusted folder. It defaults to `--directory`. Source
deletion is allowed only inside the configured source directory.
If the source file has already been removed, the transcript can still be
deleted. Gmail attachment files in temporary directories are normally removed
after transcription.

Use `--host 0.0.0.0` only on a trusted internal network.

For HTTPS, run Caddy as a reverse proxy in front of Waitress:

```powershell
& "$env:USERPROFILE\Downloads\start-buzz-https.ps1"
```

The Caddy configuration uses `tls internal` and exposes the app at
`https://localhost:8443`. Caddy manages its local certificate and private key.
The Caddyfile adds `X-Content-Type-Options`, `Referrer-Policy`, and
`X-Frame-Options` response headers. It also enables HSTS for five minutes,
which is intentionally short for this localhost-only testing setup. For an
internal network, use a certificate issued by your organization's certificate
authority, verify HTTPS works for every relevant hostname, and then choose an
appropriate HSTS duration. Do not enable `includeSubDomains` or preload unless
all affected domains are permanently HTTPS-only.

### Gmail event listener (no polling)

Use a Pub/Sub pull subscription to receive Gmail changes without polling Gmail.
The listener keeps an internal connection to Pub/Sub and transcribes new
voicemail attachments as notifications arrive.

Create a Google Cloud service account for Pub/Sub, grant it permission to
manage the topic and subscription, and save its JSON file. Then run:

```powershell
uv run --no-sync python -m buzz gmail-listen `
  --credentials "$env:USERPROFILE\Documents\credentials.json" `
  --token "$env:USERPROFILE\Documents\gmail-token.json" `
  --project-id "your-google-cloud-project" `
  --topic "buzz-gmail" `
  --subscription "buzz-gmail-transcripts" `
  --pubsub-credentials "$env:USERPROFILE\Documents\pubsub-service-account.json" `
  --setup-pubsub `
  --model-size "small" `
  --output-directory "$env:USERPROFILE\Downloads"
```

To reprocess one existing Gmail message, add its exact message ID:

```powershell
--reprocess-message-id "1a272d96baa819b4"
```

The listener:

- Creates the Pub/Sub topic and pull subscription when `--setup-pubsub` is used
- Grants Gmail's publisher service account access to the topic
- Starts Gmail watch notifications
- Receives Pub/Sub notifications through a streaming pull
- Fetches only changed Gmail history
- Transcribes new supported attachments
- Writes the email `Date` header into the TXT details
- Migrates credentials and tokens to Windows Credential Manager and removes
  the plaintext JSON files
- Uses the `small` Whisper model by default; `--model-size` can select another
  model and `--prompt` can guide recognition of names or letter sequences
- `--model-engine fasterwhisper` selects Faster Whisper with CPU int8 inference
- For an existing Gmail message, `--reprocess-message-id` bypasses the
  processed-message cache and transcribes that exact message ID

The service account needs Pub/Sub Admin permissions for the one-time setup.
After setup, the listener can use a narrower Pub/Sub Subscriber role.
