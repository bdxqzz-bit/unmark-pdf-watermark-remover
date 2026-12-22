# Unmark — PDF watermark remover

A local Python web tool that removes text, image and annotation watermarks from PDFs **without flattening pages or deleting nearby body text**.

Upload a PDF, review the marks it finds, check the live before/after preview, and download a cleaned copy. Everything runs on your machine; uploaded files stay in a temporary folder and are deleted automatically after 60 minutes.

## What it can remove

- **Text watermarks** — rotated or diagonal stamps, large faint lettering, repeated overlays and text matching known watermark words (`CONFIDENTIAL`, `DRAFT`, `SAMPLE`, plus several other languages).
- **Your own words** — add comma-separated keywords such as `ACME CORP, INTERNAL USE`; any text line containing them is removed. Matching is case-insensitive.
- **By text color** — pick a color (for example red) and every text mark drawn in that color is removed. Useful for colored stamps and marks.
- **Image watermarks** — repeated logos, stamps and transparent overlays (for example, a rubber-stamp PNG sitting across the page).
- **Annotations** — `/Watermark`, `/Stamp` and watermark-like `/FreeText` annotations.
- **Text inside Form XObjects** — shared stamps are cloned per page, so cleaning page 2 does not change page 3.

## Why the text survives

The remover edits PDF drawing instructions directly:

- For text, it replaces the selected text-showing operators (`Tj`, `TJ`, `'`, `"`) with empty ones. It does not rasterize or re-type the page.
- For images, it removes only the `Do` drawing operator on the selected pages. The image object is left alone because other pages may share it.
- For Form XObjects, it creates a private copy for each page it changes before editing the copy.

The optional **Aggressive cleanup** switch adds a redaction pass for text marks that the safe editor cannot reach. Redaction works on page areas, so it can delete overlapping body text. The preview shows what will happen before you download.

## Quick start

Requires Python 3.10 or newer.

```bash
python -m venv .venv

# macOS / Linux
source .venv/bin/activate
# Windows (PowerShell)
# .venv\Scripts\Activate.ps1

pip install -r requirements.txt
python app.py
```

Open <http://localhost:3000>. To try the built-in example, click **Try the sample report**, or open <http://localhost:3000/?demo=1>.

Set a different port with `PORT=8080 python app.py`.

## Deploy on Render

The repo includes `render.yaml` for a Render Blueprint. You can also create a **Web Service** by hand with these settings:

| Setting | Value |
| --- | --- |
| Runtime | Python 3 |
| Build command | `pip install -r requirements.txt` |
| Start command | `gunicorn app:app --bind 0.0.0.0:$PORT --workers 1 --threads 2 --timeout 120` |
| Health check path | `/api/health` |
| Instance type | Free |

`.python-version` pins Python 3.12. Use one worker with two threads: job files live on the local disk, and one worker keeps each job in the same process. The free instance sleeps after 15 minutes without traffic, so the next request can take up to a minute. The disk is temporary: a restart clears active jobs, and preview links from before the restart stop working. Each upload still deletes itself after 60 minutes while the instance runs.

## How to use it

1. Drop a PDF on the page, choose a file, or try the sample.
2. Review the detected marks. Each card shows what it is, where it appears and why it was flagged. Untick anything you want to keep.
3. Optionally add extra words, choose a page range such as `1-3, 5`, or switch on Aggressive cleanup.
4. Check the **Before / After**, **Detected** (with region boxes) and **Cleaned** views. Drag the divider or use the arrow keys.
5. Click **Remove & download PDF**. The cleaned file downloads straight away and the result panel shows what changed.

The server enforces these limits:

- PDF only, up to 60 MB
- up to 400 pages
- no password-protected PDFs (remove the password first)

## How detection works

1. **Text** — visible spans are read from MuPDF's display list, including size, rotation, opacity, color and page position. Equal-looking spans are grouped across pages and scored for watermark signals: watermark keywords, rotation, large size compared with body text, low opacity, light color, page coverage and repetition. Normal headings, footers and sentences mentioning "draft" or "confidential" are not auto-selected.
2. **Images** — placements are grouped by image content. Full-page scans are ignored. Repeated, centered, tilted or transparent images are flagged; small repeated logos can appear as an unticked suggestion.
3. **Annotations** — stamp and watermark annotations are always candidates. Free-text annotations need a watermark keyword, low opacity, repetition or a large overlay area.
4. **Custom keywords** — matched directly against text spans and annotation text when you type them, without changing the analysis.

## Use with an AI agent (MCP)

The repo includes an [MCP](https://modelcontextprotocol.io) server so an AI agent can find and remove watermarks in your PDFs. It uses the same detection and removal code as the web page. It has two modes:

- **Local mode** (stdio): the tools take file paths on your machine.
- **Remote mode** (streamable HTTP): the tools take the PDF as base64 and return the cleaned PDF as base64 and/or a download link. A secret token guards the endpoint. This mode can run on Render.

```bash
pip install -r requirements-mcp.txt
```

### Local mode

Add the server to your MCP client (Claude Desktop, Cursor, Codex, and other MCP clients). Use the full path to the Python inside `.venv` and to `mcp_server.py`:

```json
{
  "mcpServers": {
    "unmark-pdf": {
      "command": "/full/path/to/.venv/bin/python",
      "args": ["/full/path/to/mcp_server.py"]
    }
  }
}
```

On Windows use `.venv\\Scripts\\python.exe`. Start the server by hand with `python mcp_server.py` (stdio transport).

Local tools:

| Tool | Purpose |
| --- | --- |
| `analyze_pdf(path)` | Returns the page count and a ranked list of watermark candidates. Each candidate has an id, kind, label, 1-based pages, mark count, confidence, reasons and, for text, the hex color. It does not change the file. |
| `remove_watermarks(path, output_path?, candidate_ids?, keywords?, colors?, pages?, aggressive?, all_candidates?)` | Removes the chosen marks and writes a new PDF. The default output is `<name>-clean.pdf` next to the source. It returns the output path, the selection used, removal stats and warnings. |

### Remote mode

Start the HTTP server with a secret token. The token is required. Without it, the server does not start.

```bash
MCP_AUTH_TOKEN=choose-a-long-secret python mcp_server.py --http --port 8000
# URL:    http://127.0.0.1:8000/mcp
# Health: http://127.0.0.1:8000/health
```

Clients send the token in a header or in the URL:

```json
{
  "mcpServers": {
    "unmark-pdf-remote": {
      "url": "https://unmark-pdf-mcp.onrender.com/mcp",
      "headers": { "Authorization": "Bearer YOUR_MCP_AUTH_TOKEN" }
    }
  }
}
```

Some clients accept only a URL. For those, add `?token=YOUR_MCP_AUTH_TOKEN` to the end of the URL.

Remote tools (the path tools are hidden in this mode):

| Tool | Purpose |
| --- | --- |
| `analyze_pdf_base64(filename, pdf_base64)` | Same analysis, but the PDF is sent as base64. |
| `remove_watermarks_base64(filename, pdf_base64, candidate_ids?, keywords?, colors?, pages?, aggressive?, all_candidates?, return_mode?)` | Removes the chosen marks and returns `output_base64` and/or `download_url`. `return_mode` is `auto`, `base64`, `link` or `both`. With `auto`, the result has a download link when `PUBLIC_BASE_URL` is set, else base64. |

Download links look like `https://<service>.onrender.com/files/<random-id>`. The id is random and the link works without the token for 30 minutes. It stops working if the server restarts or sleeps. The server stores links under `instance/mcp-links/` (or `MCP_FILES_DIR`) and deletes them when they expire. Inline base64 output is limited to 12 MB. The cleaned PDF is never written to the input path.

### Deploy the MCP server on Render

The repo has two services in `render.yaml`: the web app (`unmark-pdf`) and the MCP server (`unmark-pdf-mcp`). To create the MCP service by hand:

| Setting | Value |
| --- | --- |
| Runtime | Python 3 |
| Build command | `pip install -r requirements-mcp.txt` |
| Start command | `python mcp_server.py --http --port $PORT` |
| Health check path | `/health` |
| Environment | `MCP_AUTH_TOKEN` = a long random secret (required), `PUBLIC_BASE_URL` = `https://unmark-pdf-mcp.onrender.com` |
| Instance type | Free |

Use the real service URL in `PUBLIC_BASE_URL` if the service name is different. Without `PUBLIC_BASE_URL`, the server returns base64 instead of links.

To test a deployed endpoint from your machine:

```bash
MCP_REMOTE_URL=https://unmark-pdf-mcp.onrender.com/mcp \
MCP_AUTH_TOKEN=your-secret \
python scripts/test_mcp_remote.py
```

The script checks `/health`, checks that a call without a token gets 401, sends a test PDF as base64, removes the red watermark, checks the cleaned PDF and checks the download link.

The agent can pick `candidate_ids`, pass `keywords` such as `"CONFIDENTIAL, ACME"`, or pass `colors` such as `["#ff0000"]` to remove all text drawn in that color. With no choice it uses the auto-detected candidates, or all candidates when `all_candidates` is true. The input PDF is never changed. Limits are the same as the web page: PDF only, up to 60 MB and 400 pages.

Example prompts for a local agent:

- "Remove the watermarks from /home/me/report.pdf and tell me what was removed."
- "Find the red watermark text in /home/me/iso.pdf and remove only that color."
- "Clean pages 1-3 of /home/me/draft.pdf from the word DRAFT."

## API

The web interface uses these JSON endpoints:

| Method | Path | Purpose |
| --- | --- | --- |
| `POST` | `/api/analyze` | Upload a PDF (`multipart/form-data`, field `file`). Returns a job id, page info and candidates. |
| `POST` | `/api/sample` | Analyze the bundled sample PDF. |
| `GET` | `/api/jobs/<job_id>/thumb/<page>` | JPEG thumbnail, zero-based page index. |
| `POST` | `/api/preview` | Render before/after images, overlay boxes and page stats for one page. |
| `POST` | `/api/remove` | Clean the PDF and return it as an attachment. Stats are in the base64url-encoded `X-Removal-Stats` header. |
| `DELETE` | `/api/jobs/<job_id>` | Delete a job and its files immediately. |

Preview and remove requests accept:

```json
{
  "job_id": "…",
  "candidate_ids": ["text-…", "image-…"],
  "keywords": "ACME CORP, INTERNAL USE",
  "colors": ["#ff0000"],
  "page": 0,
  "scope": { "mode": "all", "range": "" },
  "aggressive": false
}
```

For a custom range use `"scope": {"mode": "custom", "range": "1-3, 5"}`. `page` is ignored by `/api/remove`.

## Project layout

```text
app.py                         Flask app, jobs, API and download handling
mcp_server.py                  MCP server (stdio and streamable HTTP) for AI agents
scripts/test_mcp_remote.py     End-to-end check for a deployed remote MCP endpoint
watermark_remover/
  content.py                   Content-stream tokenizer, font decoding, text operator filter
  detector.py                  Text, image and annotation watermark detection
  formfilter.py                Form XObject text filtering and image draw removal
  remover.py                   Page-range parsing, per-page removal, rendering helpers
templates/index.html           Single-page interface
static/app.js, styles.css      Front-end logic and design
static/fonts/                  Bundled DM Sans and Fraunces fonts (SIL OFL 1.1)
static/sample-watermarked.pdf  Demo report
scripts/make_sample.py         Rebuilds the sample and hero images
tests/                         Pytest suite for core logic and API flows
```

## Tests

```bash
pip install -r requirements-dev.txt
pytest -q
```

The suite covers text overlays with body text preserved, keywords, page ranges, shared image watermarks, annotations, shared/nested Form XObjects, false-positive checks, limits and the full sample upload → preview → download flow.

To rebuild the sample PDF and the two landing-page images:

```bash
python scripts/make_sample.py
```

Pillow is only needed for that script.

## Limitations

- Watermarks that are **part of a scanned page or exported as vector outlines** are not separate PDF objects. The tool does not paint over or inpaint pixels, so those marks remain. Use a PDF export that keeps editable text, or rebuild the source document.
- A watermark drawn directly into a full-page background image cannot be separated from the page image.
- Text using an unusual custom font encoding without a `ToUnicode` map may not be matched safely. It is reported as a leftover; Aggressive cleanup can redact it if it is on the page layer.
- Not every watermark keyword list is complete. Add your own words in the keyword box.
- The app is designed to run locally. It has no user accounts or access control, so do not publish it on the public internet as-is.

## Privacy and fonts

Uploaded PDFs and derived previews are stored only under `instance/jobs/` and removed after one hour (or immediately when you click **Replace file** / **Open another PDF**). No analytics, accounts or external services are called. Fonts are bundled locally, so fonts do not load from a third-party server. DM Sans and Fraunces are distributed under the SIL Open Font License; license texts are in `static/fonts/`.
