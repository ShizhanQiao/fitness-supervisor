# -*- coding: utf-8 -*-
"""读取 fitness.db 的 weekly_weight 表，绘制体重变化图。

输出两张图：
  1. weight_trend.png        —— 常规详细版（每点标注）
  2. weight_trend_banner.png —— 公众号封面版，严格 2.35:1（选择性标注）

注意：2026-02-02 的 74.6 为测试数据，排除不画。
"""
import sqlite3
from datetime import datetime
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.dates as mdates
from matplotlib import font_manager

# macOS 中文字体
for fp in ["/System/Library/Fonts/PingFang.ttc",
           "/System/Library/Fonts/STHeiti Light.ttc",
           "/System/Library/Fonts/Hiragino Sans GB.ttc"]:
    try:
        font_manager.fontManager.addfont(fp)
        matplotlib.rcParams["font.family"] = font_manager.FontProperties(fname=fp).get_name()
        break
    except Exception:
        continue
matplotlib.rcParams["axes.unicode_minus"] = False

EXCLUDE_WEEKS = {"2026-02-02"}  # 测试数据

conn = sqlite3.connect("fitness.db")
rows = conn.execute(
    "SELECT week_start, COALESCE(user_weight, ocr_weight) FROM weekly_weight "
    "WHERE COALESCE(user_weight, ocr_weight) IS NOT NULL ORDER BY week_start"
).fetchall()
conn.close()
rows = [r for r in rows if r[0] not in EXCLUDE_WEEKS]

dates = [datetime.strptime(r[0], "%Y-%m-%d") for r in rows]
weights = [float(r[1]) for r in rows]

start_w, end_w, peak_w, min_w = weights[0], weights[-1], max(weights), min(weights)
lost_from_peak = peak_w - end_w
imax = weights.index(peak_w)

# 2022年1月增重以来的历史最低（2024-02-05），本次已被打破
PREV_LOW = 63.65

# 配色（dataviz 参考调色板，浅色面）
C_LINE = "#2a78d6"     # series-1 blue
C_PEAK = "#e34948"     # red
C_NOW = "#008300"      # green
C_PREV = "#4a3aa7"     # violet
C_INK = "#0b0b0b"
C_INK2 = "#52514e"
C_GRID = "#e1e0d9"
C_SURFACE = "#fcfcfb"

# ============ 图1：常规详细版 ============
fig, ax = plt.subplots(figsize=(12, 6.5))
fig.patch.set_facecolor(C_SURFACE)
ax.set_facecolor(C_SURFACE)
ax.plot(dates, weights, marker="o", color=C_LINE, linewidth=2.2,
        markersize=7, markerfacecolor="#fff", markeredgecolor=C_LINE,
        markeredgewidth=1.8, zorder=3)

for d, w in zip(dates, weights):
    ax.annotate(f"{w:.1f}", (d, w), textcoords="offset points",
                xytext=(0, 10), ha="center", fontsize=8.5, color="#34495e")

ax.scatter([dates[imax]], [peak_w], color=C_PEAK, s=120, zorder=4,
           label=f"峰值 {peak_w:.1f}kg")
ax.scatter([dates[-1]], [end_w], color=C_NOW, s=120, zorder=4,
           label=f"当前 {end_w:.1f}kg")
ax.axhline(PREV_LOW, color=C_PREV, linestyle="--", linewidth=1.6, alpha=0.8,
           zorder=2, label=f"原历史最低 {PREV_LOW}kg（2024-02-05）")

ax.set_title(f"体重变化趋势（{rows[0][0]} ~ {rows[-1][0]}）",
             fontsize=16, fontweight="bold", pad=15, color=C_INK)
ax.set_xlabel("周次（week_start）", fontsize=12, color=C_INK2)
ax.set_ylabel("体重 (kg)", fontsize=12, color=C_INK2)
ax.grid(True, linestyle="--", alpha=0.4, color=C_GRID)
fig.autofmt_xdate(rotation=45)

summary = (f"峰值 {peak_w:.1f}kg → 当前 {end_w:.1f}kg\n"
           f"共瘦 {lost_from_peak:.1f}kg")
if end_w < PREV_LOW:
    summary += f"\n★ 已打破原历史最低 {PREV_LOW}kg"
ax.text(0.02, 0.04, summary, transform=ax.transAxes, fontsize=11,
        va="bottom", ha="left", color=C_INK,
        bbox=dict(boxstyle="round,pad=0.6", facecolor="#FEF9E7", edgecolor="#F39C12"))
ax.legend(loc="upper right", fontsize=10)

plt.tight_layout()
plt.savefig("weight_trend.png", dpi=150, bbox_inches="tight",
            facecolor=C_SURFACE)
plt.close(fig)

# ============ 图2：公众号封面版（严格 2.35:1） ============
# 2.35:1 → figsize (14.1, 6)，dpi 150 → 2115x900 像素
# 不能用 bbox_inches="tight"，否则比例被裁坏
fig2, ax2 = plt.subplots(figsize=(14.1, 6))
fig2.patch.set_facecolor(C_SURFACE)
ax2.set_facecolor(C_SURFACE)
fig2.subplots_adjust(left=0.06, right=0.97, top=0.80, bottom=0.12)

ax2.plot(dates, weights, color=C_LINE, linewidth=3, zorder=3,
         solid_capstyle="round")
ax2.fill_between(dates, weights, min(weights) - 1.5,
                 color=C_LINE, alpha=0.10, zorder=1)

# 选择性标注：峰值、当前、原历史最低线
ax2.scatter([dates[imax]], [peak_w], color=C_PEAK, s=140, zorder=4)
ax2.annotate(f"峰值 {peak_w:.1f}", (dates[imax], peak_w),
             textcoords="offset points", xytext=(14, 6),
             fontsize=15, fontweight="bold", color=C_PEAK)
ax2.scatter([dates[-1]], [end_w], color=C_NOW, s=140, zorder=4)
ax2.annotate(f"当前 {end_w:.1f}", (dates[-1], end_w),
             textcoords="offset points", xytext=(-8, -26),
             ha="right", fontsize=15, fontweight="bold", color=C_NOW)
ax2.axhline(PREV_LOW, color=C_PREV, linestyle="--", linewidth=1.6,
            alpha=0.75, zorder=2)
ax2.annotate(f"原历史最低 {PREV_LOW}kg", (dates[len(dates) // 2], PREV_LOW),
             textcoords="offset points", xytext=(0, 8),
             ha="center", fontsize=12, color=C_PREV)

weeks = len(weights) - 1
fig2.text(0.06, 0.93,
          f"{weeks}周 · {peak_w:.1f}kg → {end_w:.1f}kg",
          fontsize=26, fontweight="bold", color=C_INK, va="top")
fig2.text(0.97, 0.93,
          f"-{lost_from_peak:.1f} kg",
          fontsize=26, fontweight="bold", color=C_NOW, va="top", ha="right")

ax2.set_ylim(min(weights) - 1.5, max(weights) + 2.0)
ax2.grid(True, axis="y", linestyle="--", alpha=0.4, color=C_GRID)
ax2.xaxis.set_major_formatter(mdates.DateFormatter("%m-%d"))
ax2.xaxis.set_major_locator(mdates.WeekdayLocator(byweekday=0, interval=3))
ax2.tick_params(colors=C_INK2, labelsize=11)
for spine in ["top", "right"]:
    ax2.spines[spine].set_visible(False)
for spine in ["left", "bottom"]:
    ax2.spines[spine].set_color(C_GRID)
ax2.set_ylabel("体重 (kg)", fontsize=12, color=C_INK2)

plt.savefig("weight_trend_banner.png", dpi=150, facecolor=C_SURFACE)
plt.close(fig2)

print(f"记录周数: {len(weights)}（已排除测试周 {sorted(EXCLUDE_WEEKS)}）")
print(f"峰值体重: {peak_w:.1f} kg ({rows[imax][0]})")
print(f"当前体重: {end_w:.1f} kg ({rows[-1][0]})")
print(f"最低体重: {min_w:.1f} kg")
print(f"较峰值共瘦: {lost_from_peak:.1f} kg")
print("图片已保存: weight_trend.png / weight_trend_banner.png (2.35:1)")
