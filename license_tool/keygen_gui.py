# -*- coding: utf-8 -*-
"""知识大脑 License 生成器（图形界面）

- Ed25519 私钥签发授权；公钥供客户端内嵌验证
- 输出 .lic 授权文件 + 序列号（KB2-XXXXX-...）
- 首次运行自动生成主私钥（license_tool/master_key.pem，务必备份保管）

依赖：pywebview / pythonnet（GUI）+ cryptography（签名）
"""
import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from license_tool import licgen  # noqa: E402

FEATURES = [
    ("graph", "图谱浏览"),
    ("qa", "智能问答"),
    ("interact", "认知交互"),
    ("sleep", "睡眠重放"),
    ("papers", "论文管理"),
]

_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>知识大脑 License 生成器</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: "Microsoft YaHei", sans-serif; background: #0f172a; color: #e2e8f0;
         display: flex; justify-content: center; padding: 28px 16px; }
  .card { width: 860px; background: #1e293b; border-radius: 14px; padding: 28px;
          box-shadow: 0 10px 30px rgba(0,0,0,.45); }
  h1 { font-size: 22px; margin-bottom: 4px; }
  .sub { color: #94a3b8; font-size: 13px; margin-bottom: 20px; }
  .row { display: flex; gap: 14px; margin-bottom: 16px; flex-wrap: wrap; align-items: flex-end; }
  label { display: block; font-size: 13px; color: #94a3b8; margin-bottom: 6px; }
  input[type=text], input[type=date], input[type=number], textarea {
    background: #0f172a; border: 1px solid #334155; color: #e2e8f0;
    border-radius: 8px; padding: 9px 12px; font-size: 14px; }
  input[type=text] { width: 320px; }
  input[type=date] { width: 160px; }
  input[type=number] { width: 90px; }
  .radio { display: flex; gap: 18px; margin-top: 8px; font-size: 14px; }
  .radio span { cursor: pointer; }
  .chips { display: flex; gap: 10px; flex-wrap: wrap; }
  .chip { border: 1px solid #334155; border-radius: 999px; padding: 7px 14px;
          font-size: 13px; cursor: pointer; user-select: none; background: #0f172a; }
  .chip.on { background: #2563eb; border-color: #2563eb; color: #fff; }
  button { background: #2563eb; color: #fff; border: 0; border-radius: 8px;
           padding: 10px 22px; font-size: 14px; cursor: pointer; }
  button.ghost { background: #334155; }
  button:hover { filter: brightness(1.12); }
  .actions { display: flex; gap: 12px; margin: 18px 0; }
  table { width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 8px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid #334155; }
  th { color: #94a3b8; font-weight: normal; }
  .serial { font-family: Consolas, monospace; font-size: 12px; color: #7dd3fc; word-break: break-all; }
  .status { font-size: 13px; color: #34d399; min-height: 20px; margin-top: 10px; }
  .status.err { color: #f87171; }
  details { margin-top: 18px; background: #0f172a; border-radius: 8px; padding: 12px; }
  summary { cursor: pointer; color: #94a3b8; font-size: 13px; }
  textarea { width: 100%; margin-top: 10px; font-family: Consolas, monospace; font-size: 12px; height: 60px; }
  .warn { color: #fbbf24; font-size: 12px; margin-top: 12px; line-height: 1.7; }
</style>
</head>
<body>
<div class="card">
  <h1>🔑 知识大脑 · License 生成器</h1>
  <div class="sub">Ed25519 签名授权 · 私钥仅存于本机 · 客户端内嵌公钥验证</div>

  <div class="row">
    <div>
      <label>客户名称（必填）</label>
      <input type="text" id="customer" placeholder="如：某某研究院">
    </div>
    <div>
      <label>生成数量</label>
      <input type="number" id="count" value="1" min="1" max="100">
    </div>
  </div>

  <div class="row">
    <div>
      <label>授权期限</label>
      <div class="radio">
        <span><input type="radio" name="term" value="perpetual" checked> 永久</span>
        <span><input type="radio" name="term" value="dated"> 限时至
          <input type="date" id="expires"></span>
      </div>
    </div>
  </div>

  <div class="row">
    <div style="flex:1">
      <label>功能模块</label>
      <div class="chips" id="chips"></div>
    </div>
  </div>

  <div class="actions">
    <button onclick="doGenerate()">生成授权</button>
    <button class="ghost" onclick="doExport()">导出 .lic 文件</button>
    <button class="ghost" onclick="doClear()">清空列表</button>
  </div>

  <table id="table" style="display:none">
    <thead><tr><th>#</th><th>客户</th><th>序列号（也可用 .lic 文件激活）</th><th>到期</th></tr></thead>
    <tbody id="tbody"></tbody>
  </table>
  <div class="status" id="status"></div>

  <details>
    <summary>验证公钥（嵌入客户端使用，可复制）</summary>
    <textarea id="pubkey" readonly></textarea>
  </details>

  <div class="warn">⚠ 主私钥保存于 license_tool\master_key.pem，请立即备份并妥善保管；
    私钥泄露后任何人都可伪造授权。客户端（KnowledgeBrainClient.exe）内嵌上方公钥，
    验证 license.lic 文件：放在程序目录下，启动时自动读取。</div>
</div>

<script>
var selected = {};
var lastRecords = [];

function featureChips() {
  var map = {};
  var chips = document.getElementById('chips');
  // FEATURES 由 Python 注入
  for (var i = 0; i < FEATURES.length; i++) {
    (function (key, label) {
      var el = document.createElement('span');
      el.className = 'chip on';
      el.textContent = label;
      el.onclick = function () { toggleChip(key, el); };
      chips.appendChild(el);
      map[key] = true;
    })(FEATURES[i][0], FEATURES[i][1]);
  }
  selected = map;
}
function toggleChip(key, el) {
  selected[key] = !selected[key];
  el.className = selected[key] ? 'chip on' : 'chip';
}
function selectedFeatures() {
  var out = [];
  for (var k in selected) { if (selected[k]) out.push(k); }
  return out;
}
function setStatus(msg, isErr) {
  var s = document.getElementById('status');
  s.textContent = msg;
  s.className = isErr ? 'status err' : 'status';
}

async function doGenerate() {
  var customer = document.getElementById('customer').value.trim();
  if (!customer) { setStatus('请填写客户名称', true); return; }
  var term = document.querySelector('input[name=term]:checked').value;
  var expires = null;
  if (term === 'dated') {
    expires = document.getElementById('expires').value;
    if (!expires) { setStatus('请选择到期日期', true); return; }
  }
  var count = parseInt(document.getElementById('count').value || '1', 10);
  var features = selectedFeatures();
  try {
    var records = await pywebview.api.generate(customer, expires, features, count);
    lastRecords = records;
    renderTable(records);
    setStatus('已生成 ' + records.length + ' 份授权');
  } catch (e) { setStatus('生成失败：' + e, true); }
}

function renderTable(records) {
  var tb = document.getElementById('tbody');
  tb.innerHTML = '';
  var table = document.getElementById('table');
  table.style.display = records.length ? 'table' : 'none';
  for (var i = 0; i < records.length; i++) {
    var r = records[i];
    var tr = document.createElement('tr');
    var td1 = document.createElement('td'); td1.textContent = i + 1;
    var td2 = document.createElement('td'); td2.textContent = r.customer;
    var td3 = document.createElement('td');
    var s = document.createElement('div'); s.className = 'serial'; s.textContent = r.serial;
    td3.appendChild(s);
    var td4 = document.createElement('td'); td4.textContent = r.expires || '永久';
    tr.appendChild(td1); tr.appendChild(td2); tr.appendChild(td3); tr.appendChild(td4);
    tb.appendChild(tr);
  }
}

async function doExport() {
  if (!lastRecords.length) { setStatus('请先生成授权', true); return; }
  try {
    var dir = await pywebview.api.pick_dir();
    if (!dir) return;
    var n = await pywebview.api.export_lics(lastRecords, dir);
    setStatus('已导出 ' + n + ' 个 .lic 文件到 ' + dir);
  } catch (e) { setStatus('导出失败：' + e, true); }
}

function doClear() {
  lastRecords = [];
  renderTable([]);
  setStatus('');
}

async function init() {
  featureChips();
  try {
    var st = await pywebview.api.status();
    document.getElementById('pubkey').value = st.pubkey_hex;
    setStatus(st.has_key ? '主私钥已就绪，可开始签发' : '首次运行，主私钥已自动生成');
  } catch (e) { setStatus('初始化失败：' + e, true); }
}
window.addEventListener('pywebviewready', init);
</script>
</body>
</html>"""

_HTML = _HTML.replace(
    "// FEATURES 由 Python 注入",
    "var FEATURES = " + repr([list(f) for f in FEATURES]) + ";"
)


class Api:
    def __init__(self):
        # 首次运行自动生成主私钥
        if not os.path.isfile(licgen.default_key_path()):
            licgen.generate_master_key()

    def status(self):
        return {
            "has_key": os.path.isfile(licgen.default_key_path()),
            "pubkey_hex": licgen.public_key_hex(),
            "key_path": licgen.default_key_path(),
        }

    def generate(self, customer, expires, features, count):
        records = []
        count = max(1, min(int(count or 1), 100))
        for _ in range(count):
            r = licgen.generate_license(customer, features or [], expires or None)
            records.append({
                "customer": r["payload"]["customer"],
                "serial": r["serial"],
                "expires": r["payload"]["expires"],
                "features": r["payload"]["features"],
                "content": r["content"],
                "issued": r["payload"]["issued"],
            })
        return records

    def pick_dir(self):
        import webview
        result = webview.windows[0].create_file_dialog(webview.FOLDER_DIALOG)
        return result[0] if result else None

    def export_lics(self, records, dir_path):
        import re
        written = 0
        for i, r in enumerate(records):
            safe = re.sub(r'[\\/:*?"<>|]', "_", r["customer"])
            name = f"license_{safe}_{r['issued']}_{i + 1}.lic"
            with open(os.path.join(dir_path, name), "w", encoding="utf-8") as f:
                f.write(r["content"])
            written += 1
        return written


def main():
    import webview
    api = Api()
    window = webview.create_window(
        "知识大脑 · License 生成器",
        html=_HTML,
        js_api=api,
        width=940,
        height=860,
        min_size=(760, 640),
        confirm_close=False,
    )
    webview.start(gui="edgechromium", debug=False, private_mode=False)


if __name__ == "__main__":
    main()
