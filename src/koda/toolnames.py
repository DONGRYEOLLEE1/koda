"""The tools of koda by what they do. Gates, records and screens know a tool by its name alone, so a new one is entered here and nowhere else. Nothing is imported, because all of them import this."""
from __future__ import annotations

EDIT_TOOLS = frozenset({"write_file", "edit_file", "multi_edit", "patch_file"})
DELETE_TOOLS = frozenset({"delete_path"})       # by itself, because a yes to edits for the session must not cover it
SHELL_TOOLS = frozenset({"run_command", "run_readonly_command"})        # what may run is told by their command
TALK_TOOLS = frozenset({"todo_write", "ask_user"})      # words between the agent and the person. Nothing of it is work
SCREEN_TOOLS = ("render_page", "parse_screen", "screen_diff")
LOOK_TOOLS = frozenset({"read_file", "search_text", "list_files", "read_artifact", "recall", "skill"})      # what comes back stands in files
# Nobody is asked about these. About everything else a person is, the tools of MCP servers included.
SAFE_TOOLS = frozenset({
    *SCREEN_TOOLS, *LOOK_TOOLS, "run_readonly_command", "analyze_image", "explore",
    "job",          # only commands koda has started, and those were asked about
    "delegate", "follow_up",        # every call of the agent they set to work is asked about by itself
    "todo_write",   # a list on the screen
    "remember",     # one short line in koda's own files, which the user gets to see
    "ask_user",     # it is a question itself
})
# Neighbouring calls of these run side by side. Not of the other safe ones: a comparison reads what the render before it wrote,
# and whoever waits for a job wants its result before the next step.
SIDE_BY_SIDE = SAFE_TOOLS - {"render_page", "job", "remember", "delegate", "follow_up", "ask_user"}
OWN_TOOLS = SAFE_TOOLS | EDIT_TOOLS | DELETE_TOOLS | SHELL_TOOLS | {"undo"}
