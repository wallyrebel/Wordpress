#!/usr/bin/env python3
"""Luna extraction -> Luna drafting -> Luna verification -> reconciled WordPress receipt."""
import argparse
import hashlib
import html
import json
import logging
import os
import sys
import time
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from openai import OpenAI
from requests import HTTPError
from ai_rewriter import (rewrite_article, fingerprint, clean_text, check_source_length, editorial_format, word_count,
                         service_notice, MIN_SOURCE_WORDS,
                         validate_publication_article, InsufficientSource, ModelOutputError, PROMPT_VERSION, RewrittenArticle)
from config import load_config
from database import Store
from feed_parser import fetch_feeds_with_raw, enrich_entry, check_reported_score
from image_handler import get_source_image, IMAGE_POLICY_VERSION
from wordpress_api import MediaReviewRequired, WordPressAPI, safe_http_details
from roundups import rewrite_roundup, candidate_group, MIN_ROUNDUP_SOURCE_WORDS
from editorial_safety import restricted_source, event_conflict, official_crime_source, crime_note
from reader_service import source_notice, courtesy_only, reader_link

logger = logging.getLogger(__name__)
MAX_ITEM_MODEL_ATTEMPTS = 2
MAX_IMAGE_ATTEMPTS = 3
IMAGE_RETRY_SECONDS = 1800
SOURCE_RECHECK_SECONDS = 3 * 3600
MIN_FEED_COVERAGE_PERCENT = 90
# A refusal WordPress states outright (bad request, conflict, unsupported file).
DEFINITE_REJECTIONS = (400, 409, 413, 415, 422)

def apply_feed_health(stats):
    """Report isolated source outages without disguising a wider coverage failure."""
    successful = stats.get("feeds_ok", 0)
    failed = stats.get("feeds_failed", 0)
    total = stats.get("feeds_configured", successful + failed)
    if not failed:
        return
    stats["feed_coverage_percent"] = round(100 * successful / total, 2) if total else 0
    stats["feed_coverage_failed"] = not total or successful * 100 < total * MIN_FEED_COVERAGE_PERCENT
    stats["feed_health"] = "failed" if stats["feed_coverage_failed"] else "degraded"
    logger.warning("Feed coverage: %s/%s sources read; %s unavailable after retry. %s",
                   successful, total, failed,
                   "Below the 90% minimum." if stats["feed_coverage_failed"]
                   else "Healthy sources processed; unavailable sources will retry next run.")

def run_exit_code(stats):
    return 1 if stats.get("errors") or stats.get("feed_coverage_failed") else 0

def write_json(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)

def source_key(entry):
    return hashlib.sha256(entry.link.encode()).hexdigest()

def publication_status(article, policy, config, category_ids):
    if (config.publish_mode == "auto" and policy.auto_publish and policy.reuse_allowed
            and policy.publisher and not article.requires_review and category_ids):
        return "publish"
    return "hold"


def reserve_publication(config, stats, store, key, digest, source_urls, feed_hash=''):
    """Persist intent before mutation; verification success is not a write budget."""
    if stats.get('write_reconciliation_required'):
        raise InsufficientSource('Live writes paused until the previous intent is reconciled')
    slots = stats.get('live_publication_slots_reserved', 0)
    if slots >= config.max_new_posts_per_run:
        raise InsufficientSource('Controlled live-write budget reached; continue next scheduled run')
    stats['live_publication_slots_reserved'] = slots + 1
    intent = {'status': 'write_reconciliation_required', 'source_urls': source_urls,
              'source_url': source_urls[0], 'feed_hash': feed_hash,
              'reason': 'Publication intent reserved; reconcile exact source/media/post identities after interruption'}
    store.save(key, digest, intent)
    return intent

def resolve_pending_write(wp, store, item):
    """Settle an interrupted write from WordPress's own records so the next run can continue.

    The server receipt and source-link search are authoritative. A source whose write
    left a post is recorded as published; one that left nothing is held rather than
    retried, so an uncertain write is never blindly recreated. Either way the intent
    is closed: one interrupted request must not stop every later run.
    """
    urls = [url for url in item.get('source_urls') or [] if url]
    server = wp.receipt(item['source_key'])
    post_id = server.get('post_id') if isinstance(server, dict) else None
    if type(post_id) is not int:
        post_id = next((found for found in (wp.find_source_publication(url) for url in urls)
                        if type(found) is int), None)
    record = {key: item[key] for key in ('feed_hash', 'source_url', 'source_urls') if item.get(key)}
    if post_id:
        record.update(status='publish', post_id=post_id,
                      reason='Interrupted write confirmed on WordPress')
    else:
        record.update(status='held', interrupted_write=True,
                      reason='Interrupted write left no post; source held instead of being recreated')
    store.save(item['source_key'], item['content_hash'], record)
    return {'source_key': item['source_key'], 'stage': item.get('stage'), **record}


def checked_publication(wp, receipt, article, expected_content, media_id, image, stats):
    """Check the live page, but never treat a display mismatch as an unwritten post.

    By this point WordPress has returned a receipt for a live post. A theme, cache or
    SEO-plugin difference is reported for an editor; it is not an uncertain write and
    must not pause the publisher.
    """
    from publication_verification import verify_article
    try:
        return verify_article(wp, receipt, article, expected_content, media_id, image)
    except Exception as exc:
        stats['verification_warnings'] = stats.get('verification_warnings', 0) + 1
        detail = str(exc)[:200] if type(exc) is ValueError else type(exc).__name__
        logger.warning('Published post %s needs a display check: %s', receipt.get('post_id'), detail)
        return {'verified': False, 'post_id': receipt.get('post_id'), 'url': receipt.get('url'),
                'issue': detail}


def processing_priority(item, config):
    """Time-sensitive notices, then full articles, then short briefs; oldest first in each.

    Oldest-first lets every item have its turn before it ages out of the feed window.
    """
    entry = item[0]
    if service_notice(entry.content):
        tier = 0
    elif config.policy(entry.feed_url).allow_scrape or word_count(entry.content) >= MIN_SOURCE_WORDS:
        tier = 1
    elif editorial_format(entry.content) == 'brief':
        tier = 2
    else:
        tier = 3
    return (tier, entry.published or entry.updated or datetime.max.replace(tzinfo=timezone.utc))


class PreviewMismatch(ValueError):
    pass


def reviewed_article(directory, key, entry, digest, original_hash, image):
    path = Path(directory) / "review" / (key + ".json")
    if not path.is_file():
        raise PreviewMismatch("No reviewed article for this source URL")
    record = json.loads(path.read_text(encoding="utf-8"))
    if (record.get("status") != "preview" or record.get("source_url") != entry.link
            or record.get("feed_url") != entry.feed_url or record.get("content_hash") != digest
            or record.get("feed_hash") != original_hash or record.get("source_text") != clean_text(entry.content)):
        raise PreviewMismatch("Source, policy or reviewed version changed")
    if image:
        current = hashlib.sha256(Path(image.path).read_bytes()).hexdigest()
        if (record.get("media_reconciliation") or {}).get("sha256") != current:
            raise PreviewMismatch("Source image changed since the authenticated preview")
    elif record.get("image"):
        raise PreviewMismatch("Reviewed featured image is no longer available")
    article = RewrittenArticle(**record["article"])
    if article.requires_review or article.review_reasons:
        raise PreviewMismatch("The preview still requires editorial review")
    validate_publication_article(article)
    return article


def run_feed_processing(config, dry_run=False, limit=None, client=None, wp=None, authenticated_preview=False,
                        only_source_url=None, reviewed_directory=None):
    if reviewed_directory and (not only_source_url or dry_run):
        raise ValueError("Releasing a preview requires live mode and one exact source URL")
    started = time.monotonic()
    stats = {"created": 0, "previews": 0, "held": 0, "skipped": 0, "errors": 0,
             "duplicates": 0, "source_updates": 0, "model_attempts": 0,
             "reasons": {}, "model_attempt_budget": limit or config.max_posts_per_run,
             "max_run_seconds": config.max_run_seconds, "feeds_configured": len(config.rss_feeds)}
    stats['publication_mode'] = 'authenticated-preview' if authenticated_preview else 'offline-preview' if dry_run else 'live'
    if only_source_url:
        stats['scoped_source_url'] = only_source_url
    stats['daily_goal'] = config.daily_article_goal
    stats['max_new_posts_per_run'] = config.max_new_posts_per_run
    stats['live_publication_slots_reserved'] = 0
    stats['live_article_write_attempts'] = 0
    store = Store(config.database_path) if not dry_run else None
    client = client or OpenAI(api_key=config.openai_api_key, timeout=90, max_retries=2)
    wp = wp or (None if dry_run and not authenticated_preview else WordPressAPI(
        config.wp_url, config.wp_username, config.wp_app_password,
        media_receipt_dir=Path(config.review_dir)/'media'))
    outcomes = []
    setup_stage = 'WordPress health check'
    def observe(entry, status, reason="", cached=False):
        item = {"source_url": entry.link, "feed_url": entry.feed_url, "title": entry.title,
                "publisher": entry.publisher, "status": status, "reason": reason, "cached": cached}
        outcomes.append(item)
        detail = stats.setdefault("feeds", {}).setdefault(entry.feed_url, {})
        counts = detail.setdefault("outcomes", {})
        counts[status] = counts.get(status, 0) + 1
        if status not in ("publish", "preview", "duplicate"):
            stats["attention_required"] = stats.get("attention_required", 0) + 1
            # Persist a readable record even when the run restored only the DB cache.
            if cached:
                write_json(Path(config.review_dir) / (source_key(entry) + ".json"), item)
    try:
        if wp:
            wp.test_connection()  # Fail before model spending if companion is missing.
            setup_stage = 'authenticated all-status coverage reconciliation'
            stats['reconciliation'] = wp.reconcile(config.daily_article_goal, config.reconciliation_anchor_ids)
            stats['daily_before'] = stats['reconciliation']['daily']
            write_json(Path(config.review_dir) / 'reconciliation-before.json', stats['reconciliation'])
            setup_stage = 'authenticated all-status media identity preflight'
            stats['supported_media_statuses'] = wp.media_statuses()
            wp.media_identity('msn-image-'+'0'*64)  # permission/lookup probe only; no asset creation
            pending = store.pending_writes() if store else []
            if pending:
                if only_source_url:
                    setup_stage = 'outstanding publication intents require full scheduled reconciliation'
                    raise RuntimeError(setup_stage)
                # Previously one interrupted request paused every later run until someone
                # edited the cached database by hand. Settle it from the server instead.
                setup_stage = 'pending source/media/post outcome reconciliation'
                resolved = [resolve_pending_write(wp, store, item) for item in pending]
                stats['pending_writes_resolved'] = len(resolved)
                stats['pending_writes_confirmed_published'] = sum(r['status'] == 'publish' for r in resolved)
                write_json(Path(config.review_dir) / 'pending-write-reconciliation.json', resolved)
                logger.warning('Settled %s interrupted write(s) from WordPress records; %s confirmed published.',
                               len(resolved), stats['pending_writes_confirmed_published'])
        setup_stage = 'configured source feed read'
        entries = fetch_feeds_with_raw(config.rss_feeds, config.max_entries_per_feed,
                                       config.max_age_hours, stats)
        if only_source_url:
            # Select only an item actually discovered in the approved, current feeds.
            # A recovery URL is never used as a network destination.
            entries = [item for item in entries if item[0].link == only_source_url]
            if not entries:
                setup_stage = 'requested story absent from eligible configured feeds'
                raise ValueError(setup_stage)
        # A fixed feed-list order let earlier busy sources starve later sources.
        entries.sort(key=lambda item: processing_priority(item, config))
        roundup_possible = sum(35 <= word_count(e.content) < 180 and editorial_format(e.content) == 'roundup'
                               for e,_ in entries) >= 3
        seen = set()
        attempted = 0
        feed_attempts = {}
        roundup_candidates = []
        for entry, raw in entries:
            if stats.get('write_reconciliation_required'):
                stats['deferred'] = stats.get('deferred', 0) + 1
                observe(entry, 'deferred', 'Live writes paused: reconcile the previous source/media/post intent first')
                continue
            key = source_key(entry)
            if key in seen:
                observe(entry, "duplicate", "Repeated source URL in this run")
                continue
            seen.add(key)
            policy = config.policy(entry.feed_url)
            policy = replace(policy, publisher=policy.publisher or entry.publisher,
                image_credit=policy.image_credit or ("Source: " + (policy.publisher or entry.publisher)))
            original_hash = fingerprint(entry.title, entry.content + json.dumps(raw, sort_keys=True, default=str)
                + PROMPT_VERSION + IMAGE_POLICY_VERSION + config.extraction_model + config.drafting_model
                + json.dumps(asdict(policy), sort_keys=True) + json.dumps(config.category_ids, sort_keys=True))
            prior = {}
            item_attempts = 0
            image_attempts = 0
            correction_feedback = ""
            stage = "publication receipt and cache"
            receipt = None
            if wp:
                wp.last_media_receipt = None
            mutation_started = False
            record = {}
            image = None
            media_id = 0
            digest = original_hash
            try:
                cached = store.get(key) if store else None
                if cached and (cached.get("feed_hash") == original_hash or cached.get("interrupted_write")):
                    item_attempts = cached.get("model_attempts", 0)
                    image_attempts = cached.get("image_attempts", 0)
                    correction_feedback = cached.get("reason", "")
                    retry_model = cached.get("status") == "retry_pending" and item_attempts < MAX_ITEM_MODEL_ATTEMPTS
                    retry_image = (cached.get("status") == "image_retry_pending"
                                   and image_attempts < MAX_IMAGE_ATTEMPTS
                                   and time.time() >= cached.get("retry_after", 0))
                    retry_source = cached.get("status") == "source_retry_pending" and time.time() >= cached.get("retry_after", 0)
                    reviewed_retry = (reviewed_directory and not cached.get("interrupted_write")
                                      and cached.get("status") in ("held", "retry_pending")
                                      and correction_feedback.startswith(("Factual verification failed:", "Numeric tokens absent from source:",
                                                                        "Existing or uncertain event coverage; preserve existing post for editorial review; post IDs ")))
                    if not any((retry_model, retry_image, retry_source, reviewed_retry)):
                        stats["duplicates"] += 1
                        if cached.get("status") in ("held", "source_update", "image_retry_pending", "retry_pending", "source_retry_pending"):
                            stats["cached_holds"] = stats.get("cached_holds", 0) + 1
                            observe(entry, cached["status"], correction_feedback or "Previously held; source or configuration must change", True)
                        else:
                            observe(entry, "duplicate", "Already processed")
                        continue
                prior = wp.receipt(key) if wp else {}
                # Legacy receipt is adopted server-side, without republishing old stories.
                legacy_id = store.legacy_post(entry.guid) if store and not prior.get("post_id") else None
                if legacy_id:
                    stage = "legacy source enrichment"
                    entry = enrich_entry(entry, policy, raw)
                    digest = fingerprint(entry.title, entry.content)
                    store.save(key, digest, {'status': 'write_reconciliation_required',
                        'source_urls': [entry.link], 'source_url': entry.link,
                        'feed_hash': original_hash, 'adopt_post_id': legacy_id})
                    mutation_started = True
                    receipt = wp.upsert({"source_key": key, "content_hash": digest,
                        "source_url": entry.link, "adopt_post_id": legacy_id})
                    store.save(key, digest, {**receipt, "feed_hash": original_hash})
                    stats["duplicates"] += 1
                    observe(entry, "duplicate", "Adopted existing publication")
                    continue
                # Unknown reuse permissions create a local editorial queue, no model spend.
                if not policy.reuse_allowed:
                    write_json(Path(config.review_dir) / (key + ".json"),
                        {"status": "source_policy_needed", "source_url": entry.link,
                         "feed_url": entry.feed_url, "title": entry.title})
                    stats["skipped"] += 1
                    observe(entry, "held", "Source reuse is disabled")
                    continue
                if time.monotonic() - started >= config.max_run_seconds:
                    stats["time_budget_reached"] = True
                    stats["deferred"] = stats.get("deferred", 0) + 1
                    observe(entry, "deferred", "Run time budget reached; retry next run")
                    continue
                stage = "source article enrichment"
                try:
                    entry = enrich_entry(entry, policy, raw)
                except HTTPError as exc:
                    if exc.response is None or exc.response.status_code not in (403, 404, 410):
                        raise
                    code = exc.response.status_code
                    reason = f"Original article unavailable (HTTP {code}); recheck in three hours"
                    hold = {"status": "source_retry_pending", "source_url": entry.link,
                            "stage": stage, "http_status": code, "reason": reason,
                            "feed_hash": original_hash, "retry_after": time.time() + SOURCE_RECHECK_SECONDS,
                            "receipt": None, "media_id": 0, "reconcile_before_retry": False}
                    write_json(Path(config.review_dir) / (key + ".json"), hold)
                    if store:
                        store.save(key, original_hash, hold)
                    stats["held"] += 1
                    observe(entry, "source_retry_pending", reason)
                    continue
                check_reported_score(entry)
                # Arrest and crime reports publish only when the agency itself is the source.
                crime_ok = official_crime_source(policy.publisher)
                if restricted_source(entry.title + ' ' + entry.content, crime_ok):
                    raise InsufficientSource('Allegation or private-sensitive source requires separate editorial approval')
                digest = fingerprint(entry.title, entry.content)
                if digest in prior.get("versions", {}):
                    if store:
                        store.save(key, digest, {**prior["versions"][digest], "feed_hash": original_hash})
                    stats["duplicates"] += 1
                    observe(entry, "duplicate", "WordPress receipt confirms this source version")
                    continue
                if prior.get("post_id"):
                    stats["held"] += 1
                    stats["source_updates"] += 1
                    write_json(Path(config.review_dir) / (key + ".json"),
                        {"status": "source_update", "source_url": entry.link,
                         "original_post_id": prior["post_id"], "source_text": clean_text(entry.content)})
                    # Previously these same updates consumed every run's budget and
                    # were never cached, permanently starving unpublished stories.
                    if store:
                        store.save(key, digest, {"status": "source_update",
                            "post_id": prior["post_id"], "feed_hash": original_hash,
                            "reason": "Published source changed; editorial update required"})
                    observe(entry, "source_update", "Published source changed; editorial update required")
                    continue
                # Thin sources must not consume images/model budget and hide better items.
                stage = "source quality gate"
                if source_notice(entry.title, entry.content):
                    raise InsufficientSource("Source is an access notice or empty media placeholder")
                format = editorial_format(entry.content)
                if format == "roundup":
                    if word_count(entry.content) >= 35 and policy.auto_publish:
                        roundup_candidates.append((entry, raw, policy, original_hash, digest))
                        continue
                    raise InsufficientSource("Fewer than 35 source words; too thin to publish")
                if format == "full":
                    check_source_length(entry.content)
                if not dry_run and stats['live_publication_slots_reserved'] >= config.max_new_posts_per_run:
                    stats['deferred'] = stats.get('deferred', 0) + 1
                    observe(entry, 'deferred', 'Controlled per-run publication limit reached; continue next scheduled run')
                    continue
                total_budget = limit or config.max_posts_per_run
                # Reserve one bounded pipeline for combining useful smaller items.
                standalone_budget = max(1, total_budget - int(roundup_possible))
                if attempted >= standalone_budget:
                    stats["budget_reached"] = True
                    stats["deferred"] = stats.get("deferred", 0) + 1
                    observe(entry, "deferred", "Run model-attempt budget reached; retry next run")
                    continue
                if feed_attempts.get(entry.feed_url, 0) >= config.max_entries_per_feed:
                    stats["deferred"] = stats.get("deferred", 0) + 1
                    observe(entry, "deferred", "Per-feed model-attempt budget reached; retry next run")
                    continue
                if wp and wp.find_source_publication(entry.link):
                    stats['duplicates'] += 1
                    observe(entry, 'duplicate', 'Source already linked by existing coverage in a supported post status')
                    continue
                image_attempts += 1
                stage = "source image selection"
                image = get_source_image(raw, policy, config.image_dir)
                if not image and format != 'brief':
                    raise InsufficientSource("No eligible featured image (minimum 600px wide and 400px high)")
                # Limit paid model attempts, not deduplication, source updates or
                # missing-image checks. All publication checks still apply.
                article = reviewed_article(reviewed_directory, key, entry, digest, original_hash, image) if reviewed_directory else None
                while article is None:
                    stage = "article generation and verification"
                    attempted += 1
                    item_attempts += 1
                    stats["model_attempts"] = attempted
                    feed_attempts[entry.feed_url] = feed_attempts.get(entry.feed_url, 0) + 1
                    try:
                        article = rewrite_article(entry.title, entry.content, entry.link, client,
                            extraction_model=config.extraction_model, drafting_model=config.drafting_model,
                            publisher=policy.publisher,
                            source_date=(entry.published or entry.updated).isoformat(),
                            approved_primary_source=policy.reuse_allowed and policy.auto_publish,
                            correction_feedback=correction_feedback, format=format,
                            crime_reports_allowed=crime_ok)
                        break
                    except (ModelOutputError, InsufficientSource) as exc:
                        repairable = isinstance(exc, ModelOutputError) or str(exc) == "Missing central facts"
                        if (not repairable or item_attempts >= MAX_ITEM_MODEL_ATTEMPTS
                                or attempted >= standalone_budget
                                or feed_attempts[entry.feed_url] >= config.max_entries_per_feed
                                or time.monotonic() - started >= config.max_run_seconds):
                            raise
                        correction_feedback = str(exc)
                        stats["repair_attempts"] = stats.get("repair_attempts", 0) + 1
                if policy.category:
                    article = replace(article, category=policy.category)
                validate_publication_article(article)
                if source_notice(article.headline, article.body):
                    raise InsufficientSource("Article describes an access notice")
                if format == 'brief' and courtesy_only(article.headline, article.body):
                    raise InsufficientSource("Courtesy item needs additional local reporting")
                if not image and not article.evidence.get('extraction', {}).get('public_service'):
                    # The site accepts a photo-free post only for a public-service notice.
                    # Hold here instead of letting the server refuse a started write.
                    raise InsufficientSource('Short article has no eligible featured image and is not a public-service notice')
                if wp:
                    stage = "reviewed headline cross-source event matching"
                    conflict = event_conflict(wp, entry, client, config.extraction_model, article.headline)
                    if conflict:
                        raise InsufficientSource(conflict['reason'] + '; post IDs ' + ','.join(map(str, conflict['post_ids'])))
                record = {"status": "preview", "source_url": entry.link, "feed_url": entry.feed_url,
                          "content_hash": digest, "feed_hash": original_hash, "source_text": clean_text(entry.content),
                          "article": asdict(article), 'image': asdict(image) if image else None}
                guide = reader_link(config.wp_url, article.headline, article.body)
                record["reader_guide"] = guide
                if wp and image:
                    stage = "read-only featured image reconciliation"
                    try:
                        record['media_reconciliation'] = wp.preview_media(image)
                    except MediaReviewRequired as exc:
                        reason = f"{exc}. Attachment {exc.media_id} requires editorial review."
                        record.update(status="held", reasons=[reason], media_reconciliation={
                            "existing_media_id": exc.media_id, "writes": 0, "eligible": False})
                        write_json(Path(config.review_dir) / (key + ".json"), record)
                        if store:
                            store.save(key, digest, {'status': 'held', 'feed_hash': original_hash,
                                       'reason': reason, 'media_reconciliation': record['media_reconciliation']})
                        stats["held"] += 1
                        observe(entry, "held", reason)
                        continue
                write_json(Path(config.review_dir) / (key + ".json"), record)
                if dry_run:
                    if wp:
                        duplicate = wp.find_duplicate_headline(article.headline)
                        if duplicate:
                            observe(entry, 'duplicate', 'Headline already exists; post ID '+str(duplicate))
                            stats['duplicates'] += 1
                            continue
                    stats["previews"] += 1
                    stats[format + '_previews'] = stats.get(format + '_previews',0)+1
                    observe(entry, "preview")
                    continue
                if article.requires_review or not policy.auto_publish:
                    record["status"] = "held"
                    record["reasons"] = article.review_reasons or ["Source not enabled for automatic publishing"]
                    write_json(Path(config.review_dir) / (key + ".json"), record)
                    if store:
                        store.save(key, digest, {"status":"held", "feed_hash":original_hash,
                            "reason": "; ".join(record["reasons"]), "model_attempts": item_attempts})
                    stats["held"] += 1
                    observe(entry, "held", "; ".join(record["reasons"]))
                    continue
                stage = "duplicate headline check"
                # Refresh other producers' output immediately before any media/taxonomy write.
                wp.reconcile(config.daily_article_goal, config.reconciliation_anchor_ids)
                if wp.find_source_publication(entry.link) or event_conflict(wp, entry, client, config.extraction_model, article.headline):
                    raise InsufficientSource('Coverage appeared during preparation; reconcile before publication')
                duplicate = wp.find_duplicate_headline(article.headline)
                if duplicate:
                    record.update(status="duplicate", duplicate_post_id=duplicate)
                    write_json(Path(config.review_dir) / (key + ".json"), record)
                    store.save(key, digest, {"status": "duplicate", "post_id": duplicate,
                        "feed_hash": original_hash, "reason": "Exact headline already published"})
                    stats["duplicates"] += 1
                    observe(entry, "duplicate", "Exact headline already published")
                    continue
                stage = "WordPress category and tags"
                reserve_publication(config, stats, store, key, digest, [entry.link], original_hash)
                mutation_started = True
                category_ids, tag_ids = wp.taxonomy(article.category, article.tags, config.category_ids)
                status = publication_status(article, policy, config, category_ids)
                if status != "publish" or not tag_ids:
                    record["status"] = "held"
                    record["reasons"] = article.review_reasons + ([] if category_ids else ["Category mapping needed"]) + ([] if tag_ids else ["No supported tags"])
                    write_json(Path(config.review_dir) / (key + ".json"), record)
                    if store:
                        store.save(key, digest, {"status":"held", "feed_hash":original_hash,
                            "reason": "; ".join(record["reasons"]), "model_attempts": item_attempts})
                    stats["held"] += 1
                    observe(entry, "held", "; ".join(record["reasons"]))
                    continue
                stage = "WordPress featured image upload"
                media_id = wp.upload_media(image, article.headline) if image else 0
                if image and not media_id:
                    raise ValueError("Featured image upload failed")
                publisher = policy.publisher or "original source"
                source_line = crime_note(article) + guide + '<p class="news-source">Source: <a href="' + html.escape(
                    entry.link, quote=True) + '">' + html.escape(publisher) + "</a>.</p>"
                stage = "WordPress article publication"
                stats['live_article_write_attempts'] += 1
                receipt = wp.upsert({
                    "source_key": key, "content_hash": digest, "source_url": entry.link,
                    "title": article.headline, "content": article.body + source_line,
                    "excerpt": article.excerpt, "status": status,
                    "categories": category_ids, "tags": tag_ids, "featured_media": media_id,
                    "review_reasons": article.review_reasons + ([] if category_ids else ["Category mapping needed"]),
                    "source_published": (entry.published or entry.updated).isoformat(),
                    "evidence": article.evidence})
                stage = "publication receipt persistence"
                store.save(key, digest, {**receipt, 'status': 'write_reconciliation_required',
                    'source_urls': [entry.link], 'source_url': entry.link, 'receipt': receipt,
                    'media_id': media_id, 'feed_hash': original_hash})
                record["status"], record["receipt"] = 'published_unverified', receipt
                write_json(Path(config.review_dir) / (key + ".json"), record)
                stage = 'independent public verification'
                record['public_verification'] = checked_publication(
                    wp, receipt, article, article.body + source_line, media_id, image, stats)
                record['status'] = 'publish'
                write_json(Path(config.review_dir) / (key + '.json'), record)
                store.save(key, digest, {**receipt, 'feed_hash': original_hash})
                stats["created"] += 1
                stats[format + '_created'] = stats.get(format + '_created',0)+1
                observe(entry, "publish")
            except InsufficientSource as exc:
                stats["skipped"] += 1
                reason = str(exc)
                stats["reasons"][reason] = stats["reasons"].get(reason, 0) + 1
                write_json(Path(config.review_dir) / (key + ".json"),
                    {"status": "insufficient_source", "source_url": entry.link, "reason": str(exc)})
                # Rejections can be reconsidered when the source, image or prompt changes.
                if store:
                    image_retry = reason.startswith("No eligible featured image") and image_attempts < MAX_IMAGE_ATTEMPTS
                    model_retry = reason == "Missing central facts" and item_attempts < MAX_ITEM_MODEL_ATTEMPTS
                    store.save(key, original_hash, {"status": "image_retry_pending" if image_retry else "retry_pending" if model_retry else "held",
                        "feed_hash":original_hash, "reason":reason, "model_attempts":item_attempts,
                        "image_attempts":image_attempts, "retry_after":time.time() + IMAGE_RETRY_SECONDS})
                observe(entry, "insufficient_source", reason)
            except PreviewMismatch as exc:
                stats["held"] += 1
                reason = str(exc)
                stats["reasons"][reason] = stats["reasons"].get(reason, 0) + 1
                observe(entry, "preview_changed", reason)
            except ModelOutputError as exc:
                stats["held"] += 1
                reason = str(exc)
                stats["reasons"][reason] = stats["reasons"].get(reason, 0) + 1
                write_json(Path(config.review_dir) / (key + ".json"),
                    {"status":"validation_failed", "source_url":entry.link, "reason":str(exc)})
                if store:
                    store.save(key, original_hash, {"status":"retry_pending" if item_attempts < MAX_ITEM_MODEL_ATTEMPTS else "held",
                        "feed_hash":original_hash, "reason":reason, "model_attempts":item_attempts})
                observe(entry, "validation_failed", reason)
            except Exception as exc:
                stats["errors"] += 1
                # Never include HTTP request objects/headers or keys in logs.
                details = safe_http_details(exc)
                reason = stage + ": " + type(exc).__name__
                if details:
                    reason += " HTTP " + str(details["http_status"])
                    if details.get("api_error_code"):
                        reason += " (" + details["api_error_code"] + ")"
                logger.error("Item held; source=%s error=%s", key[:12], reason)
                if mutation_started and details.get('http_status') in DEFINITE_REJECTIONS:
                    # WordPress answered and refused this item: nothing was written and
                    # nothing is uncertain, so hold it and keep publishing the others.
                    stats['write_rejections'] = stats.get('write_rejections', 0) + 1
                    store.save(key, digest, {'status': 'held', 'interrupted_write': True,
                        'feed_hash': original_hash, 'reason': reason, 'source_url': entry.link})
                elif mutation_started:
                    stats['write_reconciliation_required'] = True
                    pending = {'status': 'write_reconciliation_required', 'source_urls': [entry.link],
                               'source_url': entry.link, 'feed_hash': original_hash, 'receipt': receipt,
                               'media_id': media_id, 'stage': stage, 'reason': reason,
                               'image': asdict(image) if image else None}
                    media_receipt = getattr(wp, 'last_media_receipt', None)
                    if isinstance(media_receipt, dict):
                        pending['media_identity'] = media_receipt
                        record['media_identity'] = media_receipt
                    store.save(key, digest, pending)
                record.update(status='error', source_url=entry.link, stage=stage,
                              error_type=type(exc).__name__, receipt=receipt, media_id=media_id,
                              source_key=key, content_hash=digest, reconcile_before_retry=mutation_started,
                              **details)
                write_json(Path(config.review_dir) / (key + ".json"),
                           record)
                observe(entry, "error", reason)
        if roundup_candidates:
            run_roundup(config, roundup_candidates, stats, started, dry_run, client, wp, store, observe)
        apply_feed_health(stats)
        return stats
    except Exception as exc:
        stats['errors'] += 1
        stats['fatal_error'] = {'stage': setup_stage, 'error_type': type(exc).__name__, **safe_http_details(exc)}
        return stats
    finally:
        if wp:
            usage = getattr(wp, 'event_check_usage', None)
            if isinstance(usage, list):
                stats['event_comparison_usage'] = usage
            try:
                reconciled = wp.reconcile(config.daily_article_goal, config.reconciliation_anchor_ids)
                stats['daily_after'] = reconciled['daily']
                write_json(Path(config.review_dir) / 'reconciliation-after.json', reconciled)
                stats['daily_shortfall'] = reconciled['daily']['remaining']
                stats['shortfall_action'] = ('Continue on the next hourly run; inspect holds, source freshness and deferred items. Never bypass evidence or add filler.'
                                            if stats['daily_shortfall'] else 'Daily goal met; further publication still requires distinct useful verified material.')
                if stats.get('write_reconciliation_required'):
                    stats['shortfall_action'] = 'A write was interrupted, so the rest of this run was deferred. The next run settles it from WordPress records automatically and continues; the source is never recreated blindly.'
            except Exception as exc:
                stats['errors'] += 1
                stats['daily_accounting_error'] = type(exc).__name__
        stats["elapsed_seconds"] = round(time.monotonic() - started, 2)
        if store:
            store.close()
        write_json(Path(config.review_dir) / "run-summary.json", stats)
        write_json(Path(config.review_dir) / "run-items.json", outcomes)
        logger.info("Run summary: %s", json.dumps(stats))


def run_roundup(config, candidates, stats, started, dry_run, client, wp, store, observe):
    """Combine smaller items, with durable per-source deduplication and a shared budget."""
    selected = []
    sources = []
    key = None
    reported = set()
    receipt = None
    mutation_started = False
    record = {}
    digest = ''
    def report(entry,status,reason):
        reported.add(source_key(entry))
        observe(entry,status,reason)
    try:
        if stats['model_attempts'] >= stats['model_attempt_budget'] or time.monotonic()-started >= config.max_run_seconds:
            raise InsufficientSource('Roundup deferred until next run: processing budget reached')
        if stats.get('write_reconciliation_required'):
            raise InsufficientSource('Roundup paused until the previous write is reconciled')
        if not dry_run and stats.get('live_publication_slots_reserved', 0) >= config.max_new_posts_per_run:
            raise InsufficientSource('Roundup deferred: controlled per-run publication limit reached')
        # Prefer enough factual material; cap each feed's contribution for source diversity.
        groups = {}
        for item in candidates:
            group = candidate_group(item[0],item[2])
            if group:
                groups.setdefault(group,[]).append(item)
        pools = [items for items in groups.values() if len(items) >= 3]
        if not pools:
            raise InsufficientSource('Roundup waiting for three compatible non-sensitive items')
        pool = max(pools,key=lambda items:sum(sorted((word_count(i[0].content) for i in items),reverse=True)[:6]))
        counts = {}
        for item in sorted(pool, key=lambda c: (-word_count(c[0].content), c[0].link)):
            if time.monotonic()-started >= config.max_run_seconds:
                raise InsufficientSource('Roundup deferred until next run: processing budget reached')
            entry, raw, policy, original_hash, digest = item
            if counts.get(entry.feed_url,0) >= 2:
                continue
            if wp:
                # Recover coverage even if a runner died between publishing a roundup
                # and recording all member receipts, or the local DB was lost.
                covered = wp.find_source_publication(entry.link)
                if covered:
                    stats['duplicates'] += 1
                    report(entry,'duplicate','Source already included in a published story or briefing')
                    continue
            selected.append(item)
            counts[entry.feed_url] = counts.get(entry.feed_url,0)+1
            sources.append({'source_id':source_key(entry),'url':entry.link,'title':entry.title,
                'publisher':policy.publisher,'source_date':(entry.published or entry.updated).isoformat(),
                'approved_primary_source':policy.reuse_allowed and policy.auto_publish,
                'text':clean_text(entry.content)})
            if len(selected) == 6:
                break
        if len(selected) < 3 or sum(word_count(s['text']) for s in sources) < MIN_ROUNDUP_SOURCE_WORDS:
            raise InsufficientSource(f'Roundup waiting for at least three useful items and {MIN_ROUNDUP_SOURCE_WORDS} source words')
        key = hashlib.sha256(('roundup:'+','.join(sorted(s['source_id'] for s in sources))).encode()).hexdigest()
        stats['model_attempts'] += 1
        stats['roundup_attempts'] = stats.get('roundup_attempts',0)+1
        article = rewrite_roundup(sources,client,config.extraction_model,config.drafting_model)
        validate_publication_article(article)
        used = {s['source_id'] for s in article.evidence['sources']}
        included = [item for item in selected if source_key(item[0]) in used]
        if wp:
            for entry, *_ in included:
                conflict = event_conflict(wp, entry, client, config.extraction_model)
                if conflict:
                    raise InsufficientSource(conflict['reason'])
        record = {'status':'preview','article':asdict(article),'source_urls':[s['url'] for s in article.evidence['sources']]}
        image = next((found for _,raw,policy,_,_ in included
                      if (found := get_source_image(raw,policy,config.image_dir))),None)
        record['image'] = asdict(image) if image else None
        if wp and image:
            try:
                record['media_reconciliation'] = wp.preview_media(image)
            except MediaReviewRequired as exc:
                raise InsufficientSource(f'{exc}. Attachment {exc.media_id} requires editorial review.') from exc
        write_json(Path(config.review_dir)/(key+'.json'),record)
        if dry_run:
            if wp and wp.find_duplicate_headline(article.headline):
                raise InsufficientSource('Briefing headline already exists in a supported post status')
            stats['previews'] += 1
            stats['roundup_previews'] = stats.get('roundup_previews',0)+1
            for entry,*_ in included:
                report(entry,'preview','Included in verified multi-source briefing')
            return
        wp.reconcile(config.daily_article_goal, config.reconciliation_anchor_ids)
        if any(wp.find_source_publication(item[0].link) or event_conflict(wp, item[0], client, config.extraction_model)
               for item in included):
            raise InsufficientSource('Briefing source/event already covered; preserve existing posts')
        if wp.find_duplicate_headline(article.headline):
            raise InsufficientSource('A briefing for this section and compilation date is already published')
        digest = fingerprint(article.headline,json.dumps(article.evidence['sources'],sort_keys=True))
        reserve_publication(config, stats, store, key, digest, [item[0].link for item in included])
        mutation_started = True
        wp.last_media_receipt = None
        category_ids, tag_ids = wp.taxonomy(article.category,article.tags,config.category_ids)
        if not category_ids or not tag_ids:
            raise InsufficientSource('Roundup category or supported tags missing')
        media_id = wp.upload_media(image,article.headline) if image else 0
        if image and not media_id:
            raise ValueError('Roundup featured image upload failed')
        stats['live_article_write_attempts'] = stats.get('live_article_write_attempts', 0) + 1
        receipt = wp.upsert({'source_key':key,'content_hash':digest,'source_url':included[0][0].link,
            'title':article.headline,'content':article.body,'excerpt':article.excerpt,'status':'publish',
            'categories':category_ids,'tags':tag_ids,'featured_media':media_id,'review_reasons':[],
            'source_published':(included[0][0].published or included[0][0].updated).isoformat(),
            'evidence':article.evidence})
        record.update(status='published_unverified', receipt=receipt)
        store.save(key, digest, {'status': 'write_reconciliation_required',
            'source_urls': [item[0].link for item in included], 'receipt': receipt, 'media_id': media_id})
        write_json(Path(config.review_dir)/(key+'.json'),record)
        record['public_verification'] = checked_publication(
            wp, receipt, article, article.body, media_id, image, stats)
        stats['created'] += 1
        stats['roundups_created'] = stats.get('roundups_created',0)+1
        record.update(status='publish',receipt=receipt)
        write_json(Path(config.review_dir)/(key+'.json'),record)
        for entry,_,_,original_hash,member_digest in included:
            adopted = wp.upsert({'source_key':source_key(entry),'content_hash':member_digest,
                'source_url':entry.link,'adopt_post_id':receipt['post_id']})
            store.save(source_key(entry),member_digest,{**adopted,'feed_hash':original_hash})
            report(entry,'publish','Included in multi-source briefing')
        store.save(key, digest, receipt)
    except (InsufficientSource,ModelOutputError) as exc:
        if mutation_started:
            stats['write_reconciliation_required'] = True
            stats['errors'] += 1
        stats['roundup_holds'] = stats.get('roundup_holds',0)+1
        stats['reasons'][str(exc)] = stats['reasons'].get(str(exc),0)+1
        for entry,*_ in selected or candidates:
            report(entry,'roundup_pending',str(exc))
        if key:
            write_json(Path(config.review_dir)/(key+'.json'),{'status':'roundup_pending','reason':str(exc),
                'sources':sources,'diagnostics':getattr(exc,'evidence',{})})
    except Exception as exc:
        stats['errors'] += 1
        logger.error('Roundup held: %s',type(exc).__name__)
        if mutation_started:
            stats['write_reconciliation_required'] = True
            pending = {'status': 'write_reconciliation_required',
                'source_urls': [item[0].link for item in included], 'receipt': receipt,
                'reason': 'Roundup mutation/verification failed; reconcile exact identities before retry'}
            media_receipt = getattr(wp, 'last_media_receipt', None)
            if isinstance(media_receipt, dict):
                pending['media_identity'] = media_receipt
                record['media_identity'] = media_receipt
            store.save(key, digest, pending)
        if key:
            record.update(status='error', receipt=receipt, error_type=type(exc).__name__,
                          reconcile_before_retry=mutation_started, source_key=key, content_hash=digest)
            write_json(Path(config.review_dir)/(key+'.json'), record)
        for entry,*_ in selected or candidates:
            report(entry,'error','Roundup pipeline: '+type(exc).__name__)
    finally:
        for entry,*_ in candidates:
            if source_key(entry) not in reported:
                stats['deferred'] = stats.get('deferred',0)+1
                observe(entry,'roundup_pending','Not selected for this briefing; reconsider while source remains current')

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Model calls and local previews only; no WP/DB writes")
    parser.add_argument('--authenticated-preview', action='store_true', help='Read-only authenticated reconciliation plus model/image previews; no WP/DB writes')
    parser.add_argument("--max-items", type=int)
    parser.add_argument("--only-source-url", help="Process only this exact article URL from an eligible configured feed")
    parser.add_argument("--reviewed-directory", help="Release an authenticated workflow preview for the exact current source")
    parser.add_argument("--schedule", action="store_true")
    parser.add_argument("--test-connection", action="store_true")
    args = parser.parse_args()
    if args.max_items is not None and args.max_items < 1:
        parser.error("--max-items must be positive")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler("rss_automation.log", encoding="utf-8")])
    for name in ("openai", "httpx", "httpcore", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)
    try:
        dry_run = args.dry_run or args.authenticated_preview
        config = load_config(require_wp=not dry_run or args.authenticated_preview)
        if args.test_connection:
            WordPressAPI(config.wp_url, config.wp_username, config.wp_app_password).test_connection()
            return 0
        while True:
            stats = run_feed_processing(config, dry_run, args.max_items, authenticated_preview=args.authenticated_preview,
                                        only_source_url=args.only_source_url, reviewed_directory=args.reviewed_directory)
            if not args.schedule:
                return run_exit_code(stats)
            time.sleep(config.poll_interval_minutes * 60)
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        logger.error("Run stopped: %s", type(exc).__name__)
        return 1

if __name__ == "__main__":
    sys.exit(main())
