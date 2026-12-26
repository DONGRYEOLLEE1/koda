from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import time
import unicodedata
from functools import lru_cache
from io import StringIO
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# Prompt and reply together. A window of 128K, which most models have, less a margin for estimates that are too low.
DEFAULT_CONTEXT_BUDGET = 122_000

# Upper limit of one reply. A file of a few hundred lines does not fit in 4,096 tokens, and thinking counts too.
MAX_OUTPUT_TOKENS = 32_768
# What the prompt always leaves free for the reply. Reserving the whole limit would cost a quarter of a 128K window.
OUTPUT_ROOM = 8_192


def budget_scale(context_budget: int) -> float:
    """기본 예산 대비 배율. 압축 임계·도구 출력 상한 같은 파생 상한이 이 배율로 함께 커진다."""
    return max(0.25, (context_budget or DEFAULT_CONTEXT_BUDGET) / DEFAULT_CONTEXT_BUDGET)


KODA_HOME = ".koda"   # 홈의 전역 설정 폴더. 워크스페이스의 .koda 와 같은 이름을 쓴다


def koda_home() -> Path | None:
    """전역 설정 폴더 ~/.koda. 아직 없고 예전 위치(~/.config/koda)만 있으면 그쪽을 쓴다. 홈 미정의 환경이면 None."""
    try:
        home = Path.home()
    except (RuntimeError, OSError):
        return None
    new = home / KODA_HOME
    legacy = home / ".config" / "koda"
    return legacy if not new.is_dir() and legacy.is_dir() else new


def _as_on_disk(folder: Path) -> str:
    """The path in the letters the disk has it in. On a Mac ~/repo and ~/Repo are one folder, and a project must not get two memories."""
    if not hasattr(fcntl, "F_GETPATH"):
        return str(folder)
    try:
        fd = os.open(folder, os.O_RDONLY)
        try:
            return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
        finally:
            os.close(fd)
    except OSError:
        return str(folder)


@lru_cache
def _stores(home: Path) -> Path | None:
    """The folder of all stores. Only the user may look into it and into the home folder of koda around it, because they hold keys, what the user has said and copies of files that nobody else may read. None where it cannot be written."""
    place = home / "projects"
    try:
        place.mkdir(mode=0o700, parents=True, exist_ok=True)
        for folder in (home, place):
            if folder.stat().st_mode & 0o077:
                folder.chmod(0o700)
    except OSError:
        return None
    return place if os.access(place, os.W_OK) else None


def store_of(root: str | Path) -> Path:
    """Where koda keeps what belongs to this folder: sessions, stored outputs, snapshots. Not in the folder itself: `grep -r` would read the conversation back to the agent there, `git clean` would delete it, and a folder that cannot be written could not hold it. Without a home folder of one's own, as in many containers, there is no other place."""
    if (home := koda_home()) is None or (stores := _stores(home)) is None:
        return Path(root) / KODA_HOME
    root = unicodedata.normalize("NFC", _as_on_disk(Path(root).resolve()))
    name = re.sub(r"[^\w.-]+", "-", Path(root).name)[:40] or "root"
    return stores / f"{name}-{hashlib.sha256(root.encode('utf-8', 'surrogateescape')).hexdigest()[:10]}"


_MARKS, _MOST_MARKS = "folder.json", 50


def _marks(root: Path) -> dict:
    """What tells a folder under any name: the number the disk has for it, and those of some things in it. A disk gives the number of a deleted folder to a new one, but not all of them at once."""
    with os.scandir(root) as entries:
        inside = sorted((e.name, e.inode()) for e in entries)
    return {"root": str(root), "number": root.stat().st_ino, "inside": dict(inside[:_MOST_MARKS])}


def mark(root: Path) -> None:
    """Writes down in the store of a folder which folder it belongs to, for the day it is renamed. One that lies in the folder itself goes with it."""
    if (store := store_of(root)).is_relative_to(root):
        return
    try:
        path, now = store / _MARKS, json.dumps(_marks(root), ensure_ascii=False)
        if not path.is_file() or path.read_text(encoding="utf-8", errors="replace") != now:
            path.write_text(now, encoding="utf-8", errors="surrogateescape")
    except OSError:
        pass


def follow(root: Path) -> str:
    """Gives a folder that was renamed or moved the store it had under its old name, and returns that name. "" when it has one of its own or none is found."""
    own = store_of(root)
    if own.parent.name != "projects" or any((own / name).exists() for name in ("sessions", "memory.md")):
        return ""
    try:
        here = _marks(root)
        for path in own.parent.glob(f"*/{_MARKS}"):
            was = json.loads(path.read_text(encoding="utf-8", errors="replace"))
            same = sum(here["inside"].get(name) == number for name, number in was["inside"].items())
            gone = not os.path.isdir(was["root"]) or os.path.samefile(was["root"], root)          # MyApp and myapp are one folder on a Mac
            if path.parent != own and was["number"] == here["number"] and same and 2 * same >= len(was["inside"]) and gone:
                if own.is_dir():        # with a log or the like, but nothing the user has said
                    shutil.rmtree(own)
                path.parent.rename(own)
                mark(root)
                return was["root"]
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return ""


_UNUSED_S, _EVERY_S = 90 * 86400, 86400
_BULKY = "checkpoints", "artifacts"         # nearly all of what koda keeps on the disk


def clear_out(root: Path) -> None:
    """The snapshots and the stored outputs of folders in which nobody has worked for three months go, at most once a day. No /undo asks for them any more. What was said, what is remembered and what an undo has put aside stay, and so does everything of root, where work begins now."""
    if (home := koda_home()) is None or (stores := _stores(home)) is None:
        return
    said, now = stores / ".cleared", time.time()
    try:
        if said.exists() and now - said.stat().st_mtime < _EVERY_S:
            return
        said.touch()
        for store in stores.iterdir():
            if store.is_symlink() or not store.is_dir() or store == store_of(root):
                continue
            if now - max(p.stat().st_mtime for p in (store, *(store / "sessions").glob("*.json*"))) > _UNUSED_S:
                for name in _BULKY:
                    if (store / name).is_dir() and not (store / name).is_symlink():
                        (store / name).rename(store / f"{name}.old")         # in one step: a koda that begins there at this moment finds none, and not half of one
            for name in _BULKY:         # also what was left when koda ended in the middle of it
                shutil.rmtree(store / f"{name}.old", ignore_errors=True)
    except OSError:
        pass


def _env_files(env_file: str | None = None) -> tuple[str, ...]:
    """설정 파일 계층: ~/.koda/.env 를 깔고 CWD/.env 가 덮는다(뒤 파일이 우선). 명시값이 있으면 그것만 쓴다. The one of the folder counts only when the user has agreed to it (trust.py): any repository can bring one."""
    from . import trust         # it asks this module what a setting is
    if env_file:
        return (env_file,)
    files = []
    home = koda_home()
    if home and (glob := home / ".env").is_file():
        files.append(str(glob))
    if Path(".env").is_file() and trust.answer(Path.cwd()):
        files.append(".env")
    return tuple(files)


def read_env(path: str | Path, interpolate: bool = True) -> dict[str, str]:
    """{NAME: value} of a .env file, nothing when it cannot be read. The app it belongs to may have written it in any encoding."""
    from dotenv import dotenv_values

    from .textfile import NotTextError, decode
    try:
        if not Path(path).is_file():        # a link to a device has no end
            return {}
        text, _ = decode(Path(path).read_bytes())
    except (OSError, NotTextError):
        return {}
    return {name: value for name, value in dotenv_values(stream=StringIO(text), interpolate=interpolate).items() if value is not None}


# 모델명으로 유추하는 provider 프로필 — 모델만 바꿔도 base_url·파라미터 계열이 따라온다. 명시한 환경변수가 항상 우선.
# 구조화 출력: OpenAI 는 json_schema 가 reasoning 여부와 무관하게 되고 function_calling 은 reasoning 활성 시 400,
# DeepSeek 는 정반대(json_schema 거절, function_calling 만). 실측 근거는 이슈 참조.
PROVIDER_PROFILES = {
    # OpenAI Chat Completions 는 도구 + reasoning_effort≠none 을 400 으로 거절한다(실측) — Responses API 로 보낸다.
    "openai": {"base_url": "https://api.openai.com/v1", "reasoning_style": "effort", "structured_method": "json_schema",
               "use_responses_api": True},
    "deepseek": {"base_url": "https://api.deepseek.com", "reasoning_style": "effort", "structured_method": "function_calling"},
    # Not compatible with OpenAI, see claude.py. A gateway that serves Claude in OpenAI's shape is an address of the user's own.
    "anthropic": {"base_url": "https://api.anthropic.com", "reasoning_style": "effort", "structured_method": "json_schema"},
}


def infer_provider(model: str) -> str | None:
    """모델명 접두로 provider 를 유추한다. 모르는 이름이면 None(자체 호스팅 등 → base_url 명시 필요)."""
    m = (model or "").lower()
    m = m.removeprefix("ft:")
    if "/" in m or m.startswith("gpt-oss"):         # deepseek/deepseek-v4 is the name of a gateway for it, and gpt-oss runs anywhere but at OpenAI
        return None
    if m.startswith(("gpt-", "chatgpt-", "o1", "o3", "o4")):
        return "openai"
    if m.startswith("deepseek"):
        return "deepseek"
    if m.startswith("claude-"):
        return "anthropic"
    return None


def host_of(url: str) -> str:
    return urlsplit(url).hostname or ""


_HOSTS = {host_of(p["base_url"]): name for name, p in PROVIDER_PROFILES.items()}
_OPENAI, _DEEPSEEK, _ANTHROPIC = _HOSTS
_DEEPSEEK_KEY = re.compile(r"sk-[0-9a-f]{32}")


# 프로필이 채우는 파생 값. provider 가 바뀌면 비워서 새 프로필로 다시 채운다.
_PROFILE_FIELDS = {"openai_base_url": "", "reasoning_style": "", "structured_method": "", "use_responses_api": None}

# 필드 → 그 값을 줄 수 있는 환경변수 이름. 값이 파일에서 왔는지 환경변수에서 왔는지 가르는 데 쓴다.
_ALIASES = {
    "openai_model": ("MODEL", "OPENAI_MODEL_NAME"),
    "openai_base_url": ("OPENAI_BASE_URL",),
    "reasoning_style": ("REASONING_STYLE",),
    "structured_method": ("STRUCTURED_METHOD",),
    "use_responses_api": ("OPENAI_USE_RESPONSES_API",),
}


def _env_given(*names: str) -> bool:
    """이 설정 키가 프로세스 환경변수로 직접 주어졌는가. .env 파일에서만 온 값과 구분한다."""
    return any(n in os.environ for n in names)


class _Settings(BaseSettings):
    @classmethod
    def names(cls) -> dict[str, tuple[str, ...]]:
        """{field: the names under which a file can give it}. Not the name of the field itself where it has another one: the .env of an app is full of HOST, SECRET_KEY and OPENAI_MODEL."""
        out = {}
        for field, info in cls.model_fields.items():
            alias = info.validation_alias or info.alias or field
            out[field] = tuple(n.upper() for n in (alias.choices if isinstance(alias, AliasChoices) else [alias]))
        return out

    @classmethod
    def from_files(cls, env_file: str | None = None, ignore_empty: bool = True):
        """From the settings files, the later one over the earlier, and the environment over both. Read here and not by pydantic, which gives up on a file that is no UTF-8."""
        said: dict[str, str] = {}
        for path in _env_files(env_file):
            said |= {name.upper(): value for name, value in read_env(path).items() if value or not ignore_empty}        # `NAME=` sets nothing, and so does not take away what another file has set
        given, took = {name.upper() for name, value in os.environ.items() if value or not ignore_empty}, {}
        for field, names in cls.names().items():
            name = next((n for n in names if n in said), None)
            if name and given.isdisjoint(names) and (said[name] or not ignore_empty):
                took[(info := cls.model_fields[field]).alias or (names[0] if info.validation_alias else field)] = said[name]
        return cls(_env_file=None, **took)


class ModelSettings(_Settings):
    model_config = SettingsConfigDict(
        extra="ignore",
        env_ignore_empty=True,  # `NAME=` in a project's .env means "not set"
        populate_by_name=True,  # 필드명/alias 둘 다로 생성 가능(테스트 편의)
    )

    # 설정 파일 없이도 뜬다 — MODEL 과 그 provider 의 키만 환경변수로 넘기면 나머지는 프로필에서 채운다.
    # 로컬 llama.cpp 를 주로 쓰면 PRIMARY=local 로 바꾸고, 그때 API 는 폴백이 된다.
    primary: str = Field(default="openai", alias="PRIMARY")
    openai_model: str = Field(default="deepseek-v4-flash",
                              validation_alias=AliasChoices("MODEL", "OPENAI_MODEL_NAME"))
    # No key is ever printed with the settings: a crash report shows them. Requests take cloud_key, not these.
    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY", repr=False)
    deepseek_api_key: str = Field(default="", alias="DEEPSEEK_API_KEY", repr=False)
    anthropic_api_key: str = Field(default="", alias="ANTHROPIC_API_KEY", repr=False)       # of ANTHROPIC_BASE_URL where that is set, a gateway that speaks as the service does
    anthropic_base_url: str = Field(default="", alias="ANTHROPIC_BASE_URL")
    openai_base_url: str = Field(default="", alias="OPENAI_BASE_URL")  # 비면 프로필, 미유추 모델은 DeepSeek
    openai_key_host: str = ""       # whose key OPENAI_API_KEY is: of the address it was given with, else OpenAI's own
    # OpenAI Responses API 사용 여부. 비면 프로필(OpenAI 만 True). 응답 content 가 블록 리스트로 온다.
    use_responses_api: bool | None = Field(default=None, alias="OPENAI_USE_RESPONSES_API")
    local_api_key: str = Field(default="nothing", alias="LOCAL_API_KEY", repr=False)
    local_base_url: str = Field(default="http://localhost:8080/v1", alias="LOCAL_OPENAI_BASE_URL")
    local_model: str = Field(default="local", alias="LOCAL_MODEL_NAME")
    # Unset: a missing cloud key may fall back to the local server, but a local setup never sends code to a cloud model on its own.
    fallback_enabled: bool | None = Field(default=None, alias="FALLBACK_ENABLED")

    # reasoning 제어 방식 — 비면 프로필(OpenAI·DeepSeek 모두 effort). DeepSeek 는 아무것도 안 보내면 thinking 이
    # 켜진 채라 구조화 출력의 강제 tool_choice 를 400 으로 거절하므로 no_think 경로가 reasoning_effort=none 을 명시한다.
    #   effort : `reasoning_effort` (DeepSeek·vLLM·OpenAI gpt-5 계열)
    #   off    : 미전송 — reasoning 파라미터를 모르는 모델(gpt-4o 등)은 이 값이어야 400 이 안 난다
    #   qwen   : llama.cpp `chat_template_kwargs.enable_thinking` + `thinking_budget_tokens`
    reasoning_style: str = Field(default="", alias="REASONING_STYLE")
    # effort 스타일에서 reasoning 을 켤 때 쓸 등급. 끌 때는 항상 "none" 을 보낸다.
    reasoning_effort: str = Field(default="medium", alias="REASONING_EFFORT")

    # 구조화 출력 방식 (json_schema|function_calling|auto=강제력 순 탐색). 비면 프로필. llama.cpp 는 json_schema 를 지정한다.
    structured_method: str = Field(default="", alias="STRUCTURED_METHOD")

    # Separate model for image calls (parse_screen, analyze_image). Empty VISION_MODEL means the fast
    # model takes them too; empty URL and key default to the primary provider's. VISION_STRUCTURED_METHOD
    # pins the structured-output method for that model alone.
    vision_model: str = Field(default="", alias="VISION_MODEL")
    vision_base_url: str = Field(default="", alias="VISION_BASE_URL")
    vision_api_key: str = Field(default="", alias="VISION_API_KEY", repr=False)
    vision_structured_method: str = Field(default="", alias="VISION_STRUCTURED_METHOD")

    # Tokens of thinking per reply, for the explorer and for the agent itself. Sent only to servers that take such a limit.
    thinking_budget_explore: int = Field(default=512, alias="THINKING_BUDGET_EXPLORE")
    thinking_budget_coder: int = Field(default=4096, alias="THINKING_BUDGET_CODER")
    # Whether the agent thinks: on, off, or auto (on for a local model and for OpenAI, where it was measured to help).
    reasoning_coder: str = Field(default="auto", alias="REASONING_CODER")

    # Sampling of the agent. Unset: the server's own default on a local model (temperature 0 made Qwen4 repeat calls endlessly), 0 elsewhere.
    # Verdicts and titles always run at 0.
    # koda also reads the .env of the project it works on, so these carry its name: an app there may set TEMPERATURE for itself.
    koda_temperature: float | None = None
    koda_max_output_tokens: int = MAX_OUTPUT_TOKENS

    # The context window: prompt and reply together. How long a tool result may be grows and shrinks with it.
    context_budget_tokens: int = Field(default=DEFAULT_CONTEXT_BUDGET, alias="CONTEXT_BUDGET_TOKENS")

    # 자동 승인할 읽기 전용 MCP 도구 이름(쉼표 구분, opt-in). 쓰기성·SSRF 가능 MCP 는 넣지 마라 — 자동 실행되어 유출 위험이 된다.
    mcp_auto_approve: str = Field(default="", alias="KODA_MCP_AUTO_APPROVE")

    @property
    def may_fall_back(self) -> bool:
        return self.primary == "openai" if self.fallback_enabled is None else self.fallback_enabled

    @property
    def mcp_auto_approve_set(self) -> frozenset[str]:
        return frozenset(x.strip() for x in self.mcp_auto_approve.split(",") if x.strip())

    @field_validator("local_base_url", "openai_base_url", "vision_base_url", "anthropic_base_url")
    @classmethod
    def _must_be_http(cls, v: str) -> str:
        if v and not v.startswith(("http://", "https://")):  # 빈 값은 프로필에서 채운다
            raise ValueError("base_url 은 http:// 또는 https:// 로 시작해야 합니다")
        return v

    def _profile_is_stale(self, provider: str | None) -> bool:
        """파일에 남은 파생 값이 지금 모델과 어긋나는가.

        `MODEL` 은 환경변수가 `.env` 를 이기는데 `OPENAI_BASE_URL` 은 파일 값이 그대로 남아, 모델과
        엔드포인트가 어긋난 채 결합되던 문제를 가른다(#93). 넷을 모두 만족할 때만 참이다: 모델을
        환경변수로 줬고, base_url 은 파일에서만 왔고, 그 값이 **알려진 provider 프로필의 주소**이며,
        지금 모델의 프로필 주소와 다르다. 어느 프로필에도 없는 주소는 자체 호스팅이므로 존중한다.
        """
        if not _env_given(*_ALIASES["openai_model"]) or _env_given(*_ALIASES["openai_base_url"]):
            return False
        known = {p["base_url"] for p in PROVIDER_PROFILES.values()}
        current = (self.openai_base_url or "").rstrip("/")
        if current not in {k.rstrip("/") for k in known}:
            return False
        target = PROVIDER_PROFILES.get(provider or "", {}).get("base_url", "")
        return current != target.rstrip("/")

    def model_post_init(self, __context) -> None:
        """비워 둔 값을 모델명 프로필로 채운다. 명시한 값은 그대로 둔다."""
        provider = infer_provider(self.openai_model)
        prof = PROVIDER_PROFILES.get(provider or "", {})
        chosen, self.openai_key_host = bool(self.openai_key_host), self.openai_key_host or host_of(self.openai_base_url) or _OPENAI
        if not chosen and self._profile_is_stale(provider):        # an address that /model has set is meant
            # 이전 provider 의 잔재를 비워 아래 채우기가 새 프로필로 다시 채우게 한다. base_url 만
            # 갈아치우면 structured_method 는 옛 값이 남아, DeepSeek 주소에 DeepSeek 이 거절하는
            # json_schema 를 보내는 식으로 더 나쁜 조합이 된다. 환경변수로 명시한 값은 건드리지 않는다.
            for field, empty in _PROFILE_FIELDS.items():
                if not _env_given(*_ALIASES[field]):
                    setattr(self, field, empty)
            prof = PROVIDER_PROFILES.get(provider or "", {})
        if not self.openai_base_url:
            self.openai_base_url = provider == "anthropic" and self.anthropic_base_url or prof.get("base_url", PROVIDER_PROFILES["deepseek"]["base_url"])
        if not self.reasoning_style:
            self.reasoning_style = prof.get("reasoning_style", "effort")
        if not self.structured_method:
            self.structured_method = "auto" if self.primary == "local" else prof.get("structured_method", "function_calling")       # what a local server can do has nothing to do with the cloud model beside it
        if self.use_responses_api is None:
            self.use_responses_api = bool(prof.get("use_responses_api", False)) and host_of(self.openai_base_url) == _OPENAI       # the servers of others have chat completions, and few have more

    @property
    def provider_name(self) -> str:
        return infer_provider(self.openai_model) or "custom"

    @property
    def cloud(self) -> str:
        """Who is at openai_base_url: openai, deepseek, anthropic or custom."""
        host = host_of(self.openai_base_url)
        return "anthropic" if host and host == host_of(self.anthropic_base_url) else _HOSTS.get(host, "custom")

    @property
    def cloud_key(self) -> str:
        """The key for openai_base_url, "" when none of the user's was issued for it. The key of one company never goes to another."""
        host = host_of(self.openai_base_url)
        if host == _DEEPSEEK:
            own = self.openai_key_host == host or self.openai_key_host == _OPENAI and _DEEPSEEK_KEY.fullmatch(self.openai_api_key)         # as an older koda had it: without an address, and it looks like one of theirs
            return self.deepseek_api_key or (self.openai_api_key if own else "")
        if host == (host_of(self.anthropic_base_url) or _ANTHROPIC) and self.anthropic_api_key:
            return self.anthropic_api_key
        if self.openai_key_host != host:
            return ""
        return self.openai_api_key or (self.deepseek_api_key if host != _OPENAI and self.provider_name == "deepseek" else "")       # to a gateway that hands it on

    @field_validator("primary")
    @classmethod
    def _valid_primary(cls, v: str) -> str:
        if v not in ("local", "openai"):
            raise ValueError("primary 는 'local' 또는 'openai' 여야 합니다")
        return v

    @field_validator("reasoning_coder")
    @classmethod
    def _valid_reasoning_coder(cls, v: str) -> str:
        if v not in ("auto", "on", "off"):
            raise ValueError("reasoning_coder 는 'auto', 'on', 'off' 중 하나여야 합니다")
        return v

    @field_validator("reasoning_effort")
    @classmethod
    def _known_effort(cls, v: str) -> str:
        return {"off": "none"}.get(v := v.strip().lower(), v)

    @field_validator("reasoning_style")
    @classmethod
    def _valid_reasoning_style(cls, v: str) -> str:
        if v and v not in ("off", "qwen", "effort"):
            raise ValueError("reasoning_style 은 'off', 'qwen', 'effort' 중 하나여야 합니다")
        return v

    @field_validator("structured_method", "vision_structured_method")
    @classmethod
    def _valid_structured_method(cls, v: str) -> str:
        if v and v not in ("json_schema", "function_calling", "auto"):
            raise ValueError("structured_method 는 'json_schema'·'function_calling'·'auto' 중 하나여야 합니다")
        return v




def switch_model(settings: ModelSettings, model: str, provider: str = "", base_url: str = "", api_key: str = "") -> ModelSettings:
    """세션 중 모델 전환. provider 는 local|openai|deepseek|anthropic|custom 이며 비우면 모델명 접두로 유추하고, 유추가 안 되면 현재 provider 를 유지한다. .env 를 다시 읽지 않는다. A gateway of the user's own has models of every name, so a name alone never leads away from it."""
    values, known = settings.model_dump(), infer_provider(model)
    if known and settings.cloud == "custom":
        known = "custom"
    target = provider or known or ("local" if settings.primary == "local" else settings.cloud)
    if target not in ("local", "custom", *PROVIDER_PROFILES):
        raise ValueError(f"provider 는 {'·'.join(('local', *PROVIDER_PROFILES))} 중 하나여야 합니다")
    if (target == "local") != (settings.primary == "local"):
        values["structured_method"] = ""
    if target == "local":
        values.update(primary="local", local_model=model)
        if base_url:
            if host_of(base_url) != host_of(settings.local_base_url):
                values["local_api_key"] = "nothing"
            values["local_base_url"] = base_url
        if api_key:
            values["local_api_key"] = api_key
        return ModelSettings(_env_file=None, **values)  # type: ignore[call-arg]
    values.update(primary="openai", openai_model=model)
    if target != settings.cloud or base_url and host_of(base_url) != host_of(settings.openai_base_url):       # 주소가 바뀌면 reasoning·구조화 방식은 새 프로필을 따른다
        if target == "custom" and not base_url:
            raise ValueError("provider=custom 에는 base_url 이 필요합니다")
        values.update(_PROFILE_FIELDS, openai_base_url=base_url or target == "anthropic" and settings.anthropic_base_url or PROVIDER_PROFILES[target]["base_url"])
    elif base_url:
        values["openai_base_url"] = base_url
    if api_key and (own := {_DEEPSEEK: "deepseek_api_key", _ANTHROPIC: "anthropic_api_key"}.get(host_of(values["openai_base_url"]))):
        values[own] = api_key
    elif api_key:
        values.update(openai_api_key=api_key, openai_key_host=host_of(values["openai_base_url"]))
    return ModelSettings(_env_file=None, **values)  # type: ignore[call-arg]


def load_model_settings(env_file: str | None = None) -> ModelSettings:
    """CLI/런타임 진입점. env_file 미지정 시 ~/.koda/.env 와 CWD/.env 를 겹쳐 읽는다(환경변수 > CWD > 전역)."""
    return ModelSettings.from_files(env_file)


class LangfuseSettings(_Settings):
    """Langfuse 추적 설정. 키가 없으면 추적을 끈다(로컬 저장 없음)."""

    model_config = SettingsConfigDict(extra="ignore")

    host: str = Field(default="http://localhost:28900", alias="LANGFUSE_HOST")
    public_key: str = Field(default="", alias="LANGFUSE_PUBLIC_KEY")
    secret_key: str = Field(default="", alias="LANGFUSE_SECRET_KEY", repr=False)

    @field_validator("host")
    @classmethod
    def _empty_is_not_given(cls, v: str) -> str:
        return v or cls.model_fields["host"].default

    @property
    def enabled(self) -> bool:
        return bool(self.public_key and self.secret_key)


def load_langfuse_settings(env_file: str | None = None) -> LangfuseSettings:
    return LangfuseSettings.from_files(env_file, ignore_empty=False)        # an empty key in the folder switches off the tracing that is set up for all


def origin(name: str) -> str:
    """Where a setting has its value from, for the user who has to change it. "" for one nobody has given. name: of the field or of the variable."""
    names = ModelSettings.names().get(name) or (name.upper(),)
    if name := next((n for n in names for given in os.environ if given.upper() == n and os.environ[given]), ""):
        return f"환경변수 {name}"
    return next((f"{Path(path).resolve()} 의 {n}" for path in reversed(_env_files()) for n, value in read_env(path).items() if n.upper() in names and value), "")
