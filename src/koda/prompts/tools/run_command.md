Runs a shell command in the workspace (`bash -c`, pipes and redirects can be used). Commands joined by pipes have failed when any one of them fails (pipefail). The `exit_code=N` in the first line of the result is the exit code, so do not put `echo $?` behind the command. If you do, the first line is the 0 of that echo, and a failed command is recorded as a success.

Use it to run tests, linters, type checks, builds and diagnostics, and to see the file structure (`ls`, `find`). Write commands with **the least output that answers the question**. Narrow them down with pipes and flags instead of large dumps (for example `grep -rn X src | head -50`, `find . -maxdepth 2 -name '*.py'`). When a command needs approval, koda asks the user. Do not use commands that wait for input (stdin is closed).

A command that does not end within timeout seconds is not stopped. It goes on in the background and gives back a job number. Wait for it or stop it with `job`. A development server, `--watch` or any other **process that does not end is started with `background=True`**. That gives back a job number at once, so check whether it is up by knocking at its port or with `job(action="read")`.

In description, say what this command does in one phrase that the user understands. It shows on the screen in place of the command, so write it in the language of the user's request.
