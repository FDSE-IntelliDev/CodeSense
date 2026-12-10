"""Shared telemetry component for live, single-report and comparison renderers."""

from codesense.llm.usage import (
    DEFAULT_CACHE_READ_WEIGHT,
    DEFAULT_CACHE_WRITE_WEIGHT,
    TOKEN_USAGE_SCHEMA,
)

from .pareto import pareto_script


def runtime_script() -> str:
    """Share provider normalization and display-only weights with all pages."""
    return (
        _SCRIPT.replace("__WRITE_WEIGHT__", str(DEFAULT_CACHE_WRITE_WEIGHT))
        .replace("__READ_WEIGHT__", str(DEFAULT_CACHE_READ_WEIGHT))
        .replace("__USAGE_SCHEMA__", TOKEN_USAGE_SCHEMA)
        + pareto_script()
    )


_SCRIPT = r"""
const TOKEN_CACHE_WRITE_WEIGHT=__WRITE_WEIGHT__,TOKEN_CACHE_READ_WEIGHT=__READ_WEIGHT__;
const TOKEN_USAGE_SCHEMA='__USAGE_SCHEMA__';
function tokenObject(value){
 return value && typeof value==='object' && !Array.isArray(value)?value:{};}
function tokenNumber(value){
 return typeof value==='number' && Number.isFinite(value) && value>=0?value:null;}
function tokenText(tag,text){const node=document.createElement(tag);
 if(text!==undefined)node.textContent=String(text);return node;}
function tokenFormat(value,digits=0){return tokenNumber(value)===null?'—':
 value.toLocaleString('en-US',{maximumFractionDigits:digits});}
function resolveTokenUsage(runtime){
 const value=tokenObject(runtime),normalized=tokenObject(value.token_usage);
 if(normalized.schema_version===TOKEN_USAGE_SCHEMA)return normalized;
 if(!value.usage || typeof value.usage!=='object' || Array.isArray(value.usage))return null;
 const raw=value.usage,own=(o,k,fallback)=>k in o?o[k]:fallback;
 const openai=['prompt_tokens','completion_tokens','prompt_tokens_details','input_tokens_details']
   .some(key=>key in raw);
 let u,w,r,o;
 if(openai){
   const p=tokenNumber(own(raw,'prompt_tokens',raw.input_tokens));
   o=tokenNumber(own(raw,'completion_tokens',raw.output_tokens));
   const d=tokenObject(own(raw,'prompt_tokens_details',raw.input_tokens_details));
   r=tokenNumber(own(d,'cached_tokens',0));w=tokenNumber(own(d,'cache_creation_input_tokens',0));
   if([p,o,r,w].every(v=>v!==null)){r=Math.min(r,p);w=Math.min(w,p-r);u=p-r-w;}
 }else{
   u=tokenNumber(raw.input_tokens);o=tokenNumber(raw.output_tokens);
   w=tokenNumber(own(raw,'cache_creation_input_tokens',0));r=tokenNumber(own(raw,'cache_read_input_tokens',0));
 }
 const available=[u,w,r,o].every(v=>tokenNumber(v)!==null);
 const reasoning=openai?tokenNumber(tokenObject(raw.completion_tokens_details).reasoning_tokens):
   (tokenNumber(raw.thinking_tokens)||null);
 return {schema_version:TOKEN_USAGE_SCHEMA,protocol:openai?'openai_chat':'anthropic_messages',
   usage_available:available,llm_calls:tokenNumber(value.num_turns),
   uncached_input_tokens:available?u:null,cache_creation_input_tokens:available?w:null,
   cache_read_input_tokens:available?r:null,output_tokens:available?o:null,
   unique_input_tokens:available?u+w:null,total_tokens:available?u+w+r+o:null,
   reasoning_tokens:reasoning};
}
function effectiveTokens(tu){
 if(!tu || tu.usage_available!==true)return null;
 const values=['uncached_input_tokens','cache_creation_input_tokens',
   'cache_read_input_tokens','output_tokens']
   .map(key=>tokenNumber(tu[key]));
 if(values.some(v=>v===null))return null;
 return values[0]+TOKEN_CACHE_WRITE_WEIGHT*values[1]+TOKEN_CACHE_READ_WEIGHT*values[2]+values[3];
}
function summaryTokenUsage(values){
 const summary=tokenObject(tokenObject(values).token_usage);
 if(summary.schema_version!==TOKEN_USAGE_SCHEMA)return null;
 const completed=tokenObject(summary.completed),tu={schema_version:TOKEN_USAGE_SCHEMA,
   usage_available:summary.queries_with_usage>0};
 ['uncached_input_tokens','cache_creation_input_tokens','cache_read_input_tokens',
  'unique_input_tokens','output_tokens','total_tokens','reasoning_tokens','llm_calls']
   .forEach(key=>tu[key]=tokenNumber(tokenObject(completed[key]).mean));
 tu.coverage=summary;return tu;
}
function renderTokenDisclosure(tu,{perQueryLabel=''}={}){
 if(!tu)return tokenText('span','—');
 const details=tokenText('details');details.className='token-disclosure';
 const effective=effectiveTokens(tu);
 details.append(tokenText('summary',effective===null?'—':tokenFormat(effective)+perQueryLabel));
 const body=tokenText('div');body.style.whiteSpace='normal';body.style.minWidth='280px';
 body.append(tokenText('div','折算 = uncached + '+TOKEN_CACHE_WRITE_WEIGHT+
   '×cache_write + '+TOKEN_CACHE_READ_WEIGHT+'×cache_read + output（非货币费用）'));
 body.append(tokenText('div','Input (唯一新输入): '+tokenFormat(tu.unique_input_tokens)+
   ' (uncached: '+tokenFormat(tu.uncached_input_tokens)+' + cache_write: '+
   tokenFormat(tu.cache_creation_input_tokens)+' ×'+TOKEN_CACHE_WRITE_WEIGHT+')'));
 body.append(tokenText('div','Cached (缓存读): '+tokenFormat(tu.cache_read_input_tokens)+
   ' (×'+TOKEN_CACHE_READ_WEIGHT+')'));
 body.append(tokenText('div','Output (输出): '+tokenFormat(tu.output_tokens)+
   (tokenNumber(tu.reasoning_tokens)!==null?' (含思考: '+tokenFormat(tu.reasoning_tokens)+')':'')));
 body.append(tokenText('div','原始累计: '+tokenFormat(tu.total_tokens)+
   ' tokens · LLM 轮次: '+tokenFormat(tu.llm_calls,2)));
 if(Array.isArray(tu.stages))tu.stages.forEach(stage=>{
   body.append(tokenText('div',String(stage.stage||'stage')+' ('+
     tokenFormat(stage.calls??stage.llm_calls)+'): '+tokenFormat(stage.total_tokens)+' tokens'));
 });
 if(tu.coverage){
   const s=tu.coverage,total=tokenObject(s.all_executed_sum);
   body.append(tokenText('div','用量上报: '+String(s.queries_with_usage??'—')+'/'+
     String(s.completed_queries??'—')+' 有效题；缺失上报不按零计入均值'));
   if(tokenNumber(s.queries_with_call_count)!==null)body.append(tokenText('div',
     '轮次上报: '+s.queries_with_call_count+'/'+String(s.completed_queries??'—')+' 有效题'));
   body.append(tokenText('div','全部执行已上报累计: '+tokenFormat(total.total_tokens)+
     ' tokens · 已知 LLM 轮次: '+tokenFormat(total.llm_calls)));
 }
 details.append(body);return details;
}
function tokenUsageCell(tu,options){
 const td=tokenText('td');
 if(tu)td.append(renderTokenDisclosure(tu,options));else td.textContent='—';
 return td;
}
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
 const labels=['Baseline / route','模型','折算 Token（可展开）','LLM 轮次',...columns.map(c=>c[0])];
 labels.forEach(label=>{
   const th=document.createElement('th');th.textContent=label;head.append(th);
 });table.append(head);
 rows.forEach(row=>{
   const runtime=(row.result||{}).runtime||{};const tr=document.createElement('tr');
   const tu=resolveTokenUsage(runtime);
   tr.append(tokenText('td',row.name||''),tokenText('td',runtime.model_requested||'—'),
     tokenUsageCell(tu),tokenText('td',tokenFormat(tu?.llm_calls??runtime.num_turns,2)));
   const values=columns.map(c=>{
     const value=runtimeValue(runtime,c[1]);return value===null?'—':String(value);
   });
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
