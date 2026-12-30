"""Template agent tools: list, preview, and apply cluster templates."""

# ── Schemas (OpenAI function-parameters style) ──

LIST_TEMPLATES_SCHEMA = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}

PREVIEW_TEMPLATE_SCHEMA = {
    "type": "object",
    "properties": {
        "template": {
            "type": "string",
            "description": "Template name to preview",
        },
    },
    "required": ["template"],
    "additionalProperties": False,
}

APPLY_TEMPLATE_SCHEMA = {
    "type": "object",
    "properties": {
        "template": {
            "type": "string",
            "description": "Template name to apply",
        },
        "confirm": {
            "type": "boolean",
            "description": "Must be true to execute; without it returns a preview",
            "default": False,
        },
        "force_caps": {
            "type": "boolean",
            "description": "Write the template's kanban caps over an existing "
                           "root-config pair. The ONLY way a plain apply may "
                           "lower a live pair (t_598fae61); without it, and "
                           "without the two operator env vars, the existing "
                           "pair is KEPT.",
            "default": False,
        },
        "take_node": {
            "type": "string",
            "description": "Reclaim ONE explicitly named node before applying: "
                           "stop its current unit and remove its serving.json "
                           "record, so this apply may place a family on it. "
                           "Never implied, never a list, never the "
                           "orchestrator's node; refuses while the node's "
                           "backend still has requests in flight or a media "
                           "unit still has a queued/rendering job. It does NOT "
                           "imply force_caps.",
        },
    },
    "required": ["template"],
    "additionalProperties": False,
}


# ── Handlers ──

def list_templates(args, **kwargs):
    """List available cluster templates (declared fleet layouts)."""
    try:
        ct = _get_cluster_template()
        return ct.list_templates()
    except Exception as e:
        return {"ok": False, "error": str(e)}


def preview_template(args, **kwargs):
    """Dry-run: what applying a template would change against the live cluster (no writes)."""
    tpl = args.get("template")
    if not tpl:
        return {"ok": False, "error": "template name required"}
    try:
        ct = _get_cluster_template()
        return ct.preview_template(tpl)
    except Exception as e:
        return {"ok": False, "error": str(e)}


def apply_template(args, **kwargs):
    """Apply a cluster template — reshapes the ENTIRE fleet (provisions orchestrator + workers). HIGH-RISK. GUARDED: confirm=true to execute; without confirm returns a preview."""
    tpl = args.get("template")
    if not tpl:
        return {"ok": False, "error": "template name required"}
    confirm = args.get("confirm") is True
    # t_598fae61: an existing root-config cap pair is KEPT by default;
    # force_caps=True (or the two operator env vars) is the only way through.
    force_caps = args.get("force_caps") is True
    # t_eaba8f04: one explicit node, reclaimed under the same guards the CLI
    # path runs — there is no agent-only route past them (the node_pause_tools
    # doctrine: the tool calls the SAME engine, so a tool call cannot mutate
    # what the CLI would refuse to mutate).
    take_node = args.get("take_node")
    try:
        ct = _get_cluster_template()
        return ct.apply_template(tpl, confirm=confirm, force_caps=force_caps,
                                 take_node=take_node)
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _get_cluster_template():
    """Lazy-import the cluster_template engine (same plugin)."""
    try:
        from . import cluster_template
    except ImportError:
        raise RuntimeError("cluster_template module not available — is the hscc-cluster plugin installed?")
    return cluster_template
