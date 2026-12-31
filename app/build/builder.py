"""Config builder (spec §18, §29, §31).

* only ACTIVE sources are eligible (DEGRADED optionally, FAILED never)
* internal tiering PRIMARY / BACKUP / EXPERIMENTAL is always computed
* the published shape is config-driven, because spec §18 explicitly forbids
  guessing the 影视仓 6.1.8 field layout from blog posts
* publishing is atomic (tmp file + os.replace) and keeps the last-known-good
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

from ..logging_setup import get_logger
from ..models import BuildRecord, Event, Source, SourceEvent, Status, Tier
from ..policy import PolicySet
from ..utils.http_client import HttpClient
from ..utils.timeutil import age_days, to_iso, utcnow
from ..checks.jar_check import EVIDENCE_FILE, has_jar_sites, load_evidence, passes as android_passes
from .live import (
    LIVE_FILE,
    MIRROR_DIR,
    build_live_entry,
    configs_from_directory,
    configs_from_plan,
    probe_playlists,
    rank_live_entry,
    write_live_entry,
)
from .live_playlist import (
    CACHE_FILE as LIVE_PROBE_FILE,
    assemble,
    load_verdicts,
    merged_entry,
)
from .mirror import SOURCES_DIR, ConfigMirror, MirrorPlan
from .validator import ValidationResult, validate_output

LOGGER = get_logger("build")

TVBOX_FILE = "tvbox.json"
ALT_FILE = "tvbox-cdn.json"
# where the alternate host gets its own copy of the per-source configs
ALT_DIR = "cdn"
HEALTH_FILE = "health.json"
DASHBOARD_FILE = "dashboard.json"
LAST_GOOD_FILE = "last-known-good.json"
BACKUP_DIR = "backup"


@dataclass
class BuildResult:
    build: BuildRecord
    output: dict[str, Any] | list[Any]
    validation: ValidationResult
    published: bool = False
    blocked_reason: str = ""
    output_path: Path | None = None
    health: dict[str, Any] = field(default_factory=dict)
    dashboard: dict[str, Any] = field(default_factory=dict)
    tiers: dict[str, list[str]] = field(default_factory=dict)
    mirror: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "published": self.published,
            "blocked_reason": self.blocked_reason,
            "validation": self.validation.to_dict(),
            "build": {
                "build_id": self.build.build_id,
                "active": self.build.active_count,
                "degraded": self.build.degraded_count,
                "failed": self.build.failed_count,
                "new": self.build.new_count,
                "recovered": self.build.recovered_count,
                "removed": self.build.removed_count,
                "items": self.build.source_count,
                "primary": self.build.primary_count,
                "backup": self.build.backup_count,
                "experimental": self.build.experimental_count,
            },
            "tiers": {name: len(ids) for name, ids in self.tiers.items()},
        }


@dataclass
class ContentProfile:
    """What a config actually contains, fetched once per build.

    ``api_hosts`` plus ``csp_keys`` are the identity used for content
    de-duplication; ``has_jar`` says whether judging it needs Android code
    execution (the L6 gate).  A csp_* site has no API hostname, so ignoring
    its class name lets a small jar config look like a subset of a large
    aggregator and get wrongly dropped as a mirror.
    """

    api_hosts: set[str] = field(default_factory=set)
    csp_keys: set[str] = field(default_factory=set)
    has_jar: bool = False


class ConfigBuilder:
    def __init__(self, cfg, store, git_sha: str = "", client: HttpClient | None = None):
        self.cfg = cfg
        self.store = store
        self.output_cfg = cfg.section("output")
        self.dist_dir = cfg.path("app.dist_dir", "dist")
        self.git_sha = git_sha
        self.client = client or HttpClient(cfg.section("http"))
        self.policy = PolicySet(cfg)
        self.mirror = ConfigMirror(cfg, self.dist_dir, self.client)
        self._profiles: dict[str, ContentProfile] = {}
        self._android_evidence: dict[str, Any] | None = None

    # -- selection ---------------------------------------------------------
    def eligible(self) -> tuple[list[Source], dict[str, int]]:
        statuses = [Status.ACTIVE]
        if bool(self.output_cfg.get("include_degraded", False)):
            statuses.extend([Status.DEGRADED, Status.RECOVERING])
        all_sources = self.store.list_sources()
        for source in all_sources:
            # 以 data/whitelist.json 为准：从白名单移除的条目不能因为数据库里
            # 残留的旧标记继续享受白名单兜底（例如保留大陆不可达的直连地址）。
            # 白名单文件为空时保留数据库原有标记（兼容单元测试与无白名单部署）。
            if self.policy.whitelist:
                source.whitelisted = bool(self.policy.whitelist.matches(
                    source.url, source.url, source.id
                ))
            elif not source.whitelisted:
                source.whitelisted = False
        candidates = [source for source in all_sources if source.status in statuses]
        seen = {source.id for source in candidates}
        # A whitelist entry is a manual, user-verified override.  It must stay
        # eligible even while automated health checks classify it as degraded
        # or failed; otherwise the quality-gate bypass above is unreachable.
        candidates.extend(
            source for source in all_sources
            if source.whitelisted and source.id not in seen
        )
        if not bool(self.output_cfg.get("include_degraded", False)) and self._android_gate_enabled():
            seen = {source.id for source in candidates}
            candidates.extend(
                source for source in all_sources if source.status == Status.DEGRADED
                if source.id not in seen and self._android_playback_verified(source)
            )
        counts = self.store.count_by_status()
        eligible = [
            source for source in candidates
            if not source.paused and self._passes_quality_gate(source)
        ]
        if self._android_gate_enabled():
            eligible = [source for source in eligible if self._passes_android_gate(source)]
        eligible = self._dedupe_by_content(eligible)
        rejected = len(candidates) - len(eligible)
        if rejected:
            LOGGER.info("quality gate filtered sources", extra={
                "stage": "build",
                "check": "quality_gate",
                "candidates": len(candidates),
                "eligible": len(eligible),
                "rejected": rejected,
            })
        return eligible, counts

    # -- content-level de-duplication --------------------------------------
    def _content_profile(self, source: Source) -> ContentProfile:
        """Fetch a config once and describe what it holds.

        The API-host set is the source's real identity: two config files that
        expose the same 80 CMS sites through different raw URLs are one source,
        not two.  ``has_jar`` feeds the L6 Android gate.  A failed fetch yields
        an empty profile so a network blip never silently drops a source.
        """
        cached = self._profiles.get(source.id)
        if cached is not None:
            return cached
        profile = ContentProfile()
        url = source.raw_url or source.url
        if not url:
            self._profiles[source.id] = profile
            return profile
        try:
            result = self.client.get_json(
                url,
                timeout=(self.client.connect_timeout, self.client.read_timeout),
                max_bytes=int(self.cfg.get("admission.max_config_bytes", 5 * 1024 * 1024)),
            )
        except Exception as exc:  # noqa: BLE001 - dedup is best-effort
            LOGGER.warning("fingerprint fetch failed", extra={
                "stage": "build", "check": "content_dedup",
                "source_id": source.id, "error": str(exc)[:200],
            })
            self._profiles[source.id] = profile
            return profile
        if not result.ok:
            self._profiles[source.id] = profile
            return profile
        try:
            payload = json.loads(result.text)
        except (TypeError, ValueError):
            self._profiles[source.id] = profile
            return profile
        if not isinstance(payload, dict):
            self._profiles[source.id] = profile
            return profile
        hosts: set[str] = set()
        csp_keys: set[str] = set()
        for site in payload.get("sites") or []:
            if not isinstance(site, dict):
                continue
            api = site.get("api")
            if not isinstance(api, str):
                continue
            if api.strip().lower().startswith("csp_"):
                csp_keys.add(api.strip().lower())
                continue
            hostname = urlparse(api).hostname
            if hostname:
                hosts.add(hostname.lower())
        profile.api_hosts = hosts
        profile.csp_keys = csp_keys
        profile.has_jar = has_jar_sites(payload)
        self._profiles[source.id] = profile
        return profile

    def _domain_fingerprint(self, source: Source) -> set[str]:
        profile = self._content_profile(source)
        return profile.api_hosts | {f"csp:{key}" for key in profile.csp_keys}

    # -- L6 Android gate ---------------------------------------------------
    def _android_gate_enabled(self) -> bool:
        gate = self.output_cfg.get("quality_gate") or {}
        return bool(gate.get("require_android_jar", False))

    def _android_evidence_map(self) -> dict[str, Any]:
        if self._android_evidence is None:
            gate = self.output_cfg.get("quality_gate") or {}
            name = str(gate.get("android_evidence_file") or EVIDENCE_FILE)
            self._android_evidence = load_evidence(self.cfg.path("app.data_dir", "data") / name)
        return self._android_evidence

    def _passes_android_gate(self, source: Source) -> bool:
        """A jar config must have a fresh, real-device verdict on record.

        Only configs that actually contain a ``csp_*`` / jar site are held to
        it: a pure CMS config has nothing for DexClassLoader to fail on.  A
        config we could not fetch is let through, matching the dedup policy.
        """
        if source.whitelisted:
            return True
        if not self._content_profile(source).has_jar:
            return True
        return self._android_playback_verified(source)

    def _android_playback_verified(self, source: Source) -> bool:
        gate = self.output_cfg.get("quality_gate") or {}
        if not self._android_gate_enabled():
            return False
        if not self._content_profile(source).has_jar:
            return False
        return android_passes(
            source.id,
            self._android_evidence_map(),
            max_age_days=float(gate.get("android_evidence_max_age_days", 30)),
            require_playable=bool(gate.get("require_android_playable", True)),
        )

    def _android_playable_count(self, source: Source) -> int:
        """Fresh real-device playback strength used to rank duplicate configs."""
        record = self._android_evidence_map().get(source.id)
        if record is None:
            return 0
        gate = self.output_cfg.get("quality_gate") or {}
        if not android_passes(
            source.id,
            self._android_evidence_map(),
            max_age_days=float(gate.get("android_evidence_max_age_days", 30)),
            require_playable=True,
        ):
            return 0
        return record.playable_count

    def _android_substitutes_playback(self, source: Source, gate: dict[str, Any]) -> bool:
        """True when fresh real-device playback evidence can replace L5.

        The publication runner sees an HTTP path that a mainland client does
        not.  When the Android device already streamed bytes from a media URL,
        that is stronger evidence than the runner's failed probe, but only for
        configs that actually contain a jar/csp site.
        """
        if not bool(gate.get("android_satisfies_playback", False)):
            return False
        return self._android_playback_verified(source)

    def _android_substitutes_search(self, source: Source, gate: dict[str, Any]) -> bool:
        """True when fresh real-device playback evidence can replace L3.

        The HTTP search probe depends on one site's search endpoint and can
        fail on DNS or a temporary upstream error even when the Android client
        has already streamed media from the same config.  Real-device playback
        is the stronger signal, but this exception stays limited to jar/csp
        configs with a fresh, playable Android verdict.
        """
        if not bool(gate.get("android_satisfies_search", False)):
            return False
        return self._android_playback_verified(source)

    def _dedupe_by_content(self, sources: list[Source]) -> list[Source]:
        """Keep one config per distinct API-host fingerprint.

        Mirrored copies of the same "精品资源" list dominated the first widened
        discovery run: 12 of 16 published entries pointed at the same batch of
        CMS hosts.  The whitelisted (user-verified) entry is always kept, and a
        strictly larger superset is kept alongside it because it adds sites.
        """
        gate = self.output_cfg.get("quality_gate") or {}
        threshold = float(gate.get("content_overlap_threshold", 0.8))
        if threshold <= 0 or len(sources) < 2:
            return sources
        fingerprints = {source.id: self._domain_fingerprint(source) for source in sources}
        ordered = sorted(
            sources,
            key=lambda item: (
                0 if item.whitelisted else 1,
                -self._android_playable_count(item),
                -len(fingerprints[item.id]),
                item.id,
            ),
        )
        kept: list[Source] = []
        kept_fps: list[set[str]] = []
        for source in ordered:
            fp = fingerprints[source.id]
            verified_playback = self._android_playable_count(source) > 0
            duplicate = False
            replaced = False
            for index, previous in enumerate(kept_fps):
                if not fp or not previous:
                    continue
                overlap = len(fp & previous) / min(len(fp), len(previous))
                if overlap < threshold:
                    continue
                if verified_playback:
                    # Real-device playback is the strongest admission signal.
                    # A smaller or differently-mirrored config can still expose
                    # working sites even when its API-host fingerprint overlaps
                    # with an already-published larger config.
                    continue
                if len(fp) <= len(previous):
                    duplicate = True
                    break
                if kept[index].whitelisted:
                    # the verified entry stays; this superset still adds sites
                    continue
                if self._android_playable_count(source) < self._android_playable_count(kept[index]):
                    # The larger config has weaker real-device evidence.  Keep
                    # both: the verified subset stays, the superset may add sites.
                    continue
                kept[index] = source
                kept_fps[index] = fp
                replaced = True
                break
            if duplicate:
                LOGGER.info("content duplicate dropped", extra={
                    "stage": "build", "check": "content_dedup",
                    "source_id": source.id, "hosts": len(fp),
                })
                continue
            if replaced:
                continue
            kept.append(source)
            kept_fps.append(fp)
        if len(kept) < len(sources):
            LOGGER.info("content dedup finished", extra={
                "stage": "build", "check": "content_dedup",
                "before": len(sources), "after": len(kept),
            })
        return kept

    def _passes_quality_gate(self, source: Source) -> bool:
        gate = self.output_cfg.get("quality_gate") or {}
        if not isinstance(gate, dict) or not bool(gate.get("enabled", False)):
            return True
        # A whitelist entry is a manual, user-verified override.  Keep it
        # publishable even when automated probes cannot prove playback.
        if source.whitelisted:
            return True
        if not bool(gate.get("allow_multi", False)) and str(source.type or "").lower() == "multi":
            return False

        probes = self.store.probes_for(
            source.id,
            days=float(gate.get("probe_max_age_days", 7)),
            limit=1,
        )
        if not probes:
            return False
        latest = probes[0]
        if bool(gate.get("require_search", True)):
            latest_search_score = 100 if latest.search_success else 0
            search_ok = _score_at_least(latest_search_score, gate.get("min_search_score", 100))
            if not search_ok and not self._android_substitutes_search(source, gate):
                return False
        if bool(gate.get("require_playback", True)):
            latest_playback_score = (
                100 if latest.playback_url_obtained and latest.playback_probe_success else 0
            )
            accepted = gate.get("accepted_playback_content_types") or []
            playback_ok = _score_at_least(latest_playback_score, gate.get("min_playback_score", 100))
            content_ok = _content_type_allowed(latest.playback_content_type, accepted)
            if not (playback_ok and content_ok) and self._android_substitutes_playback(source, gate):
                playback_ok = True
                content_ok = True
            if not playback_ok:
                return False
            if not content_ok:
                return False
        return True

    def assign_tiers(self, sources: Iterable[Source]) -> dict[str, list[Source]]:
        observation_days = float(self.output_cfg.get("observation_days", 7))
        primary_min = float(self.output_cfg.get("min_score_primary", 85))
        primary_stability = float(self.output_cfg.get("min_stability_primary", 80))
        backup_min = float(self.output_cfg.get("min_score_backup", 70))
        include_experimental = bool(self.output_cfg.get("include_experimental", True))

        tiers: dict[str, list[Source]] = {Tier.PRIMARY: [], Tier.BACKUP: [], Tier.EXPERIMENTAL: []}
        for source in sources:
            age = age_days(source.first_seen_at)
            is_new = age is not None and age < observation_days
            if is_new:
                # spec §28: a source we met yesterday is not allowed to look
                # like a proven one, no matter how good today's probe was
                if include_experimental:
                    tiers[Tier.EXPERIMENTAL].append(source)
                source.tier = Tier.EXPERIMENTAL
                continue
            if source.whitelisted and source.status == Status.ACTIVE:
                tiers[Tier.PRIMARY].append(source)
                source.tier = Tier.PRIMARY
            elif source.score >= primary_min and source.stability_score >= primary_stability:
                tiers[Tier.PRIMARY].append(source)
                source.tier = Tier.PRIMARY
            elif source.score >= backup_min:
                tiers[Tier.BACKUP].append(source)
                source.tier = Tier.BACKUP
            elif include_experimental and source.status != Status.FAILED:
                tiers[Tier.EXPERIMENTAL].append(source)
                source.tier = Tier.EXPERIMENTAL
            else:
                source.tier = Tier.NONE
        for bucket in tiers.values():
            bucket.sort(key=lambda item: (-item.score, item.name or item.id))
        return tiers

    # -- rendering ---------------------------------------------------------
    def render(
        self,
        tiers: dict[str, list[Source]],
        url_map: dict[str, str] | None = None,
        name_map: dict[str, str] | None = None,
    ) -> dict[str, Any] | list[Any]:
        sources = tiers[Tier.PRIMARY] + tiers[Tier.BACKUP] + tiers[Tier.EXPERIMENTAL]
        sort_by = str(self.output_cfg.get("sort_by", "score"))
        if sort_by == "name":
            sources = sorted(sources, key=lambda item: (item.name or item.id))
        name_of, url_of = _naming(url_map, name_map)

        template = self.output_cfg.get("template")
        if isinstance(template, dict) and template:
            return self._render_template(template, sources, url_map, name_map)

        fmt = str(self.output_cfg.get("format", "multi"))
        if fmt == "multi":
            return {
                "version": str(self.cfg.get("app.version", "1.0")),
                "generated_at": to_iso(),
                "urls": [{"name": name_of(source), "url": url_of(source)} for source in sources],
            }
        if fmt == "sites":
            return {
                "sites": [
                    {
                        "key": source.id[:16],
                        "name": name_of(source),
                        "type": 3,
                        "api": url_of(source),
                        "searchable": 1,
                        "quickSearch": 1,
                        "filterable": 1,
                    }
                    for source in sources
                ]
            }
        if fmt == "single":
            return {
                "sites": [
                    {
                        "key": source.id[:16],
                        "name": name_of(source),
                        "type": 3,
                        "api": url_of(source),
                        "searchable": 1,
                        "quickSearch": 1,
                        "filterable": 1,
                    }
                    for source in sources
                ],
                "lives": [],
                "parses": [],
            }
        raise ValueError(f"unsupported output.format: {fmt}")

    def _render_template(
        self,
        template: dict[str, Any],
        sources: list[Source],
        url_map: dict[str, str] | None = None,
        name_map: dict[str, str] | None = None,
    ) -> Any:
        """Delegate to the tiny explicit expander (see _expand_template)."""
        return _expand_template(template, sources, url_map, name_map)

    # -- build -------------------------------------------------------------
    def build(self, previous_output: Any | None = None) -> BuildResult:
        eligible, counts = self.eligible()
        tiers = self.assign_tiers(eligible)

        # spec §18 / §37: re-serve every config from our own Pages host.  The
        # probes run on GitHub's runners and therefore cannot tell that
        # raw.githubusercontent.com is unreachable for the client in mainland
        # China; mirroring is what makes the published URLs actually loadable.
        plan = self.mirror.prepare(
            [source for bucket in tiers.values() for source in bucket]
        )
        if plan.dropped:
            for bucket in tiers.values():
                bucket[:] = [source for source in bucket if source.id not in plan.dropped]
            LOGGER.warning("sources dropped: not mirrorable", extra={
                "stage": "build", "check": "mirror", "count": len(plan.dropped)})
        url_map = {source_id: entry.url for source_id, entry in plan.entries.items()}
        name_map = {source_id: entry.name for source_id, entry in plan.entries.items()}
        output = self.render(tiers, url_map, name_map)

        items = count_output_items(output)
        build_id = f"{utcnow().strftime('%Y%m%d-%H%M%S')}"
        try:
            previous_ids = set(json.loads(self.store.get_meta("published_source_ids") or "[]"))
        except (TypeError, ValueError):
            previous_ids = set()

        new_ids = {source.id for source in tiers[Tier.PRIMARY] + tiers[Tier.BACKUP] + tiers[Tier.EXPERIMENTAL]}
        new_count = len(new_ids - previous_ids)
        removed_count = len(previous_ids - new_ids)
        recovered = sum(1 for source in eligible if source.consecutive_success == int(self.cfg.get("lifecycle.recover_to_active", 5)))

        validation = validate_output(
            output,
            previous=previous_output,
            min_sources=int(self.output_cfg.get("min_sources", 3)),
            max_drop_ratio=self._effective_max_drop_ratio(),
        )

        record = BuildRecord(
            build_id=build_id,
            git_sha=self.git_sha,
            active_count=counts.get(Status.ACTIVE, 0),
            degraded_count=counts.get(Status.DEGRADED, 0),
            failed_count=counts.get(Status.FAILED, 0),
            new_count=new_count,
            recovered_count=recovered,
            removed_count=removed_count,
            source_count=items,
            primary_count=len(tiers[Tier.PRIMARY]),
            backup_count=len(tiers[Tier.BACKUP]),
            experimental_count=len(tiers[Tier.EXPERIMENTAL]),
        )

        result = BuildResult(
            build=record,
            output=output,
            validation=validation,
            tiers={name: [source.id for source in bucket] for name, bucket in tiers.items()},
            mirror=plan,
        )
        if not validation.ok:
            record.published = False
            record.fallback = True
            record.blocked_reason = "; ".join(validation.reasons)[:300]
            result.blocked_reason = record.blocked_reason
            LOGGER.error("build blocked by the safety valve",
                         extra={"stage": "build", "check": "validate", "error": record.blocked_reason})
            return result

        record.published = True
        record.output_sha256 = hashlib.sha256(
            json.dumps(output, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        result.published = True
        result.health = self._health(result, tiers, counts)
        result.dashboard = self._dashboard(result, tiers, counts)
        return result

    def _effective_max_drop_ratio(self) -> float:
        gate = self.output_cfg.get("quality_gate") or {}
        if (
            isinstance(gate, dict)
            and bool(gate.get("enabled", False))
            and bool(gate.get("bypass_drop_ratio", False))
        ):
            return 1.0
        return float(self.output_cfg.get("max_drop_ratio", 0.70))

    def publish(self, result: BuildResult) -> Path | None:
        """Atomic publish.  Never call this when ``result.published`` is False."""
        if not result.published:
            return None
        self.dist_dir.mkdir(parents=True, exist_ok=True)
        path = self.dist_dir / TVBOX_FILE

        if path.is_file():
            self._backup(path)

        if isinstance(result.mirror, MirrorPlan) and result.mirror.enabled:
            self.mirror.write(result.mirror)

        _atomic_write_json(path, result.output, pretty=bool(self.output_cfg.get("pretty", True)))
        self._publish_live(result)
        self._publish_alt(path)
        _atomic_write_json(self.dist_dir / HEALTH_FILE, result.health, pretty=True)
        _atomic_write_json(self.dist_dir / DASHBOARD_FILE, result.dashboard, pretty=True)

        # spec §19 requires current + backup-YYYYMMDD.json to exist at all
        # times.  _backup() above only archives the *outgoing* version, so the
        # very first publish would leave no dated backup at all - and that is
        # precisely the moment a later failed build needs one.
        if not (self.dist_dir / BACKUP_DIR / f"{utcnow().strftime('%Y%m%d')}.json").is_file():
            self._backup(path)

        try:
            shutil.copyfile(path, self.dist_dir / LAST_GOOD_FILE)
        except OSError as exc:
            LOGGER.warning("could not refresh last-known-good",
                           extra={"stage": "build", "check": "last_good", "error": str(exc)[:200]})

        result.output_path = path
        result.build.published = True
        self.store.record_build(result.build)
        self.store.set_meta("published_source_ids", json.dumps(sorted(
            source_id for bucket in result.tiers.values() for source_id in bucket
        )))
        self.store.set_meta("last_good_build_id", result.build.build_id)
        # tier is part of what was published, so it must be persisted - the
        # in-memory Source objects mutated by assign_tiers() are gone by now.
        tier_by_id = {
            source_id: tier_name
            for tier_name, source_ids in result.tiers.items()
            for source_id in source_ids
        }
        for source in self.store.list_sources():
            new_tier = tier_by_id.get(source.id, Tier.NONE)
            if source.tier != new_tier:
                source.tier = new_tier
                self.store.upsert_source(source)
            if new_tier != Tier.NONE:
                self.store.record_event(SourceEvent(
                    source_id=source.id,
                    event=Event.RESTORED if new_tier == Tier.PRIMARY else Event.CHECKED,
                    detail=f"published as {new_tier}",
                    to_status=source.status,
                ))
        LOGGER.info("published", extra={
            "stage": "build",
            "check": "publish",
            "items": result.build.source_count,
            "primary": result.build.primary_count,
            "build_id": result.build.build_id,
        })
        return path

    def record_blocked(self, result: BuildResult) -> None:
        self.store.record_build(result.build)

    def _publish_live(self, result: BuildResult) -> Path | None:
        """Publish the 直播入口 beside the main one (see :mod:`app.build.live`)."""
        live_cfg = self.output_cfg.get("live")
        if not isinstance(live_cfg, dict) or not bool(live_cfg.get("enabled", False)):
            return None
        configs = configs_from_plan(result.mirror)
        if not configs:
            configs = configs_from_directory(self.dist_dir / SOURCES_DIR)
        payload = build_live_entry(
            configs,
            version=str(self.cfg.get("app.version", "1.0")),
            max_playlists=int(live_cfg.get("max_playlists", 0) or 0),
        )
        payload = self._probe_live(payload, live_cfg)
        payload = self._publish_merged_live(payload, live_cfg)
        if not payload["lives"]:
            # an empty entry would only give the client a 直播 tab that loads
            # nothing, and worse, it would overwrite the previous good one
            LOGGER.warning("no live playlist to publish",
                           extra={"stage": "build", "check": "live"})
            return None
        return write_live_entry(
            self.dist_dir / str(live_cfg.get("file") or LIVE_FILE),
            payload,
            pretty=bool(self.output_cfg.get("pretty", True)),
        )

    def _publish_merged_live(self, payload: dict[str, Any], live_cfg: dict[str, Any]) -> dict[str, Any]:
        """Flatten every playlist into ``dist/live.m3u`` and put it at the top.

        The 直播源 field takes a playlist as happily as a JSON of playlists,
        and a playlist is the sturdier shape: one dead channel costs one line
        instead of a whole 「解析失败」 source.  Refreshed from
        ``config/live.yaml`` on every build, ordered by the last mainland
        probe (``data/live_probe.json``) - a GitHub runner must not be the one
        to decide a mainland stream is dead.
        """
        merged_cfg = live_cfg.get("merged")
        if not isinstance(merged_cfg, dict) or not bool(merged_cfg.get("enabled", False)):
            return payload
        try:
            import yaml

            path = Path(str(merged_cfg.get("config") or "config/live.yaml"))
            settings = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            out_cfg = settings.get("output") or {}
            prefix = str(settings.get("proxy_prefix") or "")
            timeout = float(settings.get("fetch_timeout", 20) or 20)

            def fetch(url: str, mode: str) -> str:
                target = f"{prefix}{url}" if mode == "proxy" and prefix else url
                result = self.client.get(target, timeout=(5, timeout), max_retries=1)
                if not result.status or not 200 <= result.status < 300:
                    raise RuntimeError(f"HTTP {result.status}")
                return result.text or ""

            cache = Path(str(merged_cfg.get("cache") or "data")) 
            cache = cache if cache.is_absolute() else self.dist_dir.parent / cache
            verdicts = load_verdicts(cache / LIVE_PROBE_FILE)
            merged, failed = assemble(
                dist_dir=self.dist_dir,
                out_cfg=out_cfg,
                verdicts=verdicts,
                sources=settings.get("sources") or [],
                fetch=fetch,
            )
            if not merged:
                LOGGER.warning("merged live playlist: no channel fetched", extra={
                    "stage": "build", "check": "live_merged", "failed": failed,
                })
                return payload
            bases = [str(base) for base in (out_cfg.get("bases") or []) if base]
            if bases:
                payload = dict(payload)
                payload["lives"] = [
                    merged_entry(
                        len(merged),
                        bases[0],
                        name=str(out_cfg.get("entry_name") or "合并直播"),
                        filename=str(out_cfg.get("file") or "live.m3u"),
                    )
                ] + list(payload.get("lives") or [])
            LOGGER.info("merged live playlist written", extra={
                "stage": "build", "check": "live_merged",
                "channels": len({channel.name for channel in merged}),
                "lines": len(merged), "failed_sources": len(failed),
            })
        except Exception as exc:  # noqa: BLE001 - never fail a build over this
            LOGGER.warning("merged live playlist skipped", extra={
                "stage": "build", "check": "live_merged", "error": str(exc)[:200],
            })
        return payload

    def _probe_live(self, payload: dict[str, Any], live_cfg: dict[str, Any]) -> dict[str, Any]:
        """Fetch every playlist once and demote/踢掉 the ones that are gone.

        Best-effort by construction: a probe that cannot run leaves the entry
        exactly as assembled.  See :func:`app.build.live.probe_playlists`.
        """
        probe_cfg = live_cfg.get("probe")
        if not isinstance(probe_cfg, dict) or not bool(probe_cfg.get("enabled", False)):
            return payload
        try:
            report = probe_playlists(
                payload["lives"],
                client=self.client,
                local_root=self.dist_dir / MIRROR_DIR,
                workers=int(probe_cfg.get("workers", 16) or 16),
                connect_timeout=float(probe_cfg.get("connect_timeout", 5) or 5),
                read_timeout=float(probe_cfg.get("read_timeout", 8) or 8),
                max_bytes=int(probe_cfg.get("max_bytes", 1_048_576) or 1_048_576),
            )
            ranked, stats = rank_live_entry(
                payload,
                report,
                drop=str(probe_cfg.get("drop", "dead") or "dead"),
                max_dead_ratio=float(probe_cfg.get("max_dead_ratio", 0.6) or 0.6),
            )
        except Exception as exc:  # noqa: BLE001 - probing must never fail a build
            LOGGER.warning("live probe skipped", extra={
                "stage": "build", "check": "live_probe", "error": str(exc)[:200],
            })
            return payload
        LOGGER.info("live entry probed", extra={"stage": "build", "check": "live_probe", **stats})
        return ranked

    def _publish_alt(self, path: Path) -> Path | None:
        """Publish a second entry point whose urls point at a different host.

        Same list, different base: a client that cannot resolve github.io can
        still load the whole thing through the alternate host.
        """
        primary = self.mirror.public_base
        alt = self.mirror.alt_base
        if not primary or not alt:
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not _retarget_urls(data, primary, alt):
            return None
        if self._write_alt_sources(primary, alt):
            # those copies name our jars, and they now live beside them
            needle = f"{alt}/{SOURCES_DIR}/"
            for item in data.get("urls") or []:
                value = item.get("url") if isinstance(item, dict) else None
                if isinstance(value, str) and value.startswith(needle):
                    item["url"] = f"{alt}/{ALT_DIR}/{SOURCES_DIR}/" + value[len(needle):]
        _atomic_write_json(self.dist_dir / ALT_FILE, data, pretty=bool(self.output_cfg.get("pretty", True)))
        return self.dist_dir / ALT_FILE

    def _write_alt_sources(self, primary: str, alt: str) -> int:
        """Copy every mirrored config with our own urls pointed at ``alt``.

        A client on the alternate host must not have to reach the primary one
        for its crawler, so each copy names ``alt`` for the jars as well.
        """
        source_dir = self.dist_dir / SOURCES_DIR
        if not source_dir.is_dir():
            return 0
        target = self.dist_dir / ALT_DIR / SOURCES_DIR
        target.mkdir(parents=True, exist_ok=True)
        written = set()
        for path in source_dir.glob("*.json"):
            text = path.read_text(encoding="utf-8")
            (target / path.name).write_text(text.replace(primary, alt), encoding="utf-8")
            written.add(path.name)
        for stale in target.glob("*.json"):
            if stale.name not in written:
                try:
                    stale.unlink()
                except OSError:
                    pass
        return len(written)

    # -- artefacts ---------------------------------------------------------
    def _backup(self, path: Path) -> None:
        keep = int(self.output_cfg.get("keep_backups", 30))
        backup_dir = self.dist_dir / BACKUP_DIR
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = utcnow().strftime("%Y%m%d")
        target = backup_dir / f"{stamp}.json"
        try:
            shutil.copyfile(path, target)
        except OSError as exc:
            LOGGER.warning("backup copy failed", extra={"stage": "build", "check": "backup", "error": str(exc)[:200]})
            return
        backups = sorted(backup_dir.glob("*.json"))
        for stale in backups[:-keep] if keep > 0 else []:
            try:
                stale.unlink()
            except OSError:
                pass

    def _health(self, result: BuildResult, tiers: dict[str, list[Source]], counts: dict[str, int]) -> dict[str, Any]:
        sources = tiers[Tier.PRIMARY] + tiers[Tier.BACKUP] + tiers[Tier.EXPERIMENTAL]
        regions = self.store.region_health(days=1)
        alerts = self.store.list_alerts(limit=5)
        detail = []
        for source in sources:
            probes = self.store.probes_for(source.id, limit=1)
            last = probes[0] if probes else None
            detail.append({
                "id": source.id,
                "name": source.name,
                "url": source.raw_url or source.url,
                "type": source.type,
                "status": source.status,
                "tier": source.tier,
                "score": source.score,
                "stability_score": source.stability_score,
                "search_score": source.search_score,
                "playback_score": source.playback_score,
                "latency_score": source.latency_score,
                "regional_score": source.regional_score,
                "freshness_score": source.freshness_score,
                "availability_7d": self.store.availability(source.id, 7),
                "availability_30d": self.store.availability(source.id, 30),
                "avg_response_ms": self.store.average_latency(source.id, 7),
                "last_success_at": source.last_success_at,
                "last_failure_at": source.last_failure_at,
                "last_check_at": source.last_check_at,
                "consecutive_failure": source.consecutive_failure,
                "consecutive_success": source.consecutive_success,
                "global_status": source.global_status,
                "regions_ok": source.regions_ok,
                "regions_failed": source.regions_failed,
                "whitelisted": source.whitelisted,
                "error_code": last.error_code if last else None,
                "error_stage": last.error_stage if last else "",
            })
        return {
            "generated_at": to_iso(),
            "build_id": result.build.build_id,
            "summary": {
                "sources": counts,
                "output_items": result.build.source_count,
                "tiers": {name: len(bucket) for name, bucket in tiers.items()},
                "checks": result.validation.checks,
            },
            "regions": regions,
            "last_build": {
                "build_id": result.build.build_id,
                "generated_at": result.build.generated_at,
                "git_sha": result.build.git_sha,
                "active": result.build.active_count,
                "degraded": result.build.degraded_count,
                "failed": result.build.failed_count,
                "new": result.build.new_count,
                "recovered": result.build.recovered_count,
                "removed": result.build.removed_count,
            },
            "last_alert": _alert_summary(alerts[0]) if alerts else None,
            "sources": detail,
        }

    def _dashboard(self, result: BuildResult, tiers: dict[str, list[Source]], counts: dict[str, int]) -> dict[str, Any]:
        alerts = [alert for alert in self.store.list_alerts(limit=50)]
        sources = tiers[Tier.PRIMARY] + tiers[Tier.BACKUP] + tiers[Tier.EXPERIMENTAL]
        return {
            "generated_at": to_iso(),
            "build_id": result.build.build_id,
            "summary": {
                "sources": counts,
                "candidates": counts.get(Status.CANDIDATE, 0) + counts.get(Status.VALIDATING, 0),
                "tiers": {name: len(bucket) for name, bucket in tiers.items()},
                "output_items": result.build.source_count,
            },
            "regions": self.store.region_health(days=1),
            "sources": [
                {
                    "id": source.id,
                    "name": source.name,
                    "url": source.raw_url or source.url,
                    "status": source.status,
                    "tier": source.tier,
                    "type": source.type,
                    "score": source.score,
                    "stability_score": source.stability_score,
                    "availability_7d": self.store.availability(source.id, 7),
                    "availability_30d": self.store.availability(source.id, 30),
                    "last_success_at": source.last_success_at,
                    "last_failure_at": source.last_failure_at,
                    "regions_ok": source.regions_ok,
                    "regions_failed": source.regions_failed,
                    "avg_response_ms": self.store.average_latency(source.id, 7),
                    "consecutive_failure": source.consecutive_failure,
                    "whitelisted": source.whitelisted,
                }
                for source in sources
            ],
            "alerts": [_alert_summary(alert) for alert in alerts],
            "build_history": [
                {
                    "build_id": build.build_id,
                    "generated_at": build.generated_at,
                    "published": build.published,
                    "fallback": build.fallback,
                    "items": build.source_count,
                    "active": build.active_count,
                    "degraded": build.degraded_count,
                    "failed": build.failed_count,
                    "new": build.new_count,
                    "recovered": build.recovered_count,
                    "removed": build.removed_count,
                    "blocked_reason": build.blocked_reason,
                }
                for build in self.store.list_builds(limit=30)
            ],
            "nodes": [
                {
                    "name": node.name,
                    "region": node.region,
                    "enabled": node.enabled,
                    "last_seen_at": node.last_seen_at,
                    "last_ok_at": node.last_ok_at,
                    "consecutive_failures": node.consecutive_failures,
                }
                for node in self.store.list_nodes()
            ],
        }


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _score_at_least(value: Any, minimum: Any) -> bool:
    try:
        return float(value or 0) >= float(minimum)
    except (TypeError, ValueError):
        return False


def _content_type_allowed(value: str | None, accepted: Iterable[str]) -> bool:
    content_type = str(value or "").split(";", 1)[0].strip().lower()
    rules = [str(item or "").split(";", 1)[0].strip().lower() for item in accepted]
    if not rules:
        return True
    return any(
        content_type.startswith(rule) if rule.endswith("/") else content_type == rule
        for rule in rules
        if rule
    )


def _naming(url_map: dict[str, str] | None, name_map: dict[str, str] | None):
    """Resolve a source to the name/url it should be published under."""
    urls = url_map or {}
    names = name_map or {}

    def name_of(source: Source) -> str:
        return names.get(source.id) or _display_name(source)

    def url_of(source: Source) -> str:
        return urls.get(source.id) or _fetch_url(source)

    return name_of, url_of


def _display_name(source: Source) -> str:
    return (source.name or source.id[:8]).strip()


def _fetch_url(source: Source) -> str:
    return (source.raw_url or source.url).strip()


def _alert_summary(alert) -> dict[str, Any]:
    return {
        "kind": alert.kind,
        "source_id": alert.source_id,
        "region": alert.region,
        "title": alert.title,
        "created_at": alert.created_at,
        "resolved_at": alert.resolved_at,
        "severity": alert.severity,
        "channels": alert.channels,
    }


def _retarget_urls(data: Any, primary: str, alt: str) -> int:
    """Point every url of a rendered multi-source list at ``alt``.

    Only urls that actually sit under ``primary`` are touched, so a source the
    mirror could not fetch (and therefore left pointing somewhere else) is not
    silently rewritten.  Returns how many were swapped.
    """
    urls = data.get("urls") if isinstance(data, dict) else None
    if not isinstance(urls, list):
        return 0
    swapped = 0
    for item in urls:
        value = item.get("url") if isinstance(item, dict) else None
        if isinstance(value, str) and value.startswith(f"{primary}/"):
            item["url"] = alt + value[len(primary):]
            swapped += 1
    return swapped


def count_output_items(output: Any) -> int:
    if isinstance(output, list):
        return len(output)
    if isinstance(output, dict):
        for key in ("urls", "sites", "list", "lives"):
            value = output.get(key)
            if isinstance(value, list):
                return len(value)
    return 0


def _expand_template(
    template: dict[str, Any],
    sources: list[Source],
    url_map: dict[str, str] | None = None,
    name_map: dict[str, str] | None = None,
) -> Any:
    """Tiny explicit template expander.

    Supported placeholders inside string values:
      ``$generated_at``, ``$version``, ``$count``
    and per-item expansion for any list whose single element is a dict and
    which contains the marker key ``"$each"``.
    """

    def render_item(item_template: dict[str, Any], source: Source) -> dict[str, Any]:
        mapping = {
            "$name": name_of(source),
            "$url": url_of(source),
            "$api": url_of(source),
            "$id": source.id,
            "$key": source.id[:16],
            "$score": source.score,
            "$tier": source.tier,
            "$status": source.status,
            "$type": 3,
        }
        out: dict[str, Any] = {}
        for key, value in item_template.items():
            if key == "$each":
                continue
            out[key] = mapping.get(value, value) if isinstance(value, str) else value
        return out

    result: dict[str, Any] = {}
    for key, value in template.items():
        if isinstance(value, list) and value and isinstance(value[0], dict) and "$each" in value[0]:
            result[key] = [render_item(value[0], source) for source in sources]
        elif isinstance(value, str):
            result[key] = (
                value.replace("$generated_at", to_iso())
                .replace("$version", "1.0")
                .replace("$count", str(len(sources)))
            )
        elif isinstance(value, dict):
            result[key] = _expand_template(value, sources, url_map, name_map)
        else:
            result[key] = value
    return result


def _atomic_write_json(path: Path, payload: Any, *, pretty: bool = True) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    text = json.dumps(payload, ensure_ascii=False, indent=2 if pretty else None, sort_keys=False)
    with tmp.open("w", encoding="utf-8") as handle:
        handle.write(text)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
