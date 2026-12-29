from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from pilot.managers.waf import shared_modsec_dir

if TYPE_CHECKING:
    from pilot.config import WafCondition, WafConfig, WafRule
    from pilot.core.bench import Bench




class ModSecurityRenderer:
    waf_field_vars: ClassVar[dict[str, str]] = {
        "uri_path": "REQUEST_FILENAME",
        "uri_full": "REQUEST_URI",
        "query": "QUERY_STRING",
        "method": "REQUEST_METHOD",
        "source_ip": "REMOTE_ADDR",
        "user_agent": "REQUEST_HEADERS:User-Agent",
        "host": "REQUEST_HEADERS:Host",
    }
    waf_operators: ClassVar[dict[str, str]] = {
        "is": "@streq",
        "is_not": "@streq",
        "contains": "@contains",
        "not_contains": "@contains",
        "starts_with": "@beginsWith",
        "matches": "@rx",
    }
    waf_negated_operators = frozenset({"is_not", "not_contains"})
    waf_action_directives: ClassVar[dict[str, str]] = {
        "block": "deny,status:403,log",
        "log": "pass,log,auditlog",
        "skip": "pass,ctl:ruleEngine=Off",
    }

    # The print and email endpoints that render a `doc` without saving it.
    rendering_endpoints = (
        r"\.(?:download_pdf|print_by_server|render_letterhead_for_print"
        r"|get_html_and_style|get_rendered_raw_commands|get_email_template)$"
    )

    # Requests that Frappe and browsers send and the CRS refuses. Each rule drops one check, only where the
    # value is harmless. They must load before the CRS rules. Ids 1003 to 1019 are reserved for them.
    frappe_request_rules = (
        # Socket.IO sends its packets as text/plain, and a random session id can look like SQL.
        'SecRule REQUEST_FILENAME "@streq /socket.io/" "id:1003,phase:1,pass,nolog,t:none,'
        'ctl:ruleRemoveById=920420,ctl:ruleRemoveTargetById=942100;ARGS:sid"',
        # API paths and desk routes end in method and document names, such as user_settings.save or a user
        # named after an email address, not in file extensions. Files under /files/ keep the check.
        r'SecRule REQUEST_FILENAME "@rx ^/(?:api|desk|app)/(?!.*\.\.)" "id:1004,phase:1,pass,nolog,t:none,'
        't:urlDecodeUni,ctl:ruleRemoveById=920440"',
        # A form sends the whole document in `doc`: it POSTs a save, and the Frappe 16 desk reads with QUERY. Frappe
        # cleans HTML on save and runs parameterized queries, so `doc` skips the SQLi and XSS checks, except where
        # print or email rendering uses it without a save.
        'SecRule REQUEST_METHOD "@rx ^(?:POST|QUERY)$" "id:1005,phase:1,pass,nolog,t:none,chain"\n'
        f'    SecRule REQUEST_FILENAME "!@rx {rendering_endpoints}" "t:none,t:urlDecodeUni,'
        "ctl:ruleRemoveTargetByTag=attack-sqli;ARGS:doc,"
        'ctl:ruleRemoveTargetByTag=attack-xss;ARGS:doc"',
        # Lists ask for all columns with exactly ["*"]. Any other value of `fields` is still checked.
        'SecRule &ARGS:fields "@eq 1" "id:1006,phase:2,pass,nolog,t:none,chain"\n'
        r'    SecRule ARGS:fields "@rx ^\[\x22\*\x22\]$" "t:none,ctl:ruleRemoveTargetById=942100;ARGS:fields"',
        # Frappe reads only its own cookies. Analytics cookies hold JSON keys such as PostHog's
        # $initial_person_info, which the MongoDB check reads as the $in operator.
        'SecAction "id:1007,phase:1,pass,nolog,ctl:ruleRemoveTargetById=942290;REQUEST_COOKIES"',
        # The desk keeps list filters as JSON in the page URL, so the browser repeats them in Referer, where
        # libinjection reads ["like","%a%"] as SQL. Only a Referer from this site's own desk skips the check, and
        # Frappe only stores Referer through the ORM.
        r'SecRule REQUEST_HEADERS:Referer "@rx ^https?://([^/?#]+)/(?:desk|app)(?:[/?#]|$)" '
        '"id:1008,phase:1,pass,nolog,t:none,capture,chain"\n'
        '    SecRule TX:1 "@streq %{REQUEST_HEADERS.host}" "t:none,'
        'ctl:ruleRemoveTargetById=942100;REQUEST_HEADERS:Referer"',
        # Print rendering keeps the SQLi and XSS checks on `doc`, except the JSON SQLi check, which matches
        # the empty {} of any document's JSON fields. Rendering builds no SQL from `doc`.
        'SecRule REQUEST_METHOD "@rx ^(?:POST|QUERY)$" "id:1009,phase:1,pass,nolog,t:none,chain"\n'
        f'    SecRule REQUEST_FILENAME "@rx {rendering_endpoints}" "t:none,t:urlDecodeUni,'
        'ctl:ruleRemoveTargetById=942550;ARGS:doc"',
        # A number card's dynamic filters hold desk JavaScript such as ${frappe.datetime.get_today()}, which the
        # browser evaluates. The server runs it neither as a shell command nor as PHP.
        'SecRule REQUEST_METHOD "@rx ^(?:POST|QUERY)$" "id:1010,phase:1,pass,nolog,t:none,chain"\n'
        r'    SecRule REQUEST_FILENAME "@rx \.number_card\.(?:get_result|get_percentage_difference)$" '
        '"t:none,t:urlDecodeUni,'
        'ctl:ruleRemoveTargetById=932130;ARGS:doc,ctl:ruleRemoveTargetById=933135;ARGS:doc"',
        # The desk names a new, unsaved document new-<doctype>-<hash>, and new-item and new-event read as
        # PowerShell cmdlets. A saved document keeps the PowerShell check.
        'SecRule REQUEST_METHOD "@rx ^(?:POST|QUERY)$" "id:1011,phase:2,pass,nolog,t:none,chain"\n'
        r'    SecRule ARGS:doc "@rx \x22__islocal\x22\s*:\s*1\b" "t:none,ctl:ruleRemoveTargetById=932120;ARGS:doc"',
        # A link field sends its filters to search_link. Data Import lists every doctype the user can import, and
        # names such as "Downtime Entry", "Shipping Rule" read as the Unix commands time and sh. Frappe turns
        # filters into a database query, never a shell command.
        r'SecRule REQUEST_FILENAME "@rx \.desk\.search\.search_link$" "id:1012,phase:1,pass,nolog,t:none,'
        't:urlDecodeUni,ctl:ruleRemoveTargetById=932235;ARGS:filters"',
    )

    def __init__(self, bench: "Bench") -> None:
        self.bench = bench

    def modsec_dir(self) -> Path:
        """The ModSecurity config directory."""
        return self.bench.config_path / "modsecurity"

    def render_main(self, modsec_dir: Path) -> str:
        """The main ModSecurity config."""
        return (
            f"Include {modsec_dir}/modsecurity.conf\n"
            f"Include {shared_modsec_dir()}/crs-setup.conf\n"
            f"Include {modsec_dir}/overrides.conf\n"
            f"Include {modsec_dir}/custom_rules.conf\n"
            f"Include {shared_modsec_dir()}/rules/*.conf\n"
            f"Include {modsec_dir}/exclusions.conf\n"
        )

    def render_engine(self, waf: "WafConfig") -> str:
        """The ModSecurity engine config."""
        from pilot.config import parse_nginx_size

        audit_log = self.bench.path / "logs" / "modsec_audit.log"
        body_action = "Reject" if waf.mode == "On" else "ProcessPartial"
        response_access = "On" if waf.inspect_responses else "Off"
        return (
            f"SecRuleEngine {waf.mode}\n"
            "SecRequestBodyAccess On\n"
            f"SecRequestBodyLimit {parse_nginx_size(waf.body_limit)}\n"
            "SecRequestBodyNoFilesLimit 131072\n"
            f"SecRequestBodyLimitAction {body_action}\n"
            "SecRequestBodyJsonDepthLimit 512\n"
            f"SecResponseBodyAccess {response_access}\n"
            "SecResponseBodyMimeType text/plain text/html text/xml application/json\n"
            "SecResponseBodyLimit 524288\n"
            "SecAuditEngine RelevantOnly\n"
            "SecAuditLogFormat JSON\n"
            "SecAuditLogType Serial\n"
            f"SecAuditLog {audit_log}\n"
            "SecAuditLogParts ABIJDEFHZ\n"
            "SecTmpDir /tmp\n"
            "SecDataDir /tmp\n"
            # No SecDefaultAction: crs-setup.conf sets one per phase, and
            # libmodsecurity 3.0.16+ rejects a second one.
        )

    @classmethod
    def render_overrides(cls, waf: "WafConfig") -> str:
        """The CRS paranoia, threshold and Frappe request overrides."""
        lines = [
            f'SecAction "id:1000,phase:1,pass,nolog,'
            f"setvar:tx.blocking_paranoia_level={waf.paranoia},"
            f"setvar:tx.detection_paranoia_level={waf.paranoia},"
            f'setvar:tx.paranoia_level={waf.paranoia}"',
            f'SecAction "id:1001,phase:1,pass,nolog,'
            f'setvar:tx.inbound_anomaly_score_threshold={waf.inbound_threshold}"',
            # CRS allows GET HEAD POST OPTIONS by default; Frappe's REST API and the
            # admin also use PUT, PATCH and DELETE, and the Frappe 16 desk reads with QUERY.
            "SecAction \"id:1002,phase:1,pass,nolog,"
            "setvar:'tx.allowed_methods=GET HEAD POST OPTIONS PUT PATCH DELETE QUERY'\"",
            *cls.frappe_request_rules,
        ]
        for index, path in enumerate(waf.exempt_paths):
            lines.append(
                f'SecRule REQUEST_URI "@beginsWith {path}" '
                f'"id:{10000 + index},phase:1,pass,nolog,chain"\n'
                # nginx resolves `..` before it routes, so such a path can reach another place.
                r'    SecRule REQUEST_FILENAME "!@rx (?:^|/)\.\.(?:/|$)" "t:none,t:urlDecodeUni,ctl:ruleEngine=Off"'
            )
        return "\n".join(lines) + "\n"

    @staticmethod
    def render_exclusions(waf: "WafConfig") -> str:
        """The rule exclusions."""
        return "\n".join(waf.exclusions) + ("\n" if waf.exclusions else "")

    @classmethod
    def render_custom_rules(cls, waf: "WafConfig") -> str:
        """The enabled custom rules."""
        blocks = []
        for index, rule in enumerate(waf.custom_rules):
            if not rule.enabled or not rule.conditions:
                continue
            base_id = 100000 + index * 100
            action = cls.waf_action_directives[rule.action]
            msg = f"msg:'Custom rule: {rule.name or 'unnamed'}'"
            if rule.match == "any":
                blocks.append(cls._render_any_rule(rule, base_id, action, msg))
            else:
                blocks.append(cls._render_all_rule(rule, base_id, action, msg))
        return "\n".join(blocks) + ("\n" if blocks else "")

    @staticmethod
    def _condition_var_op(cond: "WafCondition") -> tuple[str, str]:
        """The ModSecurity variable and operator of a condition."""
        if cond.field == "header":
            variable = f"REQUEST_HEADERS:{cond.header_name}"
        else:
            variable = ModSecurityRenderer.waf_field_vars[cond.field]
        negate = "!" if cond.operator in ModSecurityRenderer.waf_negated_operators else ""
        if cond.field == "source_ip" and cond.operator in ("is", "is_not"):
            operator = "@ipMatch"
            value = ",".join(entry.strip() for entry in cond.value.split(","))
        else:
            operator = ModSecurityRenderer.waf_operators[cond.operator]
            value = cond.value
        return variable, f"{negate}{operator} {value}"

    @classmethod
    def _render_all_rule(cls, rule: "WafRule", base_id: int, action: str, msg: str) -> str:
        """A chained rule that matches when every condition holds."""
        conditions = rule.conditions
        lines = []
        for position, cond in enumerate(conditions):
            variable, operator_arg = cls._condition_var_op(cond)
            last = position == len(conditions) - 1
            if position == 0:
                actions = [f"id:{base_id}", "phase:1", action, msg]
                if not last:
                    actions.append("chain")
                lines.append(f'SecRule {variable} "{operator_arg}" "{",".join(actions)}"')
            else:
                tail = ' "chain"' if not last else ""
                lines.append(f'    SecRule {variable} "{operator_arg}"{tail}')
        return "\n".join(lines)

    @classmethod
    def _render_any_rule(cls, rule: "WafRule", base_id: int, action: str, msg: str) -> str:
        """Rules that match when any condition holds."""
        lines = []
        for position, cond in enumerate(rule.conditions):
            variable, operator_arg = cls._condition_var_op(cond)
            actions = ",".join([f"id:{base_id + position}", "phase:1", action, msg])
            lines.append(f'SecRule {variable} "{operator_arg}" "{actions}"')
        return "\n".join(lines)
