"""Shared source adapter contracts and built-in platform adapters (Instagram, TikTok, GitHub, Web)."""

import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import Any

from akb.errors import RequestError
from akb.importers.instagram import POST_PATH as IG_POST_PATH
from akb.importers.instagram import SHARE_PATH as IG_SHARE_PATH
from akb.importers.tiktok import TIKTOK_HOSTS, normalize_tiktok_url
from akb.network_safety import validate_public_url
from akb.paths import hashed_source_key, source_key

INSTAGRAM_HOSTS = frozenset({"instagram.com", "www.instagram.com", "m.instagram.com", "instagr.am"})
GITHUB_HOSTS = frozenset({"github.com", "www.github.com"})
_GITHUB_SEG = re.compile(r"^[A-Za-z0-9._-]{1,100}$")


@dataclass(frozen=True)
class AdapterCapabilities:
    url_registration: bool = True
    export_import: bool = False
    short_url_resolution: bool = False
    public_metadata_acquisition: bool = False
    public_media_acquisition: bool = False
    supports_video: bool = False
    supports_images: bool = False
    requires_auth_for_private: bool = True


@dataclass(frozen=True)
class NormalizedSource:
    source_id: str
    platform: str
    adapter: str
    kind: str
    platform_id: str | None
    original_url: str
    canonical_url: str
    identity_resolved: bool
    creator: str | None = None
    title: str | None = None
    extra: dict[str, Any] | None = None

    def to_payload(self, *, origin: str, imported_at: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": self.source_id,
            "platform": self.platform,
            "adapter": self.adapter,
            "kind": self.kind,
            "platform_id": self.platform_id,
            "url": self.canonical_url,
            "original_urls": [self.original_url],
            "identity_resolved": self.identity_resolved,
            "creator": self.creator,
            "captions": [],
            "captions_original": [],
            "hashtags": [],
            "saved_timestamps": [],
            "availability": "registered",
            "evidence_state": "insufficient_evidence",
            "provenance": [
                {
                    "origin": origin,
                    "adapter": self.adapter,
                    "original_url": self.original_url,
                    "canonical_url": self.canonical_url,
                    "imported_at": imported_at,
                }
            ],
        }
        if self.title:
            payload["title"] = self.title
        if self.platform == "instagram" and self.platform_id:
            payload["shortcode"] = self.platform_id
            payload["urls"] = [self.original_url]
            payload["creators"] = {"name": [], "username": [], "url": []}
            payload["follow_up"] = []
        if self.extra:
            payload.update(self.extra)
        return payload


@dataclass(frozen=True)
class AdapterSpec:
    id: str
    platform: str
    display_name: str
    hosts: frozenset[str] | None
    capabilities: AdapterCapabilities
    export_formats: tuple[str, ...] = ()
    notes: str = ""

    def public(self) -> dict[str, Any]:
        return {
            "adapter": self.id,
            "platform": self.platform,
            "display_name": self.display_name,
            "hosts": sorted(self.hosts) if self.hosts is not None else ["*"],
            "capabilities": asdict(self.capabilities),
            "export_formats": list(self.export_formats),
            "notes": self.notes,
        }


class SourceAdapter:
    spec: AdapterSpec

    def matches_url(self, url: str) -> bool:
        raise NotImplementedError

    def parse_url(self, url: str) -> NormalizedSource:
        raise NotImplementedError


class InstagramAdapter(SourceAdapter):
    spec = AdapterSpec(
        id="instagram",
        platform="instagram",
        display_name="Instagram",
        hosts=INSTAGRAM_HOSTS,
        capabilities=AdapterCapabilities(
            url_registration=True,
            export_import=True,
            short_url_resolution=True,
            public_metadata_acquisition=False,
            public_media_acquisition=True,
            supports_video=True,
            supports_images=False,
        ),
        export_formats=("saved_posts.json", "saved_collections.json"),
        notes="Preserves existing instagram-<hex> IDs; public Reel video acquisition via yt-dlp; static photo carousels are registration/caption-only.",
    )

    def matches_url(self, url: str) -> bool:
        try:
            validated = validate_public_url(url, allowed_hosts=INSTAGRAM_HOSTS)
        except RequestError:
            return False
        return bool(IG_POST_PATH.fullmatch(validated.path) or validated.path.startswith("/share/"))

    def parse_url(self, url: str) -> NormalizedSource:
        validated = validate_public_url(url, allowed_hosts=INSTAGRAM_HOSTS)
        if share := IG_SHARE_PATH.fullmatch(validated.path):
            canonical = f"https://www.instagram.com/share/{share[1]}/"
            return NormalizedSource(
                source_id=hashed_source_key("instagram-share", canonical),
                platform="instagram",
                adapter="instagram",
                kind="short_unresolved",
                platform_id=None,
                original_url=validated.original,
                canonical_url=canonical,
                identity_resolved=False,
            )
        match = IG_POST_PATH.fullmatch(validated.path)
        if not match:
            raise RequestError("Unsupported or invalid Instagram post URL.", "invalid_url")
        raw_kind, shortcode = match.groups()
        kind = "reel" if raw_kind == "reels" else raw_kind
        canonical = f"https://www.instagram.com/{kind}/{shortcode}/"
        return NormalizedSource(
            source_id=source_key(shortcode),
            platform="instagram",
            adapter="instagram",
            kind=kind,
            platform_id=shortcode,
            original_url=validated.original,
            canonical_url=canonical,
            identity_resolved=True,
        )


class TikTokAdapter(SourceAdapter):
    spec = AdapterSpec(
        id="tiktok",
        platform="tiktok",
        display_name="TikTok",
        hosts=TIKTOK_HOSTS,
        capabilities=AdapterCapabilities(
            url_registration=True,
            export_import=True,
            short_url_resolution=True,
            public_metadata_acquisition=False,
            public_media_acquisition=True,
            supports_video=True,
            supports_images=False,
        ),
        export_formats=("user_data_tiktok.json", "Favorite Videos.txt", "tiktok_export.zip"),
        notes="Separates Favorite Videos from Like List; short URLs remain unresolved offline until explicit resolution; photo slideshows are not downloaded by yt-dlp.",
    )

    def matches_url(self, url: str) -> bool:
        try:
            normalize_tiktok_url(url)
            return True
        except RequestError:
            return False

    def parse_url(self, url: str) -> NormalizedSource:
        parsed = normalize_tiktok_url(url)
        return NormalizedSource(
            source_id=parsed.source_id,
            platform="tiktok",
            adapter="tiktok",
            kind=parsed.kind,
            platform_id=parsed.video_id,
            original_url=parsed.original,
            canonical_url=parsed.canonical,
            identity_resolved=parsed.resolved,
            creator=parsed.creator,
        )


class GitHubAdapter(SourceAdapter):
    spec = AdapterSpec(
        id="github",
        platform="github",
        display_name="GitHub",
        hosts=GITHUB_HOSTS,
        capabilities=AdapterCapabilities(
            url_registration=True,
            export_import=False,
            short_url_resolution=False,
            public_metadata_acquisition=True,
            public_media_acquisition=False,
            supports_video=False,
            supports_images=False,
        ),
        notes="Canonicalizes public repositories, READMEs, and documentation paths; never clones or executes repository code.",
    )

    def matches_url(self, url: str) -> bool:
        try:
            validated = validate_public_url(url, allowed_hosts=GITHUB_HOSTS)
        except RequestError:
            return False
        parts = [seg for seg in validated.path.strip("/").split("/") if seg]
        return len(parts) >= 2 and all(_GITHUB_SEG.fullmatch(seg) for seg in parts[:2])

    def parse_url(self, url: str) -> NormalizedSource:
        validated = validate_public_url(url, allowed_hosts=GITHUB_HOSTS)
        parts = [seg for seg in validated.path.strip("/").split("/") if seg]
        if len(parts) < 2 or not all(_GITHUB_SEG.fullmatch(seg) for seg in parts[:2]):
            raise RequestError(
                "Expected a GitHub repository URL (github.com/<owner>/<repo>).", "invalid_url"
            )
        owner = parts[0].casefold()
        repo = parts[1].removesuffix(".git").casefold()
        kind = "repository"
        rest = parts[2:]
        extra: dict[str, Any] = {"github_owner": owner, "github_repo": repo}
        if len(rest) >= 3 and rest[0] in {"blob", "tree"}:
            ref = rest[1]
            doc_path = "/".join(rest[2:])
            kind = "documentation" if doc_path.lower().endswith((".md", ".rst", ".txt")) else "file"
            canonical = f"https://github.com/{owner}/{repo}/{rest[0]}/{ref}/{doc_path}"
            extra["github_ref"] = ref
            extra["github_path"] = doc_path
        elif len(rest) >= 2 and rest[0] in {"issues", "pull"} and rest[1].isdigit():
            kind = rest[0].rstrip("s")
            canonical = f"https://github.com/{owner}/{repo}/{rest[0]}/{rest[1]}"
        else:
            canonical = f"https://github.com/{owner}/{repo}"
        return NormalizedSource(
            source_id=hashed_source_key("github", canonical),
            platform="github",
            adapter="github",
            kind=kind,
            platform_id=f"{owner}/{repo}",
            original_url=validated.original,
            canonical_url=canonical,
            identity_resolved=True,
            creator=owner,
            title=f"{owner}/{repo}",
            extra=extra,
        )


class WebAdapter(SourceAdapter):
    spec = AdapterSpec(
        id="web",
        platform="web",
        display_name="Public Web Reference",
        hosts=None,
        capabilities=AdapterCapabilities(
            url_registration=True,
            export_import=False,
            short_url_resolution=False,
            public_metadata_acquisition=False,
            public_media_acquisition=False,
            supports_video=False,
            supports_images=False,
        ),
        notes="Registers public HTTP(S) references offline with tracking-parameter stripping; never fetches arbitrary URLs automatically.",
    )

    def matches_url(self, url: str) -> bool:
        try:
            validate_public_url(url)
            return True
        except RequestError:
            return False

    def parse_url(self, url: str) -> NormalizedSource:
        validated = validate_public_url(url)
        return NormalizedSource(
            source_id=hashed_source_key("web", validated.normalized),
            platform="web",
            adapter="web",
            kind="web_reference",
            platform_id=None,
            original_url=validated.original,
            canonical_url=validated.normalized,
            identity_resolved=True,
            creator=validated.host,
            title=f"{validated.host}{validated.path}".rstrip("/"),
        )


_ORDERED_ADAPTERS: tuple[SourceAdapter, ...] = (
    InstagramAdapter(),
    TikTokAdapter(),
    GitHubAdapter(),
    WebAdapter(),
)

ADAPTERS = MappingProxyType({adapter.spec.id: adapter for adapter in _ORDERED_ADAPTERS})


def list_adapters() -> list[dict[str, Any]]:
    return [adapter.spec.public() for adapter in _ORDERED_ADAPTERS]


def get_adapter(adapter_id: str) -> SourceAdapter:
    if adapter_id not in ADAPTERS:
        raise RequestError(f"Unknown source adapter '{adapter_id}'.", "not_found")
    return ADAPTERS[adapter_id]


def detect_url(
    url: str, *, adapters: Iterable[SourceAdapter] = _ORDERED_ADAPTERS
) -> tuple[SourceAdapter, NormalizedSource]:
    """Validate and route a URL to the most specific matching source adapter (offline)."""
    for adapter in adapters:
        if adapter.matches_url(url):
            return adapter, adapter.parse_url(url)
    raise RequestError("URL is invalid or not supported.", "invalid_url")
