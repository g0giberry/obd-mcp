"""Declarative JSON vehicle profile loader, validator, and matcher."""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

import jsonschema

log = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PROFILES_DIR = _REPO_ROOT / "profiles"
DEFAULT_USER_PROFILES_DIR = Path.home() / ".config" / "obd2-mcp" / "profiles"
DEFAULT_SCHEMA_PATH = DEFAULT_PROFILES_DIR / "schema.json"


def _load_schema(schema_path: Path | None = None) -> dict[str, Any]:
    path = schema_path or DEFAULT_SCHEMA_PATH
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def _iter_profile_files(directory: Path) -> list[Path]:
    if not directory.exists():
        return []
    out: list[Path] = []
    for p in sorted(directory.rglob("*.json")):
        if p.name == "schema.json" or p.name.startswith("_"):
            continue
        out.append(p)
    return out


class ProfileRegistry:
    """Loads, validates, and matches vehicle profiles from repo + user override dirs."""

    def __init__(
        self,
        profiles_dir: str | Path | None = None,
        user_profiles_dir: str | Path | None = None,
        schema_path: str | Path | None = None,
    ) -> None:
        self._base_dir = Path(profiles_dir) if profiles_dir is not None else DEFAULT_PROFILES_DIR
        env_user = os.environ.get("OBD2_PROFILES_DIR")
        if user_profiles_dir is not None:
            self._user_dir: Path | None = Path(user_profiles_dir)
        elif env_user:
            self._user_dir = Path(env_user)
        else:
            self._user_dir = DEFAULT_USER_PROFILES_DIR

        self._schema = _load_schema(Path(schema_path) if schema_path else None)
        self._validator = jsonschema.Draft202012Validator(self._schema)
        self._profiles: dict[str, dict[str, Any]] = {}
        self._sources: dict[str, str] = {}
        self.reload()

    def reload(self) -> None:
        self._profiles = {}
        self._sources = {}
        for directory in (self._base_dir, self._user_dir):
            if directory is None or not directory.exists():
                continue
            for path in _iter_profile_files(directory):
                try:
                    data = self.load_and_validate(path)
                except Exception as exc:
                    log.warning("Skipping invalid profile %s: %s", path, exc)
                    continue
                pid = data["id"]
                self._profiles[pid] = data
                self._sources[pid] = str(path)

    def load_and_validate(self, path: Path) -> dict[str, Any]:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        self._validator.validate(data)
        return data

    def validate_dict(self, data: dict[str, Any]) -> None:
        self._validator.validate(data)

    def list_profiles(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for pid, prof in sorted(self._profiles.items()):
            items.append({
                "id": pid,
                "make": prof["make"],
                "model": prof["model"],
                "years": prof["years"],
                "engine": prof.get("engine"),
                "platform": prof.get("platform"),
                "watch_presets": list(prof.get("watch_presets", {}).keys()),
                "ecu_keys": list(prof.get("ecus", {}).keys()),
                "source": self._sources.get(pid),
            })
        return items

    def get_profile(self, profile_id: str) -> dict[str, Any] | None:
        prof = self._profiles.get(profile_id)
        if prof is None:
            return None
        return {**prof, "_source": self._sources.get(profile_id)}

    def match_vehicle(
        self,
        vin: str | None = None,
        cal_id: str | None = None,
        ecu_name: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the best matching profile using precedence: cal_id > vin_prefix/regex > ecu_name."""
        vin_u = vin.strip().upper() if vin else ""
        cal_u = cal_id.strip().upper() if cal_id else ""
        ecu_u = ecu_name.strip().upper() if ecu_name else ""

        best_score = 0
        best_id: str | None = None
        for pid, prof in self._profiles.items():
            m = prof.get("match") or {}
            score = 0

            if cal_u:
                cal_ids = {c.strip().upper() for c in m.get("cal_ids", [])}
                if cal_u in cal_ids:
                    score += 100

            if vin_u:
                for prefix in m.get("vin_prefixes", []):
                    p_u = prefix.strip().upper()
                    if p_u and vin_u.startswith(p_u):
                        score = max(score, score + 50 + len(p_u))
                        break
                vin_rx = m.get("vin_regex")
                if vin_rx:
                    try:
                        if re.search(vin_rx, vin_u):
                            score += 45
                    except re.error:
                        log.warning("Invalid vin_regex in profile %s: %r", pid, vin_rx)

            if ecu_u:
                ecu_names = {e.strip().upper() for e in m.get("ecu_names", [])}
                if ecu_u in ecu_names:
                    score += 10

            if score > best_score:
                best_score = score
                best_id = pid

        if best_id is None:
            return None
        return self.get_profile(best_id)

    def summarize_profile(self, prof: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": prof["id"],
            "make": prof["make"],
            "model": prof["model"],
            "years": prof["years"],
            "engine": prof.get("engine"),
            "platform": prof.get("platform"),
            "watch_presets": list(prof.get("watch_presets", {}).keys()),
            "known_issues": prof.get("known_issues", []),
        }


def describe_dtc_with_profile(
    code: str,
    fallback_description: str,
    profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {"code": code, "description": fallback_description}
    if not profile:
        return out
    override = (profile.get("dtc_overrides") or {}).get(code.upper())
    if override:
        out["description"] = override.get("description", fallback_description)
        if override.get("common_causes"):
            out["common_causes"] = override["common_causes"]
        if override.get("diagnostic_steps"):
            out["diagnostic_steps"] = override["diagnostic_steps"]
        out["profile_source"] = profile.get("id")
    return out
