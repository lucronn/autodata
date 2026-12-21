"""Replay a held draft that predates recognition of compact side designations."""

from hashlib import sha256
import json

from . import held_draft, procedure_rewrite_auto as auto
from .article_lifecycle_types import HELD_REWRITE_PROFILE, SOURCE_BOUND_CORRECTION_PROFILE
from .held_rewrite import _verify_held_binding, _verify_rejected_draft
from .procedure_rewrite_sentence_correction import TERRA_SENTENCE_CORRECTION_METHOD
from .workshop_quality import WORDING_LOW


_INVALID = "HELD_PATCH_RECOVERY_INVALID"
_DIRECTION = "REWRITE_DIRECTION_MUTATION"


def verify_compact_parent(cur, article, prior, *, lock=False):
    """Replay the held failure and its validated, two-round wording hold with their original spelling."""
    from .retained_held_patch import _archived_metadata, _verified_candidate

    marker = prior["checkpoint"].get("source_bound_rewrite")
    if (prior["rewrite_profile_version"] != HELD_REWRITE_PROFILE
            or prior["status"] != "dead_letter" or prior["phase"] != "validating"
            or prior["error_code"] != _DIRECTION or prior["retry_count"] != 1
            or not isinstance(marker, dict) or marker.get("prior_rewrite_profile") != SOURCE_BOUND_CORRECTION_PROFILE):
        raise ValueError(_INVALID)
    candidate, attempt = _verified_candidate(cur, prior, lock=lock)
    source = candidate["normalized_source_document"]
    prompt = held_draft.build_held_prompt(source, phrase_guidance=False)
    plan = json.loads(prompt)
    if (plan["prompt_version"] != auto._PROSE_PROMPT_VERSION
            or sha256(prompt.encode()).hexdigest() != attempt["prompt_hash"]
            or candidate["model_metadata"] != _archived_metadata(attempt, plan["prompt_version"])
            or not any(auto._COMPACT_SIDE.search(row["source"]) for row in plan["passages"])):
        raise ValueError(_INVALID)

    # The parent replay validates rights, the stored evidence digest, every successful
    # round and the exact prior candidate. The v5 rejection must also reproduce.
    try:
        with auto.legacy_direction_spelling():
            _verify_held_binding(cur, prior, article)
            _verify_rejected_draft(prior, candidate, attempt)
    except ValueError as error:
        raise ValueError(_INVALID) from error
    parent = cur.execute("""
        SELECT j.error_code, c.model_metadata
        FROM source_fetch_jobs j JOIN canonical_article_revisions c USING (transformation_key)
        WHERE j.source_fetch_job_id=%s
    """, (marker["prior_job_id"],)).fetchone()
    if (not parent or parent["error_code"] != WORDING_LOW
            or parent["model_metadata"].get("transformation_method") != TERRA_SENTENCE_CORRECTION_METHOD
            or len(parent["model_metadata"]["correction_evidence"]["exchanges"]) != 2):
        raise ValueError(_INVALID)
    return candidate, attempt


def select_compact_draft(source, raw, *, prompt_version):
    """Use today's directional and scope checks, leaving only proven source placeholders for review."""
    if prompt_version != auto._PROSE_PROMPT_VERSION or auto._LEGACY_DIRECTION_SPELLING.get():
        raise ValueError(_INVALID)
    plan, options = held_draft._held_options(source, raw, prompt_version=prompt_version)
    auto.check_automatic_introduction(source, raw["introduction"])
    draft, rejected = held_draft._select(
        source, plan, raw["introduction"], options, localize=True, publication_scope=True, pooled=True,
    )
    failures = auto.failed_rewrite_passages(source, draft, prompt_version=prompt_version)
    if (not rejected or rejected & auto.model_legend_paths(source)
            or {row["path"]: row["code"] for row in failures} != dict.fromkeys(rejected, "REWRITE_UNCHANGED")):
        raise ValueError(_INVALID)
    return draft, rejected
