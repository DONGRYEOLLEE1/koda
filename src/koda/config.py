from __future__ import annotations

import fcntl
import hashlib
import os
import re
import unicodedata
from functools import lru_cache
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
    """The folder of all stores. Only the user may look into it, because it holds copies of files that nobody else may read. None where it cannot be written."""
    place = home / "projects"
    try:
        place.mkdir(mode=0o700, parents=True, exist_ok=True)
        if place.stat().st_mode & 0o077:
            place.chmod(0o700)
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


def _env_files(env_file: str | None = None) -> tuple[str, ...]:
    """설정 파일 계층: ~/.koda/.env 를 깔고 CWD/.env 가 덮는다(뒤 파일이 우선). 명시값이 있으면 그것만 쓴다."""
    if env_file:
        return (env_file,)
    files = []
    home = koda_home()
    if home and (glob := home / ".env").is_file():
        files.append(str(glob))
    if Path(".env").is_file():
        files.append(".env")
    return tuple(files)


# 모델명으로 유추하는 provider 프로필 — 모델만 바꿔도 base_url·파라미터 계열이 따라온다. 명시한 환경변수가 항상 우선.
# 구조화 출력: OpenAI 는 json_schema 가 reasoning 여부와 무관하게 되고 function_calling 은 reasoning 활성 시 400,
# DeepSeek 는 정반대(json_schema 거절, function_calling 만). 실측 근거는 이슈 참조.
PROVIDER_PROFILES = {
    # OpenAI Chat Completions 는 도구 + reasoning_effort≠none 을 400 으로 거절한다(실측) — Responses API 로 보낸다.
    "openai": {"base_url": "https://api.openai.com/v1", "reasoning_style": "effort", "structured_method": "json_schema",
               "use_responses_api": True},
    "deepseek": {"base_url": "https://api.deepseek.com", "reasoning_style": "effort", "structured_method": "function_calling"},
}


def infer_provider(model: str) -> str | None:
    """모델명 접두로 provider 를 유추한다. 모르는 이름이면 None(자체 호스팅 등 → base_url 명시 필요)."""
    m = (model or "").lower()
    if m.startswith(("gpt-", "chatgpt-", "o1", "o3", "o4")):
        return "openai"
    if m.startswith("deepseek"):
        return "deepseek"
    return None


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


class ModelSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        env_ignore_empty=True,  # `NAME=` in a project's .env means "not set"
        populate_by_name=True,  # 필드명/alias 둘 다로 생성 가능(테스트 편의)
    )

    # 설정 파일 없이도 뜬다 — MODEL 과 그 provider 의 키만 환경변수로 넘기면 나머지는 프로필에서 채운다.
    # 로컬 llama.cpp 를 주로 쓰면 PRIMARY=local 로 바꾸고, 그때 API 는 폴백이 된다.
    primary: str = Field(default="openai", alias="PRIMARY")
    openai_model: str = Field(default="deepseek-v4-flash",
                              validation_alias=AliasChoices("MODEL", "OPENAI_MODEL_NAME"))
    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")
    deepseek_api_key: str = Field(default="", alias="DEEPSEEK_API_KEY")
    openai_base_url: str = Field(default="", alias="OPENAI_BASE_URL")  # 비면 프로필, 미유추 모델은 DeepSeek
    # OpenAI Responses API 사용 여부. 비면 프로필(OpenAI 만 True). 응답 content 가 블록 리스트로 온다.
    use_responses_api: bool | None = Field(default=None, alias="OPENAI_USE_RESPONSES_API")
    local_api_key: str = Field(default="nothing", alias="LOCAL_API_KEY")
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
    vision_api_key: str = Field(default="", alias="VISION_API_KEY")
    vision_structured_method: str = Field(default="", alias="VISION_STRUCTURED_METHOD")

    # Tokens of thinking per reply, for the explorer and for the agent itself. Sent only to servers that take such a limit.
    thinking_budget_explore: int = Field(default=512, alias="THINKING_BUDGET_EXPLORE")
    thinking_budget_coder: int = Field(default=4096, alias="THINKING_BUDGET_CODER")
    # Whether the agent thinks: on, off, or auto (on for a local model, where it was measured to help).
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

    @field_validator("local_base_url", "openai_base_url", "vision_base_url")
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
        if self._profile_is_stale(provider):
            # 이전 provider 의 잔재를 비워 아래 채우기가 새 프로필로 다시 채우게 한다. base_url 만
            # 갈아치우면 structured_method 는 옛 값이 남아, DeepSeek 주소에 DeepSeek 이 거절하는
            # json_schema 를 보내는 식으로 더 나쁜 조합이 된다. 환경변수로 명시한 값은 건드리지 않는다.
            for field, empty in _PROFILE_FIELDS.items():
                if not _env_given(*_ALIASES[field]):
                    setattr(self, field, empty)
            prof = PROVIDER_PROFILES.get(provider or "", {})
        if not self.openai_base_url:
            self.openai_base_url = prof.get("base_url", PROVIDER_PROFILES["deepseek"]["base_url"])
        if not self.reasoning_style:
            self.reasoning_style = prof.get("reasoning_style", "effort")
        if not self.structured_method:
            self.structured_method = prof.get("structured_method", "function_calling")
        if self.use_responses_api is None:
            self.use_responses_api = bool(prof.get("use_responses_api", False))
        own_host = urlsplit(self.openai_base_url).hostname == urlsplit(PROVIDER_PROFILES["deepseek"]["base_url"]).hostname
        if provider == "deepseek" and self.deepseek_api_key and (own_host or not self.openai_api_key):     # a gateway with a key of its own must not get this one
            self.openai_api_key = self.deepseek_api_key

    @property
    def provider_name(self) -> str:
        return infer_provider(self.openai_model) or "custom"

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
    """세션 중 모델 전환. provider 는 local|openai|deepseek 이며 비우면 모델명 접두로 유추하고, 유추가 안 되면 현재 provider 를 유지한다. .env 를 다시 읽지 않는다."""
    values = settings.model_dump()
    current = "local" if settings.primary == "local" else (settings.provider_name if settings.provider_name in ("openai", "deepseek") else "custom")
    target = provider or infer_provider(model) or current
    if target not in ("local", "openai", "deepseek", "custom"):
        raise ValueError("provider 는 local·openai·deepseek 중 하나여야 합니다")
    if target == "local":
        values.update(primary="local", local_model=model)
        if base_url:
            values["local_base_url"] = base_url
        if api_key:
            values["local_api_key"] = api_key
    else:
        values.update(primary="openai", openai_model=model)
        if target != current:                       # provider 가 바뀌면 base_url·reasoning·구조화 방식은 새 프로필을 따른다
            values.update(_PROFILE_FIELDS)
            if not api_key and values["openai_api_key"] == values["deepseek_api_key"]:
                values["openai_api_key"] = ""       # DeepSeek 키가 겸용으로 복사돼 있던 것. 다른 provider 엔 못 쓴다
        if base_url:
            values["openai_base_url"] = base_url
        if api_key:
            values["deepseek_api_key" if target == "deepseek" else "openai_api_key"] = api_key
            if target == "deepseek":
                values["openai_api_key"] = api_key
    return ModelSettings(_env_file=None, **values)  # type: ignore[call-arg]


def load_model_settings(env_file: str | None = None) -> ModelSettings:
    """CLI/런타임 진입점. env_file 미지정 시 ~/.koda/.env 와 CWD/.env 를 겹쳐 읽는다(환경변수 > CWD > 전역)."""
    files = _env_files(env_file)
    if files:
        return ModelSettings(_env_file=files)  # type: ignore[call-arg]
    return ModelSettings()


class LangfuseSettings(BaseSettings):
    """Langfuse 추적 설정. 키가 없으면 추적을 끈다(로컬 저장 없음)."""

    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", populate_by_name=True,
    )

    host: str = Field(default="http://localhost:28900", alias="LANGFUSE_HOST")
    public_key: str = Field(default="", alias="LANGFUSE_PUBLIC_KEY")
    secret_key: str = Field(default="", alias="LANGFUSE_SECRET_KEY")

    @property
    def enabled(self) -> bool:
        return bool(self.public_key and self.secret_key)


def load_langfuse_settings(env_file: str | None = None) -> LangfuseSettings:
    files = _env_files(env_file)
    if files:
        return LangfuseSettings(_env_file=files)  # type: ignore[call-arg]
    return LangfuseSettings()
