"""Shared telemetry component for live, single-report and comparison renderers."""


def runtime_script() -> str:
    """Return JS that reads recorded values only (never sums tokens or prices)."""
    return r"""
function runtimeValue(runtime,key){
 const value=runtime && typeof runtime==='object'?runtime:{};
 const usage=value.usage && typeof value.usage==='object'?value.usage:{};
 const alias={input_tokens:'inputTokens',output_tokens:'outputTokens',total_tokens:'totalTokens'};
 const found=key in alias?(usage[key]??usage[alias[key]]):value[key];
 return typeof found==='number' && Number.isFinite(found)?found:null;
}
function runtimeTable(rows){
 const wrap=document.createElement('div');wrap.style.overflowX='auto';
 const hasRuntime=row=>row.result && row.result.runtime && Object.keys(row.result.runtime).length;
 if(!rows.some(hasRuntime))return wrap;
 const title=document.createElement('h4');
 title.textContent='Agent runtime · 已记录运行成本（非搜索质量分数）';
 wrap.append(title);
 const table=document.createElement('table');table.style.width='100%';
 const head=document.createElement('tr');
 const columns=[['Input Tokens','input_tokens'],['Output Tokens','output_tokens'],
  ['Total Tokens（仅报告值）','total_tokens'],['API ms','duration_api_ms'],
  ['运行 ms','duration_ms'],['检索 ms','search_elapsed_ms'],['准备 ms','prepare_elapsed_ms'],
  ['轮次','num_turns'],['CLI费用估计 USD（报告值）','cli_cost_usd_estimate']];
 ['Baseline / route','模型',...columns.map(c=>c[0])].forEach(label=>{
   const th=document.createElement('th');th.textContent=label;head.append(th);
 });table.append(head);
 rows.forEach(row=>{
   const runtime=(row.result||{}).runtime||{};const tr=document.createElement('tr');
   const values=[row.name||'',runtime.model_requested||'—',...columns.map(c=>{
     const value=runtimeValue(runtime,c[1]);return value===null?'—':String(value);
   })];
   values.forEach(value=>{const td=document.createElement('td');td.textContent=String(value);
     td.style.padding='6px';tr.append(td);});table.append(tr);
 });wrap.append(table);return wrap;
}
function runtimeDetails(parent,result){
 if(!result.runtime || !Object.keys(result.runtime).length)return;
 const details=document.createElement('details'),summary=document.createElement('summary');
 summary.textContent='Agent runtime · 原始 tokens / time / tools';details.append(summary);
 const raw=document.createElement('pre');raw.textContent=JSON.stringify(result.runtime,null,2);
 details.append(raw);parent.append(details);
}
function appendRuntime(parent,result,name){
 parent.append(runtimeTable([{name,result}]));runtimeDetails(parent,result);
}
"""
