"""Offline SVG cost/quality plot and display-only efficiency calculations."""


def pareto_script() -> str:
    """Use shared token helpers; do not serialize discount-dependent metrics."""
    return _SCRIPT


_SCRIPT = r"""
function costEfficiency(data){
 const d=tokenObject(data),s=tokenObject(d.token_usage),c=tokenObject(s.completed);
 const valid=s.schema_version===TOKEN_USAGE_SCHEMA;
 const mean=summaryTokenUsage(d),sum={usage_available:valid && s.queries_with_usage>0};
 ['uncached_input_tokens','cache_creation_input_tokens','cache_read_input_tokens','output_tokens']
   .forEach(k=>sum[k]=tokenNumber(tokenObject(c[k]).sum));
 const total=effectiveTokens(sum),counts=tokenObject(s.matched_gold_counts);
 const ratio=key=>total!==null && tokenNumber(counts[key])>0?total/counts[key]:null;
 const unique=tokenNumber(mean?.unique_input_tokens);
 const quality=tokenObject(tokenObject(s.quality_evidence).file_recall);
 const recall=tokenNumber(quality.mean),completed=d.completed??s.completed_queries;
 const complete=s.queries_with_usage>0 && s.queries_with_usage===(d.completed??s.completed_queries);
 return {tokens_per_gold_file_hit:ratio('files'),tokens_per_gold_fn_hit:ratio('functions'),
   recall_per_10k_unique_input:complete && quality.queries===completed && unique>0 && recall!==null?
     recall*1000000/unique:null,
   zero_llm:complete && s.queries_with_call_count===completed &&
     mean?.llm_calls===0 && mean?.total_tokens===0};
}
function efficiencyCell(data){
 const e=costEfficiency(data),td=tokenText('td');
 if(e.tokens_per_gold_file_hit===null && e.tokens_per_gold_fn_hit===null){
   td.textContent='—';return td;
 }
 td.textContent='File '+tokenFormat(e.tokens_per_gold_file_hit,1)+
   ' / Fn '+tokenFormat(e.tokens_per_gold_fn_hit,1);
 return td;
}
function recallEfficiencyCell(data){
 const e=costEfficiency(data);
 return tokenText('td',e.zero_llm?'N/A (0 LLM)':tokenFormat(e.recall_per_10k_unique_input,2));
}
const PARETO_Y=[['file20','File@20'],['fn20','Fn@20'],['cls20','Cls@20'],
 ['file_mrr','File MRR'],['function_mrr','Fn MRR'],['file_f1','File F1']];
const PARETO_X=[['tokens','折算 Token（均值）'],['input','唯一新输入 Token'],
 ['calls','LLM 轮次'],['latency','平均延迟 (s)']];
const PARETO_COLORS=['#2563eb','#ea580c','#059669','#7c3aed',
 '#dc2626','#0891b2','#ca8a04','#475569'];
const PARETO_SHAPES=['circle','square','triangle','diamond','star'];
function paretoLatency(entry){
 const data=tokenObject(entry.data),stats=tokenObject(data.latency);
 const source=tokenNumber(tokenObject(stats.wall_elapsed).mean)!==null?
   'wall_elapsed':'search_elapsed';
 const evidence=tokenObject(tokenObject(tokenObject(data.token_usage).latency_evidence)[source]);
 const scopes=Array.isArray(evidence.scopes)?evidence.scopes:[entry.latency_scope||''];
 return {source,value:tokenNumber(tokenObject(stats[source]).mean),
   queries:tokenNumber(evidence.queries),
   scopes:scopes.map(scope=>scope||entry.latency_scope||'')};
}
function paretoCoverage(entry,xKey,yKey){
 const data=tokenObject(entry.data),s=tokenObject(data.token_usage);
 const quality=tokenObject(tokenObject(s.quality_evidence)[yKey]);
 const prefix=tokenObject(tokenObject(data.at_k)['20']);
 const fallback={file20:prefix.queries,fn20:prefix.function_queries,
   cls20:prefix.class_queries}[yKey];
 return {cost:tokenNumber(xKey==='calls'?s.queries_with_call_count:xKey==='latency'?
   paretoLatency(entry).queries:s.queries_with_usage),quality:tokenNumber(quality.queries??fallback)};
}
function paretoPoints(entries,xKey,yKey){
 // Unknown costs/qualities are absent points, never artificial zero baselines.
 return entries.flatMap(entry=>{
   const data=tokenObject(entry.data),usage=summaryTokenUsage(data);
   let x=xKey==='tokens'?effectiveTokens(usage):xKey==='input'?usage?.unique_input_tokens:
     xKey==='calls'?usage?.llm_calls:paretoLatency(entry).value;
   const key={file20:'file_recall',fn20:'function_recall',cls20:'class_recall'}[yKey];
   const y=key?tokenObject(tokenObject(data.at_k)['20'])[key]:
     data[yKey]??(yKey==='file_mrr'?data.mrr:null);
   x=tokenNumber(x);const quality=tokenNumber(y);
   return x!==null && quality!==null && quality<=1?[{...entry,x,y:quality}]:[];
 });
}
function paretoFrontier(points){
 // Sort by cost then descending quality; equal coordinates are equally optimal.
 const sorted=[...points].sort((a,b)=>a.x-b.x || b.y-a.y);
 const front=[];let best=-Infinity,lastX=null,lastY=null;
 sorted.forEach(p=>{
   if(p.y>best || (p.x===lastX && p.y===lastY)){
     front.push(p);best=p.y;lastX=p.x;lastY=p.y;
   }
 });return front;
}
function paretoFamily(route){
 return /claude/i.test(route)?'Claude':/codegraph/i.test(route)?'CodeGraph':'CodeSense';
}
function paretoShortReport(raw){
 const text=String(raw||'').trim();
 if(!text)return '';
 const leaf=text.split('/').pop().trim().replace(/\.json$/i,'');
 return leaf.replace(/^(codesense|claude|codegraph)-evaluation-/i,'')||leaf||text;
}
function paretoReportLabels(points){
 const raws=[...new Set(points.map(p=>String(p.report||'')).filter(Boolean))];
 const proposed=new Map(raws.map(r=>[r,paretoShortReport(r)]));
 const counts=new Map();
 proposed.forEach(short=>counts.set(short,(counts.get(short)||0)+1));
 const labels=new Map();
 raws.forEach(raw=>{
   const short=proposed.get(raw);
   labels.set(raw,counts.get(short)>1?raw:short);
 });
 return labels;
}
function paretoLinearTicks(minV,maxV,count=5){
 const span=Math.max(maxV-minV,1e-6);
 const raw=span/Math.max(1,count-1);
 const mag=10**Math.floor(Math.log10(raw));
 const factors=[1,2,2.5,5,10];
 const step=(factors.find(f=>f*mag>=raw)||10)*mag;
 const start=Math.floor(minV/step)*step,ticks=[];
 for(let cur=start;cur<=maxV+step*1e-6 && ticks.length<12;cur+=step){
   ticks.push(Math.round(cur*1e6)/1e6);
 }
 return ticks.length>=2?ticks:[minV,maxV];
}
function paretoFormatTick(value,xKey,isLog){
 if(value===0)return '0';
 if(xKey==='latency')return tokenFormat(value,value<0.1?4:2);
 if(isLog && value>=1000){
   const k=value/1000;
   return (Math.abs(k-Math.round(k))<1e-6?String(Math.round(k)):k.toFixed(1))+'K';
 }
 return Math.abs(value-Math.round(value))<1e-6?tokenFormat(Math.round(value),0):
   tokenFormat(value,1);
}
function paretoPlaceBadges(coords,xMin,xMax,yMin,yMax){
 // Greedy offset search so short numeric badges (1..N) stay legible and in-bounds.
 const offsets=[[0,-16],[14,-12],[-14,-12],[0,20],[16,14],[-16,14],[18,0],[-18,0],
   [0,-28],[22,-20],[-22,-20],[0,30]];
 const occupied=coords.map(([,cx,cy])=>[cx,cy]);
 const placed=new Map();
 coords.forEach(([idx,cx,cy])=>{
   let best=[Math.min(xMax-12,Math.max(xMin+12,cx)),Math.max(yMin+12,cy-16)],bestDist=-1;
   for(const [dx,dy] of offsets){
     const tx=cx+dx,ty=cy+dy;
     if(tx<xMin+11 || tx>xMax-11 || ty<yMin+12 || ty>yMax-6)continue;
     const dist=Math.min(...occupied.map(([ox,oy])=>Math.hypot(tx-ox,ty-oy)));
     if(dist>bestDist){bestDist=dist;best=[tx,ty];if(dist>=20)break;}
   }
   placed.set(idx,best);occupied.push(best);
 });
 return placed;
}
function paretoChart(entries,{comparableWarning=''}={}){
 const wrap=tokenText('section');wrap.className='pareto-chart';
 wrap.append(tokenText('h3','效果 × 成本 Pareto 曲线图'));
 const note=tokenText('p',
   'Pareto 非支配最优（虚线外环标出）：指在当前两项指标下，'+
   '找不到其他方案既成本更低（或相同）又效果更高，沿浅灰前沿越靠左上角性价比越优。'+
   '同色实线连接同一系列，点上编号 1, 2… 对应下方对照表（非配对实验或货币费用）。');
 wrap.append(note);
 const controls=tokenText('div');controls.style.display='flex';controls.style.flexWrap='wrap';
 controls.style.gap='10px';controls.style.margin='8px 0';
 function select(label,options,value){
   const holder=tokenText('label',label+' '),node=tokenText('select');
   node.setAttribute('aria-label',label);
   options.forEach(([v,text])=>{const option=tokenText('option',text);
     option.value=v;node.append(option);});
   node.value=value;holder.append(node);controls.append(holder);return node;
 }
 const y=select('检索质量',PARETO_Y,'file20'),x=select('成本维度',PARETO_X,'tokens');
 const scale=select('X 轴刻度',[['log','对数 log10(1+x)'],['linear','线性']],'log');
 const colorBy=select('配色与连线',[['route','按策略分色'],['report','按实验分色']],'route');
 const yMode=select('Y 轴范围',[['auto','自动缩放'],['full','0–1 完整']],'auto');
 wrap.append(controls);
 const warning=tokenText('p');warning.className='warning';wrap.append(warning);
 const canvas=tokenText('div'),legend=tokenText('div');
 const hover=tokenText('p','悬停或聚焦圆点 / 图例行查看详情');
 legend.className='pareto-legend';
 hover.className='pareto-hover';hover.style.whiteSpace='pre-wrap';
 hover.style.padding='8px 10px';hover.style.borderRadius='8px';hover.style.background='#f8fafc';
 wrap.append(canvas,legend,hover);
 function svgNode(tag,attrs={},text){
   const node=document.createElementNS('http://www.w3.org/2000/svg',tag);
   Object.entries(attrs).forEach(([k,v])=>node.setAttribute(k,String(v)));
   if(text!==undefined)node.textContent=String(text);return node;
 }
 function shapeNode(shape,cx,cy,r,fill,stroke,sw){
   if(shape==='square'){
     const s=r*1.65;
     return svgNode('rect',{x:(cx-s/2).toFixed(2),y:(cy-s/2).toFixed(2),width:s.toFixed(2),
       height:s.toFixed(2),rx:1.5,fill,stroke,'stroke-width':sw});
   }
   if(shape==='triangle'){
     const pts=[cx+','+(cy-r*1.25),(cx+r*1.15)+','+(cy+r*0.95),
       (cx-r*1.15)+','+(cy+r*0.95)].join(' ');
     return svgNode('polygon',{points:pts,fill,stroke,'stroke-width':sw});
   }
   if(shape==='diamond'){
     const d=r*1.3,pts=[cx+','+(cy-d),(cx+d)+','+cy,cx+','+(cy+d),(cx-d)+','+cy].join(' ');
     return svgNode('polygon',{points:pts,fill,stroke,'stroke-width':sw});
   }
   if(shape==='star'){
     const pts=[];
     for(let k=0;k<10;k++){
       const ang=-Math.PI/2+k*Math.PI/5,rad=k%2===0?r*1.4:r*0.62;
       pts.push((cx+rad*Math.cos(ang)).toFixed(2)+','+(cy+rad*Math.sin(ang)).toFixed(2));
     }
     return svgNode('polygon',{points:pts.join(' '),fill,stroke,'stroke-width':sw});
   }
   return svgNode('circle',{cx:cx.toFixed(2),cy:cy.toFixed(2),r:r.toFixed(2),
     fill,stroke,'stroke-width':sw});
 }
 function haloPath(cx,cy,r){
   // Render Pareto halo as an arc path so <circle> stays 1:1 with plotted data points.
   const d='M '+(cx-r).toFixed(2)+' '+cy.toFixed(2)+
     ' a '+r+' '+r+' 0 1 0 '+(2*r)+' 0 a '+r+' '+r+' 0 1 0 '+(-2*r)+' 0';
   return svgNode('path',{d,fill:'none',stroke:'#0f172a',
     'stroke-width':1.6,'stroke-dasharray':'3 2'});
 }
 function redraw(){
   canvas.replaceChildren();legend.replaceChildren();
   hover.textContent='悬停或聚焦圆点 / 图例行查看详情';
   const points=paretoPoints(entries,x.value,y.value),front=paretoFrontier(points);
   const warnings=[comparableWarning];
   const completed=new Set(entries.map(e=>tokenNumber(tokenObject(e.data).completed)));
   if(completed.size>1 || completed.has(null))warnings.push('有效 query 数缺失或不一致');
   if(entries.some(e=>{
     const coverage=paretoCoverage(e,x.value,y.value),completed=tokenObject(e.data).completed;
     return coverage.cost===null || coverage.cost!==completed;
   }))warnings.push((x.value==='calls'?'轮次覆盖':'所选成本覆盖')+'缺失或不足全部有效 query');
   if(entries.some(e=>{
     const coverage=paretoCoverage(e,x.value,y.value),completed=tokenObject(e.data).completed;
     return coverage.quality===null || coverage.quality!==completed;
   }))warnings.push('所选质量覆盖缺失或与成本样本不同');
   if(x.value==='latency'){
     const scopes=new Set(entries.flatMap(e=>paretoLatency(e).scopes));
     if(scopes.size>1 || scopes.has(''))warnings.push('延迟计时范围缺失或不一致');
     const sources=new Set(entries.map(e=>paretoLatency(e).source));
     if(sources.size>1)warnings.push('延迟来源 wall_elapsed / search_elapsed 不一致');
   }
   const messages=warnings.filter(Boolean);
   warning.textContent=messages.length?'当前所选报告基准或样本数不完全一致，曲线仅供跨实验趋势参考：'+
     [...new Set(messages)].join('；'):'';
   warning.style.display=messages.length?'block':'none';

   const W=920,H=390,padL=75,padR=45,padT=42,plotW=W-padL-padR,plotH=275,plotB=padT+plotH;
   const svg=svgNode('svg',{viewBox:'0 0 '+W+' '+H,role:'img',
     'aria-label':'效果与成本 Pareto 图'});svg.style.width='100%';svg.style.minWidth='460px';

   const isLog=scale.value!=='linear';
   const transform=v=>isLog?Math.log10(1+v):v;
   const ys=points.map(p=>p.y);
   let yLo=0,yHi=1;
   if(yMode.value==='auto' && ys.length){
     yLo=Math.max(0,Math.floor((Math.min(...ys)-0.03)*20)/20);
     yHi=Math.min(1,Math.ceil((Math.max(...ys)+0.03)*20)/20);
     if(yHi-yLo<0.1)yLo=Math.max(0,yHi-0.1);
   }
   const yTicks=paretoLinearTicks(yLo,yHi,5);
   yLo=yTicks[0];yHi=yTicks[yTicks.length-1];

   let xLo=0,xHi=1,xTicks=[0,0.25,0.5,0.75,1];
   if(points.length){
     const maxRaw=Math.max(...points.map(p=>p.x));
     if(!isLog){
       xTicks=paretoLinearTicks(0,Math.max(maxRaw,1e-6),5);
       xLo=xTicks[0];xHi=xTicks[xTicks.length-1];
     }else{
       xLo=0;xHi=Math.max(1,Math.max(...points.map(p=>transform(p.x)))*1.04);
       const powers=[0];
       for(let exp=2;10**exp<=(10**xHi-1)*1.05;exp++)powers.push(10**exp);
       xTicks=powers.length>=4?powers:[0,1,2,3,4].map(i=>10**(xHi*i/4)-1);
     }
   }
   const loT=isLog?xLo:transform(xLo),hiT=isLog?xHi:transform(xHi);
   const px=v=>padL+(transform(v)-loT)/Math.max(hiT-loT,1e-9)*plotW;
   const py=v=>plotB-(v-yLo)/Math.max(yHi-yLo,1e-9)*plotH;

   yTicks.forEach(yv=>{
     const yy=py(yv);
     svg.append(
       svgNode('path',{d:'M'+padL+' '+yy.toFixed(2)+' H'+(W-padR),stroke:'#e2e8f0',fill:'none'}),
       svgNode('text',{x:padL-10,y:(yy+4).toFixed(2),'text-anchor':'end','font-size':11.5,
         fill:'#475569'},yv.toFixed(2)));
   });
   xTicks.forEach(xv=>{
     const xx=px(xv);
     svg.append(
       svgNode('path',{d:'M'+xx.toFixed(2)+' '+padT+' V'+plotB,stroke:'#f1f5f9',fill:'none'}),
       svgNode('text',{x:xx.toFixed(2),y:plotB+20,'text-anchor':'middle','font-size':11.5,
         fill:'#475569'},paretoFormatTick(xv,x.value,isLog)));
   });
   svg.append(
     svgNode('path',{d:'M'+padL+' '+padT+' V'+plotB+' H'+(W-padR),fill:'none',stroke:'#64748b'}),
     svgNode('text',{x:(padL+plotW/2).toFixed(1),y:plotB+46,'text-anchor':'middle',
       'font-size':12.5,'font-weight':600,fill:'#334155'},PARETO_X.find(([k])=>k===x.value)[1]),
     svgNode('text',{x:padL,y:24,'font-size':12.5,'font-weight':600,fill:'#334155'},
       PARETO_Y.find(([k])=>k===y.value)[1]));

   const reportLabels=paretoReportLabels(points);
   const hasMultiReports=reportLabels.size>1;
   const routeOf=p=>String(p.route||p.name||'');
   const reportOf=p=>reportLabels.get(String(p.report||''))||String(p.report||'');
   const mode=hasMultiReports?colorBy.value:'route';
   const colorKey=p=>mode==='report'?(reportOf(p)||routeOf(p)):routeOf(p);
   const shapeKey=p=>mode==='report'?routeOf(p):(reportOf(p)||'单报告');

   const colorKeys=[...new Set(points.map(colorKey))];
   const shapeKeys=[...new Set(points.map(shapeKey))];
   const colorOf=p=>PARETO_COLORS[colorKeys.indexOf(colorKey(p))%PARETO_COLORS.length];
   const shapeOf=p=>PARETO_SHAPES[shapeKeys.indexOf(shapeKey(p))%PARETO_SHAPES.length];

   const seriesLines=new Map();
   const groups=new Map();
   points.forEach(p=>{
     const key=colorKey(p);
     if(!groups.has(key))groups.set(key,[]);
     groups.get(key).push(p);
   });
   groups.forEach((group,key)=>{
     if(group.length<2)return;
     const ordered=[...group].sort((a,b)=>a.x-b.x||a.y-b.y);
     const pts=ordered.map(p=>px(p.x).toFixed(2)+','+py(p.y).toFixed(2)).join(' ');
     const line=svgNode('polyline',{points:pts,fill:'none',stroke:colorOf(group[0]),
       'stroke-width':2.2,'stroke-opacity':0.85,'stroke-linejoin':'round'});
     svg.append(line);seriesLines.set(key,line);
   });
   if(front.length>=2){
     const fpts=front.map(p=>px(p.x).toFixed(2)+','+py(p.y).toFixed(2)).join(' ');
     svg.append(svgNode('polyline',{class:'pareto-frontier',points:fpts,fill:'none',
       stroke:'#0f172a','stroke-opacity':0.22,'stroke-width':5,
       'stroke-linecap':'round','stroke-linejoin':'round'}));
   }

   const optimal=new Set(front);
   const coords=points.map((p,i)=>[i+1,px(p.x),py(p.y)]);
   const badgePos=paretoPlaceBadges(coords,padL,W-padR,padT,plotB);
   const pointGroups=[],legendRows=[];

   function highlight(activeIndex,activeSeries){
     pointGroups.forEach((g,idx)=>{
       const match=activeIndex===null
         ?(activeSeries===null||g.series===activeSeries):idx===activeIndex;
       g.node.setAttribute('opacity',match?'1':'0.22');
     });
     seriesLines.forEach((line,key)=>{
       const match=activeSeries===null||key===activeSeries;
       line.setAttribute('stroke-opacity',match?'0.95':'0.15');
     });
     legendRows.forEach((row,idx)=>{
       row.style.background=activeIndex===idx?'#eff6ff':'transparent';
     });
   }

   // Encoding key bar above the numbered legend table.
   const keyBar=tokenText('div');keyBar.style.display='flex';keyBar.style.flexWrap='wrap';
   keyBar.style.gap='12px';keyBar.style.margin='8px 0';keyBar.style.fontSize='12px';
   const cTitle=tokenText('strong',mode==='report'?'颜色=实验：':'颜色=策略：');
   keyBar.append(cTitle);
   colorKeys.forEach((k,idx)=>{
     const item=tokenText('span');item.style.display='inline-flex';item.style.alignItems='center';
     item.style.gap='4px';item.style.cursor='pointer';
     const swatch=tokenText('span');swatch.style.display='inline-block';swatch.style.width='14px';
     swatch.style.height='3px';swatch.style.background=PARETO_COLORS[idx%PARETO_COLORS.length];
     item.append(swatch,tokenText('span',k));
     item.addEventListener('mouseenter',()=>highlight(null,k));
     item.addEventListener('mouseleave',()=>highlight(null,null));
     keyBar.append(item);
   });
   if(hasMultiReports){
     const sTitle=tokenText('strong',mode==='report'?'形状=策略：':'形状=实验：');
     sTitle.style.marginLeft='8px';keyBar.append(sTitle);
     shapeKeys.forEach((k,idx)=>{
       const glyph=['●','■','▲','◆','★'][idx%5];
       keyBar.append(tokenText('span',glyph+' '+k));
     });
   }
   keyBar.append(tokenText('span','◌ Pareto 非支配最优'));
   legend.append(keyBar);

   const grid=tokenText('div');grid.style.display='grid';
   grid.style.gridTemplateColumns='repeat(auto-fit,minmax(320px,1fr))';grid.style.gap='4px 16px';
   grid.style.fontSize='12px';

   points.forEach((p,i)=>{
     const idx=i+1,cx=px(p.x),cy=py(p.y),col=colorOf(p),shp=shapeOf(p),ser=colorKey(p);
     const u=summaryTokenUsage(p.data),e=costEfficiency(p.data);
     const coverage=paretoCoverage(p,x.value,y.value),latency=paretoLatency(p);
     const shortReport=reportOf(p);
     const shortTitle=shortReport?shortReport+' / '+routeOf(p):p.name;
     const yName=PARETO_Y.find(([k])=>k===y.value)[1];
     const detail='#'+idx+' '+p.name+' · '+yName+': '+(p.y*100).toFixed(2)+'%'+
       '\n折算 Token: '+tokenFormat(effectiveTokens(u))+
       ', Input: '+tokenFormat(u?.unique_input_tokens)+' (uncached '+
       tokenFormat(u?.uncached_input_tokens)+' + write '+
       tokenFormat(u?.cache_creation_input_tokens)+')'+
       ', Cached: '+tokenFormat(u?.cache_read_input_tokens)+
       ', Output: '+tokenFormat(u?.output_tokens)+
       '\nLLM 轮次: '+tokenFormat(u?.llm_calls,2)+' · Tokens / Gold Hit: File '+
       tokenFormat(e.tokens_per_gold_file_hit,1)+' / Fn '+tokenFormat(e.tokens_per_gold_fn_hit,1)+
       '\n平均延迟: '+tokenFormat(latency.value,6)+'s ('+latency.source+
       ' · 范围 '+latency.scopes.map(v=>v||'未知').join('/')+')'+
       '\n有效 query: '+tokenFormat(p.data.completed)+
       ' · 所选成本覆盖: '+tokenFormat(coverage.cost)+
       ' · 所选质量覆盖: '+tokenFormat(coverage.quality)+
       (optimal.has(p)?' · Pareto 非支配最优':'');
     const g=svgNode('g',{class:'pareto-point-group'});
     if(optimal.has(p))g.append(haloPath(cx,cy,10.5));
     if(shp!=='circle')g.append(shapeNode(shp,cx,cy,6,col,'#ffffff',1.5));
     const dot=svgNode('circle',{cx:cx.toFixed(2),cy:cy.toFixed(2),
       r:shp==='circle'?(optimal.has(p)?6.5:5.5):9,
       fill:shp==='circle'?col:'transparent',stroke:shp==='circle'?'#ffffff':'none',
       'stroke-width':1.5,tabindex:0,'aria-label':detail});
     dot.append(svgNode('title',{},detail));
     const onFocus=()=>{hover.textContent=detail;highlight(i,ser);};
     const onBlur=()=>highlight(null,null);
     dot.addEventListener('mouseenter',onFocus);dot.addEventListener('focus',onFocus);
     dot.addEventListener('mouseleave',onBlur);dot.addEventListener('blur',onBlur);
     g.append(dot);
     const [bx,by]=badgePos.get(idx);
     g.append(svgNode('rect',{x:(bx-8.5).toFixed(2),y:(by-10.5).toFixed(2),width:17,height:14,rx:7,
       fill:'#ffffff','fill-opacity':0.92,stroke:col,'stroke-width':1}),
       svgNode('text',{x:bx.toFixed(2),y:by.toFixed(2),'text-anchor':'middle','font-size':11,
         'font-weight':700,fill:col,class:'pareto-badge'},String(idx)));
     svg.append(g);pointGroups.push({node:g,series:ser});

     const row=tokenText('div');row.style.display='flex';row.style.alignItems='center';
     row.style.gap='6px';row.style.padding='3px 6px';row.style.borderRadius='6px';
     row.style.cursor='pointer';row.tabIndex=0;
     const pill=tokenText('span',String(idx));pill.style.display='inline-block';
     pill.style.minWidth='20px';pill.style.textAlign='center';pill.style.borderRadius='999px';
     pill.style.background=col;pill.style.color='#fff';pill.style.fontWeight='700';pill.style.fontSize='11px';
     const glyph=['●','■','▲','◆','★'][shapeKeys.indexOf(shapeKey(p))%5];
     const meta=(p.y*100).toFixed(1)+'% · '+tokenFormat(u?.llm_calls,2)+'轮 · '+
       tokenFormat(effectiveTokens(u))+' tok'+(optimal.has(p)?' ★Pareto':'');
     const nameSpan=tokenText('span',glyph+' '+shortTitle);nameSpan.style.fontWeight='600';
     const metaSpan=tokenText('span','('+meta+')');metaSpan.style.color='#64748b';
     row.append(pill,nameSpan,metaSpan);
     row.addEventListener('mouseenter',onFocus);row.addEventListener('focus',onFocus);
     row.addEventListener('mouseleave',onBlur);row.addEventListener('blur',onBlur);
     grid.append(row);legendRows.push(row);
   });
   legend.append(grid);
   if(points.length<entries.length)canvas.append(tokenText('p',
     (entries.length-points.length)+' 条路线缺少所选坐标，未绘制（不补零）。'));
   if(!points.length)canvas.append(tokenText('p','没有可绘制的成本与质量数据。'));
   canvas.append(svg);
 }
 [x,y,scale,colorBy,yMode].forEach(c=>c.addEventListener('change',redraw));
 redraw();return wrap;
}
"""
