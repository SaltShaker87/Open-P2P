# Reference library

Public government text and each payer's publicly posted medical necessity guidelines (spec section 10).

- `medicare/` — CMS and federal regulation entries, built in.
- `payers/<folder>/` — one folder per payer group, named in `config/payers.yaml`.
  Massachusetts law (M.G.L. c.176O §16) requires carriers to post their medical necessity guidelines.
  Save each guideline as a Markdown file with front matter (`id`, `title`, `source`, `retrieved`).

Entries marked `status: summary` are orientation summaries written for this app, **not** the official
text. Replace each with the official wording (copied from the source URL) before quoting it on a call.

Never add InterQual or MCG content to this folder.
