What the agent reads of a shell command. The line exit_code=N stands first where a command has ended, because the log and the screen read it there.

## ended
exit_code={code}
{output}

## goes_on
Still running (job {job}, after {seconds:g} s). It was not stopped and goes on in the background, so do not run the same command again. To wait until it ends: job(action="wait", id={job}). If you do not need it: job(action="stop", id={job}). Output so far:
{output}

## stopped
Stopped by the timeout ({seconds:g}s): {command}
Run it again with a larger timeout or a smaller scope. Output until it was stopped:
{output}

## flooded
Stopped because the output went over {megabytes}MB: {command}
If the command prints without end, repair it. If it simply has much to print, send that to a file or reduce it, and run it again. Last output:
{output}

## cut_by_head
(koda: 141 means that the command behind the pipe (`head` and the like) ended first and cut off the command in front of it. Commands joined on behind that with `&&` did not run)

## started
Started in the background: job {job} (PID={pid}). {until} Check by its port whether it is up (for example `curl -s -o /dev/null -w '%{{http_code}}' URL`). For the output: job(action="read", id={job}).

## until_koda_ends
It ends together with koda.

## until_answer
koda ends right after this answer, and what runs in the background is shut down with it. If it is a server that the user will go on using, do not say that you have left it running. Give them the command to start it themselves.

## no_output
(no output)

## empty
command is empty. Write the command to run.

## not_started
The command could not be run ({error}).

## refused
Refused (blocked for safety): {reason}. This command cannot be run on the exploring path.

## job_runs
job {job} · running · {seconds} s · {command}

## job_ended
job {job} · ended (exit_code={code}) · {seconds} s · {command}

## job_output
{job}
Output so far:
{output}

## job_result
exit_code={code}
[job {job}: {command}] {seconds} s
{output}

## job_stopped
Stopped: {job}
Last output:
{output}

## no_jobs
(no jobs in the background)

## no_such_job
There is no such job (id={job}). The jobs now:
{jobs}

## too_many
there are already {most} jobs in the background. Stop those you do not need with job(action="stop")

## not_active
- Python virtual environment: `{folder}` (not active. Call it as `{folder}/bin/python`)

## writable
- Where the shell can write: the working folder, {places}. Everything else is read-only, so when `Read-only file system` comes up, write to another place
