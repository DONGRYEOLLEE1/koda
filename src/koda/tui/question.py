"""What only the person can decide, asked in the conversation itself: a card between it and the prompt.

The prompt goes on taking whatever is typed. With nothing written in it the arrow keys choose and Enter confirms, an answer can be written too, as its number
alone, and any other words are the answer in the person's own way. The numbers are the same on every keyboard; a Korean one writes no y."""
from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import NamedTuple

from rich.cells import cell_len
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.events import Click, Key
from textual.geometry import Region, Size
from textual.message import Message
from textual.strip import Strip
from textual.timer import Timer
from textual.widgets import Static, TextArea

from ..approvals import Changed, preview
from ..textfile import visible
from ..toolnames import DELETE_TOOLS, EDIT_TOOLS, SHELL_TOOLS
from ..words import phrase
from .diff import Diff, DiffView
from .model import ApprovalRequest, UserQuestion
from .pictures import Previews
from .tool_handler import changed, edit_label, end_of

CHANGE = object()       # an answer that is none yet: the person wants to change the command first
NEWLINE_KEYS = ("alt+enter", "shift+enter", "ctrl+j")      # the last one for terminals that make a plain Enter of the others
_PATH, _LEAST_PATH = 60, 16         # cells of a path in the title. Its end names the file
DELETES = ("backspace", "ctrl+h", "delete", "ctrl+w", "alt+backspace", "ctrl+backspace", "ctrl+u", "ctrl+k", "super+backspace")
LOW = 20            # lines of a window in which not everything can stand at once
_LEAST = 3          # of what is asked that are seen, if that is possible at all
_FRAME = 4          # of the frame, and of the empty lines around the answers
_SIDES = 4          # cells beside a line: the frame, the space behind it and the free column of the scroll bar
_DRAWN_S = 0.15     # after which a new size has been drawn
A_MOMENT_S = 0.7       # What is typed this soon after a question has come up was meant for something else: nobody can have read it


class Answer(NamedTuple):
    title: str
    about: str          # what comes of it
    id: str
    value: object
    letter: str = ""    # that answers too


class Choice(Horizontal):
    """One answer: its number, its name and what comes of it. A click gives it."""

    def __init__(self, n: int, answer: Answer, width: int) -> None:
        """width: of the longest name."""
        self.answer, self._n = answer, n
        self._number, self._title = Static(classes="choice-number"), Static(answer.title, classes="choice-title", markup=False)
        self._title.styles.width = width + 3
        super().__init__(self._number, self._title, Static(Content.styled(answer.about, "$text-quiet"), classes="choice-about"), id=answer.id, classes="choice")
        self.mark(False)

    def mark(self, chosen: bool) -> None:
        self.set_class(chosen, "-chosen")
        self._number.update(Content.assemble(
            "❯ " if chosen else "  ", (f" {self._n} ", "bold $text on $warning" if chosen else "$text on $foreground 12%")))

    def on_click(self, event: Click) -> None:
        if event.chain == 1 and event.button == 1 and not self.screen.get_selected_text():          # the second click of two was for what stood here before, another button for the menu of the terminal, and a line that was drawn over the words copies them
            self.query_ancestor(Question).clicked(self.answer.value, event.time)


class _Command(TextArea):
    """The command of a call in a card, for the person who changes it. Enter runs it."""

    def __init__(self, command: str, card: Question) -> None:
        super().__init__(command, classes="command", compact=True, highlight_cursor_line=False)
        self._card = card
        self.move_cursor(self.document.end)

    async def _on_key(self, event: Key) -> None:
        if event.key not in ("enter", "escape", *NEWLINE_KEYS):
            await super()._on_key(event)
            return
        event.stop()
        event.prevent_default()
        if event.key == "enter":
            self._card.runs(self.text, event.time)
        elif event.key == "escape":
            self._card.asks_again()
        else:
            self.insert("\n")

    def render_lines(self, crop: Region) -> list[Strip]:
        """Textual can draw the window once more after the field has gone, and without its styles that would end koda."""
        return super().render_lines(crop) if self.is_attached and self._component_styles else [Strip.blank(crop.width)] * crop.height


class _Measured:
    """As high as its content, with a column that is kept free for its scroll bar. Textual measures the content with that column and draws it without, and where a
    line fits into the one and not into the other the last line would be missing."""

    def get_content_height(self, container: Size, viewport: Size, width: int) -> int:
        free = self.styles.scrollbar_size_vertical if self.styles.scrollbar_gutter == "stable" else 0
        return super().get_content_height(container, viewport, max(1, width - free))


class _Asked(_Measured, VerticalScroll):
    """What a question is about."""


class Question(_Measured, Vertical):
    """The mark stands at the answer that Enter would give now, and nowhere when Enter would do something else."""

    class Back(Message):
        """The keys can go back to the prompt."""

    can_focus = True            # for whoever has something in the prompt that shall stay there. In a window that has no prompt it is the only way
    FOCUS_ON_CLICK = False
    BINDINGS = [("up", "move(-1)", phrase("question.up")), ("down", "move(1)", phrase("question.down")), ("enter", "confirm", phrase("question.confirm")),
                ("escape", "refuse", phrase("question.refuse"))]

    def __init__(self, title: str | Callable[[int], str], body: Content, answers: list[Answer], then: Callable[[object], None], *, first: int = 0, no: int = -1, in_words: str = "",
                 request: ApprovalRequest | UserQuestion | None = None, command: str = "", about: Content | None = None, previews: Sequence[tuple[str, Path]] = (), diff: str = "") -> None:
        """title: or what makes one for so many cells.
        then: gets the value of the answer, once, None when the person has written something else.
        first: the answer that is marked at the start. no: the one that Esc gives. in_words: what comes of something else, in one line, "" when that is no answer.
        request: the agent waits for the answer. Without one the person has just asked koda for something.
        command: what the answer CHANGE lets the person change, and about: what is still to be read then. previews: (name, file) of what the answers look like.
        diff: of a file, below the body."""
        super().__init__(classes="question")
        self._title = title if callable(title) else lambda cells: title
        self.border_title = Content(self._title(_PATH))
        self.request, self._in_words = request, in_words
        self.set_class(isinstance(request, ApprovalRequest), "-approval")
        self._answers, self._then, self._no = answers, then, answers[no]
        self._first = self._was_at = first
        self._at: int | None = first            # the answer the keys have chosen, None behind a number that is none
        self._typed = ""            # on the card, and stands nowhere as a text. _was_at: where the mark stood before that
        self._sure_of, self._sure_at = "", 0.0          # the text of which was asked whether it is the answer, and when
        self._numbers = not any(answer.title[:1].isdecimal() for answer in answers)         # a number alone chooses. Not where "12" is an answer, and "1" its beginning
        width = max(cell_len(answer.title) for answer in answers)
        said, change = Static(body, classes="question-body", markup=False), DiffView(classes="question-body", markup=False)
        change.update(Diff(diff, self))
        self._body = _Asked(*[said] * bool(body), *[change] * bool(diff), can_focus=False)
        self._share = 20 if previews else 50 if diff else 35            # of the window that the body has at most, in percent. A change is what has to be read here, and not what the agent has said before
        self._choices = [Choice(n, answer, width) for n, answer in enumerate(answers, 1)]
        self._keys = Static("", classes="question-keys", markup=False)
        self._previews = [Previews(previews)] if previews else []
        self._whole, self._about, self._command = body, about, command
        self._field: _Command | None = None         # with the command, while it is changed
        self._found = ""            # what stood in it when it came into view
        self._rows = 0              # of the window
        self._more = False          # there is more of the text than can be seen
        self._timer: Timer | None = None
        self._since = time.monotonic()
        self._in_front = 0.0        # when the terminal came there, from behind another window
        self._back = 0.0            # when the prompt got the keys back, until an answer is chosen. The Enter that has done it can have been one of two, and the second is no answer
        self._written = ""          # what stands in the prompt
        self.older = False          # it was begun before the question came up, or before anybody can have read it, so it answers nothing
        self._draft = False         # before it came up
        self._prompted = False      # the prompt has the keys while a command is changed
        self._here = True           # the prompt passes its keys on. Somebody can be looking at a picture meanwhile, or at the list of sessions
        self._focused = False       # has_focus becomes true only behind the event
        self._said = ""
        self._replied = False       # with words, which are on their way. A second Enter behind them is no yes
        self._given = False
        self.on_the_card = False    # the answer was given with its own keys, and not with those of the prompt

    def compose(self) -> ComposeResult:
        yield from (self._body, *self._previews, *self._choices, self._keys)

    def on_mount(self) -> None:
        self._body.styles.max_height = max(1, self.screen.size.height * self._share // 100)          # or the first picture of the card would be that of its text alone
        self._draw()

    def fit(self, rows: int) -> None:
        """Into a window of so many."""
        self._rows = rows
        for previews in self._previews:
            previews.fit(rows)
        self._look_again()

    def on_resize(self) -> None:
        self._entitle(self._field is not None)
        self._look_again()

    def _look_again(self) -> None:
        """At once, and when all is drawn: until then Textual tells sizes of before."""
        if self._timer is not None:
            self._timer.stop()
        self._timer = self.set_timer(_DRAWN_S, self._make_room)
        self.call_after_refresh(self._make_room)

    def _make_room(self) -> None:
        """The answers go before the text, which can be turned. Where that leaves next to nothing of the text, the card does without its frame first. All of it
        is measured for the width that a line would have, and not looked up: what Textual tells is the size of before. And what the card looks like now has no
        say in it, because without its frame it has more room for each line, would find that there is room for the frame again, and so on for ever."""
        if self._rows and self.is_attached and all(choice.is_mounted for choice in self._choices):
            tight = self._rows < LOW
            if not tight:
                room, text, width = self._measured(False)
                tight = room - self._high(self._hint(False, False), width) < min(text, _LEAST)
            if tight:
                room, text, width = self._measured(True)
            most = min(room - self._high(self._hint(False, tight), width), self._rows * self._share // 100)
            if text > most:         # to say so can take another line
                most = min(most, room - self._high(self._hint(True, tight), width))
            self._more, self._body.styles.max_height = text > most, max(1, most)            # in cells, because Textual leaves out any other limit in what is docked and as high as its content
            self.set_class(tight, "-tight")
        hint = self._hint(self._more, self.has_class("-tight"))
        self._keys.update(hint)
        self._keys.display = bool(hint)
        if (at := self._marked) is not None and (choice := self._choices[at]).is_attached and choice.display:
            self.scroll_to_widget(choice, animate=False)            # where the answers alone are higher than the window

    def _measured(self, tight: bool) -> tuple[int, int, int]:
        """(the lines that are left for the text and the last line, the lines of the text, the cells of a line). tight: in a card without its frame."""
        place, seen = self.parent.size, self.screen.size
        width = max(1, place.width - (_SIDES if not tight else _SIDES - 2))
        high = lambda part, width: part.get_content_height(Size(width, seen.height), seen, width) + part.styles.margin.height
        answers = sum(high(part, width) for part in (*self._previews, *self._choices) if part.display)
        if self._field is not None:
            answers += min(self._field.wrapped_document.height, 3) if tight else min(self._field.wrapped_document.height, 8) + 1            # as the styles have it
        text = sum(high(part, width - 1) for part in self._body.children) if self._body.display else 0          # with a scroll bar of its own
        return place.height - answers - (1 if tight else _FRAME), text, width

    def _high(self, hint: str, width: int) -> int:
        return Content(hint).get_height(self._keys.styles, width) if hint else 0

    # --- what stands in the prompt ---

    def comes_up(self, written: str, here: bool) -> None:
        """It is on the screen from now on, above a prompt with these words in it. here: the prompt has the keys."""
        self._since, self._written, self._here = time.monotonic(), written, here
        self.older = self._draft = bool(written)
        self._found = self._field.text if self._field is not None else ""
        self._draw()

    @property
    def _marked(self) -> int | None:
        """The answer that Enter gives. Nothing else can be given with a key, so where nothing is marked Enter gives nothing."""
        if self._focused:
            return self._at
        if self.older or not self._here:
            return None
        return self._meant(self._written) if self._written.strip() else self._at

    def is_seen_anew(self) -> None:
        """The terminal has come to the front, and the click that has brought it there can fall on an answer."""
        self._in_front = time.monotonic()

    def gets_keys(self, here: bool, by_a_key: bool = False) -> None:
        """here: the prompt has them."""
        if by_a_key and not self._here:
            self._back = time.monotonic()
        self._here = self._prompted = here
        self._draw()

    def prompt_has(self, written: str) -> None:
        if written != self._written:        # an answer that was none has been cleared away, and what was said of it stays
            early = not self._written and self._too_soon(time.monotonic())
            self._written, self.older, self._said, self._sure_of = written, bool(written) and (self.older or early), "", ""
            self._draft = self._draft and bool(written)
            self._draw()

    def _meant(self, text: str) -> int | None:
        """The answer that a text is, alone. Its name goes before the numbers, because it can be a number itself. Where the name of another answer begins with
        the number, such as "2 people" in the first line, it can be either, and the agent hears the words."""
        text = text.strip().lower()
        if self._field is not None:         # the answers are out of sight
            return None
        named = [n for n, answer in enumerate(self._answers) if text and text in (answer.title.lower(), answer.letter)]
        if named or not (len(text) < 3 and text.isdecimal()):
            return named[0] if named else None
        n, begins = int(text) - 1, [n for n, answer in enumerate(self._answers) if re.match(rf"{text}(?!\d)", answer.title)]
        return n if 0 <= n < len(self._answers) and begins in ([], [n]) else None

    def _is_no_number(self, text: str) -> bool:
        """Of an answer, where nothing else can be meant: no agent makes anything of "59" in place of a yes or a no."""
        return text.strip().isdecimal() and isinstance(self.request, ApprovalRequest) and self._meant(text) is None

    def _is_all_numbers(self, text: str) -> bool:
        """Of answers, one behind the other: "12" is so many days, or somebody who has thought better of the 1."""
        return self._numbers and text.isdecimal() and all(self._meant(digit) is not None for digit in text)

    def on_focus(self) -> None:
        self._focused = True
        self._draw()

    def on_blur(self) -> None:
        self._focused = False
        self.typed()
        self._draw()

    def _types(self, typed: str) -> None:
        """The mark follows what was typed on the card. Of several numbers the last one counts, so another one changes the answer. But to a question of the agent "14" can be
        the answer itself, and so letters are one word everywhere: a "yes" is not y, e and s."""
        self._was_at = self._was_at if self._typed else self._at
        self._typed, self._back = typed, 0.0
        self._at = self._meant(typed[-1] if typed.isdecimal() and not isinstance(self.request, UserQuestion) else typed) if typed else self._was_at
        self._said = phrase("question.no_such_answer", typed=typed) if typed and self._at is None else ""
        self._draw()

    def picks(self, digit: str, written: str, at: float) -> bool:
        """The number of an answer, typed with nothing in the prompt, moves the mark. As a text two of them in a row would be a reply that no agent understands, and a no.
        Where the agent has asked something they are a reply that it does understand."""
        if written or not (self._numbers and digit.isdecimal()) or self._meant(digit) is None or self._too_soon(at) or self._typed and isinstance(self.request, UserQuestion):
            return False
        self._types(self._typed + digit)
        return True

    def takes_back(self, key: str) -> None:
        """What was typed on the card, with any key that deletes. The prompt does not show it, so nobody would see that it still counts."""
        if self._typed:
            self._types(self._typed[:-1] if key in ("backspace", "ctrl+h") else "")

    def typed(self) -> str:
        """That, once, for the prompt: a letter comes behind a number, as in "2 days", and so it was the beginning of a reply."""
        typed = self._typed
        if typed:
            self._typed, self._at, self._said = "", self._was_at, ""
        return typed

    def _draw(self) -> None:
        at = self._marked
        for n, choice in enumerate(self._choices):
            choice.mark(n == at)
        self._make_room()

    def _hint(self, more: bool, tight: bool) -> str:
        """What the keys do now, below the answers. more: there is more of the text than can be seen. Of what is usual only that has to be known where there is no room."""
        if self._said:
            keys = self._said
        elif self._field is not None:
            return phrase("question.change_keys") if not self._prompted else phrase("question.enter_replies") if self._written.strip() else phrase("question.enter_goes_back")
        elif self._marked is not None:
            if tight:
                return phrase("question.page") * more
            keys = phrase("question.choose_or_back") if self._focused and self.screen.query("#prompt") else phrase("question.choose_or_esc", answer=self._no.title)
        elif self._focused:
            keys = phrase("question.choose")
        elif not self._here:
            keys = phrase("question.click_or_number")
        elif self.older:
            keys = phrase("question.draft_is_no_answer")
        elif self._is_no_number(self._written):
            keys = phrase("question.no_such_answer", typed=self._written.strip())
        elif not self._written.strip() or not self._in_words:
            keys = phrase("question.choose")
        else:
            keys = f"{phrase('question.enter_replies')} · {self._in_words}"
        return " · ".join([keys, *[phrase("question.page")] * more])

    def takes(self, text: str, at: float) -> bool | None:
        """Enter in the prompt: True when its text was for the card, False when it is for the agent, None when it is for nobody and stays.
        Where letters answer, one that does not was meant to, with another keyboard on."""
        self.prompt_has(text)       # the news of its last letter can be behind this key
        if self._field is None and self._is_no_number(text):
            self._said, self._at = phrase("question.no_such_answer", typed=text.strip()), None          # a second Enter is no yes to something else
            if not self._draft:
                self._written, self.older = "", False
            self._draw()
            return None if self._draft else True
        if self.older:
            self._since = time.monotonic()      # a second Enter right behind it belongs to that text too
            if self._meant(text) is None:
                return False
            self.older, self._said = False, phrase("question.once_more")            # a "1" tells the agent nothing: it was for this card or for the one before it
            self._draw()
            return None
        if self._field is not None and not text.strip():
            self._field.focus()
        elif not text.strip():
            self._confirm(at)
        elif (n := self._meant(text)) is not None:
            if self._too_soon(at):
                return None
            self.give(self._answers[n].value)
        elif len(text.strip()) == 1 and any(answer.letter for answer in self._answers):
            self._written, self._said, self._at = "", phrase("question.no_such_answer", typed=text.strip()), None
            self._draw()
        elif not self._in_words:
            self._said = phrase("question.no_answer")
            self._draw()
            return None
        elif self._is_all_numbers(text.strip()) and (self._sure_of != text or at - self._sure_at < A_MOMENT_S):
            if self._sure_of != text:
                self._sure_of, self._sure_at, self._said = text, time.monotonic(), phrase("question.is_that_it", typed=text.strip())
                self._draw()
            return None
        else:
            self._replied = True
            return False
        return True

    def stays(self) -> None:
        """The words were no reply but a command of koda."""
        self._replied = False

    def gives_way(self) -> None:
        """Without an answer. Whoever has asked asks again, or no longer wants to know."""
        self._given = True
        self._lets_go()
        self.remove()

    # --- answers ---

    def clicked(self, value: object, at: float) -> None:
        if not self._too_soon(at) and at - self._in_front >= A_MOMENT_S:
            self.give(value)

    def _too_soon(self, at: float) -> bool:
        """Nobody can have read the card by then, so what they have pressed was for what stood here before. Not where they have just asked for it themselves.
        at: when that was, and not when it has its turn, because the screen can have been busy since."""
        return self.request is not None and at - self._since < A_MOMENT_S

    def give(self, value: object) -> None:
        self._typed = ""            # it has done its work, and does not wait for a letter any more
        if value is CHANGE:
            self._changes(True)
        elif not self._given and not (self._replied and value is not None):
            self._given, self.on_the_card = True, self._focused or self._field is not None
            self._lets_go()
            self.remove()
            self._then(value)

    # --- a command that is changed before it runs ---

    @property
    def field(self) -> TextArea | None:
        """What the person writes in, in place of the prompt."""
        return self._field

    def check_action(self, action: str, parameters: tuple) -> bool:
        """The line at the bottom of the window names no key that does something else now. Esc leads whoever has come here from the prompt back there first, where it says no."""
        return (self._field is None or action not in ("move", "confirm", "refuse")) and not (action == "refuse" and self.screen.query("#prompt"))

    def _changes(self, on: bool) -> None:
        """The command stands in a field of its own, where the answers were. What is written in the prompt has nothing to do with it."""
        body = self._about if on else self._whole
        self._body.query_one(Static).update(body or "")
        self._body.display = body is not None
        for choice in self._choices:
            choice.display = not on
        self._entitle(on)
        self._since, self._said = time.monotonic(), ""
        if on:
            self._field, self._found = _Command(self._command, self), self._command
            self.mount(self._field, before=self._keys)
            self._field.focus()
        else:
            self._lets_go()
            self._field.remove()
            self._field = None
        self.refresh_bindings()
        self._draw()
        if self._rows:
            self.fit(self._rows)

    def _entitle(self, changing: bool) -> None:
        self.border_title = Content(" · ".join(filter(None, [phrase("approval.changing"), visible(self.request.who)])) if changing else self._title(self.outer_size.width - 6))

    def _lets_go(self) -> None:
        """Textual gives the focus of what goes to the last thing in the conversation that can take it, and moves the view there."""
        if self._focused or self._field is not None and self._field.has_focus:
            self.screen.set_focus(None)

    def changes_again(self, command: str) -> None:
        """Something else was asked in between."""
        if self.is_attached and not self._given:
            self._changes(True)
            self._field.text = self._found = command
            self._field.move_cursor(self._field.document.end)

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        event.stop()
        if self._said:          # it was about the command as it stood
            self._said = ""
            self._draw()

    def asks_again(self) -> None:
        """The person has thought better of it. Nothing runs, and nothing is refused."""
        self._changes(False)
        self.post_message(self.Back())

    def runs(self, command: str, at: float) -> None:
        """As it stands now. The one the agent has written is a plain yes. Not with the second half of a double Enter, here or where the person was before: who has written something meanwhile means it."""
        if self._too_soon(at) and command == self._found:
            return
        command = command.rstrip()
        if not command:
            self._said = phrase("question.nothing_to_run")
            self._draw()
        else:
            self.give(True if command == self._command.rstrip() else Changed(command))

    def action_move(self, step: int) -> None:
        self._at = self._first if self._at is None else min(max(self._at + step, 0), len(self._answers) - 1)         # not from the first one round to the last, which allows most
        self._typed, self._said, self._back = "", "", 0.0
        self._draw()

    def action_confirm(self) -> None:
        self._confirm(time.monotonic())

    def _confirm(self, at: float) -> None:
        if (n := self._marked) is None:
            return
        if self._too_soon(at):
            self._said = phrase("question.once_more")
            self._draw()
        elif self._focused or at - self._back >= A_MOMENT_S:
            self.give(self._answers[n].value)

    def action_refuse(self) -> None:
        self.give(self._no.value)

    def turn_page(self, step: int) -> bool:
        """Through a text that is longer than its place. False when all of it is seen."""
        self._body.scroll_page_down() if step > 0 else self._body.scroll_page_up()
        return bool(self._body.max_scroll_y)

    def on_key(self, event: Key) -> None:
        """When it has the focus itself, and not the field in which a command is changed."""
        if not self._focused:
            return
        if event.key in ("pageup", "pagedown"):
            event.stop()
            self.turn_page(-1 if event.key == "pageup" else 1)
        elif event.key in DELETES:
            event.stop()
            self.takes_back(event.key)
        elif event.is_printable:
            event.stop()
            if event.character.isspace():
                return
            if self._too_soon(event.time):
                self._at, self._said = None, phrase("question.too_early")
                self._draw()
            else:
                self._types(self._typed + event.character)


def approval(request: ApprovalRequest, then: Callable[[object], None]) -> Question:
    """May this call run? True for this once, an approvals.Scope for the session, False for no."""
    diff = visible(str(request.args.get("diff") or "")) if request.tool in EDIT_TOOLS else ""
    scopes = [Answer(phrase(f"approval.goes_on.{scope.kind}"), phrase("approval.session", what=scope.label), f"approve_session_{letter}", scope, letter) for letter, scope in zip("as", request.offers)]
    lines = preview(request.tool, request.args, request.why).split("\n")
    if request.tool in EDIT_TOOLS:          # the title names the file, so that it stays in sight, and the change has its colors
        lines = lines[:bool(request.why)] if diff else [line for n, line in enumerate(lines) if n != bool(request.why)]
    styles = ["bold" if line[:2] == "$ " else "" for line in lines]
    if request.tool in SHELL_TOOLS and str(request.args.get("description") or "").split():
        styles[-1] = "$text-quiet"         # what the agent says of its command, see preview()
    command = str(request.args.get("command") or "") if request.tool in SHELL_TOOLS else ""
    change = [Answer(phrase("approval.change"), phrase("approval.change_first"), "change", CHANGE, "e")] if command and visible(command) == command else []
    above = lines[:bool(request.why)]
    path = visible(str(request.args.get("path"))) if request.tool in EDIT_TOOLS else ""

    def title(cells: int, path: str = path) -> str:
        """The file and how much of it changes are seen in any window, so a long path gives way."""
        words = lambda path: " · ".join(filter(None, [phrase("approval.title", tool=edit_label(request.tool, diff)), path and f"{path}  {changed(diff)}".rstrip(), visible(request.who)]))
        return words(path and end_of(path, max(_LEAST_PATH, min(_PATH, cells - cell_len(words("-")) + 1))))
    return Question(
        title, Content("\n").join(map(Content.styled, lines, styles)),
        [Answer(phrase("approval.yes"), phrase("approval.once" if scopes else "approval.each_time"), "approve", True, "y"),
         Answer(phrase("approval.no"), phrase("approval.not_made") if request.tool in EDIT_TOOLS else phrase("approval.not_deleted") if request.tool in DELETE_TOOLS else phrase("approval.not_run"), "deny", False, "n"), *change, *scopes],         # the no has one place on all cards, and what allows most is the last
        then, no=1, in_words=phrase("approval.words_passed_on"), request=request, command=command, about=Content("\n").join(map(Content.styled, above, styles)) if above else None, diff=diff)


def enquiry(request: UserQuestion, then: Callable[[object], None]) -> Question:
    """What the agent wants to know: the label that was chosen, False when it is passed over."""
    return Question(
        phrase("question.title"), Content.styled(request.question, "bold"),
        [*(Answer(label, about, f"option_{n}", label) for n, (label, about, _) in enumerate(request.options, 1)),
         Answer(phrase("question.skip"), phrase("question.agent_decides"), "skip", False)],
        then, in_words=phrase("question.answers_in_words"), request=request,
        previews=[(f"{n} {label}", Path(picture)) for n, (label, _, picture) in enumerate(request.options, 1) if picture])


def confirmation(title: str, body: str, yes: str, then: Callable[[object], None]) -> Question:
    """Of koda itself, before something that cannot be taken back, such as deleting a session. So Enter alone does nothing of the kind."""
    return Question(
        title, Content(visible(body)), [Answer(yes, "", "confirm_yes", True, "y"), Answer(phrase("question.cancel"), "", "confirm_no", False, "n")], then, first=1)
