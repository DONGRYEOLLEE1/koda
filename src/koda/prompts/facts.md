What koda has to tell both the model and the person, as the model reads it. The person reads the entry of the same name under [fact] in the catalogue of koda/words.

## did_edited
changed files: {files}

## did_ran
commands run: {n}, the last one `{last}` → {came}

## did_goes_on
keeps running in the background

## did_not_finish
did not run to its end

## did_halfway
calls that stopped halfway (it is not known how far they got): {calls}

## mcp_uncertain
The result of {tools} is unknown. The change may already have happened. Do not repeat this request in this turn. Check the server state first.

## did_looked
reads, searches and the like: {n}

## did_no_answer
no answer

## end_stopped
stopped by the user

## end_left
the user closed koda while it was working

## end_failed
ended with an error: {error}

## end_killed
koda was closed before the answer was finished. It goes on when the user says 'go on'.

## takes_away
There is uncommitted content from before this request in {files}, and this command also removes that from the working folder

## verdict_nothing_done
Nothing was changed or run in this request.

## verdict_failed_edits
Every edit attempt failed. Check the tool results before continuing.

## verdict_filtered
The provider stopped the reply. Check any changes before continuing.

## verdict_unsupported
The recorded actions do not support the answer.

## verdict_blocked
The agent reported that it could not complete the requested work.

## verdict_no_evidence
The changes could not be checked: {why}

## verdict_not_judged
The verification could not be run. {why}

## verdict_no_judge
The verification could not be run

## verdict_missing
{reasoning}
Not met: {missing}

## verdict_unseen
{reasoning}
Not confirmed: {missing}

## verdict_fell_back
A model call failed while the answer was being corrected ({error}), so the answer before that is shown. Results that came later are not in this answer.

## verdict_no_second_answer
The model gave no answer to the results that came later, so the answer before that is shown.

## undone
The files changed in the request "{request}" were put back to what they were before it.

## undone_nothing
No file of the request "{request}" was put back.

## partial_undo
partially undone · taken back: {restored} · remaining: {remaining}

## undo_goes
{path} (removed)

## undo_changes
{path} (back to its earlier state)

## undo_comes_back
{path} (restored)

## undo_more
and {n} more

## undo_stays
Files that stay as they are: {files}

## few
{names} and {n} more

## moved
{path} (was {old})

## no_way_back_start
the files at the start of the turn could not be recorded. There is no git, the folder is too large, or ~/.koda cannot be written to

## no_way_back_end
the files after the end of the turn could not be recorded: {why}

## no_way_back_after
the state after the work could not be recorded

## no_way_back_gone
the record of this turn is not there any more

## no_way_back_old
there is no record to go back to, or an earlier version of koda has left it

## went_on_elsewhere
meanwhile this session has gone on in another window. Check again, then use /undo

## git_slow
git {command} did not finish within {seconds} seconds

## store_busy
another koda is using {folder}

## files_slow
files that could not be read within {seconds} seconds: {n}

## session_busy
Session {session} is at work in another koda window. Send this again when that has finished, or do it in a new session

## memory_no_home
there is no home folder, or it cannot be written to, so there is no place to save this

## memory_secret
something in it looks like a secret, so it is not saved

## memory_empty
there is no content to save

## server_off
the user has turned it off

## server_no_tool
this tool is gone

## server_slow
it was not ready within {seconds} seconds. startup_timeout in the settings can change that

## server_not_reached
the server could not be reached ({why})

## server_unknown
the server does not know this address or session (404)

## server_ended
the server ended without an answer

## server_not_found
{path} cannot be found

## server_no_variables
environment variables that are not set: {names}

## server_not_allowed
needs permission: this folder has defined the server, so it is not started before the user is asked. It is looked at and allowed with `koda trust` in a terminal

## server_only_json
wrong format: only .json files are read

## server_bad_file
wrong format: {why}

## server_bad_name
wrong format: the name of this server in {file} has characters that cannot be used

## server_bad_entry
wrong format: the settings of this server in {file} could not be read ({why})

## server_no_object
it does not have the form {{…}}

## server_conflicting_targets
Choose either command or url for an MCP server.

## server_bad_value
the value of {name} has to look like {example}

## server_no_target
wrong format: there is neither a command to start nor a url to connect to

## server_no_file
it is not a file

## server_no_servers
there is no mcpServers entry

## server_wrong_shape
mcpServers has to have the form {{"server name": {{…}}}}
