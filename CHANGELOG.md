# Changelog

All notable changes to this project are documented here.
The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- `sync_memory = false` in `config.toml` syncs conversations only. `sync`, `status`,
  `bootstrap` and the `nudge` hook then leave memory completely alone — nothing under `memory/`
  is read, copied, tombstoned or re-indexed — while sessions sync as usual. While it is off,
  `sync --apply` and `bootstrap --yes` drop every memory baseline in the state file; `status` and
  the previews stay read-only and warn when old memory baselines are still there. To turn memory
  sync back on, run `bootstrap` first. Once the baselines have been dropped, a note that exists on
  one side only reports `blocked-no-baseline` until that `bootstrap`, and a note on both sides is
  compared but never written. If the off period never reached `sync --apply` or `bootstrap --yes`,
  the old baselines still apply, so a note deleted on this machine while sync was off would be
  pushed out as a deletion. `memory-merge` is an explicit command and is unaffected.
- `doctor --fix-memory-identity` repairs a memory tombstone that has no identity — the
  situation that stops a whole project's memory from syncing. Plain `doctor` now names the
  condition instead of leaving you to infer it from a wall of `blocked-tombstone-no-identity`.
  The identity is **proven, never guessed**: it is read back from the hub's archived copy of
  the deleted note, and only when that copy still parses to a valid `name:` *and* its content
  hash matches the hash the tombstone recorded. Anything less is left alone and reported. Only
  the identity field changes; every other field — including ones this version does not know
  about — keeps its value, so the machine and time of the original deletion survive intact.
  Preview by default, `--yes` to apply, `--project` to narrow it down.
- `--map` now **asserts** a folder binding: `bootstrap --map` / `doctor --rebuild-state --map`
  bind a project folder by name even when its sessions record several different `cwd`
  values (previously refused as an ambiguous multi-`cwd` folder). Auto re-binding revokes
  the assertion; a state file predating this field fails closed.
- Restore mode: pointing `--map` at a local folder that does not exist yet, while the
  project exists in the hub, creates the folder plus an empty local baseline — so a fresh
  machine restores with `bootstrap --map` followed by `sync --apply`.

### Fixed
- **A note that is identical on both sides no longer creates a memory baseline by itself.** When
  this machine has no memory baseline for a project — it was never bootstrapped here, its
  `memory/` folder was a symlink at bootstrap, or the state file predates memory baselines — such
  a note used to give the project a partial baseline, after which the next `sync --apply` copied
  this machine's one-sided notes to the hub, or copied back a note that had disappeared from the
  hub, without a `bootstrap`. Baselines now come only from `bootstrap`: the note is still
  reported `identical`, and one-sided notes stay `blocked-no-baseline` until you run it.
- **A note could be handed the identity of a different note, which then held that other note
  back.** A note's identity is its frontmatter `name:`. Three ways of writing a header made the
  parser report a name the note does not have. A comment after a typed value: `name: 123 # note`
  was read as the identity `123`, which collides with a note genuinely named `"123"`. A quoted
  value whose closing quote is escaped, such as a Windows path `description: "C:\"` — YAML reads
  that as a string that runs on into the following lines, so a `name:` on the next line is not a
  top-level field at all, yet the parser reported it as one. And a comment introduced by a
  non-ASCII space, such as the full-width space a Chinese IME produces: YAML only starts a comment
  after a space or a tab, so the rest of the line is part of the name, not a comment. In each case
  two different notes could end up sharing one identity, and one of them would then look like the
  other returning under a new filename and be suppressed. All three now agree with a real YAML
  parser, or decline to read an identity at all.
- **Frontmatter containing NEL, LINE SEPARATOR or PARAGRAPH SEPARATOR is now reported as having no
  readable identity.** YAML 1.1 counts those three characters as line breaks; YAML 1.2 does not.
  The same file therefore has two legitimate readings that disagree about which fields are
  top-level: under one of them a `name:` following such a character is a real field, under the
  other it is part of the preceding value or comment. Either choice invents an identity under the
  other reading, so no choice is made — the note is reported as undecidable and its deletion is
  not propagated until the character is removed.
- **Deleting a memory note whose `name:` cannot be read no longer freezes that project's
  memory sync.** Propagating a local deletion writes a hub tombstone stamped with the
  deleted note's frontmatter `name`. When that name was missing or was not a slug, the
  tombstone was written without an identity — and a memory tombstone with no identity makes
  every other note in the same project undecidable, so all of them stop syncing (paired
  files included, not just new ones). Hub tombstones are permanent, so there was no way
  back. Such a deletion is now reported as `blocked-tombstone-no-identity` and no tombstone
  is written: the hub copy stays, the local file stays deleted, nothing is resurrected, and
  the way out is to give the note a valid `name:`. `bootstrap --ignore` is handled the same
  way — it now reports which notes it could not ignore instead of writing an identity-less
  tombstone. Deletions of notes that do have a readable name are unaffected.
- **A conversation that was backed up mid-turn and then continued is now fast-forwarded
  instead of being reported as a fork forever.** When a session file is captured after the
  assistant has replied but before the next prompt is submitted, its last `last-prompt`
  cursor points at the message that was just answered — which by then has a child, so it is
  no longer a leaf. The classifier treated that as "cannot determine the tip" and refused to
  fast-forward, so a purely linear extension was reported as `superset-branch` on every run
  and had to be resolved by hand. Cursor staleness is now proven from append-only file order
  (a cursor written before the leaf existed cannot express intent about it), so only a
  deliberate rewind still blocks the fast-forward. The strict side of the check — the branch
  that gets adopted and may overwrite the other side — is unchanged.
- Auto fast-forward now fails closed on structurally broken transcripts: a `parentUuid`
  cycle (including self-parenting), a conversation line parented to a bookkeeping row, and
  an "extension" that adds nothing but bookkeeping rows.
- `session_merge` no longer carries uuid-bearing volatile-metadata rows into a union (its
  own contract said it did not) and can no longer select one as the merged tip; conflicting
  same-uuid rows are detected before those rows are filtered out.
- A lock that cannot be acquired because the volume is gone, read-only, or permission-denied
  (plain `OSError`, not `LockError`) is now reported per file instead of aborting the whole
  run with a traceback — relevant because a hub is often a removable drive.
- Cycle detection is now O(n) rather than O(n²) (390 ms → 2.5 ms on a 2,026-node transcript).
- The interactive decider no longer tracebacks when stdin is closed (e.g. the process was
  backgrounded); it skips safely.

### Docs
- Documented that `union` writes a **new** file and never overwrites the two original
  diverged files — so the fork keeps being reported afterwards (by design, not a failure),
  and re-running `union` only produces another duplicate merge file.
- Documented three things about `--ignore` that were easy to get wrong: it exists only on
  `bootstrap` (there is no per-session suppression on `sync`, and `pull`/`push` are for
  *other* groups' hubs); it matches the **full** session id while the display truncates to
  eight characters, so pasting the short form silently does nothing; and pointing it at a
  conversation that is still in progress makes every later `sync` report
  `conflict-delete-vs-update` until that conversation ends (safe, but persistent).
- Documented that same-machine multi-account sharing must use a **junction** — symlinks,
  cloud-synced folders and unrecognised reparse points are refused by design — and that it
  does not matter which account runs the sync.

## [0.1.0] — 2026-07-05

First public release.

### Added
- Offline cross-machine sync for Claude Code sessions (JSONL) and memory (.md)
  over an external / network drive — no forced cloud or git.
- Same-group two-way sync via a shared hub; cross-group explicit, selectable
  `pull` / `push` of specific sessions.
- Safe writes throughout: read-verify-write + file lock + tombstone + keep-both.
  Never silently loses data (mechanical work to Python, semantic calls to the human).
- Commands: `bootstrap`, `status`, `sync` (`--apply` / `--interactive`),
  `pull` / `push`, `remote`, `doctor` (`--rebuild-state` / `--break-lock` /
  `--ack-all` / `--unack-all` / `--show-acked`), `memory-merge`
  (incl. cross-group `--from` and advisory `--fuzzy` / `--stage` / `--interactive`),
  and a read-only SessionEnd `nudge` hook.
- Memory union + tombstone + `MEMORY.md` index rebuild; AI-assisted memory merge
  that always preserves both versions and never auto-merges.
- Cross-platform: Linux + Windows CI on Python 3.11 / 3.13; zero third-party
  dependencies (standard library only).

[0.1.0]: https://github.com/weilung/claude-session-sync/releases/tag/v0.1.0
