from ..workspace import Workspace
from .edit import make_editor_tools
from .filesystem import make_filesystem_tools
from .shell import make_readonly_shell_tools, make_shell_tools


def make_readonly_tools(ws: Workspace, *, command_timeout: int | None = None) -> list:
    """What an explorer has: files and a shell, both only for reading."""
    return make_filesystem_tools(ws) + make_readonly_shell_tools(ws, command_timeout=command_timeout)


def make_all_tools(ws: Workspace, jobs=None, seen=None, *, command_timeout: int | None = None) -> list:
    """The tools that read, run commands and edit."""
    return make_filesystem_tools(ws, seen) + make_shell_tools(ws, jobs, command_timeout=command_timeout) + make_editor_tools(ws, seen)
