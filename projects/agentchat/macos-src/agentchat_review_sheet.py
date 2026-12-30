"""Build an offline, anonymous sheet from the server packet, never from client HTML."""
from base64 import b64encode
from hashlib import sha256
from html import escape
from pathlib import Path
import secrets
from string import Template

from agentchat_artifacts import ArtifactError
from agentchat_files import local


_ARTICLE = Template("""<article><h2>答复 ${k}</h2><pre>${text}</pre>
      <label>有效问题编号或简述，每行一条<textarea name="${k}Issues" rows="3" maxlength="16200"></textarea></label>
      <div class="line"><label>无效意见数<input type="number" min="0" max="10000" required name="${k}Invalid"></label>
      <label>人工复核秒数<input type="number" min="1" max="86400" required name="${k}Time"></label>
      <button type="button" data-clock="${k}">开始计时</button></div>
      <label>判断依据（选填）<input name="${k}Note" maxlength="300"></label>
    </article>""")
_PAGE = Template("""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'sha256-${hash}'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>匿名评审 · ${short_id}</title><style>
    *{box-sizing:border-box}body{margin:30px auto;padding:0 5%;max-width:980px;overflow-wrap:anywhere;color:#173346;background:#f7f9fa;font:16px/1.65 system-ui,sans-serif}
    main,article{padding:18px 24px;margin:14px auto;border:1px solid #d7e0e6;border-radius:14px;background:white}
    main{border-top:4px solid #157268}h1,h2,p{margin:0 0 10px}h1{font-size:25px}h2{font-size:19px;color:#105f53}
    pre{font:inherit;white-space:pre-wrap;background:#eff6f5;padding:14px 18px;border-radius:10px;max-height:44vh;overflow:auto}
    small{color:#526879}label{display:block;font-size:14px;margin:9px 0}textarea,input,button{font:inherit;border-radius:7px;padding:8px 10px;color:inherit}
    textarea,input:not([type=checkbox]){border:1px solid #94a7b2;display:block;width:100%;margin-top:5px}textarea{resize:vertical}
    .line{display:flex;align-items:end;flex-wrap:wrap;gap:10px}.line label{flex:1 1 144px;min-width:0;margin:0}
    button{cursor:pointer;border:1px solid #166959;background:white;color:#166959}button[type=submit]{background:#166959;color:white;font-weight:600}
    @media(max-width:540px){article,main{padding:12px}}@media print{pre{max-height:none}button{display:none}}
  </style><main><small>独立评审　/　${short_id}　/　统一时限 ${minutes} 分钟</small>
    <h1>${prompt}</h1><h2>共同材料</h2><pre>${material}</pre>
    <p>逐份核对答复，相同问题沿用相同编号或简述。每出现一次就填一行，重复出现也要记录。没有有效问题请留空。</p>
    <small>只在本机填写。关闭前请保存评分文件，页面不会自动上传或保存草稿。</small></main>
  <form data-id="${id}" data-stamp="${stamp}">
    $articles
    <label><input type="checkbox" required> 我已逐份评分，同一问题使用相同编号。</label>
    <button type="submit">保存评分文件</button> <span role="status"></span></form>
    <script>${code}</script></html>""")


def render(packet):
    code = (Path(__file__).with_name("ui") / "trial-reviewer.js").read_text(encoding="utf8")
    digest = b64encode(sha256(code.encode()).digest()).decode("ascii")
    articles = [_ARTICLE.substitute(k=escape(a["label"]), text=escape(a["text"])) for a in packet["answers"]]
    return _PAGE.substitute(hash=digest, short_id=escape(packet["id"][-8:]), minutes=packet["limitMinutes"],
                            prompt=escape(packet["prompt"]), material=escape(packet["material"]),
                            id=escape(packet["id"]), stamp=escape(packet["stamp"]),
                            code=code, articles="".join(articles))


def save(packet, directory=None):
    page = render(packet)
    raw = page.encode("utf8")
    digest = sha256(raw).hexdigest()
    name = "匿名评审-" + packet["id"][-8:] + ".html"
    if directory is None:
        return dict(name=name, html=page, sha256=digest)
    if not isinstance(directory, str) or not directory.strip():
        raise ArtifactError("请选择本机已有文件夹")
    folder = Path(directory.strip())
    if not folder.is_absolute() or not local(folder) or not folder.is_dir() or not local(folder.resolve()):
        raise ArtifactError("请选择本机已有文件夹")
    path = folder.resolve(strict=True) / name
    # Create exclusively. Never replace an organizer's working file or an existing copy.
    for _ in range(4):
        try:
            with path.open("xb") as out:
                out.write(raw)
            if sha256(path.read_bytes()).hexdigest() != digest:
                raise ArtifactError("评审表落盘核对失败，请检查文件夹", 409)
            return dict(path=str(path), sha256=digest)
        except FileExistsError:
            path = folder.resolve(strict=True) / (Path(name).stem + "-" + secrets.token_hex(3) + ".html")
    raise ArtifactError("文件名冲突，请改用其他目录", 409)
