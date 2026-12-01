"""Safe optional semantic-extraction details for both report renderers."""


def understanding_script() -> str:
    """Return a text-only component; absent data in older reports is harmless."""
    return r"""
function appendUnderstanding(parent,record){
 if(!record || typeof record!=='object' || Array.isArray(record))return;
 const detail=document.createElement('details'),title=document.createElement('summary');
 const elapsed=typeof record.elapsed==='number' && Number.isFinite(record.elapsed)
   ?record.elapsed.toFixed(3)+'s':'—';
 title.textContent='Query understanding · '+String(record.status||'unknown')+' · '+elapsed;
 detail.append(title);
 if(record.error){
   const error=document.createElement('p');error.textContent=String(record.error);
   error.className='error';detail.append(error);
 }
 if(record.result!==undefined && record.result!==null){
   const result=document.createElement('pre');
   result.textContent=JSON.stringify(record.result,null,2);detail.append(result);
 }
 parent.append(detail);
}
"""
