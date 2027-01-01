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


def test_counting_schemas_does_not_load_project_or_credentials(make_workspace, monkeypatch):
    from koda.agent import run

    ws = make_workspace({})
    session = Session(ws.root)
    monkeypatch.setattr(run, "load_project", lambda *a: (_ for _ in ()).throw(AssertionError()))
    monkeypatch.setenv("PRIMARY", "bogus")
    ordinary = [tool.name for tool in tools_of(session, ws, images=False)]
    with_images = [tool.name for tool in tools_of(session, ws)]
    assert "parse_screen" in with_images and "parse_screen" not in ordinary
    assert ordinary == [name for name in with_images if name in ordinary]
