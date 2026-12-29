"""How the screen says what the agent tells it while it works.

An event is `kind` or `kind:which`, made of ids, names and numbers. Its words are there to be read and to be translated, and nothing koda does may hang on them."""
from __future__ import annotations

from .words import known, phrase


def says(event: str) -> str:
    if known(f"event.{event}"):
        return phrase(f"event.{event}")
    kind, _, which = event.partition(":")
    if kind == "todo":          # todo:<done>/<all>:<what is worked on>
        done, _, now = which.partition(":")
        return phrase("event.todo_now", done=done, now=now) if now else phrase("event.todo", done=done)
    if kind == "agent":         # agent:<key>:<state>:<calls>:<seconds>:<title>, see notes.agent_key
        _, state, calls, seconds, title = which.split(":", 4)
        return phrase(f"event.agent.{state}", title=title, calls=calls, seconds=seconds)
    return phrase(f"event.of.{kind}", which=which) if known(f"event.of.{kind}") else which
