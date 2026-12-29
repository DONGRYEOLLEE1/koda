"""What only the person can decide, asked in the conversation itself: a card between it and the prompt.

The prompt goes on taking whatever is typed. With nothing written in it the arrow keys choose and Enter confirms, an answer can be written too, as its number
alone, and any other words are the answer in the person's own way. The numbers are the same on every keyboard; a Korean one writes no y."""
from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import NamedTuple

from rich.cells import cell_len
from textual.app import ComposeResult
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.content import Content
from textual.events import Click, Key
from textual.widgets import Static

from ..approvals import preview
from ..toolnames import EDIT_TOOLS
from .model import ApprovalRequest, UserQuestion
from .tool_handler import label_of

_MUTED = "$foreground 60%"      # Textual draws $text-muted at full strength inside of a text
_A_MOMENT_S = 0.7       # What is typed this soon after a question has come up was meant for something else: nobody can have read it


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
        if event.chain == 1:        # the second click of two was for what stood here before
            self.query_ancestor(Question).clicked(self.answer.value)


class Question(Vertical):
    """The mark stands at the answer that Enter would give now, and nowhere when Enter would do something else."""

    can_focus = False       # but in a window that has no prompt
    BINDINGS = [("up", "move(-1)", "위"), ("down", "move(1)", "아래"), ("enter", "confirm", "확인"), ("escape", "refuse", "거부")]

    def __init__(self, title: str, body: Content, answers: list[Answer], then: Callable[[object], None], *, first: int = 0, in_words: str = "",
                 request: ApprovalRequest | UserQuestion | None = None) -> None:
        """answers: the last one is the no, which Esc gives as well. then: gets the value of the answer, once, None when the person has written something else.
        first: the answer that is marked at the start. in_words: what comes of something else, in one line, "" when that is no answer.
        request: the agent waits for the answer. Without one the person has just asked koda for something."""
        super().__init__(classes="question")
        self.border_title = Content(title)
        self.request, self._in_words = request, in_words
        self.set_class(isinstance(request, ApprovalRequest), "-approval")
        self._answers, self._then, self._at = answers, then, first
        width = max(cell_len(answer.title) for answer in answers)
        self._body = VerticalScroll(Static(body, classes="question-body", markup=False), can_focus=False)
        self._choices = [Choice(n, answer, width) for n, answer in enumerate(answers, 1)]
        self._keys = Static("", classes="question-keys", markup=False)
        self._since = time.monotonic()
        self._written = ""          # what stands in the prompt
        self.older = False          # it was begun before the question came up, so it answers nothing
        self._here = True           # the keys come here. Somebody can be looking at a picture meanwhile, or at the list of sessions
        self._said = ""
        self._replied = False       # with words, which are on their way. A second Enter behind them is no yes
        self._given = False

    def compose(self) -> ComposeResult:
        yield from (self._body, *self._choices, self._keys)

    def on_mount(self) -> None:
        self._draw()

    def fit(self, rows: int) -> None:
        """Into a window of so many. In cells, because Textual leaves out any other limit in what is docked and as high as its content."""
        self._body.styles.max_height = max(1, rows * 35 // 100)
        self.call_after_refresh(self._draw)         # whether there is more of the text than can be seen

    # --- what stands in the prompt ---

    def comes_up(self, written: str, here: bool) -> None:
        """It is on the screen from now on, above a prompt with these words in it. here: the prompt has the keys."""
        self._since, self.older, self._written, self._here = time.monotonic(), bool(written), written, here
        self._draw()

    def gets_keys(self, here: bool) -> None:
        self._here = here
        self._draw()

    def prompt_has(self, written: str) -> None:
        if written != self._written:        # an answer that was none has been cleared away, and what was said of it stays
            early = self.request is not None and not self._written and time.monotonic() - self._since < _A_MOMENT_S
            self._written, self.older, self._said = written, bool(written) and (self.older or early), ""
            self._draw()

    def _meant(self, text: str) -> int | None:
        """The answer that a text is, alone. Its name goes before the numbers, because it can be a number itself. Where the name of another answer begins with
        the number, such as "2 people" in the first line, it can be either, and the agent hears the words."""
        text = text.strip().lower()
        named = [n for n, answer in enumerate(self._answers) if text and text in (answer.title.lower(), answer.letter)]
        if named or not (len(text) < 3 and text.isdecimal()):
            return named[0] if named else None
        n, begins = int(text) - 1, [n for n, answer in enumerate(self._answers) if re.match(rf"{text}(?!\d)", answer.title)]
        return n if 0 <= n < len(self._answers) and begins in ([], [n]) else None

    def _draw(self) -> None:
        at = None if self.older or not self._here else self._meant(self._written) if self._written.strip() else self._at
        for n, choice in enumerate(self._choices):
            choice.mark(n == at)
            if n == at and choice.is_attached:
                self.scroll_to_widget(choice, animate=False)        # where the answers alone are higher than the window
        more = " · PgUp·PgDn 내용 넘겨 보기" if self._body.max_scroll_y else ""
        if self._said:
            keys = self._said
        elif not self._here:
            keys = "답하려면 번호를 치거나 마우스로 누르세요"
        elif self.older:
            keys = "쓰던 글은 이 질문의 답이 되지 않습니다. 답하려면 글을 지우거나 마우스로 누르세요"
        elif at is None:
            keys = f"Enter 로 답장 · {self._in_words}" if self._in_words else "번호를 적거나 ↑↓ 로 고르고 Enter"
        else:
            keys = f"↑↓ 나 번호로 고르고 Enter · Esc {self._answers[-1].title}"
        self._keys.update(keys + more)
        self.set_class(at is None or bool(self._said), "-says")         # also where there is no room for what is usual

    def takes(self, text: str) -> bool | None:
        """Enter in the prompt: True when its text was for the card, False when it is for the agent, None when it is for nobody and stays.
        Where letters answer, one that does not was meant to, with another keyboard on."""
        self.prompt_has(text)       # the news of its last letter can be behind this key
        if self.older:
            self._since = time.monotonic()      # a second Enter right behind it belongs to that text too
            return False
        if not text.strip():
            self.action_confirm()
        elif (n := self._meant(text)) is not None:
            self.give(self._answers[n].value)
        elif len(text.strip()) == 1 and any(answer.letter for answer in self._answers):
            self._written, self._said = "", f"'{text.strip()}' 은(는) 답이 아닙니다. 번호를 적거나 ↑↓ 로 고르고 Enter"
            self._draw()
        elif not self._in_words:
            self._said = "답이 아닙니다. 번호를 적거나 ↑↓ 로 고르고 Enter"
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
        self.remove()

    # --- answers ---

    def clicked(self, value: object) -> None:
        if self.request is None or time.monotonic() - self._since >= _A_MOMENT_S:       # else the button was on its way down to what stood here before
            self.give(value)

    def give(self, value: object) -> None:
        if not self._given and not (self._replied and value is not None):
            self._given = True
            self.remove()
            self._then(value)

    def action_move(self, step: int) -> None:
        self._at, self._said = (self._at + step) % len(self._answers), ""
        self._draw()

    def action_confirm(self) -> None:
        if self.request is None or time.monotonic() - self._since >= _A_MOMENT_S:
            self.give(self._answers[self._at].value)

    def action_refuse(self) -> None:
        self.give(self._answers[-1].value)

    def turn_page(self, step: int) -> bool:
        """Through a text that is longer than its place. False when all of it is seen."""
        self._body.scroll_page_down() if step > 0 else self._body.scroll_page_up()
        return bool(self._body.max_scroll_y)

    def on_key(self, event: Key) -> None:
        """When it has the focus itself."""
        if event.is_printable and (n := self._meant(event.character)) is not None:
            event.stop()
            self._at = n
            self._draw()


def approval(request: ApprovalRequest, then: Callable[[object], None]) -> Question:
    """May this call run? True for this once, an approvals.Scope for the session, False for no."""
    scopes = [Answer("이번 세션 동안 승인", scope.label, f"approve_session_{letter}", scope, letter) for letter, scope in zip("as", request.offers)]
    colors = {"+ ": "$text-success", "- ": "$text-error"} if request.tool in EDIT_TOOLS else {"$ ": "bold", "(에": _MUTED}
    text = preview(request.tool, request.args, request.why)
    return Question(
        f"승인 필요 · {label_of(request.tool)}", Content("\n").join(Content.styled(line, colors.get(line[:2], "")) for line in text.split("\n")),
        [Answer("승인", "이번 한 번만" if scopes else "이번 한 번만. 세션 동안 허용할 수 없는 호출이라 매번 묻습니다", "approve", True, "y"), *scopes,
         Answer("거부", "실행하지 않습니다", "deny", False, "n")],
        then, in_words="실행하지 않고 이 말을 에이전트에게 전합니다", request=request)


def enquiry(request: UserQuestion, then: Callable[[object], None]) -> Question:
    """What the agent wants to know: the label that was chosen, False when it is passed over."""
    return Question(
        "질문", Content.styled(request.question, "bold"),
        [*(Answer(label, about, f"option_{n}", label) for n, (label, about) in enumerate(request.options, 1)), Answer("건너뛰기", "에이전트가 알아서 정합니다", "skip", False)],
        then, in_words="고르는 대신 이렇게 답합니다", request=request)


def confirmation(title: str, body: str, yes: str, then: Callable[[object], None]) -> Question:
    """Of koda itself, before something that cannot be taken back, such as deleting a session. So Enter alone does nothing of the kind."""
    return Question(
        title, Content(body), [Answer(yes, "", "confirm_yes", True, "y"), Answer("취소", "", "confirm_no", False, "n")], then, first=1)
