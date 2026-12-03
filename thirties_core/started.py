"""Started is not finished, and what the user is doing now is what the plan says now.

- **Started, not done.** "The dishwasher's going", "I'm in the shower now", "heading out for errands": something has
  begun. It's done only when the user says it's finished. ``only_started`` reads the user's words about one item
  (the clause that names it), so log_outcome never marks done what was only started.
- **Doing now** (PlanTools.doing_now): the start is recorded as a fact and nothing moves. An item on the plan keeps
  its place (in_progress.start_now); a new one is added in the current block. Nothing planned in its time moves
  out of the way: the user asks for a replan if they want one.
- **A gap the user asks for** (rest, a break, a nap), now or at a time, is the exception: it keeps its time like a
  fixed item, nothing new is placed in it, a redraw goes around it, and what was planned there moves out
  (``is_rest``).
"""

from __future__ import annotations

import re
from typing import Iterable, Optional

# a clause saying it has begun or is happening now
STARTED_RE = re.compile(
    r"\b(?:i'?m|i am|we'?re|we are)\s+(?:in|at|on|doing|making|having|taking|getting|starting|heading|off|out|"
    r"about|still)\b|\b(?:going|running|started|starting|begun|beginning|heading|on my way|omw|about to|"
    r"working on|in progress|underway|under way|kicked off|turned on|put on|now doing)\b|\b[a-z]{3,}ing now\b|"
    r"\bin the [a-z]+ now\b", re.IGNORECASE)
# past tenses that aren't the thing happening: a start or a plan, or giving up on it, putting it off or grumbling
# about it ("I've skipped the glaze test", "the permit has bugged me all week", "I've dreaded the call")
NOT_A_FINISH = ("started", "scheduled", "planned", "needed", "wanted", "supposed", "tired", "bored", "kicked", "turned",
                "skipped", "bugged", "bothered", "annoyed", "irked", "nagged", "dreaded", "feared", "hated", "stalled",
                "failed", "abandoned", "missed", "avoided", "dodged", "paused", "postponed", "delayed", "ignored",
                "neglected", "struggled", "procrastinated",
                # moved or called off: it didn't happen ("the visit got rescheduled", "they cancelled it")
                "rescheduled", "cancelled", "canceled", "rebooked", "expired", "rejected", "reopened", "bumped")
# a clause saying it's over
FINISHED_RE = re.compile(
    r"\b(?:done|finished|finish|complete|completed|did|ate|fed|over with|wrapped up|handled|taken care of|"
    r"took care of|got out|out of the(?! way of\b)|back from|back home|went|ran|took|had|made)\b|"
    r"\b(?!(?:" + "|".join(NOT_A_FINISH) + r")\b)[a-z]{3,}ed\b",
    re.IGNORECASE)
# a clause saying it hasn't happened ("not cooking yet", "I haven't cooked", "it is NOT done")
NOT_YET_RE = re.compile(r"\b(?:not|never|no|yet to|haven'?t|hasn'?t|didn'?t|isn'?t|wasn'?t|aren'?t)\b|n't\b",
                        re.IGNORECASE)
_OVER_RE = re.compile(r"\b(?:done|finished|complete|completed|over with|wrapped up)\b", re.IGNORECASE)
_CLAUSE = re.compile(r"[.;!?\n,]+|\b(?:and|then|but|so|while)\b", re.IGNORECASE)

REST_RE = re.compile(
    r"^(?:(?:take|have|get)\s+)?(?:an?\s+|some\s+)?(?:quick\s+|short\s+|long\s+)?(?:rest|resting|break|nap|breather|"
    r"downtime|down time|lie[- ]down|lying down|quiet time|me time|free time|time off|recovery|decompress\w*|"
    r"unwind\w*|relax\w*)(?:\s+(?:time|break|period))?(?:\s+(?:after|before|from|until)\b.*)?$", re.IGNORECASE)


def is_rest(title: str) -> bool:
    """A gap the user asked for: rest, a break, a nap, free time. It keeps its time."""
    return bool(REST_RE.match(str(title or "").strip()))


def _names(clause: str, title: str, others: list) -> bool:
    """The clause names the item: as item_facts.mentions does, or by a word of the item's own (one no other item has,
    four letters or more) that a word of the clause starts with ("the washer" for Wash the sheets, "showering" for
    Shower)."""
    from thirties_core.item_facts import mentions, name_words
    if mentions(clause, title, others):
        return True
    shared = set().union(*(name_words(o) for o in others if o != title)) if others else set()
    own = {w for w in name_words(title) - shared if len(w) >= 4}
    said = re.findall(r"[a-z]+", clause.lower())
    return any(word.startswith(w) for w in own for word in said)


# --- a "not" that isn't the user saying it didn't happen ---
# Words about the app's record, not about the thing: "still says not marked yet", "isn't ticked", "unmarked". The
# record is what the user is asking to fix, so the "not" never means the thing didn't happen. Chat words after it
# ("isnt marked lol", "still not marked tho") don't change that.
_RECORD_NOT_RE = re.compile(
    r"\b(?:not|isn'?t|aren'?t|wasn'?t|weren'?t)\s+(?:been\s+|yet\s+|even\s+)?(?:marked|ticked|checked off|"
    r"crossed off)(?:\s+(?:as\s+)?(?:yet|done|off|complete|completed|finished))*"
    r"(?=\s*(?:$|[^\w\s]|\b(?:but|and|even|though|although|when|yet|in|on|here|there|anymore|still|"
    r"tho|lol|lmao|haha|pls|plz|please|either|again|for some reason)\b))|"
    r"\b(?:says?|said|shows?|showing|shown|reads?|listed as|marked as)\s+(?:as\s+|it'?s\s+)?"
    r"[\"'“‘]?\s*(?:not|un)", re.IGNORECASE)
# a quoted stretch: "why does it say 'not marked yet'" quotes the app, it doesn't deny anything
_QUOTED_RE = re.compile(r"\"[^\"\n]{1,80}\"|“[^”\n]{1,80}”|‘[^’\n]{1,80}’|(?<![A-Za-z])'[^'\n]{1,80}'(?![A-Za-z])")
# a question: a wh-word opens it ("why does the walk still say not done"), or a yes/no opener with its question
# mark ("is the walk not marked?"). "didn't get to the walk" opens with no question word: a statement.
_WH_RE = re.compile(r"^\W*(?:why|how come|how|what|what's|whats|where|when|wait,? why)\b", re.IGNORECASE)
_YES_NO_RE = re.compile(r"^\W*(?:is|isn'?t|are|aren'?t|does|doesn'?t|do|don'?t|did|didn'?t|was|wasn'?t|can|could|"
                        r"should|shouldn'?t|will|would)\b", re.IGNORECASE)
_SENTENCE_RE = re.compile(r"[^.!?\n]+[.!?]*")


def _without_record_words(message: str) -> str:
    """The message with the "not"s that quote or describe the app's record taken out."""
    text = _QUOTED_RE.sub(lambda m: NOT_YET_RE.sub(" ", m.group(0)), message)
    return _RECORD_NOT_RE.sub(lambda m: NOT_YET_RE.sub(" ", m.group(0)), text)


def _asks(sentence: str) -> bool:
    s = sentence.strip()
    return bool(_WH_RE.match(s) or (_YES_NO_RE.match(s) and s.endswith("?")))


def said_not_done(message: Optional[str], title: str, others: Iterable[str] = ()) -> bool:
    """Whether the user says this item hasn't happened ("haven't walked the dog yet", "the walk didn't happen").
    A question isn't a denial ("why does the walk still say not marked yet? I did it at 8"), and neither is the
    app's own status text, quoted or described ("it shows as not done", "isn't ticked"), nor a "not" about the talk
    ("I'm not repeating that": ``denies_named``)."""
    if not message:
        return False
    others = list(others)
    for sentence in _SENTENCE_RE.findall(_without_record_words(message)):
        if _asks(sentence):
            continue
        if any(c.strip() and _names(c, title, others) and denies_named(c, title, others)
               for c in _CLAUSE.split(sentence)):
            return True
    return False


# --- a "not" that says it isn't done ---
# a "n't" word, written with or without its apostrophe ("didn't", "didnt"; "sent" is no denial)
_NT = (r"(?:(?:haven|hasn|hadn|didn|isn|aren|wasn|weren|won|wouldn|can|couldn|don|doesn|shouldn|mustn|needn|ain)"
       r"['’]?t|\w+n['’]t|cannot)")
# the words that deny: "not", "haven't", "didn't", "nothing", "yet to" and the like
_NEGATION = rf"(?:not|never|no|nothing|none|neither|nor|yet to|{_NT})"
# what may stand between the denial and what it denies ("isn't really done", "none of it is done", "not going to do")
_BETWEEN = (r"(?:['’]s)?(?:\s+(?:yet|really|even|quite|actually|fully|totally|completely|properly|been|being|be|got|"
            r"gotten|get|getting|is|are|was|were|going\s+to|gonna|of\s+(?:it|them|those|that|this|the\s+[\w']+)))*")
# a done, the doing of something, or "yet": what a denial of the thing itself is about
_DOING = (r"(?:done|finish\w*|complet\w*|start\w*|begun|began|do|does|did|doing|happen\w*|manag\w*|touch\w*|"
          r"sorted|handled|wrapped|over|yet|ready|there\s+yet|through|close|near|able\s+to|fit\w*|"
          r"(?:get|got|gotten|getting)\s+(?:to|round|around)|make\s+it|made\s+it|"
          r"(?:have|had|get|got|find|found)\s+(?:the\s+|a\s+|any\s+|enough\s+)?(?:time|chance|moment))")
# a denial ending its clause: "I didn't", "haven't yet", "not quite", "not that one" (a tag like "isn't it" asks)
_BARE_RE = (r"\b(?:not|never|none|nothing|neither|nor)(?:\s+(?:yet|really|quite|either|at\s+all|so|it|that|this|"
            rf"them|those|one))*\W*$|\b{_NT}(?:\s+(?:yet|really|quite|either|at\s+all|so))*\W*$")
_DENIES_DONE_RE = re.compile(rf"\b{_NEGATION}{_BETWEEN}\s+{_DOING}\b|\b{_NEGATION}{_BETWEEN}\s+[\w']+\s+yet\b|"
                             rf"\bnot\s+yet\b|\b(?:nowhere near|far from)\b|{_BARE_RE}", re.IGNORECASE)
_DENIED_WORD_RE = re.compile(rf"\b{_NEGATION}{_BETWEEN}\s+([\w']+)", re.IGNORECASE)
_NEGATION_RE = re.compile(rf"\b{_NEGATION}\b", re.IGNORECASE)
# what a "not" about the talk, or about how it went, is about: asking, confirming, saying it again, why it's asked,
# no need, how long it took ("I'm not explaining the kiln log twice", "no clue why that's asked", "no need to ask", "it
# didn't take long")
_TALK_RE = re.compile(
    rf"{_NEGATION}{_BETWEEN}\s+(?:confirm\w*|ask\w*|repeat\w*|explain\w*|answer\w*|say\w*|said|tell\w*|told|spell\w*|"
    r"clarif\w*|re-?word\w*|rephras\w*|why|need\w*|have\s+to|bother\w*|worr\w*|problem|doubt|rush|hurry|kidding|"
    r"joking|again|mean\w*|matter\w*|take\w*|took|long|bad|hard|easy|big\s+deal|a\s+big\s+deal|sweat|wonder|"
    r"question\w*|check\w*\s+(?:with|on)\s+me|make\s+me|"
    r"(?:sure|certain|know\w*|idea|clue|see|understand\w*)\s+(?:why|what|how)\b)\b|"
    rf"{_NT}\s+(?:it|i|you|they|we|that|there)\b\W*$", re.IGNORECASE)  # a tag: "it's in the log, isn't it"
# not knowing whether it happened ("not sure if the kiln log is done", "no idea", "can't remember"); not knowing why
# it's asked is talk ("no clue why that's asked")
_UNSURE_RE = re.compile(
    r"\b(?:not\s+(?:really\s+|quite\s+|too\s+|even\s+)?(?:sure|certain)|unsure|uncertain|no\s+(?:idea|clue)|"
    rf"(?:{_NT}|do\s+not)\s+(?:really\s+)?(?:know|remember|recall))\b(?!\s+(?:why|what|how)\b)", re.IGNORECASE)
_UNSURE_STRETCH_RE = re.compile(rf"(?:{_UNSURE_RE.pattern})[^,;.!?\n]*?(?=[,;.!?\n]|\bbut\b|$)", re.IGNORECASE)


def unsure(text: Optional[str]) -> bool:
    """Whether the words say the user doesn't know if something happened ("not sure if the kiln log is done", "no
    idea", "can't remember"). Not knowing why it's asked is talk ("no clue why that's asked")."""
    return bool(_UNSURE_RE.search(text or ""))


def without_unsure(text: Optional[str]) -> str:
    """The words without what they say the user doesn't know ("unsure about the kiln log; swept the bay" reads
    "; swept the bay"): no done is told there."""
    return _UNSURE_STRETCH_RE.sub(" ", text or "")


def denies_done(clause: Optional[str], title: str = "") -> bool:
    """Whether a "not" in the clause says something isn't done: it denies a done or the doing of it ("not done",
    "haven't finished", "didn't get to it", "not yet", "nothing's done", "I didn't"), or the item's own verb or name
    ("haven't wedged the stoneware" for Wedge the stoneware). A "not" about the talk denies nothing ("I'm not
    repeating it", "no clue why that's asked", "won't say it again")."""
    text = clause or ""
    if _DENIES_DONE_RE.search(text):
        return True
    if not title:
        return False
    from thirties_core.done_words import _hits, _words
    from thirties_core.write_guard import _past_of_title
    return any(_hits(_words(m.group(1)), title) or _past_of_title(m.group(1), title)
               for m in _DENIED_WORD_RE.finditer(text))


_EXCEPTED_RE = re.compile(r"\b(?:except|apart from|aside from|other than|besides|save for)\b", re.IGNORECASE)


def denies_named(clause: Optional[str], title: str = "", others: Iterable[str] = ()) -> bool:
    """Whether a "not" in a clause that names the item says it isn't done: any "not" there ("the glaze isn't dry"),
    except one about the talk or about how it went ("I'm not explaining the kiln log twice", "the kiln log didn't take
    long"), or one the item is named as the exception to ("did none save for the kiln log": the kiln log is)."""
    text = clause or ""
    parts = _EXCEPTED_RE.split(text, maxsplit=1)
    if title and len(parts) == 2 and _names(parts[1], title, list(others)) \
            and not _names(parts[0], title, list(others)):
        return False
    return denies_done(text, title) or any(not _TALK_RE.match(text, m.start()) for m in _NEGATION_RE.finditer(text))


def about_the_talk(text: Optional[str]) -> bool:
    """Whether the words have a "not" and every one is about the talk or how it went, with nothing denied ("I'm not
    repeating myself", "no need to ask")."""
    text = text or ""
    found = list(_NEGATION_RE.finditer(text))
    return bool(found) and all(_TALK_RE.match(text, m.start()) for m in found) \
        and not any(c.strip() and denies_done(c) for c in _CLAUSE.split(text))
# --- end a "not" that says it isn't done ---


def not_finished(message: Optional[str], title: str, others: Iterable[str] = ()) -> str:
    """How the user's words about this item put it, when not as finished: "begun" (under way, or happening
    now) or "not" (it hasn't happened: "not cooking yet", "I haven't cooked"). "" when they say it's finished,
    when nobody is talking, or when the words don't name it. Asking about the item, or quoting the app's status
    for it, isn't saying it hasn't happened (said_not_done)."""
    if not message:
        return ""
    from thirties_core.not_about_it import head, without_display_now
    message = without_display_now(message)  # "as it's showing now" is about the app's display, not the item
    others = list(others)
    # what a clause says is about what comes before "until" ("the wheel's going until the lunch sweep": the wheel)
    about = [c for c in _CLAUSE.split(message) if c.strip() and _names(head(c), title, others)]
    if not about:
        return ""
    if said_not_done(message, title, others):
        return "not"
    # said over in so many words ("done", "finished"), in the same clause as anything under way; a done for
    # something else, said in the same clause after "after", "before" or "when" ("started the varnish right after I
    # picked up the brush"), isn't said of the item, and neither is one it's only getting ("I'm at the welder's
    # getting the trailer hitch welded", "getting the shelves sanded")
    if any(_OVER_RE.search(without_caused(s)) for c in about for s in _naming_stretches(c, title, others)):
        return ""
    if any(STARTED_RE.search(c) for c in about):  # under way beats other verbs about the item ("pulled the cover off and
        return "begun"                            # started the washer")
    return ""


# --- getting it done is no done ---
# "getting the trailer hitch welded", "get the permit stamped", "having the kiln vented": a done word that's what
# the user is getting or having done, not what has happened. "Got the hitch welded" and "had the kiln vented" are
# past, and say it happened.
_CAUSED_RE = re.compile(
    r"\b((?:get|gets|getting|to have|having)\s+(?:[\w']+\s+){0,5}?)"
    r"(?!(?:" + "|".join(NOT_A_FINISH) + r"|stuck|tired|ready|going|bored)\b)"
    r"(?:done|[a-z]{3,}ed|sorted|sent|paid|made|built|bought|written|seen|taken|set up|dealt with|taken care of)\b",
    re.IGNORECASE)


def without_caused(text: str) -> str:
    """The words with each done the user is only getting done taken out ("getting the hitch welded" → "getting the
    hitch")."""
    return _CAUSED_RE.sub(lambda m: m.group(1), text or "")
# --- end getting it done ---


# a word that opens what happened before, after or when: what follows it is about something else
_WHEN_RE = re.compile(r"\b(?:right |just |straight )?(?:after|before|once|when|whenever|since|because|as soon as|"
                      r"until|till)\b", re.IGNORECASE)


def _naming_stretches(clause: str, title: str, others: Iterable[str]) -> list:
    """The stretches of the clause, cut at "after", "before", "when" and the like, that name the item; the whole
    clause when none does on its own."""
    parts = [p for p in _WHEN_RE.split(clause) if p and p.strip()]
    naming = [p for p in parts if _names(p, title, list(others))]
    return naming or [clause]


def only_started(message: Optional[str], title: str, others: Iterable[str] = ()) -> bool:
    """Whether the user's words about this item say it has begun (or is going on now) and none says it's over."""
    return not_finished(message, title, others) == "begun"


__all__ = ["STARTED_RE", "FINISHED_RE", "NOT_YET_RE", "REST_RE", "about_the_talk", "denies_done", "denies_named",
           "is_rest", "not_finished", "only_started", "said_not_done", "unsure", "without_caused", "without_unsure"]
