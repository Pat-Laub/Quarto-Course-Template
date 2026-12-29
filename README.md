# Quarto-Course-Template

A [Quarto](https://quarto.org) template for a course website. Each lecture is written once, as a single `.qmd` file, and published as a web version, a slide deck and a PDF of the slides.

## Set up

1. Install [Quarto](https://quarto.org/docs/get-started/). For the automatic slide PDFs you also need Google Chrome.
2. In an empty folder, run

   ```bash
   quarto use template Pat-Laub/Quarto-Course-Template
   ```

3. Put your course name in `_quarto.yml` (`title` appears twice, plus the `subtitle` and `author` shown on every title slide) and in `index.qmd`.
4. Run `quarto preview` to see the site update as you edit, or `quarto render` to build it into `docs/`.

The example lecture runs one Python code cell, so rendering it as-is needs the packages in `requirements.txt` (`pip install -r requirements.txt`). If you don't run code, delete the code cells instead.

## Add a lecture

1. Copy `Lectures/week-1.qmd` to, say, `Lectures/week-2.qmd` and change the title and the `week-1.pdf` link in its front matter.
2. Add it to the sidebar in `_quarto.yml`, and optionally to a card on `index.qmd`.
3. Write the content: `#` starts a new topic (a divider slide and an entry in the "Lecture Outline"), `##` starts a new slide.

Pages that should not have slides (like the labs and the home page) say `format: html` in their front matter.
Content for only one version goes inside `::: {.content-visible when-format="html"}` (or `"revealjs"`).

In the slides, press <kbd>D</kbd> to draw on them, <kbd>Esc</kbd> to stop, and <kbd>S</kbd> for the speaker view.

## Publish

1. Run `quarto render` and commit everything, including `docs/`, then push to GitHub.
2. In the GitHub repository, go to **Settings → Pages** and set **Source** to **GitHub Actions**.
3. The site is password-protected by default with [StatiCrypt](https://github.com/robinmoisson/staticrypt): add a repository secret called `SITE_PASSWORD` under **Settings → Secrets and variables → Actions**. To publish without a password, set `PASSWORD_PROTECTION_ENABLED: "false"` near the top of `.github/workflows/publish-pages.yml`.

The password only protects the HTML pages: PDFs, images and `search.json` stay readable by anyone who has their URL, and the repository itself should be private if its contents are.

## Changing the look

The slide colours are in `theme/slides.scss`, the web page colours are in `theme/web.scss`, the fonts are in `theme/pagella/` and the logo is `theme/logo.svg`. Everything else comes from the extensions in `_extensions/Pat-Laub/`: `lecture-slides` does the slides, `lecture-webpages` the web pages (light and dark) and `annotate` the drawing tools.
