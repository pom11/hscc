"""The monitor node views name a declared GPU low-power wedge (t_b3264d8c).

Same synthetic traces as the detector file — ``node-a``/``node-b``,
incident-shaped numbers only, no real hostnames or addresses (public-repo
rule). Both states render through the REAL view code:

* healthy (``wedge=None`` — the pre-existing wiring — or an empty stamp):
  the view is byte-for-byte what it rendered before this condition existed;
* wedged: the wedged host's row carries the condition name, and the view
  names it UNDER the host table with the measured clock/W and the verbatim
  fix — the same wording every surface quotes, no new view anywhere.
"""
import io

from rich.console import Console

from hscc_daemon import cli_theme
from hscc_daemon import cluster_live as cl

FRAME = {"hosts": [
    {"host": "node-a", "sample": {"sparkrun_jobs": 1, "cpu_usage_pct": 5.0,
                                  "mem_used_pct": 20.0, "swap_used_mb": 0,
                                  "swap_total_mb": 0, "gpu_util_pct": 97,
                                  "cpu_temp_c": 40.0, "gpu_temp_c": 45,
                                  "gpu_power_w": 12.0}},
    {"host": "node-b", "sample": {"sparkrun_jobs": 0, "cpu_usage_pct": 3.0,
                                  "mem_used_pct": 15.0, "swap_used_mb": 0,
                                  "swap_total_mb": 0, "gpu_util_pct": 2,
                                  "cpu_temp_c": 38.0, "gpu_temp_c": 30,
                                  "gpu_power_w": 8.0}},
]}

WEDGE_STAMP = {
    "ok": False, "status": "wedge", "wedged": ["node-a"],
    "measured": {"node-a": {"clock_mhz": 513.0, "power_w": 12.0,
                            "util_pct": 95.0, "window_min": 45}},
}


def _render(renderable):
    buf = io.StringIO()
    Console(file=buf, width=200, color_system=None,
            theme=cli_theme.theme_for("dark")).print(renderable)
    return " ".join(buf.getvalue().split())


def _flat(renderable):
    return _render(renderable)


def test_host_table_without_wedge_is_the_old_view_byte_identical():
    old = _render(cl.host_table(FRAME))
    assert "gpu-low-power-wedge" not in old
    # An empty stamp and the pre-existing None wiring render the SAME bytes.
    assert _render(cl.host_table(FRAME, wedge=set())) == old


def test_wedged_row_carries_the_condition_name():
    out = _render(cl.host_table(FRAME, wedge={"node-a"}))
    assert "node-a gpu-low-power-wedge" in out
    # Only the wedged row is named: one marker for two rows.
    assert out.count("gpu-low-power-wedge") == 1


def test_render_wedged_names_the_node_measured_with_the_fix():
    out = _flat(cl.render(FRAME, [], 2, snapshot=True, width=200,
                          wedge=WEDGE_STAMP))
    low = out.lower()
    assert "gpu-low-power-wedge" in out
    assert "513" in out and "12" in out                  # measured clock + W
    assert "shut down, pull the power for a minute" in low
    assert "a reboot is not enough, per community reports" in low


def test_render_healthy_renders_byte_identically_to_before():
    old = _render(cl.render(FRAME, [], 2, snapshot=True, width=200))
    assert _render(cl.render(FRAME, [], 2, snapshot=True, width=200,
                             wedge={})) == old
    assert "gpu-low-power-wedge" not in old


def test_wedge_for_a_host_not_in_the_frame_still_names_the_episode():
    # A wedged node whose minute has not streamed in yet: the DECLARED
    # condition is evidence on its own — it is named, never dropped
    # because the current frame lacks the row.
    out = _flat(cl.render({"hosts": []}, [], 2, snapshot=True, width=200,
                          wedge=WEDGE_STAMP))
    assert "gpu-low-power-wedge: node-a" in out
