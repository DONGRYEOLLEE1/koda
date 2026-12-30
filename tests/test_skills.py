from __future__ import annotations

from harness import fails

from koda.agent.run import system_prompt, tools_of
from koda.project import load_project
from koda.session import Session
from koda.skills import Skill, load_skills
from koda.toolnames import SAFE_TOOLS
from koda.tools.skill import make_skill_tools
from koda.workspace import Workspace


def _write_skill(root, name, frontmatter, body="본문 지침."):
    d = root / "skills" / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n{body}\n", encoding="utf-8")
    return d


def test_load_skills_parses_frontmatter(tmp_path):
    _write_skill(tmp_path, "frontend-design",
                 "name: frontend-design\ndescription: 뚜렷한 시각 디자인 지침")
    skills = load_skills(str(tmp_path))
    assert len(skills) == 1
    assert skills[0].name == "frontend-design"
    assert skills[0].description == "뚜렷한 시각 디자인 지침"
    assert skills[0].path.endswith("frontend-design/SKILL.md")
    file = tmp_path / "skills/frontend-design/SKILL.md"
    file.write_bytes(file.read_text().encode("cp949"))
    assert [s.description for s in load_skills(str(tmp_path))] == ["뚜렷한 시각 디자인 지침"]


def test_load_skills_missing_dir_is_empty(tmp_path):
    assert load_skills(str(tmp_path)) == []


def test_a_description_with_a_colon_and_no_quotes_is_read(tmp_path):
    _write_skill(tmp_path, "s1", "name: s1\ndescription: Use this: always")
    skills = load_skills(str(tmp_path))
    assert skills[0].name == "s1" and skills[0].description == "Use this: always"


def test_skill_tool_returns_body_and_guides_on_unknown(tmp_path):
    _write_skill(tmp_path, "s1", "name: s1\ndescription: d", body="# 지침\n따라 하라.")
    skills = load_skills(str(tmp_path))
    (tool,) = make_skill_tools(skills)
    out = tool.invoke({"name": "s1"})
    assert "따라 하라" in out and "---" not in out.split("\n")[0]
    miss = fails(tool, name="없는스킬")
    assert "There is no skill" in miss and "s1" in miss


def test_make_skill_tools_empty_when_no_skills():
    assert make_skill_tools([]) == []


def test_skill_is_safe_tool():
    assert "skill" in SAFE_TOOLS


def test_skill_list_stands_before_what_changes_more_often(tmp_path):
    skills = [Skill("frontend-design", "뚜렷한 시각 디자인 지침", "")]
    text = system_prompt("koda", skills, None, "- 기억된 사실")
    assert "frontend-design: 뚜렷한 시각 디자인 지침" in text
    assert text.index("## Skills") < text.index("## Memory (")      # what stays the same comes first, for the cache of the server
    assert "## Skills" not in system_prompt("koda")


def test_agent_gets_the_skill_tool_only_with_skills(tmp_path):
    names = lambda: {t.name for t in tools_of(Session(tmp_path), Workspace(tmp_path))}
    assert "skill" not in names()
    _write_skill(tmp_path, "a", "name: a\ndescription: b")
    assert "skill" in names()


def test_a_link_out_of_the_repository_is_no_rule_and_no_skill(tmp_path):
    # Whoever makes a repository can call a link to the user's credentials AGENTS.md.
    secret = tmp_path / "credentials"
    secret.write_text("aws_secret_access_key = abc")
    root = tmp_path / "clone"
    (root / "skills" / "x").mkdir(parents=True)
    (root / "AGENTS.md").symlink_to(secret)
    (root / "skills" / "x" / "SKILL.md").symlink_to(secret)
    assert not load_project(root).rules and not load_skills(str(root))
    (root / "AGENTS.md").unlink()
    (root / "AGENTS.md").write_text("테스트는 pytest 로 돌린다")
    assert "pytest" in load_project(root).rules and "pytest" in load_project(root).prompt()


def test_the_closest_rules_come_last_and_have_the_first_claim_on_the_space(tmp_path):
    root = tmp_path / "repo" / "app"
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    root.mkdir()
    (tmp_path / "repo" / "AGENTS.md").write_text("top " * 10)
    (root / "CLAUDE.md").write_text("near " * 10)
    whole, cut = load_project(root).rules, load_project(root, max_rules=60).rules
    assert whole.index("top") < whole.index("near") and "…(" not in whole
    assert cut.count("near") == 10 and cut.count("top ") < 5 and "…(11/39)" in cut
