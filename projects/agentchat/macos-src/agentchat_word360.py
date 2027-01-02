"""Conservative OOXML annotations and exact, opt-in replacements on fresh copies."""
from io import BytesIO
from pathlib import Path
import json
import base64
import hashlib
import re
import secrets
import os
import time
from xml.dom import minidom
from xml.parsers.expat import ExpatError
from zipfile import ZipFile, ZIP_DEFLATED, BadZipFile

from agentchat_artifacts import ArtifactError, revision_of
from agentchat_comparison import extract
from agentchat_evidence_review import _enabled, _hash, _text, _current, _latest, _active, _edge
from agentchat_review360 import save, STALE, config, table
from agentchat_suggestions import _inventory

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
REL = "word/_rels/document.xml.rels"
MAIN = "word/document.xml"
CT = "[Content_Types].xml"
COMMENTS = "word/comments.xml"


def _doc(store, rid, vid):
    art = store.artifacts
    aid, did, rel, _, suffix, _ = art._version(rid, vid)
    if suffix != ".docx" or did == "@delivery" or _current(store,rid,aid) != vid:
        raise ArtifactError("请选择已登记的当前 DOCX 版本", 409)
    if art.working_status(rid,vid)["state"] != "same":
        raise ArtifactError(STALE, 409)
    return aid, revision_of(store.conn,vid), art.file(rid,vid), art._workspace_file(rid,did,rel)[0]


def _parse(raw):
    if re.search(rb"<!DOCTYPE|<!ENTITY", raw.replace(b"\x00", b""), re.I):
        raise ValueError("含文档类型声明")
    return minidom.parseString(raw)


def _children(node, name):
    return [x for x in node.childNodes if x.namespaceURI == W and x.localName == name]


def _positions(xml):
    body = xml.getElementsByTagNameNS(W, "body")[0]
    loc, p, t = {}, 0, 0
    for child in body.childNodes:
        if child.namespaceURI != W:
            continue
        if child.localName == "p":
            p += 1
            loc[f"P{p}"] = child
        if child.localName == "tbl":
            t += 1
            for i, row in enumerate(_children(child,"tr"),1):
                for j, cell in enumerate(_children(row,"tc"),1):
                    paras = _children(cell, "p")
                    if len(paras) == 1:
                        loc[f"T{t}R{i}C{j}"] = paras[0]
    return loc


def _package(path, edits, mode):
    """Preserve namespaces and all unrelated ZIP parts. Reject unknown structures."""
    with ZipFile(path) as z:
        names = z.namelist()
        if (len(names)>512 or len(set(n.casefold() for n in names)) != len(names)
                or sum(x.file_size for x in z.infolist()) > 32*1024*1024
                or any(x.file_size > 8*1024*1024 for x in z.infolist())
                or any(re.search("comments|_xmlsignatures|vbaproject|activex|embeddings",n,re.I) for n in names)):
            raise ValueError("存在批注、签名、嵌入对象或超出处理范围")
        parts = {n:z.read(n) for n in names}
    xml = _parse(parts[MAIN])
    types = _parse(parts[CT])
    if xml.documentElement.getAttribute("xmlns:w") != W:
        raise ValueError("非标准 Word 正文")
    if any(xml.getElementsByTagNameNS(W, k) for k in
           ("commentRangeStart","commentReference","fldSimple","fldChar","sdt","vMerge","hMerge","gridSpan","ins","del")):
        raise ValueError("含复杂域、合并单元格或修订")
    loc = _positions(xml)
    comments = _parse(f'<w:comments xmlns:w="{W}"/>'.encode())
    for i, edit in enumerate(edits):
        para = loc.get(edit["key"])
        if para is None or any(n.nodeType==1 and n.tagName not in ("w:pPr","w:r") for n in para.childNodes):
            raise ValueError("只支持普通段落或单段落简单单元格")
        runs = _children(para,"r")
        if any(n.nodeType==1 and n.tagName not in ("w:rPr","w:t") for r in runs for n in r.childNodes):
            raise ValueError("包含非普通文本")
        texts = [n for r in runs for n in _children(r,"t")]
        raw = "".join(x.data for n in texts for x in n.childNodes if x.nodeType==3)
        if not texts or raw != edit["before"]:
            raise ValueError("原文定位不唯一")
        if mode == "apply":
            if len(texts) != 1 or "\n" in edit["after"]:
                raise ValueError("跨格式或多行替换需人工修订")
            n = texts[0]
            while n.firstChild:
                n.removeChild(n.firstChild)
            n.appendChild(xml.createTextNode(edit["after"]))
            continue
        def marker(tag):
            node = xml.createElementNS(W,"w:"+tag)
            node.setAttributeNS(W,"w:id",str(i))
            return node
        para.insertBefore(marker("commentRangeStart"), runs[0])
        para.appendChild(marker("commentRangeEnd"))
        para.appendChild(xml.createElementNS(W,"w:r")).appendChild(marker("commentReference"))
        comment = comments.createElementNS(W,"w:comment")
        comment.setAttributeNS(W,"w:id",str(i))
        comment.setAttributeNS(W,"w:author","AgentChat")
        comments.documentElement.appendChild(comment)
        for title, key in (("原句","before"), ("建议","after"), ("理由","reason"), ("依据","basis")):
            node = comment
            for tag in ("p","r","t"):
                node = node.appendChild(comments.createElementNS(W, "w:"+tag))
            node.appendChild(comments.createTextNode(title+"　"+edit[key]))
    if mode == "comments":
        rels = _parse(parts.get(REL, b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>'))
        for dom, tag, attrs in (
            (rels,"Relationship",{"Id":"rIdAC"+secrets.token_hex(8), "Type":R+"/comments", "Target":"comments.xml"}),
            (types,"Override",{"PartName":"/"+COMMENTS,"ContentType":"application/vnd.openxmlformats-officedocument.wordprocessingml.comments+xml"})):
            root = dom.documentElement
            if b"comments" in dom.toxml(encoding="utf-8").lower():
                raise ValueError("已有批注关系")
            child = dom.createElementNS(root.namespaceURI, (root.prefix+":" if root.prefix else "")+tag)
            for k,v in attrs.items():
                child.setAttribute(k,v)
            root.appendChild(child)
        parts[CT], parts[REL], parts[COMMENTS] = (x.toxml(encoding="utf-8") for x in (types,rels,comments))
    parts[MAIN] = xml.toxml(encoding="utf-8")
    _parse(parts[MAIN])
    output = BytesIO()
    with ZipFile(output,"w",ZIP_DEFLATED) as z:
        for name, data in parts.items():
            z.writestr(name,data)
    return output.getvalue()


def _impact(store, rid, aid, keys):
    links = [x for x in _latest(store,rid) if _active(x)]
    positions = {(aid,k) for k in keys}
    affected = []
    while True:
        more = [x for x in links if _edge(x)[0] in positions and _edge(x)[1] not in positions]
        if not more:
            break
        for x in more:
            positions.add(_edge(x)[1])
            affected.append(dict(field=x["field"], file=x["target"]["file"], key=x["target"]["key"],
                                 artifactId=x["target"]["artifactId"], versionId=x["target"]["versionId"]))


    # A table identifies further *possible* impacts even for unlinked positions.
    # Never apply text changes to them without a separate review of each target.
    settings = config(store.conn,rid)
    if settings and aid in settings["files"]:
        for row in table(store,rid)["rows"]:
            if not any(x["artifactId"]==aid and any(h["key"] in keys for h in x["hits"]) for x in row["cells"]):
                continue
            for x in row["cells"]:
                if x["artifactId"]==aid or x["author"]:
                    continue
                for h in x["hits"]:
                    if (x["artifactId"],h["key"]) not in positions:
                        affected.append(dict(field=row["field"],file=x["file"],key=h["key"],versionId=x["versionId"],
                                             artifactId=x["artifactId"],candidate=True,quote=h["quote"][:200]))
                if x["problem"]:
                    affected.append(dict(field=row["field"],file=x["file"],key="待定位",versionId=x["versionId"],
                                         artifactId=x["artifactId"],candidate=True,quote=x["problem"]))
    return affected


def _destination(store, rid, body, original):
    did = body.get("outputDir", "")
    if did == "":
        return original.parent
    d = next((d for d in store.dirs(rid) if d["id"] == did), None)
    if not d:
        raise ArtifactError("保存目录未授权或已解绑，请重新预览",409)
    folder = Path(d["path"])
    if (not folder.is_absolute() or not folder.is_dir() or folder.is_symlink()
            or getattr(folder.lstat(),"st_file_attributes",0) & 1024
            or folder.resolve(strict=True) != folder):
        raise ArtifactError("请选择可用的项目目录，不能使用链接或重解析点",409)
    return folder


def word(store, rid, body):
    with store.write_transaction() as c:
        _enabled(store)
        vid = _text(body,"versionId",80)
        aid, rev, blob, original = _doc(store,rid,vid)
        items, _, warnings = extract(blob)
        if body["action"] == "wordCheck":
            seq = body.get("seq")
            if type(seq) != int or not 0 < seq < 2**63:
                raise ArtifactError("请选择历史修改清单")
            row = c.execute("SELECT data FROM review360_events WHERE room=? AND seq=? AND kind='word'",(rid,seq)).fetchone()
            if not row:
                raise ArtifactError("修改记录不存在",404)
            old = json.loads(row[0])
            if rev <= old["revision"] or old["versionId"] == vid:
                raise ArtifactError("请先登记新稿，再选择新版本核对",409)
            checks = []
            for e in old["edits"]:
                actual = items.get(e["key"],("",""))[1]
                status = ("待人工定位" if warnings or not actual else "原位置已修改" if actual==e["after"]
                          else "仍是原句" if actual==e["before"] else "内容不同，待复核")
                checks.append(dict(key=e["key"], status=status, expected=e["after"], actual=actual[:2000]))
            save(c,rid,"wordCheck",str(seq),dict(versionId=vid,revision=rev,checks=checks))
            return dict(checks=checks, warnings=warnings)
        if rev != body.get("revision"):
            raise ArtifactError(STALE,409)
        raw = body.get("edits")
        mode = body.get("mode")
        if mode not in ("apply","comments") or not isinstance(raw,list) or not 1 <= len(raw) <= 30:
            raise ArtifactError("请选择 1 至 30 项修改以及输出类型")
        edits = []
        for x in raw:
            if not isinstance(x,dict):
                raise ArtifactError("修改项无效")
            e = {k:_text(x,k,n) for k,n in (("key",160),("after",2000),("reason",500),("basis",500))}
            if any(e["key"]==y["key"] for y in edits) or any(re.search(r"[\x00-\x08\x0b-\x1f]",v) for v in e.values()):
                raise ArtifactError("位置重复或文字包含控制字符")
            e["before"] = items.get(e["key"], ("",""))[1]
            if e["before"] == e["after"]:
                raise ArtifactError("建议与原句完全相同")
            if not e["before"].strip() or len(e["before"]) > 2000:
                warnings.append("无可核实的短原句，请手动定位")
                e["before"] = e["before"][:2000]
            edits.append(e)
        output = None
        if not warnings:
            try:
                output = _package(blob,edits,mode)
            except (ValueError,KeyError,IndexError,ExpatError,BadZipFile,RuntimeError,LookupError,NotImplementedError):
                warnings.append("文档结构、格式或位置不支持安全写入，请按清单人工处理")
        actual_mode = mode if output else "list"
        impact = _impact(store,rid,aid,[e["key"] for e in edits])
        data = dict(versionId=vid, revision=rev, file=original.name, mode=actual_mode,
                    edits=edits, impact=impact, warnings=warnings[:5])
        folder = _destination(store,rid,body,original)
        identity_dir = folder.stat()
        data["outputFolder"] = str(folder)
        stamp = _hash([rid,mode,data,_inventory(store,rid),body.get("outputDir",""),
                       identity_dir.st_dev,identity_dir.st_ino])
        # The store's write transaction serializes publishes across all rooms.
        # A burst of direct writes can leave Windows unable to open further files.
        recent = [t for t in getattr(store,"_direct_word_exports",()) if time.monotonic()-t < 60]
        manual = os.name=="nt" and actual_mode!="list" and len(recent)>=4
        if body["action"] == "wordPreview":
            return dict(data, stamp=stamp, manualSave=manual)
        if body.get("stamp") != stamp or body.get("reviewed") is not True:
            raise ArtifactError(STALE,409)
        if body["action"] == "wordSaveAs":
            if actual_mode == "list" or not output or len(output)>40*1024*1024:
                raise ArtifactError("仅支持另存经预览的 Word 副本",409)
            with ZipFile(BytesIO(output)) as package:
                if package.testzip() is not None:
                    raise ArtifactError("副本复读失败，请重新预览",409)
                locations = _positions(_parse(package.read(MAIN)))
                for edit in edits:
                    para = locations.get(edit["key"])
                    value = "".join(x.data for n in para.getElementsByTagNameNS(W,"t")
                                    for x in n.childNodes if x.nodeType==3) if para else None
                    if value != edit["after" if actual_mode=="apply" else "before"]:
                        raise ArtifactError("副本原文位置复读失败",409)
            if _doc(store,rid,vid) != (aid,rev,blob,original):
                raise ArtifactError(STALE,409)
            # Only the interactive client can select the destination. This response
            # is not proof of a saved file and must not create a successful receipt.
            return dict(content=base64.b64encode(output).decode("ascii"),
                        digest=hashlib.sha256(output).hexdigest())
        prior = c.execute("SELECT data FROM review360_events WHERE room=? AND kind='word' AND field=? ORDER BY seq DESC LIMIT 1",
                          (rid,stamp)).fetchone()
        if prior:
            previous = json.loads(prior[0])
            prior_file = folder / previous["output"]
            if prior_file.is_file() and not prior_file.is_symlink() and prior_file.stat().st_size <= 40*1024*1024:
                if hashlib.sha256(prior_file.read_bytes()).hexdigest() == previous.get("digest"):
                    return dict(previous, repeated=True)
        if manual:
            raise ArtifactError("一分钟内已直接生成 4 份 Word 副本，请另存为新文件或稍后重新预览",409)
        if not output:
            output = ("\n\n".join(f"{e['key']}\n原句　{e['before']}\n建议　{e['after']}\n理由　{e['reason']}\n依据　{e['basis']}"
                                  for e in edits)).encode("utf-8-sig")
        suffix = {"comments":"批注副本.docx","apply":"采纳副本.docx","list":"修改清单.txt"}[actual_mode]
        name = original.stem[:55]+"-"+secrets.token_hex(5)+"-"+suffix
        # One exclusive sibling file. Never create or recursively clean a directory in
        # the user's project. Only remove this exact file if its identity still matches.
        dest = identity = None
        published = False
        try:
            # NamedTemporaryFile can spin on Windows if the folder is writable
            # but this file type is denied. Make a single exclusive creation attempt.
            dest = folder / (".ac-review-" + secrets.token_hex(12) + Path(name).suffix)
            with dest.open("xb") as tmp:
                identity = os.fstat(tmp.fileno())
                tmp.write(output)
            if actual_mode != "list":
                new, _, issues = extract(dest)
                expected = {k:v[1] for k,v in items.items()}
                if actual_mode=="apply":
                    expected.update({e["key"]:e["after"] for e in edits})
                if issues or any(new.get(k,("",None))[1]!=txt for k,txt in expected.items()):
                    raise ArtifactError("副本复读不一致，已停止输出",409)
            if _doc(store,rid,vid) != (aid,rev,blob,original):
                raise ArtifactError(STALE,409)
            data["output"] = name
            data["digest"] = hashlib.sha256(output).hexdigest()
            data["seq"] = save(c,rid,"word",stamp,data)
            # Some Windows file indexers open a new DOCX without share-delete permission.
            # Retry only a transient sharing violation, strictly before publication.
            for delay in (0, .08, .2, .5, 1.0):
                if delay:
                    time.sleep(delay)
                    if _doc(store,rid,vid) != (aid,rev,blob,original):
                        raise ArtifactError(STALE,409)
                if dest.is_symlink() or hashlib.sha256(dest.read_bytes()).hexdigest()!=data["digest"]:
                    raise ArtifactError("副本内容已变化，取消写入",409)
                try:
                    if (folder != _destination(store,rid,body,original)
                            or not os.path.samestat(identity_dir,folder.stat())):
                        raise ArtifactError(STALE,409)
                    target = folder / name
                    if os.name == "nt":
                        os.rename(dest, target)  # never replaces an existing Windows path
                        published = True
                    else:
                        os.link(dest, target)  # no replacement on POSIX
                    break
                except OSError as exc:
                    code = getattr(exc,"winerror",None) or exc.errno
                    if code not in (32,33) or delay == 1.0 or not dest.is_file():
                        raise ArtifactError(f"无法保存副本（系统错误 {code}），请检查目录权限和文件占用",409) from exc
        except OSError as exc:
            code = getattr(exc,"winerror",None) or exc.errno
            operation = "复读副本" if identity is not None else "创建副本"
            raise ArtifactError(f"{operation}失败（系统错误 {code}），请检查读写权限，或另选已授权的项目目录并重新预览",409) from exc
        finally:
            if not published and identity is not None:
                try:
                    if os.path.samestat(identity,dest.lstat()):
                        dest.unlink()
                except FileNotFoundError:
                    pass
                except OSError:
                    import agentchat_log
                    agentchat_log.failure()
        if actual_mode!="list" and os.name=="nt":
            store._direct_word_exports = recent + [time.monotonic()]
        return data

