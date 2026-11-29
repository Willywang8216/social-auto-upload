"""Text-only branch of the long-form pipeline: article prose -> carousel cards.

A long-form article with no video still has to reach Instagram and Threads, and a
carousel is the carrier. This module plans that deck from the article prose and
then hands every card to the *proven* Teaching renderer
(``myUtils.repurpose.cards.render_card``): palettes, fonts, measured wrapping and
the safe area stay in ``myUtils.repurpose.visuals`` / ``.brand`` / ``.cards``.
There is no second layout engine here, only planning and packaging.

Two properties are load-bearing:

* **Verbatim bodies.** ``plan_slides`` never paraphrases, summarises or invents:
  every non-title card body is a contiguous substring of the input article, so a
  reviewer can always locate the sentence a card came from.
* **No Pillow at import time.** Pillow is imported inside ``render_carousel``
  (transitively, through ``repurpose.cards``) so a host without it can still
  import this module and unit-test the planning logic.
"""
from __future__ import annotations

import contextlib
import re
from pathlib import Path

from myUtils.repurpose.visuals import PALETTES, ROLES

#: Instagram refuses a carousel with more than ten children
#: (``prepared_publishers.publish_instagram_sync``: "Instagram carousel accepts
#: at most ten images"). Redefining the number here would fork the limit.
INSTAGRAM_CAROUSEL_LIMIT = 10

#: ``visuals.card_spec`` pins every still card to 1080 px; the renderer cannot
#: honour another width without reimplementing its layout.
CARD_WIDTH = 1080

#: Title clippings are display labels, not copy: first sentence, cut here.
TITLE_LIMIT = 80

#: Chosen accents, one flat colour per brand. Deliberately few and brand-flat:
#: each brand is the shared Teaching ink/cream pair with a single accent swapped
#: in. No generated art, no gradients, no per-brand layout, nothing invented.
BRAND_ACCENTS = {
    'nw': '#2f6f6b',
    'sw': '#7b4f8f',
    'teaching': '#c0633f',
}

#: Brand -> palette. ``background``/``text``/``muted`` are the exact hex values
#: already in ``visuals.PALETTES``; only ``accent`` is overridden per brand.
#: ``theme`` names the shared ink/cream base that ``render_card`` reads by name.
BRAND_PALETTES: dict[str, dict] = {
    'nw': {'theme': 'cream', **PALETTES['cream'], 'accent': BRAND_ACCENTS['nw']},
    'sw': {'theme': 'ink', **PALETTES['ink'], 'accent': BRAND_ACCENTS['sw']},
    'teaching': {'theme': 'ink', **PALETTES['ink'], 'accent': BRAND_ACCENTS['teaching']},
}

#: Middle cards alternate between stating and illustrating, exactly as the
#: Teaching deck does.
ROLE_CYCLE = ('explanation', 'example')

_SENTENCE_TAIL = re.compile(r'[^.!?。！？…]*[.!?。！？…]+|[^.!?。！？…]+')
_TERMINATORS = '.!?。！？…'


def brand_palette(brand):
    """Return the palette for ``brand`` or raise ``ValueError`` naming the list."""
    if not isinstance(brand, str) or brand not in BRAND_PALETTES:
        raise ValueError(
            'unknown carousel brand: ' + repr(brand) + '; expected one of '
            + ', '.join(sorted(BRAND_PALETTES))
        )
    return dict(BRAND_PALETTES[brand])


def _paragraphs(article_text):
    """Split prose into source blocks without altering a single character.

    Blank-line separated blocks, as ``repurpose.contracts.paragraphs`` does. A
    block is only ever ``strip``-ed at its edges, so what comes back is still a
    contiguous substring of the input. A one-block article that is hard-wrapped
    across lines falls back to its non-empty lines for the same reason.
    """
    blocks = [block.strip() for block in re.split(r'\n\s*\n', article_text.strip()) if block.strip()]
    if len(blocks) <= 1:
        lines = [line.strip() for line in (blocks[0] if blocks else '').splitlines() if line.strip()]
        if len(lines) > 1:
            blocks = lines
    return blocks


def _first_sentence(text):
    """First sentence of ``text`` (or the whole first line when it never ends)."""
    flat = ' '.join(text.split())
    for position, char in enumerate(flat):
        if char not in _TERMINATORS:
            continue
        following = flat[position + 1:position + 2]
        # A CJK terminator ends a sentence on its own; an ASCII one needs the
        # space or end-of-text that a decimal point or an initial never has.
        if not following or following.isspace() or ord(char) > 0x2E80:
            return flat[:position + 1]
    return flat


def _clip(label, limit=TITLE_LIMIT):
    """Clip a display label to ``limit`` characters; content is never rewritten."""
    label = label.strip()
    if len(label) <= limit:
        return label
    clipped = label[:limit]
    cut = max(clipped.rfind(' '), clipped.rfind('　'))
    if cut >= limit // 2:
        clipped = clipped[:cut]
    return clipped.rstrip() + '…'


def _sample(blocks, slots):
    """Keep the first, then evenly sample, then the last; never invent a block."""
    if slots <= 0:
        return []
    if len(blocks) <= slots:
        return list(blocks)
    if slots == 1:
        return [blocks[0]]
    span = len(blocks) - 1
    chosen, seen = [], set()
    for position in range(slots):
        index = (position * span + (slots - 1) // 2) // (slots - 1)
        if index not in seen:
            seen.add(index)
            chosen.append(blocks[index])
    return chosen


#: The most body text that reliably fits one 1080x1350 card at the proven font
#: sizes. Real Notion articles run to single paragraphs of 2000+ characters,
#: and a card whose body will not fit raises RepurposeError('body_overflow')
#: rather than truncating. So the planner has to split *before* rendering.
MAX_BODY_CHARS = 600
_TERMINATORS = ".!?。！？…"


def _split_long(block, limit=MAX_BODY_CHARS):
    """Split one paragraph into consecutive pieces of at most ``limit`` chars.

    Cuts prefer a sentence end, then a space, then a hard cut - every piece is a
    contiguous substring of its paragraph, so the never-paraphrase rule holds.
    """
    text = str(block).strip()
    pieces = []
    while len(text) > limit:
        window = text[:limit]
        cut = max((window.rfind(ch) for ch in _TERMINATORS), default=-1)
        take = cut + 1 if cut >= 0 else 0
        if not take:
            space = window.rfind(" ")
            take = space if space > 0 else limit
        pieces.append(text[:take].strip())
        text = text[take:].strip()
    if text:
        pieces.append(text)
    return [piece for piece in pieces if piece]


def plan_slides(article_text, *, max_slides=8):
    """Turn article prose into an ordered slide list.

    Each slide is ``{'role': ..., 'title': ..., 'body': ...}`` with ``role`` one
    of ``visuals.ROLES``. The first slide is the ``title`` (the article's first
    sentence, clipped), the middle slides alternate ``explanation`` / ``example``
    with one *verbatim* paragraph each, and the last slide is the ``action``
    carrying the article's final paragraph.

    Paragraphs longer than ``MAX_BODY_CHARS`` become continuation slides instead
    of being handed to the renderer, which would refuse them. ``max_slides``
    wins over completeness: it trims continuation pieces, never the title or the
    closing action.

    A single-paragraph article yields only its title card: repeating that
    paragraph as an action body would duplicate text rather than add a step.
    """
    if not isinstance(article_text, str):
        raise ValueError('article_text must be a string')
    if type(max_slides) is not int or max_slides < 1:
        raise ValueError('max_slides must be a positive integer')
    blocks = _paragraphs(article_text)
    if not blocks:
        return []
    slides = [{'role': 'title', 'title': _clip(_first_sentence(blocks[0])), 'body': ''}]
    if len(blocks) < 2 or max_slides < 2:
        return slides

    middle = _sample(blocks[1:-1], max_slides - 2)
    pieces = [piece for block in middle for piece in _split_long(block)]
    action = _split_long(blocks[-1])
    # Earlier pieces of the final paragraph can be ordinary slides; the closing
    # one must stay last so the CTA survives the cap.
    if len(action) > 1:
        pieces.extend(action[:-1])
    room = max_slides - 2
    if len(pieces) > room:
        pieces = pieces[:room]
    for position, piece in enumerate(pieces):
        slides.append({
            'role': ROLE_CYCLE[position % len(ROLE_CYCLE)],
            'title': _clip(_first_sentence(piece)),
            'body': piece,
        })
    slides.append({'role': 'action',
                   'title': _clip(_first_sentence(action[-1])),
                   'body': action[-1]})
    return slides[:max_slides]


def _body_lines(body, limit=160):
    """Present one paragraph as card lines; ``render_card`` re-wraps to width.

    Text-only cards cannot open the KaTeX renderer (its assets are absent on the
    publishing box), so ``$`` is dropped as a delimiter instead of starting a
    formula that would never be measured.
    """
    flat = ' '.join(body.split()).replace('$', '')
    if not flat:
        return []
    lines, current = [], ''
    for piece in (piece.strip() for piece in _SENTENCE_TAIL.findall(flat)):
        if not piece:
            continue
        if current and len(current) + 1 + len(piece) > limit:
            lines.append(current)
            current = piece
        else:
            current = piece if not current else current + ' ' + piece
    if current:
        lines.append(current)
    return lines


def _card_slide(slide):
    """Adapt a planned slide to the renderer's slide shape (``lines``, no ``$``)."""
    if not isinstance(slide, dict) or set(slide) != {'role', 'title', 'body'}:
        raise ValueError('slide must be a dict with exactly role, title and body')
    role, title, body = slide['role'], slide['title'], slide['body']
    if not isinstance(role, str) or role not in ROLES:
        raise ValueError('unknown slide role: ' + repr(role))
    if not isinstance(title, str) or not isinstance(body, str):
        raise ValueError('slide title and body must be strings')
    label = ' '.join(title.split()).replace('$', '').replace('\\', '')
    lines = _body_lines(body)
    if not label and not lines:
        raise ValueError('slide has neither title nor body to render')
    return {'role': role, 'title': label or ' ', 'lines': lines}


@contextlib.contextmanager
def _accent(theme, accent):
    """Lend the brand accent to the shared palette for the duration of a render.

    ``render_card`` reads its colours from ``visuals.PALETTES`` by theme name, so
    swapping that one entry is how a brand accent reaches the proven layout
    without copying it. The mapping is restored in ``finally``; it is
    process-global while a card is being drawn, so rendering is not re-entrant
    with a differently accented brand.
    """
    from myUtils.repurpose import cards as card_renderer
    previous = card_renderer.PALETTES[theme]
    card_renderer.PALETTES[theme] = {**previous, 'accent': accent}
    try:
        yield
    finally:
        card_renderer.PALETTES[theme] = previous


def render_carousel(slides, out_dir, *, brand, video=False, width=CARD_WIDTH):
    """Render planned slides as ordered cards ``01.jpg``, ``02.jpg``, ...

    Drawing is delegated to ``repurpose.cards.render_card`` with a kit from
    ``repurpose.brand.default_kit``; nothing about the layout is reimplemented
    here. Pillow is imported on first use, after the cheap argument checks, so a
    bad brand or an oversized deck fails identically on a host without Pillow.

    ``width`` is accepted for call-site symmetry but must be the renderer's own
    1080 px; another width would silently need a second layout pass.
    ``video=True`` selects the taller 1080x1920 card, matching the deck renderer.
    """
    slides = list(slides) if not isinstance(slides, (str, bytes)) else None
    if slides is None:
        raise ValueError('slides must be an iterable of slide dicts')
    palette = brand_palette(brand)
    if len(slides) > INSTAGRAM_CAROUSEL_LIMIT:
        raise ValueError(
            'Instagram carousel accepts at most ten images (got '
            + str(len(slides)) + ')'
        )
    if type(width) is not int or width != CARD_WIDTH:
        raise ValueError('carousel width is fixed at ' + str(CARD_WIDTH) + ' px by visuals.card_spec')
    if not slides:
        return []
    cards = [_card_slide(slide) for slide in slides]

    from myUtils.repurpose import cards as card_renderer
    from myUtils.repurpose.brand import default_kit

    kit = default_kit(theme=palette['theme'])
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = []
    with _accent(palette['theme'], palette['accent']):
        for index, card in enumerate(cards, 1):
            output = out_dir / f'{index:02d}.jpg'
            # render_card refuses to overwrite; a rerun owns its own card names.
            if output.exists():
                output.unlink()
            card_renderer.render_card(card, index, len(cards), kit, output, video=video)
            paths.append(output)
    return paths


def instagram_carousel(paths):
    """The ordered card paths Instagram will accept as one carousel post.

    Caps the deck at ten images with the publisher's own wording, and refuses an
    empty deck because a carousel needs at least one image.
    """
    ordered = [Path(path) for path in paths]
    if len(ordered) > INSTAGRAM_CAROUSEL_LIMIT:
        raise ValueError(
            'Instagram carousel accepts at most ten images (got '
            + str(len(ordered)) + ')'
        )
    if not ordered:
        raise ValueError('Instagram carousel publish requires at least one image')
    return ordered
