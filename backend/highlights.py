"""
Which words Nova may highlight in chat replies.

A highlight (**...**) may only cover a keyword of the current phenomenon: a knowledge
component name (knowledge/kg.json) or a word or phrase the KG doc bolds in its full
explanation (the **...** runs in knowledge/explanations.json). Everything else the
model bolds loses its markers. Words are compared loosely, so "charges" matches
"Charges" and "rubbing" matches "rubs".

HighlightFilter does this on a token stream: it holds back a bolded phrase until it is
complete (a few words at most), then lets it through with markers only on keywords.
"""

import json
import os
import re
from functools import lru_cache

from phenomena import kg_key

_HERE = os.path.dirname(os.path.abspath(__file__))
KG_PATH = os.path.join(_HERE, "knowledge", "kg.json")
EXPLANATIONS_PATH = os.path.join(_HERE, "knowledge", "explanations.json")

_EDGE_PUNCT = re.compile(r"^\W+|\W+$")


def _stem(word):
    """Rough word stem, applied the same way to keywords and to Nova's words."""
    w = _EDGE_PUNCT.sub("", word.lower().replace("’", "'"))
    if w.endswith("'s"):
        w = w[:-2]
    for suffix in ("ing", "ed"):
        if w.endswith(suffix) and len(w) - len(suffix) >= 3:
            w = w[: -len(suffix)]
            if w[-1] == w[-2] and w[-1] not in "ls":  # rubbing -> rub
                w = w[:-1]
            break
    else:
        if w.endswith("ies") and len(w) > 4:
            w = w[:-3] + "y"
        elif w.endswith(("ches", "shes", "sses", "xes")):
            w = w[:-2]
        elif w.endswith("s") and not w.endswith("ss") and len(w) > 3:
            w = w[:-1]
    if w.endswith("e") and len(w) > 3:  # charge / charged / charges -> charg
        w = w[:-1]
    return w


def _phrase_key(phrase):
    return tuple(_stem(w) for w in phrase.split())


@lru_cache(maxsize=4)
def _keywords(kg_mtime, explanations_mtime):
    """{kg key: [keyword phrases]}; the mtimes only refresh the cache after an edit."""
    with open(KG_PATH, encoding="utf-8") as f:
        kg = json.load(f)
    with open(EXPLANATIONS_PATH, encoding="utf-8") as f:
        explanations = json.load(f)
    out = {}
    for key, node in kg.items():
        phrases = list(node.get("concepts", {}))
        for bullet in explanations.get(key, []):
            phrases += [
                p.strip() for p in bullet["text"].split("**")[1::2] if p.strip()
            ]
        seen, unique = set(), []
        for phrase in phrases:
            k = _phrase_key(phrase)
            if k and k not in seen:
                seen.add(k)
                unique.append(phrase)
        out[key] = unique
    return out


def highlight_keywords(phenomenon):
    """Keyword phrases Nova may highlight for a phenomenon id."""
    table = _keywords(os.path.getmtime(KG_PATH), os.path.getmtime(EXPLANATIONS_PATH))
    return table.get(kg_key(phenomenon), [])


def keywords_for_prompt(phenomenon):
    return ", ".join(f'"{p}"' for p in highlight_keywords(phenomenon))


def _read_phrase(text, pos, final):
    """
    Read consecutive bold spans starting at text[pos] ("**static** **electricity**").
    Returns (end, pieces) with pieces [("bold", words) | ("sep", spaces)], or
    (None, None) while the phrase may still continue in later tokens.
    """
    pieces = []
    while True:
        close = text.find("**", pos + 2)
        if close == -1:
            if not final:
                return None, None
            pieces.append(("sep", text[pos + 2 :]))  # unclosed marker: plain words
            return len(text), pieces
        pieces.append(("bold", text[pos + 2 : close]))
        after = close + 2
        ws = after
        while ws < len(text) and text[ws] in " \t":
            ws += 1
        if ws == len(text) or text[ws:] == "*":
            if not final:
                return None, None
            return after, pieces
        if text.startswith("**", ws):
            pieces.append(("sep", text[after:ws]))
            pos = ws
            continue
        return after, pieces


def _render_phrase(pieces, terms, longest):
    """The phrase with markers kept only around words that make up a keyword."""
    tokens = []  # (text, is_word)
    for kind, s in pieces:
        if kind == "sep":
            tokens.append((s, False))
            continue
        for part in re.split(r"(\s+)", s):
            if part:
                tokens.append((part, not part.isspace()))
    word_at = [i for i, (_, is_word) in enumerate(tokens) if is_word]
    stems = [_stem(tokens[i][0]) for i in word_at]
    keep = set()
    i = 0
    while i < len(stems):
        for n in range(min(longest, len(stems) - i), 0, -1):
            if tuple(stems[i : i + n]) in terms:
                keep.update(word_at[i : i + n])
                i += n
                break
        else:
            i += 1
    out = []
    for i, (text, _) in enumerate(tokens):
        if i in keep:
            # Punctuation stays outside the markers: "**pull**?" not "**pull?**"
            lead, core, trail = re.match(r"^(\W*)(.*?)(\W*)$", text, re.S).groups()
            out.append(f"{lead}**{core}**{trail}")
        else:
            out.append(text)
    return "".join(out)


class HighlightFilter:
    """Feed model tokens in, get text out with highlights limited to keywords."""

    def __init__(self, phenomenon):
        phrases = highlight_keywords(phenomenon)
        self.terms = {_phrase_key(p) for p in phrases}
        self.longest = max((len(t) for t in self.terms), default=0)
        self.buf = ""

    def feed(self, chunk):
        self.buf += chunk
        out, self.buf = self._drain(self.buf, final=False)
        return out

    def flush(self):
        out, self.buf = self._drain(self.buf, final=True)
        return out

    def _drain(self, text, final):
        out = []
        while True:
            start = text.find("**")
            if start == -1:
                if not final and text.endswith("*"):  # maybe half of "**"
                    out.append(text[:-1])
                    return "".join(out), "*"
                out.append(text)
                return "".join(out), ""
            out.append(text[:start])
            end, pieces = _read_phrase(text, start, final)
            if end is None:
                return "".join(out), text[start:]
            out.append(_render_phrase(pieces, self.terms, self.longest))
            text = text[end:]


def filter_highlights(text, phenomenon):
    """Whole-text version of HighlightFilter."""
    f = HighlightFilter(phenomenon)
    return f.feed(text or "") + f.flush()
