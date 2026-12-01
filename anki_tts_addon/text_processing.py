"""
Text processing utilities for Anki TTS.
Extracts speakable text from Anki card HTML.
"""

import re
import html as html_module
from html.parser import HTMLParser


# Greek letters and math symbols -> spoken forms
SYMBOL_REPLACEMENTS = {
    "\u03c0": "pi",
    "\u03b1": "alpha",
    "\u03b2": "beta",
    "\u03b3": "gamma",
    "\u03b4": "delta",
    "\u03b5": "epsilon",
    "\u03b8": "theta",
    "\u03bb": "lambda",
    "\u03bc": "mu",
    "\u03c3": "sigma",
    "\u03c4": "tau",
    "\u03c6": "phi",
    "\u03c9": "omega",
    "\u00b1": "plus or minus",
    "\u2192": "arrow",
    "\u221e": "infinity",
    "\u2248": "approximately",
    "\u2260": "not equal",
    "\u2264": "less than or equal to",
    "\u2265": "greater than or equal to",
    "\u2211": "sum",
    "\u220f": "product",
    "\u222b": "integral",
    "\u0394": "delta",
    "\u2207": "nabla",
}

_SYMBOL_PATTERN = re.compile(
    "|".join(map(re.escape, SYMBOL_REPLACEMENTS.keys()))
)

SPOKEN_CLOZE_PLACEHOLDER = "bla bla bla"
RENDERED_CLOZE_PLACEHOLDER_PATTERN = re.compile(
    r"\[\s*(?:\.\.\.|\u2026)\s*\]", re.IGNORECASE
)
_RAW_CLOZE_TOKEN = re.compile(r"\{\{c(\d+)::|::|\}\}", re.IGNORECASE)
# Audio/TTS references. Warm-up renders question_text with [anki:play:q:N]
# placeholders; the live reviewer HTML has them replaced by replay-button
# anchors. Both are stripped so the two paths share one cache key.
AV_TAG_PATTERN = re.compile(
    r"\[(?:anki:play:[^\]]*|sound:[^\]]*)\]", re.IGNORECASE
)


def _replace_symbols(text: str) -> str:
    """Replace Greek letters and math symbols with spoken forms."""
    return _SYMBOL_PATTERN.sub(
        lambda m: SYMBOL_REPLACEMENTS[m.group()], text
    )


MAX_SPEAKABLE_LENGTH = 500


def _strip_math(text: str) -> str:
    """Strip MathJax/LaTeX delimiters and their contents from text."""
    if "\\" not in text and "$$" not in text:
        return text
    # \( ... \)  inline MathJax
    text = re.sub(r"\\\(.*?\\\)", "", text, flags=re.DOTALL)
    # \[ ... \]  display MathJax
    text = re.sub(r"\\\[.*?\\\]", "", text, flags=re.DOTALL)
    # $$ ... $$  display LaTeX (strip before single $ to avoid partial match)
    text = re.sub(r"\$\$.*?\$\$", "", text, flags=re.DOTALL)
    # $ ... $  inline LaTeX — only match if content has LaTeX commands (\)
    # This avoids stripping dollar amounts like "$5.00"
    text = re.sub(r"\$(?=[^$]*\\)[^$]+\$", "", text)
    return text


def _raw_cloze_text(content, active_ord, mask):
    """Unwrap nested raw clozes and mask complete active question bodies."""
    if "{{" not in content:
        return content
    out = []
    stack = []
    last = 0
    active_number = None if active_ord is None else str(active_ord + 1)
    for match in _RAW_CLOZE_TOKEN.finditer(content):
        out.append(content[last:match.start()])
        last = match.end()
        number = match.group(1)
        if number is not None:
            hidden = mask and (
                active_number is None or number.lstrip("0") == active_number
            )
            stack.append((len(out), hidden, None))
            out.append(match.group())
        elif not stack:
            out.append(match.group())
        elif match.group() == "::":
            start, hidden, hint = stack[-1]
            if hint is None:
                stack[-1] = start, hidden, len(out)
            out.append(match.group())
        else:
            start, hidden, hint = stack.pop()
            if hidden:
                del out[start:]
                out.append(SPOKEN_CLOZE_PLACEHOLDER)
            else:
                out[start] = ""
                if hint is not None:
                    del out[hint:]

    out.append(content[last:])
    return "".join(out)


# Block boundaries separate spoken words; inline emphasis can split a word.
_BLOCK_TAGS = frozenset(
    "address article aside blockquote br dd div dl dt fieldset figcaption "
    "figure footer h1 h2 h3 h4 h5 h6 header hr li main nav ol p pre section "
    "table td th tr ul".split()
)
_VOID_TAGS = frozenset(
    "area base br col embed hr img input link meta param source track wbr".split()
)


class _Cloze(list):
    """Visible text fragments inside a rendered cloze."""


class _CardHTML(HTMLParser):
    def __init__(self, answer):
        super().__init__(convert_charrefs=True)
        self.answer = answer
        self.awaiting_separator = answer
        self.parts = []
        self.text_div = None
        self.stack = []

    def _sink(self):
        return self.stack[-1][1] if self.stack else self.parts

    def handle_data(self, data):
        sink = self._sink()
        if sink is not None:
            sink.append(data)

    def handle_starttag(self, tag, attrs):
        sink = self._sink()
        if sink is not None:
            attrs = dict(attrs)
            classes = (attrs.get("class") or "").split()
            element_id = attrs.get("id")
            if tag == "hr" and self.awaiting_separator and (element_id or "").lower() == "answer":
                self.parts.clear()
                self.text_div = None
                self.stack.clear()
                self.awaiting_separator = False
                return

            if (
                tag in {"style", "script"}
                or (tag == "a" and "replay-button" in classes)
                or (tag == "div" and ("timer" in classes or element_id == "tags-container"))
            ):
                sink.append(" ")
                sink = None
            else:
                in_cloze = isinstance(sink, _Cloze)
                if tag == "div" and element_id == "text" and self.text_div is None:
                    self.text_div = []
                    sink = self.text_div
                active = "cloze" in classes and "cloze-inactive" not in classes
                if (active or in_cloze) and not self.answer and not isinstance(sink, _Cloze):
                    cloze = _Cloze()
                    sink.append(cloze)
                    sink = cloze
                if tag in _BLOCK_TAGS:
                    sink.append(" ")

        if tag not in _VOID_TAGS:
            self.stack.append((tag, sink))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                if tag in _BLOCK_TAGS:
                    self.handle_data(" ")
                break

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in _VOID_TAGS:
            self.handle_endtag(tag)

    def rendered_text(self):
        parts = self.text_div if self.text_div is not None else self.parts
        text = []
        cloze_indices = []
        for part in parts:
            if isinstance(part, _Cloze):
                cloze_indices.append(len(text))
                part = "".join(part)
            text.append(part)

        # Older templates use class="cloze" for both active and inactive
        # elements. Only a placeholder in a cloze's visible body indicates
        # that Anki has already hidden the answer.
        if not any(RENDERED_CLOZE_PLACEHOLDER_PATTERN.fullmatch(text[i].strip())
                   for i in cloze_indices):
            for i in cloze_indices:
                text[i] = SPOKEN_CLOZE_PLACEHOLDER
        return "".join(text), bool(cloze_indices)


def extract_speakable_text(
    html_str: str,
    strip_question: bool = False,
    active_ord: int = None,
) -> str:
    """
    Extract speakable text from Anki card HTML.

    Args:
        html_str: Raw HTML from card.question() or card.answer()
        strip_question: If True, strip the question portion from an answer.
            Answer HTML includes question + <hr id=answer> + answer content.
        active_ord: 0-indexed card ordinal used to mask raw question clozes.
    """
    if not html_str:
        return ""

    if "<" in html_str:
        parser = _CardHTML(strip_question)
        parser.feed(html_str)
        parser.close()
        content, has_rendered_cloze = parser.rendered_text()
    else:
        content = html_module.unescape(html_str)
        has_rendered_cloze = False

    content = AV_TAG_PATTERN.sub(" ", content)
    content = RENDERED_CLOZE_PLACEHOLDER_PATTERN.sub(SPOKEN_CLOZE_PLACEHOLDER, content)
    content = _raw_cloze_text(
        content, active_ord, mask=not (strip_question or has_rendered_cloze)
    )

    clean = _replace_symbols(_strip_math(content))
    clean = re.sub(r"\s+", " ", clean).strip()

    # Cap length to avoid excessively long readings
    if len(clean) > MAX_SPEAKABLE_LENGTH:
        clean = clean[:MAX_SPEAKABLE_LENGTH - 3].rsplit(" ", 1)[0] + "..."

    return clean
