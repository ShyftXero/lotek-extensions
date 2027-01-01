# Saved report content parity

## Verified defects

The prose editor flattened its document before saving.
That operation removed marks, list structure, links, and inline images.
An image-only override became empty and reset to default prose.
The screenshots do not prove that this caused the operator's observation.

DOCX links added after template rendering could reload the source template.
The HTML inline-image replacement retained its placeholder prefix.
A browser then received an invalid image URL.

## Content path

```mermaid
flowchart LR
    E[Shared editor document] --> S[Validate and save]
    S --> B[ReportBoard text columns]
    B --> C[Reload and build scoped context]
    C --> H[Interactive HTML]
    C --> W[DOCX]
    W --> P[Gotenberg PDF]
```

Keep legacy plain text readable.
Store rich prose as a serialized ProseMirror document in the existing text columns.
No schema migration is required.
Resolve meaningful overrides and default deduplication through `scribble.prose`.
Empty documents reset to defaults.
Unformatted default copies do not create overrides.
Image-only documents remain overrides.

## Supported content

Preserve paragraphs, headings, bold, italic, underline, strike, code, lists, links, and hard breaks.
Preserve uploaded inline images and figure captions.
Allow HTTP, HTTPS, and mailto links.
Resolve image IDs only through the current report's included artifact map.
Show a visible placeholder when an image is unavailable, excluded, or belongs to another report.
Do not fetch external image URLs.

Reject unsupported nodes, marks, unsafe links, malformed documents, and excessive nesting before saving.
Reject documents above 256 KiB.
Keep the prior saved values when validation fails.
Render unsupported historical content as escaped text rather than dropping it.
AI rephrase returns plain text.
The editor tells the operator to review formatting and images after rephrase.

## Composition

Apply the same saved section order and visibility to all renderers.
Apply an explicit layout preview to DOCX and PDF as well as HTML.
Do not add sections absent from the selected layout.
Custom DOCX templates opt into generated sections with existing section markers.
Unmarked custom templates retain their authored content and receive no generated appendices.

The bundled DOCX template uses `scope_limitations_rich` for rich scope prose.
Legacy custom templates can still use the plain `scope_limitations` paragraph list.
Use `{{r scope_limitations_rich }}` to preserve rich formatting in a custom DOCX template.
Create prose links and images before `DocxTemplate.render()`.
Do not create template relationships after rendering.

Navigation links refer to rendered sections only.
Section jumps reveal collapsed content, including repeated jumps to the same anchor.

## Regression runs

The extension suite uses one saved fixture with distinguishable report and default sentinels.
It compares normalized content, section order, visibility, and images.
Set `SCRIBBLE_TEST_PDF_URL` to enable actual PDF conversion and extraction.
Run the browser test on an allowed browser host.

```sh
cd scribble
SCRIBBLE_TEST_PDF_URL=http://127.0.0.1:3000 \
  uv run --extra dev pytest tests/test_report_content_parity.py -q
```

The real core mount regression lives at `tests/mounted/report_prose_core.py`.
Stage its source in the core test harness with the candidate Scribble wheel.
Run all bundled extensions with the core harness.
The regression uses real PostgreSQL, object storage, CSRF, and engagement membership checks.

```sh
cp ../lotek-extensions/scribble/tests/mounted/report_prose_core.py \
  tests/test_scribble_prose_parity_mounted.py
SCRIBBLE_TEST_PDF_URL=http://127.0.0.1:3000 \
  uv run --no-sync pytest tests/test_scribble_prose_parity_mounted.py -q
```

This change does not deploy or release Scribble.
