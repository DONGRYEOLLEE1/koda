"""Small jobs beside the work itself: a title for a session, what of it is worth keeping, and an answer in one language."""
from __future__ import annotations

import asyncio
import json
import re
from bisect import bisect
from functools import lru_cache
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from ..config import load_model_settings
from ..llm import _no_think, astructured, build_model, close_connections, no_default
from ..memory import Memory
from ..prompts import load_prompt
from ..session import Session
from ..textfile import tame
from ..transcript import text_of

_TITLE_LIMIT = 15
_ANSWER_CHARS, _REVIEW_CHARS = 600, 24_000
_MAX_KEPT = 8
_LABEL = re.compile(r"^\s*\[사용자\]\s*")        # how a line of the user begins in what the review reads. A model that copies its proof letter by letter copies this too
_QUOTES = str.maketrans("‘’“”", "''\"\"")


def _clean_title(text: str) -> str:
    return " ".join(tame(text).split()).strip("\"'“”「」 ")[:_TITLE_LIMIT].strip()


def _fast_model(settings):
    settings = settings or load_model_settings()
    return _no_think(build_model(settings)[0], settings)


async def make_title(task: str, answer: str = "", settings=None, model=None) -> str:
    """세션 제목(10~15자)을 질의와 첫 답변으로 짓는다. 내용이 빈약하거나(LLM 이 `없음`) 호출이 실패하면 빈 문자열을 돌려 호출자가 다음 실질 턴에서 재시도하게 한다."""
    try:
        reply = await (model or _fast_model(settings)).ainvoke([SystemMessage(load_prompt("session_title")), HumanMessage(f"[질의]\n{task[:4000]}\n\n[답변]\n{answer[:500]}")])
        title = _clean_title(text_of(reply.content))
    except Exception:
        return ""
    return "" if title == "없음" else title


class _Found(BaseModel):
    text: str = Field(description="기억할 한 문장. 200자 이내")
    scope: Literal["user", "project"] = Field(description="user: 어느 프로젝트에서나 통하는 사용자의 선호, project: 이 프로젝트의 사실이나 규칙")
    evidence: str = Field(description="근거가 된 사용자의 말. [사용자] 줄에서 그대로 옮긴다")
    replaces: str = Field(default="", json_schema_extra=no_default, description="이미 기억한 것 중 이것으로 바뀌어야 하는 항목에 들어 있는 글자. 없으면 빈 문자열")


class _Review(BaseModel):
    found: list[_Found] = Field(default_factory=list, description="기억할 것. 대부분의 세션에는 없다")


_STANDING = re.compile(r"앞으로|이제부터|지금부터|항상|언제나|매번|때마다|절대|계속 ?(?:지[켜킬키]|유지)|기억해|[가-힣]지 ?(?:마(?![가-힣])|마[라세십]|말아)|나는 [^.\n]{1,20}(?:써|쓴다|씁니다)|(?<![a-z])(?:from now on|always|never|remember)(?![a-z])", re.I)


def says_a_rule(task: str) -> bool:
    """Whether a request may hold something that is meant for later ones too. Then a review should not wait for a quiet moment that may never come."""
    return bool(_STANDING.search(task))


def _flat(text: str) -> str:
    return " ".join(text.translate(_QUOTES).split())


async def review_session(session: Session, memory: Memory, settings=None) -> list[tuple[str, str]]:
    """What the turns since the last review said that later sessions should know: [(scope, text)] as saved. Only what can be traced to the user's own words is kept, because a wrong memory misleads every session after it. How the project is tested koda learns by itself, see ways.py."""
    turns = session.turns[session.reviewed:]
    if not turns:
        return []
    told, lines = [], []
    for t in turns:
        told.append(t["task"])
        lines.append(f"[사용자] {t['task']}")
        if t.get("verdict") in ("fail", "unverified"):
            continue
        lines.append(f"[koda] {(t.get('answer') or '')[:_ANSWER_CHARS]}")
    text = f"[이미 기억한 것]\n{memory.read() or '(없음)'}\n\n" + "\n".join(lines)[-_REVIEW_CHARS:]
    try:
        review = await astructured(_fast_model(settings), _Review, [SystemMessage(load_prompt("memory_review")), HumanMessage(text)])
    finally:
        await close_connections()
    if review is None:
        return []
    session.reviewed = len(session.turns)
    words, saved = _flat("\n".join(told)), []
    for f in review.found[:_MAX_KEPT]:
        proof = _flat(_LABEL.sub("", f.evidence))
        if len(proof) < 4 or proof not in words:
            continue
        more = len(memory.holding(f.replaces, f.scope)) > 2 * len(f.text) + 20          # it holds more than this, and nobody would see that go. Both stand then, and their days tell which is newer
        try:
            if memory.remember(f.text, f.scope, "" if more else f.replaces):
                saved.append((f.scope, f.text))
        except ValueError:
            continue
    return saved


# --- words of another language in an answer ---

# Chinese and Japanese, which are nearly all of it, Russian, Thai, and words with the letters only Vietnamese has
_FOREIGN = re.compile("[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]+|[\u0400-\u052f]+|[\u0530-\u10ff\u1200-\u18af]+|(?<![A-Za-z\u00c0-\u00ff])[A-Za-z\u00c0-\u00ff]*[\u0110\u0111\u01a0\u01a1\u01af\u01b0\u1ea0-\u1ef9][A-Za-z\u00c0-\u1ef9]*")       # the lookbehind keeps a run of 100,000 letters, as in base64, from being read anew at each of them
_ENDING = re.compile(f"(?>{_FOREIGN.pattern})(?:(?:{_FOREIGN.pattern})[a-z]+|(?:ly|ing|ed|er|es|s|tion)(?![A-Za-z0-9_.]))")       # 一目ly, and three scripts in one word: the letters belong to the slip. Those of 重启nginx are a name
_HANGUL, _HANGUL_WORD = re.compile("[가-힣]"), re.compile("[가-힣]{2,}")
# English and what is near it, which slips into every tenth answer: 클릭given, an adverb or the like between Korean words, a word with an accent. Only words that name nothing: concurrently is a package, Fastly and Together are companies, and while, then or finally keywords. A term with a space in front can be meant, and so can a name that lacks its space, 단순Bearer.
_ADVERBS = ("correctly incorrectly completely properly entirely totally exactly directly immediately automatically naturally currently initially originally previously recently usually normally generally typically clearly successfully "
            "safely easily quickly gracefully smoothly separately additionally actually basically simply really temporarily cleanly reliably eventually explicitly implicitly manually visually simultaneously respectively accordingly "
            "consistently seamlessly partially slightly mostly mainly nearly newly especially specifically particularly obviously apparently certainly definitely probably possibly hopefully unfortunately fortunately gradually suddenly "
            "still already also constantly frequently rarely carefully deliberately intentionally accidentally unexpectedly unnecessarily independently individually permanently repeatedly subsequently ultimately "
            "instead however therefore thus moreover furthermore meanwhile otherwise although though because since whether whereas whenever regardless").split()
_SMALL = ("therein but that these those had have was were been being would could should even again several such quite very often almost enough rather sometimes perhaps their they your despite throughout during among beyond "
          "another various necessary earlier").split()
_EITHER_WAY = {n: "|".join(f"[{w[0].upper()}{w[0]}]{w[1:]}" for w in words) for n, words in (("adverb", _ADVERBS), ("any", [*_ADVERBS, *_SMALL, "together"]))}         # with a capital letter too
_MIXED = re.compile(f"(?<=[가-힣])(?:[a-z]{{3,}}|{_EITHER_WAY['any']})(?![A-Za-z0-9_./(-])|(?<![A-Za-z0-9_./@#$-])(?:{_EITHER_WAY['adverb']}|{'|'.join(_SMALL)})(?![A-Za-z0-9_./(-])"
                    "|(?<![A-Za-z\u00c0-\u024f])(?!caf\u00e9|r\u00e9sum\u00e9|na\u00efve)[a-z\u00df-\u00ff]*[\u00e0-\u00f6\u00f8-\u00ff][a-z\u00df-\u00ff]*(?![A-Za-z])")
_TRANSLATED = re.compile(f"(?P<front>[가-힣]?)(?P<word>{_FOREIGN.pattern})\\((?P<meaning>[가-힣]+)\\)")       # 公用(공용): the model has corrected itself. More than a word can be a remark
_BESIDE = re.compile(r"[가-힣]\W{0,3}$|^\W*$"), re.compile(r"\W{0,3}[가-힣]|\s*`")        # what has to stand on both sides of a loose one: in an English sentence it is no slip
_CODE = re.compile(r"```.*?```|`[^`\n]*`", re.S)
# What says "not", but not where the same character only builds a word: 不同 (different), 非常 (very), 别名 (alias), 区别 (difference)
_NOT = (re.compile("不(?![同过過断斷])|[无無未没勿]|非(?!常)|(?<![个個分区區特类類级級差识識辨判告])[别別](?![名的途人处處样樣致])"),
        re.compile("않|없|못|아니|아닌|금지|제외|말고|말아|지 [마말]|(?<![가-힣])[안불비무미부]"))
_WIDE = str.maketrans("，、。：；！？（）［］【】", ",,.:;!?()[][]")
_GLOSS = re.compile("[(\\[「『“‘\"'][^()\\[\\]「」『』“”‘’\"']*[)\\]」』”’\"']")      # 각주구검(刻舟求劍), '你好'
_NAMED = re.compile(f"[(\\[「『“‘\"'`](?:{_FOREIGN.pattern}|\\s)++[)\\]」』”’\"'`]")       # "中文" in a list of languages, 각주구검(刻舟求劍): it stands for itself
_SLIPPED = "방금 쓴 한국어에 다른 나라 말이 섞였다"
_MEANT = re.compile(r"중국|(?<![메파])일본|러시아|우크라이나|불가리아|몽골|키릴|베트남|태국|다국어|국제화|현지화|(?<![가-힣])(?:일어(?![나-낳서-섷])|[일중]문(?!일답)|간체|어원)|(?<![제권])한자(?![동료리바세식씩연원])|한문(?![구단맥법서자장제항])|번체(?![계크험])|번역|사자성어|고사성어|천자문|히라가나|가타카나|병음|외국어|(?<!개발)(?<!개발 )(?<!밍)(?<!밍 )(?<!어떤 )(?<!무슨 )언어 ?(?:선택|메뉴|설정|변경)|jlpt|hsk|chinese|japanese|kanji|i18n|locale|\bzh\b|\bja\b", re.I)      # no 일어 in 일어나다, no 한자 in 접근 제한자 and 한자리, no 한문 in 한문장, no 번체 in 한번체크, no 일본 in 메일본문
_TOKEN, _TOKEN_END, _TOKEN_START = 300, re.compile(r"[^ \n\t。！？]*\Z"), re.compile(r"[^ \n\t。！？]*[。！？]?")        # what is written together, and how long that can be. Chinese has no blank between two sentences
_VERB = re.compile(r" (?:되|됐|돼|된|될|하|했|해|한|할)[가-힣]*[.,]?(?![\w])")
_STAMMER = re.compile("([\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff]{2,12}?)(?:[—–…、，,. -]*\\1){2,}")       # the model has gone in circles: 没有找到没有找到没有找到
_MOST_SPOTS, _MOST_ALONE = 30, 8         # in one request, and how many of those that were not taken get a request of their own


class _Spot(BaseModel):
    """The meaning comes first: asked for the corrected words alone, the model often copies what it was given."""

    n: int = Field(description="항목 번호")
    meaning: str = Field(description="외국어 낱말의 뜻을 한국어로")
    fixed: str = Field(description="고친 말")


class _Spots(BaseModel):
    spots: list[_Spot] = Field(description="항목마다 하나")


def _rest(text: str) -> str:
    """What a correction has to leave alone: everything but words and the commas between them. A bracket with nothing but foreign words in it goes with them."""
    return re.sub(r"(?<!\d),|,(?!\d)", "", re.sub(r"[가-힣\s]", "", _FOREIGN.sub("", _NAMED.sub("", text))).translate(_WIDE))


def _slips(answer: str) -> list[re.Match]:
    """English words that have slipped into the Korean of an answer."""
    found = []
    for m in _MIXED.finditer(answer):
        before, after = answer[max(m.start() - 100, 0):m.start()].rpartition("\n")[2], answer[m.end():m.end() + 100].partition("\n")[0]
        if _HANGUL.search(before + after) and (not m[0].isascii() or _HANGUL.match(before[-1:]) or _BESIDE[0].search(before[-40:]) and _BESIDE[1].match(after)):
            found.append(m)
    return found


def _spots(answer: str, known: str, own: str = "") -> list[tuple[int, int, list[str]]]:
    """Where foreign words stand that neither the user nor a file has used, each with what is written together with it: (start, end, the words). own: what the agent has written itself. A name it has made up stands in quotes as it stands there."""
    code, glosses = ([m.span() for m in pattern.finditer(answer)] for pattern in (_CODE, _GLOSS))
    korean = "\n".join(line for line in known.split("\n") if _HANGUL.search(line))
    around = lambda spans, at: spans[n - 1] if (n := bisect(spans, (at, len(answer)))) > 0 and at < spans[n - 1][1] else None
    is_known, out = lru_cache(None)(lambda word, text=known: bool(re.search(rf"(?<![A-Za-z]){word}(?![A-Za-z])", text)) if word.isascii() else word in text), []
    last = 0
    for m in sorted([*_FOREIGN.finditer(answer), *_slips(answer)], key=lambda m: m.start()):
        gloss = around(glosses, m.start())
        if gloss and _HANGUL.search(answer[max(m.start() - 1, 0):m.end() + 1]):         # "검색结果为 없습니다" is no gloss
            gloss = answer[gloss[0] + 1:gloss[1] - 1] in own
        glued = m.re is _MIXED and _HANGUL.match(answer[m.start() - 1:m.start()])
        loose = m.re is _MIXED and not glued and m[0].isascii()
        used = is_known(m[0], korean if loose else known) or glued and m[0] in own        # "correctly" in some English text that was read says nothing about one here. 폴더src: a name that lacks its space
        if gloss or around(code, m.start()) or used:
            continue
        start, end = m.start() - len(_TOKEN_END.search(answer[max(m.start() - _TOKEN, 0):m.start()])[0]), m.end() + len(_TOKEN_START.match(answer[m.end():m.end() + _TOKEN])[0])
        if m.re is _MIXED and end == m.end() and (verb := _VERB.match(answer, end)):          # moved 됐고 is one word in Korean
            end = verb.end()
        phrase, last = not answer[last:m.start()].strip(" "), m.end()         # bình thường: neither half of it says anything
        if out and (start < out[-1][1] or phrase):
            out[-1] = out[-1][0], max(end, out[-1][1]), [*out[-1][2], m[0]]
        elif len(out) == _MOST_SPOTS:
            break
        else:
            out.append((start, end, [m[0]]))
    return out


def has_foreign(text: str) -> bool:
    return bool(_FOREIGN.search(_CODE.sub("", text)))


def has_slips(text: str) -> bool:
    """Whether words of another language, English among them, may stand in the Korean of a text where they do not belong."""
    return has_foreign(text) or bool(_slips(_CODE.sub("`", text)))


def strays(args: dict, known: str) -> list[str]:
    """Foreign words among the Korean that an edit tool was given to write, without those the file or the user already had."""
    edits = args["edits"] if isinstance(args.get("edits"), list) else [args]
    said = [(str(e.get("content") or e.get("new") or e.get("replacement") or ""), str(e.get("old") or "")) for e in edits if isinstance(e, dict)]
    words = [w for new, old in said for line in new.split("\n") if _HANGUL.search(line) for w in _FOREIGN.findall(_NAMED.sub("", line)) if w.strip("・ー") and w not in old and w not in known]
    return list(dict.fromkeys(words))


def remark(args: dict, entries) -> str:
    """What koda says behind such an edit. Once for each word: one that stays after that is meant."""
    told = [words for e in entries if e.kind == "tool" for words in re.findall(rf"{_SLIPPED}: (.+?)\. ", text_of(e.data["content"]))]
    words = strays(args, "\n".join([quotable(entries), *told]))[:5]
    return f"\n(koda: {_SLIPPED}: {', '.join(words)}. 뜻한 것이 아니면 한국어로 고쳐라.)" if words else ""


def about_foreign(words: str) -> bool:
    """Whether somebody who asks this may well want to read another language."""
    return bool(_MEANT.search(words) or _FOREIGN.search(words))


def is_korean(text: str) -> bool:
    """Whether a text is Korean, stray words of another language or not."""
    return len(_HANGUL.findall(text)) > sum(map(len, _FOREIGN.findall(text)))


def _trusted(old: str, new: str, before: str, after: str, words: list[str]) -> str:
    """A correction that only puts these words into Korean, or "". One that may do more is dropped: a foreign word is better than a wrong one. before, after: the words that stand beside it."""
    bare = old
    for word in words:
        bare = bare.replace(word, "", 1)
    at = old.find(words[0])
    if len(words) == 1 and re.fullmatch("[가-힣 ]+", new) and _rest(old) and not re.match(r"\w", old[at + len(words[0]):]) and not any(word in new for word in _HANGUL_WORD.findall(bare)) and not (old[:at].strip() and new.startswith(old[:at].strip())):
        new = old[:at] + " " * bool(re.search(r"[\w)\]`]$", old[:at])) + new + old[at + len(words[0]):].translate(_WIDE)         # it was asked for all that is written together, and gave the word alone
    if old[-1:] in ("。", ".") and new[-1:].isalnum():
        new += "."
    said, front, behind = new.split(), re.findall(r"\w+", before), re.findall(r"\w+", after)
    bare_words = [re.sub(r"\W", "", word) for word in said]
    # What it took along of the words beside it would stand there twice.
    a = next((n for n in range(min(len(said), len(front)), 0, -1) if front[-n:] == bare_words[:n] and front[-1] not in old), 0)
    b = next((n for n in range(min(len(said) - a, len(behind)), 0, -1) if behind[:n] == bare_words[len(said) - n:] and behind[0] not in old), 0)
    if a or b:
        said = said[a:len(said) - b]
        new = " ".join(said)
    if not new or "\n" in new or _FOREIGN.search(new) or _rest(new) not in (_rest(old), _rest(bare), _rest(_ENDING.sub("", old))) or len(new) > 3 * len(old) + 10:
        return ""
    if _NOT[0].search("".join(_FOREIGN.findall(old))) and not _NOT[1].search(new):
        return ""
    if "".join(words).isascii() and len(said) > len(old.split()) + len(words) + 1:          # an English word does not take a sentence: it has written on
        return ""
    front = re.search("[가-힣]+", old[:at])
    return new if not front or front[0][:2] in new else ""


async def in_korean(answer: str, known: str, model, config=None, own: str = "") -> str:
    """The answer with stray foreign words put into Korean. Qwen models mix them into a third of their Korean answers, whatever the prompt says. known: what was said and read, which an answer may quote."""
    async def ask(items: list[dict]) -> dict[int, str]:
        brief = model.model_copy(update={"max_tokens": 200 + 150 * len(items)}) if getattr(model, "max_tokens", None) else model       # it can go on without end
        got = await astructured(brief, _Spots, [SystemMessage(load_prompt("wording")), HumanMessage(json.dumps(items, ensure_ascii=False, indent=0))], config)
        return {s.n: s.fixed.strip() for s in reversed(got.spots)} if got else {}

    for pattern, once in ((_STAMMER, lambda m: m[1]), (_TRANSLATED, lambda m: f"{m['front']}{' ' * bool(m['front'])}{m['meaning']}")) if is_korean(_STAMMER.sub(r"\1", answer)) else ():
        code = [m.span() for m in _CODE.finditer(answer)]
        answer = pattern.sub(lambda m: m[0] if (word := m[pattern.groupindex.get("word", 0)]) in known or word in own or any(a <= m.start() < b for a, b in code) else once(m), answer)
    for again in (False, True):         # once more for what was not taken, one by one: in a list the model goes on copying
        spots = _spots(answer, known, own)[:_MOST_ALONE if again else None] if is_korean(answer) else []
        if not spots:
            break
        items = [{"n": n, "line": answer[answer.rfind("\n", 0, a) + 1:].split("\n", 1)[0][:600], "spot": answer[a:b], "foreign": " ".join(words)} for n, (a, b, words) in enumerate(spots, 1)]
        if again and getattr(model, "temperature", None) is not None:
            model = model.model_copy(update={"temperature": 0.7})       # at 0 the same question gets the same answer
        fixed = {n: new for part in await asyncio.gather(*(ask([i]) for i in items)) for n, new in part.items()} if again else await ask(items)
        for n, (a, b, words) in reversed(list(enumerate(spots, 1))):
            new, front, behind = fixed.get(n, ""), answer[answer.rfind("\n", 0, a) + 1:a].strip(), answer[b:].split("\n", 1)[0].strip()
            if len(new) > len(front) + len(behind) and new.startswith(front) and new.endswith(behind):          # the whole line, though it was asked for the spot
                new = new[len(front):len(new) - len(behind)].strip()
            if new := _trusted(answer[a:b], new, answer[:a].rstrip()[-40:], answer[b:].lstrip()[:40], words):
                answer = answer[:a] + new + " " * (answer[b - 1] in "。！？" and answer[b:b + 1].isalnum()) + answer[b:]
    return answer


def own_words(entries) -> str:
    """What the agent has put into its calls: files, commands, questions."""
    return "\n".join(json.dumps(c["args"], ensure_ascii=False) for e in entries if e.kind == "ai" for c in e.data["calls"])


def quotable(entries) -> str:
    """What an answer may quote: the words of the user and what tools have shown, without the foreign words the agent has put there itself, with `echo` or into a file. Those stand among Korean words; a line without any is meant, as in a ja.json."""
    own, out = set(), []
    for e in entries:
        if e.kind == "user":
            out.append(e.data["text"])
        elif e.kind == "ai":
            lines = re.split(r"\n|\\n", json.dumps([c["args"] for c in e.data["calls"]], ensure_ascii=False, indent=0))
            own.update(word for line in lines if _HANGUL.search(line) for word in _FOREIGN.findall(line))
        elif e.kind == "tool":
            out.append(_FOREIGN.sub(lambda m: "" if m[0] in own else m[0], text_of(e.data["content"])))
    return "\n".join(out)
