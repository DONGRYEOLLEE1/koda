Handles commands that run in the background (jobs).

Args:
    action: list (the list of jobs), read (the output so far), wait (waits until it ends, then gives the exit code and the output), stop (stops it)
    id: The job number that run_command has given. It can be left out when there is only one job
    seconds: The longest time that wait waits (in seconds, up to {longest}). When there is nothing else to do, do not repeat sleep, use wait
