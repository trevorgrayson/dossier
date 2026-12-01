# dossier

Dossier is a local CRM for contact history, follow-ups, opportunities, and drafts.

Install on macOS or Linux with `uv tool install .` from this directory, or use
`pipx install .`. Both `dossier` and `doss` run the same app. The database
defaults to `~/data/dossier/dossier.duckdb`. Set `DOSSIER_HOME` to use another directory.

```sh
dossier org add --name Northstar
dossier person add --name "Maya Chen" --org Northstar --tags "consulting"
doss Maya
dossier log "Maya Chen" --kind call --note "Asked about onboarding delays" \
  --follow-up "Send a review outline" --due friday
dossier today
dossier opportunity add --title "Onboarding review" --person "Maya Chen" \
  --kind consulting --need "Reduce onboarding delays"
dossier draft add --title "Review outline" --person "Maya Chen" --kind proposal --editor
dossier draft show "Review outline" --plain
dossier tui
```

Search with a name, email, ID, or words such as `Maya at Northstar`. One
match opens its dossier. Multiple matches show distinguishing details and IDs.
Use `dossier lookup` when the first word is also a command name.

## Import contacts

```sh
dossier person import staff.csv --org Northstar --dry-run --json
dossier person import staff.csv --org Northstar --apply
pbpaste | dossier person import - --format tsv --dry-run
```

CSV and TSV inputs need a header row. Use `--map name="Employee Display Name"`
for custom headers, `--include-row NUMBER` to approve a possible duplicate as a
new contact, and `--org-choice NUMBER=ID` to resolve an ambiguous organization.
Use F3 in ncurses to paste a table, then F3 again to preview and confirm it.

## Codex

Install and authenticate Codex separately to use `dossier ask` and interactive
recovery. Codex receives the request and the CRM context it retrieves through
Dossier. Use `--no-agent` for local-only commands. Scripts opt into recovery
with `--assist`. Routine unambiguous edits can apply automatically. Archive
and bulk agent actions require confirmation.

Inspect activity with `dossier audit list` and recurring failures with
`dossier misses report`. Record an unmet expectation with `dossier feedback TEXT`.

For zsh completion, add `eval "$(_DOSSIER_COMPLETE=zsh_source dossier)"` to your
shell configuration. For bash, use `eval "$(_DOSSIER_COMPLETE=bash_source dossier)"`.
