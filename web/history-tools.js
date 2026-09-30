/* Small, deliberately restricted Markdown renderer: no raw HTML or remote media. */
const historyTools = (() => {
  const esc = escapeHtml;
  function inline(text) {
    const tokens=[];
    const token = html => `\u0000${tokens.push(html)-1}\u0000`;
    let safe=esc(text).replace(/`([^`]+)`/g,(_,v)=>token(`<code>${v}</code>`));
    safe=safe.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,(_,label,url)=>token(`<a href="${url}" target="_blank" rel="noopener noreferrer">${label}</a>`));
    safe=safe.replace(/\*\*([^*]+)\*\*/g,'<strong>$1</strong>');
    return safe.replace(/\u0000(\d+)\u0000/g,(_,n)=>tokens[Number(n)]||'');
  }
  function markdown(text) {
    const lines=String(text||'').replace(/\u0000/g,'').split('\n');let html='',code=null,paragraph=[],list=false;
    const flush=()=>{if(paragraph.length){html+='<p>'+paragraph.map(inline).join('<br>')+'</p>';paragraph=[];}if(list){html+='</ul>';list=false;}};
    for(let i=0;i<lines.length;i++) {
      const line=lines[i];
      if(/^\s*```/.test(line)){flush();if(code!==null){html+='<pre><code>'+esc(code.join('\n'))+'</code></pre>';code=null;}else code=[];continue;}
      if(code!==null){code.push(line);continue;}
      if(!line.trim()){flush();continue;}
      if(/^#{1,6}\s/.test(line)){flush();const n=Math.min(4,line.match(/^#+/)[0].length+1);html+=`<h${n}>${inline(line.replace(/^#+\s/,''))}</h${n}>`;continue;}
      if(/^\s*[-*]\s|^\s*\d+\.\s/.test(line)){if(paragraph.length)flush();if(!list){html+='<ul>';list=true;}html+='<li>'+inline(line.replace(/^\s*(?:[-*]|\d+\.)\s/,''))+'</li>';continue;}
      if(/^>\s?/.test(line)){flush();html+='<blockquote>'+inline(line.replace(/^>\s?/,''))+'</blockquote>';continue;}
      if(line.includes('|') && /^\s*\|?\s*:?-{3}/.test(lines[i+1]||'')) {
        flush();const cells=l=>l.trim().replace(/^\||\|$/g,'').split('|').map(x=>inline(x.trim()));
        html+='<div class="bench-md-table"><table><thead><tr>'+cells(line).map(x=>'<th>'+x+'</th>').join('')+'</tr></thead><tbody>';i++;
        while((lines[i+1]||'').includes('|')){i++;html+='<tr>'+cells(lines[i]).map(x=>'<td>'+x+'</td>').join('')+'</tr>';}
        html+='</tbody></table></div>';continue;
      }
      if(list)flush();paragraph.push(line);
    }
    flush();if(code!==null)html+='<pre><code>'+esc(code.join('\n'))+'</code></pre>';return html;
  }
  function bytes(n){if(!n)return '0 B';const k=Math.min(4,Math.floor(Math.log(n)/Math.log(1024)));return (n/1024**k).toFixed(k?1:0)+' '+['B','KiB','MiB','GiB','TiB'][k];}
  function download(name,text){const url=URL.createObjectURL(new Blob([text],{type:'text/markdown;charset=utf-8'}));const a=document.createElement('a');a.href=url;a.download=name.replace(/[\\/:*?"<>|]/g,'-');a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
  return {markdown,bytes,download};
})();
