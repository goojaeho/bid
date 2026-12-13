(() => {
  "use strict";
  const el = id => document.getElementById("ek-" + id);
  const ready = document.getElementById("ek").dataset.ready === "yes";
  const xmlNS = "http://www.w3.org/XML/1998/namespace";
  const japanese = /[\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Han}]/u;
  const foreignLetter = /(?!\p{Script=Hangul})\p{L}/u;
  const invalid = msg => { throw new Error(msg); };
  const nodes = (doc, tag) => Array.from(doc.getElementsByTagNameNS("*", tag));
  const first = (doc, tag) => nodes(doc, tag)[0];
  const encoder = new TextEncoder();
  const hash = async data => Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", data)),
    n => n.toString(16).padStart(2, "0")).join("");
  let book, busy = false, stopping = false, url, saved = false;
  el("warning").hidden = ready;
  const modelSelect=el("model"), defaultModel=modelSelect.dataset.default;
  if (!Array.from(modelSelect.options).some(o=>o.value===defaultModel))
    modelSelect.add(new Option(defaultModel,defaultModel));
  modelSelect.value=defaultModel;
  const preferences=["model","style","layout","images"];
  for (const id of preferences) {
    try {
      const value=localStorage.getItem("epub-ko-"+id);
      if (Array.from(el(id).options).some(o=>o.value===value)) el(id).value=value;
    } catch { /* Storage may be disabled. */ }
  }

  function resource(base, href) {
    if (!href || /^(?:[a-z][a-z0-9+.-]*:|\/\/)/i.test(href)) invalid("외부 문서가 포함된 EPUB입니다.");
    const path = decodeURIComponent(new URL(href, "https://epub.invalid/" +
      base.split("/").map(encodeURIComponent).join("/")).pathname.slice(1));
    if (path.split("/").includes("..") || path.includes("\\")) invalid("책 내부의 파일 경로가 올바르지 않습니다.");
    return path;
  }

  async function parse(file,japaneseOnly=false) {
    if (!/\.epub$/i.test(file.name) || file.size > 80*1024*1024) invalid("80MB 이하 EPUB 파일을 선택하세요.");
    const bytes = await file.arrayBuffer();
    const zip = await JSZip.loadAsync(bytes);
    const files = Object.values(zip.files).filter(x => !x.dir);
    if (files.length > 6000 || files.reduce((n,f) => n + f._data.uncompressedSize, 0) > 160*1024*1024 ||
        files.some(f => f.unsafeOriginalName !== f.name || /^(?:\/|[A-Za-z]:)|\\/.test(f.name)))
      invalid("압축 해제 크기가 너무 크거나 내부 파일 경로가 잘못되었습니다.");
    if (!zip.file("mimetype") || (await zip.file("mimetype").async("string")).trim() !== "application/epub+zip")
      invalid("올바른 EPUB 형식이 아닙니다.");
    if (zip.file("META-INF/encryption.xml") || zip.file("META-INF/signatures.xml"))
      invalid("암호화되었거나 전자 서명된 EPUB은 지원하지 않습니다. 글꼴이 암호화된 책도 포함됩니다.");
    let xmlBytes = 0;
    async function read(path) {
      const entry = zip.file(path);
      if (!entry) invalid("책 안에 필요한 파일이 없습니다. " + path);
      xmlBytes += entry._data.uncompressedSize;
      if (xmlBytes > 24000000) invalid("본문이 너무 큽니다. 분권된 EPUB을 사용하세요.");
      let text = new TextDecoder("utf-8", {fatal:true}).decode(await entry.async("uint8array"));
      if (/<!ENTITY/i.test(text)) invalid("사용자 정의 XML 엔티티는 지원하지 않습니다.");
      const doc = new DOMParser().parseFromString(text.replace(/&nbsp;/g,"&#160;"), "application/xml");
      if (first(doc,"parsererror")) invalid("UTF-8 XML 문서를 읽을 수 없습니다. " + path);
      return doc;
    }
    const opfPath = first(await read("META-INF/container.xml"), "rootfile")?.getAttribute("full-path");
    if (!opfPath) invalid("책의 구성 정보를 찾지 못했습니다.");
    const opf = await read(opfPath);
    const declared=first(opf,"language")?.textContent.trim() || "";
    let language="자동 감지";
    try {
      if(declared && !/^(und|mul|zxx)$/i.test(declared))
        language=new Intl.DisplayNames(["ko"],{type:"language",fallback:"none"}).of(declared) || language;
    } catch { /* Invalid or missing metadata never prevents translation. */ }
    const title = first(opf, "title")?.textContent?.trim() || file.name;
    const manifest = new Map(nodes(opf,"item").map(item => [item.getAttribute("id"),item]));
    const spine = first(opf, "spine");
    if (!spine) invalid("읽기 순서가 없는 EPUB입니다.");
    const ordered = new Set([...nodes(spine,"itemref").map(r => manifest.get(r.getAttribute("idref"))), ...manifest.values()]);
    const docs = new Map(), media = new Map(), targets = [], units = [];
    function collect(node) {
      const source = node.nodeValue;
      if (japaneseOnly ? !japanese.test(source) :
          !foreignLetter.test(source) || /^(?:https?:\/\/|mailto:|www\.)\S+$/i.test(source.trim())) return;
      const parts = [];
      let rest = source.trim();
      while (rest.length > 1800) {
        const segment=rest.slice(0,1800);
        const cut = japanese.test(source) ? segment.search(/[。！？\n][^。！？\n]*$/u)
          : segment.search(/[.!?。！？؟\n][^.!?。！？؟\n]*$/u);
        const space=segment.lastIndexOf(" ");
        let end = cut >= 700 ? cut+1 : space>=700 && !japanese.test(source) ? space+1 : 1800;
        if (/[\ud800-\udbff]/.test(rest[end-1])) --end;
        parts.push(rest.slice(0,end));
        rest = rest.slice(end);
      }
      parts.push(rest);
      targets.push({node, before:source.match(/^\s*/)[0], after:source.match(/\s*$/)[0],
                    start:units.length, length:parts.length});
      units.push(...parts);
    }
    function scan(root) {
      if (!root) return;
      const w = root.ownerDocument.createTreeWalker(root,NodeFilter.SHOW_TEXT,{
        acceptNode(n) {
          for (let p=n.parentElement; p; p=p.parentElement)
            if (/^(script|style|code|pre|math|svg|rt|rp|noscript)$/i.test(p.localName)) return NodeFilter.FILTER_REJECT;
          return NodeFilter.FILTER_ACCEPT;
        }
      });
      while(w.nextNode()) collect(w.currentNode);
    }
    const extra = [];
    for (const item of ordered) {
      if (!item) invalid("목차에서 연결한 장을 찾지 못했습니다.");
      const type = item.getAttribute("media-type");
      if (["image/jpeg","image/png","text/css"].includes(type) && !/^(?:[a-z][a-z0-9+.-]*:|\/\/)/i.test(item.getAttribute("href")))
        media.set(resource(opfPath,item.getAttribute("href")),type);
      if (!["application/xhtml+xml","text/html","application/x-dtbncx+xml"].includes(type)) continue;
      const path = resource(opfPath,item.getAttribute("href"));
      if (docs.has(path)) continue;
      const doc = await read(path);
      docs.set(path,doc);
      if (type === "application/x-dtbncx+xml") extra.push(...nodes(doc,"text"));
      else {
        const body=first(doc,"body");
        if (!body) invalid("본문이 없는 문서입니다. " + path);
        for (const ruby of nodes(body,"ruby")) {
          for (const tag of ["rt","rp","rtc"]) for (const rt of nodes(ruby,tag)) rt.remove();
          if (!ruby.hasAttribute("id")) ruby.replaceWith(...ruby.childNodes);
        }
        body.normalize();
        scan(body);
        extra.push(...nodes(doc,"title"));
      }
      for (const e of [doc.documentElement,...nodes(doc,"*").filter(e=>e.hasAttribute("lang") || e.hasAttributeNS(xmlNS,"lang"))]) {
        if (e===doc.documentElement || e.hasAttributeNS(xmlNS,"lang")) e.setAttributeNS(xmlNS,"xml:lang","ko");
        if (e.hasAttribute("lang")) e.setAttribute("lang","ko");
      }
    }
    if (!units.length) invalid("번역할 외국어 본문이 없습니다. 한국어만 있거나 이미지로 된 책은 지원하지 않습니다.");
    for (const n of [...extra,...nodes(opf,"title")]) scan(n);
    const languages = nodes(opf,"language");
    for (const n of languages) n.textContent="ko";
    if (opf.documentElement.hasAttributeNS(xmlNS,"lang")) opf.documentElement.setAttributeNS(xmlNS,"xml:lang","ko");
    if (!languages.length) {
      const lang=opf.createElementNS("http://purl.org/dc/elements/1.1/","dc:language");
      lang.textContent="ko"; first(opf,"metadata").append(lang);
    }
    for (const m of nodes(opf,"meta")) if(m.getAttribute("property")==="dcterms:modified")
      m.textContent=new Date().toISOString().split(".")[0]+"Z";
    docs.set(opfPath,opf);
    const batches=[];
    let current=[], size=0;
    for(const text of units) {
      if(current.length>=48 || size+text.length>3500) { batches.push(current);current=[];size=0; }
      current.push(text);size+=text.length;
    }
    batches.push(current);
    return {zip,docs,media,opfPath,targets,batches,units,title,language,japaneseOnly,file,name:file.name,size:file.size,hash:await hash(bytes),done:[]};
  }

  function horizontalCSS(text) {
    return text.replace(/((?:^|[;{])\s*)((?:-(?:epub|webkit|ms|moz)-)?(writing-mode|text-orientation|text-combine(?:-upright)?|direction)\s*:\s*)([\w-]+)(?=\s*(?:!\s*important\s*)?(?:[;}]|$))/gi,
      (all,sep,prefix,prop,value)=>{
        const name=prop.toLowerCase();
        if(name==="direction" && value.toLowerCase()!=="rtl") return all;
        const replacement=name==="writing-mode" ? "horizontal-tb" : name==="direction" ? "ltr" :
          name==="text-orientation" ? "mixed" : "none";
        return sep+prefix+replacement;
      });
  }

  // Apply output settings to a copy so the original layout can still be exported.
  function horizontalDoc(source,isPackage) {
    const doc=source.cloneNode(true);
    if(isPackage) {
      for(const n of nodes(doc,"*")) if(n.getAttribute("dir")==="rtl") n.setAttribute("dir","ltr");
      const spine=first(doc,"spine");
      if(doc.documentElement.getAttribute("version")?.startsWith("3") || spine.hasAttribute("page-progression-direction"))
        spine.setAttribute("page-progression-direction","ltr");
      for(const m of nodes(doc,"meta")) {
        if(m.getAttribute("name")==="primary-writing-mode") m.setAttribute("content","horizontal-lr");
        if(m.getAttribute("property")==="primary-writing-mode") m.textContent="horizontal-lr";
      }
      return doc;
    }
    const body=first(doc,"body");
    if(!body) return source;
    for (const n of nodes(doc,"*")) {
      if(n.getAttribute("dir")?.toLowerCase()==="rtl") n.setAttribute("dir","ltr");
      if(n.hasAttribute("style")) n.setAttribute("style",horizontalCSS(n.getAttribute("style")));
      if(n.localName==="style") n.textContent=horizontalCSS(n.textContent);
    }
    doc.documentElement.setAttribute("dir","ltr");
    let head=first(doc,"head");
    if(!head) {
      head=doc.createElementNS(body.namespaceURI,"head");
      body.before(head);
    }
    const style=doc.createElementNS(body.namespaceURI,"style");
    style.setAttribute("type","text/css");
    style.textContent="html,body,body *{-epub-writing-mode:horizontal-tb!important;-webkit-writing-mode:horizontal-tb!important;writing-mode:horizontal-tb!important;text-orientation:mixed!important;text-combine-upright:none!important}html,body{direction:ltr!important}";
    head.append(style);
    return doc;
  }

  // Inspect dimensions before allocating a bitmap, and leave animated PNGs intact.
  function imageSize(bytes,mime) {
    const view=new DataView(bytes.buffer,bytes.byteOffset,bytes.byteLength);
    if(mime==="image/png" && view.getUint32(0)===0x89504e47) {
      for(let i=8;i+12<=bytes.length;i+=12+view.getUint32(i)) {
        const chunk=view.getUint32(i+4);
        if(chunk===0x6163544c) return null; // acTL
        if(chunk===0x49444154) return [view.getUint32(16),view.getUint32(20)];
      }
    }
    if(mime==="image/jpeg" && view.getUint16(0)===0xffd8) {
      for(let i=2;i+9<=bytes.length && bytes[i]===255;) {
        const marker=bytes[i+1];
        if(marker===255) { i++; continue; }
        if(marker===0xda || marker===0xd9) break;
        if([0xc0,0xc1,0xc2].includes(marker)) return [view.getUint16(i+7),view.getUint16(i+5)];
        i+=2+view.getUint16(i+2);
      }
    }
    return null;
  }
  async function compressImage(bytes,mime,preset) {
    const size=imageSize(bytes,mime);
    if(!size || size[0]*size[1]>24000000 || Math.max(...size)>16384 || bytes.length<512) return bytes;
    const bitmap=await createImageBitmap(new Blob([bytes],{type:mime}));
    const canvas=document.createElement("canvas");
    try {
      const limit=preset==="x4"?800:1600;
      const scale=Math.min(1,limit/Math.max(bitmap.width,bitmap.height));
      canvas.width=Math.max(1,Math.round(bitmap.width*scale));
      canvas.height=Math.max(1,Math.round(bitmap.height*scale));
      const ctx=canvas.getContext("2d");
      ctx.imageSmoothingQuality="high";
      ctx.drawImage(bitmap,0,0,canvas.width,canvas.height);
      const blob=await new Promise(resolve=>canvas.toBlob(resolve,mime,preset==="x4"?0.78:0.84));
      if(blob?.type!==mime || !blob.size || blob.size>=bytes.length) return bytes;
      return new Uint8Array(await blob.arrayBuffer());
    } finally {
      bitmap.close();
      canvas.width=canvas.height=0;
    }
  }
  const formatSize=n=>n>=1048576?(n/1048576).toFixed(2)+" MB":(n/1024).toFixed(1)+" KB";
  async function exportBook(b) {
    const translated = b.done.flat();
    if (translated.length!==b.units.length) invalid("번역되지 않은 내용이 있습니다.");
    for (const {node,before,after,start,length} of b.targets)
      node.nodeValue=before+translated.slice(start,start+length).join("")+after;
    const out=new JSZip();
    const horizontal=el("layout").value==="horizontal", preset=el("images").value;
    let optimized=0, scanned=0, failed=0;
    out.file("mimetype","application/epub+zip",{compression:"STORE"});
    for(const file of Object.values(b.zip.files)) {
      if (file.dir || file.name==="mimetype") continue;
      const doc=b.docs.get(file.name), type=b.media.get(file.name);
      const css=type==="text/css" || /\.css$/i.test(file.name);
      let content;
      if(doc) {
        const output=horizontal?horizontalDoc(doc,file.name===b.opfPath):doc;
        content='<?xml version="1.0" encoding="UTF-8"?>\n'+new XMLSerializer().serializeToString(output);
      } else {
        content=await file.async("uint8array");
        if(horizontal && css) {
          const decoder=new TextDecoder("utf-8",{fatal:true,ignoreBOM:true});
          try { content=horizontalCSS(decoder.decode(content)); }
          catch { /* Keep non-UTF-8 stylesheets. The XHTML override still applies. */ }
        } else if(preset!=="original" && (type==="image/jpeg" || type==="image/png")) {
          status("이미지를 최적화하고 있습니다. "+(++scanned)+"장 확인 중");
          try {
            const smaller=await compressImage(content,type,preset);
            if(smaller!==content) optimized++;
            content=smaller;
          } catch { failed++; }
        }
      }
      out.file(file.name,content,{createFolders:false,compression:doc||css?"DEFLATE":"STORE"});
    }
    const blob=await out.generateAsync({type:"blob",mimeType:"application/epub+zip"});
    const report=preset==="original"?"이미지 원본 유지":"이미지 "+scanned+"장 중 "+optimized+"장 압축"+(failed?" · 처리 실패 "+failed+"장 원본 유지":"");
    return {blob,report};
  }

  // Export settings never affect the translation cache.
  async function cache(key, op, value) {
    const db=await new Promise((resolve,reject)=>{
      const req=indexedDB.open("oneaigen-epub-ko",1);
      req.onupgradeneeded=()=>req.result.createObjectStore("books");
      req.onerror=()=>reject(req.error);
      req.onsuccess=()=>resolve(req.result);
    });
    try {
      return await new Promise((resolve,reject)=>{
        const tx=db.transaction("books",op==="get"?"readonly":"readwrite");
        const store=tx.objectStore("books");
        const req=op==="put"?store.put(value,key):store[op](key);
        tx.oncomplete=()=>resolve(req.result);
        tx.onabort=()=>reject(tx.error);
      });
    } finally { db.close(); }
  }
  const cloud=document.getElementById("ek").dataset.library==="yes";
  const automatic=()=>cloud && el("auto").checked;
  const preset=()=>el("layout").value+"-"+el("images").value;
  const partSize=2*1024*1024;
  const shelfState=text=>{el("shelf-state").textContent=text;};
  let library=[],listVersion=0;
  async function api(action,body) {
    const res=await fetch("/api/epub-library/"+action,{
      method:"POST",headers:{"Content-Type":"application/json","X-EPUB":"1"},
      body:JSON.stringify(body),signal:AbortSignal.timeout(55000),cache:"no-store"
    });
    if(res.ok && action==="read") return res.arrayBuffer();
    const data=await res.json().catch(()=>null);
    if(!res.ok || !data) invalid(data?.error || "비공개 서재에 연결하지 못했습니다.");
    return data;
  }

  async function upload(item,slot,file) {
    const old=item.files[slot];
    if(old?.complete) return item;
    const digest=slot==="source"?book.hash:await hash(await file.arrayBuffer());
    const parts=Math.ceil(file.size/partSize);
    for(let i=old?.digest===digest?old.received:0;i<parts;i++) {
      status((slot==="source"?"원본":"한국어 EPUB")+"을 비공개 서재에 저장 중입니다. "+(i+1)+" / "+parts);
      const data=await new Promise((resolve,reject)=>{
        const reader=new FileReader();
        reader.onerror=()=>reject(reader.error);
        reader.onload=()=>resolve(reader.result.split(",")[1]);
        reader.readAsDataURL(file.slice(i*partSize,(i+1)*partSize));
      });
      item=(await api("write",{job:item.job,slot,index:i,size:file.size,digest,data})).item;
    }
    return item;
  }
  async function fetchFile(item,slot) {
    const f=item.files[slot], parts=[];
    if(!f?.complete) invalid("저장을 마치지 못한 파일입니다. 원본을 다시 선택해 주세요.");
    for(let i=0;i<f.parts;i++) {
      shelfState("파일을 불러오고 있습니다. "+(i+1)+" / "+f.parts);
      parts.push(await api("read",{job:item.job,slot,index:i}));
    }
    const name=slot==="source"?item.info.name:item.info.name.replace(/\.epub$/i,"_한국어.epub");
    const file=new File(parts,name,{type:"application/epub+zip"});
    if(file.size!==f.size || await hash(await file.arrayBuffer())!==f.digest)
      invalid("저장된 파일의 무결성을 확인할 수 없습니다. 다시 받아 주세요.");
    return file;
  }
  async function pushSteps(b,item) {
    while(item.done<b.done.length) {
      item=(await api("append",{job:b.key,start:item.done,rows:b.done.slice(item.done,item.done+20)})).item;
    }
    b.record=item;
    return item;
  }
  async function syncBook(b) {
    if(!b.key) await loadProgress();
    const info={name:b.name,title:b.title.slice(0,512),language:b.language,hash:b.hash,
      count:b.batches.length,settings:b.settings,preset:preset(),japaneseOnly:b.japaneseOnly};
    let {item}=await api("begin",{job:b.key,info});
    if(item.info.hash!==b.hash || item.info.count!==b.batches.length)
      invalid("서재의 원본 또는 번역 분량이 다릅니다. 원본을 확인해 주세요.");
    item=await upload(item,"source",b.file);
    if(item.done) {
      const rows=[];
      while(rows.length<item.done) {
        const page=await api("steps",{job:b.key,start:rows.length});
        if(!page.rows.length) invalid("저장된 번역 일부가 누락되었습니다.");
        rows.push(...page.rows);
      }
      if(!validRows(b,rows)) invalid("저장된 번역을 원본과 연결할 수 없습니다.");
      if(b.done.length>rows.length && JSON.stringify(b.done.slice(0,rows.length))!==JSON.stringify(rows))
        invalid("이 기기와 서재의 번역이 다릅니다. 이 기기의 기록을 백업한 후 지워 주세요.");
      if(rows.length>=b.done.length) {
        b.done=rows;
        try {await cache(b.key,"put",b.done);} catch {}
        saved=true;
      }
    }
    await pushSteps(b,item);
    if(b.done.length) saved=true;
    render();
  }
  function validRows(b,rows) {
    return Array.isArray(rows) && rows.length<=b.batches.length && rows.every((row,i)=>
      Array.isArray(row) && row.length===b.batches[i].length && row.every(t=>typeof t==="string" && t.trim()));
  }
  async function saveNow() {
    if(!book || busy) return;
    clearTimeout(refreshTimer);
    busy=true;render();
    try {
      await syncBook(book);
      if(!book.output && book.done.length===book.batches.length) {
        const {blob}=await exportBook(book);
        setDownload(blob);
      }
      if(book.output) book.record=await upload(book.record,preset(),book.output);
      status("비공개 서재에 저장했습니다. "+book.done.length+" / "+book.batches.length+"회 완료");
    } catch(e) {status(e.message,true);}
    finally {busy=false;render();refreshLibrary();}
  }
  async function restore(item) {
    const file=await fetchFile(item,"source");
    const b=await parse(file,!!item.info.japaneseOnly);
    const {settings,preset:mode}=item.info;
    for(const id of ["style","model"]) {
      if(!Array.from(el(id).options).some(o=>o.value===settings[id])) invalid("이전 모델 또는 문체를 더 이상 사용할 수 없습니다.");
    }
    book=b;release();
    el("auto").checked=true;
    el("jp").checked=b.japaneseOnly;
    el("model").value=settings.model;el("style").value=settings.style;
    el("terms").value=settings.glossary;el("notes").value=settings.notes;
    [el("layout").value,el("images").value]=mode.split("-");
    await loadProgress();
    if(book.key!==item.job) invalid("서재의 설정이 원본과 일치하지 않습니다.");
    await syncBook(book);
    status("서재에서 불러왔습니다. "+book.done.length+" / "+book.batches.length+"회 완료");
    el("drop").scrollIntoView({block:"center"});
  }
  async function shelfAction(action,item,slot) {
    if(busy) return;
    if(action==="remove" && !confirm("이 설정으로 저장한 원본, 번역본과 진행 기록을 서재와 이 브라우저에서 삭제할까요? 다른 기기의 로컬 기록은 남습니다.")) return;
    clearTimeout(refreshTimer);
    busy=true;render();
    try {
      if(action==="remove") {
        await api("remove",{job:item.job});
        if(book?.key===item.job) {release();book=null;status("서재에서 삭제했습니다.");}
        await cache(item.job,"delete").catch(()=>{});
        await cache("repair:"+item.job,"delete").catch(()=>{});
        await refreshLibrary();
      } else if(action==="open") {
        await restore(item);shelfState("저장된 설정과 진행 기록을 불러왔습니다.");
      } else {
        const file=await fetchFile(item,slot);
        const link=document.createElement("a");
        link.href=URL.createObjectURL(file);link.download=file.name;link.click();
        setTimeout(()=>URL.revokeObjectURL(link.href),60000);
        shelfState("파일 확인을 마치고 다운로드를 시작했습니다.");
      }
    } catch(e) {shelfState(e.message);status(e.message,true);}
    finally {busy=false;render();}
  }
  function optionName(id,value) {
    return Array.from(el(id).options).find(o=>o.value===value)?.text.split(" · ")[0] || value;
  }
  function drawLibrary() {
    el("books").replaceChildren();
    for(const item of library) {
      const {info,files,done}=item, s=info.settings;
      const entry=document.createElement("article"), meta=document.createElement("div"), links=document.createElement("div");
      entry.className="ek-entry";links.className="ek-links";
      const title=document.createElement("strong"), details=document.createElement("small");
      title.textContent=info.title;
      details.textContent=[info.language,optionName("model",s.model),optionName("style",s.style),
        files.source?.complete?(done===info.count?"번역 완료":done+" / "+info.count+"회"):"원본 저장 미완료",
        new Date(item.updated).toLocaleString("ko-KR")].join(" · ");
      meta.append(title,details);
      function button(label,action,slot) {
        const btn=document.createElement("button");
        btn.type="button";btn.textContent=label;btn.className="ek-"+action;btn.disabled=busy;
        btn.onclick=()=>shelfAction(action,item,typeof slot==="function"?slot():slot);
        links.append(btn);
      }
      if(files.source?.complete) {
        button(done===info.count?"열기":"이어가기","open");
        button("원본","download","source");
      }
      const outputs=Object.keys(files).filter(k=>k!=="source" && files[k].complete);
      if(outputs.length) {
        const select=document.createElement("select");select.setAttribute("aria-label","번역본 선택");
        for(const mode of outputs) {
          const [layout,images]=mode.split("-");
          select.add(new Option((layout==="horizontal"?"가로":"원본 방향")+" / "+
            optionName("images",images)+" / "+formatSize(files[mode].size),mode));
        }
        if(outputs.includes(info.preset))select.value=info.preset;
        links.append(select);
        button("번역본","download",()=>select.value);
      }
      button("삭제","remove");
      entry.append(meta,links);el("books").append(entry);
    }
  }
  async function refreshLibrary(more=false) {
    if(!cloud)return;
    const version=++listVersion;
    try {
      const data=await api("list",{offset:more?library.length:0});
      if(version!==listVersion)return;
      library=more?library.concat(data.items):data.items;
      el("more").hidden=!data.more;
      drawLibrary();
      shelfState(library.length?"최근 저장 순 · "+library.length+"건 표시":"아직 보관한 책이 없습니다.");
    } catch(e) {if(version===listVersion)shelfState(e.message);}
  }
  function status(s,error=false) {
    el("status").textContent=s;
    el("status").classList.toggle("error",error);
  }
  function render() {
    const count=book?.batches.length || 0, done=book?.done.length || 0;
    el("auto").disabled=busy;
    el("jp").disabled=busy || (!!done && !saved);
    el("archive").disabled=busy || !book;
    for(const node of el("shelf").querySelectorAll("button,select")) node.disabled=busy;
    el("drop").disabled=el("file").disabled=busy;
    for(const id of ["terms","notes","model","style"]) el(id).disabled=busy || (!!done && !saved);
    el("layout").disabled=el("images").disabled=busy;
    el("notes-box").hidden=el("style").value==="legacy";
    const plan=pending(book);
    el("repair").hidden=!plan || busy;
    if(plan) {
      const missing=plan.parts.filter(p=>!p.ko).length;
      el("repair").textContent="이번 묶음에서 "+(plan.parts.length-missing)+"개를 "+(plan.temporary?"현재 탭":"이 브라우저")+
        "에 보관했습니다. 남은 "+missing+"개만 최대 "+Math.ceil(missing/plan.limit)+"회에 나눠 요청합니다. API 요금이 발생합니다.";
    }
    el("preview").hidden=(!!done && !plan) || busy;
    el("preview").textContent=plan?"문제 부분만 다시 번역":"첫 부분만 번역";
    el("start").hidden=!!url || busy;
    el("preview").disabled=el("start").disabled=!book || (!ready && done<count);
    el("start").textContent=done && done===count?"번역본 다시 만들기 · 무료":done || plan?"이어서 전체 번역":"전체 번역";
    el("stop").hidden=!busy || !book || done===count;
    el("stop").disabled=stopping;
    el("clear").hidden=busy || (!done && !plan);
    el("save").hidden=!url;
    el("progress").max=count||1; el("progress").value=done;
    el("chars").textContent=book?book.units.reduce((s,t)=>s+t.length,0).toLocaleString():"—";
    const extra=plan?Math.ceil(plan.parts.filter(p=>!p.ko).length/plan.limit)-1:0;
    el("count").textContent=count?(count-done+extra).toLocaleString()+"회":"—";
    el("sample").hidden=!book;
    el("ja").textContent=book?.batches[0].slice(0,8).join("\n").slice(0,440)||"";
    el("ko").textContent=book?.done[0]?.slice(0,8).join("\n").slice(0,440)||"첫 부분을 번역하면 여기에 표시됩니다.";
    el("compare").hidden=!book?.comparison || book.comparison.key===book.key;
    if(!el("compare").hidden) {
      el("previous-label").textContent=book.comparison.label;
      el("previous").textContent=book.comparison.text;
    }
    el("name").textContent=book?.title||"EPUB 파일 선택";
    el("info").textContent=book?book.name+" · 다른 책 선택":"여기에 끌어다 놓아도 됩니다";
    el("language").textContent=el("jp").checked?"이전 일본어 방식 → 한국어":
      book && book.language!=="자동 감지" ? "도서 표기 "+book.language+" → 한국어" : "자동 감지 → 한국어";
  }
  function release() {
    if(book) book.output=null;
    if(url) URL.revokeObjectURL(url);
    url=null;el("save").removeAttribute("href");
  }
  async function loadProgress() {
    const b=book;
    const request=++revision;
    release();b.done=[];b.repair=null;saved=false;
    const style=el("style").value, model=modelSelect.value, glossary=el("terms").value.trim();
    const notes=style==="legacy"?"":el("notes").value.trim();
    b.settings={model,style,glossary,notes};
    b.label=modelSelect.selectedOptions[0].text+" / "+el("style").selectedOptions[0].text;
    const identity=b.japaneseOnly || b.units.every(t=>japanese.test(t))?
      (style==="legacy"?["ko1",b.hash,glossary,model]:["ko2",b.hash,glossary,model,style,notes]):
      ["ko3",b.hash,glossary,model,style,notes];
    const key=await hash(encoder.encode(JSON.stringify(identity)));
    try {
      const [prev,repair]=await Promise.all([cache(key,"get"),cache("repair:"+key,"get")]);
      if(b!==book || request!==revision) return;
      b.key=key;
      if (validRows(b,prev)) {
        b.done=prev;saved=true;
      }
      if(validPlan(b,repair))b.repair=repair;
    } catch {
      if(b!==book || request!==revision) return;
      b.key=key;
      status("브라우저 저장소에 접근할 수 없어 이 탭에서만 이어갈 수 있습니다.");return;
    }
    status(b.done.length?"저장된 번역 "+b.done.length+" / "+b.batches.length+"회를 불러왔습니다.":"번역할 준비가 됐습니다. 미리보기로 문체를 확인해 보세요.");
  }
  async function openFile(file) {
    if(!file || busy) return;
    clearTimeout(refreshTimer);
    busy=true;release();book=null;render();status("EPUB에서 번역할 본문을 찾고 있습니다.");
    try {book=await parse(file,el("jp").checked);await loadProgress();}
    catch(e){book=null;status(/[가-힣]/.test(e.message)?e.message:"EPUB을 읽을 수 없습니다. 파일이 손상됐거나 지원하지 않는 형식입니다.",true);}
    finally {busy=false;render();}
  }
  function setDownload(blob) {
    if(url) URL.revokeObjectURL(url);
    book.output=blob;
    url=URL.createObjectURL(blob);el("save").href=url;
    el("save").download=book.name.replace(/\.epub$/i,"_한국어.epub");
  }
  // A partial batch is local to this browser. Only complete, ordered batches reach the library.
  function pending(b) {
    return b?.repair?.index===b?.done.length && b?.repair ? b.repair : null;
  }
  function validPlan(b,p) {
    const texts=b.batches[b.done.length];
    if(!p || p.index!==b.done.length || !texts || !Array.isArray(p.parts) ||
       !Number.isInteger(p.limit) || p.limit<1 || p.limit>48) return false;
    let id=0, offset=0;
    for(const part of p.parts) {
      if(!part || part.id!==id || !texts[id] || part.from!==offset || !Number.isInteger(part.to) ||
         part.to<=offset || part.to>texts[id].length ||
         !(part.ko===null || (typeof part.ko==="string" && part.ko.trim()))) return false;
      offset=part.to;
      if(offset===texts[id].length) {id++;offset=0;}
    }
    return id===texts.length;
  }
  function shorten(plan,requested,texts) {
    if(requested.length>1) {
      plan.limit=Math.ceil(requested.length/2);
      return;
    }
    const part=requested[0], source=texts[part.id].slice(part.from,part.to);
    if(source.length<100) return;
    const middle=Math.floor(source.length/2);
    let cut=middle;
    for(let distance=0;distance<=middle/2;distance++) {
      const at=[middle-distance,middle+distance].find(i=>/[。！？.!?\s]/u.test(source[i-1]));
      if(at) {cut=at;break;}
    }
    if(/[\ud800-\udbff]/.test(source[cut-1])) --cut;
    if(!source.slice(0,cut).trim() || !source.slice(cut).trim()) return;
    cut+=part.from;
    plan.limit=1;
    plan.parts.splice(plan.parts.indexOf(part),1,{...part,to:cut},{...part,from:cut});
  }
  async function translateBatch(b) {
    const index=b.done.length, original=b.batches[index];
    const plan=pending(b) || {index,limit:48,parts:original.map((s,id)=>({id,from:0,to:s.length,ko:null}))};
    while(plan.parts.some(p=>!p.ko)) {
      if(stopping) return null;
      const requested=plan.parts.filter(p=>!p.ko).slice(0,plan.limit);
      const texts=requested.map(p=>original[p.id].slice(p.from,p.to));
      const context=plan.parts.slice(0,plan.parts.indexOf(requested[0])).filter(p=>p.ko).map(p=>p.ko);
      const previous=b.settings.style==="legacy"?"":Array.from([...(b.done[index-1]||[]),...context].join("\n")).slice(-400).join("");
      status((index+1)+" / "+b.batches.length+"번째 묶음 · "+texts.length+"개 번역 중입니다. 탭을 열어 두세요.");
      let response,data;
      try {
        response=await fetch("/api/epub-translate",{
          method:"POST",headers:{"Content-Type":"application/json","X-EPUB":"1"},
          body:JSON.stringify({texts,...b.settings,previous,batch:index+1}),signal:AbortSignal.timeout(105000)
        });
        data=await response.json().catch(()=>({}));
      } catch(e) {
        invalid(e.name==="TimeoutError"?"브라우저가 105초 동안 응답을 받지 못했습니다.":"네트워크가 끊겼습니다. 연결을 확인해 주세요.");
      }
      const rows=response.ok?data?.translations:data?.partial;
      const valid=Array.isArray(rows) && rows.length===texts.length &&
        rows.every(t=>(!response.ok && t===null) || (typeof t==="string" && t.trim()));
      if(!valid) invalid(data?.error || "번역 응답을 읽지 못했습니다. HTTP "+response.status);
      requested.forEach((part,i)=>{part.ko=rows[i];});
      if(!response.ok && data.split) shorten(plan,requested,original);
      if(plan.parts.some(p=>!p.ko)) {
        b.repair=plan;
        try {await cache("repair:"+b.key,"put",plan);} catch {plan.temporary=true;}
      }
      if(!response.ok) invalid(data.error);
    }
    const complete=original.map(()=>"");
    for(const part of plan.parts) complete[part.id]+=part.ko;
    return complete;
  }
  async function run(sample) {
    if(!book||busy)return;
    clearTimeout(refreshTimer);
    busy=true;stopping=false;render();
    try {
      if (!book.key) await loadProgress();
      if(automatic()) {
        status("비공개 서재에서 이전 번역을 확인하고 원본을 저장합니다.");
        await syncBook(book);
      }
      while(book.done.length<book.batches.length && !stopping && (!sample || !book.done.length || pending(book))) {
        const translations=await translateBatch(book);
        if(!translations)break;
        book.done.push(translations);
        try {await cache(book.key,"put",book.done);saved=true;} catch {saved=false;}
        if(book.repair) {
          book.repair=null;
          if(saved)await cache("repair:"+book.key,"delete").catch(()=>{});
        }
        if(automatic()) {
          await pushSteps(book,book.record);
          saved=true;
        }
        render();
        if(sample) break;
      }
      if(book.done.length===book.batches.length) {
        status("한국어 EPUB을 만들고 있습니다.");
        const {blob,report}=await exportBook(book);
        setDownload(blob);
        if(automatic()) book.record=await upload(book.record,preset(),blob);
        status("원본 "+formatSize(book.size)+" → 번역본 "+formatSize(blob.size)+" · "+report+(automatic()?" · 서재 저장 완료":""));
      } else status(book.done.length+" / "+book.batches.length+"회 완료. "+(saved?"같은 책과 번역 설정으로 이어갈 수 있습니다.":"이 탭에서만 이어갈 수 있습니다."));
    } catch(e) {
      const kept=book.done.length?" 완료한 "+book.done.length+"개 묶음"+(saved?"은 보관 중입니다.":"은 이 탭에만 있습니다."):"";
      const retry=automatic() && (book.output || book.record?.done<book.done.length)?" ‘지금 서재에 저장’으로 다시 저장할 수 있습니다.":"";
      status(e.message+kept+retry,true);
    }
    finally {busy=false;stopping=false;render();if(automatic())refreshLibrary();}
  }
  el("drop").onclick=()=>el("file").click();
  el("jp").onchange=()=>{if(book)openFile(book.file);else render();};
  el("file").onchange=e=>{openFile(e.target.files[0]);e.target.value="";};
  el("drop").ondragover=e=>{e.preventDefault();el("drop").classList.add("over");};
  el("drop").ondragleave=()=>el("drop").classList.remove("over");
  el("drop").ondrop=e=>{e.preventDefault();el("drop").classList.remove("over");openFile(e.dataTransfer.files[0]);};
  let refreshTimer, revision=0;
  function changeTranslation() {
    if(!book||busy)return;
    clearTimeout(refreshTimer);
    ++revision;
    if(book.done.length)
      book.comparison={key:book.key,label:"직전 번역 · "+book.label,text:el("ko").textContent};
    release();
    book.done=[];
    book.repair=null;
    book.key=null;
    render();
    status("같은 설정으로 저장한 번역을 확인하고 있습니다.");
  }
  el("terms").oninput=el("notes").oninput=()=>{
    if(!book||busy)return;
    changeTranslation();
    refreshTimer=setTimeout(async()=>{ await loadProgress();render(); },350);
  };
  for (const id of preferences) el(id).onchange=async()=>{
    if(busy) return;
    try { localStorage.setItem("epub-ko-"+id,el(id).value); } catch {}
    if(!book) { render();return; }
    if(id==="layout" || id==="images") {
      release();render();
      if(book.done.length===book.batches.length) status("번역본을 다시 만들면 새 설정이 적용됩니다. 추가 API 요청은 없습니다.");
      return;
    }
    changeTranslation();
    busy=true;render();
    try { await loadProgress(); }
    finally {busy=false;render();}
  };
  el("preview").onclick=()=>run(true);
  el("start").onclick=()=>run(false);
  el("stop").onclick=()=>{stopping=true;status("현재 요청을 마친 뒤 멈춥니다.");render();};
  el("clear").onclick=async()=>{
    if(busy||!book||!confirm("이 기기에 저장된 진행 기록을 지울까요? 비공개 서재에 저장된 파일과 기록은 유지됩니다."))return;
    busy=true;render();
    try {await cache(book.key,"delete");await cache("repair:"+book.key,"delete");release();book.done=[];book.repair=null;book.comparison=null;saved=false;status("이 브라우저의 진행 기록을 지웠습니다.");}
    catch {status("브라우저 저장소에서 지우지 못했습니다.",true);}
    finally {busy=false;render();}
  };
  el("shelf").hidden=el("sync").hidden=!cloud;
  el("archive").onclick=saveNow;
  el("refresh").onclick=()=>refreshLibrary();
  el("more").onclick=()=>refreshLibrary(true);
  refreshLibrary();
  render();
})();
