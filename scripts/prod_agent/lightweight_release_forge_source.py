"""One formal PR-source reader before and after a fixed release permit."""

from __future__ import annotations

import hashlib
import os
import stat
from pathlib import Path

from scripts.blue_green import publication_authority as publication
from scripts.hosting import HostingError, strict_json_loads
from scripts.prod_agent import lightweight_release_request as release
from scripts.prod_agent.native_ports import protected_path
from scripts.prod_agent.relay_protocol import canonical, digest, hex_id, positive, require, target

REGISTRY_LIMIT = 1024 * 1024


def protected_blob(path, limit, *, sha256=None, mode=None, anchor=None):
    path = protected_path(Path(path), os.geteuid(), anchor=anchor, private=True)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        before = os.fstat(stream.fileno())
        require(stat.S_ISREG(before.st_mode) and before.st_uid == os.geteuid() and before.st_nlink == 1
                and (mode is None or stat.S_IMODE(before.st_mode) == mode), "protected file inode or mode differs")
        raw = stream.read(limit + 1)
        after = os.fstat(stream.fileno())

    def identity(info):
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns

    require(0 < len(raw) <= limit and identity(before) == identity(after) == identity(path.lstat())
            and (sha256 is None or hashlib.sha256(raw).hexdigest() == sha256), "protected file bytes differ")
    return raw


def register_reader(directory, *, anchor=None):
    """Read the existing automatic/selector source registration, using its canonical digest."""
    path = Path(directory) / publication.BINDINGS_FILENAME

    def read(pr):
        try:
            raw = protected_blob(path, REGISTRY_LIMIT, anchor=anchor)
        except FileNotFoundError as error:
            raise HostingError("private_source_binding_missing") from error
        registry = strict_json_loads(raw, max_bytes=REGISTRY_LIMIT)
        require(isinstance(registry, dict) and set(registry) == {"version", "bindings"}
                and positive(registry["version"]) and isinstance(registry["bindings"], list),
                "invalid formal source registry")
        entries = [publication._validate_binding_entry(entry) for entry in registry["bindings"]]
        matches = [entry for entry in entries if entry["pr"] == pr]
        if not matches:
            raise HostingError("private_source_binding_missing")
        require(len(matches) == 1, "formal PR registration is ambiguous")
        entry = matches[0]
        checksum = hashlib.sha256(publication._canonical({
            "version": registry["version"], "binding": entry,
        }).encode()).hexdigest()
        return publication.SourceBinding(
            pr=pr, source=tuple(entry["source"][key] for key in publication.SOURCE_KEYS), binding_sha256=checksum,
            source_revision=entry.get("source_revision"), issue_identities=entry.get("issue_identities"),
        )
    return read


class FormalSource:
    def __init__(self, permits, read_registration, legacy_directories=(), *, anchor=None):
        self.permits, self.read_registration = Path(permits), read_registration
        self.legacy = tuple(register_reader(path, anchor=anchor)
                            for path in dict.fromkeys(Path(path) for path in legacy_directories))
        self.anchor = anchor

    def candidate(self, query):
        require(isinstance(query, dict) and set(query) == {"repository_id", "pr"}
                and query["repository_id"] == release.REPOSITORY_ID and positive(query["pr"]),
                "fixed source query requires the repository and PR")
        pr = query["pr"]
        registered = self.read_registration(pr)
        require(isinstance(registered, publication.SourceBinding) and registered.pr == pr
                and registered.source[:5] == ("github", *publication.GITHUB_SOURCE_IDENTITY, "issue")
                and registered.issue_identities is not None and hex_id(registered.binding_sha256, 64),
                "formal GitHub source and issue identities required")
        # Existing release locations are optional corroboration. Neither is written.
        for read_legacy in self.legacy:
            try:
                existing = read_legacy(pr)
            except HostingError as error:
                if str(error) == "private_source_binding_missing":
                    continue
                raise
            require(existing == registered, "existing source binding conflicts with formal registration")
        return {**query, "provider": "github", "source_sha256": registered.binding_sha256}

    def _permit(self, attempt, expected=None):
        permit = release.read_permit(self.permits, attempt, fixture_root=self.anchor)
        candidate = permit["target"]
        require(expected is None or canonical(candidate) == canonical(expected), "formal source target differs")
        result = self.verify_candidate(candidate)
        require(release.read_permit(self.permits, attempt, fixture_root=self.anchor) == permit,
                "formal source permit changed during lookup")
        return {**result, "permit_sha256": digest(permit)}

    def verify_candidate(self, expected):
        target(expected)
        result = self.candidate({"repository_id": release.REPOSITORY_ID, "pr": expected["pr"]})
        require(result["source_sha256"] == expected["source"], "formal source digest differs from the protected target")
        return result

    def verify(self, expected):
        target(expected)
        return self._permit(expected["attempt"], expected)

    def __call__(self, mode, query):
        if mode == "candidate-binding":
            return self.candidate(query)
        require(mode == "permit-binding" and isinstance(query, dict) and set(query) == {"request_id"}
                and hex_id(query["request_id"], 32), "invalid fixed source operation")
        return self._permit(query["request_id"])
