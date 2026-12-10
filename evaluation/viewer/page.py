"""Compose the existing renderers with an offline report-selection controller."""

from html.parser import HTMLParser

from .comparison import comparison_page
from .live import viewer_page


class _Component(HTMLParser):
    """Extract only trusted, repository-owned template CSS and JS, not report HTML."""

    def __init__(self, page: str) -> None:
        super().__init__()
        self.parts: dict[str, list[str]] = {"style": [], "script": []}
        self.current: str | None = None
        self.feed(page)
        if not all(self.parts.values()):
            raise ValueError("viewer template must provide style and script")

    def handle_starttag(self, tag, attrs):
        if tag in self.parts:
            self.current = tag

    def handle_endtag(self, tag):
        if tag == self.current:
            self.current = None

    def handle_data(self, data):
        if self.current:
            self.parts[self.current].append(data)

    def content(self, tag: str) -> str:
        return "\n".join(self.parts[tag])


def unified_page() -> str:
    """Reuse both renderers in closures; offline components never open SSE."""
    single = _Component(viewer_page(connect=False))
    compare = _Component(comparison_page(connect=False))
    return (
        _HEAD.replace("__STYLES__", single.content("style") + compare.content("style"))
        + "const singleUI=(()=>{\n"
        + single.content("script")
        + """
return {renderSummary,apply(snapshot){
 const previousSeen=[...seen],previousRoutes=routeOrder,previousMeta=summaryMeta;
 try {
 seen.clear();document.getElementById('records').replaceChildren();
 document.getElementById('summary').replaceChildren();
 document.getElementById('reports').replaceChildren();
 document.getElementById('progress').textContent='共 0 条 query';
 applySnapshot(snapshot);
 }catch(error){
   seen.clear();previousSeen.forEach(key=>seen.add(key));routeOrder=previousRoutes;
   summaryMeta=previousMeta;throw error;
 }
}};})();
const compareUI=(()=>{
"""
        + compare.content("script")
        + "return {renderSnapshot};})();\n"
        + _CONTROLLER
        + "</script></body></html>"
    )


_HEAD = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Evaluation Viewer</title><style>__STYLES__
body{max-width:1600px;margin:0 auto;padding:24px}
header{position:static;display:flex;justify-content:space-between;gap:20px}
#controls{padding:16px;background:#fff;border:1px solid #ddd;border-radius:10px}
#picker{margin:12px 0}#choices{max-height:360px;overflow:auto}
#choices label{display:block;padding:8px;border-bottom:1px solid #eee;cursor:pointer}
#choices small{display:block;margin-left:24px;color:#667}
#search{width:100%;box-sizing:border-box;padding:8px;margin:12px 0}
button{padding:8px 16px;margin-right:8px;cursor:pointer}button:disabled{opacity:.5;cursor:default}
#notice{color:#a43b11;white-space:pre-wrap}#loaded{overflow-wrap:anywhere}
#reports:empty,#summary:empty{display:none}
#summary:not(:empty){display:block}
</style></head><body><header><div><h1>Evaluation Viewer</h1>
<p id="progress">选择报告后点击加载</p></div><div id="connection">离线报告 · 只读</div></header>
<main><section id="controls"><label><input id="compare" type="checkbox">
对比模式（选择多个结果文件）</label>
<details id="picker"><summary id="selection">选择评估结果</summary>
<input id="search" type="search" placeholder="搜索文件名 / 来源 / route">
<div id="choices"></div></details>
<button id="load" disabled>加载所选结果</button><button id="refresh">刷新目录</button>
<p id="notice" role="status"></p><p id="loaded">尚未加载报告</p></section>
<section id="reports"></section><section id="summary"></section><section id="records"></section>
</main><script>
"""

_CONTROLLER = r"""
const unifiedApp=(()=>{
 const node=id=>document.getElementById(id);
 const text=(tag,value)=>{const n=document.createElement(tag);n.textContent=value;return n;};
 let catalog=[],selected=[],mode='single',generation=0,refreshGeneration=0;
 function update(){
   node('compare').checked=mode==='compare';
   node('selection').textContent='已选 '+selected.length+' 个报告 · '+
     (mode==='compare'?'对比':'单结果');
   node('load').disabled=mode==='single'?selected.length!==1:selected.length<2;
   const choices=node('choices');choices.replaceChildren();
   const filter=node('search').value.toLowerCase();
   const groups=new Map();
   catalog.forEach(report=>{
     const searchable=[report.source,report.path,...(report.routes||[])].join(' ').toLowerCase();
     if(!searchable.includes(filter))return;
     if(!groups.has(report.source)){
       const group=document.createElement('section');group.append(text('h4',report.source));
       groups.set(report.source,group);choices.append(group);
     }
     const label=document.createElement('label'),input=document.createElement('input');
     input.type=mode==='single'?'radio':'checkbox';input.name='report';input.checked=selected.includes(report.id);
     input.addEventListener('change',()=>choose(report.id,input.checked));
     label.append(input,text('span',' '+report.path),text('small',
       (report.modified_at||'时间未记录')+' · '+String(report.query_count??'—')+' queries · '+
       (report.routes||[]).join(', ')));
     groups.get(report.source).append(label);
   });
   if(!groups.size)choices.append(text('p','没有匹配的有效报告，可刷新目录重试。'));
 }
 function setCatalog(value){
   catalog=Array.isArray(value.reports)?value.reports:[];
   const available=new Set(catalog.map(r=>r.id));
   selected=selected.filter(id=>available.has(id));generation++;update();
 }
 function choose(id,on){
   if(!catalog.some(r=>r.id===id))return;
   selected=mode==='single'?(on?[id]:[]):
     on?[...new Set([...selected,id])]:selected.filter(v=>v!==id);
   generation++;update();
 }
 function setMode(value){
   mode=value==='compare'?'compare':'single';
   if(mode==='single')selected=selected.slice(0,1);
   generation++;update();
 }
 async function responseJSON(response){
   const value=await response.json();
   if(!response.ok)throw Error(value.error||'加载失败');return value;
 }
 async function refresh(){
   const request=++refreshGeneration;node('notice').textContent='正在扫描报告目录…';
   try{
     const value=await responseJSON(await fetch('/api/reports',{cache:'no-store'}));
     if(request!==refreshGeneration)return;
     setCatalog(value);node('notice').textContent='找到 '+catalog.length+' 个有效报告';
   }catch(error){if(request===refreshGeneration)node('notice').textContent=String(error.message||error);}
 }
 async function load(){
   if(node('load').disabled)return;
   const request=++generation;node('notice').textContent='正在加载…';
   try{
     const value=await responseJSON(await fetch('/api/load',{method:'POST',
       headers:{'Content-Type':'application/json'},body:JSON.stringify({ids:selected,mode})}));
     // Selection/mode changes invalidate pending requests, including successful older responses.
     if(request!==generation)return;
     // Rendering legacy/malformed nested data can fail after a partial DOM write.
     // Retain the old nodes and styles until every renderer has succeeded.
     const previous=['records','summary','reports'].map(id=>({id,
       children:[...node(id).childNodes],display:node(id).style.display}));
     const progress=node('progress').textContent;
     try {
     if(value.mode==='compare'){
       document.getElementById('summary').replaceChildren();
       compareUI.renderSnapshot(value.snapshot);
       (value.snapshot.meta.reports||[]).forEach(report=>{
         if(!report.summary)return;
         const fold=document.createElement('details'),target=document.createElement('div');
         fold.append(text('summary',report.name+' · 原报告汇总 / Trace coverage'),target);
         singleUI.renderSummary(report.summary,target,report.meta||{});node('summary').append(fold);
       });
     }else singleUI.apply(value.snapshot);
     }catch(error){
       previous.forEach(old=>{
         node(old.id).replaceChildren(...old.children);node(old.id).style.display=old.display;
       });node('progress').textContent=progress;throw error;
     }
     node('loaded').textContent='当前展示：'+
       value.selected.map(r=>r.source+' / '+r.path).join('；');
     node('notice').textContent=value.selected.some(r=>r.changed)?'部分报告自扫描后有更新，已加载最新完整版本。':'';
   }catch(error){if(request===generation)node('notice').textContent=String(error.message||error);}
 }
 node('compare').addEventListener('change',()=>setMode(node('compare').checked?'compare':'single'));
 node('search').addEventListener('input',update);
 node('load').addEventListener('click',load);node('refresh').addEventListener('click',refresh);
 update();const ready=refresh();
 return {ready,setCatalog,choose,setMode,load,refresh};
})();
"""
