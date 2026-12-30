from __future__ import annotations

from langchain_core.tools import tool

from ..artifacts import ArtifactStore


def make_artifact_tools(store: ArtifactStore) -> list:
    """The tool that reads on in an output that was cut."""

    @tool
    def read_artifact(artifact_id: str, start_line: int = 1, end_line: int = 200) -> str:
        """Reads the given range of lines from the original of a tool output that was cut.

        When the result of a tool has the note "See the whole with read_artifact('<id>', ...)", call this with that id.

        Args:
            artifact_id: The artifact id in that note (for example "003-run_command")
            start_line: The first line (counted from 1)
            end_line: The last line (included)
        """
        return store.read_range(artifact_id, start_line, end_line)

    return [read_artifact]
