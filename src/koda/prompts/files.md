What the agent reads when a file cannot be read or changed. The screen tells by the first line of a text which one it was, see widgets.came_of().

## none
No such file: {path}.{similar}

## similar
Files with a similar name: {files}

## folder
'{path}' is a folder. Look at it with list_files.

## device
'{path}' is not a file but a pipe or a device, so it is not read.

## no_text
{why}. Do not read it with this tool (text files only).

## behind_the_end
offset {offset} is beyond the end of the file (lines in all: {total}).

## past_column
Column {column} is beyond line {line}. Read that line from column 1.

## more_columns
{total} characters in all. Next: column={next} or `cut -c{next}-`)

## next_line
Next line: offset={next}

## more_lines
…(lines {start}-{end} of {total} shown. To see more, call again with offset={next})

## in_git
'{path}' is part of the internals of the git repository, so it is not changed

## in_koda
'{path}' is where koda keeps its sessions and its undo records, so it is not changed

## root
The workspace root cannot be deleted

## no_text_to_change
{path}: {why}. It cannot be changed with this tool.

## encoding
{path} is encoded in {encoding}, which cannot hold {letters} (nothing was written). Do without such characters, or, if the user wants it, convert the file to UTF-8 as a separate step.

## mark
{mark} is not part of the file but koda's mark for {what}. Leave that line as it is, and change the parts around it with multi_edit or edit_file. To replace the line itself, begin a patch_file at it and give it in expected_head as read_file shows it.

## not_seen
{path} exists already, and there is no record that you have seen all of it (nothing was written).{missing} Read all lines with read_file. To continue a cut line, pass its line number as offset and the next column as column. To change only a part, use edit_file.

## covered
{path} holds secrets that koda does not show you, in these lines: {lines}. This call would lose them, and nothing could bring them back (nothing was written). Change the other lines with multi_edit or edit_file. If such a line itself has to go or to change, begin a patch_file at that line and give it in expected_head as read_file shows it.

## lines_not_seen
Lines you have not seen yet: {lines}.

## changed_since
{path} has changed since you last saw it (nothing was written). The user or another program may have edited it, so look at all of its lines again with read_file, and write it so that those changes are kept.

## busy
{path} is being changed by another edit (nothing was written). Read it again before editing it.

## changed_while_asked
{path} changed while the user was looking at this edit. Made now, it would be a different edit from the one the user has allowed (nothing was written). Look at it again with read_file, and make the edit so that those changes are kept.

## old_empty
old is empty. To create a new file, use write_file. To insert something, put the lines before and after that place into old.

## old_is_new
old and new are the same. {path} was not changed.

## no_match
old was not found in {path}. It has to be the same down to every space and line break. Look at the lines in question with read_file and copy them as they are.

## near
Most similar lines:
{lines}

## matches
old matches {total} times in {path} (by default it has to be unique). Lines where it starts: {lines}. Make it unique with a longer context, or use replace_all=true.

## edits_empty
edits has to be a list [{{old, new}}] that is not empty.

## edits_shape
edits[{i}] has to have the form {{old, new}}, with new and with an old that is not empty (rolled back, nothing was written).

## edits_no_match
The old of edits[{i}] was not found (rolled back, nothing was written). Check with read_file.

## edits_matches
The old of edits[{i}] matches {total} times (it has to be unique) (rolled back, nothing was written). Check with read_file.

## patch_insert
The insert position start_line={start} is out of range (1..{last}).

## patch_range
Wrong range start={start} end={end} (lines of the file: {total}; 1<=start<=end<=total lines, for an insert start=end+1).

## patch_anchor
Anchor mismatch: {path}:{start} differs from expected_head. The lines of the file may have shifted (drift).
  expected: {wanted}
  actual: {really}
{advice}

## patch_moved
The expected line is now at line {line}. Move start_line and end_line by the difference and call again.

## patch_look_again
Check the current line numbers again with read_file.
