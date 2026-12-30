Runs a shell command that looks into things (`bash -c`, pipes, globs and commands in sequence can be used).

**Do not read files one by one, again and again. Go through them in one call with pipes and globs.** For example:
  - Structure: `find tests -type f | sort` / `ls -al tests` / `find src -maxdepth 2`
  - Excerpts of many files: `head -n 40 tests/*.py`
  - Search: `grep -rn "def test_" tests | head -50`
**Do not put in commands that change files or run tests** (that needs the editing path). Disastrous commands (rm -rf, sudo, access to credentials and the like) are blocked automatically. A command that does more than read runs where writing, the network and other processes are blocked.

Args:
    command: A shell command in one line (pipes and globs allowed). For example `grep -rn TODO src | head`
    timeout: The longest time it may run, in seconds
    description: What this command does, in one phrase that the user understands. Write it in the language of the user's request
