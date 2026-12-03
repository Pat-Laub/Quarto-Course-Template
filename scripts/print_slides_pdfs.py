#!/usr/bin/env python3
"""
Convert the RevealJS decks to PDF with Reveal's own print-pdf mode.

Replaces decktape_pdfs.py without the decktape Node.js package: each deck is
loaded in headless Chrome with ?print-pdf appended, which makes Reveal lay
every slide out as a fixed-size page (the deck's configured 1120x700), and
Chrome's --print-to-pdf captures that print view. pdfMaxPagesPerSlide=1 is
passed through the query string (Reveal merges query params into its config)
so an overflowing slide is clipped to one page, like decktape's screenshots.

Differences from the decktape output: pages are the deck's 1120x700 rather
than decktape's 1280x720 viewport, and text/vector graphics stay vector
instead of being screenshot pixels — smaller files, selectable text.

The output directory is served as-is through a small local HTTP server that
rewrites each .slides.html on the fly before Chrome sees it:
  1. Swap YouTube iframes for thumbnail <img> tags — iframes don't render
     reliably under headless Chrome, leaving grey boxes in the PDF.
  2. Inject a requestAnimationFrame shim, without which Reveal's print-view
     setup stalls and prints one blank page (see RAF_SHIM_JS).
The rest of what the print view needs — 16:9 pages, live-view slide numbers
and Quarto's per-slide footers, which Reveal's print view drops — is done by
print-fixes.js in the annotate extension, which every deck already loads. It
therefore applies equally when a deck's own ?print-pdf view is opened in a
browser, which is how the annotation panel's printer button saves a lecture's
ink with the slides.

(The menu icons that decktape had to hide with injected CSS are already
hidden by Quarto's own html.print-pdf rules in print view, and annotate.js's
buttons and ink layers by the matching rules in annotate.scss — which is also
why slide annotations don't reach these PDFs.)

Config (environment variables):
  CHROME_PATH        path to the Chrome/Chromium binary (else common
                     locations and PATH are searched)
  PRINT_SLIDES_JOBS  parallel Chrome processes (default min(4, cpu, n))

Usage (post-render): reads QUARTO_PROJECT_OUTPUT_FILES.
Usage (manual):      python scripts/print_slides_pdfs.py [docs/**/*.slides.html]
"""

import concurrent.futures
import http.server
import os
import re
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from glob import glob
from urllib.parse import quote

OUTPUT_DIR = "docs"

YOUTUBE_IFRAME_RE = re.compile(
    r'<iframe\b[^>]*\bsrc="https?://www\.youtube\.com/embed/([\w-]+)[^"]*"[^>]*>\s*</iframe>',
    re.IGNORECASE,
)

# Make requestAnimationFrame resolve under --virtual-time-budget.
#
# Reveal builds the print view in PrintView.activate(), an async method that
# awaits four requestAnimationFrames: the last one gates the step that
# actually appends the finished `.pdf-page` boxes to the document. rAF
# callbacks only run when the compositor produces a frame, and under
# --virtual-time-budget headless Chrome stops producing them once the page
# goes idle — so that final callback never fires. Everything earlier in
# activate() has already run (the @page rule is injected, the body is
# resized), but no page is ever appended, and Chrome prints a single blank
# page. Which decks lose depends on whether activate() started synchronously
# at init or from the `load` event, so it looks arbitrary: it hit every deck
# in this template, and in bigger courses only some decks failed until
# several Chromes ran in parallel (PRINT_SLIDES_JOBS>1).
#
# Routing rAF through setTimeout makes those awaits depend on the timer
# queue, which --virtual-time-budget fast-forwards, so the chain always
# completes. Injected into <head> so it is in place before reveal.js loads,
# and gated on print-pdf so it only ever affects the copy this server hands
# to Chrome, never the decks published to docs/. (Printing wants the layout
# finished as fast as possible; there is no animation to keep smooth here.)
RAF_SHIM_JS = """<script>
(function () {
  if (!/print-pdf/gi.test(window.location.search)) return;
  window.requestAnimationFrame = function (cb) {
    return setTimeout(function () { cb(performance.now()); }, 0);
  };
  window.cancelAnimationFrame = function (id) { clearTimeout(id); };
})();
</script>"""


def find_chrome():
    """Locate a Chrome/Chromium binary: CHROME_PATH, common paths, then PATH."""
    candidates = [
        os.getenv("CHROME_PATH"),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        path = shutil.which(name)
        if path:
            return path
    return None


CHROME = find_chrome()


# Download each video's thumbnail at most once per build and serve it from
# this process: Chrome reliably paints same-origin images into the printed
# PDF, whereas remote (i.ytimg.com) images loaded fine but were skipped
# during print rasterisation of the large print-view document. The threaded
# server may call this concurrently for the same id; a duplicate download is
# harmless, and dict writes are atomic under the GIL.
_thumbnail_cache = {}

THUMBNAIL_PATH_PREFIX = "/__yt-thumb/"


def _thumbnail_bytes(video_id):
    """
    Best available YouTube thumbnail for video_id, as JPEG bytes (or None).

    maxresdefault.jpg is the highest resolution but 404s on many older videos;
    hqdefault.jpg exists for every video.
    """
    if video_id not in _thumbnail_cache:
        data = None
        for name in ("maxresdefault", "hqdefault"):
            url = f"https://i.ytimg.com/vi/{video_id}/{name}.jpg"
            try:
                req = urllib.request.Request(
                    url, headers={"User-Agent": "Mozilla/5.0"}
                )
                with urllib.request.urlopen(req, timeout=15) as resp:
                    if resp.status == 200:
                        data = resp.read()
                        break
            except urllib.error.HTTPError:
                continue  # maxresdefault missing (404) -> try hqdefault
            except urllib.error.URLError:
                break  # network hiccup -> give up; the <img> will 404
        _thumbnail_cache[video_id] = data
    return _thumbnail_cache[video_id]


def _replace_youtube_iframe(match):
    full = match.group(0)
    video_id = match.group(1)
    # Give the <img> the iframe's box (width/height are usually percentages
    # like 100%/80%). Without an explicit height the thumbnail renders at its
    # natural ~700px and no longer fits under the slide heading; an <img> is
    # monolithic in print fragmentation, so one that crosses its page
    # boundary is pushed to the next page, where the .pdf-page's
    # overflow:hidden clips it — it silently vanishes from the PDF (along
    # with everything after it on the slide).
    styles = []
    for prop in ("width", "height"):
        val = re.search(rf'{prop}="(\d+%?)"', full)
        if val:
            size = val.group(1)
            styles.append(f"{prop}:{size if size.endswith('%') else size + 'px'}")
    styles.append("object-fit:contain")
    return (
        f'<img src="{THUMBNAIL_PATH_PREFIX}{video_id}.jpg"'
        f' style="{";".join(styles)}" alt="YouTube thumbnail">'
    )


class RewritingHandler(http.server.SimpleHTTPRequestHandler):
    # Silence per-request access logging — with several Chrome instances
    # hitting the server in parallel it just floods the terminal.
    def log_message(self, *args, **kwargs):
        pass

    # Chrome gets terminated once its PDF is written (it never exits by
    # itself; see print_to_pdf), so in-flight requests routinely die with a
    # broken pipe. Swallow those instead of spraying tracebacks into the
    # quarto render log.
    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        path = self.path.split('?', 1)[0].split('#', 1)[0]
        if path.startswith(THUMBNAIL_PATH_PREFIX) and path.endswith('.jpg'):
            video_id = path[len(THUMBNAIL_PATH_PREFIX):-len('.jpg')]
            data = _thumbnail_bytes(video_id)
            if data is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header('Content-Type', 'image/jpeg')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path.endswith('.slides.html'):
            fs_path = self.translate_path(path)
            try:
                with open(fs_path, 'rb') as f:
                    body = f.read()
            except OSError:
                self.send_error(404)
                return
            text = body.decode('utf-8', errors='replace')
            text = YOUTUBE_IFRAME_RE.sub(_replace_youtube_iframe, text)
            if RAF_SHIM_JS not in text and '<head>' in text:
                text = text.replace('<head>', f'<head>{RAF_SHIM_JS}', 1)
            body = text.encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'text/html; charset=utf-8')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        super().do_GET()


def start_local_server(directory):
    handler_class = lambda *args, **kwargs: RewritingHandler(
        *args, directory=directory, **kwargs
    )
    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), handler_class)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    port = server.server_address[1]
    return server, f"http://127.0.0.1:{port}"


def _pdf_complete(path):
    """True when `path` looks like a fully written PDF (%PDF ... %%EOF)."""
    try:
        size = os.path.getsize(path)
        if size < 1024:
            return False
        with open(path, "rb") as f:
            if f.read(5) != b"%PDF-":
                return False
            f.seek(-1024, os.SEEK_END)
            return b"%%EOF" in f.read()
    except OSError:
        return False


def _pdf_page_count(path):
    """Number of page objects in a written PDF (0 if unreadable)."""
    try:
        with open(path, "rb") as f:
            return len(re.findall(rb"/Type\s*/Page\b", f.read()))
    except OSError:
        return 0


def _deck_slide_count(path):
    """Number of <section> tags in the deck file — an upper bound on slides."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return len(re.findall(r"<section\b", f.read()))
    except OSError:
        return 0


def print_to_pdf(url, output, timeout=240, deck=None, attempts=3):
    """Print the deck at `url` (already in print-pdf mode) to `output`.

    A safety net for the blank-page failure RAF_SHIM_JS fixes: if Chrome ever
    still captures the page before Reveal lays out the print view, the PDF is
    a single blank page. Detect that signature (a one-page PDF for a
    multi-section deck) and retry after a short settle delay; accept the last
    attempt either way, warning so the deck can be re-run.
    """
    expected = _deck_slide_count(deck) if deck else 0
    for attempt in range(1, attempts + 1):
        _print_once(url, output, timeout)
        if expected <= 1 or _pdf_page_count(output) > 1:
            return output
        if attempt < attempts:
            time.sleep(2)
    print(
        f"warning: {output} has 1 page but the deck has ~{expected} "
        "sections — the PDF may be blank; re-run the script to redo it."
    )
    return output


def _print_once(url, output, timeout=240):
    """Single print attempt for print_to_pdf (see that for the retry logic).

    Recent Chrome versions (observed with 150 on macOS) write the PDF but
    then never exit in headless --print-to-pdf mode, so we can't just wait
    on the process: instead watch for the finished PDF (stable size with
    %PDF/%%EOF markers), then terminate Chrome ourselves.
    """
    # Each Chrome gets its own throwaway profile so parallel instances don't
    # fight over a user-data-dir (and the real browser profile is untouched).
    with tempfile.TemporaryDirectory(prefix="chrome-print-") as profile:
        command = [
            CHROME,
            "--headless",
            # Enable software WebGL (SwiftShader) instead of disabling the GPU
            # entirely: Plotly 3-D plots (go.Surface) need a WebGL context,
            # which --disable-gpu drops, leaving "WebGL is not supported" in
            # the PDF. SwiftShader renders WebGL in software, no GPU required.
            "--enable-unsafe-swiftshader",
            "--hide-scrollbars",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-crashpad",
            "--disable-background-networking",
            "--disable-component-update",
            f"--user-data-dir={profile}",
            # Fast-forward timers so Reveal/KaTeX/etc. finish their setup
            # before printing, without real-time waiting.
            "--virtual-time-budget=30000",
            "--no-pdf-header-footer",
            f"--print-to-pdf={output}",
            url,
        ]
        if os.path.exists(output):
            os.remove(output)
        # DEVNULL, not pipes: Chrome's crash-handler/updater children inherit
        # the streams and would keep a pipe open long after the print is done.
        proc = subprocess.Popen(
            command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        try:
            deadline = time.monotonic() + timeout
            last_size = -1
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    break  # Chrome exited by itself (older, better-behaved versions).
                if _pdf_complete(output):
                    size = os.path.getsize(output)
                    if size == last_size:
                        break  # Complete and stable across a polling interval.
                    last_size = size
                time.sleep(0.5)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

    if not _pdf_complete(output):
        raise Exception(f"Chrome produced no complete PDF for {url} within {timeout}s")
    return output


def _collect_slides():
    """
    Decide which .slides.html decks to convert, in priority order:

      1. CLI arguments — file paths or globs. Both .slides.html and .pdf paths
         are accepted (a .pdf is mapped back to its .slides.html source), and
         globs already expanded by the shell work too.
      2. QUARTO_PROJECT_OUTPUT_FILES — the newline-separated list Quarto sets
         when this runs as a post-render step.
      3. Neither — default to every .slides.html under the output directory.
    """
    if len(sys.argv) > 1:
        candidates = []
        for arg in sys.argv[1:]:
            candidates.extend(glob(arg, recursive=True) or [arg])
    else:
        env = os.getenv("QUARTO_PROJECT_OUTPUT_FILES", "")
        if env.strip():
            candidates = env.split("\n")
        else:
            candidates = glob(f"{OUTPUT_DIR}/**/*.slides.html", recursive=True)

    slides = []
    for path in candidates:
        path = re.sub(r"\.pdf$", ".slides.html", path.strip())
        if path.endswith(".slides.html") and os.path.isfile(path) and path not in slides:
            slides.append(path)
    return slides


def main():
    # The progress lines use ✓/✗, which a Windows console running the legacy
    # cp1252 code page cannot encode: printing one raises UnicodeEncodeError
    # from inside the results loop, and the except branch then dies on ✗ too,
    # so a perfectly good render ends in a traceback.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    slides_files = _collect_slides()
    if not slides_files:
        print("print_slides_pdfs: no .slides.html files to convert.")
        return

    if not CHROME:
        # Not fatal: the website and slides rendered fine, only the optional
        # PDF copies are skipped. Install Chrome (or set CHROME_PATH) to get
        # them back.
        print(
            "print_slides_pdfs: no Chrome/Chromium found — skipping slide "
            "PDFs (set CHROME_PATH to override)."
        )
        return

    # Sequential by default — each conversion only takes a few seconds now;
    # set PRINT_SLIDES_JOBS=N to run several Chromes in parallel.
    max_workers = int(os.getenv("PRINT_SLIDES_JOBS", "1"))

    server, url_base = start_local_server(OUTPUT_DIR)

    def convert(file):
        pdf_file = re.sub(r"\.slides\.html$", ".pdf", file)
        rel_path = os.path.relpath(file, OUTPUT_DIR)
        url = (
            f"{url_base}/{'/'.join(quote(part) for part in rel_path.split(os.sep))}"
            "?print-pdf&pdfMaxPagesPerSlide=1"
        )
        print_to_pdf(url, os.path.abspath(pdf_file), deck=file)
        return pdf_file

    print(
        f"Printing {len(slides_files)} slide deck(s) to PDF "
        f"with {max_workers} parallel worker(s)..."
    )

    failures = []
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {pool.submit(convert, file): file for file in slides_files}
            for future in concurrent.futures.as_completed(futures):
                file = futures[future]
                try:
                    print(f"✓ {future.result()}")
                except Exception as exc:
                    failures.append(file)
                    print(f"✗ {file}\n{exc}")
    finally:
        server.shutdown()
        server.server_close()

    if failures:
        raise Exception(
            f"Failed to convert {len(failures)} slide deck(s) to PDF: "
            + ", ".join(failures)
        )


if __name__ == "__main__":
    main()
