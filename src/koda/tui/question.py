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
from textual.geometry import Region
from textual.message import Message
from textual.strip import Strip
from textual.widgets import Static, TextArea

from ..approvals import Changed, preview
from ..textfile import visible
from ..toolnames import EDIT_TOOLS, SHELL_TOOLS
from ..words import phrase
from .model import ApprovalRequest, UserQuestion
from .pictures import Previews
from .tool_handler import label_of

_MUTED = "$foreground 60%"      # Textual draws $text-muted at full strength inside of a text
CHANGE = object()       # an answer that is none yet: the person wants to change the command first
NEWLINE_KEYS = ("alt+enter", "shift+enter", "ctrl+j")      # the last one for terminals that make a plain Enter of the others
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
        super().__init__(self._number, self._title, Static(Content.styled(answer.about, _MUTED), classes="choice-about"), id=answer.id, classes="choice")
        self.mark(False)

    def mark(self, chosen: bool) -> None:
        self.set_class(chosen, "-chosen")
        self._number.update(Content.assemble(
            "❯ " if chosen else "  ", (f" {self._n} ", "bold $text on $warning" if chosen else "$foreground 80% on $foreground 12%")))

    def on_click(self, event: Click) -> None:
        if event.chain == 1 and event.button == 1:          # the second click of two was for what stood here before, and another button for the menu of the terminal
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


class Question(Vertical):
    """The mark stands at the answer that Enter would give now, and nowhere when Enter would do something else."""

    class Back(Message):
        """The keys can go back to the prompt."""

    can_focus = False       # but in a window that has no prompt
    BINDINGS = [("up", "move(-1)", phrase("question.up")), ("down", "move(1)", phrase("question.down")), ("enter", "confirm", phrase("question.confirm")),
                ("escape", "refuse", phrase("question.refuse"))]

    def __init__(self, title: str, body: Content, answers: list[Answer], then: Callable[[object], None], *, first: int = 0, in_words: str = "",
                 request: ApprovalRequest | UserQuestion | None = None, command: str = "", about: Content | None = None, previews: Sequence[tuple[str, Path]] = ()) -> None:
        """answers: the last one is the no, which Esc gives as well. then: gets the value of the answer, once, None when the person has written something else.
        first: the answer that is marked at the start. in_words: what comes of something else, in one line, "" when that is no answer.
        request: the agent waits for the answer. Without one the person has just asked koda for something.
        command: what the answer CHANGE lets the person change, and about: what is still to be read then. previews: (name, file) of what the answers look like."""
        super().__init__(classes="question")
        self.border_title = Content(title)
        self.request, self._in_words = request, in_words
        self.set_class(isinstance(request, ApprovalRequest), "-approval")
        self._answers, self._then, self._at = answers, then, first
        width = max(cell_len(answer.title) for answer in answers)
        self._body = VerticalScroll(Static(body, classes="question-body", markup=False), can_focus=False)
        self._choices = [Choice(n, answer, width) for n, answer in enumerate(answers, 1)]
        self._keys = Static("", classes="question-keys", markup=False)
        self._previews = [Previews(previews)] if previews else []
        self._title, self._whole, self._about, self._command = Content(title), body, about, command
        self._field: _Command | None = None         # with the command, while it is changed
        self._found = ""            # what stood in it when it came into view
        self._rows = 0              # of the window
        self._since = time.monotonic()
        self._written = ""          # what stands in the prompt
        self.older = False          # it was begun before the question came up, so it answers nothing
        self._prompted = False      # the prompt has the keys while a command is changed
        self._here = True           # the keys come here. Somebody can be looking at a picture meanwhile, or at the list of sessions
        self._said = ""
        self._replied = False       # with words, which are on their way. A second Enter behind them is no yes
        self._given = False

    def compose(self) -> ComposeResult:
        yield from (self._body, *self._previews, *self._choices, self._keys)

    def on_mount(self) -> None:
        self._draw()

    def fit(self, rows: int) -> None:
        """Into a window of so many. In cells, because Textual leaves out any other limit in what is docked and as high as its content."""
        self._rows = rows
        self._body.styles.max_height = max(1, rows * (20 if self._previews else 35) // 100)
        for previews in self._previews:
            previews.fit(rows)
        self.call_after_refresh(self.call_after_refresh, self._make_room)       # after the first drawing the text still scrolls as far as in the window before

    def _make_room(self) -> None:
        """The answers go before the text, which can be turned."""
        if self.max_scroll_y and self._body.size.height > 1:
            self._body.styles.max_height = max(1, self._body.size.height - self.max_scroll_y)
        self.call_after_refresh(self._draw)         # whether there is more of the text than can be seen

    # --- what stands in the prompt ---

    def comes_up(self, written: str, here: bool) -> None:
        """It is on the screen from now on, above a prompt with these words in it. here: the prompt has the keys."""
        self._since, self.older, self._written, self._here = time.monotonic(), bool(written), written, here
        self._found = self._field.text if self._field is not None else ""
        self._draw()

    def gets_keys(self, here: bool) -> None:
        """here: the prompt has them."""
        self._here = self._prompted = here
        self._draw()

    def prompt_has(self, written: str) -> None:
        if written != self._written:        # an answer that was none has been cleared away, and what was said of it stays
            early = self.request is not None and not self._written and self._too_soon(time.monotonic())
            self._written, self.older, self._said = written, bool(written) and (self.older or early), ""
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

    def _draw(self) -> None:
        if self._field is not None:
            elsewhere = phrase("question.enter_replies") if self._written.strip() else phrase("question.enter_goes_back")
            self._keys.update(self._said or (phrase("question.change_keys") if not self._prompted else elsewhere))
            self.add_class("-says")
            return
        at = None if self.older or not self._here else self._meant(self._written) if self._written.strip() else self._at
        for n, choice in enumerate(self._choices):
            choice.mark(n == at)
            if n == at and choice.is_attached:
                self.scroll_to_widget(choice, animate=False)        # where the answers alone are higher than the window
        more = f" · {phrase('question.page')}" if self._body.max_scroll_y else ""
        if self._said:
            keys = self._said
        elif not self._here:
            keys = phrase("question.click_or_number")
        elif self.older:
            keys = phrase("question.draft_is_no_answer")
        elif at is None:
            keys = f"{phrase('question.enter_replies')} · {self._in_words}" if self._in_words else phrase("question.choose")
        else:
            keys = phrase("question.choose_or_esc", answer=self._answers[-1].title)
        self._keys.update(keys + more)
        self.set_class(at is None or bool(self._said), "-says")         # also where there is no room for what is usual

    def takes(self, text: str, at: float) -> bool | None:
        """Enter in the prompt: True when its text was for the card, False when it is for the agent, None when it is for nobody and stays.
        Where letters answer, one that does not was meant to, with another keyboard on."""
        self.prompt_has(text)       # the news of its last letter can be behind this key
        if self.older:
            self._since = time.monotonic()      # a second Enter right behind it belongs to that text too
            return False
        if self._field is not None and not text.strip():
            self._field.focus()
        elif not text.strip():
            self._confirm(at)
        elif (n := self._meant(text)) is not None:
            self.give(self._answers[n].value)
        elif len(text.strip()) == 1 and any(answer.letter for answer in self._answers):
            self._written, self._said = "", phrase("question.no_such_answer", typed=text.strip())
            self._draw()
        elif not self._in_words:
            self._said = phrase("question.no_answer")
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
        if self.request is None or not self._too_soon(at):
            self.give(value)

    def _too_soon(self, at: float) -> bool:
        """Nobody can have read the card by then, so what they have pressed was for what stood here before. at: when that was, and not when it has its turn, because the screen can have been busy since."""
        return at - self._since < A_MOMENT_S

    def give(self, value: object) -> None:
        if value is CHANGE:
            self._changes(True)
        elif not self._given and not (self._replied and value is not None):
            self._given = True
            self._lets_go()
            self.remove()
            self._then(value)

    # --- a command that is changed before it runs ---

    @property
    def field(self) -> TextArea | None:
        """What the person writes in, in place of the prompt."""
        return self._field

    def check_action(self, action: str, parameters: tuple) -> bool:
        """The line at the bottom of the window names no key that does something else now."""
        return self._field is None or action not in ("move", "confirm", "refuse")

    def _changes(self, on: bool) -> None:
        """The command stands in a field of its own, where the answers were. What is written in the prompt has nothing to do with it."""
        body = self._about if on else self._whole
        self._body.query_one(Static).update(body or "")
        self._body.display = body is not None
        for choice in self._choices:
            choice.display = not on
        self.border_title = Content(" · ".join(filter(None, [phrase("approval.changing"), visible(self.request.who)]))) if on else self._title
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

    def _lets_go(self) -> None:
        """Textual gives the focus of what goes to the last thing in the conversation that can take it, and moves the view there."""
        if self._field is not None and self._field.has_focus:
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
        self._at, self._said = (self._at + step) % len(self._answers), ""
        self._draw()

    def action_confirm(self) -> None:
        self._confirm(time.monotonic())

    def _confirm(self, at: float) -> None:
        if self.request is None or not self._too_soon(at):
            self.give(self._answers[self._at].value)

    def action_refuse(self) -> None:
        self.give(self._answers[-1].value)

    def turn_page(self, step: int) -> bool:
        """Through a text that is longer than its place. False when all of it is seen."""
        self._body.scroll_page_down() if step > 0 else self._body.scroll_page_up()
        return bool(self._body.max_scroll_y)

    def means(self, letter: str) -> bool:
        """Whether it chooses an answer."""
        return self._meant(letter) is not None

    def on_key(self, event: Key) -> None:
        """When it has the focus itself."""
        if event.is_printable and (n := self._meant(event.character)) is not None:
            event.stop()
            self._at = n
            self._draw()


def approval(request: ApprovalRequest, then: Callable[[object], None]) -> Question:
    """May this call run? True for this once, an approvals.Scope for the session, False for no."""
    scopes = [Answer(phrase("approval.session"), scope.label, f"approve_session_{letter}", scope, letter) for letter, scope in zip("as", request.offers)]
    colors = {"+ ": "$text-success", "- ": "$text-error"} if request.tool in EDIT_TOOLS else {"$ ": "bold"}
    lines = preview(request.tool, request.args, request.why).split("\n")
    styles = [colors.get(line[:2], "") for line in lines]
    if request.tool in SHELL_TOOLS and str(request.args.get("description") or "").split():
        styles[-1] = _MUTED         # what the agent says of its command, see preview()
    command = str(request.args.get("command") or "") if request.tool in SHELL_TOOLS else ""
    change = [Answer(phrase("approval.change"), phrase("approval.change_first"), "change", CHANGE, "e")] if command and visible(command) == command else []
    above = lines[:bool(request.why)]
    return Question(
        " · ".join(filter(None, [phrase("approval.title", tool=label_of(request.tool)), visible(request.who)])), Content("\n").join(map(Content.styled, lines, styles)),
        [Answer(phrase("approval.yes"), phrase("approval.once" if scopes else "approval.each_time"), "approve", True, "y"), *scopes, *change,
         Answer(phrase("approval.no"), phrase("approval.not_run"), "deny", False, "n")],
        then, in_words=phrase("approval.words_passed_on"), request=request, command=command, about=Content("\n").join(map(Content.styled, above, styles)) if above else None)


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
        title, Content(body), [Answer(yes, "", "confirm_yes", True, "y"), Answer(phrase("question.cancel"), "", "confirm_no", False, "n")], then, first=1)
