"""Cobertura del parseo de formularios del dashboard (dashboard_forms).

Los formularios HTML llegan como str y cada error debe convertirse en un
PromptTesterError legible, nunca en un 500: estos tests fijan ese contrato.
"""
import pytest

from app.config import BrokerConfig, OpenAICompatibleModelConfig, OpenAICompatibleProviderConfig, ProvidersConfig
from app.dashboard_forms import (
    PromptTesterError,
    _apply_probe_results,
    _auto_or_int_field,
    _checked,
    _custom_provider_form_indexes,
    _ensure_cloud_allowed,
    _find_custom_provider,
    _float_field,
    _float_range_field,
    _int_field,
    _int_range_field,
    _optional_float,
    _parse_custom_provider_models,
    _parse_custom_providers,
    _parse_deepseek_provider,
    _parse_model_reference,
    _parse_ollama_provider,
    _parse_proposers,
    _store_custom_provider_credentials,
    _validation_messages,
    custom_provider_credential_sources,
)
from app.schemas import ModelReference


def test_checked_accepts_common_truthy_form_values() -> None:
    assert _checked({"x": "on"}, "x") is True
    assert _checked({"x": "1"}, "x") is True
    assert _checked({"x": "off"}, "x") is False
    assert _checked({}, "x") is False


def test_int_and_float_fields_reject_non_numeric_input() -> None:
    assert _int_field({"n": " 7 "}, "n", 1) == 7
    assert _int_field({}, "n", 42) == 42
    with pytest.raises(PromptTesterError, match="número entero"):
        _int_field({"n": "siete"}, "n", 1)

    assert _float_field({"t": "0.5"}, "t", 1.0) == 0.5
    assert _float_field({}, "t", 1.5) == 1.5
    with pytest.raises(PromptTesterError, match="debe ser un número"):
        _float_field({"t": "medio"}, "t", 1.0)


def test_range_fields_enforce_bounds() -> None:
    assert _int_range_field({"n": "3"}, "n", minimum=1, maximum=5) == 3
    with pytest.raises(PromptTesterError, match="entre 1 y 5"):
        _int_range_field({"n": "9"}, "n", minimum=1, maximum=5)

    assert _float_range_field({"t": "0.7"}, "t", minimum=0.0, maximum=2.0) == 0.7
    with pytest.raises(PromptTesterError, match="entre 0 y 2"):
        _float_range_field({"t": "3.5"}, "t", minimum=0.0, maximum=2.0)


def test_auto_or_int_field_accepts_auto_and_validates_numbers() -> None:
    assert _auto_or_int_field({}, "p", minimum=1, maximum=8) == "auto"
    assert _auto_or_int_field({"p": "AUTO"}, "p", minimum=1, maximum=8) == "auto"
    assert _auto_or_int_field({"p": "4"}, "p", minimum=1, maximum=8) == 4
    with pytest.raises(PromptTesterError, match="'auto' o un número"):
        _auto_or_int_field({"p": "muchos"}, "p", minimum=1, maximum=8)
    with pytest.raises(PromptTesterError, match="'auto' o estar entre"):
        _auto_or_int_field({"p": "99"}, "p", minimum=1, maximum=8)


def test_optional_float_returns_none_for_empty_value() -> None:
    assert _optional_float({}, "coste") is None
    assert _optional_float({"coste": "0.25"}, "coste") == 0.25


def test_parse_model_reference_requires_complete_json() -> None:
    valid = _parse_model_reference('{"provider": "ollama", "deployment": "local", "model": "llama3"}')
    assert valid.model == "llama3"
    for raw in ("", "no-json", '{"provider": "ollama"}'):
        with pytest.raises(PromptTesterError):
            _parse_model_reference(raw)


def test_parse_proposers_requires_at_least_one_and_assigns_roles() -> None:
    form = {
        "proposer_model_1": '{"provider": "ollama", "deployment": "local", "model": "a"}',
        "proposer_role_1": "generalista",
        "proposer_model_3": '{"provider": "ollama", "deployment": "local", "model": "b"}',
    }
    proposers = _parse_proposers(form)
    assert [(p.model, p.role) for p in proposers] == [("a", "generalista"), ("b", "proposer_3")]
    with pytest.raises(PromptTesterError, match="al menos un proponente"):
        _parse_proposers({})


def test_ensure_cloud_allowed_blocks_external_models_only() -> None:
    local = ModelReference(provider="ollama", deployment="local", model="a")
    remote = ModelReference(provider="nvidia", deployment="api", model="b")
    _ensure_cloud_allowed([local, remote], cloud_allowed=True)
    _ensure_cloud_allowed([local], cloud_allowed=False)
    with pytest.raises(PromptTesterError, match="nvidia/api/b"):
        _ensure_cloud_allowed([local, remote], cloud_allowed=False)


def test_parse_custom_provider_models_preserves_previous_compatibility() -> None:
    previous = {
        "conocido": OpenAICompatibleModelConfig(name="conocido", compatibility="compatible"),
    }
    models = _parse_custom_provider_models(
        "lmstudio",
        "conocido|8192|0.1|0.2\nnuevo\n",
        previous_models=previous,
    )
    assert models[0].compatibility == "compatible"
    assert models[0].input_cost_per_million == 0.1
    assert models[1].compatibility == "unknown"
    assert models[1].context_window == 128000
    assert _parse_custom_provider_models("lmstudio", "") == []
    with pytest.raises(PromptTesterError, match="modelo inválido en la línea 1"):
        _parse_custom_provider_models("lmstudio", "modelo|no-numerico")


def _config_with_custom() -> BrokerConfig:
    return BrokerConfig(
        providers=ProvidersConfig(
            custom=[
                OpenAICompatibleProviderConfig(
                    id="lmstudio",
                    enabled=True,
                    base_url="http://127.0.0.1:1234/v1",
                    deployment="local",
                    models=[OpenAICompatibleModelConfig(name="previo", context_window=4096)],
                )
            ]
        )
    )


def test_find_custom_provider_is_case_insensitive() -> None:
    config = _config_with_custom()
    assert _find_custom_provider(config, "LMSTUDIO") is not None
    assert _find_custom_provider(config, "inexistente") is None


def test_parse_ollama_provider_updates_only_when_card_is_posted() -> None:
    config = BrokerConfig()
    assert config.providers.ollama.enabled is True

    # Sin la tarjeta en el formulario (formularios parciales) no se toca nada:
    # un checkbox ausente no debe desactivar Ollama.
    untouched = _parse_ollama_provider(config, {"task_timeout_seconds": "300"})
    assert untouched["enabled"] is True
    assert untouched["base_url"] == "http://127.0.0.1:11434"

    updated = _parse_ollama_provider(config, {
        "ollama_base_url": "http://127.0.0.1:11434/",
        "ollama_timeout_seconds": "120",
        "ollama_unload_timeout_seconds": "5",
        "ollama_catalog_cache_seconds": "10",
    })
    assert updated["enabled"] is False
    assert updated["base_url"] == "http://127.0.0.1:11434"
    assert updated["timeout_seconds"] == 120.0


def test_parse_deepseek_provider_updates_only_when_card_is_posted() -> None:
    config = BrokerConfig()
    untouched = _parse_deepseek_provider(config, {})
    assert untouched["enabled"] is False
    assert untouched["default_model"] == "deepseek-chat"

    updated = _parse_deepseek_provider(config, {
        "deepseek_enabled": "on",
        "deepseek_base_url": "https://api.deepseek.com",
        "deepseek_api_key_env": "MI_DEEPSEEK_KEY",
        "deepseek_default_model": "deepseek-reasoner",
        "deepseek_context_window": "128000",
        "deepseek_timeout_seconds": "300",
        "deepseek_input_cost_per_million": "0.27",
        "deepseek_output_cost_per_million": "1.1",
    })
    assert updated["enabled"] is True
    assert updated["api_key_env"] == "MI_DEEPSEEK_KEY"
    assert updated["default_model"] == "deepseek-reasoner"
    assert updated["input_cost_per_million"] == 0.27
    # Los campos que no viajan en el formulario conservan su valor.
    assert updated["keyring_username"] == "deepseek_api_key"


def test_custom_provider_form_indexes_are_dynamic() -> None:
    form = {
        "custom_provider_1_id": "lmstudio",
        "custom_provider_4_id": "nuevo",
        "custom_provider_12_base_url": "http://x",
        "otro_campo": "x",
    }
    assert _custom_provider_form_indexes(form) == [1, 4, 12]
    assert _custom_provider_form_indexes({}) == []


def test_parse_custom_providers_preserves_models_when_form_omits_them() -> None:
    """El formulario de config ya no lista los modelos: guardar la conexión de
    un proveedor no debe borrar los modelos que mantiene el analizador."""
    config = _config_with_custom()
    form = {
        "custom_provider_1_enabled": "on",
        "custom_provider_1_id": "lmstudio",
        "custom_provider_1_base_url": "http://127.0.0.1:1234/v1",
        "custom_provider_1_deployment": "local",
    }
    providers = _parse_custom_providers(config, form)
    assert len(providers) == 1
    assert [model["name"] for model in providers[0]["models"]] == ["previo"]
    assert providers[0]["models"][0]["context_window"] == 4096


def test_parse_custom_providers_accepts_index_beyond_three() -> None:
    config = BrokerConfig()
    form = {
        "custom_provider_4_enabled": "on",
        "custom_provider_4_id": "openrouter",
        "custom_provider_4_base_url": "https://openrouter.ai/api/v1",
        "custom_provider_4_sync_models": "on",
    }
    providers = _parse_custom_providers(config, form)
    assert [item["id"] for item in providers] == ["openrouter"]


def test_parse_custom_providers_drops_provider_marked_for_deletion() -> None:
    config = _config_with_custom()
    form = {
        "custom_provider_1_delete": "on",
        "custom_provider_1_enabled": "on",
        "custom_provider_1_id": "lmstudio",
        "custom_provider_1_base_url": "http://127.0.0.1:1234/v1",
        "custom_provider_2_enabled": "on",
        "custom_provider_2_id": "openrouter",
        "custom_provider_2_base_url": "https://openrouter.ai/api/v1",
        "custom_provider_2_sync_models": "on",
    }
    providers = _parse_custom_providers(config, form)
    assert [item["id"] for item in providers] == ["openrouter"]


def test_parse_custom_providers_still_parses_models_textarea_when_present() -> None:
    config = _config_with_custom()
    form = {
        "custom_provider_1_enabled": "on",
        "custom_provider_1_id": "lmstudio",
        "custom_provider_1_base_url": "http://127.0.0.1:1234/v1",
        "custom_provider_1_models": "previo|8192\nextra|4096",
    }
    providers = _parse_custom_providers(config, form)
    assert [model["name"] for model in providers[0]["models"]] == ["previo", "extra"]
    assert providers[0]["models"][0]["context_window"] == 8192


def test_apply_probe_results_merges_catalog_and_probe_outcomes() -> None:
    config = _config_with_custom()
    catalog = [
        {"name": "previo", "capabilities": ["completion"]},
        {"name": "descubierto", "context_window": 16384, "capabilities": ["embedding"]},
        {"id": ""},
    ]
    results = [
        {
            "name": "previo",
            "compatibility": "compatible",
            "compatibility_checked_at": "2026-07-12T00:00:00+00:00",
            "compatibility_error": None,
        },
    ]
    _apply_probe_results(config, "lmstudio", results, catalog)
    by_name = {item.name: item for item in config.providers.custom[0].models}
    # El modelo previo conserva su contexto y gana la compatibilidad sondeada.
    assert by_name["previo"].context_window == 4096
    assert by_name["previo"].compatibility == "compatible"
    # El descubierto en catálogo entra con sus capacidades y contexto.
    assert by_name["descubierto"].context_window == 16384
    assert by_name["descubierto"].capabilities == ["embedding"]

    with pytest.raises(PromptTesterError, match="no encontrado"):
        _apply_probe_results(config, "desconocido", results, catalog)


def test_validation_messages_flatten_pydantic_errors() -> None:
    from pydantic import ValidationError

    try:
        OpenAICompatibleProviderConfig(id="x y z", base_url="http://ok")
    except ValidationError as error:
        messages = _validation_messages(error)
    assert messages
    assert all(":" in message for message in messages)


def test_model_features_text_and_effective_caps_merge_catalog_claims() -> None:
    from app.dashboard_filters import model_effective_caps, model_features_text

    verified_and_catalog = {
        "features": {"vision": True, "json_mode": False},
        "catalog": {"vision": False, "json_mode": True, "tools": True},
    }
    # json_mode verificado en falso: el claim del catálogo no lo resucita.
    assert model_features_text(verified_and_catalog) == "visión · catálogo: tools"
    assert model_effective_caps(verified_and_catalog) == ["vision", "tools"]

    catalog_only = {"catalog": {"vision": True, "json_mode": False, "tools": False}}
    assert model_features_text(catalog_only) == "catálogo: visión"
    assert model_effective_caps(catalog_only) == ["vision"]

    assert model_features_text({}) == "sin sondear"
    assert model_effective_caps({}) == []


def test_every_config_form_field_is_parsed() -> None:
    """Guardarraíl: un campo en el formulario que el parser no lee es un control
    muerto —el usuario lo cambia, pulsa Guardar y no pasa nada—. Este test cayó
    en producción con `ingestion.max_pdf_pages`, configurable en el YAML y sin
    control en el panel; ahora la deriva en cualquiera de los dos sentidos falla.
    """
    import re
    from pathlib import Path

    template = Path("app/templates/fragments/config.html").read_text(encoding="utf-8")
    parser_src = Path("app/dashboard_forms.py").read_text(encoding="utf-8")

    # Campos de formulario que no son configuración del broker.
    infra = {"csrf_token", "config_action", "config_fingerprint"}
    names = {
        name
        for name in re.findall(r'name="([a-z0-9_]+)"', template)
        if name not in infra and not name.startswith("custom_provider_")
    }
    assert names, "el formulario de configuración no expone ningún campo"

    def is_parsed(name: str) -> bool:
        if f'"{name}"' in parser_src:
            return True
        # Nombres construidos con f-string (`f"task_affinity_exclude_{tipo}"`):
        # basta con que algún prefijo del nombre aparezca seguido de la llave.
        return any(f'"{name[:cut]}{{' in parser_src for cut in range(len(name), 0, -1))

    unparsed = sorted(name for name in names if not is_parsed(name))
    assert not unparsed, (
        "campos del formulario que dashboard_forms no lee (controles muertos): "
        + ", ".join(unparsed)
    )


class _FakeKeyring:
    """Llavero en memoria: los tests no pueden tocar el del sistema."""

    def __init__(self) -> None:
        self.store: dict[tuple[str, str], str] = {}

    def set_password(self, service: str, username: str, password: str) -> None:
        self.store[(service, username)] = password

    def get_password(self, service: str, username: str) -> str | None:
        return self.store.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        del self.store[(service, username)]


def _form_with_key(**extra: str) -> dict[str, str]:
    form = {
        "custom_provider_1_enabled": "on",
        "custom_provider_1_id": "unsloth",
        "custom_provider_1_base_url": "http://127.0.0.1:8888/v1",
        "custom_provider_1_sync_models": "on",
    }
    form.update(extra)
    return form


def test_api_key_from_the_form_goes_to_the_keyring_not_to_the_yaml(monkeypatch) -> None:
    """broker_config.yaml está versionado: una clave en claro ahí acabaría en el
    repositorio. El panel la guarda donde el proveedor ya la busca."""
    fake = _FakeKeyring()
    monkeypatch.setitem(__import__("sys").modules, "keyring", fake)
    _store_custom_provider_credentials(_form_with_key(custom_provider_1_api_key="sk-secreta"))
    assert fake.store == {("ai-broker", "unsloth_api_key"): "sk-secreta"}

    providers = _parse_custom_providers(BrokerConfig(), _form_with_key(custom_provider_1_api_key="sk-secreta"))
    assert providers[0]["api_key"] is None


def test_blank_api_key_field_keeps_the_stored_one(monkeypatch) -> None:
    """El campo se pinta siempre vacío (el secreto no vuelve al navegador), así
    que un guardado normal no puede interpretarse como 'bórrala'."""
    fake = _FakeKeyring()
    fake.store[("ai-broker", "unsloth_api_key")] = "sk-previa"
    monkeypatch.setitem(__import__("sys").modules, "keyring", fake)
    _store_custom_provider_credentials(_form_with_key(custom_provider_1_api_key="   "))
    assert fake.store[("ai-broker", "unsloth_api_key")] == "sk-previa"


def test_clear_checkbox_and_provider_deletion_remove_the_stored_key(monkeypatch) -> None:
    fake = _FakeKeyring()
    fake.store[("ai-broker", "unsloth_api_key")] = "sk-previa"
    monkeypatch.setitem(__import__("sys").modules, "keyring", fake)
    _store_custom_provider_credentials(_form_with_key(custom_provider_1_api_key_clear="on"))
    assert fake.store == {}

    # Dar de baja el proveedor tampoco deja la credencial huérfana en el llavero.
    fake.store[("ai-broker", "unsloth_api_key")] = "sk-previa"
    _store_custom_provider_credentials(_form_with_key(custom_provider_1_delete="on"))
    assert fake.store == {}


def test_keyring_failure_becomes_a_readable_form_error(monkeypatch) -> None:
    class _Broken(_FakeKeyring):
        def set_password(self, service: str, username: str, password: str) -> None:
            raise RuntimeError("backend caído")

    monkeypatch.setitem(__import__("sys").modules, "keyring", _Broken())
    with pytest.raises(PromptTesterError, match="no se pudo guardar la API key"):
        _store_custom_provider_credentials(_form_with_key(custom_provider_1_api_key="sk-secreta"))


def test_saving_from_the_panel_keeps_an_api_key_written_by_hand_in_the_yaml() -> None:
    """El formulario no ofrece el campo `api_key`: si no se arrastrase, guardar
    cualquier otra cosa desde el panel borraría la clave de quien edita el YAML."""
    config = BrokerConfig(
        providers=ProvidersConfig(
            custom=[
                OpenAICompatibleProviderConfig(
                    id="unsloth",
                    enabled=True,
                    base_url="http://127.0.0.1:8888/v1",
                    api_key="sk-en-el-fichero",
                    sync_models=True,
                )
            ]
        )
    )
    providers = _parse_custom_providers(config, _form_with_key())
    assert providers[0]["api_key"] == "sk-en-el-fichero"


def test_credential_sources_report_where_the_key_comes_from_without_revealing_it(monkeypatch) -> None:
    fake = _FakeKeyring()
    fake.store[("ai-broker", "conkeyring_api_key")] = "sk-guardada"
    monkeypatch.setitem(__import__("sys").modules, "keyring", fake)
    monkeypatch.setenv("PROVEEDOR_CON_ENV_KEY", "sk-entorno")
    config = BrokerConfig(
        providers=ProvidersConfig(
            custom=[
                OpenAICompatibleProviderConfig(
                    id="confichero", base_url="http://x/v1", api_key="sk-fichero", api_key_env=None
                ),
                OpenAICompatibleProviderConfig(
                    id="conenv", base_url="http://x/v1", api_key_env="PROVEEDOR_CON_ENV_KEY"
                ),
                OpenAICompatibleProviderConfig(id="conkeyring", base_url="http://x/v1", api_key_env=None),
                OpenAICompatibleProviderConfig(id="sinclave", base_url="http://x/v1", api_key_env=None),
            ]
        )
    )
    sources = custom_provider_credential_sources(config)
    assert sources == {"confichero": "config", "conenv": "env", "conkeyring": "keyring"}


def test_probe_results_prune_models_the_catalog_filter_no_longer_admits() -> None:
    """El merge de resultados solo acumula: sin poda, los modelos ajenos que ya
    estaban en el YAML seguirían a la vista justo después de excluirlos."""
    config = BrokerConfig(
        providers=ProvidersConfig(
            custom=[
                OpenAICompatibleProviderConfig(
                    id="unsloth",
                    enabled=True,
                    base_url="http://127.0.0.1:8888/v1",
                    sync_models=True,
                    sync_exclude=["lmstudio-community/*"],
                    models=[
                        OpenAICompatibleModelConfig(name="unsloth/GLM-4.7-Flash-GGUF"),
                        OpenAICompatibleModelConfig(name="lmstudio-community/gemma-4-31B-it-GGUF"),
                    ],
                )
            ]
        )
    )
    _apply_probe_results(config, "unsloth", [], catalog=[{"name": "unsloth/GLM-4.7-Flash-GGUF"}])
    assert [m.name for m in config.providers.custom[0].models] == ["unsloth/GLM-4.7-Flash-GGUF"]


def test_catalog_filter_patterns_survive_a_form_that_does_not_carry_them() -> None:
    """El sondeo reescribe el YAML desde el formulario: si un panel viejo o un
    fragmento sin el campo lo omite, los patrones no pueden desaparecer."""
    config = BrokerConfig(
        providers=ProvidersConfig(
            custom=[
                OpenAICompatibleProviderConfig(
                    id="unsloth",
                    enabled=True,
                    base_url="http://127.0.0.1:8888/v1",
                    sync_models=True,
                    sync_exclude=["lmstudio-community/*"],
                )
            ]
        )
    )
    form = {
        "custom_provider_1_enabled": "on",
        "custom_provider_1_id": "unsloth",
        "custom_provider_1_base_url": "http://127.0.0.1:8888/v1",
        "custom_provider_1_sync_models": "on",
    }
    assert _parse_custom_providers(config, form)[0]["sync_exclude"] == ["lmstudio-community/*"]

    # Presente y vacío sí es una decisión: quitar los patrones.
    vaciado = _parse_custom_providers(config, {**form, "custom_provider_1_sync_exclude": ""})
    assert vaciado[0]["sync_exclude"] == []

    escrito = _parse_custom_providers(
        config, {**form, "custom_provider_1_sync_exclude": " lmstudio-community/*\n\n huihui-ai/* "}
    )
    assert escrito[0]["sync_exclude"] == ["lmstudio-community/*", "huihui-ai/*"]
