"""Score editable wording and compile the Workshop reader's block layout.

The normalized source and the validated draft stay immutable. Published
layouts are bound to a specific revision, separate from the model's reply.
"""
from collections import Counter
from copy import deepcopy
import json
import unicodedata

from . import procedure_rewrite_auto as auto
from . import procedure_rewrite_full as full
from .retained_inline_article_links import _exact_label

MIN_PERCENT = 90
WORDING_LOW = "REWRITE_WORDING_BELOW_90"
LAYOUT_LOW = "REWRITE_LAYOUT_BELOW_90"
WORDING_UNSCORABLE = "REWRITE_WORDING_UNSCORABLE"


class QualityHold(ValueError):
    def __init__(self, code, report):
        super().__init__(code)
        self.report = report


def _words(text):
    return auto._ordinary_prose_words(unicodedata.normalize("NFKC", text))


def _phrases(words, size):
    return (tuple(words[i:i + size]) for i in range(len(words) - size + 1))


def _editable_words(original, draft, labels):
    # Exempt only verbatim text required in this slot. An ordinary quotation
    # or a second, unbound occurrence still counts toward overlap.
    quotations = auto._display_control_quotations(original)
    if quotations and quotations == auto._display_control_quotations(draft):
        for text, count in Counter(text for _, text in quotations).items():
            if original.count(text) == draft.count(text) == count:
                original = original.replace(text, " ")
                draft = draft.replace(text, " ")
    for label in labels:
        if _exact_label(original, label) and _exact_label(draft, label):
            original = original.replace(label, " ")
            draft = draft.replace(label, " ")
    return _words(original), _words(draft)


def _phrase_counts(original, draft):
    # Short commands use the longest available phrase. Never cross a
    # step boundary or give extra credit for padding a single passage.
    length = min(len(original), len(draft))
    size = min(3, length)
    return Counter(_phrases(original, size)), Counter(_phrases(draft, size)), length - size + 1


def shared_phrase_count(original, draft):
    left, right = _editable_words(original, draft, ())
    if not left or not right:
        return float("inf")
    source_phrases, draft_phrases, _ = _phrase_counts(left, right)
    return (source_phrases & draft_phrases).total()


def _scored_passages(source, retained_labels):
    # Derive protected safety and label paths from the source alone. A model
    # cannot opt out of comparison by declaring its own retentions.
    prompt = json.loads(auto._encode_automatic_prompt(source, context={}))
    labels = prompt.get("authored_link_labels_by_path", {})
    # Some older publications gained links after source capture. These
    # labels have been checked against both revisions by _bind_links.
    if retained_labels:
        for path, titles in retained_labels.items():
            labels[path] = list(dict.fromkeys([*labels.get(path, []), *titles]))
    for slot in prompt["slots"]:
        if slot["required_action"] != "retain":
            yield slot, labels.get(slot["path"], ())


def _phrase_capacity(text):
    # Even a longer rewrite earns at most the source's phrases. Include
    # protected titles here so the estimate remains an upper bound.
    words = _words(text)
    return max(1, len(words) - 2) if words else 0


def fixed_wording_below_minimum(source, prompt_slots, retained_labels):
    """Reject only if even perfect wording in every free passage would fall short."""
    fixed = {slot["path"]: slot["required_text"] for slot in prompt_slots
             if slot["required_action"] == "rewrite" and "required_text" in slot}
    if not fixed:
        return False
    total = shared = 0
    for slot, labels in _scored_passages(source, retained_labels):
        text = slot["text"]
        required = fixed.get(slot["path"])
        if required is None:
            total += _phrase_capacity(text)
            continue
        original, draft = _editable_words(text, required, labels)
        if original and draft:
            before, after, count = _phrase_counts(original, draft)
            total += count
            # Publication also checks matches across passages. Local matches
            # alone provide a lower bound on the unavoidable overlap.
            shared += (before & after).total()
    return (total - shared) * 100 < MIN_PERCENT * total


def _passage_counts(original, draft, labels):
    left, right = _editable_words(original, draft, labels)
    if not left:
        return Counter(), Counter(), 0
    if not right:
        raise ValueError("REWRITE_SLOT_MISMATCH")
    return _phrase_counts(left, right)


def _wording(source, restored, retained_labels, *, matches=None, reopening=(), failed_passages=None):
    originals, drafts = Counter(), Counter()
    phrases_by_path = {}
    total = 0
    for slot, labels in _scored_passages(source, retained_labels):
        path = slot["path"]
        if path in reopening:
            # Bound the best possible edit. Omit both sides from the pool
            # so even a phrase moved to another passage earns full credit.
            total += _phrase_capacity(slot["text"])
            continue
        before, after, count = _passage_counts(slot["text"], full._get(restored, path), labels)
        if failed_passages is not None and (count - (before & after).total()) * 100 < MIN_PERCENT * count:
            failed_passages.append(path)
        originals.update(before)
        drafts.update(after)
        if matches is not None:
            phrases_by_path[path] = after
        total += count
    # Pool matches to catch text moved between steps. Repeated phrases
    # can match at most as many times as they occur on both sides.
    if matches is not None:
        for path, phrases in phrases_by_path.items():
            if overlap := phrases.keys() & originals.keys():
                matches[path] = overlap
    copied = (originals & drafts).total()
    return max(0, total - copied), total


def wording_overlaps(source, replacements, *, retained_labels=None, reopening=(), failed_passages=None):
    """Score the draft, assuming perfect wording for any passages being reopened."""
    restored = deepcopy(source)
    for row in replacements:
        full._set(restored, row["path"], row["text"])
    matches = {}
    changed, total = _wording(
        source, restored, retained_labels, matches=matches, reopening=reopening, failed_passages=failed_passages,
    )
    return changed, total, matches


def wording_correction_paths(source, replacements, *, retained_labels=None, reopening=(), check_passages=False):
    """Correct local misses even if other steps lift the whole article above the threshold."""
    failed = []
    changed, total, matches = wording_overlaps(
        source, replacements, retained_labels=retained_labels, reopening=reopening,
        failed_passages=failed if check_passages else None,
    )
    return set(matches) if changed * 100 < MIN_PERCENT * total else set(failed)


def _pooled_margin(originals, drafts, counts):
    """Contribution of one choice with all other passages held fixed."""
    before, after, count = counts
    # Both sides can change when a short alternative changes the phrase length.
    shared = sum(
        min(originals[phrase] + before[phrase], drafts[phrase] + after[phrase])
        - min(originals[phrase], drafts[phrase])
        for phrase in before.keys() | after.keys()
    )
    return (100 - MIN_PERCENT) * count - 100 * shared


def _pooled_sweep(choices, originals, drafts, score):
    changed = False
    for options in choices.values():
        current, (before, after, _) = options[0]
        originals.subtract(before)
        drafts.subtract(after)
        # Stable order retains the incumbent on a tie.
        options.sort(key=lambda option: score(option[1]), reverse=True)
        best, (before, after, _) = options[0]
        originals.update(before)
        drafts.update(after)
        if best != current:
            changed = True
    return changed


def _pooled_winners(choices, originals, drafts, fixed_count):
    # Two sweeps keep work linear in the approved text size. The second
    # revisits shared phrases affected by a later step.
    def score(counts):
        return _pooled_margin(originals, drafts, counts)

    for _ in range(2):
        if not _pooled_sweep(choices, originals, drafts, score):
            break
    winners = {}
    total = fixed_count
    for path, options in choices.items():
        winner, (_, _, count) = options[0]
        winners[path] = winner
        total += count
    changed = max(0, total - (originals & drafts).total())
    return winners, 100 * changed - MIN_PERCENT * total


def select_pooled_wording(source, rows, approved, *, retained_labels, joint=False):
    """Improve the local winners using only alternatives that passed the passage checks."""
    selected = {row["path"]: row for row in rows}
    originals, drafts = Counter(), Counter()
    choices = {}
    fixed_count = 0
    for slot, labels in _scored_passages(source, retained_labels):
        path = slot["path"]
        current = selected[path]
        counts = _passage_counts(slot["text"], current["text"], labels)
        originals.update(counts[0])
        drafts.update(counts[1])
        if len(approved.get(path, ())) <= 1:
            fixed_count += counts[2]
        else:
            choices[path] = [(current, counts)]
            for row in approved[path].values():
                if row != current:
                    choices[path].append((row, _passage_counts(slot["text"], row["text"], labels)))

    winners, margin = _pooled_winners(choices, originals, drafts, fixed_count)
    if joint and margin < 0 and len(choices) > 1:
        # If two steps copy one source phrase, changing either alone can
        # leave the full overlap. Penalize every copy for one simultaneous
        # restart, then compare both drafts with the exact publication score.
        source_phrases = {phrase for phrase, count in originals.items() if count > 0}

        def penalize_copies(counts):
            _, after, count = counts
            copies = sum(n for phrase, n in after.items() if phrase in source_phrases)
            return (100 - MIN_PERCENT) * count - 100 * copies

        if _pooled_sweep(choices, originals, drafts, penalize_copies):
            alternative, score = _pooled_winners(choices, originals, drafts, fixed_count)
            if score > margin:
                winners = alternative
    selected.update(winners)
    return [selected[row["path"]] for row in rows]


def _layout(block):
    # Only credit visible content with a dedicated Workshop treatment.
    kind = block["type"]
    if kind == "image":
        return "diagram" if block.get("status") == "available" else ""
    if kind == "table":
        return "grid" if any(block.get("rows", [])) else ""
    if kind in ("ordered_list", "unordered_list"):
        if not block.get("items"):
            return ""
        return "sequence" if kind == "ordered_list" else "checklist"
    if not block.get("text", "").strip():
        return ""
    return {
        "heading": "section", "paragraph": "reading", "callout": "notice",
        "link": "reference", "step": "instruction",
    }.get(kind, "")


def assess_workshop_revision(source, candidate, revision_id, *, retained_labels=None, field_scores=None,
                             check_passages=False):
    blocks = candidate["blocks"]
    original = source["blocks"]
    # Full-prose profiles prepend a server-owned summary. Legacy technical
    # profiles keep the same offsets. The structured reader scores the summary separately.
    intro = len(blocks) == len(original) + 1 and blocks[0]["block_id"].startswith("full-prose:introduction:")
    body = blocks[1:] if intro else blocks
    if len(original) != len(body) or any(
        left["block_id"] != right["block_id"] or left["type"] != right["type"]
        for left, right in zip(original, body)
    ):
        raise ValueError("REWRITE_PROTECTED_MUTATION")
    field_report = {}
    if field_scores is None:
        # Ordered documents keep rich links, nested lists and tables. Score
        # their editable leaves independently as well as across the article.
        failed = [] if check_passages else None
        changed, phrases = _wording(source, {"blocks": body}, retained_labels, failed_passages=failed)
        if failed is not None:
            field_report["passages_below_minimum"] = failed
    else:
        changed = sum(n for n, _ in field_scores.values())
        phrases = sum(count for _, count in field_scores.values())
        field_report["fields_below_minimum"] = [
            path for path, (n, count) in field_scores.items() if n * 100 < MIN_PERCENT * count
        ]
    roles = [_layout(block) for block in body]
    formatted = sum(bool(role) for role in roles)
    report = {
        "version": 1, "revision_id": str(revision_id), "minimum": MIN_PERCENT,
        "new_phrases": changed, "phrases": phrases,
        "formatted": formatted, "blocks": len(body),
        **field_report,
        "layout": (["summary"] if intro else []) + roles,
    }
    report["below_minimum"] = wording_below_minimum(report) or formatted * 100 < MIN_PERCENT * len(body)
    return report


def wording_below_minimum(report):
    return (bool(report.get("fields_below_minimum") or report.get("passages_below_minimum"))
            or report["new_phrases"] * 100 < MIN_PERCENT * report["phrases"])


def require_workshop_revision(source, candidate, revision_id, *, retained_labels=None, field_scores=None,
                              check_passages=False):
    report = assess_workshop_revision(
        source, candidate, revision_id, retained_labels=retained_labels, field_scores=field_scores,
        check_passages=check_passages,
    )
    # Apply the current reference policy to new publications, including
    # recovered drafts. Historical score backfills stay read-only assessments.
    auto.require_preserved_figure_references(source, candidate["blocks"][-report["blocks"]:])
    # A diagram or protected reference cannot establish wording originality.
    if not report["phrases"] and field_scores is None:
        raise QualityHold(WORDING_UNSCORABLE, report)
    if wording_below_minimum(report):
        raise QualityHold(WORDING_LOW, report)
    if not report["blocks"] or report["formatted"] * 100 < MIN_PERCENT * report["blocks"]:
        raise QualityHold(LAYOUT_LOW, report)
    return report
