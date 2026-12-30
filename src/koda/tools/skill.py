from __future__ import annotations

from langchain_core.tools import ToolException, tool

from ..skills import Skill, skill_body


def make_skill_tools(skills: list[Skill]) -> list:
    """The tool that loads a skill. Without skills there is none."""

    if not skills:
        return []

    by_name = {s.name: s for s in skills}
    names_list = "\n".join(f"  - {s.name}: {s.description}" for s in skills)

    @tool
    def skill(name: str) -> str:
        """Loads the full instructions of a skill that is relevant. Call it only when you judge that there is a skill that has to do with the current request.

        Args:
            name: The name of the skill to load
        """
        s = by_name.get(name)
        if s is None:
            raise ToolException(f"There is no skill '{name}'. Skills you can use:\n{names_list}")
        return skill_body(s)

    return [skill]
