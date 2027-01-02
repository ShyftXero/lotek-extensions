# Bug reports

A place to report anything that looks wrong. Reports are **captured here** — they are not filed into
GitHub, Jira or a ticket queue, and nothing leaves this instance.

## Filing one

Open **Bug reports** in the sidebar, enter a title and a description, and submit. Paste, drop or pick an
image while you write: it shows in the text at once, and filing attaches it to the report (see
[Images in a new report](#images-in-a-new-report)). To attach any other file, edit the saved report.
Attachments are private unless you explicitly share them (see [Attaching files](#attaching-files)).

Agents file the same way over the API:

```sh
curl -sX POST https://<host>/bugreport/machine/reports \
     -H "Authorization: Bearer $LOTEK_PAT" -H 'Content-Type: application/json' \
     -d '{"title":"scan wedges on empty pipeline","body":"steps: ..."}'
```

## What happens next

An admin sets a status and leaves a note. **You see both on your own report**, highlighted:

> An admin marked this **acknowledged**. “Reproduced — tracking it as #481.”

The statuses are `open` → `acknowledged` / `resolved` / `deleted`.

**If an admin deletes your report it stays in your list, marked `deleted`, with their reason.** That is
deliberate: a row that vanished could not tell you it had been removed. Once you have read it, you can
delete the tombstone yourself.

## What you can and cannot do

You can edit or delete **your own** reports at any time (an admin-deleted one can no longer be edited,
only removed). You cannot see, edit or delete anyone else's — someone else's report id looks exactly
like an id that does not exist, on purpose.

Admins see every report and respond to it. An admin cannot rewrite the text of your report; they can
only respond to it.

## Limits

Titles are limited to 200 characters and stored bodies to 20,000 characters. Lists show the newest
500 reports. For file limits, see [Attaching files](#attaching-files).

## Read-only accounts

A viewer-role account can read its own reports but cannot file or change one — the same rule the rest of
the dashboard applies to writes.

## Attaching files

A report can carry files — screenshots, logs, captures, anything. The bytes live in lotek's object
store (SeaweedFS) through the host seam `extras["blobs"]`, under a key namespace reserved for this
extension; the row here is just metadata. Bounds: **25 MiB per file** (tunable — see below), **20
files per report** (fixed), both enforced server-side while the upload streams (never from
`Content-Length`, which the uploader also controls).

### Images in a new report

An image you add before you file the report is uploaded at once and waits for it.

- **Only you can see it.** Anyone else, an admin included, gets the same `404` as for an unknown id. It
  cannot have a public link.
- **Filing attaches the images that the text shows.** The report and its images are saved together or not
  at all. If filing fails, your draft stays on the screen and you can file it again.
- **PNG, JPEG, GIF and WebP only**, up to the same size limit as any attachment. They count towards the 20
  files per report.
- **You can have 20 images waiting.** An image that no report took within 24 hours is deleted.
- If an image is no longer there when you file, the report is filed without it and the page tells you.
- The draft itself is not stored. Closing the tab loses it.

If an upload fails, a dialog says why and what to do next. Your text is not changed.

### Per-install settings (admin)

Two knobs are declared as `[[settings]]` in `lotek-extension.toml`, so lotek renders the form, gates
it to admins and audits every change. Find them at **Settings → Extensions → ⚙ bugreport**.

| Setting | Default | Range | What it does |
|---|---|---|---|
| Share link lifetime (days) | 7 | 1–365 | How long a minted public share link keeps resolving. This is the leak window for an **unauthenticated bearer capability**, so lower is safer; re-sharing an attachment restarts the clock. Existing links keep the expiry they were minted with. |
| Max attachment size (MB) | 25 | 1–200 | Per-file upload ceiling. Raise it for screen recordings, lower it on a small object store. |

The per-file cap bounds ONE file; the 20-attachments-per-report limit is deliberately not tunable, so
the per-file cap cannot be sidestepped by volume.

Both are re-clamped to the ranges above when read (`bugreport/deps.py`), and a value that is not
usable as a number degrades to the shipped default — these size security bounds, so they must never
widen past the declared ceiling even if something upstream hands back a surprise.

**Browser:** the *Files* block on each of your reports — attach, download, share, delete.
**Machine (PAT):**

```
GET    /bugreport/machine/reports/<report_id>/attachments
POST   /bugreport/machine/reports/<report_id>/attachments   (multipart, field name: file)
GET    /bugreport/machine/attachments/<id>
DELETE /bugreport/machine/attachments/<id>
POST   /bugreport/machine/attachments/<id>/share            -> {"share_token": ..., "share_path": "/s/..."}
DELETE /bugreport/machine/attachments/<id>/share
```

Who can see a file is decided exactly where the report's own visibility is decided — **its reporter and
an admin, nobody else** — and a file you may not see is a `404`, never a `403`, so the response never
confirms it exists.

### Public share links

A file is **private when uploaded**. The owner (or an admin) can mint a link that works for anyone who
has it, with no login:

```
https://<lotek>/bugreport/s/<token>
```

Three things worth understanding about that link:

- **The URL is the credential.** Anyone holding it can fetch that one file. Treat it like a password.
- **The token is not a UUID, deliberately.** lotek keys database rows on UUIDv7, which is a millisecond
  timestamp plus a monotonic counter — ordered and time-correlated. That is fine for a primary key and
  a poor secret, because knowing roughly when a file was uploaded shrinks the guessing space. The share
  token is `secrets.token_urlsafe(32)`: 256 bits from the system CSPRNG, with no structure to exploit.
- **Revoke by rotating.** *Stop sharing* removes the link entirely; *New link* mints a fresh token, and
  every previously-issued URL stops working immediately. If an admin tombstones the report, its shared
  links stop resolving too.

The share route is the only unauthenticated surface this extension has, it is declared in the manifest
(`[host] public_prefix = "/s"`) and validated by the host to be a strict sub-path of `/bugreport`, and it
is strictly single-file: a full token returns one file, and there is no anonymous listing, counting,
searching or enumeration anywhere.

### What a browser is allowed to do with an uploaded file

The extension accepts arbitrary bytes and serves them from lotek's own origin, so nothing user-supplied
is ever allowed to execute there:

- The served `Content-Type` is chosen **server-side from the file's magic bytes**, never from the
  uploader's claim. A `.html` page labelled `image/png` is stored and served as
  `application/octet-stream` and downloads.
- Only four formats are ever rendered inline — PNG, JPEG, GIF, WebP — and only when the bytes agree
  with the label. **SVG is never inline**: it is a script-capable document.
- Every download carries `Content-Disposition` (attachment unless it is a verified image),
  `X-Content-Type-Options: nosniff`, `Content-Security-Policy: default-src 'none'; sandbox`,
  `Referrer-Policy: no-referrer` (so a share token never leaks in a `Referer`) and `Cache-Control:
  no-store`.
- An image in a report body loads only from that report's own files. Any other image address in the
  body, including a path on lotek itself, shows as `[image]` text and is never fetched. Without this
  rule, a reporter could make an admin's browser send a request to any page of lotek.
- A report body that lotek cannot render shows as `This body cannot be shown.` The rest of the list
  still loads, and the log names the report.
- The uploaded filename is used only for the download name. The stored object key comes from the row's
  own UUID, so a filename containing path separators has nowhere to go.

### What happens to the bytes if something goes wrong

Attachments live in lotek's object store under a namespace reserved for this extension, and carry no
core `objects` row, which means core's own garbage collector structurally cannot see them. This
extension cleans up after itself where it can:

- If the database commit fails after the bytes are stored, this extension deletes the blob itself before
  re-raising. It is the only party that knows the key at that moment.
- An image in a new report has its row saved BEFORE its bytes. So a killed process leaves a row that the
  cleanup finds, and never bytes that nobody knows of.
- The cleanup of waiting images runs when somebody opens the Bug reports page, at most every 10 minutes in
  each app process. If nobody opens the page, nothing is deleted. It claims a row before it deletes the
  bytes, so it cannot delete an image that is being filed. If the object store refuses, the row stays and
  a later run tries again.

**Known gaps.** Some bytes stay in the store with no row: the files of a report that its reporter deletes,
a file whose bytes the store refuses to delete, and a file on a *saved* report when the process is killed
during the upload. The manifest declares `[host] blob_claims` so that lotek can ask which files still have
a row here, but lotek does not read that key today. Do not rely on it.
