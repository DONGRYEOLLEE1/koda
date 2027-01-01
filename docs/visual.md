# Screen evidence

**English** · [한국어](visual.ko.md) · back to the [README](../README.md)

koda can use the screen as evidence while it codes. The agent renders a page headless, parses a capture or a render with a vision model, and compares two screens in code; the verifier has the results in the tool log, as evidence, while the agent's answer counts as a claim. There is no GUI-driving agent: the three tools only read the workspace and write under `.koda/renders/`.

[Scenarios](#scenarios) · [Tools](#tools) · [Files](#files) · [Install](#install) · [Settings](#settings) · [Limits](#limits)

## Scenarios

Requests go through the TUI, `koda chat` or `koda run` as usual. An analysis-only question such as "what is broken in this capture?" works too, and changes nothing. After an ordinary change to a page the agent renders it once to look for console errors and an empty page. Without a browser it checks what it can, says that it has not seen the screen, and leaves your own browser alone. Three kinds of request need more:

| | Request | What the agent does |
|---|---|---|
| Screenshot bug fix | "The title overlaps the menu like in bug.png. Find the cause, fix it and render again to check." | `parse_screen(bug.png)` lists the elements and the overlap issue. The agent finds the source by the element's text, edits it, then `render_page` and `parse_screen` on the render confirm the issue is gone. |
| Refactor that must not change the screen | "The four cards are copy-pasted. Pull them into a data array and one template function. The screen must stay exactly the same." | `render_page(..., name="before")` before any edit, `render_page(..., name="after")` after it, then `screen_diff` must say `Equal`. A baseline taken after the first edit proves nothing. |
| Design gap | "Match design.png. Add the missing section and fix the text that differs." | `parse_screen(design.png)` gives the design's size, the agent renders the page at that viewport, and `screen_diff(design.png, render)` lists missing elements and text mismatches. What remains is reported, not hidden. |

How the verifier reads this evidence: [architecture.md](architecture.md#how-a-change-is-judged).

## Tools

The main agent and sub-agents can use the available screen tools. Only a `script` on a localhost URL requires approval. A tool that cannot run reports `error` and the reason.

If the selected local model advertises `input_modalities` as `["text"]` in `/models`, in its entry or under `architecture` there, koda omits `analyze_image` and `parse_screen` unless you set `VISION_MODEL`. You can still render pages and use `screen_diff` to compare DOM boxes, identical images or existing screen parses. `render_page` then reminds the agent that it has not seen the picture, so that the answer says so. A comparison that needs a new image parse explains which setting to use. If the server omits its input types, the image tools remain available.

### `render_page(target, viewport="1280x800", name="", full_page=False, script="")`

- `target` is an HTML file inside the workspace (opened as `file://`) or a URL starting with `http://localhost` or `http://127.0.0.1`. Anything else is refused.
- Headless chromium (without it the WebKit of macOS), device scale factor 1, animations disabled, caret hidden, `Math.random` pinned and a clock that begins at noon of the day and goes on only with the frames and timers of the page, so two renders of the same source on one day are byte-identical. With a `script` the real clock runs. `viewport` is `WxH` with each side 200 to 2000 and at most 2.4 megapixels; `full_page=True` captures the document up to 4000px high. A PNG over 5MB is discarded with an error.
- Network: for a file target only `file:` requests under the workspace (minus `.koda/`, except `.koda/renders/`) and `data:` URLs load; for a localhost target only the same origin, WebSockets included, with redirects checked against the same rule. A page may also ask the other servers that koda has started in this session or that run in the project folder, whoever started them, so that a front end is seen together with its back end; a page opened as a file only when no `script` runs in it. Everything else is aborted and counted as blocked, except an address on this machine at which no server listens: that is an error of the page; popups are closed, and workers get no further either.
- Output: `<name>.png`, `<name>.dom.json` (visible DOM boxes with type, text and pixel bbox) and `<name>.meta.json`. `name` defaults to the target path with `/` replaced by `_` (`site_index`), or `host_port` and the path for a URL (`localhost_3000_app`). Rendering over the same name replaces the files and drops the old general parse. The metadata records the SHA-256 digests of both the PNG and the DOM. If a write fails, koda restores the previous capture. A render that exceeds the PNG limit leaves the previous capture intact.
- `script` is JavaScript that runs in the page before the picture is taken: the agent presses buttons, types, and gets back what it returns, so an app is tried and not only looked at. `await` works, a script has ten seconds, `confirm` is answered with yes, and what dialogs and the hints at form fields said is reported. When the page shown is not the one that was asked for, as behind a login, its address is reported, too, and so is that of a file the server sends to be saved. Each render begins with an empty storage. A script on a localhost URL can change what that server keeps, so it needs approval.
- First line: `Rendered · .koda/renders/<name>.png · 1280x800 · console errors: N · outside requests blocked: M · DOM elements: K`, then the file URL, the DOM file path and up to ten console errors.

### `parse_screen(path, focus="")`

- `path` is a workspace image (`png`, `jpg`, `jpeg`, `webp`, up to 5MB) or a render under `.koda/renders/`.
- The vision model returns a scene summary and up to 80 elements of 16 types (`BUTTON`, `LINK`, `TEXT`, `HEADING`, `INPUT`, `CHECKBOX`, `RADIO`, `SWITCH`, `DROPDOWN`, `IMAGE`, `ICON`, `CARD`, `LIST_ITEM`, `NAV`, `DIALOG`, `OTHER`) with the visible text and a bbox normalized to 0 to 1000. Code renumbers the ids, clamps the boxes and computes the issues (`overlap` between leaf elements, `out_of_bounds`); the model is never asked for issues.
- The general analysis is saved as `.koda/renders/<name>.parse.json`. Reuse requires the same path, bytes, render metadata, parser version and vision model. A text-only session can compare existing general analyses. `focus` requests a fresh analysis of one area or topic and saves it separately under `<name>~focus-<hash>.parse.json`. If the input changes while the model is working, koda discards the reply.
- First line: `Elements: N · issues: M · size WxH · saved in .koda/renders/<name>.parse.json`, then the scene, one line per element (`e1 HEADING "오늘의 추천" [40,120,420,180]`) and the issues.

### `screen_diff(before, after, tolerance=0)`

- Inputs are render PNGs, workspace images or `.parse.json` paths.
- For a render, koda checks its files together before comparing. If their digests disagree or a required file is missing, render again under a new name. Older captures without a DOM digest can still show differences. Their DOM alone cannot establish equality. Older analyses can be opened by passing the JSON paths explicitly.
- Identical PNG bytes end the call at once with `Equal · pixels identical`. Two renders with DOM boxes are compared in pixels (`DOM comparison`, default tolerance 2px). When either input is a workspace image, both are parsed with the vision model and compared in the normalized space (`VLM comparison`, default tolerance 30), which requires the same image size.
- DOM diffs match elements by type and text, then by proximity. VLM diffs match by normalized text alone, then by proximity, and report a pair whose types differ separately as `type_changed`, along with text-less containers present on one side only as `container_diff`; neither affects `equal`, and the second line lists their counts and says that moves and type changes hold the error of the vision model (`Note: type changed t · container differences c · …`). The result lists `missing`, `added`, `text_changed` and `moved`, and `equal` holds only when all four are empty. The first line is the verdict: `Equal · DOM comparison · elements matched N/N · moved 0 · text changed 0 (tolerance 2px)` or `Differences: K · VLM comparison · missing a · added b · text changed c · moved d (tolerance 30)`.
- Two renders of an unchanged workspace carry a `source identical (not evidence for a refactoring)` mark. A file under `.koda/renders/` that changed outside koda is refused; one left by an earlier run is accepted with a note.
- Saved as `.koda/renders/<before>__<after>.diff.json`.

## Files

Everything lives in `<workspace>/.koda/renders/`: `<name>.png`, `<name>.dom.json`, `<name>.meta.json`, `<name>.parse.json` (a workspace image is saved as `src__<path>.parse.json`) and `<before>__<after>.diff.json`. For workspace images, `/` becomes `_`, literal underscores become `%5F`, and non-PNG names include the extension, as in `src__shots_bug~jpg.parse.json`. Use the path printed by the tool. koda puts a `.gitignore` next to that folder, so git doesn't show it. `.koda` is excluded from the workspace diff the verifier reads, and `read_file` cannot open these files; the agent passes the paths from one tool to the next.

## Install

On macOS `render_page` works without installing anything: it draws the page with the WebKit that comes with the system, in about a second, without a window and without your own browser. For renders in Chromium, which are used when they are there, and on Linux the tools need the `visual` extra (Playwright) and a chromium build:

```sh
uv sync --extra tui --extra visual
.venv/bin/python -m playwright install chromium
```

Without a browser, `render_page` reports an error. A model with image input can still analyze and compare existing screenshots. For a uv tool install, add `visual` to the extras (`"koda[tui,visual] @ git+https://github.com/DONGRYEOLLEE1/koda"`) and run `"$(uv tool dir)/koda/bin/python" -m playwright install --with-deps chromium`.

## Settings

Image calls use the main model with thinking off unless you set a separate vision model.

| Variable | Default | Meaning |
|---|---|---|
| `VISION_MODEL` | empty | Model for image calls. Set this to use a different model for images. |
| `VISION_BASE_URL` | empty | Endpoint for that model; empty uses that of the main model. As with the main model, the address says who serves it. |
| `VISION_API_KEY` | empty | Key for the image endpoint. If empty, koda uses the key for that address. Set `VISION_BASE_URL` explicitly to keep the vision key bound to that endpoint when switching the main model to another server. |
| `VISION_STRUCTURED_METHOD` | empty | `json_schema` or `function_calling` for the vision model alone; empty follows `STRUCTURED_METHOD` at the same scheme, host and port as the main model. Elsewhere the provider sets the default. |

Measured on a local llama.cpp server (Qwen3.6-35B-A3B with its mmproj): one 1280x800 parse took about 43 seconds and returned 21 elements with correct Korean text.

## Limits

- Colors and fonts are not compared. The diff sees element types, text and positions only.
- An `overlap` issue is raised when two leaf elements collide: IoU 0.2 or more, or 30% of the smaller box covered. For leaf pairs full containment counts too, since a heading that swallows a menu link whole is exactly the fault being looked for. The 90% nesting exception applies only where nesting is legitimate: a leaf inside a NAV or DIALOG, an ICON or INPUT holding another leaf, or the same label reported twice.
- A localhost server that sends the page without an HTML content type (none, `text/plain`, `application/octet-stream`) still gets rendered as HTML by Chromium, while WebKit treats it as a browser does; either way the type is named. Opening the file path directly avoids the problem.
- Vision model coordinates carry error, and so do the `moved` and type changes of a VLM diff. Look at missing elements and text changes first. DOM diffs between two renders are exact.
- If the model answers in pixels, one coordinate above 1000 makes koda read all boxes as pixels. Where there is none, as in a small image, they are read as normalized and land in the wrong place.
- The render blocks every external network request. A page that loads CSS, fonts or scripts from a CDN renders without them; vendor those files into the workspace.
- A page opened as a file is treated as a browser treats it: `import` of a module and `fetch` of a file next to it fail. The console line says so. Render the page from a local server instead.
- WebKit draws as Safari does, so fonts and form controls look a little different from Chromium. It draws into a window that is never shown, with sound and speech off, and without your clipboard, camera or keyboard. A link that belongs to another app, such as `mailto:`, opens nothing and is named instead.
- Pixel-identical renders prove equality, but a pixel difference is not evidence of a layout difference. Compare with `screen_diff`.
- A design taller than the viewport is rendered with the viewport height set to the design height, not with `full_page`, so that the two sizes match.
- What the agent has rendered or looked at stands below its tool line in the TUI: drawn in Ghostty and kitty, where a click opens it large beside the conversation, and a line with its name in any other terminal, where a click opens it in the viewer of your system. `koda run` and `koda chat` print where the file is.
- `parse_screen` and `screen_diff` read images in the workspace only; copy others into it first.
