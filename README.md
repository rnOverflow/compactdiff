# compactdiff

See what Claude Code forgot when it compacted your session. For each compaction it lists the files
you changed, the instructions you gave and the failed attempts that the summary does not mention, and
it can print a note to paste back so Claude gets them again.

It reads the session log Claude Code already keeps. Nothing leaves your machine, and it uses only the
Python standard library.

## Install as a Claude Code plugin

```bash
claude plugin marketplace add rnOverflow/compactdiff
```

```bash
claude plugin install compactdiff@compactdiff
```

Then, in a new session: `/compactdiff:check`, or `/compactdiff:check --restore`.
Needs Python 3.9 or newer. Tested on macOS only.

## Use from a terminal

```bash
git clone https://github.com/rnOverflow/compactdiff && cd compactdiff
ln -s "$PWD/compactdiff.py" ~/.local/bin/compactdiff
```

```bash
compactdiff              # the last compaction of this folder's newest session
compactdiff list         # sessions that have been compacted
compactdiff 87f5         # a session by the start of its id
compactdiff 87f5 --which 1    # an earlier compaction
compactdiff --restore    # a note to paste into the session
```

## What you get

```
1173d88d: compaction 2 of 5 (auto)
  context 505,217 -> 36,362 tokens (92% dropped); the summary is 18,287 characters
  files changed before it: 7, not named in the summary: 1
  files changed but not named:
    - /Users/me/shop/tests/chaos/run.py
  failed attempts it does not mention:
    - Bash pytest tests/test_refunds.py -> KeyError: 'SAVE10'
  (a word-level check: a flagged item may still be summarised in other words)
```

## How it decides

Claude Code writes a line when it compacts, with the token counts and which recent messages it kept
word for word, followed by the summary. compactdiff takes everything you did since the previous
compaction, leaves out the messages that were kept word for word, and checks the rest against the summary:

- **Files changed** (Edit, Write, MultiEdit, NotebookEdit): flagged if neither the path nor the file name appears in the summary.
- **Your messages**: flagged if fewer than 40% of their longer words (5+ letters) appear in the summary. Messages with
  words like "never", "always", "must" or "don't" are listed as instructions; the rest as requests. Short replies such as "yes" are ignored.
- **Failed tool calls**: flagged if the summary shares few words with the command and its error.

## Limits

- It compares words, not meaning. A summary that says the same thing in other words will be flagged,
  and one that mentions a file name while dropping why it changed will not.
- It can only judge what is in the log. Instructions in CLAUDE.md are reloaded by Claude Code from disk and are not checked.
- Failed attempts are noisy: many are exploratory commands that did not matter.
- The log format is not a public interface, so a Claude Code update could break it. Checked against Claude Code 2.1.x logs on one machine.
- The restore note contains your own words. Secrets are masked by pattern, which can miss some; read it before sharing.

## Source of the problem

Claude Code issue [anthropics/claude-code#89831](https://github.com/anthropics/claude-code/issues/89831),
"[FEATURE] Pre-compaction notice + visible record of what compaction dropped", opened 26 August 2026 by
obarlik, still open, with no reply from Anthropic. Its core complaint: "Auto-compaction is silent until after the fact".
A related request, [#115211](https://github.com/anthropics/claude-code/issues/115211) by chirag127, asks for
before/after token counts and an expandable summary after each compaction.

## Test

```bash
python3 -m unittest
```

## Licence

MIT. Not made or endorsed by Anthropic.
