"""Every model request carries the built-in tool schemas, including their descriptions."""
from koda.agent.context import schema_tokens
from koda.agent.run import tools_of
from koda.session import Session
from koda.toolnames import OWN_TOOLS


def test_full_builtin_catalogue_fits_the_prompt_budget(make_workspace):
    ws = make_workspace({"skills/x/SKILL.md": "---\nname: x\ndescription: x\n---\n"})
    tools = tools_of(Session(ws.root), ws)
    assert {t.name for t in tools} == OWN_TOOLS - {"run_readonly_command"}
    assert all(t.description.strip() for t in tools)
    # Allow small schema differences between LangChain versions. The previous catalogue took over 5,400.
    assert schema_tokens(tools) <= 3_600
