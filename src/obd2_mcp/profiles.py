"""Declarative JSON vehicle profile loader, inheritance resolver, validator, and matcher."""

from __future__ import annotations

import copy
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

import jsonschema

from .pids import resolve_pid
from .pii_guard import scan_text

log = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PROFILES_DIR = _REPO_ROOT / "profiles"
DEFAULT_USER_PROFILES_DIR = Path.home() / ".config" / "obd2-mcp" / "profiles"
DEFAULT_SCHEMA_PATH = DEFAULT_PROFILES_DIR / "schema.json"

_MAX_EXTENDS_DEPTH = 3
_SAFE_SLUG_RE = re.compile(r"[^a-z0-9._-]+")
_WHITESPACE_RE = re.compile(r"\s+")
_VIN_YEAR_2010_TO_2025: dict[str, int] = {
    "A": 2010,
    "B": 2011,
    "C": 2012,
    "D": 2013,
    "E": 2014,
    "F": 2015,
    "G": 2016,
    "H": 2017,
    "J": 2018,
    "K": 2019,
    "L": 2020,
    "M": 2021,
    "N": 2022,
    "P": 2023,
    "R": 2024,
    "S": 2025,
}
_VIN_YEAR_AMBIGUOUS_1996_2026: dict[str, tuple[int, int]] = {
    "T": (1996, 2026),
    "V": (1997, 2027),
    "W": (1998, 2028),
    "X": (1999, 2029),
    "Y": (2000, 2030),
}


def decode_vin_model_year(vin: str | None) -> int | None:
    """Decode model year from VIN position 10 (index 9) for the OBD-II era (1996-2030)."""
    if not vin:
        return None
    v = vin.strip().upper()
    if len(v) != 17:
        return None
    code = v[9]
    if code in _VIN_YEAR_2010_TO_2025:
        return _VIN_YEAR_2010_TO_2025[code]
    if code in _VIN_YEAR_AMBIGUOUS_1996_2026:
        early, late = _VIN_YEAR_AMBIGUOUS_1996_2026[code]
        return late if v[6].isalpha() else early
    if "1" <= code <= "9":
        return 2000 + int(code)
    return None


def _year_in_profile(year: int | None, years_spec: Any) -> bool:
    if year is None or not years_spec:
        return False
    if isinstance(years_spec, list):
        return year in years_spec
    if isinstance(years_spec, dict):
        lo = years_spec.get("min")
        hi = years_spec.get("max")
        if isinstance(lo, int) and isinstance(hi, int):
            return lo <= year <= hi
    return False


def _normalize_protocol(protocol: str | None) -> str:
    if not protocol:
        return ""
    norm = _WHITESPACE_RE.sub(" ", protocol.strip()).upper()
    if norm.startswith("AUTO,"):
        norm = norm[5:].strip()
    elif norm.startswith("AUTO "):
        norm = norm[5:].strip()
    if not norm or norm in {"AUTO", "UNKNOWN", "?"}:
        return ""
    return norm


def _protocol_matches(norm_detected: str, allowed: list[str]) -> bool:
    for candidate in allowed:
        norm_cand = _normalize_protocol(candidate)
        if norm_cand and (norm_detected == norm_cand or norm_cand in norm_detected):
            return True
    return False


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


def _profile_kind(prof: dict[str, Any]) -> str:
    return str(prof.get("kind") or "vehicle")


def _dedupe_str_list(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _merge_keyed_list(
    base: list[dict[str, Any]],
    overlay: list[dict[str, Any]],
    key: str = "id",
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    index_by_key: dict[str, int] = {}
    for item in base:
        item_copy = copy.deepcopy(item)
        item_key = item_copy.get(key)
        if item_key is not None:
            index_by_key[str(item_key)] = len(merged)
        merged.append(item_copy)
    for item in overlay:
        item_copy = copy.deepcopy(item)
        item_key = item_copy.get(key)
        if item_key is not None and str(item_key) in index_by_key:
            merged[index_by_key[str(item_key)]] = item_copy
        else:
            if item_key is not None:
                index_by_key[str(item_key)] = len(merged)
            merged.append(item_copy)
    return merged


def _merge_known_issues(
    base: list[dict[str, Any]],
    overlay: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Prepend overlay issues, then include base issues not duplicated by symptom."""
    out: list[dict[str, Any]] = []
    seen_symptoms: set[str] = set()
    for item in (*overlay, *base):
        symptom = str(item.get("symptom", "")).strip()
        if symptom and symptom in seen_symptoms:
            continue
        if symptom:
            seen_symptoms.add(symptom)
        out.append(copy.deepcopy(item))
    return out


def _merge_quirks(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    base_notes = list(base.get("notes") or [])
    overlay_notes = list(overlay.get("notes") or [])
    for k, v in overlay.items():
        if k == "notes":
            continue
        out[k] = copy.deepcopy(v)
    combined_notes = _dedupe_str_list(base_notes + overlay_notes)
    if combined_notes:
        out["notes"] = combined_notes
    return out


def _merge_dict_of_dicts(
    base: dict[str, dict[str, Any]],
    overlay: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    out = copy.deepcopy(base)
    for k, v in overlay.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = {**out[k], **copy.deepcopy(v)}
        else:
            out[k] = copy.deepcopy(v)
    return out


def _merge_profiles(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Merge overlay profile on top of base profile (traits -> parent -> child).

    Note: ``match`` rules are intentionally NOT inherited from base profiles so
    child vehicle profiles never accidentally inherit broad WMI prefixes.
    """
    out = copy.deepcopy(base)
    for scalar in (
        "$schema",
        "id",
        "schema_version",
        "kind",
        "extends",
        "traits",
        "make",
        "model",
        "years",
        "engine",
        "platform",
        "notes",
    ):
        if scalar in overlay:
            out[scalar] = copy.deepcopy(overlay[scalar])

    if "quirks" in overlay:
        out["quirks"] = _merge_quirks(out.get("quirks") or {}, overlay["quirks"])

    for dict_field in ("ecus", "dtc_overrides", "watch_presets"):
        if dict_field in overlay:
            out[dict_field] = _merge_dict_of_dicts(
                out.get(dict_field) or {},
                overlay[dict_field],
            )

    for list_field in ("enhanced_pids", "actuators"):
        if list_field in overlay:
            out[list_field] = _merge_keyed_list(
                out.get(list_field) or [],
                overlay[list_field],
                key="id",
            )

    if "known_issues" in overlay:
        out["known_issues"] = _merge_known_issues(
            out.get("known_issues") or [],
            overlay["known_issues"],
        )

    # Always keep only overlay's match block (never inherit parent match rules)
    if "match" in overlay:
        out["match"] = copy.deepcopy(overlay["match"])
    else:
        out.pop("match", None)

    return out


EXCLUDED_ACTUATOR_SERVICES = (
    "04",
    "10",
    "11",
    "14",
    "27",
    "28",
    "2E",
    "34",
    "36",
    "37",
    "3B",
    "3D",
    "85",
    "B8",
)
EXCLUDED_ECU_TOKENS = frozenset({
    "abs",
    "esp",
    "esc",
    "ebcm",
    "srs",
    "airbag",
    "airbags",
    "rcm",
    "orc",
    "sdm",
    "eps",
    "pscm",
    "ehps",
    "brake",
    "brakes",
    "steer",
    "steering",
    "immo",
    "immobilizer",
    "skreem",
    "pats",
    "security",
})
EXCLUDED_ACTUATOR_KEYWORDS = (
    "abs",
    "srs",
    "airbag",
    "eps",
    "brake",
    "steering",
    "immobilizer",
    "immo",
    "key_prog",
    "dpf_regen",
    "spark_cut",
    "ignition_cut",
    "ignition_advance",
    "timing_advance",
    "ecu_flash",
    "reprogram",
)


def _compact_hex_cmd(cmd: str | None) -> str:
    return (cmd or "").strip().upper().replace(" ", "")


def validate_actuator_static(
    actuator: dict[str, Any],
    ecus: dict[str, Any] | None = None,
) -> None:
    """Statically validate an actuator entry against permanent safety exclusions.

    Raises ValueError if the entry violates any exclusion rule in
    docs/specs/bidirectional-safety-spec.md.
    """
    act_id = str(actuator.get("id") or "").strip()
    act_name = str(actuator.get("name") or "").strip()
    ecu_key = str(actuator.get("ecu") or "").strip().lower()
    kind = str(actuator.get("kind") or "io_control").strip().lower()
    engine_state = str(actuator.get("engine_state") or "").strip()

    ecu_tokens = {tok for tok in re.split(r"[^a-z0-9]+", ecu_key) if tok}
    bad_ecu = sorted(ecu_tokens & EXCLUDED_ECU_TOKENS)
    if bad_ecu:
        raise ValueError(
            f"Actuator {act_id!r} targets excluded safety-critical ECU token(s) {bad_ecu}"
        )

    haystack = f"{act_id} {act_name}".lower()
    haystack_tokens = {tok for tok in re.split(r"[^a-z0-9]+", haystack) if tok}
    haystack_norm = re.sub(r"[^a-z0-9]+", "_", haystack).strip("_")
    for kw in EXCLUDED_ACTUATOR_KEYWORDS:
        if "_" in kw:
            matched = kw in haystack_norm
        else:
            matched = kw in haystack_tokens
        if matched:
            raise ValueError(
                f"Actuator {act_id!r} matches permanently excluded capability keyword {kw!r}"
            )

    max_dur = actuator.get("max_duration_s")
    if max_dur is None or not (1.0 <= float(max_dur) <= 30.0):
        raise ValueError(
            f"Actuator {act_id!r} max_duration_s must be within [1, 30], got {max_dur!r}"
        )

    # Transmission solenoid / TCM checks must strictly be KOEO only (RPM == 0).
    is_trans_solenoid = (
        act_id.lower().startswith("trans_solenoid")
        or ("solenoid" in haystack_tokens and (ecu_key == "tcm" or "trans" in haystack_tokens or "transmission" in haystack_tokens))
    )
    if is_trans_solenoid and engine_state != "koeo_only":
        raise ValueError(
            f"Transmission solenoid actuator {act_id!r} must have engine_state='koeo_only', got {engine_state!r}"
        )

    # Validate session_cmd (if present and not TBD)
    session_cmd = str(actuator.get("session_cmd") or "").strip()
    if session_cmd and session_cmd.upper() != "TBD":
        sc = _compact_hex_cmd(session_cmd)
        if sc.startswith(("AT", "ST")):
            raise ValueError(f"Actuator {act_id!r} session_cmd must not be an AT/ST command: {session_cmd!r}")
        if not sc.startswith("10"):
            raise ValueError(f"Actuator {act_id!r} session_cmd must start with DiagnosticSessionControl '10': {session_cmd!r}")
        if sc == "1002" or sc.startswith("1002"):
            raise ValueError(f"Actuator {act_id!r} session_cmd forbids programming session '10 02'")

    # Validate control / release / routine commands
    cmd_fields = (
        ("control_cmd_template", actuator.get("control_cmd_template")),
        ("release_cmd", actuator.get("release_cmd")),
        ("routine_status_cmd", actuator.get("routine_status_cmd")),
        ("routine_stop_cmd", actuator.get("routine_stop_cmd")),
    )
    for field_name, raw_cmd in cmd_fields:
        val = str(raw_cmd or "").strip()
        if not val or val.upper() == "TBD":
            continue
        # Remove template placeholders before checking prefixes
        cleaned = re.sub(r"\{[a-zA-Z0-9_]+\}", "00", val)
        compact = _compact_hex_cmd(cleaned)
        if compact.startswith(("AT", "ST")):
            raise ValueError(
                f"Actuator {act_id!r} {field_name} must not use adapter control commands: {val!r}"
            )
        for svc in EXCLUDED_ACTUATOR_SERVICES:
            if compact.startswith(svc):
                raise ValueError(
                    f"Actuator {act_id!r} {field_name} references excluded service '{svc}': {val!r}"
                )
        if kind == "io_control" and field_name in ("control_cmd_template", "release_cmd"):
            if not compact.startswith(("2F", "30")):
                raise ValueError(
                    f"Actuator {act_id!r} (io_control) {field_name} must start with '2F' or '30': {val!r}"
                )
        if kind == "routine_control":
            if field_name == "control_cmd_template" and not compact.startswith("3101"):
                raise ValueError(
                    f"Actuator {act_id!r} (routine_control) {field_name} must start with '31 01': {val!r}"
                )
            if field_name == "routine_status_cmd" and not compact.startswith("3103"):
                raise ValueError(
                    f"Actuator {act_id!r} (routine_control) {field_name} must start with '31 03': {val!r}"
                )
            if field_name == "routine_stop_cmd" and not compact.startswith("3102"):
                raise ValueError(
                    f"Actuator {act_id!r} (routine_control) {field_name} must start with '31 02': {val!r}"
                )

    if ecus is not None and ecu_key and ecu_key not in {k.lower() for k in ecus}:
        # Only raise if ecus dict is non-empty and actuator explicitly names an unknown ECU
        if ecus:
            raise ValueError(
                f"Actuator {act_id!r} references unknown ECU {actuator.get('ecu')!r}"
            )


def _sanitize_filename(filename: str) -> str:
    raw = filename.strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw:
        raise ValueError(f"Invalid profile filename: {filename!r}")
    if raw.lower() == "schema.json" or raw.startswith("_"):
        raise ValueError(f"Reserved profile filename cannot be loaded: {filename!r}")
    if raw.lower().endswith(".json"):
        raw = raw[:-5]
    stem = _SAFE_SLUG_RE.sub("-", raw.lower()).strip("-.")
    if not stem or stem == "schema" or stem.startswith("_"):
        raise ValueError(f"Invalid profile filename: {filename!r}")
    return f"{stem}.json"


class ProfileRegistry:
    """Loads, validates, resolves inheritance, saves, and matches vehicle profiles."""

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
        self._raw_profiles: dict[str, dict[str, Any]] = {}
        self._profiles: dict[str, dict[str, Any]] = {}
        self._sources: dict[str, str] = {}
        self._chains: dict[str, list[str]] = {}
        self.reload()

    def reload(self) -> None:
        self._raw_profiles = {}
        self._profiles = {}
        self._sources = {}
        self._chains = {}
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
                self._raw_profiles[pid] = data
                self._sources[pid] = str(path)

        for pid in list(self._raw_profiles.keys()):
            try:
                resolved, chain = self._resolve_profile(pid, stack=())
            except Exception as exc:
                log.warning("Skipping profile %s (resolution error): %s", pid, exc)
                continue
            self._profiles[pid] = resolved
            self._chains[pid] = chain

    def _resolve_profile(
        self,
        profile_id: str,
        stack: tuple[str, ...],
        depth: int = 0,
    ) -> tuple[dict[str, Any], list[str]]:
        if profile_id in stack:
            cycle = " -> ".join((*stack, profile_id))
            raise ValueError(f"Profile inheritance cycle detected: {cycle}")
        if depth > _MAX_EXTENDS_DEPTH:
            raise ValueError(
                f"Profile inheritance depth exceeded ({_MAX_EXTENDS_DEPTH}) at {profile_id!r}"
            )
        raw = self._raw_profiles.get(profile_id)
        if raw is None:
            raise ValueError(f"Referenced profile {profile_id!r} not found")

        new_stack = (*stack, profile_id)
        merged: dict[str, Any] = {}
        chain: list[str] = []

        parent_id = raw.get("extends")
        if parent_id:
            parent_resolved, parent_chain = self._resolve_profile(
                parent_id,
                stack=new_stack,
                depth=depth + 1,
            )
            merged = parent_resolved
            chain.extend(parent_chain)

        for trait_id in raw.get("traits") or []:
            trait_resolved, trait_chain = self._resolve_profile(
                trait_id,
                stack=new_stack,
                depth=depth + 1,
            )
            merged = _merge_profiles(merged, trait_resolved)
            for cid in trait_chain:
                if cid not in chain:
                    chain.append(cid)

        merged = _merge_profiles(merged, raw) if merged else copy.deepcopy(raw)
        # Never inherit kind from parent/traits; omitted kind always defaults to "vehicle".
        merged["kind"] = _profile_kind(raw)
        if profile_id not in chain:
            chain.append(profile_id)

        # On non-trait profiles, drop any headerless ECU template stubs inherited from traits.
        if _profile_kind(merged) != "trait" and isinstance(merged.get("ecus"), dict):
            cleaned_ecus: dict[str, dict[str, Any]] = {}
            for ecu_key, ecu_cfg in merged["ecus"].items():
                if ecu_cfg.get("tx_header"):
                    cleaned_ecus[ecu_key] = ecu_cfg
            merged["ecus"] = cleaned_ecus

        return merged, chain

    def load_and_validate(self, path: Path) -> dict[str, Any]:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        self._validator.validate(data)
        return data

    def validate_dict(self, data: dict[str, Any]) -> None:
        self._validator.validate(data)

    def list_profiles(self, include_traits: bool = False) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for pid, prof in sorted(self._profiles.items()):
            kind = _profile_kind(prof)
            if kind == "trait" and not include_traits:
                continue
            verified_count = sum(
                1
                for ep in (prof.get("enhanced_pids") or [])
                if ep.get("status") == "verified"
            )
            items.append({
                "id": pid,
                "kind": kind,
                "extends": self._raw_profiles.get(pid, {}).get("extends"),
                "traits": self._raw_profiles.get(pid, {}).get("traits") or [],
                "make": prof.get("make"),
                "model": prof.get("model"),
                "years": prof.get("years"),
                "engine": prof.get("engine"),
                "platform": prof.get("platform"),
                "watch_presets": list((prof.get("watch_presets") or {}).keys()),
                "ecu_keys": list((prof.get("ecus") or {}).keys()),
                "verified_enhanced_pids": verified_count,
                "source": self._sources.get(pid),
            })
        return items

    def get_profile(self, profile_id: str) -> dict[str, Any] | None:
        prof = self._profiles.get(profile_id)
        if prof is None:
            return None
        return {
            **copy.deepcopy(prof),
            "_source": self._sources.get(profile_id),
            "_inheritance_chain": list(self._chains.get(profile_id, [profile_id])),
        }

    def match_vehicle(
        self,
        vin: str | None = None,
        cal_id: str | None = None,
        ecu_name: str | None = None,
        protocol: str | None = None,
    ) -> dict[str, Any] | None:
        """Return the best matching profile with protocol filtering, year scoring, and confidence.

        Traits are never matched directly. Scoring combines:
        - cal_id exact match (+100)
        - longest vin_prefixes match (+50 + len(prefix)) and/or vin_regex (+45)
        - ecu_names exact match (+10)
        - VIN position-10 model-year match against years (+15, only when identity score > 0)
        - vehicle specificity bonus (+5, only when identity score > 0 and kind == "vehicle")
        - match.protocols tiebreaker (+2, only when identity score > 0 and protocol matched)
        """
        vin_u = vin.strip().upper() if vin else ""
        cal_u = cal_id.strip().upper() if cal_id else ""
        ecu_u = ecu_name.strip().upper() if ecu_name else ""
        norm_proto = _normalize_protocol(protocol)
        vin_year = decode_vin_model_year(vin_u)

        best_score = 0
        best_id: str | None = None
        best_confidence: str | None = None
        best_details: dict[str, Any] | None = None

        for pid, prof in sorted(self._profiles.items()):
            kind = _profile_kind(prof)
            if kind == "trait":
                continue
            m = prof.get("match") or {}
            allowed_protos = list(m.get("protocols") or [])
            proto_matched = False
            if norm_proto and allowed_protos:
                if not _protocol_matches(norm_proto, allowed_protos):
                    continue
                proto_matched = True

            score = 0
            cal_hit = False
            vin_hit = False
            matched_vin_prefix: str | None = None
            ecu_hit = False

            if cal_u:
                cal_ids = {c.strip().upper() for c in m.get("cal_ids", [])}
                if cal_u in cal_ids:
                    score += 100
                    cal_hit = True

            if vin_u:
                best_prefix_len = 0
                for prefix in m.get("vin_prefixes", []):
                    p_u = prefix.strip().upper()
                    if p_u and vin_u.startswith(p_u) and len(p_u) > best_prefix_len:
                        best_prefix_len = len(p_u)
                        matched_vin_prefix = p_u
                if best_prefix_len > 0:
                    score += 50 + best_prefix_len
                    vin_hit = True
                vin_rx = m.get("vin_regex")
                if vin_rx:
                    try:
                        if re.search(vin_rx, vin_u):
                            score += 45
                            vin_hit = True
                    except re.error:
                        log.warning("Invalid vin_regex in profile %s: %r", pid, vin_rx)

            if ecu_u:
                ecu_names = {e.strip().upper() for e in m.get("ecu_names", [])}
                if ecu_u in ecu_names:
                    score += 10
                    ecu_hit = True

            if score == 0:
                continue

            year_hit = _year_in_profile(vin_year, prof.get("years"))
            if year_hit:
                score += 15
            if kind == "vehicle":
                score += 5
            if proto_matched:
                score += 2

            if kind == "make":
                confidence = "make_fallback"
            elif cal_hit:
                confidence = "exact_cal_id"
            elif vin_hit and year_hit:
                confidence = "exact_year_vin"
            elif vin_hit:
                confidence = "sibling_vin_prefix"
            else:
                confidence = "ecu_name"

            if score > best_score:
                best_score = score
                best_id = pid
                best_confidence = confidence
                best_details = {
                    "score": score,
                    "matched_cal_id": cal_hit,
                    "matched_vin_prefix": matched_vin_prefix,
                    "vin_model_year": vin_year,
                    "year_in_profile": year_hit,
                    "protocol_matched": proto_matched,
                }

        if best_id is None:
            return None
        result = self.get_profile(best_id)
        if result is None:
            return None
        result["_match_confidence"] = best_confidence
        result["_match_details"] = best_details
        return result

    def summarize_profile(self, prof: dict[str, Any]) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": prof["id"],
            "kind": _profile_kind(prof),
            "make": prof.get("make"),
            "model": prof.get("model"),
            "years": prof.get("years"),
            "engine": prof.get("engine"),
            "platform": prof.get("platform"),
            "quirks": prof.get("quirks") or {},
            "watch_presets": list((prof.get("watch_presets") or {}).keys()),
            "known_issues": prof.get("known_issues") or [],
            "inheritance_chain": list(prof.get("_inheritance_chain") or [prof["id"]]),
            "match_confidence": prof.get("_match_confidence"),
        }
        if prof.get("_match_details") is not None:
            out["match_details"] = copy.deepcopy(prof["_match_details"])
        return out

    def save_profile(
        self,
        profile: dict[str, Any],
        scope: str = "user",
        filename: str | None = None,
    ) -> dict[str, Any]:
        """Validate, safety-check, write, and hot-reload a declarative profile."""
        self.validate_dict(profile)
        pid = profile["id"]
        kind = _profile_kind(profile)

        parent_id = profile.get("extends")
        if parent_id and parent_id not in self._raw_profiles:
            raise ValueError(f"Unknown parent profile in extends: {parent_id!r}")
        for trait_id in profile.get("traits") or []:
            if trait_id not in self._raw_profiles:
                raise ValueError(f"Unknown trait profile: {trait_id!r}")

        for preset_name, preset_cfg in (profile.get("watch_presets") or {}).items():
            for p in preset_cfg["pids"]:
                if resolve_pid(p) is None:
                    raise ValueError(
                        f"Unknown PID {p!r} in watch_presets.{preset_name}"
                    )

        for actuator in profile.get("actuators") or []:
            if actuator.get("status") == "verified":
                raise ValueError(
                    "Cannot save unverified/live actuators with status='verified' via save_profile"
                )
            validate_actuator_static(actuator, ecus=profile.get("ecus") or None)

        if scope == "repo":
            findings = scan_text(
                json.dumps(profile, indent=2),
                path=pid,
                respect_allow_markers=False,
            )
            if findings:
                details = "; ".join(f"[{f.kind}] {f.message}" for f in findings)
                raise ValueError(
                    f"Refusing to save profile {pid!r} to repo — possible personal identifiers detected: {details}"
                )

        # Pre-validate inheritance resolution BEFORE writing to disk.
        had_existing = pid in self._raw_profiles
        prev_raw = self._raw_profiles.get(pid)
        self._raw_profiles[pid] = copy.deepcopy(profile)
        try:
            _, preview_chain = self._resolve_profile(pid, stack=())
        finally:
            if had_existing and prev_raw is not None:
                self._raw_profiles[pid] = prev_raw
            else:
                self._raw_profiles.pop(pid, None)

        if scope == "user":
            if self._user_dir is None:
                raise ValueError("No user profiles directory configured.")
            dest_dir = self._user_dir
        elif scope == "repo":
            if kind == "trait":
                dest_dir = self._base_dir / "traits"
            elif kind == "make":
                dest_dir = self._base_dir / "makes"
            else:
                make_slug = _SAFE_SLUG_RE.sub(
                    "-",
                    str(profile.get("make") or "custom").lower(),
                ).strip("-") or "custom"
                dest_dir = self._base_dir / make_slug
        else:
            raise ValueError(f"Invalid scope {scope!r}. Use 'user' or 'repo'.")

        if filename:
            fname = _sanitize_filename(filename)
        elif pid in self._sources and Path(self._sources[pid]).parent.resolve() == dest_dir.resolve():
            fname = Path(self._sources[pid]).name
        else:
            fname = _sanitize_filename(f"{pid}.json")

        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / fname
        dest.write_text(json.dumps(profile, indent=2) + "\n", encoding="utf-8")

        self.reload()
        if pid not in self._profiles:
            raise ValueError(
                f"Profile {pid!r} was written to {dest} but failed resolution during reload."
            )
        return {
            "saved": True,
            "path": str(dest),
            "profile_id": pid,
            "kind": kind,
            "scope": scope,
            "inheritance_chain": list(self._chains.get(pid, preview_chain)),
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
