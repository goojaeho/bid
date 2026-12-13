(() => {
  "use strict";
  const el = id => document.getElementById("ek-" + id);
  const ready = document.getElementById("ek").dataset.ready === "yes";
  const xmlNS = "http://www.w3.org/XML/1998/namespace";
  const japanese = /[\p{Script=Hiragana}\p{Script=Katakana}\p{Script=Han}]/u;
  const invalid = msg => { throw new Error(msg); };
  const nodes = (doc, tag) => Array.from(doc.getElementsByTagNameNS("*", tag));
  const first = (doc, tag) => nodes(doc, tag)[0];
  const encoder = new TextEncoder();
  const hash = async data => Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", data)),
    n => n.toString(16).padStart(2, "0")).join("");
  let book, busy = false, stopping = false, url, saved = false;
  el("warning").hidden = ready;

  function resource(base, href) {
    if (!href || /^(?:[a-z][a-z0-9+.-]*:|\/\/)/i.test(href)) invalid("외부 문서가 포함된 EPUB입니다.");
    const path = decodeURIComponent(new URL(href, "https://epub.invalid/" +
      base.split("/").map(encodeURIComponent).join("/")).pathname.slice(1));
    if (path.split("/").includes("..") || path.includes("\\")) invalid("책 내부의 파일 경로가 올바르지 않습니다.");
    return path;
  }

  async function parse(file) {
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
    const title = first(opf, "title")?.textContent?.trim() || file.name;
    const manifest = new Map(nodes(opf,"item").map(item => [item.getAttribute("id"),item]));
    const spine = first(opf, "spine");
    if (!spine) invalid("읽기 순서가 없는 EPUB입니다.");
    const ordered = new Set([...nodes(spine,"itemref").map(r => manifest.get(r.getAttribute("idref"))), ...manifest.values()]);
    const docs = new Map(), targets = [], units = [];
    function collect(node) {
      const source = node.nodeValue;
      if (!japanese.test(source)) return;
      const parts = [];
      let rest = source.trim();
      while (rest.length > 1800) {
        const cut = rest.slice(0,1800).search(/[。！？\n][^。！？\n]*$/u);
        let end = cut >= 700 ? cut+1 : 1800;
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
        if (e===doc.documentElement || /^ja\b/i.test(e.getAttributeNS(xmlNS,"lang"))) e.setAttributeNS(xmlNS,"xml:lang","ko");
        if (/^ja\b/i.test(e.getAttribute("lang"))) e.setAttribute("lang","ko");
      }
    }
    if (!units.length) invalid("번역할 일본어 본문이 없습니다. 이미지로 된 책은 지원하지 않습니다.");
    for (const n of [...extra,...nodes(opf,"title")]) scan(n);
    const languages = nodes(opf,"language");
    for (const n of languages) if (/^ja\b/i.test(n.textContent.trim())) n.textContent="ko";
    if (!languages.some(n => /^ko\b/i.test(n.textContent.trim()))) {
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
    return {zip,docs,targets,batches,units,title,name:file.name,hash:await hash(bytes),done:[]};
  }

  async function exportBook(b) {
    const translated = b.done.flat();
    if (translated.length!==b.units.length) invalid("번역되지 않은 내용이 있습니다.");
    for (const {node,before,after,start,length} of b.targets)
      node.nodeValue=before+translated.slice(start,start+length).join("")+after;
    const out=new JSZip();
    out.file("mimetype","application/epub+zip",{compression:"STORE"});
    for(const file of Object.values(b.zip.files)) {
      if (file.dir || file.name==="mimetype") continue;
      const doc=b.docs.get(file.name);
      const content=doc ? '<?xml version="1.0" encoding="UTF-8"?>\n'+new XMLSerializer().serializeToString(doc)
                        : await file.async("uint8array");
      out.file(file.name,content,{createFolders:false,compression:doc?"DEFLATE":"STORE"});
    }
    return out.generateAsync({type:"blob",mimeType:"application/epub+zip"});
  }

  // Only translation output is saved. A different file, glossary or model starts a fresh run.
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
  function status(s,error=false) {
    el("status").textContent=s;
    el("status").classList.toggle("error",error);
  }
  function render() {
    const count=book?.batches.length || 0, done=book?.done.length || 0;
    el("drop").disabled=el("file").disabled=busy;
    el("terms").disabled=busy || (!!done && !saved);
    el("preview").hidden=!!done || busy;
    el("start").hidden=!!url || busy;
    el("preview").disabled=el("start").disabled=!book || (!ready && done<count);
    el("start").textContent=done && done===count?"번역본 다시 만들기":done?"이어서 전체 번역":"전체 번역";
    el("stop").hidden=!busy || !book || done===count;
    el("stop").disabled=stopping;
    el("clear").hidden=busy || !done;
    el("save").hidden=!url;
    el("progress").max=count||1; el("progress").value=done;
    el("chars").textContent=book?book.units.reduce((s,t)=>s+t.length,0).toLocaleString():"—";
    el("count").textContent=count?count.toLocaleString()+"회":"—";
    el("sample").hidden=!book;
    el("ja").textContent=book?.batches[0].slice(0,8).join("\n").slice(0,440)||"";
    el("ko").textContent=book?.done[0]?.slice(0,8).join("\n").slice(0,440)||"첫 부분을 번역하면 여기에 표시됩니다.";
    el("name").textContent=book?.title||"EPUB 파일 선택";
    el("info").textContent=book?book.name+" · 다른 책 선택":"여기에 끌어다 놓아도 됩니다";
  }
  function release() {
    if(url) URL.revokeObjectURL(url);
    url=null;el("save").removeAttribute("href");
  }
  async function loadProgress() {
    const b=book;
    release();b.done=[];saved=false;
    b.terms=el("terms").value.trim();
    b.key=await hash(encoder.encode(JSON.stringify(["ko1",b.hash,b.terms,el("model").textContent])));
    try {
      const prev=await cache(b.key,"get");
      if (Array.isArray(prev) && prev.length<=b.batches.length && prev.every((row,i)=>
        Array.isArray(row) && row.length===b.batches[i].length && row.every(t=>typeof t==="string" && t.trim()))) {
        b.done=prev;saved=true;
      }
    } catch { status("브라우저 저장소에 접근할 수 없어 이 탭에서만 이어갈 수 있습니다.");return; }
    status(b.done.length?"저장된 번역 "+b.done.length+" / "+b.batches.length+"회를 불러왔습니다.":"번역할 준비가 됐습니다. 미리보기로 문체를 확인해 보세요.");
  }
  async function openFile(file) {
    if(!file || busy) return;
    busy=true;release();book=null;render();status("EPUB에서 일본어 본문을 찾고 있습니다.");
    try {book=await parse(file);await loadProgress();}
    catch(e){book=null;status(/[가-힣]/.test(e.message)?e.message:"EPUB을 읽을 수 없습니다. 파일이 손상됐거나 지원하지 않는 형식입니다.",true);}
    finally {busy=false;render();}
  }
  async function run(sample) {
    if(!book||busy)return;
    busy=true;stopping=false;render();
    try {
      if (book.terms!==el("terms").value.trim()) await loadProgress();
      while(book.done.length<book.batches.length && !stopping && (!sample || !book.done.length)) {
        const i=book.done.length, texts=book.batches[i];
        status((i+1)+" / "+book.batches.length+"번째 요청을 번역 중입니다. 이 탭을 열어 두세요.");
        const response=await fetch("/api/epub-translate",{
          method:"POST",headers:{"Content-Type":"application/json","X-EPUB":"1"},
          body:JSON.stringify({texts,glossary:book.terms}),signal:AbortSignal.timeout(105000)
        });
        const data=await response.json().catch(()=>({}));
        if(!response.ok)invalid(data.error||"서버 응답을 확인할 수 없습니다. 잠시 후 다시 시도해 주세요.");
        if(!Array.isArray(data.translations)||data.translations.length!==texts.length||
           !data.translations.every(t=>typeof t==="string"&&t.trim()))invalid("번역 일부가 누락되었습니다.");
        book.done.push(data.translations);
        try {await cache(book.key,"put",book.done);saved=true;} catch {saved=false;}
        render();
        if(sample) break;
      }
      if(book.done.length===book.batches.length) {
        status("한국어 EPUB을 만들고 있습니다.");
        const blob=await exportBook(book);
        url=URL.createObjectURL(blob);el("save").href=url;
        el("save").download=book.name.replace(/\.epub$/i,"_한국어.epub");
        status("번역이 완료됐습니다. 한국어 파일을 저장해 주세요.");
      } else status(book.done.length+" / "+book.batches.length+"회 완료. "+(saved?"같은 책과 용어집으로 이어갈 수 있습니다.":"이 탭에서만 이어갈 수 있습니다."));
    } catch(e) {status(e.message+" 완료한 요청 "+book.done.length+"회"+(saved?"를 저장했습니다.":"는 이 탭에 남아 있습니다."),true);}
    finally {busy=false;stopping=false;render();}
  }
  el("drop").onclick=()=>el("file").click();
  el("file").onchange=e=>{openFile(e.target.files[0]);e.target.value="";};
  el("drop").ondragover=e=>{e.preventDefault();el("drop").classList.add("over");};
  el("drop").ondragleave=()=>el("drop").classList.remove("over");
  el("drop").ondrop=e=>{e.preventDefault();el("drop").classList.remove("over");openFile(e.dataTransfer.files[0]);};
  el("terms").oninput=()=>{
    if(!book||busy)return;
    release();
    book.done=[];
    book.terms=null;
    render();
    status("용어를 반영해 번역합니다. 이전 작업이 있으면 그다음부터 이어집니다.");
  };
  el("preview").onclick=()=>run(true);
  el("start").onclick=()=>run(false);
  el("stop").onclick=()=>{stopping=true;status("현재 요청을 마친 뒤 멈춥니다.");render();};
  el("clear").onclick=async()=>{
    if(busy||!book||!confirm("이 책과 현재 용어집에 저장된 번역을 지울까요?"))return;
    busy=true;render();
    try {await cache(book.key,"delete");release();book.done=[];saved=false;status("저장된 번역을 지웠습니다.");}
    catch {status("브라우저 저장소에서 지우지 못했습니다.",true);}
    finally {busy=false;render();}
  };
  render();
})();
