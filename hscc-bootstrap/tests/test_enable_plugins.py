import json

import yaml

import enable_plugins


def _write(p, data):
    p.write_text(yaml.safe_dump(data))
    return str(p)


# ── plugins.enabled ──────────────────────────────────────────────────────────

def test_adds_missing_plugins(tmp_path):
    path = _write(tmp_path / "config.yaml",
                  {"model": {"default": "X"},
                   "plugins": {"enabled": ["hscc-cluster"]},
                   "toolsets": ["hermes-cli", "hscc-cluster", "sparkrun"]})
    res = enable_plugins.enable(path)
    assert res["plugins"] == ["hscc-commands", "sparkrun-hermes"]
    cfg = yaml.safe_load(open(path))
    assert cfg["plugins"]["enabled"] == [
        "hscc-cluster", "hscc-commands", "sparkrun-hermes"]
    assert cfg["model"]["default"] == "X"          # rest preserved


def test_creates_enabled_when_absent(tmp_path):
    path = _write(tmp_path / "config.yaml",
                  {"toolsets": ["hermes-cli", "hscc-cluster", "sparkrun"]})
    res = enable_plugins.enable(path)
    assert set(res["plugins"]) == {
        "hscc-cluster", "hscc-commands", "sparkrun-hermes"}


# ── toolsets ─────────────────────────────────────────────────────────────────

def test_adds_missing_toolset_to_list(tmp_path):
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": [
                      "hscc-cluster", "hscc-commands", "sparkrun-hermes"]},
                   "toolsets": ["hermes-cli", "hscc-cluster", "kanban"]})
    res = enable_plugins.enable(path)
    assert res["toolsets"] == ["sparkrun", "delegation"]
    cfg = yaml.safe_load(open(path))
    assert cfg["toolsets"] == [
        "hermes-cli", "hscc-cluster", "kanban", "sparkrun", "delegation"]


def test_toolsets_json_string_normalized_to_list(tmp_path):
    # config may store toolsets as a JSON-string; we normalize to a YAML list.
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": [
                      "hscc-cluster", "hscc-commands", "sparkrun-hermes"]},
                   "toolsets": json.dumps(["hermes-cli", "kanban"])})
    res = enable_plugins.enable(path)
    assert set(res["toolsets"]) == {"hscc-cluster", "sparkrun", "delegation"}
    cfg = yaml.safe_load(open(path))
    assert isinstance(cfg["toolsets"], list)
    assert all(t in cfg["toolsets"]
               for t in ("hscc-cluster", "sparkrun", "delegation"))


def test_toolsets_absent_seeds_default_plus_hscc(tmp_path):
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": [
                      "hscc-cluster", "hscc-commands", "sparkrun-hermes"]}})
    res = enable_plugins.enable(path)
    cfg = yaml.safe_load(open(path))
    assert cfg["toolsets"] == [
        "hermes-cli", "hscc-cluster", "sparkrun", "delegation"]
    assert set(res["toolsets"]) == {"hscc-cluster", "sparkrun", "delegation"}


# ── idempotency + guards ─────────────────────────────────────────────────────

def _fully_wired_cfg():
    return {
        "plugins": {"enabled": ["hscc-cluster", "hscc-commands", "sparkrun-hermes"]},
        "toolsets": ["hermes-cli", "hscc-cluster", "kanban", "sparkrun",
                     "delegation"],
        "kanban": {"default_assignee": enable_plugins.DEFAULT_ASSIGNEE,
                   "max_in_progress": enable_plugins.MAX_IN_PROGRESS,
                   "max_in_progress_per_profile":
                       enable_plugins.MAX_IN_PROGRESS_PER_PROFILE,
                   "auto_review": {
                       "review_roles": [r.strip() for r in enable_plugins.REVIEW_ROLES if r.strip()],
                       "reviewer": enable_plugins.REVIEWER_PROFILE},
                   "failure_limit": enable_plugins.REJECT_ESCALATE_LIMIT,
                   "worktree": {
                       "out_of_tree_root": enable_plugins.OUT_OF_TREE_WORKTREE_ROOT,
                       "out_of_tree_repos": list(enable_plugins.OUT_OF_TREE_WORKTREE_REPOS)}},
        "delegation": {"base_url": enable_plugins.WORKER_PROXY_URL,
                       "model": enable_plugins.WORKER_MODEL,
                       "provider": "custom",
                       "api_key": enable_plugins.WORKER_PROXY_KEY,
                       "max_concurrent_children":
                           enable_plugins.MAX_CONCURRENT_CHILDREN},
        "compression": {"threshold": enable_plugins.COMPACT_THRESHOLD,
                        "threshold_tokens": enable_plugins._compaction_cap()[0]},
        "auxiliary": {
            "compression": {
                "base_url": enable_plugins.COMPACT_URL,
                "model": enable_plugins.COMPACT_MODEL,
                "provider": "custom",
                "api_key": enable_plugins.COMPACT_KEY,
                "timeout": enable_plugins.COMPACT_TIMEOUT},
            **{task: {
                "provider": "custom",
                "base_url": enable_plugins.COMPACT_URL,
                "model": enable_plugins.COMPACT_MODEL,
                "api_key": enable_plugins.COMPACT_KEY,
            } for task in enable_plugins._LOCAL_TEXT_AUX_TASKS},
            # t_proxy_outage_20261011: goal_judge is part of a fully-wired config.
            "goal_judge": dict(enable_plugins.GOAL_JUDGE),
        },
        "fallback_providers": [{
            "provider": "custom",
            "model": enable_plugins.FALLBACK_MODEL,
            "base_url": enable_plugins.FALLBACK_URL,
            "api_key": enable_plugins.FALLBACK_KEY}],
        "prompt_caching": {"cache_ttl": "1hr"},
        "dashboard": {"public_url": enable_plugins.DASHBOARD_PUBLIC_URL},
        "hooks": {
            "pre_tool_call": [{"matcher": "hscc-cluster", "command": "cluster-guard.py", "timeout": 10}],
            "post_tool_call": [{"matcher": "hscc-cluster", "command": "cluster-guard.py", "timeout": 5}],
            "on_session_start": [{"command": "cluster-guard.py", "timeout": 5}],
        },
        "gateway": {"multiplex_profiles": True},
        "multiplex_profiles": True,
        "approvals": {"single_query_mode": "approve"},
    }


def test_fully_wired_is_noop(tmp_path):
    path = _write(tmp_path / "config.yaml", _fully_wired_cfg())
    before = open(path).read()
    res = enable_plugins.enable(path)
    # No config section changed (hooks already wired) — but the hook FILE
    # install result is always surfaced on `hooks_file`, and the per-home
    # plugins.enabled tiering on `plugins_homes` (a dict, like hooks_file: the
    # changed-list contract below holds for every OTHER key).
    assert all(v == [] for k, v in res.items()
               if k not in ("hooks_file", "plugins_homes"))
    assert "hooks_file" in res
    assert res["plugins_homes"] == {}, "a wired tree must not be rewritten"
    assert open(path).read() == before              # no rewrite, no backup churn


def test_missing_config_noop(tmp_path):
    """A missing config.yaml changes nothing — and now SAYS which path it was.

    The no-op is deliberate: Hermes owns config.yaml and creates it on first
    run, so bootstrap must not invent one. But returning a bare "nothing
    changed" dict made the installer report "config wired / already wired (no
    changes)" on a fresh machine where nothing had been wired at all. The
    result therefore carries `config_missing` so the caller can tell
    "nothing to do" apart from "nothing was done".
    """
    missing = tmp_path / "nope.yaml"
    res = enable_plugins.enable(str(missing))

    # Still a no-op: every change list empty, and no file conjured into place.
    changed = {k: v for k, v in res.items() if isinstance(v, (list, tuple))}
    assert changed == {"plugins": [], "plugins_pruned": [], "toolsets": [],
                       "kanban": [],
                       "delegation": [], "compaction": [], "text_aux": [],
                       "goal_judge": [], "goal_judge_profiles": [],
                       "fallback": [], "bitwarden": [], "prompt_caching": [],
                       "dashboard": [], "multiplex": [], "hooks": [],
                       "approvals": [], "worktree": []}
    assert not missing.exists(), "enable() must not create config.yaml"

    # ...but the absence is reported, not silently swallowed.
    assert res.get("config_missing") == str(missing)


def test_present_config_does_not_report_missing(tmp_path):
    """The marker appears ONLY when the config is genuinely absent."""
    cfg = tmp_path / "config.yaml"
    cfg.write_text("plugins:\n  enabled: []\n")
    res = enable_plugins.enable(str(cfg))
    assert "config_missing" not in res


# ── fleet routing (kanban + delegation) ──────────────────────────────────────

def test_routing_filled_on_fresh_config(tmp_path):
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": [
                      "hscc-cluster", "hscc-commands", "sparkrun-hermes"]},
                   "toolsets": ["hermes-cli", "hscc-cluster", "kanban", "sparkrun"]})
    res = enable_plugins.enable(path)
    assert "default_assignee" in res["kanban"]
    assert set(res["delegation"]) == {
        "base_url", "model", "provider", "api_key", "max_concurrent_children"}
    cfg = yaml.safe_load(open(path))
    assert cfg["kanban"]["default_assignee"] == enable_plugins.DEFAULT_ASSIGNEE
    assert cfg["kanban"]["max_in_progress"] == enable_plugins.MAX_IN_PROGRESS
    assert cfg["delegation"]["base_url"] == enable_plugins.WORKER_PROXY_URL
    assert cfg["delegation"]["max_concurrent_children"] == \
        enable_plugins.MAX_CONCURRENT_CHILDREN


def test_routing_preserves_operator_choices(tmp_path):
    # An operator-set default_assignee + a LARGER cap + a custom delegation
    # endpoint must all be kept.
    cfg = _fully_wired_cfg()
    cfg["kanban"]["default_assignee"] = "my-special-worker"
    cfg["kanban"]["max_in_progress"] = 99           # larger than default
    cfg["delegation"]["base_url"] = "http://my-proxy:9000/v1"
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    assert all(v == [] for k, v in res.items()
               if k not in ("hooks_file", "plugins_homes"))
    assert "hooks_file" in res
    out = yaml.safe_load(open(path))
    assert out["kanban"]["default_assignee"] == "my-special-worker"
    assert out["kanban"]["max_in_progress"] == 99   # not lowered
    assert out["delegation"]["base_url"] == "http://my-proxy:9000/v1"


def test_delegation_low_cap_survives_reconcile(tmp_path):
    # The operator bug: a low max_concurrent_children was silently flipped to
    # the default on every enable() run, because the old guard only PRESERVED
    # values LARGER than the default and raised smaller ones toward it. A lower
    # operator cap is STRICTER (throttles fan-out — a safety brake), so a
    # bootstrap must preserve it, exactly as kanban max_in_progress is. Run a
    # full reconcile over a config whose capacity is deliberately 1 (below the
    # 2 default) and prove it stays 1.
    cfg = _fully_wired_cfg()
    cfg["delegation"]["max_concurrent_children"] = 1  # operator's cap, below default
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    # Nothing changed at all — the reconcile is a no-op over the operator config.
    assert "max_concurrent_children" not in res["delegation"]
    assert yaml.safe_load(open(path))["delegation"]["max_concurrent_children"] == 1


def test_delegation_string_cap_preserved(tmp_path):
    # A cap stored int-like as a digit string ("2") is an operator value and
    # must survive, matching how the kanban caps treat int-like values.
    cfg = _fully_wired_cfg()
    cfg["delegation"]["max_concurrent_children"] = "2"
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    assert "max_concurrent_children" not in res["delegation"]
    assert yaml.safe_load(open(path))["delegation"]["max_concurrent_children"] == "2"


# ── approvals.single_query_mode ────────────────────────────────────────────────

def test_single_query_mode_seeded_when_absent(tmp_path):
    # A fresh config with no approvals key must get single_query_mode=approve,
    # so every dispatched single-query (-q) worker can execute code (no human
    # exists to approve in -q mode; deny blocks execute_code outright).
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"]})
    res = enable_plugins.enable(path)
    assert res["approvals"] == ["single_query_mode"]
    cfg = yaml.safe_load(open(path))
    assert cfg["approvals"]["single_query_mode"] == "approve"


def test_single_query_mode_deny_survives_reconcile(tmp_path):
    # An operator who has deliberately set single_query_mode=deny (their call;
    # they may WANT interactive-only approval) must keep it. Silently flipping
    # an approval setting to approve would be worse than the bug it fixes —
    # mirror the preserve-the-operator semantics of max_concurrent_children.
    cfg = _fully_wired_cfg()
    cfg["approvals"]["single_query_mode"] = "deny"
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    assert "single_query_mode" not in res["approvals"]
    assert yaml.safe_load(open(path))["approvals"]["single_query_mode"] == "deny"


def test_fallback_seeded_when_absent(tmp_path):
    """M5: a fresh config gets a worker-LB fallback provider."""
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"]})
    res = enable_plugins.enable(path)
    assert res["fallback"] == ["fallback_providers"]
    fp = yaml.safe_load(open(path))["fallback_providers"]
    assert fp[0]["base_url"] == enable_plugins.FALLBACK_URL
    assert fp[0]["model"] == enable_plugins.FALLBACK_MODEL


def test_fallback_preserves_operator_chain(tmp_path):
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"],
                   "fallback_providers": [{"provider": "x", "model": "m"}]})
    enable_plugins.enable(path)
    fp = yaml.safe_load(open(path))["fallback_providers"]
    assert fp == [{"provider": "x", "model": "m"}]   # untouched


def test_compaction_aux_defaults_to_orchestrator(tmp_path):
    """H1: with no override, aux.compression points at the orchestrator :8000,
    NOT the worker proxy (avoids re-arming the compaction freeze)."""
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"]})
    enable_plugins.enable(path)
    aux = yaml.safe_load(open(path)).get("auxiliary", {}).get("compression", {})
    # aux compaction targets the orchestrator (COMPACT_URL/COMPACT_BASE_URL),
    # NOT the worker proxy (WORKER_PROXY_URL) — they are different endpoints.
    assert aux.get("base_url") == enable_plugins.COMPACT_URL
    assert "192.0.2.244" in aux["base_url"]


def test_worker_proxy_default_is_lb_4000(tmp_path):
    """WORKER_PROXY_URL must point at the LiteLLM LB (:4000), NOT raw vLLM (:8000).
    Worker traffic goes through the LB to avoid dumping on a single GPU."""
    assert enable_plugins.WORKER_PROXY_URL == "http://localhost:4000/v1"
    assert "4000" in enable_plugins.WORKER_PROXY_URL
    assert "8000" not in enable_plugins.WORKER_PROXY_URL


def test_dashboard_default_targets_gateway(tmp_path):
    """DASHBOARD_PUBLIC_URL defaults to GATEWAY_HOST:3000 (the gateway Mac
    Studio), NOT ORCH_MODEL_HOST. The gateway runs Hermes + dashboard + LB;
    the orchestrator runs vLLM :8000 only."""
    assert enable_plugins.DASHBOARD_PUBLIC_URL == f"http://{enable_plugins.GATEWAY_HOST}:3000"
    assert enable_plugins.GATEWAY_HOST != enable_plugins.ORCH_MODEL_HOST


def test_compaction_model_defaults_to_orch_model(tmp_path):
    """When COMPACT_URL defaults to orch :8000, COMPACT_MODEL must resolve to
    the orchestrator-model alias, NOT the worker-model alias. A mismatch
    causes every compression call to 404. Only when COMPACT_URL is overridden
    to a non-orch URL does COMPACT_MODEL fall back to worker-model."""
    assert enable_plugins.COMPACT_URL == f"http://{enable_plugins.ORCH_MODEL_HOST}:8000/v1"
    assert enable_plugins.COMPACT_MODEL == enable_plugins.ORCH_MODEL
    assert enable_plugins.COMPACT_MODEL != enable_plugins.WORKER_MODEL


def test_compaction_model_switches_when_url_customized(monkeypatch):
    """If the operator overrides COMPACT_URL to a non-orch endpoint, the model
    should fall back to WORKER_MODEL (not ORCH_MODEL) since the operator is
    pointing at a different cluster."""
    monkeypatch.setenv("HSCC_COMPACT_URL", "http://other-host:8000/v1")
    import importlib
    import enable_plugins as ep
    importlib.reload(ep)
    assert ep.COMPACT_MODEL == ep.WORKER_MODEL


def test_compaction_url_customized_keeps_model_override(monkeypatch):
    """When the operator overrides COMPACT_URL, an explicit HSCC_COMPACT_MODEL
    env var is STILL respected (not overridden by WORKER_MODEL default)."""
    monkeypatch.setenv("HSCC_COMPACT_URL", "http://other-host:8000/v1")
    monkeypatch.setenv("HSCC_COMPACT_MODEL", "my/custom-model")
    import importlib
    import enable_plugins as ep
    importlib.reload(ep)
    assert ep.COMPACT_MODEL == "my/custom-model"


# ── Card B1: model-alias defaults ───────────────────────────────────────────

def test_defaults_are_aliases_when_env_unset():
    """With no HSCC_* env overrides, the defaults are the stable LOGICAL
    ALIASES, not concrete model ids."""
    import importlib
    import enable_plugins as ep
    importlib.reload(ep)   # re-read with a clean env (prior reload tests may have
                           # left stale module-level constants)
    assert ep.ORCH_MODEL == "orchestrator-model"
    assert ep.WORKER_MODEL == "worker-model"
    assert ep.FALLBACK_MODEL == "worker-model"
    # Compaction pointing at the default orch endpoint resolves to the orch alias.
    assert ep.COMPACT_MODEL == "orchestrator-model"
    # Sanity: the whole point — aliases, not the old concrete ids.
    assert ep.ORCH_MODEL != "deepseek-ai/DeepSeek-V4-Flash-0731"
    assert ep.WORKER_MODEL != "Qwen/Qwen3.6-27B-FP8"


# ── t_dd03a5c7: dispatch-cap default pin (the 30/10 footgun guard) ──────────

_CAP_ENV_KEYS = ("HSCC_MAX_IN_PROGRESS", "HSCC_MAX_IN_PROGRESS_PER_PROFILE",
                 "HSCC_MAX_CONCURRENT_CHILDREN")


def test_cap_defaults_are_fleet_parity_when_env_unset(monkeypatch):
    """A bare bootstrap CLI run (no gateway-plist env) lands live-parity caps.

    W1 bootstrap e2e (t_fa5bc898): the 10/3 fleet answer lived ONLY as
    gateway-plist env, so a bootstrap CLI run — never carrying that env —
    fill-wired every fresh home to the old loose code defaults (30/10 +
    delegation 9), reproducing the named footgun verbatim. The defaults now
    ARE the fleet answer and this pins them as literals, NOT symbolically:
    asserting against ep.MAX_IN_PROGRESS here would re-green by itself if
    someone reverted the default. Same reasoning for delegation as caps:
    fill-if-absent keeps an operator's deliberate value, a default may only
    ever be the value a fresh home should actually get.
    """
    import importlib
    import enable_plugins as ep
    for key in _CAP_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    importlib.reload(ep)   # constants bind from env at import (reload-test convention)
    assert ep.MAX_IN_PROGRESS == 10
    assert ep.MAX_IN_PROGRESS_PER_PROFILE == 3
    assert ep.MAX_CONCURRENT_CHILDREN == 2
    # Cross-check the fleet source of truth: preserve_gateway_env re-asserts
    # the same pair into the gateway plist — code default and plist answer may
    # not diverge (the divergence WAS this bug).
    import preserve_gateway_env as pge
    want = pge.hscc_gateway_env()
    assert ep.MAX_IN_PROGRESS == int(want["HSCC_MAX_IN_PROGRESS"])
    assert ep.MAX_IN_PROGRESS_PER_PROFILE == int(
        want["HSCC_MAX_IN_PROGRESS_PER_PROFILE"])


def test_cap_env_overrides_still_win(monkeypatch):
    """The env-override path is untouched: an operator/fleet env still wins."""
    import importlib
    import enable_plugins as ep
    for key, val in zip(_CAP_ENV_KEYS, ("6", "2", "4")):
        monkeypatch.setenv(key, val)
    importlib.reload(ep)
    assert (ep.MAX_IN_PROGRESS, ep.MAX_IN_PROGRESS_PER_PROFILE,
            ep.MAX_CONCURRENT_CHILDREN) == (6, 2, 4)
    # Re-read clean for later tests (module constants are NOT auto-reverted
    # by monkeypatch — every reload test restores the clean state itself).
    for key in _CAP_ENV_KEYS:
        monkeypatch.delenv(key, raising=False)
    importlib.reload(ep)
    assert ep.MAX_IN_PROGRESS == 10


def test_worker_model_override_wins(monkeypatch):
    """HSCC_WORKER_MODEL forces a concrete id, bypassing the alias default."""
    monkeypatch.setenv("HSCC_WORKER_MODEL", "my-org/my-worker-concrete")
    import importlib
    import enable_plugins as ep
    importlib.reload(ep)
    assert ep.WORKER_MODEL == "my-org/my-worker-concrete"
    # Drop the override and re-read so later tests see the clean aliases again
    # (the module-level constant is not auto-reverted by monkeypatch).
    monkeypatch.delenv("HSCC_WORKER_MODEL", raising=False)
    importlib.reload(ep)
    assert ep.WORKER_MODEL == "worker-model"


def test_orch_model_override_wins(monkeypatch):
    """HSCC_ORCH_MODEL forces a concrete id, bypassing the alias default."""
    monkeypatch.setenv("HSCC_ORCH_MODEL", "my-org/my-orch-concrete")
    import importlib
    import enable_plugins as ep
    importlib.reload(ep)
    assert ep.ORCH_MODEL == "my-org/my-orch-concrete"
    # Restore clean aliases for later tests.
    monkeypatch.delenv("HSCC_ORCH_MODEL", raising=False)
    importlib.reload(ep)
    assert ep.ORCH_MODEL == "orchestrator-model"


def test_compaction_model_aliased_written_into_config(tmp_path):
    """_ensure_compaction writes the resolved ALIAS into aux.compression when
    the field is empty (not a concrete id)."""
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"]})
    enable_plugins.enable(path)
    aux = yaml.safe_load(open(path))["auxiliary"]["compression"]
    assert aux["model"] == enable_plugins.COMPACT_MODEL
    assert aux["model"] == "orchestrator-model"   # alias, not a concrete id


def test_text_auxiliaries_aliased_written_into_config(tmp_path):
    """_ensure_text_auxiliaries writes the resolved ALIAS into each text aux
    task's model field, not a concrete id."""
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"]})
    enable_plugins.enable(path)
    aux_root = yaml.safe_load(open(path))["auxiliary"]
    for task in enable_plugins._LOCAL_TEXT_AUX_TASKS:
        assert aux_root[task]["model"] == enable_plugins.COMPACT_MODEL


def test_worktree_placement_seeded_when_absent(tmp_path):
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]},
                   "toolsets": ["kanban"]})
    res = enable_plugins.enable(path)
    k = yaml.safe_load(open(path))["kanban"]
    wt = k["worktree"]
    assert wt["out_of_tree_root"] == enable_plugins.OUT_OF_TREE_WORKTREE_ROOT
    assert wt["out_of_tree_repos"] == enable_plugins.OUT_OF_TREE_WORKTREE_REPOS
    assert "worktree.out_of_tree_root" in res["worktree"]
    assert "worktree.out_of_tree_repos" in res["worktree"]


def test_worktree_placement_preserves_operator_choice(tmp_path):
    cfg = _fully_wired_cfg()
    cfg["kanban"]["worktree"] = {
        "out_of_tree_root": "/srv/other-anchor",
        "out_of_tree_repos": ["/repo/custom-a"],
    }
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    k = yaml.safe_load(open(path))["kanban"]["worktree"]
    assert k["out_of_tree_root"] == "/srv/other-anchor"     # not overwritten
    assert k["out_of_tree_repos"] == ["/repo/custom-a"]     # not overwritten
    assert res["worktree"] == []


def test_worktree_placement_fills_empty_root_only(tmp_path):
    # out_of_tree_root empty string → filled; repos present → preserved.
    cfg = _fully_wired_cfg()
    cfg["kanban"]["worktree"] = {
        "out_of_tree_root": "",
        "out_of_tree_repos": ["/repo/custom-a"],
    }
    path = _write(tmp_path / "config.yaml", cfg)
    enable_plugins.enable(path)
    k = yaml.safe_load(open(path))["kanban"]["worktree"]
    assert k["out_of_tree_root"] == enable_plugins.OUT_OF_TREE_WORKTREE_ROOT
    assert k["out_of_tree_repos"] == ["/repo/custom-a"]  # preserved


def test_auto_review_seeded_when_absent(tmp_path):
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]},
                   "toolsets": ["kanban"]})
    enable_plugins.enable(path)
    k = yaml.safe_load(open(path))["kanban"]
    assert k["auto_review"]["reviewer"] == enable_plugins.REVIEWER_PROFILE
    assert "worker" in k["auto_review"]["review_roles"]
    assert k["failure_limit"] == enable_plugins.REJECT_ESCALATE_LIMIT


def test_auto_review_preserves_operator_choice(tmp_path):
    cfg = _fully_wired_cfg()
    cfg["kanban"]["auto_review"] = {"review_roles": ["custom"], "reviewer": "my-reviewer"}
    cfg["kanban"]["failure_limit"] = 1          # stricter than default — keep
    path = _write(tmp_path / "config.yaml", cfg)
    enable_plugins.enable(path)
    k = yaml.safe_load(open(path))["kanban"]
    assert k["auto_review"]["reviewer"] == "my-reviewer"   # not overwritten
    assert k["failure_limit"] == 1                          # not raised


def test_caps_raised_when_too_low(tmp_path):
    cfg = _fully_wired_cfg()
    cfg["kanban"]["max_in_progress"] = 2            # below default → preserved (STRICTER)
    cfg["kanban"]["max_in_progress_per_profile"] = 1
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    # Lower caps are STRICTER — not raised to defaults.
    assert "max_in_progress" not in res["kanban"]
    assert "max_in_progress_per_profile" not in res["kanban"]
    out = yaml.safe_load(open(path))
    assert out["kanban"]["max_in_progress"] == 2
    assert out["kanban"]["max_in_progress_per_profile"] == 1


def test_caps_preserved_when_operator_set_low(tmp_path):
    """A deliberate operator-set lower cap (6/2) is NOT raised to defaults (10/3).
    Mirror the failure_limit pattern: a lower value is STRICTER, never clobbered."""
    cfg = _fully_wired_cfg()
    cfg["kanban"]["max_in_progress"] = 6
    cfg["kanban"]["max_in_progress_per_profile"] = 2
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    assert "max_in_progress" not in res["kanban"]
    assert "max_in_progress_per_profile" not in res["kanban"]
    out = yaml.safe_load(open(path))
    assert out["kanban"]["max_in_progress"] == 6
    assert out["kanban"]["max_in_progress_per_profile"] == 2


def test_caps_preserved_when_stored_as_string_or_float(tmp_path):
    """An int-LIKE operator cap ("6" / 6.0) is still an operator-set cap and
    must NOT be clobbered back to the default — the isinstance(int)-only guard
    used to silently raise these to the loose old defaults 30/10 (the
    concurrency-reversion footgun)."""
    cfg = _fully_wired_cfg()
    cfg["kanban"]["max_in_progress"] = "6"          # string digit
    cfg["kanban"]["max_in_progress_per_profile"] = 2.0  # whole float
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    assert "max_in_progress" not in res["kanban"]
    assert "max_in_progress_per_profile" not in res["kanban"]
    out = yaml.safe_load(open(path))
    assert out["kanban"]["max_in_progress"] == "6"
    assert out["kanban"]["max_in_progress_per_profile"] == 2.0


def test_is_int_like():
    """The int-like predicate: ints/whole-floats/digit-strings qualify;
    non-numeric strings, fractional floats, None, and nan/inf do not."""
    assert enable_plugins._is_int_like(6) is True
    assert enable_plugins._is_int_like(6.0) is True
    assert enable_plugins._is_int_like("6") is True
    assert enable_plugins._is_int_like(" 6 ") is True
    assert enable_plugins._is_int_like(6.5) is False
    assert enable_plugins._is_int_like("six") is False
    assert enable_plugins._is_int_like("6.0") is False
    assert enable_plugins._is_int_like(None) is False
    assert enable_plugins._is_int_like(float("nan")) is False
    assert enable_plugins._is_int_like(float("inf")) is False


def test_caps_just_set_to_defaults_is_noop(tmp_path):
    """Caps already equal to defaults → no change."""
    cfg = _fully_wired_cfg()
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    assert "max_in_progress" not in res["kanban"]
    assert "max_in_progress_per_profile" not in res["kanban"]


def test_bad_plugins_shape_does_not_clobber(tmp_path):
    path = _write(tmp_path / "config.yaml",
                  {"plugins": "weird-string",
                   "toolsets": ["hermes-cli", "hscc-cluster", "sparkrun"]})
    res = enable_plugins.enable(path)
    assert res["plugins"] == []
    assert yaml.safe_load(open(path))["plugins"] == "weird-string"


def test_bad_toolsets_shape_does_not_clobber(tmp_path):
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": [
                      "hscc-cluster", "hscc-commands", "sparkrun-hermes"]},
                   "toolsets": {"weird": "dict"}})
    res = enable_plugins.enable(path)
    assert res["toolsets"] == []
    assert yaml.safe_load(open(path))["toolsets"] == {"weird": "dict"}


# ── compaction ───────────────────────────────────────────────────────────────

def test_compaction_threshold_raised(tmp_path, monkeypatch):
    monkeypatch.setattr(enable_plugins, "COMPACT_URL", "")  # no aux endpoint
    cfg = _fully_wired_cfg()
    cfg["compression"]["threshold"] = 0.4   # below default -> raise
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    assert "threshold" in res["compaction"]
    assert yaml.safe_load(open(path))["compression"]["threshold"] == \
        enable_plugins.COMPACT_THRESHOLD


def test_compaction_aux_wired_when_url_set(tmp_path, monkeypatch):
    monkeypatch.setattr(enable_plugins, "COMPACT_URL", "http://192.0.2.1:8000/v1")
    monkeypatch.setattr(enable_plugins, "COMPACT_MODEL", "orch-model")
    # start from a config WITHOUT aux.compression so the override gets filled
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"]})
    res = enable_plugins.enable(path)
    aux = yaml.safe_load(open(path))["auxiliary"]["compression"]
    assert aux["base_url"] == "http://192.0.2.1:8000/v1"
    assert aux["model"] == "orch-model"
    assert "aux.base_url" in res["compaction"]


def test_compaction_threshold_not_lowered(tmp_path, monkeypatch):
    monkeypatch.setattr(enable_plugins, "COMPACT_URL", "")
    cfg = _fully_wired_cfg()
    cfg["compression"]["threshold"] = 0.95   # higher than default -> keep
    path = _write(tmp_path / "config.yaml", cfg)
    enable_plugins.enable(path)
    assert yaml.safe_load(open(path))["compression"]["threshold"] == 0.95


def test_compaction_threshold_tokens_high_preserved(tmp_path, monkeypatch):
    """An operator's HIGH threshold_tokens (compact even more rarely) is
    preserved, not lowered back to the cap. The old guard only preserved
    values <= cap, so a deliberate high value got silently reverted to the
    default — reverting the operator's choice AND forcing more compaction."""
    monkeypatch.setattr(enable_plugins, "COMPACT_URL", "")
    cap, legacy = enable_plugins._compaction_cap()
    cfg = _fully_wired_cfg()
    cfg["compression"]["threshold_tokens"] = cap * 3  # well above cap
    path = _write(tmp_path / "config.yaml", cfg)
    enable_plugins.enable(path)
    assert yaml.safe_load(open(path))["compression"]["threshold_tokens"] == cap * 3


def test_compaction_threshold_tokens_legacy_low_still_raised(tmp_path, monkeypatch):
    """A known-stale LEGACY low cap is still raised to the cap — the fix only
    stops lowering deliberate HIGH values, it must not stop raising stale low
    ones (the original purpose of the guard)."""
    monkeypatch.setattr(enable_plugins, "COMPACT_URL", "")
    cap, legacy = enable_plugins._compaction_cap()
    stale = legacy[0]  # e.g. 100000
    cfg = _fully_wired_cfg()
    cfg["compression"]["threshold_tokens"] = stale
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    assert "threshold_tokens" in res["compaction"]
    assert yaml.safe_load(open(path))["compression"]["threshold_tokens"] == cap


def test_compact_models_url_preserves_v1_no_duplication():
    """The compaction probe must hit ONLY ONE /v1. Compacting URL already ends
    in /v1 (the default), so appending another /v1/models yielded
    ``.../v1/v1/models`` — the probe always targeted a wrong path and could
    never verify the model (spurious 404 warning even when served correctly)."""
    assert enable_plugins._compact_models_url("http://192.0.2.1:8000/v1") == \
        "http://192.0.2.1:8000/v1/models"
    assert enable_plugins._compact_models_url("http://192.0.2.1:8000/v1/") == \
        "http://192.0.2.1:8000/v1/models"
    assert enable_plugins._compact_models_url("http://192.0.2.1:8000") == \
        "http://192.0.2.1:8000/models"
    assert enable_plugins._compact_models_url("") == ""
    assert enable_plugins._compact_models_url("  ") == ""


# ── dashboard ────────────────────────────────────────────────────────────────

def test_dashboard_public_url_filled_on_fresh(tmp_path, monkeypatch):
    """A fresh config gets dashboard.public_url from the env default."""
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"]})
    res = enable_plugins.enable(path)
    assert "public_url" in res["dashboard"]
    cfg = yaml.safe_load(open(path))
    assert cfg["dashboard"]["public_url"] == enable_plugins.DASHBOARD_PUBLIC_URL


def test_dashboard_public_url_preserved_when_set(tmp_path, monkeypatch):
    """An operator-set public_url is NOT overwritten."""
    cfg = _fully_wired_cfg()
    cfg["dashboard"]["public_url"] = "http://custom-host:9999"
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    assert res["dashboard"] == []
    out = yaml.safe_load(open(path))
    assert out["dashboard"]["public_url"] == "http://custom-host:9999"


def test_dashboard_skipped_when_env_blank(tmp_path, monkeypatch):
    """When DASHBOARD_PUBLIC_URL is empty, bootstrap does not touch dashboard."""
    monkeypatch.setattr(enable_plugins, "DASHBOARD_PUBLIC_URL", "")
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"]})
    res = enable_plugins.enable(path)
    assert res["dashboard"] == []


# ── bitwarden ────────────────────────────────────────────────────────────────

def test_bitwarden_skipped_when_no_project_id(tmp_path):
    """Without HSCC_BITWARDEN_PROJECT_ID, bitwarden section is not created."""
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"]})
    res = enable_plugins.enable(path)
    assert res["bitwarden"] == []
    cfg = yaml.safe_load(open(path))
    assert "bitwarden" not in cfg


def test_bitwarden_enabled_when_project_id_set(tmp_path, monkeypatch):
    """HSCC_BITWARDEN_PROJECT_ID enables BSM with the given project."""
    monkeypatch.setattr(enable_plugins, "BITWARDEN_PROJECT_ID", "abc-123")
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"]})
    res = enable_plugins.enable(path)
    assert set(res["bitwarden"]) == {"enabled", "project_id"}
    cfg = yaml.safe_load(open(path))
    assert cfg["bitwarden"]["enabled"] is True
    assert cfg["bitwarden"]["project_id"] == "abc-123"


def test_bitwarden_server_url_optional(tmp_path, monkeypatch):
    """HSCC_BITWARDEN_SERVER_URL sets the server_url when provided."""
    monkeypatch.setattr(enable_plugins, "BITWARDEN_PROJECT_ID", "abc-123")
    monkeypatch.setattr(enable_plugins, "BITWARDEN_SERVER_URL",
                        "https://vault.bitwarden.eu")
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"]})
    res = enable_plugins.enable(path)
    assert "server_url" in res["bitwarden"]
    cfg = yaml.safe_load(open(path))
    assert cfg["bitwarden"]["server_url"] == "https://vault.bitwarden.eu"


def test_bitwarden_idempotent_when_already_configured(tmp_path, monkeypatch):
    """If bitwarden is already enabled with the same project, nothing changes."""
    monkeypatch.setattr(enable_plugins, "BITWARDEN_PROJECT_ID", "abc-123")
    cfg = {"bitwarden": {"enabled": True, "project_id": "abc-123"}}
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    assert res["bitwarden"] == []


def test_bitwarden_skipped_on_bad_shape(tmp_path, monkeypatch):
    """If bitwarden config is a non-dict, we don't clobber it."""
    monkeypatch.setattr(enable_plugins, "BITWARDEN_PROJECT_ID", "abc-123")
    path = _write(tmp_path / "config.yaml",
                  {"bitwarden": "weird-string"})
    res = enable_plugins.enable(path)
    assert res["bitwarden"] == []
    assert yaml.safe_load(open(path))["bitwarden"] == "weird-string"


# ── prompt caching ───────────────────────────────────────────────────────────

def test_prompt_caching_ttl_raised_from_default(tmp_path):
    """5m cache TTL is raised to 1hr for long-running autonomous tasks."""
    path = _write(tmp_path / "config.yaml",
                  {"prompt_caching": {"cache_ttl": "5m"}})
    res = enable_plugins.enable(path)
    assert "cache_ttl" in res["prompt_caching"]
    cfg = yaml.safe_load(open(path))
    assert cfg["prompt_caching"]["cache_ttl"] == "1hr"


def test_prompt_caching_absent_seeds_default(tmp_path):
    """When prompt_caching is absent, 1hr TTL is seeded."""
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"]})
    res = enable_plugins.enable(path)
    assert "cache_ttl" in res["prompt_caching"]
    cfg = yaml.safe_load(open(path))
    assert cfg["prompt_caching"]["cache_ttl"] == "1hr"


def test_prompt_caching_preserves_higher_ttl(tmp_path):
    """An operator-set 2hr TTL is not lowered to 1hr."""
    path = _write(tmp_path / "config.yaml",
                  {"prompt_caching": {"cache_ttl": "2hr"}})
    res = enable_plugins.enable(path)
    assert res["prompt_caching"] == []
    assert yaml.safe_load(open(path))["prompt_caching"]["cache_ttl"] == "2hr"


def test_prompt_caching_preserves_day_ttl(tmp_path):
    """A 1d TTL is not lowered."""
    path = _write(tmp_path / "config.yaml",
                  {"prompt_caching": {"cache_ttl": "1d"}})
    res = enable_plugins.enable(path)
    assert res["prompt_caching"] == []
    assert yaml.safe_load(open(path))["prompt_caching"]["cache_ttl"] == "1d"


def test_prompt_caching_skipped_on_bad_shape(tmp_path):
    """If prompt_caching is a non-dict, we don't clobber it."""
    path = _write(tmp_path / "config.yaml",
                  {"prompt_caching": "weird-string"})
    res = enable_plugins.enable(path)
    assert res["prompt_caching"] == []
    assert yaml.safe_load(open(path))["prompt_caching"] == "weird-string"


def test_parse_cache_ttl_seconds():
    """Verify the TTL parser handles all supported formats."""
    p = enable_plugins._parse_cache_ttl_seconds
    assert p("5m") == 300
    assert p("1hr") == 3600
    assert p("2h") == 7200
    assert p("1d") == 86400
    assert p("3600") == 3600
    assert p("") == 0
    assert p("bad") == 0
    assert p(None) == 0


# ── hooks ────────────────────────────────────────────────────────────────────

def test_hooks_filled_on_fresh(tmp_path):
    """A fresh config gets cluster-guard hooks wired."""
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"]})
    res = enable_plugins.enable(path)
    assert set(res["hooks"]) == {"pre_tool_call", "post_tool_call", "on_session_start"}
    cfg = yaml.safe_load(open(path))
    assert cfg["hooks"]["pre_tool_call"][0]["matcher"] == "hscc-cluster"
    assert "cluster-guard.py" in cfg["hooks"]["pre_tool_call"][0]["command"]


def test_hooks_preserves_operator_hooks(tmp_path):
    """Operator-added hooks are not overwritten."""
    path = _write(tmp_path / "config.yaml",
                  {"plugins": {"enabled": ["hscc-cluster"]}, "toolsets": ["kanban"]})
    enable_plugins.enable(path)
    # Re-run — should be noop since hooks are already present
    res = enable_plugins.enable(path)
    assert res["hooks"] == []


# ── hooks file (integration) ─────────────────────────────────────────────────

def test_hooks_file_installed(tmp_path, monkeypatch):
    """_ensure_hooks_file copies cluster-guard.py and sets permissions."""
    hooks_src = tmp_path / "hooks_src"
    hooks_src.mkdir()
    (hooks_src / "cluster-guard.py").write_text("# hook script\n")

    hooks_dst = tmp_path / "hooks_dst"
    monkeypatch.setattr(enable_plugins, "HOOKS_DIR", str(hooks_dst))
    monkeypatch.setattr(enable_plugins, "CLUSTER_GUARD_DST",
                        str(hooks_dst / "cluster-guard.py"))

    res = enable_plugins._ensure_hooks_file(str(hooks_src))
    assert res["installed"] is True
    assert (hooks_dst / "cluster-guard.py").is_file()


def test_hooks_file_missing_source(tmp_path, monkeypatch):
    """No crash when source cluster-guard.py doesn't exist."""
    hooks_src = tmp_path / "hooks_src"
    hooks_src.mkdir()  # dir exists but no cluster-guard.py

    hooks_dst = tmp_path / "hooks_dst"
    monkeypatch.setattr(enable_plugins, "HOOKS_DIR", str(hooks_dst))
    monkeypatch.setattr(enable_plugins, "CLUSTER_GUARD_DST",
                        str(hooks_dst / "cluster-guard.py"))

    res = enable_plugins._ensure_hooks_file(str(hooks_src))
    assert res["installed"] is False
    assert "not found" in res.get("reason", "")


# ── multiplex ────────────────────────────────────────────────────────────────

class TestEnsureMultiplex:
    """_ensure_multiplex enables gateway.multiplex_profiles idempotently."""

    def test_creates_both_keys_when_absent(self):
        cfg: dict = {}
        changed = enable_plugins._ensure_multiplex(cfg)
        assert sorted(changed) == sorted(["multiplex_profiles", "gateway.multiplex_profiles"])
        assert cfg["multiplex_profiles"] is True
        assert cfg["gateway"]["multiplex_profiles"] is True

    def test_does_not_clobber_operator_true(self):
        # Nested True, top-level absent → fills top-level only.
        cfg = {"gateway": {"multiplex_profiles": True}}
        changed = enable_plugins._ensure_multiplex(cfg)
        assert changed == ["multiplex_profiles"]
        assert cfg["multiplex_profiles"] is True
        assert cfg["gateway"]["multiplex_profiles"] is True

    def test_nested_false_bails_entirely(self):
        """If nested is False → no write at all (operator deliberate disable)."""
        cfg = {"gateway": {"multiplex_profiles": False}}
        changed = enable_plugins._ensure_multiplex(cfg)
        assert changed == []
        assert "multiplex_profiles" not in cfg
        assert cfg["gateway"]["multiplex_profiles"] is False

    def test_string_value_fills_top_level(self):
        """Nested string value (not False) → fills top-level when absent."""
        cfg = {"gateway": {"multiplex_profiles": "true"}}
        changed = enable_plugins._ensure_multiplex(cfg)
        assert changed == ["multiplex_profiles"]
        assert cfg["multiplex_profiles"] is True
        assert cfg["gateway"]["multiplex_profiles"] == "true"

    def test_gateway_non_dict_writes_top_level_only(self):
        cfg = {"gateway": "not-a-dict"}
        changed = enable_plugins._ensure_multiplex(cfg)
        assert changed == ["multiplex_profiles"]
        assert cfg["multiplex_profiles"] is True
        # Nested key must NOT be present since gateway isn't a dict
        assert "multiplex_profiles" not in cfg["gateway"]

    def test_top_level_false_bails_entirely(self):
        """Top-level False → no write at all (operator deliberate disable)."""
        cfg = {"multiplex_profiles": False}
        changed = enable_plugins._ensure_multiplex(cfg)
        assert changed == []
        assert "gateway" not in cfg

    def test_nested_false_preserves_top_level_absent(self):
        """Cross-form guard: nested false → no write at all."""
        cfg = {"gateway": {"multiplex_profiles": False}}
        changed = enable_plugins._ensure_multiplex(cfg)
        assert changed == []
        assert "multiplex_profiles" not in cfg

    def test_preserves_other_gateway_keys(self):
        cfg = {"gateway": {"some_other_key": "value"}}
        changed = enable_plugins._ensure_multiplex(cfg)
        assert changed == ["multiplex_profiles", "gateway.multiplex_profiles"]
        assert cfg["gateway"]["some_other_key"] == "value"
        assert cfg["multiplex_profiles"] is True
        assert cfg["gateway"]["multiplex_profiles"] is True

    def test_idempotent_second_call(self):
        cfg: dict = {}
        enable_plugins._ensure_multiplex(cfg)
        changed = enable_plugins._ensure_multiplex(cfg)
        assert changed == []
        assert cfg["multiplex_profiles"] is True
        assert cfg["gateway"]["multiplex_profiles"] is True

    def test_return_empty_list_when_already_set(self):
        # Both forms present → noop.
        cfg = {"multiplex_profiles": True, "gateway": {"multiplex_profiles": True}}
        assert enable_plugins._ensure_multiplex(cfg) == []


class TestEnableIntegratesMultiplex:
    """enable() return dict includes 'multiplex' key."""

    def test_enable_return_has_multiplex_key(self, tmp_path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text("model:\n  default: test\n")
        result = enable_plugins.enable(str(config_file))
        assert "multiplex" in result

    def test_enable_sets_multiplex_when_absent(self, tmp_path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text("{}\n")
        result = enable_plugins.enable(str(config_file))
        cfg = yaml.safe_load(open(config_file))
        assert result["multiplex"] == ["multiplex_profiles", "gateway.multiplex_profiles"]
        assert cfg["multiplex_profiles"] is True
        assert cfg["gateway"]["multiplex_profiles"] is True

    def test_enable_preserves_multiplex_when_set(self, tmp_path):
        config_file = tmp_path / "config.yaml"
        config_file.write_text("gateway:\n  multiplex_profiles: false\n")
        result = enable_plugins.enable(str(config_file))
        assert result["multiplex"] == []

    def test_enable_preserves_top_level_set(self, tmp_path):
        """Top-level set to true, nested absent → fills only nested."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text("multiplex_profiles: true\n")
        result = enable_plugins.enable(str(config_file))
        cfg = yaml.safe_load(open(config_file))
        assert "gateway.multiplex_profiles" in result["multiplex"]
        assert cfg["multiplex_profiles"] is True
        assert cfg["gateway"]["multiplex_profiles"] is True

    def test_cross_form_top_level_present_fills_nested(self, tmp_path):
        """Top-level set to true, nested absent → fills nested."""
        config_file = tmp_path / "config.yaml"
        config_file.write_text("multiplex_profiles: true\ngateway: {}\n")
        result = enable_plugins.enable(str(config_file))
        cfg = yaml.safe_load(open(config_file))
        assert "gateway.multiplex_profiles" in result["multiplex"]
        assert cfg["multiplex_profiles"] is True
        assert cfg["gateway"]["multiplex_profiles"] is True


# ── Fix 2: _ensure_bitwarden preserves explicit false ──────────────────────

def test_bitwarden_preserves_explicit_false(tmp_path, monkeypatch):
    """Fix 2: when operator explicitly set bitwarden.enabled: false,
    enable_plugins does NOT flip it to true even with BITWARDEN_PROJECT_ID set."""
    monkeypatch.setattr(enable_plugins, "BITWARDEN_PROJECT_ID", "abc-123")
    cfg = {"bitwarden": {"enabled": False}}
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    out = yaml.safe_load(open(path))
    # enabled stays false (operator deliberate disable)
    assert out["bitwarden"]["enabled"] is False
    # Only project_id changes (it was absent)
    assert "enabled" not in res["bitwarden"]


# ── Fix 3: _ensure_compaction preserves operator timeout above default ─────

def test_compaction_timeout_preserved_when_operator_sets_higher(tmp_path, monkeypatch):
    """Fix 3: when operator set aux.timeout=120 (> default 90), it is NOT lowered to 90."""
    monkeypatch.setattr(enable_plugins, "COMPACT_URL", "http://192.0.2.1:8000/v1")
    monkeypatch.setattr(enable_plugins, "COMPACT_MODEL", "orch-model")
    monkeypatch.setattr(enable_plugins, "COMPACT_KEY", "sk-test")
    cfg = {
        "plugins": {"enabled": ["hscc-cluster", "hscc-commands", "sparkrun-hermes"]},
        "toolsets": ["hermes-cli", "hscc-cluster", "sparkrun", "delegation"],
        "kanban": {"default_assignee": "worker", "max_in_progress": 30,
                   "max_in_progress_per_profile": 10,
                   "auto_review": {"review_roles": ["worker"], "reviewer": "reviewer"},
                   "failure_limit": 3},
        "delegation": {"base_url": "http://localhost:4000/v1",
                       "model": "Qwen/Qwen3.6-27B-FP8", "provider": "custom",
                       "api_key": "sk-sparkrun", "max_concurrent_children": 9},
        "compression": {"threshold": 0.8},
        "auxiliary": {"compression": {
            "base_url": "http://192.0.2.1:8000/v1",
            "model": "orch-model",
            "provider": "custom",
            "api_key": "sk-test",
            "timeout": 120,  # operator set higher than default 90
        }},
        "fallback_providers": [{"provider": "custom", "model": "Qwen/Qwen3.6-27B-FP8",
                                "base_url": "http://localhost:4000/v1", "api_key": "sk-sparkrun"}],
        "prompt_caching": {"cache_ttl": "1hr"},
        "dashboard": {"public_url": "http://192.0.2.245:3000"},
        "hooks": {},
        "multiplex_profiles": True,
        "gateway": {"multiplex_profiles": True},
    }
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    out = yaml.safe_load(open(path))
    # timeout should NOT be lowered from 120 to 90
    assert out["auxiliary"]["compression"]["timeout"] == 120
    assert "aux.timeout" not in res["compaction"]


def test_compaction_timeout_filled_when_absent(tmp_path, monkeypatch):
    """timeout absent → filled with COMPACT_TIMEOUT."""
    monkeypatch.setattr(enable_plugins, "COMPACT_URL", "http://192.0.2.1:8000/v1")
    monkeypatch.setattr(enable_plugins, "COMPACT_MODEL", "orch-model")
    monkeypatch.setattr(enable_plugins, "COMPACT_KEY", "sk-test")
    cfg = {"auxiliary": {"compression": {}}}
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    out = yaml.safe_load(open(path))
    assert out["auxiliary"]["compression"]["timeout"] == enable_plugins.COMPACT_TIMEOUT
    assert "aux.timeout" in res["compaction"]


def test_compaction_timeout_filled_when_non_int(tmp_path, monkeypatch):
    """timeout is a string → filled with COMPACT_TIMEOUT."""
    monkeypatch.setattr(enable_plugins, "COMPACT_URL", "http://192.0.2.1:8000/v1")
    monkeypatch.setattr(enable_plugins, "COMPACT_MODEL", "orch-model")
    monkeypatch.setattr(enable_plugins, "COMPACT_KEY", "sk-test")
    cfg = {"auxiliary": {"compression": {"timeout": "fast"}}}
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    out = yaml.safe_load(open(path))
    assert out["auxiliary"]["compression"]["timeout"] == enable_plugins.COMPACT_TIMEOUT


# ── Fix 4: _ensure_hooks/_ensure_kanban_routing/_ensure_fallback preserve wrong-shape values ──

def test_ensure_hooks_preserves_non_list_value(tmp_path, monkeypatch):
    """Fix 4: when hooks.pre_tool_call is a string (non-list), preserve it and don't crash."""
    cfg = {"hooks": {"pre_tool_call": "some-string"}}
    path = _write(tmp_path / "config.yaml", cfg)
    enable_plugins.enable(path)
    out = yaml.safe_load(open(path))
    # The string value is preserved, not replaced with []
    assert out["hooks"]["pre_tool_call"] == "some-string"


def test_ensure_kanban_routing_preserves_non_dict_auto_review(tmp_path):
    """Fix 4: when kanban.auto_review is a string (non-dict), preserve it."""
    cfg = _fully_wired_cfg()
    cfg["kanban"]["auto_review"] = "legacy-string"
    path = _write(tmp_path / "config.yaml", cfg)
    enable_plugins.enable(path)
    out = yaml.safe_load(open(path))
    assert out["kanban"]["auto_review"] == "legacy-string"


def test_ensure_fallback_preserves_non_list_value(tmp_path):
    """Fix 4: when fallback_providers is a string (non-list), preserve it."""
    cfg = {"fallback_providers": "some-string"}
    path = _write(tmp_path / "config.yaml", cfg)
    res = enable_plugins.enable(path)
    out = yaml.safe_load(open(path))
    assert out["fallback_providers"] == "some-string"


# ── NO-ANSI regression (RICH CLI hscc-bootstrap card) ──────────────────────
# The themed __main__ summary AND the [WARN] stderr lines must emit NO \x1b on
# a non-tty stream — the same render paths the script uses in production. Rich
# detects a non-terminal stdout/stderr and degrades to plain; a literal escape
# byte would trip this. (Standard "assert the constant, not a literal": we
# assert the absence of the escape byte itself.)

def test_main_summary_no_ansi():
    import contextlib
    import io
    import _theme

    parts = ["kanban: auto_review, failure_limit",
             "hooks: pre_tool_call, post_tool_call"]
    body = " | ".join(parts)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        _theme.make_console().print(_theme.panel("bootstrap", _theme.escape(body)))
    out = buf.getvalue()
    assert "kanban: auto_review" in out
    assert "\x1b" not in out, f"ANSI escape in piped output: {out!r}"


def test_warn_stderr_no_ansi():
    """Themed [WARN] lines (stderr) must emit no ANSI on a non-tty stderr."""
    import io
    import _theme

    buf = io.StringIO()
    _theme.make_console(file=buf).print(
        "[warn]" + _theme.escape(
            "[WARN] HSCC compaction probe failed: boom") + "[/warn]")
    out = buf.getvalue()
    assert "HSCC compaction probe failed: boom" in out
    assert "\x1b" not in out, f"ANSI escape in piped stderr: {out!r}"

# ── goal_judge auxiliary (t_proxy_outage_20261011) ──────────────────────────
#
# The whole point of these tests running against tmp_path trees: the sweep
# must derive its root from config_path, never ambient HERMES_HOME — a test
# (or a dispatched worker) must never be able to make it rewrite the LIVE
# profile tree. Every case here asserts only on its own tmp files.


def _profile_cfg(root, name, data):
    d = root / "profiles" / name
    d.mkdir(parents=True)
    (d / "config.yaml").write_text(yaml.safe_dump(data))
    return d / "config.yaml"


class TestEnsureGoalJudge:
    BASE = {"toolsets": ["hermes-cli"]}

    def test_missing_goal_judge_filled(self, tmp_path):
        path = _write(tmp_path / "config.yaml", dict(self.BASE))
        res = enable_plugins.enable(path)
        assert "aux.goal_judge.model" in res["goal_judge"]
        gj = yaml.safe_load(open(path))["auxiliary"]["goal_judge"]
        assert gj["provider"] == "custom"
        assert gj["model"] == enable_plugins.WORKER_MODEL
        assert gj["base_url"] == enable_plugins.WORKER_PROXY_URL
        assert gj["timeout"] == 600

    def test_existing_goal_judge_never_overwritten(self, tmp_path):
        mine = {"provider": "openrouter", "model": "some/judge",
                "base_url": "https://example.invalid/v1", "api_key": "k",
                "timeout": 5}
        path = _write(tmp_path / "config.yaml",
                      {**self.BASE, "auxiliary": {"goal_judge": dict(mine)}})
        res = enable_plugins.enable(path)
        assert res["goal_judge"] == []
        gj = yaml.safe_load(open(path))["auxiliary"]["goal_judge"]
        assert gj == mine, "operator's goal_judge was mutated"

    def test_goal_judge_without_model_is_treated_as_missing(self, tmp_path):
        path = _write(tmp_path / "config.yaml",
                      {**self.BASE, "auxiliary": {"goal_judge": {"timeout": 600}}})
        res = enable_plugins.enable(path)
        assert "aux.goal_judge.model" in res["goal_judge"]
        gj = yaml.safe_load(open(path))["auxiliary"]["goal_judge"]
        assert gj["model"] == enable_plugins.WORKER_MODEL
        assert gj["timeout"] == 600          # existing non-empty field survives

    def test_existing_model_means_totally_untouched(self, tmp_path):
        """A goal_judge that names a model is OPERATOR territory: even empty
        sibling fields (api_key!) are NOT filled — half-patching someone's
        judge config with fleet defaults is the overwrite we must never do."""
        path = _write(tmp_path / "config.yaml", {**self.BASE, "auxiliary": {
            "goal_judge": {"provider": "custom", "model": "worker-model",
                           "base_url": "http://192.0.2.9:4000/v1",
                           "api_key": "", "timeout": 30}}})
        res = enable_plugins.enable(path)
        assert res["goal_judge"] == []
        gj = yaml.safe_load(open(path))["auxiliary"]["goal_judge"]
        assert gj["model"] == "worker-model"
        assert gj["base_url"] == "http://192.0.2.9:4000/v1"   # operator endpoint kept
        assert gj["timeout"] == 30                            # operator timeout kept
        assert gj["api_key"] == ""                            # even empty: untouched

    def test_idempotent_second_enable(self, tmp_path):
        path = _write(tmp_path / "config.yaml", dict(self.BASE))
        enable_plugins.enable(path)
        res2 = enable_plugins.enable(path)
        assert res2["goal_judge"] == []


class TestGoalJudgeSweep:
    """ensure_goal_judge_everywhere: root + every profile, tmp trees only."""

    def _root(self, tmp_path):
        r = tmp_path / "hermes"
        (r / "profiles").mkdir(parents=True)
        return r

    def test_root_and_profiles_all_wired(self, tmp_path):
        root = self._root(tmp_path)
        (root / "config.yaml").write_text(yaml.safe_dump({"toolsets": []}))
        p1 = _profile_cfg(root, "backend-engineer", {"model": {"default": "x"}})
        p2 = _profile_cfg(root, "hscc-orch", {"model": {"default": "y"}})
        out = enable_plugins.ensure_goal_judge_everywhere(home=str(root))
        assert set(out) == {str(root / "config.yaml"), str(p1), str(p2)}
        for p in (root / "config.yaml", p1, p2):
            gj = yaml.safe_load(p.read_text())["auxiliary"]["goal_judge"]
            assert gj["model"] == enable_plugins.WORKER_MODEL
            assert gj["timeout"] == 600
        # model defaults preserved (nothing else touched)
        assert yaml.safe_load(p1.read_text())["model"]["default"] == "x"

    def test_existing_profile_goal_judge_untouched(self, tmp_path):
        root = self._root(tmp_path)
        mine = {"provider": "openrouter", "model": "ecofire/judge"}
        p = _profile_cfg(root, "ecofire-bc-orch", {"auxiliary": {"goal_judge": mine}})
        out = enable_plugins.ensure_goal_judge_everywhere(home=str(root))
        assert str(p) not in out
        assert yaml.safe_load(p.read_text())["auxiliary"]["goal_judge"] == mine
        assert not list(root.glob("profiles/ecofire-bc-orch/*.bak-*")), \
            "no-change file must not be backed up/rewritten at all"

    def test_missing_profile_config_not_created(self, tmp_path):
        root = self._root(tmp_path)
        (root / "profiles" / "bare").mkdir()   # profile dir WITHOUT config.yaml
        (root / "config.yaml").write_text(yaml.safe_dump({"toolsets": []}))
        out = enable_plugins.ensure_goal_judge_everywhere(home=str(root))
        assert not (root / "profiles" / "bare" / "config.yaml").exists()
        assert set(out) == {str(root / "config.yaml")}

    def test_profile_scoped_home_resolves_to_root(self, tmp_path):
        """Hermes runs profiles with HERMES_HOME=<root>/profiles/<name>; the
        profiles-grandparent rule must still sweep the whole tree."""
        root = self._root(tmp_path)
        prof = root / "profiles" / "hscc-orch"
        prof_cfg = _profile_cfg(root, "hscc-orch", {})
        _profile_cfg(root, "worker", {})
        out = enable_plugins.ensure_goal_judge_everywhere(home=str(prof))
        assert str(prof_cfg) in out and str(root / "profiles" / "worker" / "config.yaml") in out

    def test_sweep_root_comes_from_config_path_not_env(self, tmp_path, monkeypatch):
        """THE safety property: ambient HERMES_HOME must NOT be able to steer
        the sweep — config_path owns the root (t_267f9d88 class)."""
        live = tmp_path / "live-hermes"
        (live / "profiles" / "worker").mkdir(parents=True)
        live_cfg = live / "profiles" / "worker" / "config.yaml"
        live_cfg.write_text(yaml.safe_dump({"model": {"default": "untouched"}}))
        monkeypatch.setenv("HERMES_HOME", str(live))

        tmp_root = tmp_path / "test-hermes"
        tmp_root.mkdir()
        cfg = tmp_root / "config.yaml"
        cfg.write_text(yaml.safe_dump({"toolsets": []}))
        enable_plugins.enable(str(cfg))

        gj = yaml.safe_load(live_cfg.read_text())
        assert "auxiliary" not in gj, "sweep leaked to the live tree via ambient HERMES_HOME"
        assert gj["model"]["default"] == "untouched"


# ── __main__ ROOT resolution (t_290747e6) ───────────────────────────────────
# bootstrap.sh's only call is the installer entry, whose intent is the ROOT
# config.yaml. Hermes exports HERMES_HOME=<root>/profiles/<name> under its
# normal profile mode, so the entry must walk the home up to the root — while
# an explicit --home keeps wiring exactly the home the operator named.

def _minimal_cfg():
    return {"model": {"default": "X"}}


def test_main_resolves_profile_hermes_home_to_root(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    profile = root / "profiles" / "backend-engineer"
    profile.mkdir(parents=True)
    root_cfg = root / "config.yaml"
    root_cfg.write_text(yaml.safe_dump(_minimal_cfg()))

    monkeypatch.setenv("HERMES_HOME", str(profile))
    assert enable_plugins.main([]) == 0

    cfg = yaml.safe_load(root_cfg.read_text())
    assert "hscc-cluster" in cfg["plugins"]["enabled"]
    assert not (profile / "config.yaml").exists(), \
        "installer wrote the caller's profile, not the root"


def test_main_home_flag_honors_explicit_target(tmp_path, monkeypatch):
    root = tmp_path / "hermes"
    profile = root / "profiles" / "backend-engineer"
    profile.mkdir(parents=True)
    root_cfg = root / "config.yaml"
    root_cfg.write_text(yaml.safe_dump(_minimal_cfg()))
    explicit = tmp_path / "explicit"
    explicit.mkdir()
    explicit_cfg = explicit / "config.yaml"
    explicit_cfg.write_text(yaml.safe_dump(_minimal_cfg()))

    monkeypatch.setenv("HERMES_HOME", str(profile))
    assert enable_plugins.main(["--home", str(explicit)]) == 0

    assert "hscc-cluster" in yaml.safe_load(explicit_cfg.read_text())["plugins"]["enabled"]
    assert "plugins" not in yaml.safe_load(root_cfg.read_text())
