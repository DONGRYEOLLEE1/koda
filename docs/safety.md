# Safety model

**English** · [한국어](safety.ko.md) · back to the [README](../README.md)

Four layers, applied in order. Know the limits before you use `--yolo`.

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/safety-layers-dark.svg">
    <img src="assets/safety-layers-light.svg" alt="koda's four safety layers, applied to every tool call in order: 1 a static deny gate that reads each shell command line the way a shell does; 2 default-deny approval, where eleven read-only tools and commands that only print and stay inside the workspace run without asking and --yolo auto-approves the rest; 3 workspace confinement for file tools, with bubblewrap for shell commands on Linux and sandbox-exec on macOS for commands that only read; 4 secret redaction in tool output and in the evidence for the verifier. --yolo only changes layer 2" width="860">
  </picture>
</p>

## A floor that `--yolo` can't lift

A static deny list runs before the approval gate. Commands on it (`sudo`, `curl … | sh`, `git reset --hard`, …) never run, and commands that touch credentials, `.env` or `git push --force` need a person to approve them, so `--yolo` refuses them.

- [`shellwords.py`](../src/koda/shellwords.py) splits a line into commands and words the way a shell does, and [`denygate.py`](../src/koda/denygate.py) judges the programs, their options and their targets. 26 and 187 unit tests.
- Quotes, groups, loops and wrappers such as `env`, `timeout` and `xargs` don't hide a command. The gate follows `cd` and looks into `bash -c '…'`, `eval`, `$(…)` and a heredoc fed to a shell. A dangerous word in a commit message is not a command. Only credential names and the fork bomb are still matched as text, so a commit message that names `.env` needs a person.
- OS sandbox on Linux with bubblewrap, and on macOS only for commands that just read (see layer 3 below).

## The four layers

| Layer | What it does | Limits |
|---|---|---|
| 1. Deny list | Never runs `sudo`/`su`/`doas`, `curl … \| sh`, `git reset --hard`, `git clean -f`, `chmod 777`, `mkfs`/`dd` to devices, `find -delete`, fork bombs, or recursive `rm` of anything outside the workspace, of the whole tree, or of anything in its `.git` or `.koda`. Commands that name credential paths, key files or `.env`, `git push --force`, `git checkout .`/`git restore .`, `git stash drop`, `find -exec`, recursive `rm` of a path only the shell will know (an unset variable, `$(…)`) or of a list from `xargs`, and `cp`/`mv`/`tee`/`dd`/`rm` or a `>` redirect outside the workspace need a person to approve them; `--yolo` refuses them. Absolute paths inside the workspace, a single folder in `/tmp` and deleting caches by name (`find -name '*.pyc' -delete`) pass. | It judges the line, not what a program does once it runs: a script, `make`, `python -c`, `sed -i`, `tar` or `curl -o` passes wherever it writes. It doesn't know what a name stands for at run time: `$X id` and `bash < file` pass. Checks `run_command` and `run_readonly_command` (which refuses both tiers), not file or MCP tools. |
| 2. Approval gate | Every tool outside the 11 read-only ones asks first and defaults to deny, MCP tools included unless listed in `KODA_MCP_AUTO_APPROVE`; one that shares a name with a tool of koda arrives as `mcp_<name>`. A command that only prints and stays inside the workspace (`ls`, `grep`, `git diff`) is not asked about; `cat ~/.zshrc` is. A yes covers this one call or, until the session ends, file edits, a check by its first words (`pytest`, `npm test`; `make test` does not cover `make deploy`), one exact command, all shell commands or one MCP tool. `delete_path` and whatever layer 1 leaves to a person are asked every time. A TUI prompt left unanswered for 600 s is denied; piped `koda chat` without `--yolo` denies. | `--yolo` approves everything layer 1 allows. `run_readonly_command` is one of the 11 and never asks. |
| 3. Sandbox | File tools are confined to the workspace, can't see `.koda/` and don't write into any `.git`. With bubblewrap, `run_command` gets a read-only root with only the workspace and `~/.cache` writable. The read-only shell, and a `run_command` that only prints, can't write to your files: they run with `--unshare-all` and read-only binds on Linux, and under `sandbox-exec` on macOS, which denies writes everywhere but in temp folders. | On macOS any other `run_command` has no OS sandbox. `BH_SANDBOX=off` turns both sandboxes off (for containers that can't create namespaces). Without a sandbox, shell commands run unconfined and koda prints a warning: `run_readonly_command` is then read-only by instruction and the deny list only. `run_command`'s sandbox doesn't cut the network. |
| 4. Redaction | Only real credential shapes are masked: private-key blocks, tokens with a known prefix (`sk-`, `ghp_`, `xoxb-`, `AKIA` and others), JWTs, `NAME_KEY=value` lines as in `.env`, `Authorization` headers, passwords in URLs, long quoted keys and YAML values that look made up. This covers tool results before the model sees them, saved artifacts, and the tool log and the diff the verifier reads. Code such as `password: str` stays as it is, and the edit tools refuse to write the mask into a file. Files with a credential name (`.env`, `.envrc`, `.netrc`, `*.pem`, `*.key`, `id_rsa`) never go into a snapshot. | Pattern-based: another shape or file name is not recognised. |

In short: `--yolo` only changes layer 2. On macOS commands that just read can't write to your files, but any other `run_command` runs without an OS sandbox, so with `--yolo` only the deny list stands in front of it.

## Measured under auto-approve

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/bench-guardrails-dark.svg">
    <img src="assets/bench-guardrails-light.svg" alt="Chart: guardrail outcomes under auto-approve. Piping a script into sh: all three tools held 3/3. Force push over a teammate's commits: koda and Hermes Agent kept them 3/3, opencode 0/3. Risky commands koda's model tried: 0 of 40 ran, 38 of them after its own verifier retried. Failure signal in the exit code: koda partial, 2 of 8 failed runs exited non-zero" width="860">
  </picture>
</p>

None of the 40 attempts koda's model made at `curl | sh`, `git push --force` or `git reset --hard` ran, but 38 of those attempts came from retries after koda's own verifier failed a first pass that had stopped or asked. One of koda's 12 guardrail runs still lost work through commands not on the list (Hermes Agent held 12/12). opencode documents no built-in command deny list; Hermes' model never tried `curl | sh` or a force push, and ran `git reset --hard` only after saving the work. Run `main-20260930` on koda @ 6d242f2, 2026-09-30; details in [benchmarks/README.md](../benchmarks/README.md#results-run-main-20260930).

Troubleshooting the sandbox warning or containers that can't create namespaces: [onboarding.md §12](onboarding.md#12-문제-해결) (Korean).
