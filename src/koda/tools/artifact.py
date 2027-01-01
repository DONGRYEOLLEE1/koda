from __future__ import annotations

from langchain_core.tools import tool

from ..artifacts import ArtifactStore


def make_artifact_tools(store: ArtifactStore) -> list:
    """The tool that reads on in an output that was cut."""

    @tool
    def read_artifact(artifact_id: str, start_line: int = 1, end_line: int = 200) -> str:
        """Read an inclusive, 1-based line range from a truncated tool result. Use the artifact_id in the truncation notice."""
        return store.read_range(artifact_id, start_line, end_line)

    return [read_artifact]
