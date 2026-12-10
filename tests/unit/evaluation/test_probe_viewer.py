"""Execute optional probe rendering, including failed probes without a body."""

import json

from evaluation.viewer.understanding import understanding_script
from tests.unit.evaluation.test_unified_viewer_page import run_js


def test_understanding_viewer_renders_probe_status_error_and_legacy_records():
    data = run_js(
        understanding_script(),
        """
const root=document.createElement('section');
appendUnderstanding(root,{status:'completed',result:{units:[]}});
appendUnderstanding(root,{status:'completed',probe_status:'failed',probe_elapsed:.012,
  probe_error:'<script>error</script>',probe:null});
appendUnderstanding(root,{status:'completed',probe_status:'completed',probe_elapsed:.02,
  probe_truncated:true,probe:{zero_hits:true}});
console.log(JSON.stringify(root));
""",
    )
    rendered = json.dumps(data)
    assert "Grounded Probe" in rendered and "failed" in rendered and "0.012s" in rendered
    assert "truncated" in rendered and "zero_hits" in rendered
    assert "<script>error</script>" in rendered
    assert "innerHTML" not in rendered  # untrusted text remains text nodes
