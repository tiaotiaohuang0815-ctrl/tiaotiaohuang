"""Configuration models, YAML/.env loader, and safe config persistence helpers."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field

from src.brain.store_catalog import StoreCatalogSettings
from src.brain.store_resolver import StoreAliasesSettings

ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def _expand_env(obj: Any) -> Any:
    if isinstance(obj, str):
        return ENV_VAR_PATTERN.sub(lambda m: os.getenv(m.group(1), ""), obj)
    if isinstance(obj, list):
        return [_expand_env(v) for v in obj]
    if isinstance(obj, dict):
        return {k: _expand_env(v) for k, v in obj.items()}
    return obj


class AppConfig(BaseModel):
    shadow_mode: bool = True
    shadow_passive_scan: bool = True
    poll_interval_seconds: float = 2.0
    debounce_seconds: float = 4.0
    standby_session: str = "文件传输助手"
    pause_file: str = "PAUSE"
    db_path: str = "data/autopilot.db"
    log_dir: str = "logs"
    screenshot_dir: str = "logs/screenshots"


class WhitelistGroup(BaseModel):
    exact: list[str] = Field(default_factory=list)
    regex: list[str] = Field(default_factory=list)

    def matches(self, name: str) -> bool:
        if name in self.exact:
            return True
        return any(re.search(pattern, name) for pattern in self.regex)


class WhitelistConfig(BaseModel):
    direct: WhitelistGroup = Field(default_factory=WhitelistGroup)
    group: WhitelistGroup = Field(default_factory=WhitelistGroup)
    profiles: dict[str, dict[str, Any]] = Field(default_factory=dict)

    def match_session(self, session_name: str) -> Literal["direct", "group"] | None:
        if self.direct.matches(session_name):
            return "direct"
        if self.group.matches(session_name):
            return "group"
        return None


class GroupPolicyConfig(BaseModel):
    require_at_me: bool = False
    ignore_carrier_types: list[str] = Field(
        default_factory=lambda: ["system", "emoji", "recall"]
    )
    human_carrier_types: list[str] = Field(default_factory=lambda: ["voice"])
    ignore_short_phrases: list[str] = Field(
        default_factory=lambda: [
            "收到",
            "好的",
            "谢谢",
            "感谢",
            "ok",
            "OK",
            "嗯",
            "嗯嗯",
            "好",
            "知道了",
            "辛苦了",
        ]
    )


class ProviderConfig(BaseModel):
    name: str
    protocol: Literal["openai_compatible", "gemini", "anthropic", "local_reserved"]
    enabled: bool = True
    model: str
    api_key: str = ""
    base_url: str = ""
    supports_vision: bool = False
    temperature: float = 0.1
    extra_headers: dict[str, str] = Field(default_factory=dict)


class LLMConfig(BaseModel):
    timeout_seconds: float = 30.0
    max_retries_per_provider: int = 2
    mask_pii: bool = True
    min_confidence: float = 0.70
    sensitive_keywords: list[str] = Field(default_factory=list)
    providers: list[ProviderConfig] = Field(default_factory=list)


class WebActionsConfig(BaseModel):
    base_url: str = "http://8.156.41.136:8445"
    user_data_dir: str = "browser_profile"
    headless: bool = False
    action_timeout_ms: int = 20000
    execution_engine: Literal["api_first", "browser_only"] = "browser_only"
    dry_run_writes: bool = True
    shadow_skip_web_browser: bool = True
    login_expired_url_keywords: list[str] = Field(
        default_factory=lambda: ["login", "signin", "passport", "sso"]
    )


class SenderConfig(BaseModel):
    min_delay_seconds: float = 1.5
    max_delay_seconds: float = 4.0
    verify_header_before_send: bool = True
    verify_message_after_send: bool = True
    quote_original_message: bool = True


class OpsConfig(BaseModel):
    max_replies_per_session_per_minute: int = 3
    max_replies_global_per_hour: int = 60
    heartbeat_timeout_seconds: int = 120
    alert_webhook_url: str = ""


class ReplyGlobalConfig(BaseModel):
    reply_tone_prompt: str = "语气专业、礼貌、简洁，严禁编造未经工具确认的金额、单号或承诺。"
    prefer_template_over_llm: bool = True
    use_quick_phrases: bool = True
    quick_phrase_strategy: Literal["first", "rotate", "random"] = "first"


class QuickPhraseGroupConfig(BaseModel):
    """Editable post-action quick reply phrases grouped by action intent (+ optional sign condition)."""

    id: str
    label: str
    intent: str
    condition: Literal["any", "positive", "negative"] = "any"
    enabled: bool = True
    phrases: list[str] = Field(default_factory=list)


class ReplyRuleConfig(BaseModel):
    id: str
    name: str
    intent: str
    enabled: bool = True
    trigger_hint: str = ""
    reply_mode: Literal["template", "llm"] = "template"
    template: str = "{summary}"
    llm_guidance: str = ""


class FlowFieldConfig(BaseModel):
    name: str
    label: str = ""


class FlowStepConfig(BaseModel):
    type: Literal[
        "goto",
        "fill",
        "click",
        "dblclick",
        "select_option",
        "select_yinxing_store",
        "select_yinxing_cancel_coupons",
        "select_yinxing_issue_coupon",
        "clear_yinxing_netfee_balances",
        "select_yinxing_deduct_coupons",
        "check_coupon_checkboxes",
        "compute_points_input",
        "press",
        "wait_selector",
        "wait_ms",
        "extract_text",
        "screenshot",
    ]
    label: str = ""
    url: str = ""
    selector: str = ""
    value: str = ""
    default_value: str = ""
    key: str = "Enter"
    timeout_ms: int = 10000
    ms: int = 1000
    save_as: str = ""
    is_final_submit: bool = False
    accept_dialog: bool = False


class ActionFlowConfig(BaseModel):
    name: str
    title: str = ""
    description: str = ""
    enabled: bool = True
    risk_level: Literal["read", "write"] = "read"
    requires_browser: bool = True
    required_fields: list[FlowFieldConfig] = Field(default_factory=list)
    optional_fields: list[FlowFieldConfig] = Field(default_factory=list)
    summary_template: str = "{{summary}}"
    steps: list[FlowStepConfig] = Field(default_factory=list)


class Settings(BaseModel):
    app: AppConfig = Field(default_factory=AppConfig)
    whitelist: WhitelistConfig = Field(default_factory=WhitelistConfig)
    group_policy: GroupPolicyConfig = Field(default_factory=GroupPolicyConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    web_actions: WebActionsConfig = Field(default_factory=WebActionsConfig)
    sender: SenderConfig = Field(default_factory=SenderConfig)
    ops: OpsConfig = Field(default_factory=OpsConfig)
    replies: dict[str, str] = Field(default_factory=dict)
    reply_global: ReplyGlobalConfig = Field(default_factory=ReplyGlobalConfig)
    reply_rules: list[ReplyRuleConfig] = Field(default_factory=list)
    quick_phrases: list[QuickPhraseGroupConfig] = Field(default_factory=list)
    action_flows: list[ActionFlowConfig] = Field(default_factory=list)
    store_aliases: StoreAliasesSettings = Field(default_factory=StoreAliasesSettings)
    store_catalog: StoreCatalogSettings = Field(default_factory=StoreCatalogSettings)
    uia_selectors: dict[str, Any] = Field(default_factory=dict)
    project_root: Path = Field(default_factory=lambda: Path.cwd())


def load_raw_settings_yaml(project_root: Path) -> dict[str, Any]:
    path = project_root / "config" / "settings.yaml"
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def load_settings(project_root: Path | None = None) -> Settings:
    root = (project_root or Path(__file__).resolve().parents[1]).resolve()
    env_path = root / ".env"
    if env_path.exists():
        load_dotenv(env_path, override=True)

    raw_settings = load_raw_settings_yaml(root)
    expanded = _expand_env(raw_settings)

    replies_path = root / "config" / "replies.yaml"
    replies: dict[str, str] = {}
    reply_global = ReplyGlobalConfig()
    reply_rules: list[ReplyRuleConfig] = []
    quick_phrases: list[QuickPhraseGroupConfig] = []
    if replies_path.exists():
        r_data = yaml.safe_load(replies_path.read_text(encoding="utf-8")) or {}
        replies = r_data.get("templates", {}) or {}
        if r_data.get("global"):
            reply_global = ReplyGlobalConfig.model_validate(r_data["global"])
        if r_data.get("rules"):
            reply_rules = [ReplyRuleConfig.model_validate(item) for item in r_data["rules"]]
        if r_data.get("quick_phrases"):
            quick_phrases = [QuickPhraseGroupConfig.model_validate(item) for item in r_data["quick_phrases"]]

    flows_path = root / "config" / "action_flows.yaml"
    action_flows: list[ActionFlowConfig] = []
    if flows_path.exists():
        f_data = yaml.safe_load(flows_path.read_text(encoding="utf-8")) or {}
        if f_data.get("flows"):
            action_flows = [ActionFlowConfig.model_validate(item) for item in f_data["flows"]]

    selectors_path = root / "config" / "uia_selectors.yaml"
    uia_selectors: dict[str, Any] = {}
    if selectors_path.exists():
        uia_selectors = yaml.safe_load(selectors_path.read_text(encoding="utf-8")) or {}

    aliases_path = root / "config" / "store_aliases.yaml"
    store_aliases = StoreAliasesSettings()
    if aliases_path.exists():
        a_data = yaml.safe_load(aliases_path.read_text(encoding="utf-8")) or {}
        store_aliases = StoreAliasesSettings.model_validate(a_data)

    catalog_path = root / "config" / "store_catalog.yaml"
    store_catalog = StoreCatalogSettings()
    if catalog_path.exists():
        c_data = yaml.safe_load(catalog_path.read_text(encoding="utf-8")) or {}
        store_catalog = StoreCatalogSettings.model_validate(c_data)

    settings = Settings.model_validate(expanded)
    settings.replies = replies
    settings.reply_global = reply_global
    settings.reply_rules = reply_rules
    settings.quick_phrases = quick_phrases
    settings.action_flows = action_flows
    settings.store_aliases = store_aliases
    settings.store_catalog = store_catalog
    settings.uia_selectors = uia_selectors
    settings.project_root = root
    return settings


def _dump_yaml(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = yaml.safe_dump(
        data,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    )
    path.write_text(text, encoding="utf-8")


def save_settings_yaml(project_root: Path, data: dict[str, Any]) -> None:
    """Persist settings.yaml while preserving ${ENV_VAR} references where supplied."""
    _dump_yaml(project_root / "config" / "settings.yaml", data)


def save_replies_yaml(
    project_root: Path,
    *,
    reply_global: ReplyGlobalConfig,
    rules: list[ReplyRuleConfig],
    templates: dict[str, str],
    quick_phrases: list[QuickPhraseGroupConfig] | None = None,
) -> None:
    merged_templates = dict(templates)
    for rule in rules:
        if rule.intent and rule.template:
            merged_templates[rule.intent] = rule.template
    existing_qps: list[dict[str, Any]] = []
    if quick_phrases is None:
        r_path = project_root / "config" / "replies.yaml"
        if r_path.exists():
            old_data = yaml.safe_load(r_path.read_text(encoding="utf-8")) or {}
            existing_qps = old_data.get("quick_phrases") or []
    payload = {
        "global": reply_global.model_dump(),
        "quick_phrases": (
            [qp.model_dump() for qp in quick_phrases] if quick_phrases is not None else existing_qps
        ),
        "rules": [r.model_dump() for r in rules],
        "templates": merged_templates,
    }
    _dump_yaml(project_root / "config" / "replies.yaml", payload)


def save_action_flows_yaml(project_root: Path, flows: list[ActionFlowConfig]) -> None:
    payload = {"flows": [f.model_dump() for f in flows]}
    _dump_yaml(project_root / "config" / "action_flows.yaml", payload)


def save_uia_selectors_yaml(project_root: Path, data: dict[str, Any]) -> None:
    _dump_yaml(project_root / "config" / "uia_selectors.yaml", data)


def save_store_aliases_yaml(project_root: Path, store_aliases: StoreAliasesSettings) -> None:
    _dump_yaml(project_root / "config" / "store_aliases.yaml", store_aliases.model_dump())


def save_store_catalog_yaml(project_root: Path, store_catalog: StoreCatalogSettings) -> None:
    _dump_yaml(project_root / "config" / "store_catalog.yaml", store_catalog.model_dump())


def update_env_var(project_root: Path, key: str, value: str) -> None:
    """Create or update a key=value line in project .env file and current process env."""
    env_path = project_root / ".env"
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()

    prefix = f"{key}="
    replaced = False
    new_lines: list[str] = []
    for line in lines:
        if line.startswith(prefix):
            new_lines.append(f"{key}={value}")
            replaced = True
        else:
            new_lines.append(line)
    if not replaced:
        new_lines.append(f"{key}={value}")

    env_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    os.environ[key] = value
