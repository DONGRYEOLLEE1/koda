from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import time
import unicodedata
from abc import ABC, abstractmethod
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit
from urllib.request import getproxies

from pydantic import AliasChoices, Field, ValidationError, ValidationInfo, field_validator
from pydantic_settings import BaseSettings, InitSettingsSource, NoDecode, SettingsConfigDict

from .credentials import redact
from .envfile import read_env, unread
from .textfile import decode
from .words import phrase


# Prompt and reply together. A window of 128K, which most models have, less a margin for estimates that are too low.
DEFAULT_CONTEXT_BUDGET = 122_000

# Upper limit of one reply. A file of a few hundred lines does not fit in 4,096 tokens, and thinking counts too.
MAX_OUTPUT_TOKENS = 32_000
RETRY_S = 300       # seconds in which a lost model server is asked again. One at home may have to load its model first
MAX_TOOL_OUTPUT = 12_000        # characters of one tool result: a page of code, or both ends of a long test run


# --- koda's own folder ---

KODA_HOME = ".koda"         # in the home folder, and in a workspace where there is no other place


def koda_home() -> Path | None:
    """~/.koda, None where nobody has a home folder."""
    try:
        return Path.home() / KODA_HOME
    except (RuntimeError, OSError):
        return None


def move_old_home() -> None:
    """Before 0.2 the folder could be ~/.config/koda. This goes with 0.4."""
    with suppress(OSError):
        if (new := koda_home()) and not new.exists() and (old := new.parent / ".config" / "koda").is_dir():
            old.rename(new)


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
    root = unicodedata.normalize("NFC", str(Path(root).resolve()))
    name = re.sub(r"[^\w.-]+", "-", Path(root).name)[:40] or "root"
    return stores / f"{name}-{hashlib.sha256(root.encode('utf-8', 'surrogateescape')).hexdigest()[:10]}"


_FOLDER = "folder.json"         # in a store: the path of its folder, and the number the disk has given it


def mark(root: Path) -> None:
    """Writes down in the store of a folder which one it belongs to, for the day it is renamed."""
    if not (store := store_of(root)).is_relative_to(root):
        with suppress(OSError):
            (store / _FOLDER).write_text(json.dumps({"root": str(root), "number": root.stat().st_ino}))


def _marks(stores: Path) -> dict[str, tuple[Path, int]]:
    """{path of a folder: (its store, the number it had)}."""
    found = {}
    for path in stores.glob(f"*/{_FOLDER}"):
        with suppress(OSError, ValueError, KeyError, TypeError):
            said = json.loads(path.read_text())
            found[said["root"]] = path.parent, said["number"]
    return found


def known_as(root: Path) -> str:
    """The path under which koda may know a folder without sessions. A disk gives the number of a deleted folder to a new one, so a person has to say."""
    own, number = store_of(root), root.stat().st_ino
    if own.is_relative_to(root) or any(os.path.exists(own / name) for name in ("sessions", "memory.md")):
        return ""
    gone = lambda was: not os.path.isdir(was) or os.path.samefile(was, root)          # on a Mac MyApp and myapp are one folder
    return next((was for was, (_, its) in _marks(own.parent).items() if its == number and gone(was)), "")


def take_store(was: str, root: Path) -> None:
    """Gives a folder what koda has kept of it under its old name."""
    own = store_of(root)
    if old := _marks(own.parent).get(was):          # not store_of(was): a link to the new place can stand at the old one
        shutil.rmtree(own, ignore_errors=True)          # a log or the like, but nothing the user has said
        old[0].rename(own)
        mark(root)


def _closed(path: Path, writes: bool) -> bool:
    try:
        whose = path.stat().st_uid
    except OSError as e:
        return isinstance(e, PermissionError)           # a link can also lead to nothing
    return not os.access(path, os.R_OK) or writes and whose != os.getuid() and not os.access(path, os.W_OK | os.X_OK)           # one of the user's own that is read-only is meant to be


def closed_to_koda(root: Path) -> Iterator[OSError]:
    """What of koda's own is there and cannot be used, as after one `sudo koda`. It would go on as if there were nothing."""
    if home := koda_home():
        for path in (home, home / "projects", home / ".env", home / "memory" / "user.md", store_of(root) / "memory.md"):
            if _closed(path, writes=path.name == "projects"):
                yield PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))
                if path == home:
                    return


_UNUSED_S = 90 * 86400          # after which the bulk of a store goes
_EVERY_S = 86400
_BULKY = "checkpoints", "artifacts", "agents"           # nearly all of what koda keeps on the disk


def clear_out(root: Path) -> None:
    """Deletes the bulk of the stores nobody has used for long, at most once a day, but not that of root, where work begins now."""
    if (home := koda_home()) is None or (stores := _stores(home)) is None:
        return
    said, now = stores / ".cleared", time.time()
    with suppress(OSError):
        if said.exists() and now - said.stat().st_mtime < _EVERY_S:
            return
        said.touch()
        for store in stores.iterdir():
            if store.is_symlink() or not store.is_dir() or store == store_of(root):
                continue
            if now - max(p.stat().st_mtime for p in (store, *(store / "sessions").glob("*.json*"))) > _UNUSED_S:
                for name in _BULKY:
                    shutil.rmtree(store / name, ignore_errors=True)


# --- settings files ---

def _env_files(env_file: str | None = None) -> tuple[str, ...]:
    """~/.koda/.env, and over it the one of the folder. That one counts only when the user has agreed to it (trust.py): any repository can bring one."""
    from . import trust         # it asks this module what a setting is
    if env_file:
        return (env_file,)
    files = []
    home = koda_home()
    # Not Path.is_file(), here and elsewhere: before Python 3.14 it raises where the folder is closed.
    if home and os.path.isfile(glob := home / ".env"):
        files.append(str(glob))
    if os.path.isfile(".env") and trust.answer(Path.cwd()):
        files.append(".env")
    return tuple(files)


def keep_setting(name: str, value: str) -> None:
    """Writes a setting into the user's own .env, for every koda that starts from now on. The rest of the file stays as it is."""
    from dotenv import set_key

    if (home := koda_home()) is None:
        raise OSError(phrase("setting.no_home"))
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = (home / ".env").resolve()         # resolved, or a link into somebody's dotfiles would become a file
    set_key(path, name, value, encoding=decode(path.read_bytes())[1].encoding if path.is_file() else "utf-8")         # an editor of Windows can have written a comment in it


# --- providers ---

# What koda has to know of a provider. A setting of the same name wins over it, and a server of the user's own gets none of it.
#   models: how the names of its models begin, for a user who gives no address.
#   use_responses_api: over chat completions OpenAI refuses to let a model think beside tools.
#   structured_method: how an answer in a given form is asked for, function_calling where nothing is said.
#   effort: how hard the model is asked to think where the user has not said.
#   judge_effort: the same for a verdict, which costs less. Only where an answer in a given form can be had from a model that thinks.
#   takes_temperature: False where models refuse one.
PROVIDER_PROFILES = {
    "openai": {"base_url": "https://api.openai.com/v1", "models": ("gpt-", "chatgpt-", "o1", "o3", "o4", "ft:"), "use_responses_api": True,
               "structured_method": "json_schema", "effort": "medium", "judge_effort": "low", "takes_temperature": False},
    "deepseek": {"base_url": "https://api.deepseek.com", "models": ("deepseek-",), "key_field": "deepseek_api_key"},
    # Not compatible with OpenAI, see claude.py. A gateway that serves Claude in OpenAI's shape is an address of the user's own.
    "anthropic": {"base_url": "https://api.anthropic.com", "models": ("claude-",), "key_field": "anthropic_api_key",
                  "structured_method": "json_schema", "effort": "medium", "judge_effort": "low"},
}
# The same for whatever runs on the user's own machine. Not every such server can be made to call a tool, and a thought without a limit takes many minutes.
_LOCAL = {"structured_method": "json_schema", "thinking_budget": 4_096}


def host_of(url: str) -> str:
    """The hostname for display. Credentials use server_origin instead."""
    return urlsplit(url).hostname or ""


def server_origin(url: str) -> str:
    """The service that may receive a key. Paths may vary within an origin, credentials in a URL are not part of its name."""
    if not url:
        return ""
    try:
        address = urlsplit(url)
        host, port = address.hostname, address.port
    except ValueError:
        raise ValueError(phrase("setting.no_address")) from None
    if not host or any(c.isspace() for c in host) or address.scheme not in ("https", "http"):
        raise ValueError(phrase("setting.no_address"))
    default = 443 if address.scheme == "https" else 80
    name = f"[{host}]" if ":" in host else host
    return f"{address.scheme}://{name}" + (f":{port}" if port not in (None, default) else "")


def _same_origin(left: str, right: str) -> bool:
    if left == right:
        return True
    try:
        return server_origin(left) == server_origin(right)
    except ValueError:          # a malformed lower layer must not defeat a valid later setting
        return False


def _same_local_server(old: str, new: str) -> bool:
    """A loopback server can restart on another port. This exception applies only to an explicit local model switch."""
    if server_origin(old) == server_origin(new):
        return True
    a, b = urlsplit(old), urlsplit(new)
    return a.scheme == b.scheme and a.hostname == b.hostname and a.hostname in ("localhost", "127.0.0.1", "::1")


def provider_of(model: str) -> str:
    """Whose model this is, "" when its name does not say."""
    return next((name for name, row in PROVIDER_PROFILES.items() if model.lower().startswith(row["models"])), "")


# --- settings ---

@dataclass(frozen=True)
class _Setting:
    name: str
    value: str = field(repr=False)
    path: str | None

    def origin(self) -> str:
        if self.path is None:
            return phrase("setting.in_environment", name=self.name)
        return phrase("setting.in_file", name=self.name, path=Path(self.path).resolve())


class _Settings(BaseSettings, ABC):
    @classmethod
    def names(cls) -> dict[str, tuple[str, ...]]:
        """{field: the names under which a file can give it}. Not the name of the field itself where it has another one: the .env of an app is full of HOST, SECRET_KEY and OPENAI_MODEL."""
        out = {}
        for name, info in cls.model_fields.items():
            alias = info.validation_alias or info.alias or name
            out[name] = tuple(n.upper() for n in (alias.choices if isinstance(alias, AliasChoices) else [alias]))
        return out

    @classmethod
    def resolve(cls, env_file: str | None = None, ignore_empty: bool = True) -> dict[str, _Setting]:
        """Source priority comes before alias priority. A project using an old name can override a home setting."""
        names = cls.names()
        chosen: dict[str, _Setting] = {}
        bound: dict[str, str] = {}
        targets: dict[str, str] = {}
        for path in (*_env_files(env_file), None):
            source = os.environ if path is None else read_env(path)
            given = {key.upper(): (key, value) for key, value in source.items() if value or not ignore_empty}
            layer = {}
            for key, aliases in names.items():
                if name := next((n for n in aliases if n in given), None):
                    layer[key] = _Setting(*given[name], path)
            if not layer:
                continue
            chosen.update(layer)
            # A later file can change an address without supplying credentials for the new server.
            targets = cls._targets({key: item.value.strip() for key, item in chosen.items()})
            for key in layer.keys() & targets.keys():
                bound[key] = targets[key]
        for key, address in bound.items():
            if not _same_origin(address, targets[key]):
                del chosen[key]
        return chosen

    @classmethod
    @abstractmethod
    def _targets(cls, values: dict[str, str]) -> dict[str, str]:
        """The address associated with each key at one layer of the settings."""

    @classmethod
    def from_files(cls, env_file: str | None = None, ignore_empty: bool = True):
        chosen = cls.resolve(env_file, ignore_empty)
        return cls._from_settings(chosen)

    @classmethod
    def _from_settings(cls, chosen: dict[str, _Setting]):
        names = cls.names()
        values = {
            names[key][0] if cls.model_fields[key].validation_alias else key: item.value
            for key, item in chosen.items()
        }
        return cls._validate_values(values)

    @classmethod
    def _validate_values(cls, values: dict):
        # BaseSettings otherwise reads the process again, including unrelated variables such as API_KEY.
        return cls(_build_sources=((InitSettingsSource(cls, values),), values))


class ModelSettings(_Settings):
    # `NAME=` in the .env of a project means "not set". A wrong value can be a key in the wrong line.
    model_config = SettingsConfigDict(extra="ignore", env_ignore_empty=True, populate_by_name=True, hide_input_in_errors=True)

    # cloud or local. It alone decides where the conversation goes: koda never moves to the other side by itself.
    primary: str = Field(default="cloud", alias="PRIMARY")

    # Without an address the name of the model says whose it is.
    model: str = Field(default="deepseek-flash", validation_alias=AliasChoices("MODEL", "OPENAI_MODEL_NAME"))
    base_url: str = Field(default="", alias="OPENAI_BASE_URL")
    # No key is ever printed with the settings: a crash report shows them. Requests take cloud_key, not these.
    api_key: str = Field(default="", alias="OPENAI_API_KEY", repr=False)
    # Whose key that is, as koda has found out: of the address it was given with, else OpenAI's own.
    api_key_host: str = Field(default="", alias="KODA_API_KEY_HOST")
    deepseek_api_key: str = Field(default="", alias="DEEPSEEK_API_KEY", repr=False)
    anthropic_api_key: str = Field(default="", alias="ANTHROPIC_API_KEY", repr=False)       # of ANTHROPIC_BASE_URL where that is set, a gateway that speaks as the service does
    anthropic_base_url: str = Field(default="", alias="ANTHROPIC_BASE_URL")
    use_responses_api: bool | None = Field(default=None, alias="OPENAI_USE_RESPONSES_API")          # instead of chat completions

    local_model: str = Field(default="local", alias="LOCAL_MODEL_NAME")         # local: whatever is served
    local_base_url: str = Field(default="http://localhost:8080/v1", alias="LOCAL_OPENAI_BASE_URL")
    local_api_key: str = Field(default="nothing", alias="LOCAL_API_KEY", repr=False)

    # How hard the model is asked to think, in the server's own word for it. Unset it is as the provider's row says, else nothing is sent.
    # default sends nothing either, so the model thinks as its maker has set it. none switches thinking off.
    reasoning_effort: str = Field(default="", alias="REASONING_EFFORT")
    # Tokens after which the server ends a thought, if it can. Unset it is as the provider's row says, else there is no limit, as with 0.
    thinking_budget: int | None = Field(default=None, validation_alias=AliasChoices("THINKING_BUDGET", "THINKING_BUDGET_CODER"))
    # What a request says to switch thinking off, as for titles. Servers differ in that, so it is JSON.
    thinking_off: Annotated[dict, NoDecode] = Field(default={"reasoning_effort": "none"}, alias="THINKING_OFF")
    # Fields that go with every request to the main model as they are, as JSON: what only its server knows.
    extra_body: Annotated[dict, NoDecode] = Field(default={}, alias="EXTRA_BODY")
    # A server that says nothing for so long is taken to be gone.
    silence_s: float = Field(default=900, alias="MODEL_SILENCE_S", gt=0)

    # How a verdict and other answers in a given form are asked for: json_schema or function_calling. Unset, as the provider's row says.
    structured_method: str = Field(default="", alias="STRUCTURED_METHOD")

    # Another model for image calls than the main one. Its address defaults to that of the main one, and its key to the one koda has for that address.
    vision_model: str = Field(default="", alias="VISION_MODEL")
    vision_base_url: str = Field(default="", alias="VISION_BASE_URL")
    vision_api_key: str = Field(default="", alias="VISION_API_KEY", repr=False)
    vision_structured_method: str = Field(default="", alias="VISION_STRUCTURED_METHOD")

    # koda also reads the .env of the project it works on, so these carry its name: an app there may set TEMPERATURE for itself.
    koda_temperature: float | None = None           # unset: nothing is sent, and the server uses its own
    koda_max_output_tokens: int = MAX_OUTPUT_TOKENS
    koda_retry_s: int = RETRY_S

    # The guard of the operating system around shell commands (tools/sandbox.py).
    koda_sandbox: bool = True
    # Further folders that an approved command may write to under bubblewrap, as in PATH: ~/.gem:/opt/data
    koda_writable: str = ""
    # Seconds until a shell command goes on behind the agent as a job, unless the agent asks for more.
    koda_command_timeout: int = Field(default=60, ge=1, le=600)

    koda_theme: str = "koda-dark"        # of the screen, as /theme has set it

    # Whether a second model call judges each turn that has changed something, and sends the agent back once when something is missing.
    koda_verify: bool = True

    # Tool calls one request may make, and each of its sub-agents by itself. It stops a run that got lost.
    koda_max_calls: int = 1000

    # Sub-agents that work side by side. Unset: 4, and 1 on a local server, where two requests at once would each run at half the speed.
    koda_agents_at_once: int | None = Field(default=None, ge=1)

    # Characters of a tool result that reach the model, at most a tenth of the window in tokens. The whole stays readable with read_artifact.
    koda_max_tool_output: int = MAX_TOOL_OUTPUT

    # The context window: prompt and reply together.
    context_budget_tokens: int = Field(default=DEFAULT_CONTEXT_BUDGET, alias="CONTEXT_BUDGET_TOKENS")

    # Of the rule files of a project and of the user (AGENTS.md), together. They stand in every prompt.
    project_rules_max_chars: int = 16_000
    # What koda remembers of the user, and what it remembers of the project, may have this many characters each. All of it stands in every prompt.
    koda_memory_max_chars: int = 2_500

    # Settings of koda 0.2, see _as_before().
    reasoning_style: str = Field(default="", alias="REASONING_STYLE")
    reasoning_coder: str = Field(default="", alias="REASONING_CODER")

    # Tools of MCP servers that run without a question, by name and with commas. None that writes or that can be sent to an address: nobody would see it.
    mcp_auto_approve: str = Field(default="", alias="KODA_MCP_AUTO_APPROVE")

    @classmethod
    def _targets(cls, values: dict[str, str]) -> dict[str, str]:
        local = values.get("local_base_url") or cls.model_fields["local_base_url"].default
        provider = provider_of(values.get("model") or cls.model_fields["model"].default)
        addresses = {name: row["base_url"] for name, row in PROVIDER_PROFILES.items()}
        if gateway := values.get("anthropic_base_url"):
            addresses["anthropic"] = gateway
        cloud = values.get("base_url")
        main = local if values.get("primary") == "local" else cloud or addresses.get(provider, "")
        return {
            "api_key": cloud or addresses["openai"],
            "local_api_key": local,
            "vision_api_key": values.get("vision_base_url") or main,
            **{row["key_field"]: addresses[name] for name, row in PROVIDER_PROFILES.items() if "key_field" in row},
        }

    @classmethod
    def load(cls, env_file: str | None = None) -> ModelSettings:
        chosen = cls.resolve(env_file)
        try:
            return cls._from_settings(chosen)
        except ValidationError as e:
            raise WrongSettings(_wrong(e, chosen)) from None

    @property
    def mcp_auto_approve_set(self) -> frozenset[str]:
        return frozenset(x.strip() for x in self.mcp_auto_approve.split(",") if x.strip())

    @field_validator("*", mode="before")
    @classmethod
    def _bare(cls, v, info: ValidationInfo):
        """Without a line end of Windows or a blank that was copied along. A key with one is refused, and by nobody who says why. Where nothing else is given, nothing is."""
        if not v or not isinstance(v, str):
            return v
        return v.strip() or cls.model_fields[info.field_name].get_default(call_default_factory=True)

    @field_validator("primary")
    @classmethod
    def _valid_primary(cls, v: str) -> str:
        if (v := {"openai": "cloud"}.get(v, v)) not in ("cloud", "local"):          # its name before 0.3
            raise ValueError(phrase("setting.cloud_or_local"))
        return v

    @field_validator("base_url", "local_base_url", "vision_base_url", "anthropic_base_url")
    @classmethod
    def _must_be_http(cls, v: str) -> str:
        if v and not v.startswith(("http://", "https://")):
            raise ValueError(phrase("setting.not_http"))
        server_origin(v)
        return v

    @field_validator("base_url")
    @classmethod
    def _must_be_somewhere(cls, v: str, info: ValidationInfo) -> str:
        primary, model = info.data.get("primary"), info.data.get("model", "")
        if not v and primary == "cloud" and not provider_of(model):
            raise ValueError(phrase("setting.unknown_model", model=model))
        return v

    def model_post_init(self, __context) -> None:
        """Fills in what the user has left open: the address by the name of the model, the rest by what koda knows of the provider there."""
        self._as_before()
        if not self.api_key_host:
            self.api_key_host = server_origin(self.base_url or self.address_of("openai"))
        elif "://" not in self.api_key_host:
            # A hostname saved by an older koda denotes the default HTTPS service.
            self.api_key_host = server_origin("https://" + self.api_key_host)
        self.base_url = self.base_url or self.address_of(provider_of(self.model))
        self.structured_method = self.structured_method or self.row.get("structured_method", "function_calling")
        if self.use_responses_api is None:
            self.use_responses_api = self.row.get("use_responses_api", False)

    def _as_before(self) -> None:
        """What REASONING_STYLE and REASONING_CODER of koda 0.2 have meant, unless a newer setting says otherwise. This goes with 0.4."""
        style, given = self.reasoning_style, self.model_fields_set
        if style in ("off", "qwen"):            # neither sent an effort
            self.reasoning_effort = "default"
            if "thinking_off" not in given:
                self.thinking_off = {"chat_template_kwargs": {"enable_thinking": False}} if style == "qwen" else {}
        if style == "qwen":
            self.extra_body = {"chat_template_kwargs": {"enable_thinking": True}} | self.extra_body
        if style == "off" and "thinking_budget" not in given:
            self.thinking_budget = 0
        if self.reasoning_coder == "off":
            self.reasoning_effort = "none"
        self.reasoning_style = self.reasoning_coder = ""

    def address_of(self, provider: str) -> str:
        """Where the models of a provider are asked for, "" when koda does not know it."""
        return provider == "anthropic" and self.anthropic_base_url or PROVIDER_PROFILES.get(provider, {}).get("base_url", "")

    def who(self, url: str) -> str:
        """Who is at an address: a row of PROVIDER_PROFILES or custom."""
        hosts = {server_origin(row["base_url"]): name for name, row in PROVIDER_PROFILES.items()} | {server_origin(self.address_of("anthropic")): "anthropic"}
        return hosts.get(server_origin(url), "custom")

    @property
    def cloud(self) -> str:
        """Who is at base_url."""
        return self.who(self.base_url)

    @property
    def provider(self) -> str:
        """Who serves the model in use: local, or whoever is at base_url."""
        return "local" if self.primary == "local" else self.cloud

    @property
    def row(self) -> dict:
        """What koda knows of the provider in use."""
        return _LOCAL if self.primary == "local" else PROVIDER_PROFILES.get(self.cloud, {})

    @property
    def effort(self) -> str:
        """How hard the agent is asked to think, "" when nothing is said about it."""
        return (self.reasoning_effort or self.row.get("effort", "")).replace("default", "")

    @property
    def budget(self) -> int:
        """Tokens a thought of the agent may have, 0 for no limit."""
        return self.row.get("thinking_budget", 0) if self.thinking_budget is None else max(0, self.thinking_budget)

    @property
    def in_use(self) -> tuple[str, str, str]:
        """(model, address, key) of the side that PRIMARY names."""
        if self.primary == "local":
            return self.local_model, self.local_base_url, self.local_api_key
        return self.model, self.base_url, self.cloud_key

    @property
    def key_field(self) -> str:
        """The setting that has the key for base_url."""
        own = {server_origin(self.address_of(name)): row["key_field"] for name, row in PROVIDER_PROFILES.items() if "key_field" in row}
        return own.get(server_origin(self.base_url), "api_key")

    @property
    def cloud_key(self) -> str:
        """The key for base_url, "" when none of the user's was issued for it. The key of one company never goes to another."""
        own = "" if self.key_field == "api_key" else getattr(self, self.key_field)
        return own or (self.api_key if self.api_key_host == server_origin(self.base_url) else "")

    @field_validator("reasoning_effort")
    @classmethod
    def _known_effort(cls, v: str) -> str:
        return {"off": "none"}.get(v := v.strip().lower(), v)

    @field_validator("thinking_off", "extra_body", mode="before")
    @classmethod
    def _json(cls, v):
        try:
            return json.loads(v) if isinstance(v, str) else v
        except ValueError as e:
            raise ValueError(phrase("setting.no_json", error=e)) from None

    @field_validator("structured_method", "vision_structured_method")
    @classmethod
    def _valid_structured_method(cls, v: str) -> str:
        v = "" if v == "auto" else v            # of koda 0.2, until 0.4
        if v and v not in ("json_schema", "function_calling"):
            raise ValueError(phrase("setting.schema_or_function_calling"))
        return v


# What holds for one server alone. Another one would refuse it.
_OF_ONE_SERVER = ("structured_method", "use_responses_api", "thinking_budget", "thinking_off", "extra_body")


def switch_model(settings: ModelSettings, model: str, provider: str = "", base_url: str = "", api_key: str = "") -> ModelSettings:
    """The settings for another model. A server of the user's own has models of every name, so from there a name alone leads nowhere else."""
    here = settings.provider
    target = provider or (here if here in ("local", "custom") else provider_of(model) or here)
    if target not in ("local", "custom", *PROVIDER_PROFILES):
        raise ValueError(phrase("setting.one_of_providers", providers="·".join(("local", "custom", *PROVIDER_PROFILES))))
    values = settings.model_dump()
    if target == "local":
        address = base_url or settings.local_base_url
        key = settings.local_api_key if _same_local_server(settings.local_base_url, address) else "nothing"
        values.update(primary="local", local_model=model, local_base_url=address, local_api_key=api_key or key)
    else:
        address = base_url or (settings.base_url if target == settings.cloud else settings.address_of(target))
        if not address:
            raise ValueError(phrase("setting.custom_needs_address"))
        values.update(primary="cloud", model=model, base_url=address)
    destination = server_origin(address)
    moved = destination != server_origin(settings.in_use[1])
    if target != here or moved:
        first = type(settings).load()           # it can lead back to the server for which the files have them
        same = first.primary == values["primary"] and server_origin(first.in_use[1]) == destination
        values.update({name: getattr(first, name) if same else type(settings).model_fields[name].default for name in _OF_ONE_SERVER})
        if same and target != "local" and first.api_key_host == destination and settings.api_key_host != destination:
            values.update(api_key=first.api_key, api_key_host=destination)
        if moved and not settings.vision_base_url:
            # Images follow the main model. A separate vision key stays with its original endpoint.
            values["vision_api_key"] = first.vision_api_key if same and not first.vision_base_url else ""
    new = type(settings)._validate_values(values)
    if api_key and target != "local":
        new = new.model_copy(update={new.key_field: api_key} | ({"api_key_host": destination} if new.key_field == "api_key" else {}))
    if wrong := unsendable(new):
        raise ValueError(wrong)
    return new


class WrongSettings(ValueError):
    """Settings that koda cannot work with, in words for the person."""


def load_model_settings(env_file: str | None = None) -> ModelSettings:
    return ModelSettings.load(env_file)


def unread_settings() -> Iterator[tuple[Path, int]]:
    """(file, line) of each setting of koda's that is lost because its line cannot be read."""
    names = {name for settings in (ModelSettings, LangfuseSettings) for given in settings.names().values() for name in given}
    for path in _env_files():
        yield from ((Path(path).resolve(), line) for line, name in unread(path) if name.upper() in names)


# Settings of koda 0.2 that are gone. The list goes with 0.4.
_GONE = ("FALLBACK_ENABLED", "THINKING_BUDGET_EXPLORE", "BH_SANDBOX")


def gone_settings() -> str:
    """A line for a user who still gives one of them, "" for everybody else."""
    given = {name for path in _env_files() for name, value in read_env(path).items() if value} | {name for name, value in os.environ.items() if value}
    return " / ".join(phrase(f"setting.gone.{name}") for name in _GONE if name in given)


class LangfuseSettings(_Settings):
    """Tracing is on when all three are given. No default host: with the keys of the user's own app the conversation would go to its traces unasked."""

    model_config = SettingsConfigDict(extra="ignore")

    host: str = Field(default="", alias="LANGFUSE_HOST")
    public_key: str = Field(default="", alias="LANGFUSE_PUBLIC_KEY")
    secret_key: str = Field(default="", alias="LANGFUSE_SECRET_KEY", repr=False)

    @classmethod
    def _targets(cls, values: dict[str, str]) -> dict[str, str]:
        return dict.fromkeys(("public_key", "secret_key"), values.get("host", ""))

    @property
    def enabled(self) -> bool:
        return bool(self.host and self.public_key and self.secret_key)


def load_langfuse_settings(env_file: str | None = None) -> LangfuseSettings:
    return LangfuseSettings.from_files(env_file, ignore_empty=False)        # an empty key in the folder switches off the tracing that is set up for all


def origin(name: str) -> str:
    """Where a setting has its value from, for the user who has to change it. "" for one nobody has given. name: of the field or of the variable."""
    key = next((k for k, names in ModelSettings.names().items() if name.upper() in names), name)
    return item.origin() if (item := ModelSettings.resolve().get(key)) else ""


def unsendable(settings: ModelSettings) -> str:
    """What is wrong with the key of the model that is used: typographic quotes, or the words of an example. One that is not used may hold what it likes."""
    if settings.in_use[2].isascii():
        return ""
    return phrase("setting.wrong", name=settings.names()["local_api_key" if settings.primary == "local" else settings.key_field][0], value="…", why=phrase("setting.no_key"))


def in_the_way(e: BaseException) -> str:
    """What in the environment keeps koda from making any connection, a proxy or the certificates. "" when it is something else."""
    if isinstance(e, ImportError) and "socksio" in str(e):
        return phrase("server.no_socks")
    if isinstance(e, FileNotFoundError) and not e.filename:
        gone = next((f"{name}={path}" for name in ("SSL_CERT_FILE", "SSL_CERT_DIR") if (path := os.environ.get(name)) and not os.path.exists(path)), "")
        return phrase("server.no_certificates", setting=gone) if gone else ""
    kinds = {name: address.partition("://")[0] for name, address in getproxies().items() if "://" in address}
    odd = next((f"{name}_proxy={kind}://…" for name, kind in kinds.items() if kind not in ("http", "https", "socks5", "socks5h")), "")          # GNOME writes socks://
    return phrase("server.odd_proxy", setting=odd) if odd and isinstance(e, ValueError) else ""


def reasons(e: ValidationError) -> str:
    """Without the values, among which there can be a key, and without the address of a documentation."""
    return "; ".join(wrong["msg"].removeprefix("Value error, ") for wrong in e.errors())


def _wrong(e: ValidationError, chosen: dict[str, _Setting]) -> str:
    """Each wrong setting with the place it was read in. No key is shown."""
    lines = []
    for wrong in e.errors():
        at, why = str(wrong["loc"][0]) if wrong["loc"] else "", wrong["msg"].removeprefix("Value error, ")
        field, names = next(((field, names) for field, names in ModelSettings.names().items() if at in (field, *names)), ("", (at,)))
        shown = field and ModelSettings.model_fields[field].repr
        # Of no single one the value would be all settings, with the keys.
        lines.append(phrase("setting.wrong", name=names[0], value=redact(str(wrong["input"]))[0] if shown else "…", why=why) if at else phrase("setting.wrong_together", why=why))
        if source := chosen.get(field):
            lines.append("  " + phrase("setting.read_in", place=source.origin()))
    return "\n".join(lines)
