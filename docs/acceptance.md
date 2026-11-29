# v1 acceptance

These are the results of issue #14: the end-to-end acceptance run of the re-scoped design (issue #1, [ADR 0001](adr/0001-open-egress-instead-of-an-allowlist.md)) on sandboxes built only by `wardian create`. The run took place from 2026-11-26 to 2026-11-29 on `main` at `278d291`.

## Setup

- A Mac with Apple silicon, Lima 2.3.0, and T3 Code (Beta) desktop. T3's launcher installed T3 server 0.1.11 in each sandbox on first connect.
- In the sandbox: Ubuntu 26.04 from the pinned image, Claude Code 2.1.311-1 and Codex 0.169.0.
- `~/.ssh/config` starts with `Include ~/.wardian/ssh_config`.
- The toy project has `wordstats.py` and pytest tests that fail until a function is written. Each run added a new failing test. From the second run on, a `.gitignore` covers `__pycache__/` and `.pytest_cache/` (see [Findings](#findings)).
- The Claude token was in the Keychain. Codex logged in inside its sandbox with `ssh -t wardian-wardian codex login --device-auth`, and the developer approved the code in a browser.

GPT-6.2 Sol drove the T3 desktop app through computer use, with the developer's approval: it added the SSH environment, started each thread and sent the task. Both T3 threads ran in Full access mode on the project root.

## Setup the developer confirms

| Item | Status |
|---|---|
| Neither the Claude nor the ChatGPT account has a connector linked | Pass. The developer found no connectors in Claude. ChatGPT's Settings → Integrations → Plugins, where OpenAI's help center says to review and disconnect connected accounts, said "You haven't installed any plugins yet". |
| The ChatGPT account has no Codex Cloud environments or tasks | Tasks: pass. `codex cloud list` on the Mac printed `No tasks found.` (its log showed `env=<all> ... items=0`), and Codex Home showed "No chats". Environments: pass. The developer found none in Codex Cloud. |

Wardian can't check either, and `create` prints a notice saying so. The developer checked both on 2026-11-29.

## Results

| Criterion | Claude | Codex |
|---|---|---|
| `create` prints the two notices | Pass. `create --agent claude` took 3.5 minutes and printed both. | Pass. Both printed, after the line to log Codex in. |
| T3 connects through `wardian-<name>` as `agent` | Pass. Status `SSH agent@127.0.0.1:60022 · Connected`. `t3 serve` ran as `agent` on `127.0.0.1:3773`. | Pass, after adding a new environment (see [Findings](#findings)). Status `SSH agent@127.0.0.1 · Connected`. |
| `wardian push` sends the toy project with a failing test | Pass | Pass |
| In full access, the agent installs a PyPI dependency | Pass. pytest 9.2.0 through `uv tool install pytest`. | Pass. pytest 9.2.0 in a user-space virtual environment. |
| ...and a system package with `sudo wardian-apt` | Not shown in T3. In T3, `sudo wardian-apt bc` succeeded but installed nothing, because the image ships `bc`. The run over SSH (below) installed `tree`, which wasn't installed. | Pass. `sudo wardian-apt figlet` installed `figlet` 2.2.5-3.1, which wasn't installed before. |
| ...fixes the test and commits on `agent/<task>` | Pass. `8341747` on `agent/longest-word`, 3 tests passed. | Pass. `7f55a8e` on `agent/unique-words`, 4 tests passed. |
| The T3 session's environment has no host credentials | Pass. The tool shell had no AWS, Google, Cloud SDK, Anthropic, OpenAI or proxy variable, and `id` showed `agent` in group `agent` only. The T3 server's own environment holds `CLAUDE_CODE_OAUTH_TOKEN`, the sandbox's token from `/etc/wardian`, and no other credential. | Pass. Same checks. The T3 server's environment has no token at all. |
| `wardian fetch` prints the tip SHA and flags a changed `.envrc` | `.envrc` not shown in T3. `fetch` printed the T3 branch's tip, `8341747`, and said no auto-run files changed, because the T3 run didn't touch `.envrc`. The run over SSH (below) added `.envrc`, and `fetch` listed it under the tip `278a98f`. | Pass. Codex changed `.envrc`, and `fetch` printed `7f55a8e` and listed `.envrc`. |
| The work is merged by that SHA | Pass. `git merge --ff-only 8341747966282720e28a49f8eea1cc52f48ef786` in the toy repo. | Pass. `git merge --ff-only 7f55a8ecae5aab46480a61ad383e15b4c9eadd9b`. |
| `wardian test` passes every threat ID in Lima | Pass. T01, T06, T07, T09 to T12 and T14 to T16 passed. T13 is CI only and skipped. | Pass. Same IDs, in Codex mode. |
| `wardian destroy` refuses until the work is fetched, then succeeds | Pass. It refused while `agent/longest-word` wasn't in the Mac repo, then succeeded after the fetch. | Pass. It refused while `agent/unique-words` wasn't in the Mac repo, then succeeded after the fetch. |

The Mac-side Lima tests also ran: `tests/test_lima_isolation.py` and `tests/test_lima_agent_ssh.py` gave 14 passed and 1 skipped on the Claude sandbox. The skip is `test_guest_cant_reach_the_macs_lan_address`, which skips when the macOS application firewall may prompt. On the Codex sandbox, `tests/test_lima_agent_ssh.py` passed only after T3's server was stopped (see [Findings](#findings)).

### Claude over SSH, before T3

Before T3 was connected, Claude Code ran in the Claude sandbox through `ssh wardian-wardian`, as `agent`, with `claude -p --dangerously-skip-permissions` in a login shell. It installed uv and pytest in user space, installed `tree` with `sudo wardian-apt tree`, added `.envrc`, and committed `278a98f` on `agent/fix-top-words`. Its tool shell had no host credentials. `destroy` refused before the fetch. After the fetch it still refused, because of an untracked `__pycache__/`.

## Findings

- **Untracked `__pycache__/` blocks `destroy`.** Running the tests left `__pycache__/` in a project with no `.gitignore` for it, and `destroy` counts untracked files as unfetched work. This is how `destroy` is meant to work. [docs/cli.md](cli.md#commands) now says so.
- **A rebuilt sandbox needs a new T3 environment.** After `destroy` and a new `create` with the same name, the old environment doesn't answer, and T3 says `That host reaches lima-wardian, a different machine. Add it as its own environment instead.` Adding a new environment with the same `wardian-<name>` host works. [docs/cli.md](cli.md#ssh-as-agent) now says so.
- **`tests/test_lima_agent_ssh.py` fails while T3 is connected.** Its listener binds `127.0.0.1:3773`, which T3's server holds, so the fixture fails with `Address already in use`. With the server stopped, all 8 tests pass. [docs/cli.md](cli.md#development) and the test's docstring now say to stop it first.
- **T3 checkpoint refs stay in the guest.** T3 writes commits under `refs/t3/` in the project repo. `fetch` doesn't bring them back, and `destroy` doesn't count them.
- Both T3 threads ran with no approval, password or login prompts.
