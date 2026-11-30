#!/usr/bin/env python3
"""生成可直接打印的棋盘格（A4 横向，1:1 实际尺寸）。

默认与 `calib_rgbd.py chess` 的默认参数一致：9×6 内角点、方格 25mm。
打印时务必选「实际大小 / 100%」，别让打印驱动缩放到页面。

    .venv/bin/python tools/make_chessboard.py
    # -> tools/chessboard_9x6_25mm_A4.pdf / .png
"""
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

COLS, ROWS = 9, 6        # 内角点数
SQUARE_MM = 25.0         # 方格边长
A4_LANDSCAPE_MM = (297.0, 210.0)
DPI = 300
MM = 1 / 25.4            # 毫米 -> 英寸


def main():
    sq = COLS + 1, ROWS + 1          # 方格数 = 内角点 + 1
    board_w, board_h = sq[0] * SQUARE_MM, sq[1] * SQUARE_MM
    pw, ph = A4_LANDSCAPE_MM
    if board_w > pw - 10 or board_h > ph - 10:
        raise SystemExit(f"棋盘 {board_w:.0f}x{board_h:.0f}mm 放不下 A4 留边")

    fig = plt.figure(figsize=(pw * MM, ph * MM), dpi=DPI)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set_xlim(0, pw)
    ax.set_ylim(0, ph)
    ax.set_aspect("equal")
    ax.axis("off")

    x0 = (pw - board_w) / 2
    y0 = (ph - board_h) / 2 + 4      # 略上移，给底部说明留位置
    for r in range(sq[1]):
        for c in range(sq[0]):
            if (r + c) % 2 == 0:
                ax.add_patch(Rectangle(
                    (x0 + c * SQUARE_MM, y0 + r * SQUARE_MM),
                    SQUARE_MM, SQUARE_MM,
                    facecolor="black", edgecolor="none"))

    ax.text(pw / 2, 5,
            f"9x6 inner corners / {SQUARE_MM:.0f} mm squares / A4 landscape / print at 100%",
            ha="center", va="center", fontsize=6, color="black")

    out_dir = os.path.dirname(os.path.abspath(__file__))
    pdf = os.path.join(out_dir, "chessboard_9x6_25mm_A4.pdf")
    png = os.path.join(out_dir, "chessboard_9x6_25mm_A4.png")
    fig.savefig(pdf, format="pdf")
    fig.savefig(png, format="png", dpi=DPI)
    print("board %.0fx%.0f mm -> %s\n                 -> %s" % (board_w, board_h, pdf, png))


if __name__ == "__main__":
    main()
