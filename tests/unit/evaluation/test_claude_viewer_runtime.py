"""Exercise runtime rendering in both real page scripts without an HTTP listener."""

import json
import shutil
import subprocess

import pytest


@pytest.mark.parametrize("compare", [False, True])
def test_runtime_tokens_and_unknown_time_render_as_text(compare):
    from evaluation.viewer.comparison import comparison_page
    from evaluation.viewer.live import viewer_page

    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is needed for page rendering")
    page = comparison_page() if compare else viewer_page()
    script = page.split("<script>", 1)[1].split("</script>", 1)[0]
    harness = """
const vm = require('node:vm'), fs = require('node:fs');
class Node {constructor(tag){this.tag=tag;this.children=[];this.style={};this.textContent='';}
append(...nodes){this.children.push(...nodes)} replaceChildren(...nodes){this.children=nodes}}
const roots={}; global.document={createElement:tag=>new Node(tag),
getElementById:id=>roots[id] ||= new Node(id)};
global.EventSource=class{addEventListener(){} close(){}};
vm.runInThisContext(fs.readFileSync(0,'utf8'));
const result={hits:[],runtime:{usage:{input_tokens:12345,output_tokens:67},duration_api_ms:null,
model_requested:'<unsafe-provider>',search_elapsed_ms:1200}};
const rendered=COMPARE ? details({name:'Claude',result,evaluation:{},status:'completed'})
 : renderRoute({},'claude-search',result);
console.log(JSON.stringify(rendered));
""".replace("COMPARE", str(compare).lower())
    result = subprocess.run(
        [node, "-e", harness], input=script, text=True, capture_output=True, check=True
    )
    rendered = json.loads(result.stdout)
    text = json.dumps(rendered, ensure_ascii=False)
    assert "Agent runtime" in text
    assert "12345" in text
    assert "duration_api_ms" in text and "null" in text
    assert "<unsafe-provider>" in text
