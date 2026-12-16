from flask import Flask, jsonify, request, send_file
from flask_cors import CORS
from supabase import create_client
import os, calendar, math, re, base64
from datetime import date, timedelta, datetime, timezone
from dotenv import load_dotenv

JST = timezone(timedelta(hours=9))
def today_jst():
    return datetime.now(JST).date()
def now_jst_iso():
    return datetime.now(JST).isoformat()
def finalize_ts(date_str):
    """日報の確定時刻。過去日はその営業日の終了時刻(23:59:59 JST)を返し、
    当日以降は現在時刻を返す。これにより、過去日の遅延確定や過去データの
    取込でも『確定時刻＝現在時刻』にならず、その日報の営業日を反映する。"""
    try:
        if date_str < today_jst().isoformat():
            return f'{date_str}T23:59:59+09:00'
    except TypeError:
        pass
    return now_jst_iso()

load_dotenv()

app = Flask(__name__)
CORS(app)

sb = create_client(
    os.environ.get('SUPABASE_URL', ''),
    os.environ.get('SUPABASE_SERVICE_KEY', '')
)
# dx 用クライアントは sb と独立に生成する。
# supabase-py の Client.schema() は内部 postgrest のヘッダを破壊的に書き換えるため、
# 同じ sb で schema('dx') を呼ぶと以降の sb.table(...) も dx を見にいって全壊する。
sb_dx = create_client(
    os.environ.get('SUPABASE_URL', ''),
    os.environ.get('SUPABASE_SERVICE_KEY', '')
)
sb_dx.postgrest.schema('dx')

MONTHLY_FIXED_COST = 300000   # 部署 config に monthly_fixed_cost が無い場合のフォールバック

# ─── 部署(department) 解決 [Phase 2] ───────────────
# フロントは全リクエストに ?dept=<code> を付与する。未指定時は弁当部にフォールバック
# （フロント未対応のうちは常に弁当部＝従来どおりの挙動）。
DEFAULT_DEPT_CODE = 'bento'
# hq_departments が未適用/未読込のときのフォールバック。弁当部の従来挙動を保つため
# 全機能ONの config を持たせる（DBに部署が在ればそちらが優先される）。
_FALLBACK_DEPT = {
    'id': 1, 'code': 'bento', 'name': '弁当惣菜部',
    'config': {
        'monthly_fixed_cost': MONTHLY_FIXED_COST, 'material_rate': 0.5,
        'sales_split': {'west': '西店', 'south': '南店'},
        'features': {'weekly_menu': True, 'order_calc': True, 'dx_orders': True,
                     'npo_adjust': True, 'separate_orders': True},
    },
}
_DEPT_BY_CODE = {}

def _refresh_departments():
    global _DEPT_BY_CODE
    try:
        rows = sb.table('hq_departments').select('*').execute().data or []
        _DEPT_BY_CODE = {r['code']: r for r in rows}
    except Exception:
        _DEPT_BY_CODE = {}
    return _DEPT_BY_CODE

def get_dept(code=None):
    """リクエスト(?dept= または X-Department ヘッダ)から部署を解決して dict を返す。"""
    if code is None:
        try:
            code = request.args.get('dept') or request.headers.get('X-Department')
        except RuntimeError:        # request コンテキスト外（cron 等）
            code = None
    code = code or DEFAULT_DEPT_CODE
    if code not in _DEPT_BY_CODE:
        _refresh_departments()
    return (_DEPT_BY_CODE.get(code)
            or _DEPT_BY_CODE.get(DEFAULT_DEPT_CODE)
            or _FALLBACK_DEPT)

def dept_id(code=None):
    return get_dept(code)['id']

def dept_config(d=None):
    return (d or get_dept()).get('config') or {}

def is_hq_request():
    """本部（弁当部 or config.features.hq=true の部署）からのリクエストか。
    メンバー編集・売上実績取込など全社共通の操作は本部のみに限定する。"""
    dep = get_dept()
    return dep.get('code') == DEFAULT_DEPT_CODE or bool((dep.get('config') or {}).get('features', {}).get('hq'))

# ─── 祝日・経費計算 ────────────────────────────
_SHUNBUN = {2023:21,2024:20,2025:20,2026:20,2027:21,2028:20,2029:20,2030:20}
_SHUBUN  = {2023:23,2024:22,2025:23,2026:23,2027:23,2028:22,2029:23,2030:23}

def japanese_holidays(year):
    h = set()
    for m,d in [(1,1),(2,11),(2,23),(4,29),(5,3),(5,4),(5,5),(8,11),(11,3),(11,23)]:
        h.add(date(year,m,d))
    h.add(date(year,3,_SHUNBUN.get(year,20)))
    h.add(date(year,9,_SHUBUN.get(year,23)))
    def nth_mon(y,m,n):
        d0=date(y,m,1); return d0+timedelta(days=(7-d0.weekday())%7)+timedelta(weeks=n-1)
    h.add(nth_mon(year,1,2)); h.add(nth_mon(year,7,3))
    h.add(nth_mon(year,9,3)); h.add(nth_mon(year,10,2))
    h.update({hd+timedelta(days=1) for hd in h if hd.weekday()==6})
    return h

def calc_working_days(year, month):
    holidays = japanese_holidays(year)
    _, days = calendar.monthrange(year, month)
    return sum(1 for d in range(1,days+1)
               if date(year,month,d).weekday()!=6 and date(year,month,d) not in holidays)

def daily_expense(target_date_str, monthly_fixed_cost=None):
    dt = datetime.strptime(target_date_str, '%Y-%m-%d')
    wd = calc_working_days(dt.year, dt.month)
    fixed = MONTHLY_FIXED_COST if monthly_fixed_cost is None else monthly_fixed_cost
    return math.ceil(fixed / wd) if wd > 0 else fixed

# ─── フロントエンド配信 ────────────────────────
@app.route('/')
def index():
    return send_file(os.path.join(os.path.dirname(__file__), 'index.html'))

# favicon（製造工場アイコン）。静的ルートは /<dept_code> より優先されるため、
# /favicon.ico が index.html に吸われずSVGアイコンを返す。
@app.route('/favicon.ico')
@app.route('/favicon.svg')
def favicon():
    return send_file(os.path.join(os.path.dirname(__file__), 'favicon.svg'),
                     mimetype='image/svg+xml')

# 部署別の入口（/mochi, /tsukemono 等）。同じSPAを返し、フロントが URL から部署を判定する。
# /api/... は2セグメント以上なのでこの単一セグメントのルートには一致しない。
@app.route('/<dept_code>')
def index_dept(dept_code):
    return send_file(os.path.join(os.path.dirname(__file__), 'index.html'))

# ─── 部署マスタ（フロントの部署セレクタ・機能フラグ用）──
@app.route('/api/departments', methods=['GET'])
def get_departments():
    rows = sb.table('hq_departments').select('id,code,name,sort_order,active,config')\
        .eq('active',1).order('sort_order').execute().data
    # admin_pin はクライアントへ返さない（PIN検証はサーバー側 /api/auth/verify-pin で行う）
    for r in rows:
        cfg = r.get('config')
        if isinstance(cfg, dict) and 'admin_pin' in cfg:
            r['config'] = {k: v for k, v in cfg.items() if k != 'admin_pin'}
    return jsonify(rows)

# ─── 管理者PIN検証 ─────────────────────────────
# 本部PIN（環境変数 HQ_ADMIN_PIN、既定 1234）＝全部署切替可。
# 部署別PIN（hq_departments.config.admin_pin）＝その部署のみ。
HQ_ADMIN_PIN = os.environ.get('HQ_ADMIN_PIN', '1234')

@app.route('/api/auth/verify-pin', methods=['POST'])
def verify_pin():
    d = request.json or {}
    pin  = str(d.get('pin', '')).strip()
    code = d.get('dept')
    if not pin:
        return jsonify({'ok': False})
    # 本部管理者（全部署切替可）
    if pin == HQ_ADMIN_PIN:
        return jsonify({'ok': True, 'role': 'admin', 'scope': 'hq'})
    # 部署別管理者（自部署のみ）
    dep = get_dept(code)
    dep_pin = str((dep.get('config') or {}).get('admin_pin') or '').strip()
    if dep_pin and pin == dep_pin:
        return jsonify({'ok': True, 'role': 'admin', 'scope': 'dept', 'dept': dep.get('code')})
    return jsonify({'ok': False})

# ─── 商品マスタ ───────────────────────────────
@app.route('/api/products', methods=['GET'])
def get_products():
    q = sb.table('hq_products').select('*').eq('department_id', dept_id())
    if request.args.get('include_inactive') != '1':
        q = q.eq('active',1)
    # 分類→並び順(sort_order)→id の順。sort_order は商品マスタで設定可。
    r = q.order('category').order('sort_order').order('id').execute()
    return jsonify(r.data)

@app.route('/api/products', methods=['POST'])
def add_product():
    d = request.json
    did = dept_id()
    # 新規は末尾に来るよう sort_order を最大+1 にする
    mx = sb.table('hq_products').select('sort_order').eq('department_id',did)\
        .order('sort_order', desc=True).limit(1).execute().data
    next_order = (mx[0].get('sort_order') or 0) + 1 if mx else 1
    # active はDB既定値に依存せず明示的に 1 を入れる（NULL だと一覧APIの active=1 絞込から漏れ、
    # 商品マスタには出るが実績入力・出荷指示書に出ない不整合が起きる）
    sb.table('hq_products').insert({'name':d['name'],'price':d['price'],'category':d['category'],'subcategory':d.get('subcategory',''),'prod_type':d.get('prod_type','manufacture'),'active':1,'sort_order':d.get('sort_order', next_order),'department_id':did}).execute()
    return jsonify({'ok': True})

@app.route('/api/products/<int:pid>', methods=['PUT'])
def update_product(pid):
    d = request.json
    upd = {'name':d['name'],'price':d['price'],'category':d['category'],'subcategory':d.get('subcategory',''),'active':d.get('active',1)}
    if 'prod_type' in d:
        upd['prod_type'] = d['prod_type']
    if 'sort_order' in d:
        upd['sort_order'] = d.get('sort_order') or 0
    sb.table('hq_products').update(upd).eq('id',pid).eq('department_id',dept_id()).execute()
    return jsonify({'ok': True})

# ─── 出荷先マスタ ─────────────────────────────
@app.route('/api/channels', methods=['GET'])
def get_channels():
    r = sb.table('hq_channels').select('*').eq('department_id',dept_id()).eq('active',1).order('sort_order').execute()
    return jsonify(r.data)

@app.route('/api/channels', methods=['POST'])
def add_channel():
    d = request.json
    did = dept_id()
    r = sb.table('hq_channels').select('sort_order').eq('department_id',did).order('sort_order', desc=True).limit(1).execute()
    max_order = r.data[0]['sort_order'] if r.data else 0
    row = {'name':d['name'],'sort_order':max_order+1,'active':1,'department_id':did}
    for f in ('zip','address','phone','fax','ctype','contact','email'):
        if f in d: row[f] = d[f]
    sb.table('hq_channels').insert(row).execute()
    return jsonify({'ok': True})

@app.route('/api/channels/<int:cid>', methods=['PUT'])
def update_channel(cid):
    d = request.json
    upd = {'name':d['name'],'sort_order':d.get('sort_order',0),'active':d.get('active',1)}
    for f in ('zip','address','phone','fax','ctype','contact','email'):
        if f in d: upd[f] = d[f]
    sb.table('hq_channels').update(upd).eq('id',cid).eq('department_id',dept_id()).execute()
    return jsonify({'ok': True})

# ─── 原材料発注：業者マスタ ───────────────────
@app.route('/api/suppliers', methods=['GET'])
def get_suppliers():
    q = sb.table('hq_suppliers').select('*').eq('department_id',dept_id())
    if request.args.get('include_inactive') != '1':
        q = q.eq('active',1)
    r = q.order('sort_order').order('id').execute()
    return jsonify(r.data)

@app.route('/api/suppliers', methods=['POST'])
def add_supplier():
    d = request.json or {}
    name = (d.get('name') or '').strip()
    if not name:
        return jsonify({'ok': False, 'error': '業者名が空です'}), 400
    did = dept_id()
    r = sb.table('hq_suppliers').select('sort_order').eq('department_id',did).order('sort_order', desc=True).limit(1).execute()
    max_order = r.data[0]['sort_order'] if r.data else 0
    try:
        sb.table('hq_suppliers').insert({
            'name':name,'order_days':d.get('order_days',''),'delivery_days':d.get('delivery_days',''),
            'phone':d.get('phone',''),'site_url':d.get('site_url',''),
            'sort_order':max_order+1,'active':1,'department_id':did
        }).execute()
    except Exception:
        return jsonify({'ok': False, 'error': '同名の業者が既にあります'}), 400
    return jsonify({'ok': True})

@app.route('/api/suppliers/<int:sid>', methods=['PUT'])
def update_supplier(sid):
    d = request.json or {}
    name = (d.get('name') or '').strip()
    if not name:
        return jsonify({'ok': False, 'error': '業者名が空です'}), 400
    sb.table('hq_suppliers').update({
        'name':name,'order_days':d.get('order_days',''),'delivery_days':d.get('delivery_days',''),
        'phone':d.get('phone',''),'site_url':d.get('site_url',''),
        'sort_order':d.get('sort_order',0),'active':d.get('active',1)
    }).eq('id',sid).eq('department_id',dept_id()).execute()
    return jsonify({'ok': True})

@app.route('/api/suppliers/<int:sid>', methods=['DELETE'])
def delete_supplier(sid):
    did = dept_id()
    # 使用中の発注商品があれば業者参照を外す（ON DELETE SET NULL 相当を明示）
    sb.table('hq_order_products').update({'supplier_id':None}).eq('supplier_id',sid).eq('department_id',did).execute()
    sb.table('hq_suppliers').delete().eq('id',sid).eq('department_id',did).execute()
    return jsonify({'ok': True})

# ─── 原材料発注：発注商品マスタ ───────────────
def calc_order_qty(base_qty, stock_qty, order_unit):
    """発注数 = 基準数 - 在庫数（0未満は0）。発注数単位があれば一番近い倍数に四捨五入。"""
    need = (base_qty or 0) - (stock_qty or 0)
    if need <= 0:
        return 0
    unit = order_unit or 0
    if unit > 0:
        return int(math.floor(need / unit + 0.5)) * unit
    return int(need)

@app.route('/api/order-products', methods=['GET'])
def get_order_products():
    q = sb.table('hq_order_products').select('*').eq('department_id',dept_id())
    if request.args.get('include_inactive') != '1':
        q = q.eq('active',1)
    cat = request.args.get('category')
    if cat:
        q = q.eq('category', cat)
    r = q.order('category').order('sort_order').order('id').execute()
    return jsonify(r.data)

@app.route('/api/order-products', methods=['POST'])
def add_order_product():
    d = request.json or {}
    name = (d.get('name') or '').strip()
    if not name:
        return jsonify({'ok': False, 'error': '商品名が空です'}), 400
    did = dept_id()
    r = sb.table('hq_order_products').select('sort_order').eq('department_id',did).order('sort_order', desc=True).limit(1).execute()
    max_order = r.data[0]['sort_order'] if r.data else 0
    try:
        sb.table('hq_order_products').insert({
            'name':name,'category':(d.get('category') or '').strip(),'price':d.get('price',0) or 0,
            'supplier_id':d.get('supplier_id') or None,'base_qty':d.get('base_qty',0) or 0,
            'order_unit':d.get('order_unit',0) or 0,'sort_order':max_order+1,'active':1,'department_id':did
        }).execute()
    except Exception:
        return jsonify({'ok': False, 'error': '同名の発注商品が既にあります'}), 400
    return jsonify({'ok': True})

@app.route('/api/order-products/<int:pid>', methods=['PUT'])
def update_order_product(pid):
    d = request.json or {}
    name = (d.get('name') or '').strip()
    if not name:
        return jsonify({'ok': False, 'error': '商品名が空です'}), 400
    sb.table('hq_order_products').update({
        'name':name,'category':(d.get('category') or '').strip(),'price':d.get('price',0) or 0,
        'supplier_id':d.get('supplier_id') or None,'base_qty':d.get('base_qty',0) or 0,
        'order_unit':d.get('order_unit',0) or 0,'sort_order':d.get('sort_order',0),'active':d.get('active',1)
    }).eq('id',pid).eq('department_id',dept_id()).execute()
    return jsonify({'ok': True})

@app.route('/api/order-products/<int:pid>', methods=['DELETE'])
def delete_order_product(pid):
    did = dept_id()
    sb.table('hq_order_products').delete().eq('id',pid).eq('department_id',did).execute()
    return jsonify({'ok': True})

# ─── 原材料発注：在庫入力・発注数（日付ごと）──
@app.route('/api/material-orders', methods=['GET'])
def get_material_orders():
    target_date = request.args.get('date')
    r = sb.table('hq_material_orders').select('*').eq('department_id',dept_id()).eq('date',target_date).execute()
    return jsonify(r.data)

@app.route('/api/material-orders/bulk', methods=['POST'])
def save_material_orders():
    d = request.json or {}
    target_date = d.get('date')
    items = d.get('items', [])
    did = dept_id()
    if not target_date:
        return jsonify({'ok': False, 'error': 'date が必要です'}), 400
    # 発注数はサーバー側で再計算（基準数・単位はマスタを正とする）
    pids = [it.get('order_product_id') for it in items if it.get('order_product_id')]
    prods = {p['id']:p for p in sb.table('hq_order_products').select('id,base_qty,order_unit')
             .eq('department_id',did).in_('id',pids).execute().data} if pids else {}
    rows = []
    for it in items:
        pid = it.get('order_product_id')
        if not pid or pid not in prods:
            continue
        stock = it.get('stock_qty', 0) or 0
        p = prods[pid]
        oq = calc_order_qty(p.get('base_qty'), stock, p.get('order_unit'))
        rows.append({'date':target_date,'order_product_id':pid,'stock_qty':stock,
                     'order_qty':oq,'department_id':did})
    # その日の入力を入れ替え（送られてこなかった商品は削除＝未入力扱い）
    sb.table('hq_material_orders').delete().eq('department_id',did).eq('date',target_date).execute()
    if rows:
        sb.table('hq_material_orders').insert(rows).execute()
    return jsonify({'ok': True, 'count': len(rows)})

# ═══════════════════════════════════════════════
# 漬物部：製造 → 在庫 → 出荷 → 請求  [Phase 4]
# ═══════════════════════════════════════════════
# ─── 製造・入庫（在庫を増やす）──────────────
@app.route('/api/production', methods=['GET'])
def get_production():
    did = dept_id()
    q = sb.table('hq_production').select('*').eq('department_id',did)
    if request.args.get('date'):
        q = q.eq('date', request.args['date'])
    if request.args.get('kind'):
        q = q.eq('kind', request.args['kind'])
    return jsonify(q.order('id').execute().data)

@app.route('/api/production/bulk', methods=['POST'])
def save_production():
    d = request.json or {}
    did = dept_id()
    target_date = d.get('date'); kind = d.get('kind','manufacture')
    if not target_date:
        return jsonify({'ok': False, 'error': 'date が必要です'}), 400
    # 当該日・区分の入力を入れ替え（数量0は未入力扱いで削除）
    sb.table('hq_production').delete().eq('department_id',did).eq('date',target_date).eq('kind',kind).execute()
    rows = [{'department_id':did,'date':target_date,'kind':kind,
             'product_id':it['product_id'],'qty':it.get('qty',0) or 0,'note':it.get('note','')}
            for it in d.get('items',[]) if it.get('product_id') and (it.get('qty') or 0) != 0]
    if rows:
        sb.table('hq_production').insert(rows).execute()
    return jsonify({'ok': True, 'count': len(rows)})

# ─── 在庫（製造・入庫の累計 − 出荷済の累計）──
@app.route('/api/inventory', methods=['GET'])
def get_inventory():
    did = dept_id()
    month = request.args.get('month')
    today = today_jst().isoformat()
    prods = sb.table('hq_products').select('id,name,category').eq('department_id',did).eq('active',1).order('id').execute().data
    prod_rows = sb.table('hq_production').select('product_id,qty,date').eq('department_id',did).execute().data
    ship_rows = sb.table('hq_shipments').select('product_id,qty,status,shipped_date,order_date').eq('department_id',did).execute().data
    inflows = {}   # pid -> [(date, qty), ...]
    for r in prod_rows:
        if not r.get('product_id'):
            continue
        inflows.setdefault(r['product_id'], []).append((r.get('date') or '', r['qty'] or 0))
    shipped_l, reg_l = {}, {}   # pid -> [(date, qty), ...]
    for s in ship_rows:
        if not s.get('product_id'):   # 送料など商品マスタ外は在庫に影響しない
            continue
        if s['status'] == 'shipped':
            shipped_l.setdefault(s['product_id'], []).append((s.get('shipped_date') or '', s['qty'] or 0))
        else:
            reg_l.setdefault(s['product_id'], []).append((s.get('order_date') or '', s['qty'] or 0))
    def days_between(d1, d2):
        try:    return (date.fromisoformat(d1) - date.fromisoformat(d2)).days
        except Exception: return None
    def sum_le(lst, d):  return sum(q for (dt,q) in lst if dt and dt <= d)
    def sum_rng(lst, a, b): return sum(q for (dt,q) in lst if dt and a <= dt <= b)
    def fifo_remaining(pid, upto):
        """製造日<=upto の入庫から、出荷日<=upto の出荷済をFIFOで消し込み、残ロットを返す。"""
        lots = sorted([(dt,q) for (dt,q) in inflows.get(pid,[]) if dt and dt <= upto], key=lambda x:x[0])
        remain = sum_le(shipped_l.get(pid,[]), upto)
        out = []
        for dt, q in lots:
            if remain >= q: remain -= q; continue
            out.append({'date':dt,'qty':q-remain}); remain = 0
        return out

    items = []
    if month:
        y, m = map(int, month.split('-')); last = calendar.monthrange(y, m)[1]
        start, end = f'{month}-01', f'{month}-{last:02d}'
        prev_end = (date(y, m, 1) - timedelta(days=1)).isoformat()
        ref = end if end < today else today      # 経過日数の基準（過去月は月末、当月は今日）
        for p in prods:
            pid = p['id']
            opening = sum_le(inflows.get(pid,[]), prev_end) - sum_le(shipped_l.get(pid,[]), prev_end)
            in_month  = sum_rng(inflows.get(pid,[]), start, end)
            out_month = sum_rng(shipped_l.get(pid,[]), start, end)
            closing = opening + in_month - out_month
            reserved = sum_le(reg_l.get(pid,[]), end)
            lots = fifo_remaining(pid, end)
            oldest = next((l['date'] for l in lots if l['date']), None)
            items.append({'product_id':pid,'name':p['name'],'category':p.get('category',''),
                          'opening':opening,'in_month':in_month,'out_month':out_month,'closing':closing,
                          'reserved':reserved,'available':closing-reserved,
                          'oldest_date':oldest,'age_days':days_between(ref, oldest) if oldest else None,'lots':lots})
        return jsonify({'month':month,'items':items})

    # 月指定なし：基準日(as_of, 既定=今日)時点の累計在庫
    as_of = request.args.get('as_of') or today
    for p in prods:
        pid = p['id']
        i  = sum_le(inflows.get(pid,[]), as_of)
        sh = sum_le(shipped_l.get(pid,[]), as_of)
        rv = sum_le(reg_l.get(pid,[]), as_of)
        lots = fifo_remaining(pid, as_of)
        oldest = next((l['date'] for l in lots if l['date']), None)
        items.append({'product_id':pid,'name':p['name'],'category':p.get('category',''),
                      'in_qty':i,'shipped_qty':sh,'on_hand':i-sh,'reserved':rv,'available':i-sh-rv,
                      'oldest_date':oldest,'age_days':days_between(as_of, oldest) if oldest else None,'lots':lots})
    return jsonify({'as_of':as_of,'items':items})

# ─── 出荷先×商品の単価表 ─────────────────────
@app.route('/api/product-prices', methods=['GET'])
def get_product_prices():
    did = dept_id()
    q = sb.table('hq_product_prices').select('*').eq('department_id',did)
    if request.args.get('channel_id'):
        q = q.eq('channel_id', request.args['channel_id'])
    return jsonify(q.execute().data)

@app.route('/api/product-prices/bulk', methods=['POST'])
def save_product_prices():
    d = request.json or {}
    did = dept_id(); ch = d.get('channel_id')
    if not ch:
        return jsonify({'ok': False, 'error': 'channel_id が必要です'}), 400
    sb.table('hq_product_prices').delete().eq('department_id',did).eq('channel_id',ch).execute()
    rows = [{'department_id':did,'channel_id':ch,'product_id':it['product_id'],'price':it.get('price',0) or 0}
            for it in d.get('items',[]) if it.get('product_id') and (it.get('price') or 0) > 0]
    if rows:
        sb.table('hq_product_prices').insert(rows).execute()
    return jsonify({'ok': True, 'count': len(rows)})

# ─── 納品先マスタ（請求先に紐づく）──────────────
@app.route('/api/delivery-destinations', methods=['GET'])
def get_delivery_destinations():
    did = dept_id()
    q = sb.table('hq_delivery_destinations').select('*').eq('department_id',did)
    if request.args.get('channel_id'):
        q = q.eq('channel_id', request.args['channel_id'])
    if request.args.get('include_inactive') != '1':
        q = q.eq('active',1)
    return jsonify(q.order('channel_id').order('sort_order').order('id').execute().data)

@app.route('/api/delivery-destinations', methods=['POST'])
def add_delivery_destination():
    d = request.json or {}; did = dept_id()
    if not d.get('channel_id') or not (d.get('name') or '').strip():
        return jsonify({'ok': False, 'error': '請求先と納品先名が必要です'}), 400
    sb.table('hq_delivery_destinations').insert({
        'department_id':did,'channel_id':d['channel_id'],'name':d['name'].strip(),
        'address':d.get('address','') or '','zip':d.get('zip','') or '','phone':d.get('phone','') or '',
        'fukutsu_id':d.get('fukutsu_id','') or '','sagawa_id':d.get('sagawa_id','') or '',
        'place_name':d.get('place_name','') or '',
        'sort_order':d.get('sort_order',0) or 0,'active':1
    }).execute()
    return jsonify({'ok': True})

@app.route('/api/delivery-destinations/<int:ddid>', methods=['PUT'])
def update_delivery_destination(ddid):
    d = request.json or {}; did = dept_id()
    upd = {f: d[f] for f in ('name','address','zip','phone','sort_order','active','channel_id',
                             'fukutsu_id','sagawa_id','place_name') if f in d}
    if upd:
        sb.table('hq_delivery_destinations').update(upd).eq('id',ddid).eq('department_id',did).execute()
    return jsonify({'ok': True})

@app.route('/api/delivery-destinations/<int:ddid>', methods=['DELETE'])
def delete_delivery_destination(ddid):
    sb.table('hq_delivery_destinations').delete().eq('id',ddid).eq('department_id',dept_id()).execute()
    return jsonify({'ok': True})

def _price_for(did, channel_id, product_id):
    r = sb.table('hq_product_prices').select('price').eq('department_id',did)\
        .eq('channel_id',channel_id).eq('product_id',product_id).limit(1).execute().data
    return r[0]['price'] if r else 0

# ─── 出荷登録（登録 → 出荷確定の2段階）───────
@app.route('/api/shipments', methods=['GET'])
def get_shipments():
    did = dept_id()
    a = request.args
    q = sb.table('hq_shipments').select('*').eq('department_id',did)
    ofrom, oto = a.get('from'), a.get('to')
    dfrom, dto = a.get('dfrom'), a.get('dto')
    if ofrom and oto and dfrom and dto:
        # 登録日 or 納品予定日 のいずれかがその月に入る出荷を返す。
        # （売上分析＝納品予定日ベースに出る行も、この月の一覧で削除・修正できるようにする）
        q = q.or_(f'and(order_date.gte.{ofrom},order_date.lte.{oto}),'
                  f'and(delivery_date.gte.{dfrom},delivery_date.lte.{dto})')
    else:
        if ofrom: q = q.gte('order_date', ofrom)
        if oto:   q = q.lte('order_date', oto)
        if dfrom: q = q.gte('delivery_date', dfrom)
        if dto:   q = q.lte('delivery_date', dto)
    if a.get('status'):     q = q.eq('status', a['status'])
    if a.get('channel_id'): q = q.eq('channel_id', a['channel_id'])
    return jsonify(q.order('order_date', desc=True).order('id', desc=True).execute().data)

@app.route('/api/shipments', methods=['POST'])
def add_shipment():
    d = request.json or {}; did = dept_id()
    for f in ('order_date','channel_id','product_id'):
        if not d.get(f):
            return jsonify({'ok': False, 'error': f'{f} が必要です'}), 400
    up = d.get('unit_price')
    if up in (None, ''):
        up = _price_for(did, d['channel_id'], d['product_id'])
    sb.table('hq_shipments').insert({
        'department_id':did,'order_date':d['order_date'],'channel_id':d['channel_id'],
        'product_id':d['product_id'],'qty':d.get('qty',0) or 0,'unit_price':up or 0,
        'status':'registered','note':d.get('note',''),
        'delivery_date':d.get('delivery_date','') or '','dest_id':d.get('dest_id') or None,
        'dest_name':d.get('dest_name','') or ''
    }).execute()
    return jsonify({'ok': True})

@app.route('/api/shipments/bulk', methods=['POST'])
def add_shipments_bulk():
    """1回の出荷登録で複数商品をまとめて登録する。
    共通: order_date, delivery_date, channel_id, dest_id/dest_name。
    items: [{product_id, qty, unit_price?}]。単価未指定は単価表から補完。"""
    d = request.json or {}; did = dept_id()
    if not d.get('order_date') or not d.get('channel_id'):
        return jsonify({'ok': False, 'error': '登録日と請求先が必要です'}), 400
    ch = d['channel_id']
    common = {'department_id':did,'order_date':d['order_date'],'channel_id':ch,'status':'registered',
              'note':d.get('note',''),'delivery_date':d.get('delivery_date','') or '',
              'dest_id':d.get('dest_id') or None,'dest_name':d.get('dest_name','') or ''}
    rows = []
    for it in d.get('items', []):
        qty = it.get('qty', 0) or 0
        if it.get('item_type') == 'freight':
            # 送料（税10%）。商品マスタ外の明細。
            up = it.get('unit_price') or 0
            if qty == 0 or up == 0:
                continue
            rows.append({**common,'product_id':None,'item_type':'freight','item_name':'送料',
                         'qty':qty,'unit_price':up})
            continue
        pid = it.get('product_id')
        if not pid or qty == 0:
            continue
        up = it.get('unit_price')
        if up in (None, ''):
            up = _price_for(did, ch, pid)
        rows.append({**common,'product_id':pid,'item_type':'product','qty':qty,'unit_price':up or 0})
    if not rows:
        return jsonify({'ok': False, 'error': '商品が選択されていません'}), 400
    # 二重送信対策（連打・再送）：同じ登録日・請求先・納品予定日・納品先の
    # 既存「登録済」明細と完全一致（商品/送料・数量・単価）する行はスキップする。
    existing = sb.table('hq_shipments').select('product_id,item_type,qty,unit_price')\
        .eq('department_id',did).eq('order_date',common['order_date'])\
        .eq('channel_id',ch).eq('delivery_date',common['delivery_date'])\
        .eq('dest_name',common['dest_name']).eq('status','registered').execute().data or []
    def _key(r):
        return (r.get('product_id'), r.get('item_type') or 'product', r.get('qty'), r.get('unit_price'))
    avail = {}
    for r in existing:
        k = _key(r); avail[k] = avail.get(k, 0) + 1
    to_insert, skipped = [], 0
    for row in rows:
        k = _key(row)
        if avail.get(k, 0) > 0:      # 既存1件と相殺し、重複分のみスキップ
            avail[k] -= 1; skipped += 1; continue
        to_insert.append(row)
    if to_insert:
        sb.table('hq_shipments').insert(to_insert).execute()
    return jsonify({'ok': True, 'count': len(to_insert), 'skipped': skipped})

@app.route('/api/shipments/<int:sid>', methods=['PUT'])
def update_shipment(sid):
    d = request.json or {}; did = dept_id()
    upd = {f: d[f] for f in ('order_date','channel_id','product_id','qty','unit_price','note','status','shipped_date','delivery_date','dest_id','dest_name') if f in d}
    if upd:
        sb.table('hq_shipments').update(upd).eq('id',sid).eq('department_id',did).execute()
    return jsonify({'ok': True})

@app.route('/api/shipments/<int:sid>/ship', methods=['POST'])
def ship_shipment(sid):
    d = request.json or {}; did = dept_id()
    shipped = d.get('shipped_date') or date.today().isoformat()
    sb.table('hq_shipments').update({'status':'shipped','shipped_date':shipped})\
        .eq('id',sid).eq('department_id',did).execute()
    return jsonify({'ok': True})

@app.route('/api/shipments/ship-bulk', methods=['POST'])
def ship_shipments_bulk():
    """複数の出荷登録をまとめて出荷確定する。ids:[...], shipped_date。"""
    d = request.json or {}; did = dept_id()
    ids = [int(i) for i in (d.get('ids') or [])]
    if not ids:
        return jsonify({'ok': False, 'error': 'ids が必要です'}), 400
    shipped = d.get('shipped_date') or date.today().isoformat()
    sb.table('hq_shipments').update({'status':'shipped','shipped_date':shipped})\
        .in_('id',ids).eq('department_id',did).execute()
    return jsonify({'ok': True, 'count': len(ids)})

@app.route('/api/shipments/<int:sid>', methods=['DELETE'])
def delete_shipment(sid):
    sb.table('hq_shipments').delete().eq('id',sid).eq('department_id',dept_id()).execute()
    return jsonify({'ok': True})

# ─── 発行元（自社）情報マスタ：請求書の差出人 ──
@app.route('/api/issuer', methods=['GET'])
def get_issuer():
    dep = get_dept()
    return jsonify((dep.get('config') or {}).get('issuer') or {})

@app.route('/api/issuer', methods=['PUT'])
def update_issuer():
    d = request.json or {}; did = dept_id()
    dep = get_dept(); cfg = dep.get('config') or {}
    issuer = dict(cfg.get('issuer') or {})
    for f in ('name','zip','address','phone','bank','logo_url','reg_no',
              'fukutsu_shipper_code','sagawa_customer_code'):
        if f in d: issuer[f] = d[f]
    cfg['issuer'] = issuer
    sb.table('hq_departments').update({'config':cfg}).eq('id',did).execute()
    _refresh_departments()
    return jsonify({'ok': True, 'issuer': issuer})

# ─── 請求書（請求先×月、軽減税率8%・税込）──
def _compute_invoices(did, month, ch=None):
    """請求先×月の請求データ（納品予定日=納品日ベース）を集計して返す。"""
    y, m = map(int, month.split('-'))
    last = calendar.monthrange(y, m)[1]
    start, end = f'{month}-01', f'{month}-{last:02d}'
    # 請求は「納品予定日(=納品日)」の月で計上する。納品予定日が無い出荷は出荷日で補完。
    q = sb.table('hq_shipments').select('*').eq('department_id',did).eq('status','shipped').or_(
        f'and(delivery_date.gte.{start},delivery_date.lte.{end}),'
        f'and(shipped_date.gte.{start},shipped_date.lte.{end})')
    if ch:
        q = q.eq('channel_id', ch)
    ships = q.execute().data
    def _bill_date(s):
        return (s.get('delivery_date') or s.get('shipped_date') or '')[:10]
    ships = [s for s in ships if start <= _bill_date(s) <= end]
    prods = {p['id']:p['name'] for p in sb.table('hq_products').select('id,name').eq('department_id',did).execute().data}
    chans = {c['id']:c for c in sb.table('hq_channels').select('id,name,zip,address,email').eq('department_id',did).execute().data}
    by = {}
    has_dest = {}
    for s in ships:
        amt = (s['qty'] or 0) * (s['unit_price'] or 0)
        dest = s.get('dest_name') or ''
        if dest:
            has_dest[s['channel_id']] = True
        is_freight = s.get('item_type') == 'freight'
        rate = 10 if is_freight else 8
        name = (s.get('item_name') or '送料') if is_freight else prods.get(s['product_id'], '')
        by.setdefault(s['channel_id'], []).append({
            'shipped_date':s['shipped_date'],'delivery_date':s.get('delivery_date') or '',
            'product_id':s['product_id'],
            'product_name':name,'qty':s['qty'],'tax_rate':rate,
            'unit_price':s['unit_price'],'amount':amt,'dest_name':dest})
    out = []
    for cid, lines in by.items():
        lines.sort(key=lambda x:(x['delivery_date'] or x['shipped_date'] or '', x['dest_name'], x['product_name']))
        sub8  = sum(l['amount'] for l in lines if l['tax_rate'] == 8)
        sub10 = sum(l['amount'] for l in lines if l['tax_rate'] == 10)
        subtotal = sub8 + sub10
        tax8  = int(math.floor(sub8  * 0.08))
        tax10 = int(math.floor(sub10 * 0.10))
        tax = tax8 + tax10
        ci = chans.get(cid, {})
        out.append({'channel_id':cid,'channel_name':ci.get('name',''),
                    'channel_zip':ci.get('zip',''),'channel_address':ci.get('address',''),
                    'channel_email':ci.get('email',''),'month':month,
                    'lines':lines,'subtotal':subtotal,'sub8':sub8,'sub10':sub10,
                    'tax8':tax8,'tax10':tax10,'tax':tax,'total':subtotal+tax,
                    'has_dest':bool(has_dest.get(cid))})
    out.sort(key=lambda x:x['channel_name'])
    return out

@app.route('/api/invoices', methods=['GET'])
def get_invoices():
    did = dept_id()
    month = request.args.get('month'); ch = request.args.get('channel_id')
    if not month:
        return jsonify({'ok': False, 'error': 'month が必要です'}), 400
    return jsonify(_compute_invoices(did, month, ch))

# ─── 請求書PDF生成（ReportLab・日本語フォント埋め込み。システム依存なし）──
# 非埋め込みCIDフォントだとビューアに日本語フォントが無い環境で空白になるため、
# Noto Sans JP(OFL) を埋め込む（reportlabが使用字のみサブセット埋め込みしPDFは軽量）。
_PDF_FONT = 'NotoSansJP'
_pdf_font_ready = False
def _ensure_pdf_font():
    global _pdf_font_ready
    if not _pdf_font_ready:
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        fp = os.path.join(os.path.dirname(__file__), 'fonts', 'NotoSansJP-Regular.ttf')
        pdfmetrics.registerFont(TTFont(_PDF_FONT, fp))
        # <b> 等で別名を引いても壊れないよう、太字にも同フォントを割り当てる（強調はサイズで表現）
        pdfmetrics.registerFontFamily(_PDF_FONT, normal=_PDF_FONT, bold=_PDF_FONT,
                                      italic=_PDF_FONT, boldItalic=_PDF_FONT)
        _pdf_font_ready = True

def _yen(n):
    return f'¥{int(round(n or 0)):,}'

def _fetch_logo(url, max_w, max_h):
    """発行元ロゴURLから画像を取得し (bytes, 幅pt, 高さpt) を返す。
    アスペクト比を保って max_w/max_h（pt）に収める。取得失敗やSVG等の
    非対応画像は None を返す（ロゴ無しとして処理を続行）。"""
    if not url:
        return None
    try:
        import requests
        from io import BytesIO
        from reportlab.lib.utils import ImageReader
        resp = requests.get(url, timeout=10)
        if resp.status_code >= 400 or not resp.content:
            return None
        iw, ih = ImageReader(BytesIO(resp.content)).getSize()
        if not iw or not ih:
            return None
        scale = min(max_w / iw, max_h / ih)
        return (resp.content, iw * scale, ih * scale)
    except Exception:
        return None

def build_invoices_pdf(invoices, iss, month):
    """請求書(1件以上)を1つのPDFにして bytes で返す。請求先ごとに改ページ。"""
    from io import BytesIO
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib import colors
    from reportlab.platypus import (SimpleDocTemplate, Table, TableStyle, Paragraph,
                                    Spacer, PageBreak, Image as RLImage)
    from reportlab.lib.styles import ParagraphStyle
    _ensure_pdf_font()
    F = _PDF_FONT
    y, m = month.split('-')
    from datetime import date as _date
    today = today_jst()
    issue = f'{today.year}年{today.month}月{today.day}日'
    small  = ParagraphStyle('s',  fontName=F, fontSize=9,  leading=12)
    normal = ParagraphStyle('n',  fontName=F, fontSize=10, leading=14)
    name_s = ParagraphStyle('nm', fontName=F, fontSize=16, leading=20)
    title  = ParagraphStyle('t',  fontName=F, fontSize=20, leading=24, alignment=2)  # 右寄せ
    right  = ParagraphStyle('r',  fontName=F, fontSize=9,  leading=12, alignment=2)

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=A4, leftMargin=18*mm, rightMargin=18*mm,
                            topMargin=15*mm, bottomMargin=15*mm, title='請求書')
    story = []
    issuer_name = (iss or {}).get('name') or 'みかわ 漬物部'
    # 発行元ロゴ（画面表示と同様。最大 46mm×14mm に収める）。全ページ共通なので一度だけ取得。
    logo = _fetch_logo((iss or {}).get('logo_url'), 46*mm, 14*mm)
    for idx, iv in enumerate(invoices):
        if idx:
            story.append(PageBreak())
        # 発行元ブロック（右）
        issuer_html = '<br/>'.join(filter(None, [
            f'<font size=13><b>{issuer_name}</b></font>',
            (f'〒{iss.get("zip")}' if iss.get('zip') else ''),
            (iss.get('address') or ''),
            (f'TEL: {iss.get("phone")}' if iss.get('phone') else ''),
            (f'登録番号: {iss.get("reg_no")}' if iss.get('reg_no') else ''),
            (iss.get('bank') or ''),
        ]))
        # 宛先（左）
        cust_html = '<br/>'.join(filter(None, [
            (f'〒{iv.get("channel_zip")}' if iv.get('channel_zip') else ''),
            (iv.get('channel_address') or ''),
        ]))
        right_cell = [Paragraph('請求書', title), Spacer(1,6), Paragraph(issuer_html, right)]
        if logo:
            content, lw, lh = logo
            img = RLImage(BytesIO(content), width=lw, height=lh)
            img.hAlign = 'RIGHT'
            right_cell += [Spacer(1,6), img]
        header = Table([[
            [Paragraph(cust_html, small) if cust_html else Spacer(1,1),
             Spacer(1,8),
             Paragraph(f'{iv["channel_name"]} 御中', name_s)],
            right_cell,
        ]], colWidths=[95*mm, 79*mm])
        header.setStyle(TableStyle([('VALIGN',(0,0),(-1,-1),'TOP')]))
        story.append(header)
        story.append(Spacer(1,6))
        story.append(Paragraph(f'{y}年{m}月分（月末締め）／発行日：{issue}', right))
        story.append(Spacer(1,6))
        # 請求金額ボックス
        amt_box = Table([[Paragraph('ご請求金額（税込）', normal),
                          Paragraph(f'<b>{_yen(iv["total"])}</b>', ParagraphStyle('big',fontName=F,fontSize=16,alignment=2))]],
                        colWidths=[120*mm, 54*mm])
        amt_box.setStyle(TableStyle([('BACKGROUND',(0,0),(-1,-1),colors.Color(0.95,0.95,0.95)),
                                     ('BOX',(0,0),(-1,-1),0.5,colors.lightgrey),
                                     ('VALIGN',(0,0),(-1,-1),'MIDDLE'),
                                     ('TOPPADDING',(0,0),(-1,-1),8),('BOTTOMPADDING',(0,0),(-1,-1),8),
                                     ('LEFTPADDING',(0,0),(0,0),10),('RIGHTPADDING',(-1,0),(-1,0),10)]))
        story.append(amt_box)
        story.append(Spacer(1,8))
        # 明細
        head = ['納品日','商品名','納品先','数量','単価','金額']
        rows = [head]
        for l in iv['lines']:
            d = (l.get('delivery_date') or l.get('shipped_date') or '')[5:]
            rows.append([d,
                         Paragraph(str(l.get('product_name') or ''), small),
                         Paragraph(str(l.get('dest_name') or '―'), small),
                         f'{int(l.get("qty") or 0):,}',
                         _yen(l.get('unit_price')),
                         _yen(l.get('amount'))])
        tbl = Table(rows, colWidths=[18*mm, 58*mm, 38*mm, 16*mm, 22*mm, 22*mm], repeatRows=1)
        ts = [('FONTNAME',(0,0),(-1,-1),F),('FONTSIZE',(0,0),(-1,-1),9),
              ('GRID',(0,0),(-1,-1),0.4,colors.grey),
              ('BACKGROUND',(0,0),(-1,0),colors.Color(0.91,0.95,0.91)),
              ('ALIGN',(3,1),(5,-1),'RIGHT'),('ALIGN',(0,0),(-1,0),'CENTER'),
              ('ALIGN',(0,1),(0,-1),'CENTER'),
              ('VALIGN',(0,0),(-1,-1),'MIDDLE'),
              ('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3)]
        tbl.setStyle(TableStyle(ts))
        story.append(tbl)
        # 合計
        foot = [['', '小計（税抜）', _yen(iv['subtotal'])]]
        if iv.get('tax10'):
            foot.append(['', f'消費税（軽減税率8%・対象{_yen(iv["sub8"])}）', _yen(iv['tax8'])])
            foot.append(['', f'消費税（10%・対象{_yen(iv["sub10"])}）', _yen(iv['tax10'])])
        else:
            foot.append(['', '消費税（軽減税率8%）', _yen(iv['tax'])])
        foot.append(['', '合計（税込）', _yen(iv['total'])])
        ft = Table(foot, colWidths=[94*mm, 58*mm, 22*mm])
        ft.setStyle(TableStyle([('FONTNAME',(0,0),(-1,-1),F),('FONTSIZE',(0,0),(-1,-1),9),
                                ('ALIGN',(1,0),(2,-1),'RIGHT'),
                                ('LINEABOVE',(1,-1),(2,-1),0.6,colors.grey),
                                ('FONTSIZE',(1,-1),(2,-1),11),
                                ('TOPPADDING',(0,0),(-1,-1),3),('BOTTOMPADDING',(0,0),(-1,-1),3)]))
        story.append(ft)
    doc.build(story)
    return buf.getvalue()

@app.route('/api/invoices/pdf', methods=['GET'])
def invoice_pdf():
    did = dept_id()
    month = request.args.get('month'); ch = request.args.get('channel_id')
    if not month:
        return jsonify({'ok': False, 'error': 'month が必要です'}), 400
    invoices = _compute_invoices(did, month, ch)
    if not invoices:
        return jsonify({'ok': False, 'error': '対象の請求データがありません'}), 404
    dep = get_dept(); iss = (dep.get('config') or {}).get('issuer') or {}
    pdf = build_invoices_pdf(invoices, iss, month)
    if ch and len(invoices) == 1:
        fname = f'請求書_{invoices[0]["channel_name"]}_{month}.pdf'
    else:
        fname = f'請求書_{month}.pdf'
    from io import BytesIO
    return send_file(BytesIO(pdf), mimetype='application/pdf',
                     as_attachment=True, download_name=fname)

# ─── 請求書メール送信（Resend・PDF添付）[フェーズ2] ──────
# 送信に必要な環境変数（Renderで設定）:
#   RESEND_API_KEY     … Resend の API キー
#   INVOICE_FROM_EMAIL … 送信元アドレス（Resendで認証済みドメインのもの）
RESEND_API_KEY     = os.environ.get('RESEND_API_KEY', '')
INVOICE_FROM_EMAIL = os.environ.get('INVOICE_FROM_EMAIL', '')

def _prev_month(d=None):
    d = d or today_jst()
    y, m = d.year, d.month
    return f'{y-1:04d}-12' if m == 1 else f'{y:04d}-{m-1:02d}'

def _invoice_email_html(iv, iss, month):
    y, m = month.split('-')
    issuer_name = (iss or {}).get('name') or 'みかわ 漬物部'
    phone = f'<br>TEL: {iss.get("phone")}' if (iss or {}).get('phone') else ''
    return (
        '<div style="font-family:sans-serif;font-size:14px;color:#222;line-height:1.7">'
        f'<p>{iv.get("channel_name","")} 御中</p>'
        f'<p>いつもお世話になっております。{issuer_name}です。<br>'
        f'{int(y)}年{int(m)}月分のご請求書を添付いたします。ご確認のほど、よろしくお願い申し上げます。</p>'
        f'<p style="font-size:16px"><b>ご請求金額（税込）：{_yen(iv.get("total"))}</b></p>'
        '<hr style="border:none;border-top:1px solid #ddd">'
        f'<p style="font-size:12px;color:#666">{issuer_name}{phone}</p>'
        '<p style="font-size:11px;color:#999">※本メールは送信専用です。ご不明な点はお取引ご担当者までお問い合わせください。</p>'
        '</div>'
    )

def _send_email_resend(to, subject, html, pdf_bytes=None, pdf_name=None):
    """Resend でメールを送る（pdf_bytes があればPDF添付）。
    成功時 (True, message_id) / 失敗時 (False, error)。"""
    if not RESEND_API_KEY or not INVOICE_FROM_EMAIL:
        return False, 'RESEND_API_KEY / INVOICE_FROM_EMAIL が未設定です'
    payload = {
        'from': INVOICE_FROM_EMAIL,
        'to': [to],
        'subject': subject,
        'html': html,
    }
    if pdf_bytes is not None:
        payload['attachments'] = [{
            'filename': pdf_name or 'attachment.pdf',
            'content': base64.b64encode(pdf_bytes).decode('ascii'),
        }]
    try:
        import requests
        r = requests.post('https://api.resend.com/emails',
                          headers={'Authorization': f'Bearer {RESEND_API_KEY}',
                                   'Content-Type': 'application/json'},
                          json=payload, timeout=30)
        if r.status_code >= 400:
            return False, f'Resend {r.status_code}: {r.text[:200]}'
        return True, (r.json() or {}).get('id', '')
    except Exception as e:
        return False, str(e)[:200]

def _save_invoice_pdf(dept_code, month, channel_name, pdf_bytes):
    """送信したPDFを Supabase Storage(bucket: invoices) に保存（ベストエフォート）。"""
    safe = re.sub(r'[\\/:*?"<>|]', '_', channel_name or 'unknown')
    path = f'{dept_code}/{month}/{safe}.pdf'
    try:
        sb.storage.from_('invoices').upload(
            path, pdf_bytes,
            {'content-type': 'application/pdf', 'upsert': 'true'})
        return path
    except Exception:
        return None

def _send_one_invoice(iv, iss, month, dept_code):
    """1請求先へPDF添付メールを送る。結果 dict を返す（メール未登録はスキップ）。"""
    name = iv.get('channel_name', '')
    to = (iv.get('channel_email') or '').strip()
    if not to:
        return {'channel_id': iv.get('channel_id'), 'channel_name': name,
                'status': 'skipped', 'reason': 'メール未登録'}
    pdf = build_invoices_pdf([iv], iss, month)
    _save_invoice_pdf(dept_code, month, name, pdf)
    y, m = month.split('-')
    issuer_name = (iss or {}).get('name') or 'みかわ 漬物部'
    subject = f'【{issuer_name}】{int(y)}年{int(m)}月分 ご請求書'
    fname = f'請求書_{name}_{month}.pdf'
    ok, info = _send_email_resend(to, subject, _invoice_email_html(iv, iss, month), pdf, fname)
    if ok:
        return {'channel_id': iv.get('channel_id'), 'channel_name': name,
                'email': to, 'status': 'sent', 'message_id': info}
    return {'channel_id': iv.get('channel_id'), 'channel_name': name,
            'email': to, 'status': 'failed', 'reason': info}

def _summarize(results):
    sent = [r for r in results if r['status'] == 'sent']
    skipped = [r for r in results if r['status'] == 'skipped']
    failed = [r for r in results if r['status'] == 'failed']
    return {'ok': not failed, 'sent': sent, 'skipped': skipped, 'failed': failed,
            'counts': {'sent': len(sent), 'skipped': len(skipped), 'failed': len(failed)}}

# ─── お知らせメール（新メニュー・年末/盆休み 等）[漬物部] ─────────
def _announcement_email_html(body, iss):
    """お知らせメール本文（プレーンテキストをHTML化）。改行は<br>、末尾に発行元。"""
    import html as _html
    issuer_name = (iss or {}).get('name') or 'みかわ 漬物部'
    phone = f'<br>TEL: {_html.escape(str(iss.get("phone")))}' if (iss or {}).get('phone') else ''
    safe = _html.escape(body or '').replace('\n', '<br>')   # HTMLインジェクション防止
    return (
        '<div style="font-family:sans-serif;font-size:14px;color:#222;line-height:1.8">'
        f'<div>{safe}</div>'
        '<hr style="border:none;border-top:1px solid #ddd;margin:16px 0">'
        f'<p style="font-size:12px;color:#666">{_html.escape(issuer_name)}{phone}</p>'
        '<p style="font-size:11px;color:#999">※本メールは送信専用です。ご返信いただいてもお答えできません。</p>'
        '</div>'
    )

# お知らせメールのテンプレート（部署 config に保存。未保存時は既定を返す）
_DEFAULT_ANNOUNCE_TEMPLATES = [
    {'id': 'newmenu', 'label': '新メニュー',
     'subject': '【みかわ 漬物部】新商品のご案内',
     'body': 'いつもお世話になっております。みかわ 漬物部です。\n\nこのたび新商品を発売いたしましたのでご案内申し上げます。\n\n■ 商品名：\n■ 内容量：\n■ 価格（税抜）：\n■ 発売日：\n\nご注文・お問い合わせをお待ちしております。\n何卒よろしくお願い申し上げます。'},
    {'id': 'yearend', 'label': '年末休業',
     'subject': '【みかわ 漬物部】年末年始 休業のお知らせ',
     'body': 'いつもお世話になっております。みかわ 漬物部です。\n\n誠に勝手ながら、年末年始の休業期間を下記のとおりとさせていただきます。\n\n■ 休業期間：12月　日（　）〜 1月　日（　）\n■ 年内最終出荷：12月　日（　）\n■ 新年出荷開始：1月　日（　）\n\nご注文はお早めにお願いいたします。\nご不便をおかけいたしますが、何卒よろしくお願い申し上げます。'},
    {'id': 'obon', 'label': '盆休み',
     'subject': '【みかわ 漬物部】盆休み 休業のお知らせ',
     'body': 'いつもお世話になっております。みかわ 漬物部です。\n\n誠に勝手ながら、お盆期間中の休業を下記のとおりとさせていただきます。\n\n■ 休業期間：8月　日（　）〜 8月　日（　）\n■ 休業前最終出荷：8月　日（　）\n■ 出荷再開：8月　日（　）\n\nご注文はお早めにお願いいたします。\nご不便をおかけいたしますが、何卒よろしくお願い申し上げます。'},
]

@app.route('/api/announce-templates', methods=['GET'])
def get_announce_templates():
    cfg = (get_dept().get('config') or {})
    tmpls = cfg.get('announce_templates')
    return jsonify(tmpls if isinstance(tmpls, list) and tmpls else _DEFAULT_ANNOUNCE_TEMPLATES)

@app.route('/api/announce-templates', methods=['PUT'])
def put_announce_templates():
    did = dept_id()
    d = request.json or {}
    tmpls = d.get('templates')
    if not isinstance(tmpls, list):
        return jsonify({'ok': False, 'error': 'templates(list) が必要です'}), 400
    clean = []
    for i, t in enumerate(tmpls[:50]):
        if not isinstance(t, dict):
            continue
        clean.append({
            'id': (str(t.get('id') or '').strip() or f'tpl{i}')[:40],
            'label': str(t.get('label') or '').strip()[:40],
            'subject': str(t.get('subject') or '')[:300],
            'body': str(t.get('body') or '')[:8000],
        })
    dep = get_dept(); cfg = dep.get('config') or {}
    cfg['announce_templates'] = clean
    sb.table('hq_departments').update({'config': cfg}).eq('id', did).execute()
    _refresh_departments()
    return jsonify({'ok': True, 'templates': clean})

@app.route('/api/announcement-recipients', methods=['GET'])
def announcement_recipients():
    """お知らせメールの宛先候補（取引先マスタ・有効のみ）。メール有無を付けて返す。"""
    did = dept_id()
    rows = sb.table('hq_channels').select('id,name,email').eq('department_id', did)\
        .eq('active', 1).order('name').execute().data or []
    return jsonify([{'channel_id': c['id'], 'name': c.get('name', ''),
                     'email': (c.get('email') or '').strip()} for c in rows])

@app.route('/api/announcements/send', methods=['POST'])
def announcement_send():
    """お知らせメールを一括送信。body: {subject, body, channel_ids:[...]}。
    宛先は1通ずつ送る（受信者が互いのアドレスを見られないように）。"""
    did = dept_id()
    d = request.json or {}
    subject = (d.get('subject') or '').strip()
    body = (d.get('body') or '').strip()
    if not subject or not body:
        return jsonify({'ok': False, 'error': '件名と本文が必要です'}), 400
    dep = get_dept(); iss = (dep.get('config') or {}).get('issuer') or {}
    chans = sb.table('hq_channels').select('id,name,email').eq('department_id', did)\
        .eq('active', 1).execute().data or []
    ids = d.get('channel_ids')
    if ids:
        idset = {int(x) for x in ids}
        chans = [c for c in chans if c['id'] in idset]
    if not chans:
        return jsonify({'ok': False, 'error': '宛先が選択されていません'}), 400
    html_body = _announcement_email_html(body, iss)
    results = []
    for c in chans:
        to = (c.get('email') or '').strip()
        name = c.get('name', '')
        if not to:
            results.append({'channel_id': c['id'], 'channel_name': name,
                            'status': 'skipped', 'reason': 'メール未登録'})
            continue
        ok, info = _send_email_resend(to, subject, html_body)
        if ok:
            results.append({'channel_id': c['id'], 'channel_name': name,
                            'email': to, 'status': 'sent', 'message_id': info})
        else:
            results.append({'channel_id': c['id'], 'channel_name': name,
                            'email': to, 'status': 'failed', 'reason': info})
    return jsonify(_summarize(results))

@app.route('/api/invoices/send', methods=['POST'])
def invoice_send():
    """1請求先へ請求書PDFをメール送信する。body: {month, channel_id}"""
    did = dept_id()
    d = request.json or {}
    month = d.get('month'); ch = d.get('channel_id')
    if not month or not ch:
        return jsonify({'ok': False, 'error': 'month と channel_id が必要です'}), 400
    invoices = _compute_invoices(did, month, ch)
    if not invoices:
        return jsonify({'ok': False, 'error': '対象の請求データがありません'}), 404
    dep = get_dept(); iss = (dep.get('config') or {}).get('issuer') or {}
    res = _send_one_invoice(invoices[0], iss, month, dep.get('code', 'tsukemono'))
    code = 200 if res['status'] != 'failed' else 502
    return jsonify(_summarize([res])), code

@app.route('/api/invoices/send-all', methods=['POST'])
def invoice_send_all():
    """当月(指定月)の全請求先へ一括メール送信する。body: {month}"""
    did = dept_id()
    d = request.json or {}
    month = d.get('month')
    if not month:
        return jsonify({'ok': False, 'error': 'month が必要です'}), 400
    invoices = _compute_invoices(did, month)
    if not invoices:
        return jsonify({'ok': False, 'error': '対象の請求データがありません'}), 404
    dep = get_dept(); iss = (dep.get('config') or {}).get('issuer') or {}
    code = dep.get('code', 'tsukemono')
    results = [_send_one_invoice(iv, iss, month, code) for iv in invoices]
    return jsonify(_summarize(results))

@app.route('/api/admin/send-invoices', methods=['POST'])
def invoice_send_month_cron():
    """月初に前月分の請求書を自動メール送信する（cron用）。
    対象は config.invoice_auto_email が真の部署。X-Cron-Secret で認証。"""
    secret = os.environ.get('CRON_SECRET', '')
    if secret and request.headers.get('X-Cron-Secret') != secret:
        return jsonify({'error': 'unauthorized'}), 401
    month = (request.json or {}).get('month') or _prev_month()
    _refresh_departments()
    depts = sb.table('hq_departments').select('*').eq('active', 1).execute().data or []
    out = []
    for dp in depts:
        cfg = dp.get('config') or {}
        if not cfg.get('invoice_auto_email'):
            continue
        iss = cfg.get('issuer') or {}
        invoices = _compute_invoices(dp['id'], month)
        results = [_send_one_invoice(iv, iss, month, dp.get('code', 'tsukemono')) for iv in invoices]
        out.append({'dept': dp.get('code'), 'month': month, **_summarize(results)})
    return jsonify({'ok': True, 'month': month, 'departments': out})

# ─── 送り状CSV連携（福山通運 iSTAR / 佐川急便 e飛伝）[漬物部] ──────
# 出荷登録（1明細＝1送り状）から、各社の送り状発行システム取込用CSVを書き出す。
# 届け先は住所べた書き（名前・〒・住所・電話）。個口数は書き出し時に指定（既定1）。
# ※ 列レイアウトは暫定。各社アカウントの取込テンプレート仕様に合わせて要調整。
def _ymd_slash(s):
    s = (s or '')[:10]
    return s.replace('-', '/') if s else ''

def _resolve_label_rows(did, start, end, status=None, ids=None):
    """出荷(納品予定日 start〜end)を送り状1行ずつに展開し、届け先住所を解決して返す。"""
    q = sb.table('hq_shipments').select('*').eq('department_id', did)
    if ids:
        q = q.in_('id', ids)
    else:
        q = q.gte('delivery_date', start).lte('delivery_date', end)
        if status:
            q = q.eq('status', status)
    ships = q.order('delivery_date').order('id').execute().data or []
    prods = {p['id']: p['name'] for p in sb.table('hq_products').select('id,name').eq('department_id', did).execute().data}
    chans = {c['id']: c for c in sb.table('hq_channels').select('id,name,zip,address,phone').eq('department_id', did).execute().data}
    dests = {d['id']: d for d in sb.table('hq_delivery_destinations')
             .select('*').eq('department_id', did).execute().data}
    rows = []
    for s in ships:
        did_ = s.get('dest_id')
        fukutsu_id = sagawa_id = place = ''
        if did_ and did_ in dests:
            dd = dests[did_]
            name = dd.get('name') or s.get('dest_name') or ''
            zip_, addr, tel = dd.get('zip',''), dd.get('address',''), dd.get('phone','')
            fukutsu_id = (dd.get('fukutsu_id') or '').strip()
            sagawa_id = (dd.get('sagawa_id') or '').strip()
            place = (dd.get('place_name') or '').strip()
            src = 'dest'
        elif not (s.get('dest_name') or '').strip():
            ci = chans.get(s['channel_id'], {})
            name = ci.get('name', '')
            zip_, addr, tel = ci.get('zip',''), ci.get('address',''), ci.get('phone','')
            src = 'channel'
        else:
            name = s.get('dest_name') or ''
            zip_, addr, tel = '', '', ''
            src = 'adhoc'
        is_freight = s.get('item_type') == 'freight'
        pname = (s.get('item_name') or '送料') if is_freight else prods.get(s.get('product_id'), '')
        # ID連携可否：対応するマスタIDが登録されていれば True（CSVで住所べた書きの代わりにID連携を優先）
        has_id = bool(fukutsu_id or sagawa_id)
        rows.append({
            'shipment_id': s['id'], 'order_date': s.get('order_date',''),
            'delivery_date': s.get('delivery_date',''), 'status': s.get('status',''),
            'channel_id': s['channel_id'], 'channel_name': chans.get(s['channel_id'],{}).get('name',''),
            'dest_name': name, 'place_name': place, 'ship_name': place or name,
            'zip': zip_ or '', 'address': addr or '', 'phone': tel or '',
            'fukutsu_id': fukutsu_id, 'sagawa_id': sagawa_id,
            'addr_source': src, 'product_name': pname, 'qty': s.get('qty',0) or 0,
            # ID連携できる行は住所未登録でも出力可とみなす（相手システムがマスタから補完）
            'complete': bool(name and zip_ and addr and tel) or has_id,
        })
    return rows

@app.route('/api/shipping-labels', methods=['GET'])
def get_shipping_labels():
    did = dept_id()
    start = request.args.get('start'); end = request.args.get('end')
    if not (start and end):
        return jsonify({'ok': False, 'error': 'start/end が必要です'}), 400
    return jsonify(_resolve_label_rows(did, start, end, request.args.get('status')))

def _csv_fukutsu(rows, iss, boxes):
    """福山通運 iSTAR 取込CSV（ヘッダ有）【暫定レイアウト】。
    お届け先ライブラリ登録番号(fukutsu_id)があればID連携を優先（住所は相手マスタ補完
    のため空欄）、無ければ住所べた書き。宛先名は納品場所名(ship_name)を使用。"""
    shipper = (iss or {}).get('fukutsu_shipper_code', '')
    header = ['荷送人コード','ライブラリ登録番号','お届け先電話番号','お届け先郵便番号','お届け先住所',
              'お届け先住所(続き)','お届け先名称','個数','品名','出荷予定日','代引金額','便種','備考']
    out = [header]
    for r in rows:
        code = r.get('fukutsu_id') or ''
        if code:   # ID連携：住所べた書きは省略（相手システムがマスタから補完）
            tel, zip_, addr = '', '', ''
        else:
            tel, zip_, addr = r['phone'], r['zip'], r['address']
        out.append([shipper, code, tel, zip_, addr, '', r.get('ship_name') or r['dest_name'],
                    boxes.get(r['shipment_id'], 1), r['product_name'],
                    _ymd_slash(r['delivery_date']), '', '', ''])
    return out

def _csv_sagawa(rows, iss, boxes):
    """佐川急便 e飛伝III 取込CSV（ヘッダ有）【暫定レイアウト】。
    お届け先マスタID(sagawa_id)があればID連携を優先（住所は空欄）、無ければ住所べた書き。
    宛先名は納品場所名(ship_name)を使用。"""
    header = ['お届け先コード','お届け先電話番号','お届け先郵便番号','お届け先住所1','お届け先住所2',
              'お届け先名称1','ご依頼主電話番号','ご依頼主郵便番号','ご依頼主住所1','ご依頼主名称1',
              '出荷個数','品名1','出荷予定日','代引金額','クール区分','備考']
    si = (iss or {})
    out = [header]
    for r in rows:
        code = r.get('sagawa_id') or ''
        if code:   # ID連携：住所べた書きは省略
            tel, zip_, addr = '', '', ''
        else:
            tel, zip_, addr = r['phone'], r['zip'], r['address']
        out.append([code, tel, zip_, addr, '', r.get('ship_name') or r['dest_name'],
                    si.get('phone',''), si.get('zip',''), si.get('address',''), si.get('name',''),
                    boxes.get(r['shipment_id'], 1), r['product_name'],
                    _ymd_slash(r['delivery_date']), '', '', ''])
    return out

@app.route('/api/shipping-labels/csv', methods=['POST'])
def shipping_labels_csv():
    """選択した出荷から送り状CSVを生成（CP932）。body: {carrier, items:[{shipment_id,boxes}]}"""
    did = dept_id()
    d = request.json or {}
    carrier = d.get('carrier')
    items = d.get('items') or []
    if carrier not in ('fukutsu', 'sagawa'):
        return jsonify({'ok': False, 'error': 'carrier は fukutsu か sagawa'}), 400
    if not items:
        return jsonify({'ok': False, 'error': '対象が選択されていません'}), 400
    ids = [int(it['shipment_id']) for it in items if it.get('shipment_id')]
    boxes = {int(it['shipment_id']): max(1, int(it.get('boxes') or 1)) for it in items if it.get('shipment_id')}
    rowmap = {r['shipment_id']: r for r in _resolve_label_rows(did, None, None, ids=ids)}
    rows = [rowmap[i] for i in ids if i in rowmap]  # 選択順を保持
    builder = _csv_fukutsu if carrier == 'fukutsu' else _csv_sagawa
    dep = get_dept(); iss = (dep.get('config') or {}).get('issuer') or {}
    table = builder(rows, iss, boxes)
    import csv, io
    sio = io.StringIO()
    csv.writer(sio, lineterminator='\r\n').writerows(table)
    data = sio.getvalue().encode('cp932', errors='replace')
    from io import BytesIO
    label = '福山' if carrier == 'fukutsu' else '佐川'
    fname = f'送り状_{label}_{today_jst().isoformat()}.csv'
    return send_file(BytesIO(data), mimetype='text/csv', as_attachment=True, download_name=fname)

# ─── 売上分析（納品予定日ベース・漬物部）──────
def _shift_year(date_str, delta):
    """YYYY-MM-DD を delta 年ずらす。2/29 など存在しない日付は月末へ丸める。"""
    y, m, d = map(int, date_str[:10].split('-'))
    y += delta
    last = calendar.monthrange(y, m)[1]
    return f'{y:04d}-{m:02d}-{min(d, last):02d}'

def _agg_ships(did, start, end, prods, chans, want_lines=True):
    """[start, end] の出荷を納品予定日ベースで集計して内部 dict を返す。"""
    ships = sb.table('hq_shipments').select('*').eq('department_id',did)\
        .gte('delivery_date',start).lte('delivery_date',end).order('delivery_date').order('id').execute().data
    lines = []
    by_date, by_ch, by_pr, by_dest = {}, {}, {}, {}
    total_qty = total_amount = 0
    for s in ships:
        qty = s['qty'] or 0; up = s['unit_price'] or 0; amt = qty*up
        dest = s.get('dest_name') or '（納品先なし）'
        cid = s['channel_id']; pid = s['product_id']
        is_freight = s.get('item_type') == 'freight'
        pname = (s.get('item_name') or '送料') if is_freight else prods.get(pid,'')
        pkey  = 'freight' if is_freight else pid
        if want_lines:
            lines.append({'id':s['id'],'order_date':s['order_date'],'delivery_date':s.get('delivery_date',''),
                          'channel_id':cid,'channel_name':chans.get(cid,''),'dest_name':s.get('dest_name',''),
                          'product_id':pid,'product_name':pname,'qty':qty,'unit_price':up,
                          'amount':amt,'status':s['status']})
        total_qty += qty; total_amount += amt
        def acc(dct, key, name):
            e = dct.setdefault(key, {'name':name,'qty':0,'amount':0})
            e['qty'] += qty; e['amount'] += amt
        d = s.get('delivery_date') or ''
        bd = by_date.setdefault(d, {'qty':0,'amount':0}); bd['qty']+=qty; bd['amount']+=amt
        acc(by_ch, cid, chans.get(cid,''))
        acc(by_pr, pkey, pname)
        acc(by_dest, dest, dest)
    return {'lines':lines,'by_date':by_date,'by_ch':by_ch,'by_pr':by_pr,'by_dest':by_dest,
            'total_qty':total_qty,'total_amount':total_amount}

@app.route('/api/shipment-analysis', methods=['GET'])
def shipment_analysis():
    """出荷を納品予定日ベースで、日別明細＋取引先別／商品別／納品先別で集計。
    期間指定（start/end）と前年同期比（compare=1）に対応。month 指定は当月範囲へ変換。"""
    did = dept_id()
    start = request.args.get('start'); end = request.args.get('end')
    month = request.args.get('month')
    if not (start and end):
        if month:
            y, m = map(int, month.split('-'))
            last = calendar.monthrange(y, m)[1]
            start, end = f'{month}-01', f'{month}-{last:02d}'
        else:
            return jsonify({'ok': False, 'error': 'start/end もしくは month が必要です'}), 400
    if start > end:
        start, end = end, start
    compare = request.args.get('compare') in ('1', 'true', 'yes')
    prods = {p['id']:p['name'] for p in sb.table('hq_products').select('id,name').eq('department_id',did).execute().data}
    chans = {c['id']:c['name'] for c in sb.table('hq_channels').select('id,name').eq('department_id',did).execute().data}
    cur = _agg_ships(did, start, end, prods, chans, want_lines=True)
    prev = None
    if compare:
        ps, pe = _shift_year(start, -1), _shift_year(end, -1)
        pv = _agg_ships(did, ps, pe, prods, chans, want_lines=False)
        prev = {'start':ps, 'end':pe, 'total_qty':pv['total_qty'], 'total_amount':pv['total_amount'],
                'by_ch':{k:v['amount'] for k,v in pv['by_ch'].items()},
                'by_pr':{k:v['amount'] for k,v in pv['by_pr'].items()},
                'by_dest':{k:v['amount'] for k,v in pv['by_dest'].items()}}
    def _mk(dct, idkey, prevmap):
        out = []
        for k, v in dct.items():
            it = {idkey:k, **v}
            if prev is not None:
                it['prev_amount'] = prevmap.get(k, 0)
            out.append(it)
        out.sort(key=lambda x:-x['amount'])
        return out
    pch = prev['by_ch'] if prev else {}
    ppr = prev['by_pr'] if prev else {}
    pds = prev['by_dest'] if prev else {}
    days   = [{'date':k, **v} for k,v in sorted(cur['by_date'].items())]
    chs    = _mk(cur['by_ch'], 'channel_id', pch)
    prs    = _mk(cur['by_pr'], 'product_id', ppr)
    dests  = _mk(cur['by_dest'], 'dest_key', pds)
    resp = {'start':start, 'end':end, 'month':month,
            'total_qty':cur['total_qty'], 'total_amount':cur['total_amount'],
            'lines':cur['lines'], 'by_date':days,
            'by_channel':chs, 'by_product':prs, 'by_dest':dests, 'compare':compare}
    if prev is not None:
        resp['prev'] = {'start':prev['start'], 'end':prev['end'],
                        'total_qty':prev['total_qty'], 'total_amount':prev['total_amount']}
    return jsonify(resp)

# ─── 製造数ベースの月次・年次サマリ（漬物部）──
@app.route('/api/production-summary', methods=['GET'])
def production_summary():
    did = dept_id()
    month = request.args.get('month'); year = request.args.get('year')
    prods = {p['id']:p for p in sb.table('hq_products').select('id,name,category,price').eq('department_id',did).execute().data}
    def price_of(pid): return (prods.get(pid,{}).get('price') or 0)
    if month:
        y, m = map(int, month.split('-')); last = calendar.monthrange(y, m)[1]
        rows = sb.table('hq_production').select('date,product_id,qty').eq('department_id',did).eq('kind','manufacture')\
            .gte('date',f'{month}-01').lte('date',f'{month}-{last:02d}').execute().data
        per = {}
        for r in rows:
            per[r['product_id']] = per.get(r['product_id'],0) + (r['qty'] or 0)
        products, total_qty, total_val = [], 0, 0
        for pid, qty in per.items():
            p = prods.get(pid,{}); price = price_of(pid); val = qty*price
            products.append({'product_id':pid,'name':p.get('name',''),'category':p.get('category',''),
                             'qty':qty,'price':price,'amount':val})
            total_qty += qty; total_val += val
        products.sort(key=lambda x:(x['category'],x['name']))
        daily = {}
        for r in rows:
            daily[r['date']] = daily.get(r['date'],0) + (r['qty'] or 0)*price_of(r['product_id'])
        days = [{'date':k,'amount':daily[k]} for k in sorted(daily)]
        return jsonify({'month':month,'products':products,'days':days,'total_qty':total_qty,'total_amount':total_val})
    if year:
        rows = sb.table('hq_production').select('date,product_id,qty').eq('department_id',did).eq('kind','manufacture')\
            .gte('date',f'{year}-01-01').lte('date',f'{year}-12-31').execute().data
        per, months_total, total_qty, total_val = {}, {}, 0, 0
        for r in rows:
            pid = r['product_id']; mo = r['date'][:7]; qty = r['qty'] or 0; price = price_of(pid)
            per.setdefault(pid,{})[mo] = per.setdefault(pid,{}).get(mo,0) + qty
            months_total[mo] = months_total.get(mo,0) + qty*price
            total_qty += qty; total_val += qty*price
        products = []
        for pid, mm in per.items():
            p = prods.get(pid,{}); price = price_of(pid); tot = sum(mm.values())
            products.append({'product_id':pid,'name':p.get('name',''),'category':p.get('category',''),
                             'price':price,'months':mm,'qty':tot,'amount':tot*price})
        products.sort(key=lambda x:(x['category'],x['name']))
        return jsonify({'year':year,'products':products,'months':[f'{year}-{i:02d}' for i in range(1,13)],
                        'months_total':months_total,'total_qty':total_qty,'total_amount':total_val})
    return jsonify({'error':'month or year required'}), 400

# ─── カテゴリマスタ ───────────────────────────
@app.route('/api/categories', methods=['GET'])
def get_categories():
    q = sb.table('hq_categories').select('*').eq('department_id',dept_id())
    if request.args.get('include_inactive') != '1':
        q = q.eq('active',1)
    r = q.order('sort_order').order('id').execute()
    return jsonify(r.data)

@app.route('/api/categories', methods=['POST'])
def add_category():
    d = request.json
    name = (d.get('name') or '').strip()
    if not name:
        return jsonify({'ok': False, 'error': 'カテゴリ名が空です'}), 400
    did = dept_id()
    r = sb.table('hq_categories').select('sort_order').eq('department_id',did).order('sort_order', desc=True).limit(1).execute()
    max_order = r.data[0]['sort_order'] if r.data else 0
    try:
        sb.table('hq_categories').insert({'name':name,'sort_order':max_order+1,'department_id':did}).execute()
    except Exception as e:
        return jsonify({'ok': False, 'error': '同名のカテゴリが既にあります'}), 400
    return jsonify({'ok': True})

@app.route('/api/categories/<int:cid>', methods=['PUT'])
def update_category(cid):
    d = request.json
    did = dept_id()
    new_name = (d.get('name') or '').strip()
    if not new_name:
        return jsonify({'ok': False, 'error': 'カテゴリ名が空です'}), 400
    old = sb.table('hq_categories').select('name').eq('id',cid).eq('department_id',did).execute().data
    if not old:
        return jsonify({'ok': False, 'error': 'not found'}), 404
    old_name = old[0]['name']
    sb.table('hq_categories').update({
        'name':new_name,'sort_order':d.get('sort_order',0),'active':d.get('active',1)
    }).eq('id',cid).eq('department_id',did).execute()
    # リネーム時は使用中商品もカスケード更新（同一部署内のみ）
    if old_name != new_name:
        sb.table('hq_products').update({'category':new_name}).eq('category',old_name).eq('department_id',did).execute()
    return jsonify({'ok': True})

@app.route('/api/categories/<int:cid>', methods=['DELETE'])
def delete_category(cid):
    did = dept_id()
    r = sb.table('hq_categories').select('name').eq('id',cid).eq('department_id',did).execute().data
    if not r:
        return jsonify({'ok': False, 'error': 'not found'}), 404
    name = r[0]['name']
    used = sb.table('hq_products').select('id').eq('category',name).eq('department_id',did).execute().data
    if used:
        return jsonify({'ok': False, 'error': f'使用中の商品が{len(used)}件あるため削除できません'}), 400
    sb.table('hq_subcategories').delete().eq('category_id',cid).execute()
    sb.table('hq_categories').delete().eq('id',cid).eq('department_id',did).execute()
    return jsonify({'ok': True})

@app.route('/api/subcategories', methods=['GET'])
def get_subcategories():
    q = sb.table('hq_subcategories').select('*').eq('department_id',dept_id())
    if request.args.get('include_inactive') != '1':
        q = q.eq('active',1)
    cat_id = request.args.get('category_id')
    if cat_id:
        q = q.eq('category_id', int(cat_id))
    r = q.order('category_id').order('sort_order').order('id').execute()
    return jsonify(r.data)

@app.route('/api/subcategories', methods=['POST'])
def add_subcategory():
    d = request.json
    name = (d.get('name') or '').strip()
    cat_id = d.get('category_id')
    if not name or not cat_id:
        return jsonify({'ok': False, 'error': 'カテゴリ・サブカテゴリ名が必要です'}), 400
    did = dept_id()
    r = sb.table('hq_subcategories').select('sort_order').eq('category_id',cat_id).order('sort_order', desc=True).limit(1).execute()
    max_order = r.data[0]['sort_order'] if r.data else 0
    try:
        sb.table('hq_subcategories').insert({'category_id':cat_id,'name':name,'sort_order':max_order+1,'department_id':did}).execute()
    except Exception:
        return jsonify({'ok': False, 'error': '同名のサブカテゴリが既にあります'}), 400
    return jsonify({'ok': True})

@app.route('/api/subcategories/<int:sid>', methods=['PUT'])
def update_subcategory(sid):
    d = request.json
    new_name = (d.get('name') or '').strip()
    if not new_name:
        return jsonify({'ok': False, 'error': 'サブカテゴリ名が空です'}), 400
    did = dept_id()
    old = sb.table('hq_subcategories').select('name,category_id').eq('id',sid).eq('department_id',did).execute().data
    if not old:
        return jsonify({'ok': False, 'error': 'not found'}), 404
    old_name = old[0]['name']
    cat_id   = old[0]['category_id']
    sb.table('hq_subcategories').update({
        'name':new_name,'sort_order':d.get('sort_order',0),'active':d.get('active',1)
    }).eq('id',sid).eq('department_id',did).execute()
    # 同カテゴリ内のリネームのみカスケード
    if old_name != new_name:
        cat = sb.table('hq_categories').select('name').eq('id',cat_id).execute().data
        if cat:
            sb.table('hq_products').update({'subcategory':new_name}).eq('category',cat[0]['name']).eq('subcategory',old_name).eq('department_id',did).execute()
    return jsonify({'ok': True})

@app.route('/api/subcategories/<int:sid>', methods=['DELETE'])
def delete_subcategory(sid):
    did = dept_id()
    r = sb.table('hq_subcategories').select('name,category_id').eq('id',sid).eq('department_id',did).execute().data
    if not r:
        return jsonify({'ok': False, 'error': 'not found'}), 404
    name   = r[0]['name']
    cat_id = r[0]['category_id']
    cat = sb.table('hq_categories').select('name').eq('id',cat_id).execute().data
    if cat:
        used = sb.table('hq_products').select('id').eq('category',cat[0]['name']).eq('subcategory',name).eq('department_id',did).execute().data
        if used:
            return jsonify({'ok': False, 'error': f'使用中の商品が{len(used)}件あるため削除できません'}), 400
    sb.table('hq_subcategories').delete().eq('id',sid).eq('department_id',did).execute()
    return jsonify({'ok': True})

# ─── 週間献立 ──────────────────────────────────
@app.route('/api/weekly-menus', methods=['GET'])
def get_weekly_menus():
    week_start = request.args.get('week_start')
    r = sb.table('hq_weekly_menus').select('*').eq('department_id',dept_id()).eq('week_start',week_start).order('day_of_week').order('id').execute()
    return jsonify(r.data)

@app.route('/api/weekly-menus', methods=['POST'])
def save_weekly_menus():
    d = request.json
    did = dept_id()
    sb.table('hq_weekly_menus').delete().eq('department_id',did).eq('week_start',d['week_start']).execute()
    rows = [{'week_start':d['week_start'],'day_of_week':m['day_of_week'],'category':m['category'],'menu_name':m['menu_name'],'department_id':did}
            for m in d['menus'] if m.get('menu_name','').strip()]
    if rows:
        sb.table('hq_weekly_menus').insert(rows).execute()
    return jsonify({'ok': True})

@app.route('/api/weekly-menus/week-copy', methods=['POST'])
def copy_weekly_menus():
    d = request.json
    did = dept_id()
    src, dst = d['src_start'], d['dst_start']
    r = sb.table('hq_weekly_menus').select('*').eq('department_id',did).eq('week_start',src).execute()
    sb.table('hq_weekly_menus').delete().eq('department_id',did).eq('week_start',dst).execute()
    rows = [{'week_start':dst,'day_of_week':m['day_of_week'],'category':m['category'],'menu_name':m['menu_name'],'department_id':did} for m in r.data]
    if rows:
        sb.table('hq_weekly_menus').insert(rows).execute()
    return jsonify({'ok': True, 'copied': len(rows)})

# ─── 出荷指示書（計画）────────────────────────
@app.route('/api/shipping-plans', methods=['GET'])
def get_shipping_plans():
    date_from = request.args.get('date_from')
    date_to   = request.args.get('date_to', date_from)
    plans = sb.table('hq_shipping_plans').select('*').eq('department_id',dept_id()).gte('date',date_from).lte('date',date_to).execute().data
    if not plans:
        return jsonify([])
    pids = list({p['product_id'] for p in plans})
    cids = list({p['channel_id']  for p in plans})
    prods = {p['id']:p for p in sb.table('hq_products').select('id,name,price,category').in_('id',pids).execute().data}
    chans = {c['id']:c for c in sb.table('hq_channels').select('id,name,sort_order').in_('id',cids).execute().data}
    result = []
    for p in plans:
        row = dict(p)
        pr = prods.get(p['product_id'],{}); ch = chans.get(p['channel_id'],{})
        row.update({'product_name':pr.get('name',''),'price':pr.get('price',0),'category':pr.get('category',''),'channel_name':ch.get('name',''),'sort_order':ch.get('sort_order',0)})
        result.append(row)
    result.sort(key=lambda x:(x['date'],x.get('category',''),x.get('product_id',0),x.get('sort_order',0)))
    return jsonify(result)

@app.route('/api/shipping-plans/bulk', methods=['POST'])
def bulk_save_plans():
    payload = request.json
    # 新フォーマット {dates, items} と旧フォーマット [items] の両対応
    if isinstance(payload, list):
        items = payload
        dates = list({d['date'] for d in items})
    else:
        items = payload.get('items', [])
        dates = payload.get('dates') or list({d['date'] for d in items})
    did = dept_id()
    # スパース化：送信日付の既存行を一度全削除し、planned_qty>0 のみ再挿入する。
    for date in dates:
        sb.table('hq_shipping_plans').delete().eq('department_id',did).eq('date',date).execute()
    rows = [{'date':d['date'],'product_id':d['product_id'],'channel_id':d['channel_id'],
             'planned_qty':d['planned_qty'],'note':d.get('note',''),'department_id':did}
            for d in items if d['planned_qty'] > 0]
    if rows:
        sb.table('hq_shipping_plans').insert(rows).execute()
    return jsonify({'ok': True, 'count': len(rows)})

@app.route('/api/shipping-plans/week-copy', methods=['POST'])
def copy_week_plan():
    d         = request.json
    src_from  = d['src_from']; src_to = d['src_to']; dst_from = d['dst_from']
    did       = dept_id()
    diff      = (datetime.strptime(dst_from,'%Y-%m-%d') - datetime.strptime(src_from,'%Y-%m-%d')).days
    # Supabase のデフォルト1000行制限に当たって週後半（金・土）が欠ける問題を避けるため
    # 日付ごとにクエリを分割。planned_qty=0 の行はコピー対象外。
    rows = []
    cur = datetime.strptime(src_from,'%Y-%m-%d')
    end = datetime.strptime(src_to,  '%Y-%m-%d')
    while cur <= end:
        day_str = cur.strftime('%Y-%m-%d')
        rows.extend(sb.table('hq_shipping_plans').select('*').eq('department_id',did).eq('date',day_str).gt('planned_qty',0).execute().data)
        cur += timedelta(days=1)
    new_rows  = [{'date':(datetime.strptime(r['date'],'%Y-%m-%d')+timedelta(days=diff)).strftime('%Y-%m-%d'),
                  'product_id':r['product_id'],'channel_id':r['channel_id'],'planned_qty':r['planned_qty'],'department_id':did} for r in rows]
    if new_rows:
        sb.table('hq_shipping_plans').upsert(new_rows, on_conflict='date,product_id,channel_id').execute()
    return jsonify({'ok': True, 'copied': len(rows)})

# ─── 出荷実績 ─────────────────────────────────
@app.route('/api/shipping-actuals', methods=['GET'])
def get_shipping_actuals():
    target_date = request.args.get('date')
    did = dept_id()
    actuals = sb.table('hq_shipping_actuals').select('*').eq('department_id',did).eq('date',target_date).execute().data
    plans   = sb.table('hq_shipping_plans').select('product_id,channel_id,planned_qty').eq('department_id',did).eq('date',target_date).execute().data
    plan_map = {(p['product_id'],p['channel_id']):p['planned_qty'] for p in plans}
    if not actuals:
        return jsonify([])
    pids = list({a['product_id'] for a in actuals})
    cids = list({a['channel_id']  for a in actuals})
    prods = {p['id']:p for p in sb.table('hq_products').select('id,name,price,category').in_('id',pids).execute().data}
    chans = {c['id']:c for c in sb.table('hq_channels').select('id,name,sort_order').in_('id',cids).execute().data}
    result = []
    for a in actuals:
        row = dict(a); pr = prods.get(a['product_id'],{}); ch = chans.get(a['channel_id'],{})
        row.update({'product_name':pr.get('name',''),'price':pr.get('price',0),'category':pr.get('category',''),
                    'channel_name':ch.get('name',''),'sort_order':ch.get('sort_order',0),
                    'planned_qty':plan_map.get((a['product_id'],a['channel_id']),0)})
        result.append(row)
    return jsonify(result)

@app.route('/api/shipping-actuals/init', methods=['POST'])
def init_actuals_from_plan():
    body = request.json or {}
    target_date = body.get('date')
    # only_empty=True: 既に実績が入っている (product_id, channel_id) は触らず、
    # 空欄（未入力）のセルだけ計画値で補完する（調整保存→実績反映で手入力を消さないため）。
    only_empty = bool(body.get('only_empty'))
    did = dept_id()
    plans = sb.table('hq_shipping_plans').select('*').eq('department_id',did).eq('date',target_date).gt('planned_qty',0).execute().data
    pids  = list({p['product_id'] for p in plans})
    prods = {p['id']:p for p in sb.table('hq_products').select('id,price').in_('id',pids).execute().data} if pids else {}
    filled = set()
    if only_empty:
        ex = sb.table('hq_shipping_actuals').select('product_id,channel_id,actual_qty')\
            .eq('department_id',did).eq('date',target_date).execute().data
        filled = {(r['product_id'], r['channel_id']) for r in ex if (r.get('actual_qty') or 0) > 0}
    rows  = [{'date':target_date,'product_id':p['product_id'],'channel_id':p['channel_id'],
              'actual_qty':p['planned_qty'],'actual_amount':p['planned_qty']*prods.get(p['product_id'],{}).get('price',0),'department_id':did}
             for p in plans if (p['product_id'], p['channel_id']) not in filled]
    if rows:
        sb.table('hq_shipping_actuals').upsert(rows, on_conflict='date,product_id,channel_id').execute()
    return jsonify({'ok': True})

@app.route('/api/shipping-actuals/bulk', methods=['POST'])
def bulk_save_actuals():
    payload = request.json
    # 新フォーマット {dates, items} と旧フォーマット [items] の両対応
    if isinstance(payload, list):
        items = payload
        dates = list({d['date'] for d in items})
    else:
        items = payload.get('items', [])
        dates = payload.get('dates') or list({d['date'] for d in items})
    dep = get_dept(); did = dep['id']; cfg = dep.get('config') or {}
    pids  = list({d['product_id'] for d in items})
    prods = {p['id']:p['price'] for p in sb.table('hq_products').select('id,price').in_('id',pids).execute().data} if pids else {}
    def price_of(d):
        up = d.get('unit_price')
        return up if up is not None and up != '' else prods.get(d['product_id'], 0)
    # スパース化：送信日付の既存行を一度削除し、actual_qty>0 の行だけ再挿入する。
    for date in dates:
        sb.table('hq_shipping_actuals').delete().eq('department_id',did).eq('date',date).execute()
    rows = [{'date':d['date'],'product_id':d['product_id'],'channel_id':d['channel_id'],
             'actual_qty':d['actual_qty'],'actual_amount':d['actual_qty']*price_of(d),'department_id':did}
            for d in items if d['actual_qty'] > 0]
    if rows:
        sb.table('hq_shipping_actuals').insert(rows).execute()

    # 既存日報があれば自動で再生成（カード値・月次集計を実績と一致させる）
    # dates は payload からの明示的リストを使う（全クリア時にも sync を効かせるため）
    # ただし確定済み（finalized_at IS NOT NULL）は上書きしない
    sync_keys = ['total_sales','material_cost','labor_cost','expense','profit','labor_productivity',
                 'total_hours','west_sales','south_sales','other_sales','separate_orders']
    for date in dates:
        stored = sb.table('hq_daily_reports').select('expense,finalized_at').eq('department_id',did).eq('date',date).execute().data
        if not stored or stored[0].get('finalized_at'):
            continue
        calc = calc_daily_report(date, did, cfg, expense_override=stored[0].get('expense'))
        sb.table('hq_daily_reports').update({k:calc[k] for k in sync_keys}).eq('department_id',did).eq('date',date).execute()
    return jsonify({'ok': True})

# ─── メンバーマスタ ───────────────────────────
@app.route('/api/members', methods=['GET'])
def get_members():
    r = sb.table('hq_members').select('*').eq('active',1).order('id').execute()
    return jsonify(r.data)

@app.route('/api/members', methods=['POST'])
def add_member():
    if not is_hq_request():
        return jsonify({'ok': False, 'error': 'メンバー編集は本部のみ可能です'}), 403
    d = request.json
    sb.table('hq_members').insert({'name':d['name'],'hourly_wage':d.get('hourly_wage',0),'active':1}).execute()
    return jsonify({'ok': True})

@app.route('/api/members/<int:mid>', methods=['PUT'])
def update_member(mid):
    if not is_hq_request():
        return jsonify({'ok': False, 'error': 'メンバー編集は本部のみ可能です'}), 403
    d = request.json
    sb.table('hq_members').update({'name':d['name'],'hourly_wage':d.get('hourly_wage',0),'active':d.get('active',1)}).eq('id',mid).execute()
    return jsonify({'ok': True})

# ─── チェックリスト（衛生管理：HACCP＋α） ──────
# period_type: 'daily' | 'monthly'
# period_key : daily='YYYY-MM-DD' / monthly='YYYY-MM'
@app.route('/api/checklist', methods=['GET'])
def get_checklist():
    pt = request.args.get('period_type')
    pk = request.args.get('period_key')
    r = sb.table('hq_checklist_records').select('*').eq('department_id',dept_id()).eq('period_type',pt).eq('period_key',pk).execute()
    return jsonify(r.data)

@app.route('/api/checklist', methods=['POST'])
def save_checklist():
    d  = request.json
    did = dept_id()
    pt = d['period_type']
    pk = d['period_key']
    by = d.get('checked_by','')
    sb.table('hq_checklist_records').delete().eq('department_id',did).eq('period_type',pt).eq('period_key',pk).execute()
    rows = []
    for it in d.get('items', []):
        note = (it.get('note') or '').strip()
        if not (it.get('checked') or note):
            continue
        row = {'period_type':pt,'period_key':pk,'item_key':it['item_key'],
               'checked':bool(it.get('checked')) or bool(note),'checked_by':by,'department_id':did}
        if note:
            row['note'] = note   # 温度などの記録値。note 列が無い環境では値入力時のみ列を要求する
        rows.append(row)
    if rows:
        sb.table('hq_checklist_records').insert(rows).execute()
    return jsonify({'ok': True})

# ─── 衛生作業リスト（週1/月2/月1の実施記録）──────────────
# hq_checklist_records を流用。period_type='sanitation'、period_key=実施日 'YYYY-MM-DD'。
# GET は項目ごとの最新実施日を返す（{item_key: {date, by}}）。
@app.route('/api/sanitation', methods=['GET'])
def get_sanitation():
    r = (sb.table('hq_checklist_records')
           .select('item_key,period_key,checked_by')
           .eq('department_id', dept_id())
           .eq('period_type', 'sanitation')
           .order('period_key', desc=True).execute())
    latest = {}
    for row in (r.data or []):
        k = row['item_key']
        if k not in latest:
            latest[k] = {'date': row['period_key'], 'by': row.get('checked_by', '')}
    return jsonify(latest)

@app.route('/api/sanitation', methods=['POST'])
def do_sanitation():
    d   = request.json
    did = dept_id()
    item = d['item_key']
    by   = d.get('checked_by', '')
    day  = d.get('date') or today_jst().isoformat()
    sb.table('hq_checklist_records').delete().eq('department_id', did) \
        .eq('period_type', 'sanitation').eq('period_key', day).eq('item_key', item).execute()
    sb.table('hq_checklist_records').insert({
        'period_type': 'sanitation', 'period_key': day, 'item_key': item,
        'checked': True, 'checked_by': by, 'department_id': did
    }).execute()
    return jsonify({'ok': True, 'date': day})

# ─── シフト ────────────────────────────────────
@app.route('/api/shifts', methods=['GET'])
def get_shifts():
    r = sb.table('hq_shifts').select('*').eq('department_id',dept_id()).eq('date',request.args.get('date')).order('member_name').execute()
    return jsonify(r.data)

@app.route('/api/shifts', methods=['POST'])
def save_shifts():
    d = request.json
    dep = get_dept(); did = dep['id']; cfg = dep.get('config') or {}
    date = d['date']
    sb.table('hq_shifts').delete().eq('department_id',did).eq('date',date).execute()
    rows = [{'date':date,'member_name':s['member_name'],'hours':s['hours'],'department_id':did}
            for s in d['shifts'] if s.get('member_name','').strip() and s.get('hours',0)>0]
    if rows:
        sb.table('hq_shifts').insert(rows).execute()

    # 既存日報があれば自動で再生成（人件費・利益・人時売を実績と一致させる）
    # 確定済みは上書きしない
    stored = sb.table('hq_daily_reports').select('expense,finalized_at').eq('department_id',did).eq('date',date).execute().data
    if stored and not stored[0].get('finalized_at'):
        calc = calc_daily_report(date, did, cfg, expense_override=stored[0].get('expense'))
        sync_keys = ['total_sales','material_cost','labor_cost','expense','profit','labor_productivity',
                     'total_hours','west_sales','south_sales','other_sales','separate_orders']
        sb.table('hq_daily_reports').update({k:calc[k] for k in sync_keys}).eq('department_id',did).eq('date',date).execute()
    return jsonify({'ok': True})

# ─── シフト週次管理（予定） ────────────────────
@app.route('/api/shift-plans', methods=['GET'])
def get_shift_plans():
    r = sb.table('hq_shift_plans').select('*').eq('department_id',dept_id()).eq('date',request.args.get('date')).order('member_name').execute()
    return jsonify(r.data)

@app.route('/api/shifts/week', methods=['GET'])
def get_shifts_week():
    week_start = request.args.get('week_start')
    start  = datetime.strptime(week_start,'%Y-%m-%d')
    dates  = [(start+timedelta(days=i)).strftime('%Y-%m-%d') for i in range(6)]
    r = sb.table('hq_shift_plans').select('*').eq('department_id',dept_id()).in_('date',dates).execute()
    return jsonify(r.data)

@app.route('/api/shifts/week-bulk', methods=['POST'])
def save_shifts_week_bulk():
    d     = request.json
    did   = dept_id()
    start = datetime.strptime(d['week_start'],'%Y-%m-%d')
    dates = [(start+timedelta(days=i)).strftime('%Y-%m-%d') for i in range(6)]
    sb.table('hq_shift_plans').delete().eq('department_id',did).in_('date',dates).execute()
    rows = [{'date':s['date'],'member_name':s['member_name'],'planned_hours':s['hours'],'department_id':did}
            for s in d.get('shifts',[]) if s.get('hours',0)>0]
    if rows:
        sb.table('hq_shift_plans').insert(rows).execute()
    return jsonify({'ok': True})

@app.route('/api/shifts/week-copy', methods=['POST'])
def copy_shifts_week():
    d         = request.json
    did       = dept_id()
    src       = datetime.strptime(d['src_start'],'%Y-%m-%d')
    dst       = datetime.strptime(d['dst_start'],'%Y-%m-%d')
    src_dates = [(src+timedelta(days=i)).strftime('%Y-%m-%d') for i in range(6)]
    dst_dates = [(dst+timedelta(days=i)).strftime('%Y-%m-%d') for i in range(6)]
    rows      = sb.table('hq_shift_plans').select('*').eq('department_id',did).in_('date',src_dates).execute().data
    sb.table('hq_shift_plans').delete().eq('department_id',did).in_('date',dst_dates).execute()
    new_rows = [{'date':dst_dates[src_dates.index(r['date'])],'member_name':r['member_name'],'planned_hours':r['planned_hours'],'department_id':did} for r in rows]
    if new_rows:
        sb.table('hq_shift_plans').insert(new_rows).execute()
    return jsonify({'ok': True, 'copied': len(rows)})

# ─── 日報 ─────────────────────────────────────
def _calc_production_report(target_date, did, cfg, expense_override=None):
    """製造フロー部署（漬物部）の日報計算。
    売上(製造高)＝自社製造(kind=manufacture)の数量×商品マスタ単価。
    委託入庫(consignment)は在庫のみで売上には含めない。人件費はシフト×時給。"""
    material_rate = cfg.get('material_rate', 0.5)
    fixed_cost    = cfg.get('monthly_fixed_cost')
    prod = sb.table('hq_production').select('product_id,qty')\
        .eq('department_id',did).eq('date',target_date).eq('kind','manufacture').execute().data
    pids = list({r['product_id'] for r in prod})
    price_map = {}
    if pids:
        price_map = {p['id']: (p.get('price') or 0)
                     for p in sb.table('hq_products').select('id,price').in_('id',pids).execute().data}
    total = sum((r['qty'] or 0) * price_map.get(r['product_id'], 0) for r in prod)
    shifts_data = sb.table('hq_shifts').select('hours,member_name').eq('department_id',did).eq('date',target_date).execute().data
    total_hours = sum(s['hours'] for s in shifts_data)
    wage_map   = {m['name']:m['hourly_wage'] for m in sb.table('hq_members').select('name,hourly_wage').execute().data}
    labor_cost = sum(int(s['hours']*wage_map.get(s['member_name'],0)) for s in shifts_data)
    material   = int(total * material_rate)
    expense    = expense_override if expense_override is not None else daily_expense(target_date, fixed_cost)
    profit     = total - material - labor_cost - expense
    labor_prod = (total/total_hours) if total_hours>0 else 0
    return {'date':target_date,'total_sales':total,'material_cost':material,'labor_cost':labor_cost,
            'expense':expense,'profit':profit,'labor_productivity':round(labor_prod,1),
            'total_hours':total_hours,'west_sales':0,'south_sales':0,'other_sales':total,
            'separate_orders':0}

def calc_daily_report(target_date, did, cfg, expense_override=None):
    # cfg（部署設定）で材料費率・固定費・特売チャネル名・各機能の有無を切り替える。
    # 餅部・漬物部は features 空・sales_split 空のため、店別内訳/別注/NPO/DX合算は行われない。
    cfg = cfg or {}
    feats = cfg.get('features') or {}
    # 製造フロー部署（漬物部）は製造数×単価ベースで算出（出荷/NPO/別注/DXは使わない）
    if feats.get('production'):
        return _calc_production_report(target_date, did, cfg, expense_override)
    split = cfg.get('sales_split') or {}
    west_name     = split.get('west')
    south_name    = split.get('south')
    material_rate = cfg.get('material_rate', 0.5)
    fixed_cost    = cfg.get('monthly_fixed_cost')

    # 非活性の出荷先は売上集計から除外（売上明細マトリクスと一致させるため）
    active_chs   = sb.table('hq_channels').select('id,name').eq('department_id',did).eq('active',1).execute().data
    active_cids  = {c['id'] for c in active_chs}
    channels     = {c['id']:c['name'] for c in active_chs}
    actuals_all  = sb.table('hq_shipping_actuals').select('actual_amount,product_id,channel_id').eq('department_id',did).eq('date',target_date).execute().data
    actuals      = [r for r in actuals_all if r['channel_id'] in active_cids]
    total        = sum(r['actual_amount'] for r in actuals)
    west  = sum(r['actual_amount'] for r in actuals if west_name  and channels.get(r['channel_id'])==west_name)
    south = sum(r['actual_amount'] for r in actuals if south_name and channels.get(r['channel_id'])==south_name)

    # dx 店頭注文の合算（dx_orders 機能のある部署：弁当=餅以外 / 餅部=餅のみ。取込時にカテゴリ振り分け済み）
    if feats.get('dx_orders'):
        has_split = bool(west_name or south_name)
        instore_rows = sb.table('hq_instore_orders').select('store_id,quantity,price').eq('department_id',did).eq('date',target_date).execute().data
        # store_id は全社共通の物理店舗ID。店名を全部署横断で解決し、店名で西/南へ振り分ける
        # （餅部のチャネルIDは弁当部と異なるため、ID一致ではなく店名で判定する）
        name_by_sid = {}
        if has_split:
            sids = list({r.get('store_id') for r in instore_rows if r.get('store_id') is not None})
            if sids:
                for c in sb.table('hq_channels').select('id,name').in_('id', sids).execute().data:
                    name_by_sid[c['id']] = c['name']
        for r in instore_rows:
            amt = int(round(float(r.get('quantity') or 0)) * round(float(r.get('price') or 0)))
            total += amt
            if has_split:
                cname = name_by_sid.get(r.get('store_id'))
                if   west_name  and cname == west_name:  west  += amt
                elif south_name and cname == south_name: south += amt

        # bento システム注文（配達弁当）は弁当アプリ由来。店頭カテゴリ限定の部署（餅部）では取り込まない
        bento_orders = []
        if not cfg.get('dx_instore_only'):
            try:
                bento_orders = sb.table('orders').select('product_id,quantity')\
                    .eq('delivery_date',target_date).execute().data
            except Exception:
                bento_orders = []
        if bento_orders:
            bento_pids = list({o['product_id'] for o in bento_orders if o.get('product_id')})
            try:
                bento_prods = sb.table('products').select('*').in_('id', bento_pids).execute().data
            except Exception:
                bento_prods = []
            def _bp_price(p):
                for k in ('price','unit_price'):
                    v = p.get(k)
                    if v is not None:
                        try:    return int(round(float(v)))
                        except: pass
                return 0
            bp_price = {p['id']: _bp_price(p) for p in bento_prods}
            for o in bento_orders:
                amt = int(round(float(o.get('quantity') or 0))) * bp_price.get(o.get('product_id'), 0)
                total += amt  # 配達は西/南以外なので other に入る

    other = total - west - south

    if feats.get('separate_orders'):
        betch_pids = {p['id'] for p in sb.table('hq_products').select('id').eq('department_id',did).like('name','別注%').execute().data}
        separate_orders = int(sum(r['actual_amount'] for r in actuals if r['product_id'] in betch_pids))
    else:
        separate_orders = 0

    shifts_data = sb.table('hq_shifts').select('hours,member_name').eq('department_id',did).eq('date',target_date).execute().data
    total_hours = sum(s['hours'] for s in shifts_data)

    if feats.get('npo_adjust'):
        npo_pids = {p['id'] for p in sb.table('hq_products').select('id').eq('department_id',did).like('name','NPO%').execute().data}
        npo      = sum(r['actual_amount'] for r in actuals if r['product_id'] in npo_pids)
        total_with_npo = total + int(npo * 0.08)
    else:
        total_with_npo = total

    material = int(total_with_npo * material_rate)
    expense  = expense_override if expense_override is not None else daily_expense(target_date, fixed_cost)

    # メンバー（時給）は全部署共通マスタ
    wage_map   = {m['name']:m['hourly_wage'] for m in sb.table('hq_members').select('name,hourly_wage').execute().data}
    labor_cost = sum(int(s['hours']*wage_map.get(s['member_name'],0)) for s in shifts_data)
    profit     = total_with_npo - material - labor_cost - expense
    labor_prod = (total_with_npo/total_hours) if total_hours>0 else 0

    return {'date':target_date,'total_sales':total,'material_cost':material,'labor_cost':labor_cost,
            'expense':expense,'profit':profit,'labor_productivity':round(labor_prod,1),
            'total_hours':total_hours,'west_sales':west,'south_sales':south,'other_sales':other,
            'separate_orders':separate_orders}

def build_snapshot(date_str, did):
    """date_str の actuals_detail / shifts / channels を現在のマスタで組み立てて返す"""
    active_chs  = sb.table('hq_channels').select('*').eq('department_id',did).eq('active',1).order('sort_order').execute().data
    active_cids = {c['id'] for c in active_chs}
    actuals = sb.table('hq_shipping_actuals').select('*').eq('department_id',did).eq('date',date_str).gt('actual_qty',0).execute().data
    actuals = [a for a in actuals if a['channel_id'] in active_cids]
    if actuals:
        pids  = list({a['product_id'] for a in actuals})
        prods = {p['id']:p for p in sb.table('hq_products').select('id,name,category,price').in_('id',pids).execute().data}
        chans = {c['id']:c for c in active_chs}
        detail = []
        for a in actuals:
            row = dict(a); pr=prods.get(a['product_id'],{}); ch=chans.get(a['channel_id'],{})
            row.update({'product_name':pr.get('name',''),'category':pr.get('category',''),'price':pr.get('price',0),
                        'channel_name':ch.get('name',''),'sort_order':ch.get('sort_order',0)})
            detail.append(row)
        detail.sort(key=lambda x:(x.get('category',''),x.get('product_id',0),x.get('sort_order',0)))
    else:
        detail = []
    shifts = sb.table('hq_shifts').select('*').eq('department_id',did).eq('date',date_str).order('member_name').execute().data
    return {'actuals_detail':detail,'shifts':shifts,'channels':active_chs}

def save_daily_report_row(data):
    """hq_daily_reports への upsert を on_conflict に依存せず行う。
    PostgREST のスキーマキャッシュ状態（複合主キーを認識できない等）に
    左右されないよう、明示的に存在チェック → update / insert する。"""
    did  = data.get('department_id')
    date = data.get('date')
    existing = sb.table('hq_daily_reports').select('date')\
        .eq('department_id', did).eq('date', date).execute().data
    if existing:
        sb.table('hq_daily_reports').update(data).eq('department_id', did).eq('date', date).execute()
    else:
        sb.table('hq_daily_reports').insert(data).execute()

def finalize_report(date_str, did, cfg, manual=False):
    """date_str の日報を確定する。既に確定済みなら False。
    manual=True（画面からの手動確定）は実際の確定時刻を記録する。
    自動確定（遅延確定・バッチ）は従来どおり営業日の終了時刻に補正する。"""
    stored = sb.table('hq_daily_reports').select('expense,weather,note,finalized_at').eq('department_id',did).eq('date',date_str).execute().data
    if stored and stored[0].get('finalized_at'):
        return False
    expense_override = stored[0].get('expense') if stored else None
    calc = calc_daily_report(date_str, did, cfg, expense_override=expense_override)
    snap = build_snapshot(date_str, did)
    data = {
        'date': date_str,
        'department_id': did,
        'weather': stored[0].get('weather','') if stored else '',
        'note':    stored[0].get('note','')    if stored else '',
        **{k: calc[k] for k in ('total_sales','material_cost','labor_cost','expense','profit',
                                'labor_productivity','total_hours','west_sales','south_sales',
                                'other_sales','separate_orders')},
        'actuals_snapshot':  snap['actuals_detail'],
        'shifts_snapshot':   snap['shifts'],
        'channels_snapshot': snap['channels'],
        'finalized_at':      now_jst_iso() if manual else finalize_ts(date_str),
    }
    save_daily_report_row(data)
    return True

@app.route('/api/daily-reports/<date_str>', methods=['GET'])
def get_daily_report(date_str):
    dep = get_dept(); did = dep['id']; cfg = dep.get('config') or {}
    stored_rows = sb.table('hq_daily_reports').select('*').eq('department_id',did).eq('date',date_str).execute().data
    stored = stored_rows[0] if stored_rows else None

    # 確定済み → snapshot をそのまま返す（再計算しない）
    if stored and stored.get('finalized_at'):
        result = dict(stored)
        result['actuals_detail'] = stored.get('actuals_snapshot')  or []
        result['shifts']         = stored.get('shifts_snapshot')   or []
        result['channels']       = stored.get('channels_snapshot') or []
        return jsonify(result)

    # 過去日かつ未確定 → 即時確定（遅延確定）してから再読込
    # ただし以前確定→明示解除された日（snapshot 残存）は再確定しない（編集中扱い）
    # 製造フロー部署（漬物部）は「確定後も修正可」のため自動確定しない。
    feats = (cfg.get('features') or {})
    # snapshot の有無は None 判定で見る。実績ゼロの日は snapshot が空リスト [] になるため、
    # 真偽値で見ると「確定解除→再表示」で即座に自動再確定されて解除できなくなる。
    has_snapshot = bool(stored) and (stored.get('actuals_snapshot') is not None)
    if (not feats.get('production')) and date_str < today_jst().isoformat() and not has_snapshot:
        # 売上ゼロの日（実績・注文が無い空の日／誤作成後に削除した日）は日報を作らない。
        # 作ってしまうと営業日数・経費（固定費の日割り）だけが計上され利益がマイナスになるため。
        calc_check = calc_daily_report(date_str, did, cfg)
        if calc_check.get('total_sales', 0) > 0:
            finalize_report(date_str, did, cfg)
            return get_daily_report(date_str)
        # 空の日：誤作成された未確定の行が残っていれば削除して自己修復し、
        # 行なし（データなし）として返す。以降この日付は集計に含まれない。
        if stored:
            sb.table('hq_daily_reports').delete().eq('department_id',did).eq('date',date_str).execute()
        calc_check['no_report'] = True
        return jsonify(calc_check)

    # 当日以降 → 従来通り再計算
    calc = calc_daily_report(date_str, did, cfg, expense_override=stored.get('expense') if stored else None)
    if stored:
        result = {**stored, **calc}
        sync_keys = ['total_sales','material_cost','labor_cost','profit','labor_productivity',
                     'total_hours','west_sales','south_sales','other_sales','separate_orders']
        if any(stored.get(k) != calc.get(k) for k in sync_keys):
            sb.table('hq_daily_reports').update({k:calc[k] for k in sync_keys}).eq('department_id',did).eq('date',date_str).execute()
    else:
        result = calc

    snap = build_snapshot(date_str, did)
    result['actuals_detail'] = snap['actuals_detail']
    result['channels']       = snap['channels']
    result['shifts']         = snap['shifts']
    return jsonify(result)

@app.route('/api/daily-reports/<date_str>/finalize', methods=['POST'])
def finalize_daily_report(date_str):
    dep = get_dept()
    if finalize_report(date_str, dep['id'], dep.get('config') or {}, manual=True):
        return jsonify({'ok': True, 'finalized_at': now_jst_iso()})
    return jsonify({'ok': False, 'error': 'already finalized'}), 409

@app.route('/api/daily-reports/<date_str>/unfinalize', methods=['POST'])
def unfinalize_daily_report(date_str):
    """確定済み日報のロックを解除して再編集可能にする。
    finalized_at を NULL に戻すが、snapshot 列は履歴として残す。"""
    did = dept_id()
    stored = sb.table('hq_daily_reports').select('finalized_at').eq('department_id',did).eq('date',date_str).execute().data
    if not stored:
        return jsonify({'ok': False, 'error': 'not found'}), 404
    if not stored[0].get('finalized_at'):
        return jsonify({'ok': False, 'error': 'not finalized'}), 409
    sb.table('hq_daily_reports').update({'finalized_at': None}).eq('department_id',did).eq('date',date_str).execute()
    return jsonify({'ok': True})

@app.route('/api/admin/finalize-pending', methods=['POST'])
def finalize_pending():
    """過去日かつ未確定の日報を一括で確定する（cron用）"""
    secret = os.environ.get('CRON_SECRET','')
    if secret and request.headers.get('X-Cron-Secret') != secret:
        return jsonify({'error':'unauthorized'}), 401
    cutoff = today_jst().isoformat()
    # 全部署について過去日の未確定日報を確定する
    depts = sb.table('hq_departments').select('*').eq('active',1).execute().data or []
    if not depts:
        depts = [{'id':1,'code':'bento','config':{}}]
    finalized = []
    for dp in depts:
        did = dp['id']; cfg = dp.get('config') or {}
        # 製造フロー部署（漬物部）は「確定後も修正可」のため自動確定の対象外
        if (cfg.get('features') or {}).get('production'):
            continue
        rows = sb.table('hq_daily_reports').select('date').eq('department_id',did).lt('date',cutoff).is_('finalized_at','null').execute().data
        for r in rows:
            if finalize_report(r['date'], did, cfg):
                finalized.append({'dept': dp.get('code'), 'date': r['date']})
    return jsonify({'ok': True, 'finalized': finalized, 'count': len(finalized)})

@app.route('/api/admin/fix-finalized-timestamps', methods=['POST'])
def fix_finalized_timestamps():
    """既存の確定済み日報のうち過去日の finalized_at を、その営業日の
    終了時刻(23:59:59 JST)へ補正する一回限りのメンテ用エンドポイント。
    以前『確定時刻＝処理時刻(現在時刻)』で保存された行を営業日ベースに直す。"""
    secret = os.environ.get('CRON_SECRET','')
    if secret and request.headers.get('X-Cron-Secret') != secret:
        return jsonify({'error':'unauthorized'}), 401
    cutoff = today_jst().isoformat()
    rows = sb.table('hq_daily_reports').select('date,finalized_at,department_id').lt('date',cutoff).execute().data
    fixed = []
    for r in rows:
        cur = r.get('finalized_at')
        if not cur:
            continue
        want = f"{r['date']}T23:59:59+09:00"
        if str(cur).startswith(f"{r['date']}T23:59:59"):
            continue  # 既に営業日終了時刻になっている
        q = sb.table('hq_daily_reports').update({'finalized_at': want}).eq('date', r['date'])
        if r.get('department_id') is not None:
            q = q.eq('department_id', r['department_id'])
        q.execute()
        fixed.append(r['date'])
    return jsonify({'ok': True, 'fixed': len(fixed)})

@app.route('/api/daily-info/<date_str>', methods=['POST'])
def save_daily_info(date_str):
    d = request.json
    did = dept_id()
    existing = sb.table('hq_daily_reports').select('date,finalized_at').eq('department_id',did).eq('date',date_str).execute().data
    if existing:
        # 確定済みは weather / note のみ更新可
        if existing[0].get('finalized_at'):
            sb.table('hq_daily_reports').update({'weather':d.get('weather',''),'note':d.get('note','')}).eq('department_id',did).eq('date',date_str).execute()
        else:
            sb.table('hq_daily_reports').update({'weather':d.get('weather',''),'note':d.get('note',''),'separate_orders':d.get('separate_orders',0)}).eq('department_id',did).eq('date',date_str).execute()
    else:
        sb.table('hq_daily_reports').insert({'date':date_str,'department_id':did,'weather':d.get('weather',''),'note':d.get('note',''),'separate_orders':d.get('separate_orders',0),'total_sales':0,'material_cost':0,'labor_cost':0,'expense':0,'profit':0,'labor_productivity':0,'total_hours':0,'west_sales':0,'south_sales':0,'other_sales':0}).execute()
    return jsonify({'ok': True})

@app.route('/api/daily-reports/<date_str>', methods=['POST'])
def save_daily_report(date_str):
    d = request.json
    did = dept_id()
    existing = sb.table('hq_daily_reports').select('finalized_at').eq('department_id',did).eq('date',date_str).execute().data
    # 確定済みは weather / note のみ更新可
    if existing and existing[0].get('finalized_at'):
        sb.table('hq_daily_reports').update({'weather':d.get('weather',''),'note':d.get('note','')}).eq('department_id',did).eq('date',date_str).execute()
        return jsonify({'ok': True, 'locked': True})
    data = {'date':date_str,'department_id':did,'weather':d.get('weather'),'total_sales':d.get('total_sales',0),'separate_orders':d.get('separate_orders',0),
            'material_cost':d.get('material_cost',0),'labor_cost':d.get('labor_cost',0),'expense':d.get('expense',0),
            'profit':d.get('profit',0),'labor_productivity':d.get('labor_productivity',0),'total_hours':d.get('total_hours',0),
            'west_sales':d.get('west_sales',0),'south_sales':d.get('south_sales',0),'other_sales':d.get('other_sales',0),'note':d.get('note','')}
    save_daily_report_row(data)
    return jsonify({'ok': True})

@app.route('/api/daily-reports/<date_str>', methods=['DELETE'])
def delete_daily_report(date_str):
    """誤って作成した日報を完全に削除し、その日付を『日報なし』に戻す。
    行を消すことで月次・年次の営業日数/経費の日割りからも除外される。
    売上ゼロの空の日は get で自動再作成しないため、削除が定着する
    （実績・注文がある日は再度開くと再作成されるが、それは空の日ではない）。"""
    did = dept_id()
    sb.table('hq_daily_reports').delete().eq('department_id',did).eq('date',date_str).execute()
    return jsonify({'ok': True})

@app.route('/api/daily-reports/<date_str>/generate', methods=['POST'])
def generate_daily_report(date_str):
    dep = get_dept(); did = dep['id']; cfg = dep.get('config') or {}
    existing = sb.table('hq_daily_reports').select('note,finalized_at').eq('department_id',did).eq('date',date_str).execute().data
    if existing and existing[0].get('finalized_at'):
        return jsonify({'ok': False, 'error': 'finalized'}), 409
    calc    = calc_daily_report(date_str, did, cfg)
    weather = request.json.get('weather','') if request.json else ''
    note    = request.json.get('note','')    if request.json else ''
    saved_note = existing[0]['note'] if existing else note
    data = {'date':date_str,'department_id':did,'weather':weather,'total_sales':calc['total_sales'],'separate_orders':calc['separate_orders'],
            'material_cost':calc['material_cost'],'labor_cost':calc['labor_cost'],'expense':calc['expense'],
            'profit':calc['profit'],'labor_productivity':calc['labor_productivity'],'total_hours':calc['total_hours'],
            'west_sales':calc['west_sales'],'south_sales':calc['south_sales'],'other_sales':calc['other_sales'],'note':saved_note}
    save_daily_report_row(data)
    return jsonify({'ok': True, **calc})

# ─── 売上実績の一括取込（過去データ・日次CSV由来） ──
@app.route('/api/import/sales-actuals', methods=['POST'])
def import_sales_actuals():
    """過去の売上実績を日次で hq_daily_reports に取込む。
    フロントで CSV をパースして得た rows(JSON) を受け取る。
    月次/年次サマリは hq_daily_reports の各列を直接合算しているため、
    日別行をそのまま入れるだけで集計に反映される（追加の集計ロジック不要）。
    取込んだ行は確定済み(finalized_at)として保存する。これをしないと
    get_daily_report の遅延確定で総売上等が 0 に再計算され消える。
    """
    if not is_hq_request():
        return jsonify({'ok': False, 'error': '売上実績取込は本部のみ可能です'}), 403
    payload   = request.json or {}
    rows      = payload.get('rows') or []
    overwrite = bool(payload.get('overwrite'))
    did       = dept_id()
    if not rows:
        return jsonify({'ok': False, 'error': 'no rows'}), 400

    # 既存の確定済み日付（実運用で確定済みの本物の日報）は保護する
    dates = list({str(r.get('date', '')).strip() for r in rows if r.get('date')})
    existing_finalized = set()
    for j in range(0, len(dates), 300):
        chunk = dates[j:j+300]
        ex = sb.table('hq_daily_reports').select('date,finalized_at').eq('department_id',did).in_('date', chunk).execute().data
        existing_finalized |= {e['date'] for e in ex if e.get('finalized_at')}

    def num(v):
        if v is None:
            return None
        s = re.sub(r'[,¥円\s]', '', str(v)).strip()
        if s == '':
            return None
        try:
            return float(s)
        except ValueError:
            return None

    imported, skipped, errors, upserts, seen = [], [], [], [], set()
    for i, r in enumerate(rows):
        rownum = r.get('_row', i + 1)
        raw = str(r.get('date', '')).strip().replace('/', '-')
        m = re.match(r'^(\d{4})-(\d{1,2})-(\d{1,2})$', raw)
        if not m:
            errors.append({'row': rownum, 'date': raw, 'msg': '日付形式が不正（YYYY-MM-DD）'})
            continue
        d = f'{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}'
        if d in seen:
            errors.append({'row': rownum, 'date': d, 'msg': 'CSV内で日付が重複'})
            continue
        seen.add(d)
        if d in existing_finalized and not overwrite:
            skipped.append(d)
            continue
        total_sales   = int(round(num(r.get('total_sales'))   or 0))
        west_sales    = int(round(num(r.get('west_sales'))    or 0))
        south_sales   = int(round(num(r.get('south_sales'))   or 0))
        other_sales   = int(round(num(r.get('other_sales'))   or 0))
        labor_cost    = int(round(num(r.get('labor_cost'))    or 0))
        total_hours   = round(num(r.get('total_hours'))       or 0, 2)
        material_cost = int(round(num(r.get('material_cost')) or 0))
        expense       = int(round(num(r.get('expense'))       or 0))
        profit_raw    = num(r.get('profit'))
        # 利益が空欄なら 売上 − 原価 − 人件費 − 経費 で自動計算する
        profit = int(round(profit_raw)) if profit_raw is not None \
            else (total_sales - material_cost - labor_cost - expense)
        labor_prod = round(total_sales / total_hours, 0) if total_hours > 0 else 0
        upserts.append({
            'date': d, 'department_id': did, 'weather': str(r.get('weather', '') or ''),
            'total_sales': total_sales, 'west_sales': west_sales,
            'south_sales': south_sales, 'other_sales': other_sales,
            'labor_cost': labor_cost, 'total_hours': total_hours,
            'material_cost': material_cost, 'expense': expense,
            'profit': profit, 'labor_productivity': labor_prod,
            'actuals_snapshot': [], 'shifts_snapshot': [], 'channels_snapshot': [],
            'finalized_at': finalize_ts(d),
        })
        imported.append(d)

    for j in range(0, len(upserts), 500):
        chunk = upserts[j:j+500]
        try:
            sb.table('hq_daily_reports').upsert(chunk, on_conflict='department_id,date').execute()
        except Exception:
            # PostgREST が複合主キーを認識できない等で on_conflict が失敗する場合の保険
            for row in chunk:
                save_daily_report_row(row)

    return jsonify({'ok': True, 'imported': len(imported), 'imported_dates': imported,
                    'skipped': skipped, 'errors': errors, 'overwrite': overwrite})

# ─── 月次サマリ ────────────────────────────────
def _month_range(ym):
    """ 'YYYY-MM' → (start, next_month_start) を ISO 文字列で返す """
    y, m = int(ym[:4]), int(ym[5:7])
    ny, nm = (y, m+1) if m < 12 else (y+1, 1)
    return f'{y:04d}-{m:02d}-01', f'{ny:04d}-{nm:02d}-01'

def _year_range(year):
    y = int(year)
    return f'{y:04d}-01-01', f'{y+1:04d}-01-01'

@app.route('/api/monthly-summary', methods=['GET'])
def monthly_summary():
    ym   = request.args.get('month')
    dep = get_dept(); did = dep['id']; feats = (dep.get('config') or {}).get('features') or {}
    only_cats = (dep.get('config') or {}).get('dx_instore_only')   # 餅部=["餅"]
    rows = sb.table('hq_daily_reports').select('*').eq('department_id',did).like('date',ym+'%').order('date').execute().data
    # 注文売上を期間集計。店頭注文は dx_orders 機能のある部署、bento アプリ注文は弁当部のみ
    instore_by_date = {}
    bento_by_date = {}
    if feats.get('dx_orders'):
        instore_rows = sb.table('hq_instore_orders').select('date,quantity,price').eq('department_id',did).like('date',ym+'%').execute().data
        for r in instore_rows:
            amt = int(round(float(r.get('quantity') or 0)) * round(float(r.get('price') or 0)))
            instore_by_date[r['date']] = instore_by_date.get(r['date'],0) + amt
    # bento システムの orders を月内範囲で取得（product_id 経由で price を引く）
    # delivery_date は DATE 型のため like ではなく gte/lt で範囲指定する
    start, end = _month_range(ym)
    try:
        bento_orders = sb.table('orders').select('delivery_date,product_id,quantity')\
            .gte('delivery_date',start).lt('delivery_date',end).execute().data if (feats.get('dx_orders') and not only_cats) else []
    except Exception:
        bento_orders = []
    if bento_orders:
        bento_pids = list({o['product_id'] for o in bento_orders if o.get('product_id')})
        try:
            bento_prods = sb.table('products').select('*').in_('id', bento_pids).execute().data
        except Exception:
            bento_prods = []
        def _bp_price(p):
            for k in ('price','unit_price'):
                v = p.get(k)
                if v is not None:
                    try:    return int(round(float(v)))
                    except: pass
            return 0
        bp_price = {p['id']: _bp_price(p) for p in bento_prods}
        for o in bento_orders:
            d   = (o.get('delivery_date') or '')[:10]   # timestamp の場合に備えて先頭 10 文字
            amt = int(round(float(o.get('quantity') or 0))) * bp_price.get(o.get('product_id'), 0)
            if d: bento_by_date[d] = bento_by_date.get(d,0) + amt
    if not rows:
        return jsonify({'month':ym,'days':[],'summary':{'total_instore_sales':0,'total_bento_sales':0}})
    days = rows
    for d in days:
        d['instore_sales'] = instore_by_date.get(d['date'], 0)
        d['bento_sales']   = bento_by_date.get(d['date'], 0)
    # 合計は「表示中の per-day 行」の総和にする
    # （by_date は daily_report がない日（将来の先付け注文等）も拾ってしまうため
    #   total と日別行の合計が乖離してしまう。表示と合計を必ず一致させる）
    total_instore = sum(d['instore_sales'] for d in days)
    total_bento   = sum(d['bento_sales']   for d in days)
    total_sales = sum(d['total_sales'] for d in days)
    total_labor = sum(d['labor_cost']  for d in days)
    total_profit= sum(d['profit']      for d in days)
    total_hours = sum(d['total_hours'] for d in days)
    avg_lp      = (total_sales/total_hours) if total_hours>0 else 0
    summary = {'total_sales':total_sales,'total_profit':total_profit,
               'profit_rate':round(total_profit/total_sales*100,1) if total_sales else 0,
               'total_labor':total_labor,'labor_rate':round(total_labor/total_sales*100,1) if total_sales else 0,
               'op_days':len(days),'avg_daily_sales':int(total_sales/len(days)) if days else 0,
               'avg_labor_prod':round(avg_lp,0),
               'west_sales':sum(d['west_sales'] for d in days),'south_sales':sum(d['south_sales'] for d in days),'other_sales':sum(d['other_sales'] for d in days),
               'total_instore_sales':total_instore,
               'total_bento_sales':total_bento}
    return jsonify({'month':ym,'days':days,'summary':summary})

# ─── 年次サマリ ────────────────────────────────
@app.route('/api/yearly-summary', methods=['GET'])
def yearly_summary():
    year = request.args.get('year')
    dep = get_dept(); did = dep['id']; feats = (dep.get('config') or {}).get('features') or {}
    only_cats = (dep.get('config') or {}).get('dx_instore_only')   # 餅部=["餅"]
    rows = sb.table('hq_daily_reports').select('*').eq('department_id',did).like('date',year+'%').order('date').execute().data
    # 注文売上を日別集計（月別ではなく）。日報がある日付の分だけ後で月集計に組み入れる
    instore_by_date = {}
    bento_by_date = {}
    if feats.get('dx_orders'):
        instore_rows = sb.table('hq_instore_orders').select('date,quantity,price').eq('department_id',did).like('date',year+'%').execute().data
        for r in instore_rows:
            d = r.get('date')
            if not d: continue
            amt = int(round(float(r.get('quantity') or 0)) * round(float(r.get('price') or 0)))
            instore_by_date[d] = instore_by_date.get(d,0) + amt
    # delivery_date は DATE 型のため like ではなく gte/lt で範囲指定する
    start, end = _year_range(year)
    try:
        bento_orders = sb.table('orders').select('delivery_date,product_id,quantity')\
            .gte('delivery_date',start).lt('delivery_date',end).execute().data if (feats.get('dx_orders') and not only_cats) else []
    except Exception:
        bento_orders = []
    if bento_orders:
        bento_pids = list({o['product_id'] for o in bento_orders if o.get('product_id')})
        try:
            bento_prods = sb.table('products').select('*').in_('id', bento_pids).execute().data
        except Exception:
            bento_prods = []
        def _bp_price(p):
            for k in ('price','unit_price'):
                v = p.get(k)
                if v is not None:
                    try:    return int(round(float(v)))
                    except: pass
            return 0
        bp_price = {p['id']: _bp_price(p) for p in bento_prods}
        for o in bento_orders:
            d   = (o.get('delivery_date') or '')[:10]
            amt = int(round(float(o.get('quantity') or 0))) * bp_price.get(o.get('product_id'), 0)
            if d: bento_by_date[d] = bento_by_date.get(d,0) + amt
    if not rows:
        return jsonify({'year':year,'months':[],'summary':{'total_instore_sales':0,'total_bento_sales':0}})
    months = {}
    for d in rows:
        m = d['date'][:7]
        if m not in months:
            months[m] = {'month':m,'total_sales':0,'total_labor':0,'total_profit':0,'total_hours':0,
                         'op_days':0,'west_sales':0,'south_sales':0,'other_sales':0,
                         'instore_sales':0,'bento_sales':0}
        months[m]['total_sales']  += d.get('total_sales',0)  or 0
        months[m]['total_labor']  += d.get('labor_cost',0)   or 0
        months[m]['total_profit'] += d.get('profit',0)       or 0
        months[m]['total_hours']  += d.get('total_hours',0)  or 0
        months[m]['op_days']      += 1
        months[m]['west_sales']   += d.get('west_sales',0)   or 0
        months[m]['south_sales']  += d.get('south_sales',0)  or 0
        months[m]['other_sales']  += d.get('other_sales',0)  or 0
        # 注文/アプリ注文は「日報のある日」だけ加算（先付け注文や未作成日のキャッシュは除外）
        months[m]['instore_sales'] += instore_by_date.get(d['date'], 0)
        months[m]['bento_sales']   += bento_by_date.get(d['date'], 0)
    months_list = sorted(months.values(), key=lambda x: x['month'])
    for m in months_list:
        ts = m['total_sales']
        m['profit_rate']    = round(m['total_profit']/ts*100,1) if ts else 0
        m['labor_rate']     = round(m['total_labor']/ts*100,1)  if ts else 0
        m['avg_labor_prod'] = round(ts/m['total_hours'],0)      if m['total_hours'] else 0
    # 合計は「表示中の per-month 行」の総和にする（daily_report のない月を含めない）
    total_instore = sum(m['instore_sales'] for m in months_list)
    total_bento   = sum(m['bento_sales']   for m in months_list)
    total_sales = sum(d.get('total_sales',0) or 0 for d in rows)
    total_labor = sum(d.get('labor_cost',0)  or 0 for d in rows)
    total_profit= sum(d.get('profit',0)      or 0 for d in rows)
    total_hours = sum(d.get('total_hours',0) or 0 for d in rows)
    summary = {'total_sales':total_sales,'total_profit':total_profit,
               'profit_rate':round(total_profit/total_sales*100,1) if total_sales else 0,
               'total_labor':total_labor,'labor_rate':round(total_labor/total_sales*100,1) if total_sales else 0,
               'op_days':len(rows),'avg_daily_sales':int(total_sales/len(rows)) if rows else 0,
               'avg_labor_prod':round(total_sales/total_hours,0) if total_hours else 0,
               'west_sales':sum(d.get('west_sales',0)   or 0 for d in rows),
               'south_sales':sum(d.get('south_sales',0) or 0 for d in rows),
               'other_sales':sum(d.get('other_sales',0) or 0 for d in rows),
               'total_instore_sales':total_instore,
               'total_bento_sales':total_bento}
    return jsonify({'year':year,'months':months_list,'summary':summary})

@app.route('/api/dow-summary', methods=['GET'])
def dow_summary():
    """出荷計画向け：指定年の曜日別（月〜土）平均売上を返す。
    日報（年間約300行）から集計するため 1000 行上限に収まる。"""
    year = request.args.get('year')
    dep = get_dept(); did = dep['id']
    rows = sb.table('hq_daily_reports').select('date,total_sales,west_sales,south_sales')\
        .eq('department_id',did).like('date',year+'%').execute().data
    agg = {i:{'count':0,'total':0,'west':0,'south':0} for i in range(6)}  # Mon=0..Sat=5
    for r in rows:
        try:
            wd = datetime.strptime(r['date'],'%Y-%m-%d').weekday()  # Mon=0..Sun=6
        except Exception:
            continue
        if wd == 6:  # 日曜は対象外
            continue
        a = agg[wd]
        a['count'] += 1
        a['total'] += r.get('total_sales',0) or 0
        a['west']  += r.get('west_sales',0)  or 0
        a['south'] += r.get('south_sales',0) or 0
    labels = ['月','火','水','木','金','土']
    dow = []
    for i in range(6):
        a = agg[i]; c = a['count']
        dow.append({'dow':labels[i],'count':c,
                    'avg_total':int(a['total']/c) if c else 0,
                    'avg_west': int(a['west']/c)  if c else 0,
                    'avg_south':int(a['south']/c) if c else 0})
    return jsonify({'year':year,'dow':dow})

# ─── 印刷用データ ─────────────────────────────
@app.route('/api/print/shipping-plan', methods=['GET'])
def print_shipping_plan():
    target_date = request.args.get('date')
    did = dept_id()
    channels = sb.table('hq_channels').select('*').eq('department_id',did).eq('active',1).order('sort_order').execute().data
    products = sb.table('hq_products').select('*').eq('department_id',did).eq('active',1).order('category').order('id').execute().data
    plans    = sb.table('hq_shipping_plans').select('product_id,channel_id,planned_qty,note').eq('department_id',did).eq('date',target_date).execute().data
    plan_map = {(p['product_id'],p['channel_id']):p['planned_qty'] for p in plans}
    note_map = {p['product_id']:p['note'] for p in plans if p.get('note')}
    dt     = datetime.strptime(target_date,'%Y-%m-%d')
    monday = (dt-timedelta(days=dt.weekday())).strftime('%Y-%m-%d')
    menus  = sb.table('hq_weekly_menus').select('*').eq('department_id',did).eq('week_start',monday).eq('day_of_week',dt.weekday()+1).order('category').execute().data
    result = {'date':target_date,'channels':channels,'products':[],'menus':menus}
    for p in products:
        row = {'id':p['id'],'name':p['name'],'price':p['price'],'category':p['category'],'note':note_map.get(p['id'],''),'quantities':{}}
        for c in channels:
            row['quantities'][c['id']] = plan_map.get((p['id'],c['id']),0)
        row['total'] = sum(row['quantities'].values())
        if row['total']>0:
            result['products'].append(row)
    return jsonify(result)

# ─── 注文弁当（bento app 連携：orders/offices/members/products JOIN）────────────
# 店頭注文 (/api/instore/orders) は dx 由来。こちらは別系統の bento システム由来で
# office_name / member_name / payment_method / note などを返す。
@app.route('/api/bento/orders', methods=['GET'])
def get_bento_orders():
    """指定日(?date=YYYY-MM-DD)、または無指定なら明日以降の弁当注文を取得"""
    target_date = request.args.get('date')
    try:
        q = sb.table('orders').select('*')
        if target_date:
            q = q.eq('delivery_date', target_date)
        else:
            tomorrow = (date.today() + timedelta(days=1)).isoformat()
            q = q.gte('delivery_date', tomorrow)
        orders = q.order('delivery_date').order('created_at').execute().data
    except Exception as e:
        return jsonify({'error': f'orders取得失敗: {e}'}), 500
    if not orders:
        return jsonify([])

    office_ids  = list({o['office_id']  for o in orders if o.get('office_id')})
    member_ids  = list({o['member_id']  for o in orders if o.get('member_id')})
    product_ids = list({o['product_id'] for o in orders if o.get('product_id')})

    def safe_in(table, ids, fields='id,name'):
        if not ids: return {}
        try:
            rows = sb.table(table).select(fields).in_('id', ids).execute().data
            return {r['id']: r for r in rows}
        except Exception:
            return {}

    offices  = safe_in('offices',  office_ids)
    members  = safe_in('members',  member_ids)
    # products は price / category のカラム名揺れに耐えるよう全カラム取得
    products = safe_in('products', product_ids, fields='*')

    def _prod_price(prod):
        # price / unit_price のどちらでも拾う
        for k in ('price', 'unit_price'):
            v = prod.get(k)
            if v is not None:
                try:    return int(round(float(v)))
                except: pass
        return 0

    def _prod_name(prod):
        return prod.get('name') or prod.get('product_name') or ''

    FREE_OFFICE_ID = '19ab2b37-f610-46f7-b050-ce6bf3f8037e'
    result = []
    for o in orders:
        prod = products.get(o.get('product_id'), {})
        office_id   = o.get('office_id')
        member_id   = o.get('member_id')
        office_name = offices.get(office_id, {}).get('name', '')
        is_free     = (office_id == FREE_OFFICE_ID) or (office_name == 'フリー会員')
        result.append({
            'id':             o['id'],
            'delivery_date':  o['delivery_date'],
            'office_id':      office_id,
            'office_name':    office_name,
            'member_id':      member_id,
            'member_name':    members.get(member_id, {}).get('name', ''),
            'is_free_member': is_free,
            'product_name':   _prod_name(prod),
            'price':          _prod_price(prod),
            'category':       prod.get('category') or '弁当',
            'quantity':       int(o.get('quantity') or 0),
            'payment_method': o.get('payment_method', ''),
            'note':           o.get('note', ''),
        })
    return jsonify(result)

# ─── 店頭注文（dx スキーマ連携）─────────────────
# 前提：
#   dx.InstoreOrder ＝ id, storeId, productName, quantity, customerName, deliveryDate
#   dx.OrderProduct ＝ productName, category, price
#   storeId は hq_channels.id と一致
# dx 側カラム名が異なる場合は下記の SELECT/参照キーを調整してください。
DX_INSTORE_TABLE = 'InstoreOrder'
DX_PRODUCT_TABLE = 'OrderProduct'
DX_DATE_COL      = 'deliveryDate'

@app.route('/api/instore/orders', methods=['GET'])
def get_instore_orders():
    """dx.InstoreOrder + dx.OrderProduct から取得し hq_instore_orders に mirror して返す。
    過去日は dx を叩かず hq の保存値だけ返す（履歴凍結）。"""
    target_date = request.args.get('date')
    dep = get_dept(); did = dep['id']
    only_cats = (dep.get('config') or {}).get('dx_instore_only')  # 餅部=["餅"]、弁当部=None
    if not target_date:
        return jsonify({'error':'date required'}), 400

    def _normalize(rows):
        # store_id→店名を全社横断で解決して付与（フロントは店名で店舗列に振り分ける）
        sids = list({r.get('store_id') for r in rows if r.get('store_id') is not None})
        name_by_sid = {}
        if sids:
            try:
                for c in sb.table('hq_channels').select('id,name').in_('id', sids).execute().data:
                    name_by_sid[c['id']] = c['name']
            except Exception:
                pass
        for r in rows:
            if r.get('price')    is not None: r['price']    = int(round(float(r['price'])))
            if r.get('quantity') is not None: r['quantity'] = int(r['quantity'])
            r['store_name'] = name_by_sid.get(r.get('store_id'), '')
        return rows

    # 過去日 → hq のキャッシュだけ返す
    if target_date < today_jst().isoformat():
        rows = sb.table('hq_instore_orders').select('*').eq('department_id',did).eq('date',target_date).order('id').execute().data
        return jsonify(_normalize(rows))

    # 当日以降 → dx から取得して mirror（sb_dx は dx 専用クライアント）
    # status='active' のみ取り込み（cancelled 等は除外）
    try:
        dx_orders = sb_dx.table(DX_INSTORE_TABLE)\
            .select(f'id,storeId,productName,quantity,customerName,status,price,category,{DX_DATE_COL}')\
            .eq(DX_DATE_COL, target_date).eq('status','active').execute().data
    except Exception as e:
        # dx 接続失敗時は hq のキャッシュにフォールバック
        rows = sb.table('hq_instore_orders').select('*').eq('department_id',did).eq('date',target_date).order('id').execute().data
        return jsonify(_normalize(rows))

    if not dx_orders:
        return jsonify([])

    names = list({o['productName'] for o in dx_orders})
    try:
        dx_prods = sb_dx.table(DX_PRODUCT_TABLE)\
            .select('productName,category,price').in_('productName', names).execute().data
    except Exception:
        dx_prods = []
    prod_map = {p['productName']: p for p in dx_prods}

    # カテゴリ判定: マスタを優先、無ければ注文側（カスタム追加商品）
    def _category_of(o):
        return (prod_map.get(o['productName']) or {}).get('category') or o.get('category')

    # カテゴリで部署へ振り分け：餅部(only_cats=["餅"])は餅のみ、弁当部は餅以外を取り込む
    if only_cats:
        dx_orders = [o for o in dx_orders if _category_of(o) in only_cats]
    else:
        dx_orders = [o for o in dx_orders if _category_of(o) != '餅']

    mirror_rows = []
    for o in dx_orders:
        p = prod_map.get(o['productName'], {})
        src = o.get('id')
        source_id = str(src) if src is not None else f'{target_date}|{o["storeId"]}|{o["productName"]}|{o.get("customerName","")}'
        # 単価: マスタ価格 → 注文側 price（カスタム追加商品の救済）→ 0
        unit_price = p.get('price') or o.get('price') or 0
        mirror_rows.append({
            'date':          target_date,
            'department_id': did,
            'store_id':      o['storeId'],
            'product_name':  o['productName'],
            'customer_name': o.get('customerName') or '',
            'quantity':      int(o.get('quantity') or 0),
            'price':         int(round(float(unit_price))),
            'category':      p.get('category') or o.get('category') or '弁当',
            'source_id':     source_id,
        })
    # 既存キャッシュのうち、今回の active セットに無いもの（＝dx 側で cancelled/削除済）を除去
    existing = sb.table('hq_instore_orders').select('source_id').eq('department_id',did).eq('date',target_date).execute().data
    active_ids = {r['source_id'] for r in mirror_rows}
    stale_ids  = [r['source_id'] for r in existing if r.get('source_id') not in active_ids]
    if stale_ids:
        sb.table('hq_instore_orders').delete().in_('source_id', stale_ids).execute()

    if mirror_rows:
        sb.table('hq_instore_orders').upsert(mirror_rows, on_conflict='source_id').execute()

    rows = sb.table('hq_instore_orders').select('*').eq('department_id',did).eq('date',target_date).order('id').execute().data
    return jsonify(_normalize(rows))

if __name__ == '__main__':
    app.run(debug=True, port=5050)
