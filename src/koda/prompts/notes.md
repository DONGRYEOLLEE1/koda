What koda itself says to the model in the middle of a conversation. One section per note: `## name`, then the text with its {fields}.
note_text(name, **fields) in prompts/__init__.py fills them in and puts `(koda: ...)` around it, so the frame does not stand here.

## memo_wanted
The conversation has become long, and its beginning will soon be out of sight. What stays is the user's words, the last few steps, and the memo that you write now. Write down now what the rest of the work needs from the tool results, your thoughts and what you have written. Do not call a tool, write text only.
- Values and conclusions that you have found: one entry for each file or item, with names and values copied exactly. Where something is not certain, write that it is not certain.
- What you have decided and why, and what you have tried that did not work.
- What is finished and what is left: divide the work into small parts, and write for each part whether it is finished, and its conclusion. If you can judge a part by what you see now, judge it here and finish it. If you put it off, you have to read the same again.
- Do not put names, formats, numbers and rules that the user has stated into your own words. If the rest of the work needs them, copy the original letter for letter in quotation marks. If you add words around it or change it, you will follow the memo from then on instead of the original.
This memo takes the place of the earlier one. Copy what is still needed from the earlier one just as it is written there, and of what you have written into a file say only where it is. Write what matters most first, and do not go over {tokens} tokens. If it is longer, its end is cut off.

## leaving
Files that go out of sight this time: {files}. Leave none of them out. Judge for each file what the rest of the work needs from it, and write one line on each. What you do not write down here has to be read again.

## again
With this, the beginning has been cleared {times} times in this request. No file has changed since the last time, and you have read {files} again, which you had read before. This means that what this work needs does not all fit in at once. If you start by reading all of it again, you will come back to this point. Write the memo so that at least one more part is finished. After that, choose one of the parts that are left, read only the places it needs, finish it, and then go on to the next.

## again_share
If several parts are left, it is better to give each part to an `explore` (to look into it) or a `delegate` (to make the changes too) of its own. Each sub-agent reads in a space of its own and returns only the conclusion.

## memo
The conversation was long, so its beginning was shortened. This is the memo that you wrote before that. If you were in the middle of some work, go on with it. Do not check again the parts that are written down as finished, and read only the places that the remaining parts need. If the work has several items, write the result into a file right away each time you finish one. What is written in a file stays, even when the beginning is cleared again.

{memo}

## memo_between
The conversation was shortened, and its beginning was replaced with a summary. This is the memo that you wrote before that.

{memo}

Only you see this memo. Use only what the next request needs from it. Do the work that is written there as left only when the user says to go on with it. Before that, do not say in an answer that it is left.

## summary
The beginning of this conversation was replaced with the summary below because of its length. It is not a new request, it is what has happened so far. The user's words are the original text, and of long ones only both ends are left. "Done" is what was really done in that request, written down by koda. The numbers in square brackets are step numbers.
- The rules that the user has set and what has already been decided still hold. If something was changed later, the later one is right.
- Do not write values, error messages or file contents that are not here as if you remembered them. When you need them, see the full text of that step with `recall(step=number)`, or search with `recall(query=...)`.
- Files may have changed since then, so check in the file what it holds now. If you were working from a file that has requirements or rules in it, read that file again before you go on.

## beginning
There is no room, so only the beginning is kept. Full text: recall(step={step})

## left_out
Requests older than these, left out for length: {count}. They can be found with recall(query=...).

## running
The request you are working on now is [{step}], and it is not finished yet. Do not start over, go on with it. Check the present state before you do the same work again. Done so far: {did}

## limit
{why}. Do not call a tool, answer with the results so far. Tell apart in the answer what is finished and what is not.

## go_on
The answer was cut off at the output limit. Do not repeat the same content, go on writing from where it broke off.

## request_number
Request {number} in this session, counting all requests including questions. Messages added while a request runs are part of that request.

## thinking_limit
Your thinking was ended at its limit, so the answer you have just written may have come too early. It was not delivered. Look at the request and the results above. If work is left, go on with it, and do not repeat what has succeeded. If nothing is left, write the whole answer again. Only the last answer is read, so it must not merely say that the work is done.

## thought_too_long
The thinking used up the output limit, so there was neither an answer nor a tool call. Decide only the next step, briefly, and call a tool or answer at once. If an answer that you were writing was cut off before this, go on writing from where it broke off.

## circles
The last reply repeated the same text without end, so it was broken off and thrown away. Nothing was run and no file has changed. Do it again without the part that was repeated. If an answer that you were writing was cut off before this, go on writing from where it broke off. If the same line is really needed that many times, run a short command that makes it, and if the user has asked for such a repetition, write it again.

## cut_call
The reply was cut off at the output limit, so this tool call was not run. No file has changed. Split the content: make the first part with write_file, then add the rest with patch_file, inserting at the end of the file, or with edit_file.

## bad_json
The tool arguments were not valid JSON, so the call was not run. Escape quotation marks and backslashes and make the same call again.

## interrupted
koda stopped before this call was finished. It is not known how far it got, so check the present state if you need to.

## not_begun
koda stopped before it ran this call. The call was not run.

## killed
koda was closed in the middle of the request above. When you go on with it, check the present state before you do the same work again.

## rejected
The answer right before this did not pass the verification. Treat it as not confirmed. Opinion of the verifier: {why}

## stopped
The request above stopped before it was finished ({why}). Even if there is an answer already, treat it as not confirmed. Some of the work may not be finished, so when you go on with it, look at the present state first.
Done until then: {done}
What the user has seen of the answer that was being written: {seen}

## undone
With /undo the user has taken back what was changed in the request "{task}". These files have the content from before that request: {files}
Where koda put the files it replaced or removed during this undo: {aside}

## partly_undone
After /undo the request "{task}" is {scope}.
Where koda put the files it replaced or removed during this undo: {aside}

## undo_list
This list describes earlier changes, the newest first. Nothing was restored yet. Call undo with the chosen id to restore eligible files. Each path is checked independently. Files that changed again after that request will be skipped even with everything=true. Files that the user or another session changed while it ran go back with everything=true, so name them and ask first. To take back several requests, take one after the other, the newest first. Read the result before reporting what was restored.

## undo_changed_since
These paths no longer matched the recorded state after the earlier request, so they were left untouched: {paths}

## undo_left
Other paths left in place: {paths}. Their content was not recorded (secrets, very large files, what git ignores), or they are older than the request (unpacked, moved or copied here, so this may be the only copy), or they could not be written. The record does not establish which of these holds for each.

## undo_aside
Copies of the files replaced or removed during this undo: {paths}. Location: {aside}. Skipped files were not copied there.

## shortened
To save room, only both ends of {chars} characters are kept. Full text: recall(step={step})

## portions
The results that came at once were larger than the window, so only both ends are given of {cut} of them. You have not seen the middle yet, so do not count it as seen. First find out what you need from the results that are given whole and write it down, then look at the rest again, in portions that fit.

## job
There is an answer, but you have not yet seen the result of some of the commands that you have started. If you need the result of one that is 'running', wait for it with job(action="wait"), and if it is meant to keep running, like a server, leave it as it is. If there is work left, go on with it, otherwise answer again. The user does not see the answer you have just written, so write a report on the whole request in the last answer.

{results}

## jobs_over
Jobs that were running in the background have ended meanwhile.

{results}

The results of the jobs end here. The user's words are below this.

## wrong_arguments
The arguments do not fit, so the call was not run ({problems}). Arguments of {tool}: {names}

## no_more_calls
{why}. The call was not run. Do not call any more tools, answer with what you have found out so far.

## nothing_new
You have made this call before, and the last {times} calls have told you nothing new, so it was not run. If you are waiting for something, wait for it in one go, with a command that has `sleep` in front or with job. Otherwise use another way or go on to the next step.

## went_well
Before this, `{failed}` ended with exit_code={code}, and this command, which adds something to it, worked. If it always has to be done like this in this project, write down the command that worked, just as it is, with remember, so that the next session does not have to find it out again. If it is needed only this time, or has a secret in it, do not write it down.

## output_cut
The output is long, so its middle was left out. See the whole with read_artifact('{id}', start_line, end_line). Lines in all: {lines}.

## no_picture
{kind}: a picture or file that a tool has returned cannot be put here. Use a tool that gives its result as text. If analyze_image is available, you can also save the picture to a file and inspect it there.

## no_such_tool
There is no tool '{tool}'. Tools that you can use: {tools}

## call_broke
This call could not be processed ({error}). The tool may have run, so check the present state if you need to.

## mark_in_command
The {mark} in the command is a mark that koda puts in when it shows something, and not the real content, so the command was not run. Do not copy the value out, use a command that moves the file or reads it through a variable.

## denied
{reason}. This command cannot be run, whether it is approved or not.

## needs_a_person
{reason}. This command needs the approval of a person, so it cannot be run with automatic approval (--yolo).

## would_discard
{what}. So it was not run. To take back only what you have changed, edit that part yourself. If the user has told you to throw that content away as well, make the same call again. The next time it will be run.

## declined
The user did not approve running '{tool}'. Do not make the same call again. If there is no other way, write in the answer what you could not do.

## in_words
Instead of approving or refusing '{tool}', the user has written something. This call was not run. Read the user's words that come right after this and act on them. If they do not tell you to leave this call out and you still need it, make it again. The user will then be asked again.

## rewritten
The user changed the command while approving it. The user's words that come right after this are that change. The result above is that of the changed command `{command}`, and the command that you gave was not run. The user has decided it that way, so do not give your command again.

## rewritten_in_vain
The user changed your command to `{command}`, and the words above are about that command. The command that you gave was not run either.

## rewritten_cut
The user changed your command to `{command}` and had it run. That is the command that was broken off, and the command that you gave was not run.

## no_image
'{path}' is not an image file. Give a PNG, JPEG or WebP.

## answered
The user has answered. The answer is the user's words that come right after this.

## passed_over
The user has passed the question over without an answer. Decide it by your own judgement and go on. Write in the last answer how you decided it.

## strange_words
Your answer has words in letters that the user does not use: {words}
If they are not meant, put them into the language that the user writes in and write the whole answer again. If they are meant, as in a translation or a quotation, write the same answer again just as it was. Do not call a tool. The user has not seen the answer you have just written.

## strange_title
There are words written in letters that are not in the request: {words}. Write it again in the language of the request. Write the title alone.

## no_title
This is not a title. Write again, only a title of two or three words. Write the title alone.

## empty
The answer is empty. If the work is finished, report the result on the basis of what you have really done and checked. If it is not finished, call the next tool now and go on. If a tool result has a note on an error, follow that note.

## objection
The verification step did not accept this work as complete. This is not a new request of the user, it belongs to the request you were working on.

Opinion of the verifier:
{detail}

The opinion can be wrong. The verifier sees the conversation before this in a shortened form. Check two things before you repair anything.
1. Does what the opinion asks for agree with the user's words? What the user has set so far and what they have said not to do come before this opinion. Where the opinion goes against what the user has said, do not repair that part, and write in the answer which words of the user are the reason.
2. Is the state really as the opinion says? Check it with files and commands. If it is not, do not repair it, and put the result that shows this into the answer.
If both are true, repair only that part and run the smallest check that belongs to it again. Do not do finished work over again from the start.
Only the last answer stays as the result. It is not a reply to this opinion but a report on the whole request, and it begins with the conclusion. Do not write that there was a verification or an opinion. Only when there is something that you have decided not to repair, write what it is and why.

## changed
Something has changed since this conversation began. What stands here is right, in place of what was written before.

{parts}

## said_meanwhile
While you and the other agents were at work, the user said this. Follow only what concerns the work you were given. New work that the user asks for is done by the main agent.
{text}

## of_a_piece
This was a command of the sub-agent "{title}". The command as the user changed it has already been run there, so do not run it again.

## no_report
The sub-agent could not leave a report ({why}). Tool calls that it made: {calls}. What it had done until then is still there. Files changed with the edit tools: {files}. Check the present state yourself and go on only with what is left.

## last_words
This is the last thing that the sub-agent said. It is not confirmed: {text}

## piece
sub-agent

## piece_done
finished its work

## piece_limit
reached the limit of tool calls, so it got only this far and reported

## piece_circle
only repeated the same calls, so it got only this far and reported

## piece_cut
its answer broke off in the middle, so it reported only this far

## piece_silent
ended without a report

## piece_broken
broke off halfway

## piece_stopped
stopped by the user

## piece_waiting
did not begin

## piece_killed
broke off when koda was closed

## crew_over
This is work that you handed over before and whose report has not reached you. Where it was finished, its report is below. Check whether it is still right before you use it.
{agents}

## piece_calls
tool calls: {n}

## piece_files
files changed with the edit tools: {files}

## jobs_now
Jobs that are running in the background now
{jobs}

## list_now
The to-do list that you have written
{todos}

## no_work
What you have done so far does not support your answer, so it was not delivered. Review the request and the tool results. Carry out the missing work or check the facts, then write the whole answer again from the evidence.
If it is work that you cannot do, write that you have not done it and why. If it is work that can only be done once the user has decided something, ask that one thing.

## after_question
This call did not run. Read the answer to your question before deciding what to do next.

## began_earlier
this command was started before the edits above

## left_running
A process that this command has started is still running. Process group {group}. {until}

## newest_output
There is a lot of output, so its beginning was left out and only the last {megabytes} MB were read

## ran_sealed
This command ran in a place where the network and writing are blocked. It may have failed because of that, so do not conclude that something 'does not exist' or is 'not logged in'
