"""Enable the fleet media provider surface — gated on a media unit ACTUALLY serving.

Bootstrap has never owned the ``video_gen/openai_compat`` enable: it was a
hand-step in ``docs/ops/hermes-media.md`` §2. This module makes it
idempotent bootstrap wiring, with the one rule that kept it out of
bootstrap.sh until now (media-4node-shape-t_5cb98093.md §6 D-note): **never
baked blind**. Enabling the provider when no media unit serves would
advertise a dead capability — every request 400s ``Invalid model name`` at
the :4000 proxy (media-4node-shape §4 failover semantics).

The gate (design MEDIA 09, card t_c618b57b):

* a unit with ``kind: image|video`` in ``serving.json`` (M4's record — the
  same shape the F3 liveness probe in ``hscc_daemon/health.py`` reads), or
* explicit operator opt-in: ``HSCC_MEDIA_ENABLE=1``.
  ``HSCC_MEDIA_ENABLE=0`` is a hard KILL-SWITCH: nothing is touched even
  when a media unit IS serving.

Model ids, client defaults and per-model capabilities come from
``hscc-cluster/templates/media/<alias>.yaml`` — the M6 client-facing
defaults files (media-serving.md §4). The unit→alias link is the recipe
basename minus the ``-sgld`` suffix, which is the naming those recipes
already pin (``recipes/media/ltx-video-sgld.yaml`` → ``defaults:
served_model_name: ltx-video`` → ``templates/media/ltx-video.yaml``). No
model literal is duplicated in code, per the card decision.

Capabilities are written PER MODEL (``video_gen.openai_compat.models.<id>
.capabilities``, support-matrix addendum §4): one global capabilities()
cannot describe a fleet where Wan2.2 (T2V/I2V only) and licence-gated
models differ. What each alias advertises is the template's truth —
``ltx-video`` today: T2V+I2V only, ``supports_fl2va``/keyframes/V2V stay
False (pinned refused by
``hscc_daemon/tests/test_video_f2v_extend_expected_but_skipped.py``).

Today only the VIDEO surface has a plugin to enable. Image units PASS the
gate (design decision: shape detection is ``image|video``) but the writer
has no images plugin to point at — hermes has not shipped the surface — so
an image-only fleet gets a named no-op, never a guess.

Fill-empty everywhere, the house law: a value the config already names is
an operator statement and stays byte-identical (including a foreign
``video_gen.provider`` — that is a deliberate choice, preserved and
reported). Only a MISSING key gets the fleet value.
"""

import json
import os
import sys

# Sibling-module robustness: same pattern as enable_plugins.py (the whole
# hscc-bootstrap dir ships together, and a by-absolute-path import must still
# resolve). yaml comes in lazily like enable_plugins does — stdlib-only
# import keeps doctor-style offline reads cheap.
try:
    import enable_plugins
except ImportError:  # pragma: no cover - import-path robustness only
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import enable_plugins

import backup_util

# The two media kinds serving.json may name (hscc_daemon/health.py's
# MEDIA_UNIT_KINDS is the fleet-side twin; import kept local on purpose —
# hscc_daemon is not a bootstrap-path module and must never be imported
# from here).
MEDIA_UNIT_KINDS = ("image", "video")

#: The plugin key + toolset the video surface needs (docs/ops/hermes-media.md
#: §2). ``video_gen`` is in Hermes' _DEFAULT_OFF_TOOLSETS — without the
#: toolset the tool registers but no agent can call it.
VIDEO_PLUGIN_KEY = "video_gen/openai_compat"
VIDEO_TOOLSET = "video_gen"

#: Env opt-in. "1/true/yes/on" forces the surface on with no serving.json
#: unit; "0/false/no/off" forces it off regardless (kill-switch, R-side of
#: the same door — an operator pulling the plug must be obeyable without
#: editing serving.json).
MEDIA_ENABLE_ENV = "HSCC_MEDIA_ENABLE"
_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}

#: Template dir: repo layout is <root>/hscc-bootstrap + <root>/hscc-cluster;
#: the sibling path resolves from this file in BOTH the repo checkout
#: (bootstrap runs from here) and any copied tree that keeps the pair side
#: by side. Env override exists for tests and for a runtime dir that ships
#: the templates elsewhere — never for production drift.
MEDIA_TEMPLATES_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "hscc-cluster", "templates", "media")
MEDIA_TEMPLATES_DIR_ENV = "HSCC_MEDIA_TEMPLATES_DIR"


def media_gate(env=None, serving_path=None):
    """Decide whether bootstrap may touch the media provider keys.

    Returns ``(allowed, reason, units)`` — ``units`` are the media unit
    records found in serving.json (empty when the gate is env-decided or no
    media is present). Reading serving.json is tolerant: a missing/corrupt
    file reads as NO media (absence of proof is not proof — a gate that
    guessed ON from a broken file is the exact blind-bake this card
    forbids).
    """
    env = os.environ if env is None else env
    raw = str(env.get(MEDIA_ENABLE_ENV, "") or "").strip().lower()
    if raw in _FALSY:
        return False, f"{MEDIA_ENABLE_ENV}= kill-switch (value {raw!r})", []
    if raw in _TRUTHY:
        return True, f"{MEDIA_ENABLE_ENV}= opt-in", []
    units = media_units_from_serving(serving_path or enable_plugins.SERVING_JSON)
    if units:
        return True, f"{len(units)} media unit(s) serving", units
    return False, "no media unit serving (serving.json shape)", []


def media_units_from_serving(path):
    """Media unit records (``kind: image|video``) from serving.json. Tolerate
    missing/unreadable/corrupt/non-dict -> []. Chat units (kind absent) are
    never media — the M4 omit-if-default rule means absence IS the chat
    spelling."""
    try:
        with open(path) as fh:
            data = json.load(fh)
    except Exception:  # missing/unreadable -> gate sees NO media
        return []
    if not isinstance(data, dict):
        return []
    return [u for u in (data.get("units") or [])
            if isinstance(u, dict)
            and (u.get("kind") or "chat") in MEDIA_UNIT_KINDS]


def media_alias(unit):
    """Map a serving.json media unit to its ``templates/media/<alias>`` name.

    The alias is the recipe basename minus ``.yaml`` minus a trailing
    ``-sgld`` — the naming law the M1 recipes pin (ltx-video-sgld serves
    ``served_model_name: ltx-video``). Returns None (never a guess) when
    the unit names no recipe or the alias has no template file: an
    unresolvable alias means NO write for that unit, reported — the same
    fail-closed law as the gate.
    """
    recipe = str(unit.get("recipe") or "").strip()
    if not recipe:
        return None
    stem = os.path.splitext(os.path.basename(recipe))[0]
    if stem.endswith("-sgld"):
        stem = stem[:-len("-sgld")]
    return stem or None


def media_template(alias, templates_dir=None):
    """Read ``templates/media/<alias>.yaml`` (M6 client-facing defaults).
    Returns the mapping, or None when absent/unreadable/not a mapping."""
    import yaml
    d = os.environ.get(MEDIA_TEMPLATES_DIR_ENV) or templates_dir \
        or MEDIA_TEMPLATES_DIR
    path = os.path.join(d, f"{alias}.yaml")
    try:
        with open(path) as fh:
            data = yaml.safe_load(fh)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _fill_path(cfg, dotted, value):
    """Set cfg[dots...] ONLY if absent (or an explicit null hole). Returns
    True when it wrote. A non-mapping along the way is an operator
    statement we cannot safely edit — skipped (None), house rule for
    non-mapping sections."""
    keys = dotted.split(".")
    node = cfg
    for k in keys[:-1]:
        nxt = node.get(k)
        if nxt is None:
            nxt = {}
            node[k] = nxt
        if not isinstance(nxt, dict):
            return False
        node = nxt
    last = keys[-1]
    if last in node and node[last] is not None:
        return False
    node[last] = value
    return True


def _ensure_media_video_block(cfg, tpl, alias):
    """Fill-empty the video_gen surface for ONE template. Returns a list of
    the dotted keys written (possibly empty = already wired).

    The provider key is checked FIRST: a config that already names a
    non-``openai_compat`` provider is an operator statement (fal/xai/...)
    — nothing in this block is written over it, and the caller reports
    ``foreign-provider-kept``."""
    current = cfg.get("video_gen")
    if isinstance(current, dict):
        prov = current.get("provider")
        if prov not in (None, "openai_compat"):
            return None      # signal: foreign provider, wrote nothing
    elif current is not None:
        return None          # `video_gen: something` — cannot edit safely
    written = []
    # `or`-style fill of a whole missing block would clobber nothing, but
    # per-key fills keep partial operator blocks intact — so every key
    # goes through _fill_path.
    fills = [
        ("video_gen.provider", "openai_compat"),
        ("video_gen.model", tpl.get("model") or alias),
        # The proxy, never a node address (media-serving.md §7): reuse
        # bootstrap's ONE proxy-url constant, no second literal.
        ("video_gen.openai_compat.base_url", enable_plugins.WORKER_PROXY_URL),
        # env-var NAME holding the bearer, not the bearer itself.
        ("video_gen.openai_compat.api_key_env", "HSCC_PROXY_API_KEY"),
    ]
    if tpl.get("poll_interval_s") is not None:
        fills.append(
            ("video_gen.openai_compat.poll_interval_s", tpl["poll_interval_s"]))
    caps = tpl.get("capabilities")
    if isinstance(caps, dict) and caps:
        # Per-model capabilities (addendum §4): written under the SERVED id.
        model_id = str(tpl.get("model") or alias)
        fills.append(
            (f"video_gen.openai_compat.models.{model_id}.capabilities", caps))
    for dotted, value in fills:
        if _fill_path(cfg, dotted, value):
            written.append(dotted)
    return written


def _ensure_media_image_note(cfg, tpl, alias):
    """Image surface: detected, but hermes ships no images plugin for us to
    enable yet (media-serving.md §4's M6 image block is a hand config; the
    PLURAL surface this card gates is the plugin one). NO config key is
    touched — never guess a config shape a future surface may not have."""
    return []


_KIND_WRITERS = {"video": _ensure_media_video_block, "image": _ensure_media_image_note}


def ensure_media_provider(cfg, env=None, serving_path=None, templates_dir=None):
    """Wire the gated media provider surface into ONE config dict (pure —
    no file IO; callers own load/backup/write like every ensure_* here).

    Returns ``{"status": ..., "wrote": [dotted keys], "reason": gate
    reason, "aliases": [handled aliases]}`` with status one of:

      ``gate-off``               — no media serving and no opt-in: NOTHING
                                   touched (the whole point of the card).
      ``wired``                  — keys written this call.
      ``already-wired``          — gate ON, every key already present.
      ``no-templated-unit``      — media serving but no unit resolves to a
                                   ``templates/media/<alias>.yaml`` (named,
                                   never guessed).
      ``foreign-provider-kept``  — video_gen.provider names someone else:
                                   left byte-identical, reported.
      ``image-only``             — only image units resolved: detected, no
                                   plugin surface exists to enable yet.
    """
    allowed, reason, units = media_gate(env=env, serving_path=serving_path)
    if not allowed:
        return {"status": "gate-off", "wrote": [], "reason": reason, "aliases": []}
    if not units:
        # env opt-in with no serving units: enable every template that
        # declares the kind WITH a plugin today (video). An opt-in is an
        # operator saying "media is coming" — the ids still come from the
        # templates, never from a literal.
        units = _opt_in_units(templates_dir)
    wrote, statuses, aliases = [], [], []
    for u in units:
        alias = media_alias(u)
        kind = (u.get("kind") or "chat")
        if alias is None or kind not in MEDIA_UNIT_KINDS:
            continue
        tpl = media_template(alias, templates_dir)
        if tpl is None:
            continue                      # no template -> named skip below
        aliases.append(alias)
        out = _KIND_WRITERS[kind](cfg, tpl, alias)
        if out is None:
            statuses.append("foreign-provider-kept")
        elif out:
            statuses.append("wired")
            wrote.extend(out)
        else:
            statuses.append("image-only" if kind == "image" else "already-wired")
    # Plugin + toolset keys ride ONLY the writes: a gate-off config never
    # gains them, and so does one whose video block a foreign provider owns.
    plugin_added, toolset_added = [], []
    if "wired" in statuses:
        plugin_added = enable_plugins._ensure_plugins_enabled(cfg, [VIDEO_PLUGIN_KEY])
        toolset_added = enable_plugins._ensure_toolsets(cfg, [VIDEO_TOOLSET])
        wrote = plugin_added + toolset_added + wrote
    status = "wired" if wrote else (
        statuses[0] if statuses else "no-templated-unit")
    return {"status": status, "wrote": wrote, "reason": reason, "aliases": aliases}


def _opt_in_units(templates_dir=None):
    """Units synthesized from the templates dir for a no-serving opt-in:
    every <alias>.yaml that declares a kind, as a synthetic unit record
    (recipe name is what media_alias reads back)."""
    import yaml
    d = os.environ.get(MEDIA_TEMPLATES_DIR_ENV) or templates_dir \
        or MEDIA_TEMPLATES_DIR
    units = []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return units
    for name in names:
        if not name.endswith(".yaml"):
            continue
        alias = name[:-len(".yaml")]
        try:
            with open(os.path.join(d, name)) as fh:
                data = yaml.safe_load(fh)
        except Exception:
            continue
        if isinstance(data, dict) and data.get("kind") in MEDIA_UNIT_KINDS:
            units.append({"kind": data["kind"],
                          "recipe": f"media/{alias}-sgld.yaml"})
    return units


def ensure_media_provider_for_home(home, dry_run=False, env=None,
                                   serving_path=None, templates_dir=None):
    """Apply :func:`ensure_media_provider` to ONE Hermes home's config.yaml.

    The root/home is taken as GIVEN — never derived from ambient
    HERMES_HOME (the t_267f9d88 class: a dispatched worker carries a
    profile home; a sweep derived from it rewrote live trees from tests).
    Returns the ensure_media_provider report; a missing/corrupt config is
    skipped as ``no-config``/``unreadable`` (Hermes owns creation and
    repair). Writes only when something was actually added, backup-first.
    """
    path = os.path.join(os.path.expanduser(str(home)), "config.yaml")
    if not os.path.isfile(path):
        return {"status": "no-config", "path": path}
    try:
        import yaml
        with open(path) as fh:
            cfg = yaml.safe_load(fh) or {}
    except Exception:
        return {"status": "unreadable", "path": path}
    if not isinstance(cfg, dict):
        return {"status": "unreadable", "path": path}
    report = ensure_media_provider(cfg, env=env, serving_path=serving_path,
                                   templates_dir=templates_dir)
    report["path"] = path
    if report["wrote"] and not dry_run:
        backup_util.backup_file(path)
        with open(path, "w") as fh:
            import yaml as _yaml
            _yaml.safe_dump(cfg, fh, sort_keys=False, default_flow_style=False)
    return report
