from __future__ import annotations

import pytest
from pydantic import ValidationError

from koda import trust
from koda.config import ModelSettings, clear_out, closed_to_koda, gone_settings, load_model_settings, store_of, switch_model

_FULL = {
    "primary": "local", "local_api_key": "nothing",
    "local_base_url": "http://h:1/v1", "local_model": "m.gguf",
    "api_key": "", "base_url": "https://api.openai.com/v1", "model": "gpt-4o-mini",
}


def test_a_wrong_address_is_named_and_no_key_with_it(monkeypatch, tmp_path, capsys):
    from koda.cli import _preflight_config
    (tmp_path / ".env").write_text("MODEL=m\nOPENAI_BASE_URL=https://[my-gateway/v1\nOPENAI_API_KEY=sk-of-the-gateway\n")
    monkeypatch.setattr("koda.config._env_files", lambda env_file=None: (str(tmp_path / ".env"),))
    said = _preflight_config() == 2 and capsys.readouterr().err
    assert "OPENAI_BASE_URL=https://[my-gateway/v1" in said and "sk-of-the-gateway" not in said
    with pytest.raises(ValueError) as e:
        switch_model(ModelSettings(_env_file=None, api_key="sk-secret"), "m", "custom", "https://[x")
    assert "sk-secret" not in str(e.value)


def test_the_way_back_to_the_users_own_server_brings_its_settings(monkeypatch, tmp_path):
    (tmp_path / ".env").write_text('PRIMARY=local\nLOCAL_MODEL_NAME=q\nEXTRA_BODY={"a": 1}\nTHINKING_BUDGET=2000\nANTHROPIC_API_KEY=k\n')
    monkeypatch.setattr("koda.config._env_files", lambda env_file=None: (str(tmp_path / ".env"),))
    start = ModelSettings.from_files()
    away = switch_model(start, "claude-sonnet-5-6", "anthropic")
    back = switch_model(away, "q", "local")
    assert (away.extra_body, away.thinking_budget) == ({}, None) and (back.extra_body, back.thinking_budget) == ({"a": 1}, 2000)


@pytest.mark.parametrize("given, kept", [("off", "none"), ("LOW", "low"), ("high", "high"), ("none", "none")])
def test_an_effort_means_what_it_says(given, kept):
    assert ModelSettings(_env_file=None, reasoning_effort=given).reasoning_effort == kept


def test_without_any_setting_it_is_deepseek_and_only_the_key_is_missing():
    s = ModelSettings(_env_file=None)
    assert (s.primary, s.provider, s.base_url, s.cloud_key) == ("cloud", "deepseek", "https://api.deepseek.com", "")
    assert s.reasoning_effort == "" and s.koda_temperature is None      # nothing is sent that nobody has asked for
    assert s.structured_method == "function_calling"            # it refuses json_schema


def test_env_var_overrides_default(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env")
    monkeypatch.setenv("OPENAI_MODEL_NAME", "gpt-5")
    s = ModelSettings(_env_file=None)
    assert s.api_key == "sk-env" and s.model == "gpt-5"
    monkeypatch.setenv("PRIMARY", "openai")         # what the cloud was called before
    assert ModelSettings(_env_file=None).primary == "cloud"


def test_load_from_env_file_and_types(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "PRIMARY=local\n"
        "LOCAL_API_KEY=nothing\n"
        "LOCAL_OPENAI_BASE_URL=http://h:1/v1\n"
        "LOCAL_MODEL_NAME=m.gguf\n"
        "OPENAI_API_KEY=sk-xyz\n"
        "OPENAI_BASE_URL=https://api.openai.com/v1\n"
        "OPENAI_MODEL_NAME=gpt-4o-mini\n",
        encoding="utf-8",
    )
    s = ModelSettings(_env_file=str(env))
    assert s.local_base_url == "http://h:1/v1"
    assert s.api_key == "sk-xyz"


def test_fields_of_a_request_are_given_as_json(monkeypatch):
    s = ModelSettings(_env_file=None)
    assert s.thinking_off == {"reasoning_effort": "none"} and s.extra_body == {}
    monkeypatch.setenv("EXTRA_BODY", '{"thinking_budget_tokens": 4096}')
    monkeypatch.setenv("THINKING_OFF", "{}")
    s = ModelSettings(_env_file=None)
    assert s.thinking_off == {} and s.extra_body == {"thinking_budget_tokens": 4096}
    assert switch_model(s, "gpt-5.6", api_key="k").extra_body == {}         # another server would refuse it
    monkeypatch.setenv("EXTRA_BODY", "thinking_budget_tokens=4096")
    with pytest.raises(ValidationError):
        ModelSettings(_env_file=None)


@pytest.mark.parametrize("given, meant", [
    ({"REASONING_STYLE": "qwen", "REASONING_EFFORT": "medium"},
     {"effort": "", "extra_body": {"chat_template_kwargs": {"enable_thinking": True}}, "thinking_off": {"chat_template_kwargs": {"enable_thinking": False}}}),
    ({"REASONING_STYLE": "off"}, {"effort": "", "thinking_off": {}, "budget": 0}),
    ({"REASONING_CODER": "off", "REASONING_EFFORT": "high"}, {"effort": "none"}),
    ({"REASONING_STYLE": "effort", "REASONING_CODER": "on"}, {"effort": "", "budget": 4096}),
    ({"REASONING_STYLE": "qwen", "THINKING_OFF": "{}"}, {"thinking_off": {}}),           # what is new wins
    ({"THINKING_BUDGET_CODER": "1000"}, {"budget": 1000}), ({"THINKING_BUDGET_CODER": "-1"}, {"budget": 0}),
    ({"STRUCTURED_METHOD": "auto"}, {"structured_method": "json_schema"}),
])
def test_a_settings_file_of_an_older_koda_goes_on_working(monkeypatch, given, meant):
    monkeypatch.setenv("PRIMARY", "local")
    for name, value in given.items():
        monkeypatch.setenv(name, value)
    s = ModelSettings.from_files()
    assert {name: getattr(s, name) for name in meant} == meant and gone_settings() == ""
    louder = switch_model(s.model_copy(update={"reasoning_effort": "high"}), "other")
    assert louder.effort == "high"          # what /model has set is not taken back


def test_a_setting_that_is_gone_is_named_with_what_to_use(tmp_path, monkeypatch):
    assert gone_settings() == ""
    monkeypatch.setenv("FALLBACK_ENABLED", "true")
    monkeypatch.setenv("THINKING_BUDGET_EXPLORE", "")           # an empty one sets nothing
    assert "FALLBACK_ENABLED" in gone_settings() and "PRIMARY" in gone_settings() and "EXPLORE" not in gone_settings()


def test_invalid_base_url_rejected():
    with pytest.raises(ValidationError):
        ModelSettings(_env_file=None, **{**_FULL, "local_base_url": "ftp://nope"})


def test_invalid_primary_rejected():
    with pytest.raises(ValidationError):
        ModelSettings(_env_file=None, **{**_FULL, "primary": "banana"})


def test_env_files_layered(tmp_path, monkeypatch):
    from koda.config import _env_files
    monkeypatch.chdir(tmp_path)
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    assert _env_files("/explicit.env") == ("/explicit.env",)            # one that is named stands alone
    assert _env_files() == ()
    koda_dir = fake_home / ".koda"
    koda_dir.mkdir(parents=True)
    (koda_dir / ".env").write_text("PRIMARY=local", encoding="utf-8")
    assert _env_files() == (str(koda_dir / ".env"),)
    (tmp_path / ".env").write_text("PRIMARY=local", encoding="utf-8")
    assert _env_files() == (str(koda_dir / ".env"),)            # the one of the folder counts once the user has agreed to it
    trust.settle(tmp_path, True)
    assert _env_files() == (str(koda_dir / ".env"), ".env")


def test_the_file_of_a_folder_hides_only_what_it_sets_itself(tmp_path, monkeypatch):
    from koda.config import load_langfuse_settings, load_model_settings
    for k in ("LANGFUSE_HOST", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.chdir(tmp_path)
    fake_home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(fake_home))
    koda_dir = fake_home / ".koda"
    koda_dir.mkdir(parents=True)
    (koda_dir / ".env").write_text(
        "LANGFUSE_HOST=http://lf\nLANGFUSE_PUBLIC_KEY=pk-global\nLANGFUSE_SECRET_KEY=sk-global\nPRIMARY=local\n", encoding="utf-8")
    (tmp_path / ".env").write_text("OPENAI_API_KEY=sk-project\n", encoding="utf-8")
    trust.settle(tmp_path, True)
    assert load_langfuse_settings().enabled is True
    s = load_model_settings()
    assert (s.api_key, s.primary) == ("sk-project", "local")
    (tmp_path / ".env").write_text("LANGFUSE_PUBLIC_KEY=\n", encoding="utf-8")          # an empty one takes the key of the other file away
    assert load_langfuse_settings().enabled is False


# --- providers ---

def test_model_name_infers_openai_profile(monkeypatch):
    monkeypatch.setenv("MODEL", "gpt-5.6-terra")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-oai")
    s = ModelSettings(_env_file=None)
    assert s.base_url == "https://api.openai.com/v1"
    assert s.structured_method == "json_schema" and s.effort == "medium"
    assert s.cloud_key == "sk-oai" and s.provider == "openai" and s.use_responses_api is True


@pytest.mark.parametrize("given, key", [
    ({"model": "gpt-5", "api_key": "oa", "deepseek_api_key": "ds"}, "oa"),
    ({"model": "gpt-5", "deepseek_api_key": "ds"}, ""),
    ({"model": "deepseek-v4", "base_url": "https://gw.example/v1", "api_key": "gw", "deepseek_api_key": "ds"}, "gw"),       # given with this address
    ({"model": "deepseek-v4", "deepseek_api_key": "ds", "base_url": "https://gw.example/v1"}, ""),
    ({"model": "deepseek-v4", "api_key": "oa"}, ""),         # many have the key of OpenAI in their shell
    ({"model": "deepseek-v4", "api_key": "mine", "base_url": "https://api.deepseek.com"}, "mine"),
])
def test_a_key_goes_only_to_whom_it_was_given_for(given, key):
    assert ModelSettings(_env_file=None, **given).cloud_key == key


def test_a_model_name_alone_never_takes_a_key_or_a_conversation_to_another_company():
    gateway = ModelSettings(_env_file=None, model="big", base_url="https://gw.example/v1", api_key="the-key")
    for name in ("gpt-5.6", "deepseek-v4", "other"):
        there = switch_model(gateway, name)
        assert (there.model, there.base_url, there.cloud_key) == (name, "https://gw.example/v1", "the-key")
    assert switch_model(gateway, "gpt-5.6", provider="openai").cloud_key == "" and switch_model(gateway, "x", base_url="https://other.example/v1").cloud_key == ""
    both = ModelSettings(_env_file=None, api_key="oa", deepseek_api_key="ds")
    there = switch_model(both, "gpt-5.6")
    assert (both.cloud_key, there.cloud_key, switch_model(there, "deepseek-v4").cloud_key) == ("ds", "oa", "ds")
    local = ModelSettings(_env_file=None, primary="local", local_model="qwen", deepseek_api_key="ds")
    for name in ("gpt-oss-120b", "deepseek-v4"):
        assert switch_model(local, name).in_use[:2] == (name, "http://localhost:8080/v1")          # nor away from the user's own server
    assert not switch_model(gateway, "gpt-5.6").use_responses_api and "the-key" not in repr(gateway)


def test_explicit_values_beat_profile(monkeypatch):
    monkeypatch.setenv("MODEL", "gpt-5.6-terra")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://proxy.local/v1")
    monkeypatch.setenv("STRUCTURED_METHOD", "function_calling")
    s = ModelSettings(_env_file=None)
    assert s.base_url == "https://proxy.local/v1"
    assert s.structured_method == "function_calling" and s.row == {}


@pytest.mark.parametrize("model", ["my-finetune", "deepseek/deepseek-v4"])
def test_a_model_nobody_knows_needs_an_address(model):
    with pytest.raises(ValidationError, match="OPENAI_BASE_URL") as e:
        ModelSettings(_env_file=None, model=model, api_key="secret")
    assert "secret" not in str(e.value.errors())           # koda shows them
    s = ModelSettings(_env_file=None, model=model, base_url="https://gw.example/v1")
    assert (s.provider, s.row, s.structured_method, s.use_responses_api) == ("custom", {}, "function_calling", False)
    assert ModelSettings(_env_file=None, primary="local", model=model).provider == "local"


def test_the_address_says_who_serves_a_model_and_not_its_name():
    s = ModelSettings(_env_file=None, model="gpt-5", base_url="https://api.deepseek.com", deepseek_api_key="ds", api_key="oa")
    assert (s.provider, s.cloud_key, s.use_responses_api) == ("deepseek", "ds", False)         # the service will say that it does not have it


def test_legacy_openai_model_name_alias_still_works(monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL_NAME", "gpt-5.6-terra")
    assert ModelSettings(_env_file=None).model == "gpt-5.6-terra"


def test_switch_model_across_providers_and_local():
    from koda.config import ModelSettings, switch_model
    base = ModelSettings(_env_file=None, model="deepseek-v4-flash", deepseek_api_key="dk", local_base_url="http://127.0.0.1:4000/v1", local_model="qwen3.8-27b")
    assert base.cloud_key == "dk" and base.base_url == "https://api.deepseek.com"

    same = switch_model(base, "deepseek-v4-pro")
    assert same.model == "deepseek-v4-pro" and same.cloud_key == "dk" and same.base_url == "https://api.deepseek.com"

    oa = switch_model(base, "gpt-5.6", api_key="ok")
    assert (oa.primary, oa.base_url, oa.cloud_key, oa.use_responses_api, oa.structured_method) == \
        ("cloud", "https://api.openai.com/v1", "ok", True, "json_schema")
    assert switch_model(base, "gpt-5.6").cloud_key == ""

    loc = switch_model(oa, "qwen3.9-30b", provider="local", base_url="http://llm-gateway.example.com:4000/v1")
    assert (loc.primary, loc.local_model, loc.local_base_url) == ("local", "qwen3.9-30b", "http://llm-gateway.example.com:4000/v1")
    assert switch_model(loc, "qwen3.8-27b").local_model == "qwen3.8-27b"

    back = switch_model(loc, "deepseek-v4-flash", provider="deepseek", api_key="dk2")
    assert (back.primary, back.cloud_key, back.base_url) == ("cloud", "dk2", "https://api.deepseek.com")


def test_the_folder_of_an_older_koda_is_moved_once(home):
    from koda.config import koda_home, move_old_home
    old = home / ".config" / "koda"
    old.mkdir(parents=True)
    (old / ".env").write_text("PRIMARY=local\n")
    move_old_home()
    assert koda_home() == home / ".koda" and (home / ".koda" / ".env").is_file() and not old.exists()
    old.mkdir()
    move_old_home()
    assert old.exists()


def test_context_budget_env_var_overrides_default(monkeypatch):
    monkeypatch.setenv("CONTEXT_BUDGET_TOKENS", "1000000")
    assert ModelSettings(_env_file=None).context_budget_tokens == 1_000_000


# --- vision model settings ---

def test_vision_settings_default_empty_and_read_env(monkeypatch):
    s = ModelSettings(_env_file=None)
    assert (s.vision_model, s.vision_base_url, s.vision_api_key, s.vision_structured_method) == ("", "", "", "")
    monkeypatch.setenv("VISION_MODEL", "qwen3.6-vl")
    monkeypatch.setenv("VISION_BASE_URL", "http://127.0.0.1:8081/v1")
    monkeypatch.setenv("VISION_API_KEY", "vk")
    monkeypatch.setenv("VISION_STRUCTURED_METHOD", "json_schema")
    s = ModelSettings(_env_file=None)
    assert (s.vision_model, s.vision_base_url, s.vision_api_key, s.vision_structured_method) == \
        ("qwen3.6-vl", "http://127.0.0.1:8081/v1", "vk", "json_schema")


def test_vision_settings_load_from_env_file(tmp_path):
    env = tmp_path / ".env"
    env.write_text("VISION_MODEL=gemma-vl\nVISION_BASE_URL=https://v.example/v1\n", encoding="utf-8")
    s = ModelSettings(_env_file=str(env))
    assert s.vision_model == "gemma-vl" and s.vision_base_url == "https://v.example/v1"
    assert s.model == "deepseek-flash"        # the main model is untouched


def test_vision_base_url_and_method_are_validated():
    with pytest.raises(ValidationError):
        ModelSettings(_env_file=None, vision_base_url="ftp://nope")
    with pytest.raises(ValidationError):
        ModelSettings(_env_file=None, vision_structured_method="grammar")


def test_switch_model_keeps_vision_settings():
    from koda.config import switch_model
    base = ModelSettings(_env_file=None, vision_model="qwen-vl", vision_base_url="http://v:1/v1", vision_api_key="vk")
    switched = switch_model(base, "gpt-5.6", api_key="ok")
    assert (switched.vision_model, switched.vision_base_url, switched.vision_api_key) == ("qwen-vl", "http://v:1/v1", "vk")


def test_model_goes_to_another_address_without_the_key_of_the_last_one():
    local = ModelSettings(_env_file=None, primary="local", local_base_url="http://localhost:8000/v1", local_api_key="mine")
    assert switch_model(local, "m", base_url="http://localhost:9000/v1").local_api_key == "mine" and switch_model(local, "m", base_url="http://other.example/v1").local_api_key == "nothing"
    deepseek = ModelSettings(_env_file=None, deepseek_api_key="ds")
    assert switch_model(deepseek, "deepseek-v4", provider="custom", base_url="https://other.example/v1").cloud_key == ""
    gateway = ModelSettings(_env_file=None, base_url="https://gw.example/v1", api_key="the-key")
    assert switch_model(gateway, "deepseek-v4", provider="deepseek").cloud_key == ""


def test_a_fine_tuned_model_stays_with_openai(monkeypatch):
    monkeypatch.setenv("MODEL", "gpt-5.5")
    monkeypatch.setenv("OPENAI_API_KEY", "oa")
    there = switch_model(ModelSettings(_env_file=None), "ft:gpt-5.5:acme::abc", provider="openai")
    assert there.base_url == "https://api.openai.com/v1" and there.cloud_key == "oa"


def test_the_bulk_of_folders_nobody_has_worked_in_for_months_goes(tmp_path, home):
    import os
    import time
    long_ago = time.time() - 100 * 86400
    stores = {}
    for name in ("old", "used", "here", "linked"):
        (tmp_path / name).mkdir()
        stores[name] = store = store_of(tmp_path / name)
        for kept in ("sessions/s.json", "memory.md", "undone/20260101-0000-aaaa/a.txt", "checkpoints/HEAD", "artifacts/s/001-run.txt"):
            (store / kept).parent.mkdir(parents=True, exist_ok=True)
            (store / kept).write_text("x")
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere/mine.txt").write_text("x")
    (stores["linked"] / "checkpoints/HEAD").unlink()
    (stores["linked"] / "checkpoints").rmdir()
    (stores["linked"] / "checkpoints").symlink_to(tmp_path / "elsewhere")
    for name, store in stores.items():
        for path in (store / "sessions/s.json", store):
            if name != "used" or path == store:
                os.utime(path, (long_ago, long_ago))
    left = lambda name: sorted(p.name for p in stores[name].iterdir())
    clear_out(tmp_path / "here")
    assert left("old") == ["memory.md", "sessions", "undone"] and left("here") == left("used") == ["artifacts", "checkpoints", "memory.md", "sessions", "undone"]
    assert (tmp_path / "elsewhere/mine.txt").exists() and "artifacts" not in left("linked")
    (stores["old"] / "artifacts").mkdir()
    os.utime(stores["old"], (long_ago, long_ago))
    clear_out(tmp_path / "here")
    assert "artifacts" in left("old")           # once a day is enough


def test_what_was_copied_along_with_a_value_is_no_part_of_it(monkeypatch):
    for name, value in {"PRIMARY": "local\r", "LOCAL_OPENAI_BASE_URL": " http://h/v1\r\n", "OPENAI_API_KEY": "key-1\n", "KODA_SANDBOX": "off\r"}.items():
        monkeypatch.setenv(name, value)
    s = ModelSettings(_env_file=None)
    assert (s.primary, s.local_base_url, s.api_key, s.koda_sandbox) == ("local", "http://h/v1", "key-1", False)


def test_a_key_that_cannot_be_sent_is_named_and_not_shown(monkeypatch, capsys):
    from koda.cli import _preflight_config
    monkeypatch.setenv("MODEL", "gpt-6-luna")
    monkeypatch.setenv("OPENAI_API_KEY", "\u201csecret-1234\u201d")
    said = _preflight_config(), capsys.readouterr().err
    assert said[0] == 2 and "OPENAI_API_KEY=…" in said[1] and "둥근 따옴표" in said[1] and "secret" not in said[1]

    monkeypatch.setenv("OPENAI_API_KEY", "key-1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "여기에 키")         # as an example has it, and nobody uses it
    assert _preflight_config() is None


def test_a_model_is_not_switched_to_with_a_key_that_cannot_be_sent():
    s = ModelSettings(_env_file=None)
    with pytest.raises(ValueError, match="둥근 따옴표"):
        switch_model(s, "m", "custom", "http://h/v1", "\u201cabc\u201d")
    assert switch_model(s, "m", "custom", "http://h/v1", "abc").cloud_key == "abc"


def test_a_key_in_the_line_of_the_address_is_not_shown(monkeypatch, capsys):
    from koda.cli import _preflight_config
    monkeypatch.setenv("OPENAI_BASE_URL", "sk-proj-" + "a1B2" * 12)
    assert _preflight_config() == 2 and "a1B2" not in (said := capsys.readouterr().err) and "http://" in said


def test_a_value_that_is_only_a_line_end_is_not_given(monkeypatch):
    monkeypatch.setenv("LOCAL_OPENAI_BASE_URL", "\r")         # as `docker run --env-file` has it from an empty line of Windows
    monkeypatch.setenv("KODA_MAX_CALLS", " ")
    s = ModelSettings(_env_file=None)
    assert (s.local_base_url, s.koda_max_calls) == ("http://localhost:8080/v1", 1000)


def test_a_setting_whose_quote_is_not_closed_is_named_with_its_line(home, capsys):
    """Without it the conversation could go to another address than the one it is meant for."""
    from koda.cli import _preflight_config
    (home / ".koda").mkdir()
    (home / ".koda/.env").write_text('MODEL=gpt-6-luna\nPORT 8080\nOPENAI_API_KEY=k\nexport OPENAI_BASE_URL="https://gateway.example/v1\n')
    assert _preflight_config() == 2 and capsys.readouterr().err == f"설정 파일 {(home / '.koda/.env').resolve()} 의 4번째 줄을 읽을 수 없습니다. 따옴표가 닫혔는지 확인하세요.\n"


def test_wrong_settings_repeat_no_key(home):
    """str() of them can reach the model, the log of a session and the screen."""
    (home / ".koda").mkdir()
    (home / ".koda/.env").write_text("KODA_MAX_CALLS=company-gateway-7f3k\nOPENAI_BASE_URL=sk-proj-" + "a1B2" * 12)
    with pytest.raises(ValueError) as e:
        load_model_settings()
    assert "KODA_MAX_CALLS=company-gateway-7f3k (" in str(e.value) and "a1B2" not in str(e.value) and "pydantic" not in str(e.value)


def test_what_koda_cannot_open_of_its_own_is_named(home, tmp_path):
    own = home / ".koda"
    assert list(closed_to_koda(tmp_path)) == []
    store_of(tmp_path)
    (own / ".env").write_text("MODEL=x\n")
    (own / ".env").chmod(0)
    assert [e.filename for e in closed_to_koda(tmp_path)] == [str(own / ".env")]
    (own / ".env").unlink()
    (own / ".env").symlink_to(tmp_path / "dotfiles" / "env")            # which is not there
    (own / "projects").chmod(0o500)          # by the user
    assert list(closed_to_koda(tmp_path)) == []
    (own / "projects").chmod(0o700)
    own.chmod(0)
    try:
        assert [e.filename for e in closed_to_koda(tmp_path)] == [str(own)]
    finally:
        own.chmod(0o700)


def test_alias_priority_is_local_to_each_source(monkeypatch, home, tmp_path):
    from koda.config import origin
    monkeypatch.chdir(tmp_path)
    (home / ".koda").mkdir()
    (home / ".koda/.env").write_text("MODEL=gpt-home\nTHINKING_BUDGET=100\n")
    project = tmp_path / ".env"
    project.write_text("OPENAI_MODEL_NAME=claude-project\nTHINKING_BUDGET_CODER=200\n")
    assert load_model_settings().model == "gpt-home"
    trust.settle(tmp_path, True)
    settings = load_model_settings()
    assert settings.model == "claude-project" and settings.thinking_budget == 200
    assert origin("model") == origin("MODEL") == origin("OPENAI_MODEL_NAME")
    assert "OPENAI_MODEL_NAME" in origin("model") and str(project.resolve()) in origin("model")
    monkeypatch.setenv("OPENAI_MODEL_NAME", "gpt-env")
    assert load_model_settings().model == "gpt-env" and "OPENAI_MODEL_NAME" in origin("model")
    monkeypatch.setenv("MODEL", "gpt-first")
    assert load_model_settings().model == "gpt-first" and "OPENAI_MODEL_NAME" not in origin("model")
    monkeypatch.setenv("MODEL", "")
    assert load_model_settings().model == "gpt-env"


def test_source_of_validation_error_is_the_file_that_won(tmp_path, monkeypatch):
    bad = tmp_path / "given.env"
    bad.write_text("THINKING_BUDGET_CODER=invalid\nANTHROPIC_API_KEY=private-test-key\n")
    monkeypatch.setattr("koda.config._env_files", lambda env_file=None: (env_file,) if env_file else ())
    assert "private-test-key" not in repr(ModelSettings.resolve(str(bad)))
    with pytest.raises(ValueError) as e:
        load_model_settings(str(bad))
    assert str(bad.resolve()) in str(e.value) and "THINKING_BUDGET_CODER" in str(e.value)
    assert "private-test-key" not in str(e.value)


def test_unrelated_environment_names_do_not_override_resolved_settings(monkeypatch, tmp_path):
    path = tmp_path / ".env"
    path.write_text("MODEL=gpt-test\nOPENAI_API_KEY=home-placeholder\n")
    monkeypatch.setenv("BASE_URL", "https://unrelated.example")
    monkeypatch.setenv("API_KEY", "unrelated-key")
    assert load_model_settings(str(path)).in_use == ("gpt-test", "https://api.openai.com/v1", "home-placeholder")
    path.write_text("MODEL=gpt-test\n")
    assert load_model_settings(str(path)).cloud_key == ""


def test_dedicated_key_is_bound_to_the_declared_provider_address(monkeypatch):
    from pydantic import Field
    from koda.config import PROVIDER_PROFILES

    class Additional(ModelSettings):
        example_api_key: str = Field(default="", alias="EXAMPLE_API_KEY", repr=False)

    monkeypatch.setitem(PROVIDER_PROFILES, "example", dict(
        models=("example-",), base_url="https://example.test/v1", key_field="example_api_key"))
    monkeypatch.setenv("EXAMPLE_API_KEY", "new-provider-key")
    monkeypatch.setenv("MODEL", "example-one")
    settings = Additional.from_files()
    assert settings.in_use == ("example-one", "https://example.test/v1", "new-provider-key")
    assert Additional.names()[settings.key_field] == ("EXAMPLE_API_KEY",)
    assert switch_model(settings, "gpt-test").cloud_key == ""


@pytest.mark.parametrize("destination", ["http://gateway.example/v1", "https://gateway.example:8443/v1"])
def test_cloud_switch_does_not_forward_credentials_or_options_across_origins(destination):
    original = ModelSettings(model="first", base_url="https://gateway.example/v1", api_key="private-a", extra_body={"budget": 9})
    assert switch_model(original, "next", base_url="https://GATEWAY.example:443/other").cloud_key == "private-a"
    changed = switch_model(original, "next", base_url=destination)
    assert changed.cloud_key == "" and not changed.extra_body
    assert switch_model(changed, "first", base_url=original.base_url).cloud_key == "private-a"
    assert switch_model(original, "next", base_url=destination, api_key="private-b").cloud_key == "private-b"


def test_provider_gateway_key_does_not_follow_another_service_on_the_same_host():
    s = ModelSettings(model="claude-test", anthropic_api_key="private-a", anthropic_base_url="https://gw.example:444")
    assert s.cloud_key == "private-a"
    switched = switch_model(s, "other", "custom", "https://gw.example:8443/v1")
    assert switched.provider == "custom" and not switched.cloud_key
    assert switch_model(switched, "claude-test", "anthropic").cloud_key == "private-a"


@pytest.mark.parametrize("address", ["http://", "https:///v1", "https://host:abc/v1", "https://host:65536/v1"])
def test_server_needs_a_host_and_valid_port(address):
    with pytest.raises(ValidationError):
        ModelSettings(base_url=address)


@pytest.mark.parametrize(("address", "credential", "field"), [
    ("OPENAI_BASE_URL", "OPENAI_API_KEY", "api_key"),
    ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "anthropic_api_key"),
    ("LOCAL_OPENAI_BASE_URL", "LOCAL_API_KEY", "local_api_key"),
    ("VISION_BASE_URL", "VISION_API_KEY", "vision_api_key"),
    ("OPENAI_BASE_URL", "VISION_API_KEY", "vision_api_key"),
])
def test_an_address_override_cannot_move_an_inherited_key(home, tmp_path, monkeypatch, address, credential, field):
    directory = home / ".koda"
    directory.mkdir()
    (directory / ".env").write_text(f"{address}=https://gateway.example:9000/v1\n{credential}=home-key\n")
    monkeypatch.chdir(tmp_path)
    for location, key, want in [("9000/v2", "", "home-key"), ("9001/v1", "", None), ("9001/v1", "new-key", "new-key")]:
        (tmp_path / ".env").write_text(f"{address}=https://gateway.example:{location}\n{credential}={key}\n")
        trust.settle(tmp_path, True)
        s = load_model_settings()
        assert getattr(s, field) == (want or ModelSettings.model_fields[field].default)


def test_the_configured_cloud_key_comes_back_after_a_temporary_override(home):
    (home / ".koda").mkdir()
    (home / ".koda/.env").write_text("MODEL=first\nOPENAI_BASE_URL=https://a.example/v1\nOPENAI_API_KEY=first-key\n")
    first = load_model_settings()
    other = switch_model(first, "second", "custom", "https://b.example/v1", "second-key")
    assert other.cloud_key == "second-key"
    assert switch_model(other, "first", "custom", first.base_url).cloud_key == "first-key"


def test_overriding_the_trace_host_alone_does_not_move_the_trace_keys(home, tmp_path, monkeypatch):
    from koda.config import load_langfuse_settings

    (home / ".koda").mkdir()
    (home / ".koda/.env").write_text("LANGFUSE_HOST=https://a.example\nLANGFUSE_PUBLIC_KEY=pub\nLANGFUSE_SECRET_KEY=secret\n")
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("LANGFUSE_HOST=https://b.example\n")
    trust.settle(tmp_path, True)
    assert not load_langfuse_settings().enabled
