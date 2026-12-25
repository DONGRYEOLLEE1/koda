from __future__ import annotations

from harness import ScriptedModel

from koda.agent.run import Agent, system_prompt
from koda.project import load_project
from koda.skills import Skill, load_skills
from koda.tools import SAFE_TOOLS
from koda.tools.skill import make_skill_tools
from koda.workspace import Workspace


def _write_skill(root, name, frontmatter, body="본문 지침."):
    d = root / "skills" / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\n{frontmatter}\n---\n{body}\n", encoding="utf-8")
    return d


# --- 발견 + frontmatter 파싱 ---

def test_load_skills_parses_frontmatter(tmp_path):
    _write_skill(tmp_path, "frontend-design",
                 "name: frontend-design\ndescription: 뚜렷한 시각 디자인 지침")
    skills = load_skills(str(tmp_path))
    assert len(skills) == 1
    assert skills[0].name == "frontend-design"
    assert skills[0].description == "뚜렷한 시각 디자인 지침"
    assert skills[0].path.endswith("frontend-design/SKILL.md")


def test_load_skills_missing_dir_is_empty(tmp_path):
    # skills/ 없음 = 정상(스킬은 선택 기능) → 무회귀
    assert load_skills(str(tmp_path)) == []


def test_load_skills_minimal_parser_fallback_when_no_yaml(tmp_path, monkeypatch):
    # yaml 미설치 상황을 강제해 최소 파서 폴백 경로를 직접 검증
    import sys
    monkeypatch.setitem(sys.modules, "yaml", None)  # import yaml → ImportError
    _write_skill(tmp_path, "s1", "name: s1\ndescription: 단일 줄 설명")
    skills = load_skills(str(tmp_path))
    assert skills[0].name == "s1" and skills[0].description == "단일 줄 설명"


# --- 본문 조회 도구 ---

def test_skill_tool_returns_body_and_guides_on_unknown(tmp_path):
    _write_skill(tmp_path, "s1", "name: s1\ndescription: d", body="# 지침\n따라 하라.")
    skills = load_skills(str(tmp_path))
    (tool,) = make_skill_tools(skills)
    out = tool.invoke({"name": "s1"})
    assert "따라 하라" in out and "---" not in out.split("\n")[0]  # frontmatter 제외 본문
    miss = tool.invoke({"name": "없는스킬"})
    assert "없습니다" in miss and "s1" in miss  # 에러 아닌 안내 + 사용 가능 목록


def test_make_skill_tools_empty_when_no_skills():
    assert make_skill_tools([]) == []


# --- 안전: skill 은 읽기 전용 SAFE ---

def test_skill_is_safe_tool():
    assert "skill" in SAFE_TOOLS  # 승인 게이트 없이 통과(본문 반환만)


# --- 프롬프트 주입 ---

def test_skill_list_stands_before_what_changes_more_often(tmp_path):
    skills = [Skill("frontend-design", "뚜렷한 시각 디자인 지침", "", "")]
    text = system_prompt("koda", skills, None, "- 기억된 사실")
    assert "frontend-design: 뚜렷한 시각 디자인 지침" in text
    assert text.index("사용 가능한 스킬") < text.index("## 기억 (")      # 정적인 것이 앞에 있어야 서버 캐시가 오래 산다
    assert "사용 가능한 스킬" not in system_prompt("koda")


def test_agent_gets_the_skill_tool_only_with_skills(tmp_path):
    tools = lambda skills: set(Agent(ScriptedModel(steps=[]), None, Workspace(tmp_path), None, None, None, skills=skills).loop.calls.tools)
    assert "skill" in tools([Skill("a", "b", "", "")]) and "skill" not in tools([])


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
    assert "pytest" in load_project(root).rules
