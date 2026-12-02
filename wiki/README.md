# CleanFrame Wiki

This directory mirrors the project documentation for publishing to the
[GitHub Wiki](https://github.com/inboxpraveen/Cleanframe/wiki).

GitHub Wiki is a **separate** git repository (`Cleanframe.wiki.git`). Editing
files here does **not** update the live wiki until they are synced.

## Automatic sync (recommended)

A GitHub Action (`.github/workflows/sync-wiki.yml`) copies every `wiki/*.md`
page (except this README) to the live wiki whenever those files change on
`main` / `master`.

Enable **Settings → General → Features → Wikis** and create the first wiki page
once. GitHub Actions then publishes changes to `wiki/**` on `main` or `master`.
The workflow uses GitHub's built-in `GITHUB_TOKEN` with `contents: write`.
GitHub issues this token for each run.

To republish, open [Actions → Sync Wiki](https://github.com/inboxpraveen/Cleanframe/actions/workflows/sync-wiki.yml),
choose **Run workflow**, select `main`, and run it. A successful run either
records a commit on the wiki's `master` branch or reports that the wiki is current.

## Manual sync (optional)

```bash
# One-time: clone the wiki repo beside the main repo
git clone https://github.com/inboxpraveen/Cleanframe.wiki.git

# Copy pages (from Cleanframe repo root; skip this README)
cp wiki/*.md ../Cleanframe.wiki/
rm -f ../Cleanframe.wiki/README.md   # keep wiki Home.md as the landing page

cd ../Cleanframe.wiki
git add -A
git commit -m "Sync wiki documentation"
git push
```

In-repo canonical docs (same content, relative links): [`../docs/`](../docs/).
