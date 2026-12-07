# Copyright (c) 2026 neurwerk
# SPDX-License-Identifier: MIT
# Domain cases moved from shared Tooling commit 4565779e7dacbf43c6f3f0868fc4c491d02b415b.
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from typing import Any

import pytest
from k8s_stack_tooling.addons import Selection, expand_setup, load_manifest

from pipecat_tooling.selection import (
    SelectionError,
    select_pipecat,
    select_pipecat_values,
    validate_selection,
)

ROOT = Path(__file__).resolve().parents[2]


def selection() -> Selection:
    return Selection.model_validate(
        {
            "apiVersion": "addons.neurwerk.com/v1alpha2",
            "kind": "AddonSelection",
            "baseSourceRef": {
                "kind": "GitRepository",
                "namespace": "flux-system",
                "name": "k8s-stack",
            },
            "addons": [
                {
                    "id": "pipecat",
                    "sourceRef": {
                        "kind": "GitRepository",
                        "namespace": "flux-system",
                        "name": "pipecat-addon",
                    },
                    "features": {
                        "oidc": True,
                        "turn": True,
                        "managed-oidc": True,
                        "managed-turn": True,
                    },
                    "instances": [
                        {
                            "id": "voice-bot",
                            "recipe": "bot",
                            "features": {"runtime": True, "gateway": True, "stt": True},
                        },
                        {"id": "protected-bot", "recipe": "bot"},
                    ],
                }
            ],
        }
    )


def setup(selected: Selection):
    addon = load_manifest(ROOT / "release/manifest.yaml")
    return expand_setup(addon, selected.addons[0])


PRODUCT: dict[str, Any] = {
    "enabled": True,
    "secretSync": {"enabled": True},
    "oidc": {"enabled": True},
    "turn": {
        "enabled": True,
        "peerAddressRanges": ["10.42.0.1-10.42.0.254"],
        "nodeSelector": {"kubernetes.io/hostname": "example-turn-node"},
    },
    "machineIdentityApprovals": {
        "voice-bot": {
            "clientId": "pipecat-bot-voice-bot",
            "realmRoles": [],
            "gatewayPermissions": [
                "llm:invoke",
                "model:example-model:invoke",
                "provider:example:global-use",
            ],
            "audiences": ["agentgateway"],
        },
    },
    "bots": [
        {
            "id": "voice-bot",
            "urlSlug": "voice_bot",
            "anonymous": True,
            "sessionsEnabled": False,
            "modelId": "example-model",
            "gatewayPermissions": [
                "llm:invoke",
                "model:example-model:invoke",
                "provider:example:global-use",
            ],
            "stt": {
                "baseUrl": "https://worker.example.com/v1",
                "secretRef": {"name": "pipecat-bot-voice-bot", "key": "sttApiKey"},
            },
        },
        {"id": "protected-bot", "anonymous": False, "sessionsEnabled": False},
    ],
}


@pytest.mark.parametrize("identity", ["../escape", "a/b", "a*", "voice_bot", "A", "a-", "a" * 41])
def test_bot_ids_cannot_escape_exact_paths(identity: str) -> None:
    product = deepcopy(PRODUCT)
    product["bots"][0]["id"] = identity
    with pytest.raises(SelectionError, match="Pipecat"):
        select_pipecat(product)


@pytest.mark.parametrize(
    "change",
    [
        {"id": "protected-bot"},
        {"urlSlug": "protected-bot"},
        {"urlSlug": "assets"},
        {"anonymous": "true"},
        {"enabled": "false"},
        {"sessionsEnabled": "true"},
        {"gatewayPermissions": ["llm:invoke", "model:other:invoke"]},
        {"gatewayPermissions": ["llm:invoke", "model:example-model:invoke", "admin"]},
        {"gatewayPermissions": ["llm:invoke", "llm:invoke", "model:example-model:invoke"]},
        {"gatewayPermissions": ["llm:invoke", "model:example-model:invoke", "model:*:invoke"]},
        {"gatewaySecretRef": {"name": "pipecat-bot-other", "key": "gatewayApiKey"}},
        {"stt": {"secretRef": {"name": "pipecat-bot-voice-bot", "key": "gatewayApiKey"}}},
        {"diarization": {"secretRef": {"name": "pipecat-bot-other", "key": "diarizationApiKey"}}},
        {"diarization": {"secretRef": {"name": "pipecat-bot-voice-bot", "key": "gatewayApiKey"}}},
    ],
)
def test_invalid_or_broader_bot_selections_fail_closed(change: dict[str, Any]) -> None:
    product = deepcopy(PRODUCT)
    product["bots"][0].update(change)
    with pytest.raises(SelectionError, match="Pipecat"):
        select_pipecat(product)


@pytest.mark.parametrize("provider_role", [None, "global-use", "company-use"])
def test_provider_grants_reject_legacy_roles_even_when_approved(provider_role: str | None) -> None:
    product = deepcopy(PRODUCT)
    permissions = ["llm:invoke", "model:example-model:invoke"]
    if provider_role:
        permissions.append(f"provider:example:{provider_role}")
    product["bots"][0]["gatewayPermissions"] = list(permissions)
    product["machineIdentityApprovals"]["voice-bot"]["gatewayPermissions"] = list(permissions)
    if provider_role == "company-use":
        with pytest.raises(SelectionError, match="explicit global-use"):
            select_pipecat(product)
    else:
        assert select_pipecat(product).bots[0].gateway


def test_dictation_selection_binds_only_its_generated_stt_key() -> None:
    product = deepcopy(PRODUCT)
    product.update(sttDictation=["protected-bot"], gatewayOrigin="https://gateway.example.com")
    product["machineIdentityApprovals"]["protected-bot"] = {
        "clientId": "pipecat-stt-protected-bot",
        "realmRoles": [],
        "gatewayPermissions": ["llm:invoke", "model:self-hosted/stt-general:invoke"],
        "audiences": ["agentgateway"],
    }
    worker = {"name": "pipecat-bot-protected-bot", "key": "sttApiKey"}
    caller = {"name": "pipecat-stt-protected-bot-key", "key": "apiKey"}
    native_url = "https://GATEWAY.example.com:443/self-hosted/api/v1/"
    bot = product["bots"][1]
    bot["stt"] = {
        "baseUrl": "http://worker.example.com/v1",
        "model": "whisper",
        "secretRef": worker,
    }
    assert select_pipecat(product).bots[1].speech == ("sttApiKey",)

    for endpoint in (
        native_url,
        "https://GATEWAY.example.com./unrelated/v1",
        "http://gateway.example.com:443/v1",
    ):
        bot["stt"]["baseUrl"] = endpoint
        with pytest.raises(SelectionError, match="forbids a direct-worker key"):
            select_pipecat(product)
    bot["stt"]["baseUrl"] = "https://gateway.example.com:0443/unrelated/v1"
    with pytest.raises(SelectionError, match="unambiguous STT URL authority"):
        select_pipecat(product)
    bot["stt"]["baseUrl"] = "http://worker.example.com:8000/v1"
    product["gatewayOrigin"] = "https://gateway.example.com:0443"
    with pytest.raises(SelectionError, match="unambiguous STT URL authority"):
        select_pipecat(product)
    product["gatewayOrigin"] = "https://gateway.example.com"
    assert select_pipecat(product).bots[1].speech == ("sttApiKey",)

    bot["stt"].update(baseUrl=native_url, model="self-hosted/stt-general", secretRef=caller)
    for gateway in (False, True):
        bot["stt"]["gateway"] = gateway
        assert select_pipecat(product).bots[1].speech == ()
    del bot["stt"]["secretRef"]
    assert select_pipecat(product).bots[1].speech == ()

    valid = {"baseUrl": native_url, "model": "self-hosted/stt-general", "secretRef": caller}
    for change in (
        {"secretRef": {"name": "pipecat-stt-sibling-key", "key": "apiKey"}},
        {"secretRef": {**caller, "key": "sttApiKey"}},
        {"secretRef": {"name": "pipecat-stt-protected-bot-verifier", "key": "apiKeySha256"}},
        {"secretRef": {"name": "pipecat-stt-protected-bot-oidc", "key": "clientSecret"}},
        {"baseUrl": "https://gateway.example.com:8443/self-hosted/api/v1"},
        {"baseUrl": "https://gateway.example.com/v1"},
        {"model": "whisper"},
    ):
        bot["stt"] = valid | change
        with pytest.raises(SelectionError, match="owning bot's key, gateway URL and model"):
            select_pipecat(product)
    bot["stt"] = valid
    del product["sttDictation"]
    with pytest.raises(SelectionError, match="owning bot's key, gateway URL and model"):
        select_pipecat(product)
    bot["stt"] = {"baseUrl": "https://gateway.example.com./v1", "secretRef": worker}
    with pytest.raises(SelectionError, match="forbids a direct-worker key"):
        select_pipecat(product)
    bot["stt"]["baseUrl"] = "https://worker.example.com/v1"
    assert select_pipecat(product).bots[1].speech == ("sttApiKey",)
    bot["stt"]["baseUrl"] = "https://[fd00::10]:8443/v1"
    assert select_pipecat(product).bots[1].speech == ("sttApiKey",)


def test_generic_delivery_cannot_claim_a_dictation_secret() -> None:
    product = deepcopy(PRODUCT)
    product["secretDeliveries"] = [{"name": "pipecat-stt-unselected-example"}]
    with pytest.raises(SelectionError, match="Managed STT Secrets are reserved"):
        select_pipecat(product)


@pytest.mark.parametrize(
    "slot",
    ["gatewaySecretRef", "iceSecretRef", "browserIceSecretRef", "tts", "diarization", "script"],
)
def test_dictation_secret_names_are_reserved_even_without_opt_in(slot: str) -> None:
    product = deepcopy(PRODUCT)
    ref = {"name": "pipecat-stt-protected-bot-key", "key": "apiKey"}
    if slot in ("tts", "diarization"):
        value = {"secretRef": ref}
    elif slot == "script":
        value = {"secretName": ref["name"]}
    else:
        value = ref
    product["bots"][0][slot] = value
    with pytest.raises(SelectionError, match="Managed STT Secrets are reserved"):
        select_pipecat(product)


def test_selection_matches_chart_refs_and_does_not_import_external_secrets() -> None:
    selected = select_pipecat(PRODUCT)
    assert asdict(selected.bots[0]) == {
        "id": "voice-bot",
        "gateway": True,
        "speech": ("sttApiKey",),
    }
    assert not selected.bots[1].gateway
    product = deepcopy(PRODUCT)
    product["bots"][0]["gatewaySecretRef"] = {"name": "existing-scoped-key", "key": "key"}
    product["bots"][0]["stt"]["secretRef"] = {"name": "existing-speech", "key": "token"}
    product["bots"][0]["diarization"] = {
        "url": "wss://speech.example.com/v1/diarization/stream",
        "secretRef": {"name": "existing-diarization", "key": "token"},
    }
    external = select_pipecat(product)
    assert not external.bots[0].gateway and not external.bots[0].speech
    assert not select_pipecat({"enabled": True, "bots": []}).bots
    page_only = select_pipecat(
        {
            "enabled": True,
            "secretSync": {"enabled": True},
            "bots": [{"id": "page-only", "anonymous": True, "sessionsEnabled": False}],
        }
    )
    assert not page_only.bots[0].gateway and not page_only.bots[0].speech


def test_namespace_grants_are_exact_and_no_raw_key_reaches_bridge_or_keycloak() -> None:
    selected = selection()
    addon = load_manifest(ROOT / "release/manifest.yaml")
    validate_selection(addon, selected, PRODUCT)
    expanded = setup(selected)
    paths = {record.id: record.path for record in expanded.records}
    readers = {
        reader.namespace: {paths[name] for name in reader.records} for reader in expanded.readers
    }
    assert readers["pipecat"] == {
        "addons/pipecat/oidc",
        "addons/pipecat/turn",
        "addons/pipecat/bots/voice-bot",
    }
    assert readers["auth-keycloak"] == {
        "addons/pipecat/oidc",
        "addons/pipecat/machines/voice-bot",
    }
    assert readers["auth-keycloak-api-key-bridge"] == {"addons/pipecat/verifiers/voice-bot"}
    assert {delivery.secret_store for delivery in expanded.deliveries} == {
        "pipecat-openbao-secret-store",
        "auth-keycloak-openbao-secret-store",
        "auth-keycloak-api-key-bridge-openbao-secret-store",
    }


def test_external_secrets_do_not_require_managed_credentials() -> None:
    product = deepcopy(PRODUCT)
    product["secretSync"]["enabled"] = False
    product["oidc"]["secretName"] = "existing-login"
    product["turn"]["secretName"] = "existing-turn"
    selected = selection()
    selected.addons[0].features.update({"managed-oidc": False, "managed-turn": False})
    selected.addons[0].instances[0].features = {}
    validate_selection(load_manifest(ROOT / "release/manifest.yaml"), selected, product)
    expanded = setup(selected)
    assert not expanded.records and not expanded.deliveries and not expanded.readers


@pytest.mark.parametrize("anonymous", [False, True])
@pytest.mark.parametrize("enabled", [False, True])
def test_all_bots_require_oidc_even_when_disabled(anonymous: bool, enabled: bool) -> None:
    product: dict[str, Any] = {
        "enabled": True,
        "secretSync": {"enabled": True},
        "oidc": {"enabled": True},
        "bots": [{"id": "public-bot", "anonymous": anonymous, "enabled": enabled}],
    }
    selected = select_pipecat(product)
    assert selected.oidc and not selected.bots[0].gateway
    product["oidc"] = {"enabled": False}
    with pytest.raises(SelectionError, match="require OIDC"):
        select_pipecat(product)


def test_disabled_bots_keep_identity_and_credential_setup_ownership() -> None:
    product = deepcopy(PRODUCT)
    for bot in product["bots"]:
        bot["enabled"] = False
    assert select_pipecat(product) == select_pipecat(PRODUCT)
    validate_selection(load_manifest(ROOT / "release/manifest.yaml"), selection(), product)


@pytest.mark.parametrize("turn_enabled", [False, True])
@pytest.mark.parametrize("identity", ["turn", "product-values"])
def test_shared_resource_ids_are_reserved_before_resolution(
    turn_enabled: bool, identity: str
) -> None:
    with pytest.raises(SelectionError, match="Pipecat"):
        select_pipecat(
            {
                "enabled": True,
                "secretSync": {"enabled": True},
                "turn": {"enabled": turn_enabled},
                "bots": [{"id": identity, "anonymous": True}],
            }
        )


def test_fixed_value_sources_merge_in_helm_order() -> None:
    assert select_pipecat_values(
        {"pipecat": {"enabled": True, "oidc": {"clientId": "pipecat"}}},
        {"pipecat": PRODUCT},
    ) == select_pipecat(PRODUCT)
    split = deepcopy(PRODUCT)
    split["secretSync"] = {"stores": {"pipecat": "pipecat-openbao-secret-store"}}
    assert select_pipecat_values(
        {"pipecat": {"secretSync": {"enabled": True}}},
        {"pipecat": split},
    ) == select_pipecat(PRODUCT)
