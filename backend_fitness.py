import os
import random
import sqlite3
import datetime
import base64
import json
import re

import requests as http_requests
from flask import Flask, render_template, request, redirect, url_for, g, jsonify

app = Flask(__name__)
app.config['UPLOAD_FOLDER'] = 'static/uploads'
DATABASE = 'fitness.db'

# 确保上传目录存在
os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)

# --- 健身配置 ---
FITNESS_TYPES = {
    # 'core' 键名保留以兼容全部历史记录（logs/daily_challenge/hyrox_items），仅改显示名
    'core':  {'name': '上肢+核心力量训练', 'coeff': 0.0,   'unit': None},
    'legs':  {'name': '下肢力量训练',     'coeff': 0.0,   'unit': None},
    'run':   {'name': '跑步',         'coeff': 1.0,   'unit': 'km'},
    'cycle': {'name': '骑行',         'coeff': 2.5,   'unit': 'km'},
    'swim':  {'name': '游泳',         'coeff': 0.2,   'unit': 'km'},
    'stair': {'name': '爬楼',         'coeff': 0.05,  'unit': 'km'},
    'wang':  {'name': '王心凌健身操', 'coeff': 0.0,   'unit': None},
    'rope':  {'name': '跳绳',         'coeff': 500.0, 'unit': '次'},
}

# 力量类：每周前两次"随机化今日运动"必出力量（第1次出其一，第2次补另一个），
# 第3次起只从有氧池随机；HYROX 与自定义运动不占用这两次名额。
STRENGTH_KEYS = ['core', 'legs']
CARDIO_KEYS = [k for k in FITNESS_TYPES if k not in STRENGTH_KEYS]

# --- 体重目标 & OCR 配置 ---
OCR_SERVICE_URL = 'http://open-research.cn:5003'

# ===== 体重计划 V2（2026-07-21 重锚定）=====
# 旧计划 2026-01-01(80kg)→2026-07-31(60kg)，斜率≈0.66kg/周，对增肌期过陡；且软件 2 月才部署，
# 1 月的 5 个"幽灵周"曾被误结算为罚款+顺延 5 周（本次通过 plan_version 迁移一并清零，见迁移函数）。
# 新计划：以本周为锚（63.8kg），线性降至 2026-10-11 的 60.0kg，斜率≈0.345kg/周（落在 0.3~0.4 区间）。
# 注意：START/END 必须都取"周日"，因为周目标 = week_end（周日）当天的基线值。
WEIGHT_PLAN_VERSION = 2
WEIGHT_PLAN_START_DATE = datetime.date(2026, 7, 26)   # 锚点周（07-20~07-26）的周日：63.8kg
WEIGHT_PLAN_END_DATE = datetime.date(2026, 10, 11)    # 终点周（10-05~10-11）的周日：60.0kg
WEIGHT_START_KG = 63.8
WEIGHT_END_KG = 60.0
WEIGHT_WEEKLY_PENALTY = 50  # 未达标罚款 50 元
WEEKLY_EXERCISE_REQUIRED = 4  # 每周最低打卡次数（HYROX完成可抵扣1次）

# 运动类型OCR关键词映射（用于自定义运动识别）
FITNESS_OCR_KEYWORDS = {
    'core':  ['核心', '上肢', 'core', 'plank', '平板支撑', '卷腹', '仰卧起坐', '下拉', '划船', '推胸', '肩推', '面拉', '引体', '哑铃', '弹力带'],
    'legs':  ['下肢', '深蹲', '腿举', '腿弯举', '臀桥', '臀推', '弓步', '箭步', '硬拉', 'squat', 'leg', '练腿'],
    'run':   ['跑步', '跑', 'run', 'running', '公里', '配速', 'pace'],
    'cycle': ['骑行', '骑', 'cycle', 'cycling', '自行车', '单车', '骑车'],
    'swim':  ['游泳', '游', 'swim', '泳', '蛙泳', '自由泳', '仰泳'],
    'wang':  ['王心凌', '健身操', '操'],
    'stair': ['爬楼', '楼梯', '台阶', 'stair', '爬'],
    'rope':  ['跳绳', '绳', 'rope', 'jump rope', 'skip'],
}


# --- 数据库处理 ---
def get_db():
    db = getattr(g, '_database', None)
    if db is None:
        db = g._database = sqlite3.connect(DATABASE)
        db.row_factory = sqlite3.Row
    return db


@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, '_database', None)
    if db is not None:
        db.close()


def get_week_start(logical_date: datetime.date) -> datetime.date:
    """给定逻辑日期，返回该逻辑周的周一日期。"""
    return logical_date - datetime.timedelta(days=logical_date.weekday())


def baseline_weight_target_on_date(d: datetime.date) -> float:
    """
    基础线性体重目标（不含顺延）：
    2026-07-26（锚点周日）63.8kg → 2026-10-11（终点周日）60.0kg
    区间外两端封顶/封底（到达终点后维持 60.0，不再继续下探）。
    """
    if d <= WEIGHT_PLAN_START_DATE:
        return WEIGHT_START_KG
    if d >= WEIGHT_PLAN_END_DATE:
        return WEIGHT_END_KG

    total_days = (WEIGHT_PLAN_END_DATE - WEIGHT_PLAN_START_DATE).days
    passed_days = (d - WEIGHT_PLAN_START_DATE).days
    frac = passed_days / total_days
    return WEIGHT_START_KG + frac * (WEIGHT_END_KG - WEIGHT_START_KG)


def compute_week_weight_target(week_start: datetime.date, delay_weeks: int) -> float:
    """
    计算某一周的体重目标（含顺延）。
    取“本周逻辑周日”作为目标点：week_end = week_start + 6

    顺延逻辑：
    - delay_weeks 每增加1，相当于把目标曲线整体向后推迟1周
    - 实现方式：effective_week_end = week_end - delay_weeks*7天，再套用基础线性目标
    """
    week_end = week_start + datetime.timedelta(days=6)
    effective_week_end = week_end - datetime.timedelta(days=7 * delay_weeks)
    return baseline_weight_target_on_date(effective_week_end)


def ensure_weight_plan_state(db):
    """
    初始化体重计划状态表（单行），避免升级后出现空状态。
    last_settled_week_start：表示“最近一次已经结算完的周”的week_start
    新库的结算起点取 max(锚点周, 当前周) 的前一周：部署得再晚，也绝不回头结算历史周。
    """
    # 老库补 plan_version 列（新库建表时已带，此处静默失败即可）
    try:
        db.execute('ALTER TABLE weight_plan_state ADD COLUMN plan_version INTEGER NOT NULL DEFAULT 1')
        db.commit()
    except Exception:
        pass

    anchor_week_start = get_week_start(WEIGHT_PLAN_START_DATE)
    logical_date, _ = get_logical_date()
    current_week_start = get_week_start(logical_date)
    initial_last_settled = max(anchor_week_start, current_week_start) - datetime.timedelta(days=7)

    db.execute(
        'INSERT OR IGNORE INTO weight_plan_state (id, delay_weeks, last_settled_week_start, plan_version) '
        'VALUES (1, 0, ?, ?)',
        (initial_last_settled.strftime('%Y-%m-%d'), WEIGHT_PLAN_VERSION)
    )
    db.commit()

    _migrate_weight_plan_if_needed(db, current_week_start)


def _migrate_weight_plan_if_needed(db, current_week_start):
    """
    计划版本迁移（幂等：靠 plan_version 标记只执行一次）：
    - 旧计划的顺延周数清零（那 5 周是 2026 年 1 月未部署期产生的幽灵顺延）
    - 结算指针推进到"迁移时的上一周"：部署/重启当天绝不会突然补结算历史周弹出罚款
      （彻底杜绝 2026-02 部署时 1 月幽灵周被连罚 5 次的那类 BUG，无论哪天把代码放上服务器都安全）
    """
    row = db.execute('SELECT * FROM weight_plan_state WHERE id = 1').fetchone()
    if row is None:
        return
    try:
        current_version = int(row['plan_version'] or 1)
    except Exception:
        current_version = 1
    if current_version >= WEIGHT_PLAN_VERSION:
        return

    fresh_last_settled = current_week_start - datetime.timedelta(days=7)
    db.execute(
        'UPDATE weight_plan_state SET delay_weeks = 0, last_settled_week_start = ?, plan_version = ? '
        'WHERE id = 1',
        (fresh_last_settled.strftime('%Y-%m-%d'), WEIGHT_PLAN_VERSION)
    )
    db.commit()


def settle_weight_plan_up_to(logical_date: datetime.date, now: datetime.datetime):
    """
    结算截至“上周”为止的所有未结算周（支持补结算，避免周一没打开就不顺延）。
    结算规则：
    - 若某周没有上传体重，或体重 > 当周目标，则罚款50，并 delay_weeks += 1（下周目标沿用本周）
    - 将罚款写入 weight_penalty_log，避免重复罚同一周
    """
    db = get_db()
    ensure_weight_plan_state(db)

    state = db.execute('SELECT * FROM weight_plan_state WHERE id = 1').fetchone()
    delay_weeks = int(state['delay_weeks'] or 0)

    anchor_week_start = get_week_start(WEIGHT_PLAN_START_DATE)

    last_settled_str = state['last_settled_week_start']
    if last_settled_str:
        last_settled = datetime.date.fromisoformat(last_settled_str)
    else:
        last_settled = anchor_week_start - datetime.timedelta(days=7)

    current_week_start = get_week_start(logical_date)
    last_week_start = current_week_start - datetime.timedelta(days=7)

    # 如果当前时间还在 anchor_week_start 之前，就不做任何结算
    if current_week_start < anchor_week_start:
        return {'new_penalties_count': 0, 'new_penalties_amount': 0}

    week_to_settle = last_settled + datetime.timedelta(days=7)
    # 硬护栏：任何情况下不结算计划锚点之前的周（双保险，杜绝部署时补罚历史周）
    if week_to_settle < anchor_week_start:
        week_to_settle = anchor_week_start

    new_penalties_count = 0
    new_penalties_amount = 0

    now_str = now.strftime('%Y-%m-%d %H:%M:%S')

    while week_to_settle <= last_week_start and week_to_settle >= anchor_week_start:
        week_start_str = week_to_settle.strftime('%Y-%m-%d')

        # 该周目标（用结算时的 delay_weeks）
        target = round(compute_week_weight_target(week_to_settle, delay_weeks), 1)

        # 查当周体重记录（user_weight 优先）
        w = db.execute('SELECT * FROM weekly_weight WHERE week_start = ?', (week_start_str,)).fetchone()
        submitted_weight = None
        if w:
            if w['user_weight'] is not None:
                submitted_weight = float(w['user_weight'])
            elif w['ocr_weight'] is not None:
                submitted_weight = float(w['ocr_weight'])

        achieved = (submitted_weight is not None) and (submitted_weight <= target + 1e-9)

        if not achieved:
            # 罚款 + 顺延一周（本周目标暂停，下一周目标沿用本周）
            delay_weeks += 1
            new_penalties_count += 1
            new_penalties_amount += WEIGHT_WEEKLY_PENALTY

            db.execute(
                'INSERT OR IGNORE INTO weight_penalty_log (week_start, amount, created_at, target_weight, submitted_weight) '
                'VALUES (?, ?, ?, ?, ?)',
                (week_start_str, WEIGHT_WEEKLY_PENALTY, now_str, target, submitted_weight)
            )

        # 标记这周已经结算
        last_settled = week_to_settle
        week_to_settle = week_to_settle + datetime.timedelta(days=7)

    # 持久化 state
    db.execute(
        'UPDATE weight_plan_state SET delay_weeks = ?, last_settled_week_start = ? WHERE id = 1',
        (delay_weeks, last_settled.strftime('%Y-%m-%d'))
    )
    db.commit()

    return {
        'new_penalties_count': new_penalties_count,
        'new_penalties_amount': new_penalties_amount
    }


def ocr_read_all(image_base64: str):
    """
    调用 open-research.cn:5003/ocr/read_all
    返回 (texts, error)
    - texts: [{'text':..., 'confidence':...}, ...]
    - error: None 或错误字符串
    """
    try:
        response = http_requests.post(
            f"{OCR_SERVICE_URL}/ocr/read_all",
            json={'image_base64': image_base64},
            timeout=30
        )
        j = response.json()
        if not j.get('success'):
            return None, j.get('error', 'OCR failed')
        return j.get('texts', []), None
    except Exception as e:
        return None, str(e)


def extract_weight_from_ocr(text_items):
    """
    从 OCR 文本中抽取最可能的体重（kg）。
    规则（启发式）：
    - 抽取 2~3 位整数或带 1~2 位小数的数字
    - 过滤合理体重范围 30~200 kg
    - 若文本含“斤”且不含 kg/公斤/千克，则按 斤->kg (÷2)
    - 优先包含 “体重/weight/kg/公斤”等关键词的片段
    """
    best_weight = None
    best_score = -1e18

    # 允许 70 / 70.2 / 120.55
    num_re = re.compile(r'(?<!\d)(\d{2,3}(?:\.\d{1,2})?)(?!\d)')

    for item in (text_items or []):
        text = str(item.get('text', '')).strip()
        conf = float(item.get('confidence', 0.0))

        if not text:
            continue

        norm = text.replace('，', '.').replace(',', '.')
        lower = norm.lower()

        has_kg = ('kg' in lower) or ('公斤' in norm) or ('千克' in norm)
        has_jin = ('斤' in norm)

        for m in num_re.finditer(norm):
            try:
                val = float(m.group(1))
            except Exception:
                continue

            val_kg = val
            if has_jin and (not has_kg):
                val_kg = val / 2.0

            if not (30.0 <= val_kg <= 200.0):
                continue

            score = conf

            # 关键词加分
            if ('体重' in norm) or ('weight' in lower):
                score += 0.8
            if has_kg:
                score += 0.4
            if has_jin:
                score += 0.2

            # 更偏向“更像体重”的数值（一般比肌肉量/骨量大）
            score += min(val_kg, 120.0) / 200.0

            if score > best_score:
                best_score = score
                best_weight = val_kg

    if best_weight is None:
        return None

    return round(best_weight, 1)


def detect_exercise_type_from_ocr(text_items):
    """
    从OCR文本中识别运动类型。
    返回 (type_key, confidence_score) 或 (None, 0)
    """
    if not text_items:
        return None, 0

    all_text = ' '.join(str(item.get('text', '')) for item in text_items).lower()

    best_key = None
    best_score = 0

    for type_key, keywords in FITNESS_OCR_KEYWORDS.items():
        score = 0
        for kw in keywords:
            if kw.lower() in all_text:
                score += 1
        if score > best_score:
            best_score = score
            best_key = type_key

    return best_key, best_score


def init_db():
    with app.app_context():
        db = get_db()

        # 表：记录每日生成的挑战
        db.execute('''CREATE TABLE IF NOT EXISTS daily_challenge (
            date_str TEXT PRIMARY KEY,
            type_key TEXT,
            distance REAL,
            penalty_amount INTEGER
        )''')

        # 表：记录每日打卡状态
        db.execute('''CREATE TABLE IF NOT EXISTS logs (
            date_str TEXT PRIMARY KEY,
            image_path TEXT,
            timestamp TEXT,
            is_custom INTEGER DEFAULT 0,
            is_hyrox INTEGER DEFAULT 0
        )''')

        # 表：记录每周体重上传（week_start 为周一逻辑日期）
        db.execute('''CREATE TABLE IF NOT EXISTS weekly_weight (
            week_start TEXT PRIMARY KEY,
            image_path TEXT,
            ocr_weight REAL,
            user_weight REAL,
            ocr_raw TEXT,
            timestamp TEXT
        )''')

        # 表：体重计划状态（单行）
        db.execute('''CREATE TABLE IF NOT EXISTS weight_plan_state (
            id INTEGER PRIMARY KEY,
            delay_weeks INTEGER NOT NULL DEFAULT 0,
            last_settled_week_start TEXT,
            plan_version INTEGER NOT NULL DEFAULT 1
        )''')

        # 表：体重未达标罚款记录（按周去重）
        db.execute('''CREATE TABLE IF NOT EXISTS weight_penalty_log (
            week_start TEXT PRIMARY KEY,
            amount INTEGER,
            created_at TEXT,
            target_weight REAL,
            submitted_weight REAL
        )''')

        # 表：HYROX 挑战（每日一条）
        db.execute('''CREATE TABLE IF NOT EXISTS hyrox_challenge (
            date_str TEXT PRIMARY KEY,
            num_exercises INTEGER,
            total_penalty REAL,
            completed INTEGER DEFAULT 0
        )''')

        # 表：HYROX 子项目（每个挑战3-4项）
        db.execute('''CREATE TABLE IF NOT EXISTS hyrox_items (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date_str TEXT,
            type_key TEXT,
            distance REAL,
            multiplier REAL,
            image_path TEXT,
            completed INTEGER DEFAULT 0
        )''')

        db.commit()

        # 确保计划状态存在
        ensure_weight_plan_state(db)

        # 迁移：给 logs 表加 is_custom / is_hyrox 列（如果不存在）
        try:
            db.execute('ALTER TABLE logs ADD COLUMN is_custom INTEGER DEFAULT 0')
            db.commit()
        except Exception:
            pass
        try:
            db.execute('ALTER TABLE logs ADD COLUMN is_hyrox INTEGER DEFAULT 0')
            db.commit()
        except Exception:
            pass


# --- 核心逻辑函数 ---

def get_logical_date():
    """
    获取当前的逻辑日期。
    规则：当日 04:00 - 次日 04:00 算作同一天。
    如果当前时间 < 4:00，则算作前一天。
    """
    now = datetime.datetime.now()
    if now.hour < 4:
        logical_date = now.date() - datetime.timedelta(days=1)
    else:
        logical_date = now.date()
    return logical_date, now


def calculate_base_distance(logical_date):
    """
    计算跑步的基准距离。
    规则：初始2km (2026-01-01)。每天递增0.02，直到2026-05-31。
    """
    start_date = datetime.date(2026, 1, 1)
    end_date = datetime.date(2026, 5, 31)

    # 如果还没到2026，按2km算
    if logical_date < start_date:
        return 2.0

    # 计算有效递增天数
    # 如果超过5月31日，递增量锁定在5月31日那天的水平
    effective_date = min(logical_date, end_date)
    delta_days = (effective_date - start_date).days

    # 初始2km + 每天0.02
    base_dist = 2.0 + (delta_days * 0.02)
    return base_dist


def check_weekly_penalty(logical_date):
    """
    检查上周是否完成 WEEKLY_EXERCISE_REQUIRED 次打卡。
    HYROX 完成可抵扣1天（即1次HYROX = 打卡1次 + 额外抵扣1天）。
    仅在周一提醒。
    """
    if logical_date.weekday() != 0:  # 0 represents Monday
        return False, 0, WEEKLY_EXERCISE_REQUIRED

    # 计算上周一到上周日
    last_monday = logical_date - datetime.timedelta(days=7)

    conn = get_db()
    cursor = conn.cursor()

    count = 0
    hyrox_bonus = 0
    # 检查上周7天的记录
    for i in range(7):
        check_day = last_monday + datetime.timedelta(days=i)
        check_str = check_day.strftime('%Y-%m-%d')
        res = cursor.execute('SELECT * FROM logs WHERE date_str = ?', (check_str,)).fetchone()
        if res:
            count += 1
            # 检查是否是HYROX完成日（额外抵扣1天）
            if res['is_hyrox']:
                hyrox_bonus += 1

    effective_count = count + hyrox_bonus  # HYROX每次额外+1

    if effective_count < WEEKLY_EXERCISE_REQUIRED:
        return True, count, WEEKLY_EXERCISE_REQUIRED  # 需要罚款（显示实际打卡数）
    return False, count, WEEKLY_EXERCISE_REQUIRED


def choose_fitness_type_weighted(db, logical_date, candidate_keys=None) -> str:
    """
    在候选池内根据历史抽取结果做反偏差加权，让长期频率尽量靠近 1/N。
    同时排除昨天的运动类型，避免连续两天相同运动。
    candidate_keys=None 时在全部类型中选择；传 CARDIO_KEYS 则只在有氧池中选。
    """
    all_keys = list(candidate_keys) if candidate_keys is not None else list(FITNESS_TYPES.keys())
    n_total = len(all_keys)
    target = 1.0 / n_total

    # 排除昨天的运动类型
    yesterday_str = (logical_date - datetime.timedelta(days=1)).strftime('%Y-%m-%d')
    yesterday_row = db.execute(
        'SELECT type_key FROM daily_challenge WHERE date_str = ?', (yesterday_str,)
    ).fetchone()
    excluded_key = yesterday_row['type_key'] if yesterday_row else None

    available_keys = [k for k in all_keys if k != excluded_key]
    if not available_keys:
        available_keys = all_keys

    rows = db.execute(
        'SELECT type_key, COUNT(*) AS cnt FROM daily_challenge GROUP BY type_key'
    ).fetchall()

    # 只统计候选池内的历史次数（力量类走独立的"每周前两次必出"逻辑，不参与有氧反偏差）
    counts = {r['type_key']: int(r['cnt']) for r in rows if r['type_key'] in all_keys}
    total = sum(counts.values())

    # 没历史则均匀
    if total <= 0:
        return random.choice(available_keys)

    smoothing = 1.0  # 拉普拉斯平滑，避免除0
    denom = total + smoothing * n_total

    weights = []
    for k in available_keys:
        x = (counts.get(k, 0) + smoothing) / denom
        w = target / x  # 大于目标频率 => w<1，小于目标 => w>1
        w = max(0.2, min(w, 5.0))
        weights.append(w)

    return random.choices(available_keys, weights=weights, k=1)[0]


# --- 路由 ---

@app.route('/')
def index():
    init_db()  # 确保表存在

    logical_date, now_time = get_logical_date()
    date_str = logical_date.strftime('%Y-%m-%d')

    db = get_db()

    # 0) 体重：先做补结算（可能会更新 delay_weeks）
    settle_summary = settle_weight_plan_up_to(logical_date, now_time)

    # 1. 获取今日挑战
    challenge = db.execute('SELECT * FROM daily_challenge WHERE date_str = ?', (date_str,)).fetchone()

    # 2. 获取今日打卡记录
    log = db.execute('SELECT * FROM logs WHERE date_str = ?', (date_str,)).fetchone()

    # 3. 周一检查（运动次数）
    show_weekly_penalty, done_count, weekly_required = check_weekly_penalty(logical_date)

    # 3.5 HYROX 挑战数据
    hyrox = db.execute('SELECT * FROM hyrox_challenge WHERE date_str = ?', (date_str,)).fetchone()
    hyrox_items = []
    hyrox_data = None
    if hyrox:
        hyrox_items = db.execute(
            'SELECT * FROM hyrox_items WHERE date_str = ? ORDER BY id', (date_str,)
        ).fetchall()
        hyrox_items = [dict(row) for row in hyrox_items]
        # 丰富每项的运动名称/单位
        for item in hyrox_items:
            ft = FITNESS_TYPES[item['type_key']]
            item['name'] = ft['name']
            item['unit'] = ft.get('unit')
            if ft['coeff'] > 0:
                if ft.get('unit') == '次':
                    item['display_dist'] = int(round(item['distance']))
                else:
                    item['display_dist'] = round(item['distance'], 2)
            else:
                item['display_dist'] = None
        all_done = all(it['completed'] for it in hyrox_items)
        hyrox_data = {
            'num_exercises': hyrox['num_exercises'],
            'total_penalty': hyrox['total_penalty'],
            'completed': bool(hyrox['completed']),
            'all_items_done': all_done,
            'items': hyrox_items,
        }

    # 4. 获取日历数据 (显示过去30天)
    calendar_data = []
    for i in range(29, -1, -1):
        d = logical_date - datetime.timedelta(days=i)
        d_str = d.strftime('%Y-%m-%d')
        l = db.execute('SELECT * FROM logs WHERE date_str = ?', (d_str,)).fetchone()
        ch = db.execute('SELECT 1 FROM daily_challenge WHERE date_str = ?', (d_str,)).fetchone()
        hx = db.execute('SELECT 1 FROM hyrox_challenge WHERE date_str = ? AND completed = 1', (d_str,)).fetchone()
        is_hyrox_done = bool(hx) or (bool(l) and l['is_hyrox'])
        # HYROX不可补卡
        hyrox_only = db.execute('SELECT 1 FROM hyrox_challenge WHERE date_str = ?', (d_str,)).fetchone()
        can_bf = bool(ch) and not bool(l) and d < logical_date and not bool(hyrox_only)
        calendar_data.append({
            'date': d.strftime('%m-%d'),
            'date_full': d_str,
            'is_today': (d == logical_date),
            'done': bool(l),
            'is_hyrox': is_hyrox_done,
            'can_backfill': can_bf,
        })

    challenge_data = None
    if challenge:
        c_type = FITNESS_TYPES[challenge['type_key']]
        unit = c_type.get('unit')
        if c_type['coeff'] > 0:
            if unit == '次':
                display_dist = int(round(challenge['distance']))
            else:
                display_dist = round(challenge['distance'], 2)
        else:
            display_dist = None
        challenge_data = {
            'name': c_type['name'],
            'distance': display_dist,
            'unit': unit,
            'penalty': challenge['penalty_amount']
        }

    # ===== 体重周目标展示数据 =====
    state = db.execute('SELECT * FROM weight_plan_state WHERE id = 1').fetchone()
    delay_weeks = int(state['delay_weeks'] or 0) if state else 0

    current_week_start = get_week_start(logical_date)
    current_week_end = current_week_start + datetime.timedelta(days=6)

    week_start_str = current_week_start.strftime('%Y-%m-%d')
    weight_target = round(compute_week_weight_target(current_week_start, delay_weeks), 1)

    final_date = WEIGHT_PLAN_END_DATE + datetime.timedelta(days=7 * delay_weeks)

    weight_row = db.execute('SELECT * FROM weekly_weight WHERE week_start = ?', (week_start_str,)).fetchone()
    weekly_weight_log = dict(weight_row) if weight_row else None

    weight_value = None
    if weight_row:
        if weight_row['user_weight'] is not None:
            weight_value = float(weight_row['user_weight'])
        elif weight_row['ocr_weight'] is not None:
            weight_value = float(weight_row['ocr_weight'])

    weight_achieved = (weight_value is not None) and (weight_value <= weight_target + 1e-9)

    # 上周体重罚款提示（如果上周未达标，会在 penalty_log 里）
    last_week_start = current_week_start - datetime.timedelta(days=7)
    last_week_start_str = last_week_start.strftime('%Y-%m-%d')
    penalty_row = db.execute(
        'SELECT * FROM weight_penalty_log WHERE week_start = ?',
        (last_week_start_str,)
    ).fetchone()

    weight_weekly_penalty = bool(penalty_row) or (settle_summary.get('new_penalties_count', 0) > 0)

    weight_last_week_range = None
    weight_last_week_target = None
    weight_last_week_weight = None
    if penalty_row:
        pw_start = datetime.date.fromisoformat(penalty_row['week_start'])
        pw_end = pw_start + datetime.timedelta(days=6)
        weight_last_week_range = f"{pw_start.strftime('%m-%d')} ~ {pw_end.strftime('%m-%d')}"
        weight_last_week_target = penalty_row['target_weight']
        weight_last_week_weight = penalty_row['submitted_weight']

    return render_template(
        'index.html',
        date=date_str,
        challenge=challenge_data,
        log=log,
        calendar=calendar_data,
        weekly_penalty=show_weekly_penalty,
        last_week_count=done_count,
        weekly_required=weekly_required,
        hyrox=hyrox_data,
        fitness_types={k: v['name'] for k, v in FITNESS_TYPES.items()},

        # 体重相关
        weekly_weight_log=weekly_weight_log,
        weight_week_start=current_week_start.strftime('%m-%d'),
        weight_week_end=current_week_end.strftime('%m-%d'),
        weight_week_start_full=week_start_str,
        weight_target=weight_target,
        weight_value=weight_value,
        weight_achieved=weight_achieved,
        weight_final_date=final_date.strftime('%Y-%m-%d'),
        weight_delay_weeks=delay_weeks,

        # 体重周结算提醒
        weight_weekly_penalty=weight_weekly_penalty,
        weight_penalty_amount=WEIGHT_WEEKLY_PENALTY,
        weight_last_week_range=weight_last_week_range,
        weight_last_week_target=weight_last_week_target,
        weight_last_week_weight=weight_last_week_weight,
        weight_new_penalties_count=settle_summary.get('new_penalties_count', 0),
        weight_new_penalties_amount=settle_summary.get('new_penalties_amount', 0),
    )


@app.route('/randomize', methods=['POST'])
def randomize():
    logical_date, _ = get_logical_date()
    date_str = logical_date.strftime('%Y-%m-%d')

    db = get_db()
    # 检查是否已经生成过
    exist = db.execute('SELECT 1 FROM daily_challenge WHERE date_str = ?', (date_str,)).fetchone()
    if exist:
        return redirect(url_for('index'))

    # 1. 抽取类型：每周前两次"点随机"必出力量（第1次出其一，第2次补另一个），
    #    第3次起从有氧池按反偏差加权随机。
    #    自定义运动生成的挑战不占用"随机次数"名额；但其力量类型计入"本周已安排"，避免重复排同一项。
    week_start = get_week_start(logical_date)
    week_end = week_start + datetime.timedelta(days=6)
    ws_str = week_start.strftime('%Y-%m-%d')
    we_str = week_end.strftime('%Y-%m-%d')

    week_rows = db.execute(
        'SELECT date_str, type_key FROM daily_challenge WHERE date_str BETWEEN ? AND ?',
        (ws_str, we_str)
    ).fetchall()
    custom_dates = {r['date_str'] for r in db.execute(
        'SELECT date_str FROM logs WHERE is_custom = 1 AND date_str BETWEEN ? AND ?',
        (ws_str, we_str)
    ).fetchall()}
    random_draw_count = sum(1 for r in week_rows if r['date_str'] not in custom_dates)
    assigned_strength = {r['type_key'] for r in week_rows if r['type_key'] in STRENGTH_KEYS}

    type_key = None
    if random_draw_count < 2:
        remaining_strength = [k for k in STRENGTH_KEYS if k not in assigned_strength]
        if remaining_strength:
            # 尽量避免与昨天同类型（跨周边界时可能撞上）
            yesterday_str = (logical_date - datetime.timedelta(days=1)).strftime('%Y-%m-%d')
            y_row = db.execute(
                'SELECT type_key FROM daily_challenge WHERE date_str = ?', (yesterday_str,)
            ).fetchone()
            y_key = y_row['type_key'] if y_row else None
            pool = [k for k in remaining_strength if k != y_key] or remaining_strength
            type_key = random.choice(pool)
    if type_key is None:
        type_key = choose_fitness_type_weighted(db, logical_date, CARDIO_KEYS)
    type_config = FITNESS_TYPES[type_key]

    # 2. 计算距离
    final_distance = 0.0
    if type_config['coeff'] > 0:
        base_run = calculate_base_distance(logical_date)
        target_raw = base_run * type_config['coeff']

        # 随机方差: +/- random * (0.05 * coeff)
        noise_magnitude = 0.05 * type_config['coeff']
        noise = random.uniform(-1, 1) * noise_magnitude  # 产生正负波动

        # 应用波动并确保不小于0
        final_distance = max(0, target_raw + noise)

    # 3. 随机红包 (0-10元)
    penalty = random.randint(0, 1000) / 100  # 0.00 to 10.00

    db.execute(
        'INSERT INTO daily_challenge (date_str, type_key, distance, penalty_amount) VALUES (?, ?, ?, ?)',
        (date_str, type_key, final_distance, penalty)
    )
    db.commit()

    return redirect(url_for('index'))


@app.route('/upload', methods=['POST'])
def upload():
    logical_date, _ = get_logical_date()
    date_str = logical_date.strftime('%Y-%m-%d')

    if 'screenshot' not in request.files:
        return redirect(url_for('index'))

    file = request.files['screenshot']
    if file.filename == '':
        return redirect(url_for('index'))

    if file:
        filename = f"{date_str}_{int(datetime.datetime.now().timestamp())}.jpg"
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(filepath)

        db = get_db()
        db.execute(
            'INSERT OR REPLACE INTO logs (date_str, image_path, timestamp) VALUES (?, ?, ?)',
            (date_str, filename, datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        )
        db.commit()

    return redirect(url_for('index'))


@app.route('/upload_weight', methods=['POST'])
def upload_weight():
    """
    上传体重截图（周维度）。
    - 保存图片
    - base64 POST 到 OCR 接口
    - 抽取体重数字 ocr_weight
    - 保存到 weekly_weight（user_weight 置空，允许用户再手动改）
    """
    logical_date, now = get_logical_date()
    current_week_start = get_week_start(logical_date)
    week_start_str = current_week_start.strftime('%Y-%m-%d')

    if 'weight_screenshot' not in request.files:
        return redirect(url_for('index'))

    file = request.files['weight_screenshot']
    if not file or file.filename == '':
        return redirect(url_for('index'))

    file_bytes = file.read()
    if not file_bytes:
        return redirect(url_for('index'))

    # 尽量保留扩展名（方便手机相册类图片查看）
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ['.jpg', '.jpeg', '.png', '.webp']:
        ext = '.jpg'

    filename = f"weight_{week_start_str}_{int(now.timestamp())}{ext}"
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)

    with open(filepath, 'wb') as f:
        f.write(file_bytes)

    image_base64 = base64.b64encode(file_bytes).decode('utf-8')

    texts, ocr_err = ocr_read_all(image_base64)
    ocr_weight = None

    if texts is not None:
        ocr_weight = extract_weight_from_ocr(texts)
        ocr_raw = json.dumps(texts, ensure_ascii=False)
    else:
        ocr_raw = json.dumps({'error': ocr_err}, ensure_ascii=False)

    db = get_db()
    db.execute(
        'INSERT OR REPLACE INTO weekly_weight (week_start, image_path, ocr_weight, user_weight, ocr_raw, timestamp) '
        'VALUES (?, ?, ?, ?, ?, ?)',
        (week_start_str, filename, ocr_weight, None, ocr_raw, now.strftime('%Y-%m-%d %H:%M:%S'))
    )
    db.commit()

    return redirect(url_for('index'))


@app.route('/update_weight', methods=['POST'])
def update_weight():
    """
    用户手动修改体重数值（优先级高于 OCR）。
    """
    week_start = request.form.get('week_start', '').strip()
    user_weight_str = request.form.get('user_weight', '').strip()

    if not week_start:
        return redirect(url_for('index'))

    try:
        user_weight = float(user_weight_str)
    except Exception:
        return redirect(url_for('index'))

    # 合理范围校验，防止误输入
    if not (30.0 <= user_weight <= 200.0):
        return redirect(url_for('index'))

    db = get_db()
    db.execute(
        'UPDATE weekly_weight SET user_weight = ? WHERE week_start = ?',
        (user_weight, week_start)
    )
    db.commit()

    return redirect(url_for('index'))


@app.route('/backfill', methods=['POST'])
def backfill():
    """
    补打卡：对过去已生成挑战但未打卡的日期上传截图。
    不影响随机概率，不做OCR。HYROX日期不可补卡。
    """
    date_str = request.form.get('date_str', '').strip()

    try:
        backfill_date = datetime.date.fromisoformat(date_str)
    except ValueError:
        return redirect(url_for('index'))

    logical_date, _ = get_logical_date()
    if backfill_date >= logical_date:
        return redirect(url_for('index'))

    db = get_db()

    # HYROX日期不可补卡
    hyrox_exists = db.execute('SELECT 1 FROM hyrox_challenge WHERE date_str = ?', (date_str,)).fetchone()
    if hyrox_exists:
        return redirect(url_for('index'))

    challenge = db.execute('SELECT 1 FROM daily_challenge WHERE date_str = ?', (date_str,)).fetchone()
    if not challenge:
        return redirect(url_for('index'))

    existing_log = db.execute('SELECT 1 FROM logs WHERE date_str = ?', (date_str,)).fetchone()
    if existing_log:
        return redirect(url_for('index'))

    if 'screenshot' not in request.files:
        return redirect(url_for('index'))

    file = request.files['screenshot']
    if not file or file.filename == '':
        return redirect(url_for('index'))

    if file:
        filename = f"{date_str}_{int(datetime.datetime.now().timestamp())}_backfill.jpg"
        filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
        file.save(filepath)

        db.execute(
            'INSERT OR REPLACE INTO logs (date_str, image_path, timestamp) VALUES (?, ?, ?)',
            (date_str, filename, datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S'))
        )
        db.commit()

    return redirect(url_for('index'))


# ===================== 自定义运动功能 (需求5) =====================

@app.route('/custom_exercise_ocr', methods=['POST'])
def custom_exercise_ocr():
    """
    上传自定义运动截图 -> OCR识别运动类型 -> 返回JSON。
    前端收到后弹出确认菜单。
    """
    logical_date, now = get_logical_date()
    date_str = logical_date.strftime('%Y-%m-%d')

    if 'screenshot' not in request.files:
        return jsonify({'success': False, 'error': '未选择文件'})

    file = request.files['screenshot']
    if not file or file.filename == '':
        return jsonify({'success': False, 'error': '文件为空'})

    file_bytes = file.read()
    if not file_bytes:
        return jsonify({'success': False, 'error': '文件内容为空'})

    # 保存图片
    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ['.jpg', '.jpeg', '.png', '.webp']:
        ext = '.jpg'
    filename = f"custom_{date_str}_{int(now.timestamp())}{ext}"
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    with open(filepath, 'wb') as f:
        f.write(file_bytes)

    # OCR识别
    image_base64 = base64.b64encode(file_bytes).decode('utf-8')
    texts, ocr_err = ocr_read_all(image_base64)

    detected_type = None
    if texts:
        detected_type, score = detect_exercise_type_from_ocr(texts)

    return jsonify({
        'success': True,
        'filename': filename,
        'detected_type': detected_type,
        'detected_name': FITNESS_TYPES[detected_type]['name'] if detected_type else None,
        'ocr_error': ocr_err,
    })


@app.route('/custom_exercise_confirm', methods=['POST'])
def custom_exercise_confirm():
    """
    确认自定义运动类型 -> 创建打卡记录 + 影响概率的daily_challenge记录。
    距离/强度默认达标。
    """
    logical_date, now = get_logical_date()
    date_str = logical_date.strftime('%Y-%m-%d')

    type_key = request.form.get('type_key', '').strip()
    filename = request.form.get('filename', '').strip()

    if type_key not in FITNESS_TYPES:
        return redirect(url_for('index'))

    db = get_db()

    # 已有打卡记录则不重复
    existing_log = db.execute('SELECT 1 FROM logs WHERE date_str = ?', (date_str,)).fetchone()
    if existing_log:
        return redirect(url_for('index'))

    type_config = FITNESS_TYPES[type_key]

    # 创建daily_challenge记录（影响概率），距离使用默认达标值
    existing_challenge = db.execute('SELECT 1 FROM daily_challenge WHERE date_str = ?', (date_str,)).fetchone()
    if not existing_challenge:
        if type_config['coeff'] > 0:
            base_run = calculate_base_distance(logical_date)
            final_distance = base_run * type_config['coeff']
        else:
            final_distance = 0.0
        db.execute(
            'INSERT INTO daily_challenge (date_str, type_key, distance, penalty_amount) VALUES (?, ?, ?, ?)',
            (date_str, type_key, final_distance, 0)
        )

    # 创建打卡记录
    db.execute(
        'INSERT OR REPLACE INTO logs (date_str, image_path, timestamp, is_custom, is_hyrox) VALUES (?, ?, ?, 1, 0)',
        (date_str, filename, now.strftime('%Y-%m-%d %H:%M:%S'))
    )
    db.commit()

    return redirect(url_for('index'))


# ===================== HYROX 模式 (需求6) =====================

@app.route('/randomize_hyrox', methods=['POST'])
def randomize_hyrox():
    """
    HYROX模式：随机3-4种不同运动，每种强度0.5-1.5倍。
    惩罚叠加：3种=0-30随机，4种=0-40随机。
    """
    logical_date, _ = get_logical_date()
    date_str = logical_date.strftime('%Y-%m-%d')

    db = get_db()

    # 检查是否已有挑战（普通或HYROX）
    exist_normal = db.execute('SELECT 1 FROM daily_challenge WHERE date_str = ?', (date_str,)).fetchone()
    exist_hyrox = db.execute('SELECT 1 FROM hyrox_challenge WHERE date_str = ?', (date_str,)).fetchone()
    exist_log = db.execute('SELECT 1 FROM logs WHERE date_str = ?', (date_str,)).fetchone()

    if exist_hyrox or exist_log:
        return redirect(url_for('index'))

    # 如果已有普通挑战但未打卡，允许切换到HYROX（删除普通挑战）
    if exist_normal:
        db.execute('DELETE FROM daily_challenge WHERE date_str = ?', (date_str,))

    # 随机3或4种不同运动
    num_exercises = random.choice([3, 4])
    all_keys = list(FITNESS_TYPES.keys())
    selected_keys = random.sample(all_keys, num_exercises)

    # 惩罚：3种=0-30，4种=0-40
    total_penalty = round(random.uniform(0, num_exercises * 10), 2)

    db.execute(
        'INSERT INTO hyrox_challenge (date_str, num_exercises, total_penalty, completed) VALUES (?, ?, ?, 0)',
        (date_str, num_exercises, total_penalty)
    )

    # 创建每种运动的子项
    for type_key in selected_keys:
        type_config = FITNESS_TYPES[type_key]
        multiplier = round(random.uniform(0.5, 1.5), 2)

        if type_config['coeff'] > 0:
            base_run = calculate_base_distance(logical_date)
            final_distance = base_run * type_config['coeff'] * multiplier
        else:
            final_distance = 0.0

        db.execute(
            'INSERT INTO hyrox_items (date_str, type_key, distance, multiplier, image_path, completed) '
            'VALUES (?, ?, ?, ?, NULL, 0)',
            (date_str, type_key, final_distance, multiplier)
        )

    db.commit()
    return redirect(url_for('index'))


@app.route('/upload_hyrox/<int:item_id>', methods=['POST'])
def upload_hyrox(item_id):
    """
    上传HYROX子项目的运动截图。
    全部完成后自动标记HYROX挑战完成 + 创建logs记录。
    """
    logical_date, now = get_logical_date()
    date_str = logical_date.strftime('%Y-%m-%d')

    db = get_db()

    # 验证item属于今天
    item = db.execute('SELECT * FROM hyrox_items WHERE id = ? AND date_str = ?', (item_id, date_str)).fetchone()
    if not item:
        return redirect(url_for('index'))

    if 'screenshot' not in request.files:
        return redirect(url_for('index'))

    file = request.files['screenshot']
    if not file or file.filename == '':
        return redirect(url_for('index'))

    ext = os.path.splitext(file.filename)[1].lower()
    if ext not in ['.jpg', '.jpeg', '.png', '.webp']:
        ext = '.jpg'

    filename = f"hyrox_{date_str}_{item_id}_{int(now.timestamp())}{ext}"
    filepath = os.path.join(app.config['UPLOAD_FOLDER'], filename)
    file.save(filepath)

    db.execute(
        'UPDATE hyrox_items SET image_path = ?, completed = 1 WHERE id = ?',
        (filename, item_id)
    )

    # 检查是否所有子项目都完成了
    all_items = db.execute('SELECT * FROM hyrox_items WHERE date_str = ?', (date_str,)).fetchall()
    all_done = all(row['completed'] for row in all_items)

    if all_done:
        db.execute('UPDATE hyrox_challenge SET completed = 1 WHERE date_str = ?', (date_str,))
        # 创建logs记录（标记为hyrox）
        db.execute(
            'INSERT OR REPLACE INTO logs (date_str, image_path, timestamp, is_custom, is_hyrox) VALUES (?, ?, ?, 0, 1)',
            (date_str, filename, now.strftime('%Y-%m-%d %H:%M:%S'))
        )

    db.commit()
    return redirect(url_for('index'))


if __name__ == '__main__':
    # 首次运行初始化数据库
    if not os.path.exists(DATABASE):
        init_db()
    app.run(host='0.0.0.0', port=5016, debug=False)
