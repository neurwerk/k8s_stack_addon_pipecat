# Copyright (c) 2026 neurwerk
# SPDX-License-Identifier: MIT
# Adapted from shared Tooling commit 4565779e7dacbf43c6f3f0868fc4c491d02b415b.
"""Validate Pipecat settings without network access, credentials or custody actions."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import cast
from urllib.parse import urlsplit

from k8s_stack_tooling.addons import Addon, Selection, expand_setup
from k8s_stack_tooling.gateway_catalog.values import merge_values

_ID = re.compile(r"[a-z](?:[a-z0-9-]{0,38}[a-z0-9])?")
_SLUG = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}")
_PROVIDER_GRANT = re.compile(r"provider:[a-z0-9][a-z0-9-]{0,47}:global-use")
_BRIDGE = "auth-keycloak-api-key-bridge"
_RESERVED_IDS = {"turn", "product-values", "channel-controller", "channel-config"}
_DICTATION_PREFIX = "pipecat-stt-"
_DICTATION_MODEL = "self-hosted/stt-general"
_DICTATION_PERMISSIONS = ["llm:invoke", f"model:{_DICTATION_MODEL}:invoke"]
_NATIVE_SPEECH_PATH = "/self-hosted/api/v1"
_DNS_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_GATEWAY_AUTHORITY = re.compile(rf"{_DNS_LABEL}(?:\.{_DNS_LABEL})*\.?(?::[1-9][0-9]{{0,4}})?")


class SelectionError(ValueError):
    """Invalid Pipecat configuration; supplied values are never included in errors."""


@dataclass(frozen=True)
class PipecatBot:
    """Identify selected credentials, independently of voice-session availability."""

    id: str
    gateway: bool
    speech: tuple[str, ...]

    def __post_init__(self) -> None:
        if (
            not _ID.fullmatch(self.id)
            or self.id in _RESERVED_IDS
            or any(
                field not in ("sttApiKey", "ttsApiKey", "diarizationApiKey")
                for field in self.speech
            )
        ):
            raise SelectionError("Invalid Pipecat bot credential selection")


@dataclass(frozen=True)
class PipecatSelection:
    """Keep active features separate from managed credential ownership."""

    oidc: bool
    turn: bool
    bots: tuple[PipecatBot, ...]
    managed: bool
    stt_dictation: frozenset[str] = frozenset()


def select_pipecat_values(client_values: object, product_values: object) -> PipecatSelection:
    """Merge fixed shared/product inputs in the same order as the Helm releases."""
    if not isinstance(client_values, dict) or not isinstance(product_values, dict):
        raise SelectionError("Invalid Pipecat values")
    shared = _settings(client_values, "pipecat")
    overrides = _settings(product_values, "pipecat")
    from copy import deepcopy

    combined = deepcopy(shared)
    merge_values(combined, deepcopy(overrides))
    return select_pipecat(combined)


def validate_selection(addon: Addon, selection: Selection, product: object) -> None:
    """Compare product semantics with client selection; never generate a setup plan."""
    domain = select_pipecat(product)
    selected = next((row for row in selection.addons if row.id == "pipecat"), None)
    if selected is None:
        raise SelectionError("Pipecat is missing from complete selection")
    expected = {
        "oidc": domain.oidc,
        "turn": domain.turn,
        "managed-oidc": domain.managed and domain.oidc,
        "managed-turn": domain.managed and domain.turn,
    }
    if addon.spec.features | selected.features != expected:
        raise SelectionError("Pipecat shared features differ from product settings")
    instances = {row.id: row for row in selected.instances}
    if set(instances) != {bot.id for bot in domain.bots}:
        raise SelectionError("Pipecat instances must match all selected bots")
    recipes = {recipe.id: recipe for recipe in addon.spec.instance_recipes}
    for bot in domain.bots:
        instance = instances[bot.id]
        if instance.recipe != "bot":
            raise SelectionError("Pipecat bot requires the bot recipe")
        declared = recipes[instance.recipe].features
        features = declared | instance.features
        expected = {
            "runtime": bot.gateway or bool(bot.speech),
            "gateway": bot.gateway,
            "stt": "sttApiKey" in bot.speech,
            "tts": "ttsApiKey" in bot.speech,
            "diarization": "diarizationApiKey" in bot.speech,
        }
        dictation = bot.id in domain.stt_dictation
        if "stt-dictation" in declared or dictation:
            expected["stt-dictation"] = dictation
        if features != expected:
            raise SelectionError("Pipecat bot features differ from product settings")
    expand_setup(addon, selected)


def select_pipecat(product: object) -> PipecatSelection:
    if not isinstance(product, dict) or product.get("enabled") is not True:
        raise SelectionError("Pipecat must be explicitly enabled")
    sync = _settings(product, "secretSync")
    managed = _enabled(sync, False)
    stores = _settings(sync, "stores")
    if managed and any(
        stores.get(namespace, f"{namespace}-openbao-secret-store")
        != f"{namespace}-openbao-secret-store"
        for namespace in ("pipecat", "auth-keycloak", _BRIDGE)
    ):
        raise SelectionError("Pipecat delivery requires the reviewed namespace-local SecretStores")
    rows = product.get("bots", [])
    if not isinstance(rows, list) or len(rows) > 32:
        raise SelectionError("Invalid Pipecat bot catalog")
    dictation = _dictation_bots(product, managed)
    deliveries = product.get("secretDeliveries", [])
    if not isinstance(deliveries, list):
        raise SelectionError("Invalid generic Secret deliveries")
    for delivery in deliveries:
        _reject_dictation_secret(_secret_name(delivery))
    identities: set[str] = set()
    slugs: set[str] = set()
    bots: list[PipecatBot] = []
    for row in rows:
        if not isinstance(row, dict):
            raise SelectionError("Invalid Pipecat bot catalog")
        identity = row.get("id")
        slug = row.get("urlSlug", identity)
        if (
            not isinstance(identity, str)
            or not _ID.fullmatch(identity)
            or identity in identities
            or identity in _RESERVED_IDS
            or not isinstance(slug, str)
            or not _SLUG.fullmatch(slug)
            or slug in slugs
            or slug in ("healthz", "assets")
            or type(row.get("anonymous")) is not bool
            or type(row.get("sessionsEnabled", False)) is not bool
            or type(row.get("enabled", True)) is not bool
        ):
            raise SelectionError("Invalid or duplicate Pipecat bot ID or URL slug")
        identities.add(identity)
        slugs.add(slug)
        anonymous = row["anonymous"]
        stt_dictation = identity in dictation
        _validate_dictation_binding(row, identity, anonymous, stt_dictation, product)
        bot = _select_bot(row, identity, anonymous, managed)
        if bot.gateway or stt_dictation:
            approval = _settings(_settings(product, "machineIdentityApprovals"), identity)
            if stt_dictation:
                _validate_approval(approval, f"pipecat-stt-{identity}", _DICTATION_PERMISSIONS)
            else:
                _validate_approval(
                    approval, f"pipecat-bot-{identity}", cast(list[str], row["gatewayPermissions"])
                )
        bots.append(bot)
    if not dictation <= identities:
        raise SelectionError("Managed STT dictation must select an existing protected bot")
    oidc = _settings(product, "oidc")
    _reject_dictation_secret(oidc.get("secretName"))
    oidc_enabled = _enabled(oidc, bool(rows))
    if rows and not oidc_enabled:
        raise SelectionError("All Pipecat bots require OIDC, including anonymous and disabled bots")
    if (
        managed
        and oidc_enabled
        and (
            oidc.get("clientId", "pipecat") != "pipecat"
            or oidc.get("secretName", "pipecat-oidc-secret") != "pipecat-oidc-secret"
            or oidc.get("secretKey", "clientSecret") != "clientSecret"
        )
    ):
        raise SelectionError("Pipecat OIDC requires the reviewed client and Secret reference")
    turn = _settings(product, "turn")
    _reject_dictation_secret(turn.get("secretName"))
    turn_enabled = _enabled(turn, False)
    if (
        managed
        and turn_enabled
        and turn.get("secretName", "pipecat-turn-secret") != "pipecat-turn-secret"
    ):
        raise SelectionError("Managed Pipecat TURN requires the reviewed Secret reference")
    return PipecatSelection(oidc_enabled, turn_enabled, tuple(bots), managed, dictation)


def _dictation_bots(product: dict[str, object], managed: bool) -> frozenset[str]:
    selected = product.get("sttDictation", [])
    if (
        not isinstance(selected, list)
        or len(selected) > 32
        or not all(isinstance(bot, str) and _ID.fullmatch(bot) for bot in selected)
        or len(selected) != len(set(selected))
        or (selected and not managed)
    ):
        raise SelectionError("Invalid managed STT dictation selection")
    return frozenset(selected)


def _validate_approval(approval: dict[str, object], client_id: str, permissions: list[str]) -> None:
    approved_permissions = approval.get("gatewayPermissions")
    if (
        set(approval) != {"clientId", "realmRoles", "gatewayPermissions", "audiences"}
        or approval.get("clientId") != client_id
        or approval.get("realmRoles") != []
        or approval.get("audiences") != ["agentgateway"]
        or not isinstance(approved_permissions, list)
        or not all(isinstance(value, str) for value in approved_permissions)
        or sorted(approved_permissions) != sorted(permissions)
    ):
        raise SelectionError("Pipecat machine requires explicit matching client approval")


def _is_dictation_secret(name: object) -> bool:
    return isinstance(name, str) and name.startswith(_DICTATION_PREFIX)


def _reject_dictation_secret(name: object) -> None:
    if _is_dictation_secret(name):
        raise SelectionError("Managed STT Secrets are reserved for the owning bot's STT caller")


def _secret_name(reference: object) -> object:
    return reference.get("name") if isinstance(reference, dict) else None


def _speech_address(value: object, *, https_only: bool) -> tuple[str, str]:
    # Match the chart: require a DNS authority and an unambiguous decimal port.
    error = "Expected an unambiguous STT URL authority"
    if not isinstance(value, str) or not re.fullmatch(r"https?://[^\x00-\x20\x7f\\?#]+", value):
        raise SelectionError(error)
    try:
        url = urlsplit(value)
        port = url.port
    except ValueError:
        raise SelectionError(error) from None
    ipv6_worker = not https_only and re.fullmatch(
        r"\[[0-9a-fA-F:.]+\](?::[1-9][0-9]{0,4})?", url.netloc
    )
    if (
        not (_GATEWAY_AUTHORITY.fullmatch(url.netloc) or ipv6_worker)
        or not url.hostname
        or (https_only and url.scheme != "https")
    ):
        raise SelectionError(error)
    return f"{url.hostname.rstrip('.')}:{port or (443 if url.scheme == 'https' else 80)}", url.path


def _validate_dictation_binding(
    row: dict[str, object],
    identity: str,
    anonymous: bool,
    selected: bool,
    product: dict[str, object],
) -> None:
    if selected and anonymous:
        raise SelectionError("Managed STT dictation requires a protected bot")
    for slot in ("gatewaySecretRef", "iceSecretRef", "browserIceSecretRef"):
        _reject_dictation_secret(_secret_name(row.get(slot)))
    for slot in ("tts", "diarization"):
        _reject_dictation_secret(_secret_name(_settings(row, slot).get("secretRef")))
    script = row.get("script")
    if isinstance(script, dict):
        _reject_dictation_secret(script.get("secretName"))

    stt = _settings(row, "stt")
    ref = stt.get("secretRef")
    managed_key = _is_dictation_secret(_secret_name(ref))
    if managed_key and not selected:
        raise SelectionError("Managed STT requires the owning bot's key, gateway URL and model")
    gateway = stt.get("gateway") is True
    if ref and not managed_key:
        if gateway:
            raise SelectionError("Gateway STT forbids a direct-worker key")
        for gateway_url in (product.get("gatewayOrigin"), row.get("gatewayBaseUrl")):
            if gateway_url:
                authority, _ = _speech_address(gateway_url, https_only=True)
                worker, _ = _speech_address(stt.get("baseUrl"), https_only=False)
                if worker == authority:
                    raise SelectionError("Gateway STT forbids a direct-worker key")
    if not selected:
        return
    origin, origin_path = _speech_address(product.get("gatewayOrigin"), https_only=True)
    if origin_path not in ("", "/"):
        raise SelectionError("Expected an unambiguous HTTPS gateway origin")
    if not stt:
        return
    endpoint, path = _speech_address(stt.get("baseUrl"), https_only=managed_key or gateway)
    if managed_key:
        if (
            ref != {"name": f"{_DICTATION_PREFIX}{identity}-key", "key": "apiKey"}
            or origin != endpoint
            or path.removesuffix("/") != _NATIVE_SPEECH_PATH
            or stt.get("model") != _DICTATION_MODEL
        ):
            raise SelectionError("Managed STT requires the owning bot's key, gateway URL and model")
    elif gateway and (origin != endpoint or path.removesuffix("/") != _NATIVE_SPEECH_PATH):
        raise SelectionError("Gateway STT requires the configured native HTTPS endpoint")


def _select_bot(
    row: dict[str, object], identity: str, anonymous: bool, managed: bool
) -> PipecatBot:
    name = f"pipecat-bot-{identity}"
    if not anonymous and "gatewaySecretRef" in row:
        raise SelectionError("Protected Pipecat bots cannot select a gateway key")
    gateway = (
        anonymous
        and _managed_ref(row.get("gatewaySecretRef"), name, "gatewayApiKey", True)
        and managed
    )
    if gateway:
        permissions = row.get("gatewayPermissions", [])
        if not isinstance(permissions, list):
            raise SelectionError("Invalid Pipecat gateway permissions")
        gateway = bool(permissions)
        if gateway:
            _validate_grants(row)
        elif row.get("sessionsEnabled", False):
            raise SelectionError(
                "Enabled anonymous Pipecat sessions require explicit gateway grants"
            )
    fields = []
    for direction in ("stt", "tts", "diarization"):
        speech = _settings(row, direction)
        field = f"{direction}ApiKey"
        if _managed_ref(speech.get("secretRef"), name, field, False) and managed:
            fields.append(field)
    return PipecatBot(identity, gateway, tuple(fields))


def _validate_grants(row: dict[str, object]) -> None:
    model = row.get("modelId")
    permissions = row.get("gatewayPermissions")
    if (
        not isinstance(model, str)
        or not _MODEL.fullmatch(model)
        or not isinstance(permissions, list)
        or not all(isinstance(item, str) for item in permissions)
    ):
        raise SelectionError("Managed Pipecat bots require explicit canonical model grants")
    required = {"llm:invoke", f"model:{model}:invoke"}
    if (
        len(permissions) != len(set(permissions))
        or not required.issubset(permissions)
        or any(item not in required and not _PROVIDER_GRANT.fullmatch(item) for item in permissions)
    ):
        raise SelectionError("Pipecat grants must include only invocation and explicit global-use")


def _managed_ref(value: object, name: str, key: str, default: bool) -> bool:
    if value is None:
        return default
    if (
        not isinstance(value, dict)
        or set(value) != {"name", "key"}
        or any(not isinstance(item, str) or not item for item in value.values())
    ):
        raise SelectionError("Invalid Pipecat Secret reference")
    if value == {"name": name, "key": key}:
        return True
    if value["name"].startswith("pipecat-bot-"):
        raise SelectionError("Pipecat managed Secret reference does not match its bot and field")
    return False


def _settings(product: dict[str, object], name: str) -> dict[str, object]:
    value = product.get(name, {})
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise SelectionError("Invalid Pipecat feature settings")
    return cast(dict[str, object], value)


def _enabled(settings: dict[str, object], default: bool) -> bool:
    enabled = settings.get("enabled", default)
    if type(enabled) is not bool:
        raise SelectionError("Pipecat feature enabled value must be a boolean")
    return enabled
