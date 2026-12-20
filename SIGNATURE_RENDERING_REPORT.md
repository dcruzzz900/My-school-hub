# Signature rendering on result sheets

## What changed
- **One shared component:** `templates/partials/result_signature.html` renders both signers. `_result_sheet.html` (used by every result layout, screen, print and PDF)
  calls it twice and has no signature markup of its own. Styles are one block of `.result-signature*` rules in `result-sheet.css`.
- **Image preparation, display only:** `signature_render.py` makes an in-memory copy that is darker and clearer: faint or semi-transparent ink is lifted to near-solid,
  pale ink is darkened (hue kept), a scan on white paper becomes transparent ink, empty margins are trimmed so the writing sits on the line, large images are only
  scaled down. No thickening, blurring or resizing up. If anything goes wrong it falls back to the original image.
- **Originals untouched:** the stored file, the upload route, `signature_filename` and `use_digital_signature` are unchanged.
- **Spacing:** image directly above its line, 2 px apart, max 130 x 48 px, centred, signature + line + name kept together across page breaks.
- **Off means gone:** signature off removes the image, line, space and name (the date stays if its own option is on). No stored image gives an empty line to sign by hand.
- **Print and PDF:** the print page and the Chromium PDF engine wait until every image is loaded and decoded. The fallback reportlab PDF uses the same prepared image and the same size limits.

## Files
New: `signature_render.py`, `templates/partials/result_signature.html`, `tests/signature_scenarios.py`, `tests/test_signature_rendering.py`.
Changed: `templates/_result_sheet.html`, `static/css/result-sheet.css`, `app.py` (signature data URI), `pdf_sheet.py` (fallback PDF), `html_pdf.py`, `templates/result_print.html`, `tests/v103_scenarios.py`
(three assertions about the old markup now describe the new component). No database, migration, calculation, approval or snapshot code touched.

## Tests (`python tests/signature_scenarios.py`: 72 checks, all pass; also run by unittest)
Shown/hidden/no-image/corrupt-upload cases; darkness and opacity of a faint PNG and a pale JPEG; handwriting shape (IoU >= 0.9) and ink area not thickened; stored originals
byte-identical in storage and on disk; one shared template; real Chromium geometry for all three signature placements on screen, in print media and at phone width
(size limit, exact proportions, 0-4 px gap, centred, lines level, name under its line); Chromium PDF with signatures embedded at full resolution with transparency,
rasterised to confirm dark ink with the line right under it; fallback PDF. Deliberately breaking the optimiser or the spacing makes the tests fail.
Existing suites match the original code (v61, v64, v65, v71, v107 and `v155_permissions_admission_http` already had failures before this change).

## Limits
- In the "Right-aligned" placement the columns are narrow, so a long name can wrap to two lines and sit that signer's line one text line higher than the other.
- Not tested: a real phone, a physical printer, Render, R2 storage, `tests/test_v149_file_storage.py` (needs pytest, not installed here).
- The signature quality depends on the upload: a very low-resolution image stays low-resolution; it is never enlarged.
