# Bugreport uploads

Save the report before inserting an image or attaching a file.
The create editor blocks image insertion and sends no upload request.
Your title and body stay in the form when validation fails.

```mermaid
flowchart LR
    Draft[Draft report] --> Save[Save report]
    Save --> Editor[Edit saved report]
    Editor --> Image[Insert raster image]
    Image --> Attachment[Store report attachment]
    Attachment --> Body[Save body reference]
    Body --> Read[Reload and read]
    Editor --> File[Attach file]
    File --> Attachment
```

## Supported controls and limits

- Insert one PNG, JPEG, GIF, or WebP image with the image picker, paste, or drop.
- Use **Attach** for any file type, including logs, archives, and documents.
- Other formats download as opaque files. SVG and HTML do not display inline.
- Each report accepts at most 20 attachments. Inline images count toward this limit.
- The default per-file limit is 25 MiB. The host administrator can set 1 to 200 MiB.
- The form shows the current limit. The server also enforces it while reading the upload.

The editor uses a transient raster data preview under the host's `img-src 'self' data:` policy.
It does not use a blob preview or change CSP.
The preview never enters the saved body.
Save the edited report after the image upload completes to persist its body reference.
Do not close the page while an image upload is pending.

## Routes and access

All browser routes below include the configured extension mount prefix.
The default prefix is `/bugreport`.

| Control | Route | Response |
|---|---|---|
| Image insertion | `POST /<report_id>/api/artifacts` | Image ID and raw URL |
| Image rendering | `GET /<report_id>/api/artifacts/<attachment_id>/raw` | Stored raster bytes |
| File attachment | `POST /<report_id>/attachments` | Form redirect, or JSON for the browser enhancement |
| File download | `GET /attachments/<attachment_id>/download` | Stored bytes with download safeguards |

Uploads use multipart field `file`, the browser session, and the form CSRF token.
The enhanced controls also send a UUIDv7 `upload_id` for each selected upload.
Retries reuse that ID and return the existing attachment, including after a lost response.
An upload ID cannot be reused for another report or uploader.
The reporter and an administrator can see attachments.
Other users receive 404 for private reads and uploads.
A raw image URL must name the report that owns its attachment.
The reporter alone can edit the report body.

The separate machine file route is `POST /machine/reports/<report_id>/attachments`.
It requires an application PAT with `write` scope, not a browser session or GitHub token.

## Failures and retry

The enhanced forms keep the draft and selected file after a failed request.
A successful file upload refreshes the file list without replacing the editor.
Image failures remove only the transient preview. They preserve selected draft text.
The editor blocks report save while an image upload is pending.
It shows errors for invalid images, limits, permissions, missing reports, and unavailable storage.
The image outbox uses bounded retries for temporary failures.
After a terminal failure, insert the image again to retry.

Without JavaScript, the body textarea remains usable.
Rejected create and edit values return in the same response instead of a lossy redirect.
